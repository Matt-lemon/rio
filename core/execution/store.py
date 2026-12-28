"""Private durable task/session ledger. Summaries never carry execution authority."""
from __future__ import annotations

from contextlib import ExitStack, contextmanager
import os
import sqlite3
import threading
import time
import uuid

import json
from .types import encoded, fingerprint, safe_text
from .lifecycle import (snapshot, require_claim, preflight_native_transition, select_transition,
                        windows_lifecycle_pipe)
from .platform_state import exclusive_lock, prepare_database, private_directory, state_root


class Store:
    def __init__(self, root, clock=time.time, project=None, *, lifecycle='python', windows_stdio=False):
        if lifecycle not in ('python', 'shadow', 'rust'):
            raise ValueError('INVALID_LIFECYCLE_MODE')
        if windows_stdio and (os.name != 'nt' or lifecycle not in {'python', 'rust'}):
            raise ValueError('INVALID_LIFECYCLE_MODE')
        self.lifecycle = lifecycle
        self.clock = clock
        self.project = self._project_id(project)
        self.lock = threading.RLock()
        self.executor_token = None
        with ExitStack() as resource:
            if windows_stdio:
                # Reuse the same continuously pinned root for service lock and
                # Store. Nothing accepts a caller-supplied "already checked" path.
                self.root = resource.enter_context(state_root(root))
                resource.enter_context(exclusive_lock(self.root/'service.lock', blocking=False))
            self.lifecycle_pipe = windows_lifecycle_pipe(lifecycle)
            if self.lifecycle_pipe is not None:
                resource.callback(self.lifecycle_pipe.close)
            if lifecycle != 'python':
                preflight_native_transition(self.lifecycle_pipe)
            if not windows_stdio:
                self.root = resource.enter_context(state_root(root))
            prepare_database(self.root)
            self.db = sqlite3.connect(self.root/'core.sqlite3', timeout=10, check_same_thread=False,
                                      isolation_level=None)
            resource.callback(self.db.close)
            self._initialize(windows_stdio)
            self._resources = resource.pop_all()

    def _initialize(self, windows_stdio):
        self.db.row_factory = sqlite3.Row
        if os.name == 'nt':
            self.db.execute('PRAGMA synchronous=FULL')
            if self.db.execute('PRAGMA journal_mode=WAL').fetchone()[0] != 'wal':
                raise ValueError('WINDOWS_WAL_REQUIRED')
        schema = '''
          CREATE TABLE IF NOT EXISTS sessions(id TEXT PRIMARY KEY,messages TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',browser TEXT NOT NULL DEFAULT '{}',
            scope TEXT NOT NULL DEFAULT '',updated REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS tasks(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,request TEXT NOT NULL,
            completion TEXT NOT NULL,state TEXT NOT NULL,steps INTEGER NOT NULL DEFAULT 0,
            elapsed REAL NOT NULL DEFAULT 0,created REAL NOT NULL,updated REAL NOT NULL,
            revision INTEGER NOT NULL DEFAULT 0,answer TEXT NOT NULL DEFAULT '',direct INTEGER NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS calls(id TEXT PRIMARY KEY,task_id TEXT NOT NULL,name TEXT NOT NULL,
            args TEXT NOT NULL,revision TEXT NOT NULL,effect TEXT NOT NULL,state TEXT NOT NULL,
            result TEXT,created REAL NOT NULL,updated REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS events(seq INTEGER PRIMARY KEY AUTOINCREMENT,task_id TEXT,
            session_id TEXT NOT NULL,kind TEXT NOT NULL,payload TEXT NOT NULL,created REAL NOT NULL);
          CREATE TABLE IF NOT EXISTS interests(id TEXT PRIMARY KEY,task_id TEXT NOT NULL,topic TEXT NOT NULL,
            source TEXT NOT NULL,signature TEXT NOT NULL,kept INTEGER NOT NULL DEFAULT 0,
            excluded INTEGER NOT NULL DEFAULT 0,created REAL NOT NULL,checked REAL NOT NULL DEFAULT 0);
          CREATE TABLE IF NOT EXISTS suggestions(id TEXT PRIMARY KEY,task_id TEXT NOT NULL,
            text TEXT NOT NULL,evidence TEXT NOT NULL,created REAL NOT NULL,delivered REAL);
          CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY,value TEXT NOT NULL);
          CREATE TABLE IF NOT EXISTS call_phases(seq INTEGER PRIMARY KEY AUTOINCREMENT,
            call_id TEXT NOT NULL,phase TEXT NOT NULL,state TEXT,source TEXT NOT NULL,
            owner_token INTEGER NOT NULL,fence INTEGER NOT NULL,created REAL NOT NULL);
        '''
        if not windows_stdio:
            self.db.executescript('PRAGMA journal_mode=WAL;\n' + schema)
        from work_memory import SCHEMA as WORK_MEMORY_SCHEMA, OUTBOX_MIGRATION
        if windows_stdio:
            # WAL was verified above. Group the unchanged startup DDL so a
            # fresh FULL-synchronous database needs one durable DDL commit,
            # not one per table/index. A failure closes and rolls back the DB.
            self.db.executescript('BEGIN IMMEDIATE;\n' + schema + '\n' + WORK_MEMORY_SCHEMA + '\nCOMMIT;')
        else:
            self.db.executescript(WORK_MEMORY_SCHEMA)
        # Additive migration: retain all old calls, IDs, results and events.
        with self.transaction() as db:
            # Old calls have neither a recorded dispatch revision nor a coding
            # pass; NULL must stay unverified rather than being inferred later.
            for table, columns in {'tasks': {'owner_token': 'INTEGER NOT NULL DEFAULT 0', 'fence': 'INTEGER NOT NULL DEFAULT 0', 'tag': "TEXT NOT NULL DEFAULT ''", 'project': "TEXT NOT NULL DEFAULT ''", 'scope': "TEXT NOT NULL DEFAULT ''"},
                                   'calls': {'owner_token': 'INTEGER NOT NULL DEFAULT 0', 'fence': 'INTEGER NOT NULL DEFAULT 0',
                                              'phase': "TEXT NOT NULL DEFAULT 'LEGACY_UNCLASSIFIED'",
                                              'task_revision': 'INTEGER', 'coding_test_pass': 'TEXT'},
                                   'sessions': {'scope': "TEXT NOT NULL DEFAULT ''", 'project': "TEXT NOT NULL DEFAULT ''", 'summary_version': 'INTEGER NOT NULL DEFAULT 0'},
                                   'suggestions': {'project': "TEXT NOT NULL DEFAULT ''"},
                                   'work_memory_outbox_v1': OUTBOX_MIGRATION}.items():
                existing = {r['name'] for r in db.execute('PRAGMA table_info(' + table + ')')}
                for name, declaration in columns.items():
                    if name not in existing:
                        db.execute('ALTER TABLE ' + table + ' ADD COLUMN ' + name + ' ' + declaration)
            # Old compressed prose can have truncated protection markers.
            # Keep its exact bytes privately for recovery, but detach it from
            # model context; neither old nor ordinary user data is destroyed.
            db.execute('CREATE TABLE IF NOT EXISTS session_summary_legacy_v1(session_id TEXT PRIMARY KEY,project TEXT NOT NULL,summary TEXT NOT NULL,updated REAL NOT NULL)')
            db.execute("INSERT OR IGNORE INTO session_summary_legacy_v1 SELECT id,project,summary,updated FROM sessions WHERE summary_version=0 AND summary!=''")
            db.execute("UPDATE sessions SET summary='',summary_version=1 WHERE summary_version=0")
            db.execute('CREATE INDEX IF NOT EXISTS events_work_evidence ON events(task_id,kind,seq)')
            # Match ledger lookups to their predicates and ordering, not to the
            # total history size. All indexes are additive for existing DBs;
            # project-bearing columns above must exist before creating them.
            for statement in (
                'CREATE INDEX IF NOT EXISTS events_session_seq ON events(session_id,seq)',
                'CREATE INDEX IF NOT EXISTS events_session_kind_seq ON events(session_id,kind,seq)',
                'CREATE INDEX IF NOT EXISTS tasks_session_created ON tasks(session_id,created)',
                'CREATE INDEX IF NOT EXISTS tasks_session_project ON tasks(session_id,project)',
                "CREATE INDEX IF NOT EXISTS tasks_active_session_created ON tasks(session_id,created) WHERE state NOT IN ('COMPLETED','FAILED','CANCELLED')",
                'CREATE INDEX IF NOT EXISTS tasks_state_project_created ON tasks(state,project,created)',
                'CREATE INDEX IF NOT EXISTS tasks_project_updated ON tasks(project,updated)',
                'CREATE INDEX IF NOT EXISTS calls_task_created ON calls(task_id,created)',
                'CREATE INDEX IF NOT EXISTS calls_state ON calls(state)',
                "CREATE INDEX IF NOT EXISTS work_memory_ready_order ON work_memory_outbox_v1(event_seq,project,next_attempt) WHERE state='PENDING'",
                'CREATE INDEX IF NOT EXISTS call_phases_call_seq ON call_phases(call_id,seq)',
                'CREATE INDEX IF NOT EXISTS interests_task_created ON interests(task_id,created)',
                'CREATE INDEX IF NOT EXISTS interests_unchecked ON interests(created,task_id) WHERE excluded=0 AND checked=0',
                'CREATE INDEX IF NOT EXISTS suggestions_task_created ON suggestions(task_id,created,id)',
                'CREATE INDEX IF NOT EXISTS suggestions_pending_task ON suggestions(task_id,created,id) WHERE delivered IS NULL',
                'CREATE INDEX IF NOT EXISTS suggestions_event_project ON suggestions(project,task_id COLLATE NOCASE,created,id)',
                'CREATE INDEX IF NOT EXISTS suggestions_pending_event ON suggestions(project,task_id COLLATE NOCASE,created,id) WHERE delivered IS NULL',
            ):
                db.execute(statement)

    @contextmanager
    def dispatch_lock(self):
        """Takeover waits for a live adapter boundary; process death releases it."""
        with exclusive_lock(self.root/'dispatch.lock'):
            yield

    def activate_executor(self):
        if self.executor_token is not None:
            return self.executor_token
        with self.dispatch_lock(), self.transaction() as db:
            row = db.execute("SELECT value FROM meta WHERE key='executor_token'").fetchone()
            token = int(row['value']) + 1 if row else 1
            db.execute("INSERT INTO meta VALUES('executor_token',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (str(token),))
        self.executor_token = token
        return token

    def assert_executor(self, db):
        if self.executor_token is not None:
            row = db.execute("SELECT value FROM meta WHERE key='executor_token'").fetchone()
            if row is None or int(row['value']) != self.executor_token:
                raise ValueError('EXECUTOR_FENCED')

    def executor_valid(self):
        with self.lock:
            try:
                self.assert_executor(self.db)
                return self.executor_token is not None
            except ValueError:
                return False

    def assert_claim(self, db, claim, *, running=True, revision=True):
        self.assert_executor(db)
        try:
            claim_snapshot = snapshot(claim)
        except (KeyError, TypeError, IndexError) as exc:
            raise ValueError('TASK_FENCED') from exc
        row = db.execute('SELECT * FROM tasks WHERE id=?', (claim_snapshot['id'],)).fetchone()
        if row is None or self.executor_token is None:
            raise ValueError('TASK_FENCED')
        require_claim(snapshot(row), claim_snapshot, self.project, self.executor_token,
                      running, revision, self.lifecycle_pipe)

    def transition_task_db(self, db, before, operation, state, *, observation=None, **fields):
        """CAS lifecycle and metadata in the existing caller transaction.

        The selected backend constructs the transition, never writes SQLite or dispatches.
        The old row is scope-bound and the committed row is verified before
        allowing the caller to write events/receipts in the same transaction.
        """
        if not set(fields) <= {'answer', 'completion', 'steps', 'elapsed', 'direct', 'tag', 'scope'}:
            raise ValueError('INVALID_TASK_UPDATE')
        old = snapshot(before)
        if old['project'] != self.project or self.executor_token is None:
            raise ValueError('TASK_FENCED')
        if self.lifecycle != 'python' and db.execute('SELECT 1 FROM sessions WHERE id=? AND project!=?',
                                                      (old['session_id'], self.project)).fetchone():
            raise ValueError('SESSION_PROJECT_MISMATCH')
        after = select_transition(self.lifecycle, operation, old, state, self.executor_token,
                                  observation, self.lifecycle_pipe)
        update = {**fields, 'state': after['state'], 'revision': after['revision'],
                  'owner_token': after['owner_token'], 'fence': after['fence'],
                  'updated': self.clock()}
        cols = tuple(old)
        cursor = db.execute('UPDATE tasks SET ' + ','.join(k+'=?' for k in update)
                            + ' WHERE ' + ' AND '.join(k+'=?' for k in cols),
                            (*update.values(), *(old[k] for k in cols)))
        if cursor.rowcount != 1:
            raise ValueError('TASK_FENCED')
        actual = db.execute('SELECT * FROM tasks WHERE id=? AND project=?',
                            (old['id'], self.project)).fetchone()
        if actual is None or snapshot(actual) != after:
            raise ValueError('INVALID_TASK_TRANSITION')
        return dict(actual)

    def claim_task(self, ident):
        with self.transaction() as db:
            row = db.execute('SELECT * FROM tasks WHERE id=? AND project=?', (ident,self.project)).fetchone()
            if not row or row['state'] != 'QUEUED':
                return None
            return self.transition_task_db(db, row, 'claim', 'RUNNING')

    def owns(self, claim, *, running=True, revision=True):
        try:
            with self.lock:
                self.assert_claim(self.db, claim, running=running, revision=revision)
            return True
        except ValueError:
            return False

    @contextmanager
    def transaction(self, claim=None, *, running=True, revision=True):
        with self.lock:
            self.db.execute('BEGIN IMMEDIATE')
            try:
                self.assert_executor(self.db)
                if claim is not None:
                    self.assert_claim(self.db, claim, running=running, revision=revision)
                yield self.db
                self.db.execute('COMMIT')
            except BaseException:
                self.db.execute('ROLLBACK')
                raise

    def row(self, sql, args=()):
        with self.lock:
            row = self.db.execute(sql, args).fetchone()
            return dict(row) if row else None

    def rows(self, sql, args=()):
        with self.lock:
            return [dict(r) for r in self.db.execute(sql, args).fetchall()]

    @staticmethod
    def _project_id(value):
        import re
        raw = str(value if value is not None else os.getenv('RIO_PROJECT_ID', 'rio') or 'rio').strip()
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}', raw):
            raise ValueError('INVALID_PROJECT')
        return raw

    def _ensure_session_row(self, ident, query):
        row = self.row(query, (ident,))
        if not row:
            with self.transaction() as db:
                db.execute('INSERT OR IGNORE INTO sessions(id,messages,updated,project,summary_version) VALUES(?,?,?,?,1)', (ident, '[]', self.clock(), self.project))
            row = self.row(query, (ident,))
        if row['project'] != self.project:
            raise ValueError('SESSION_PROJECT_MISMATCH')
        return row

    def session_project(self, ident):
        # Same binding and create-on-first-use rules, without reading private
        # context or re-deriving legacy tags on authority-only paths.
        return self._ensure_session_row(ident, 'SELECT project FROM sessions WHERE id=?')['project']

    def session(self, ident, *, enrich_legacy=True):
        row = self._ensure_session_row(ident, 'SELECT * FROM sessions WHERE id=?')
        messages = json.loads(row['messages'])
        if not enrich_legacy:
            # Callers that only use browser/scope data need no legacy proof scan.
            return {**row, 'messages': messages, 'browser': json.loads(row['browser'])}
        # Upgrade-time legacy messages may lack a work tag. The authoritative
        # task/event history can identify work which later produced tool calls.
        from work_memory import meaningful_task, work_context_requested
        texts = [m.get('content') for m in messages if isinstance(m,dict) and isinstance(m.get('content'),str) and m.get('content')]
        placeholders=','.join('?' for _ in texts)
        proofs = self.rows("SELECT t.request,t.completion,t.answer,EXISTS(SELECT 1 FROM calls c WHERE c.task_id=t.id) AS has_calls FROM tasks t WHERE session_id=? AND project=? AND (t.request IN ("+placeholders+") OR t.completion IN ("+placeholders+") OR t.answer IN ("+placeholders+"))", (ident,self.project,*texts,*texts,*texts)) if texts else []
        protected = {str(value) for t in proofs if meaningful_task(t['request'], bool(t['has_calls'])) for value in (t['request'], t['completion'],t['answer']) if value}
        for message in messages:
            if isinstance(message,dict) and (message.get('content') in protected or (message.get('role')=='user' and work_context_requested(message.get('content','')))):
                message['tag']='work'
        return {**row, 'messages': messages, 'browser': json.loads(row['browser'])}

    def append_turn(self, ident, role, content, *, task_id=None):
        if role not in {'user', 'assistant'}:
            raise ValueError('INVALID_ROLE')
        with self.transaction() as db:
            return self.append_turn_db(db, ident, role, content, task_id=task_id)

    def append_turn_db(self, db, ident, role, content, *, reply_tag=None, task_id=None):
        row = db.execute('SELECT messages,summary,scope FROM sessions WHERE id=? AND project=?', (ident,self.project)).fetchone()
        if row is None: raise ValueError('SESSION_PROJECT_MISMATCH')
        messages = json.loads(row['messages'])
        summary = row['summary']
        scope = row['scope'] or ''
        from rio_model_routing import next_nas_scope, protected_turn_requested, turn_tag
        text = safe_text(content, 8000)

        def inferred_tag(item, prior_users):
            item_content = str(item.get('content', ''))
            from work_memory import work_context_requested
            if item.get('role') == 'user' and work_context_requested(item_content):
                return 'work'
            if not protected_turn_requested(item_content, prior_users):
                return ''
            return (
                'scope'
                if protected_turn_requested(item_content, prior_users, local_only=False)
                else 'memory'
            )

        previous_tag = ''
        if messages and isinstance(messages[-1], dict):
            previous_tag = str(messages[-1].get('tag') or '')
        if role == 'user':
            from work_memory import work_context_requested
            if work_context_requested(text):
                tag = 'work'
            else:
                tag = turn_tag(text, scope, role='user', previous_tag=previous_tag)
            scope = next_nas_scope(scope, text)
        elif reply_tag is not None:
            tag = str(reply_tag)
        else:
            # Pair the reply with the oldest unanswered user turn. Queued
            # requests can place another user turn after the one being answered.
            pending = []
            prior_users = []
            for item in messages:
                if not isinstance(item, dict):
                    continue
                if item.get('role') == 'user':
                    item_content = str(item.get('content', ''))
                    item_tag = item.get('tag') or inferred_tag(item, prior_users)
                    prior_users.append(item_content)
                    pending.append(str(item_tag or ''))
                elif item.get('role') == 'assistant' and pending:
                    pending.pop(0)
            tag = pending[0] if pending else ''
            if not tag and messages and isinstance(messages[-1], dict) and messages[-1].get('role') == 'user':
                tag = previous_tag
        if role == 'assistant' and tag == 'work' and task_id:
            for previous in messages:
                if previous.get('task_id') == task_id:
                    previous['tag']='work'
        message = {'role': role, 'content': text}
        if task_id:
            message['task_id'] = task_id
        if tag:
            message['tag'] = tag
        messages.append(message)
        if len(messages) > 12:
            # Extractive context never alters the separate authority ledgers.
            older = messages[:-12]
            prior_users = []
            lines = []
            protected_reply = ''
            tail = summary.rstrip().splitlines()[-1] if summary.strip() else ''
            for name in ('scope', 'work', 'memory', 'protected'):
                if f'[{name}]' in tail:
                    protected_reply = name
                    break
            if not protected_reply and tail.startswith('user: '):
                tail_text = tail[len('user: '):]
                if protected_turn_requested(tail_text, [], local_only=False):
                    protected_reply = 'scope'
                elif protected_turn_requested(tail_text, [], local_only=True):
                    protected_reply = 'memory'
            for message in older:
                content = str(message.get('content', ''))
                tag = message.get('tag')
                if message.get('role') == 'user':
                    if not tag:
                        tag = inferred_tag(message, prior_users)
                    prior_users.append(content)
                    protected_reply = tag if tag in {'scope', 'memory', 'work', 'protected'} else ''
                elif not tag:
                    # Untagged answers inherit the protection of the question
                    # they answered instead of guessing from their own prose.
                    tag = protected_reply
                # Never put protected work payloads or unresolved queued
                # task turns into derived model history. A marker is enough.
                unresolved = bool(message.get('task_id') and db.execute(
                    "SELECT 1 FROM tasks WHERE id=? AND state IN ('RUNNING','QUEUED','WAITING_INPUT','PAUSED','UNKNOWN')", (message['task_id'],)).fetchone())
                if tag == 'work' or unresolved:
                    line = message['role'] + ': (로컬 작업 문맥 생략)'
                    tag = 'work'
                else:
                    flat = ' '.join(content.split())
                    line = message['role'] + ': ' + flat[:120]
                if tag in {'scope', 'memory', 'work'}:
                    line += f' [{tag}]'
                elif tag:
                    line += ' [protected]'
                lines.append(line)
            # Truncate only at whole-record boundaries, not inside a
            # protected marker or payload line.
            combined = (summary + '\n' + '\n'.join(lines)).splitlines()
            while combined and len('\n'.join(combined)) > 800:
                combined.pop(0)
            summary = '\n'.join(combined)
            messages = messages[-12:]
        db.execute('UPDATE sessions SET messages=?,summary=?,scope=?,updated=? WHERE id=?',
                   (encoded(messages), summary, scope, self.clock(), ident))
        return tag

    def browser(self, ident, value, *, claim=None):
        with self.transaction(claim, running=False, revision=False) as db:
            if claim is not None and claim['session_id'] != ident:
                raise ValueError('SESSION_PROJECT_MISMATCH')
            cursor = db.execute('UPDATE sessions SET browser=? WHERE id=? AND project=?',
                                (encoded(value), ident, self.project))
            if cursor.rowcount != 1:
                raise ValueError('SESSION_PROJECT_MISMATCH')

    def event(self, session, task, kind, payload, *, claim=None):
        with self.transaction(claim) as db:
            if claim is not None and (claim['id'] != task or claim['session_id'] != session):
                raise ValueError('TASK_FENCED')
            session_row = db.execute('SELECT project FROM sessions WHERE id=?', (session,)).fetchone()
            if session_row is not None and session_row['project'] != self.project:
                raise ValueError('SESSION_PROJECT_MISMATCH')
            if task is not None:
                row = db.execute('SELECT 1 FROM tasks WHERE id=? AND session_id=? AND project=?',
                                 (task,session,self.project)).fetchone()
                if row is None:
                    raise ValueError('TASK_NOT_FOUND')
            db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                       (task, session, kind, encoded(payload), self.clock()))

    def events(self, session, after=0):
        return [{**r, 'payload': json.loads(r['payload'])} for r in self.rows(
            'SELECT e.* FROM events e JOIN sessions s ON s.id=e.session_id WHERE e.session_id=? AND s.project=? AND e.seq>? ORDER BY e.seq LIMIT 100', (session, self.project, after))]

    def create_task(self, session, request, *, direct=False, tag='', ident=None, record_turn=False, exact=False):
        with self.transaction() as db:
            ident=self.create_task_db(db,session,request,direct=direct,tag=tag,ident=ident,record_turn=record_turn,exact=exact)
        return self.task(ident, session)

    def create_task_db(self, db, session, request, *, direct=False, tag='', ident=None, record_turn=False, exact=False):
        """Reserve a task inside the caller's transaction (Bridge consumes approval here)."""
        ident = ident or uuid.uuid4().hex
        now = self.clock()
        if db.execute("SELECT COUNT(*) FROM tasks WHERE state IN ('QUEUED','RUNNING')").fetchone()[0] >= 16:
            raise ValueError('TASK_QUEUE_FULL')
        session_row = db.execute('SELECT project FROM sessions WHERE id=?', (session,)).fetchone()
        if session_row and session_row['project'] != self.project: raise ValueError('SESSION_PROJECT_MISMATCH')
        project = self.project
        if record_turn:
            tag = self.append_turn_db(db,session,'user',request,task_id=ident)
        task_scope = db.execute('SELECT scope FROM sessions WHERE id=? AND project=?', (session,project)).fetchone()
        stored = request if exact else safe_text(request, 2000)
        db.execute('INSERT INTO tasks(id,session_id,request,completion,state,created,updated,direct,tag,project,scope) VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                   (ident, session, stored, stored, 'QUEUED', now, now, int(direct), str(tag or ''), project, task_scope['scope'] if task_scope else ''))
        if record_turn:
            db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                       (ident,session,'TASK_QUEUED',encoded({'id':ident, **({'coding_binding':fingerprint(request)} if exact else {})}),now))
        return ident

    def task(self, ident, session=None):
        row = self.row('SELECT * FROM tasks WHERE id=?', (ident,))
        if row is None or row['project'] != self.project or (session is not None and row['session_id'] != session):
            raise ValueError('TASK_NOT_FOUND')
        return row

    def update_task(self, ident, *, claim=None, running=True, **values):
        if not set(values) <= {'state', 'steps', 'elapsed', 'revision', 'answer', 'completion', 'direct', 'tag'}:
            raise ValueError('INVALID_TASK_UPDATE')
        values['updated'] = self.clock()
        with self.transaction(claim, running=running) as db:
            if claim is not None and claim['id'] != ident:
                raise ValueError('TASK_FENCED')
            row = db.execute('SELECT * FROM tasks WHERE id=? AND project=?', (ident,self.project)).fetchone()
            if row is None:
                raise ValueError('TASK_NOT_FOUND')
            # Bridge terminal writes use the same lifecycle CAS as Core.
            if claim is not None and 'state' in values:
                state = values.pop('state')
                values.pop('updated')
                self.transition_task_db(db,row,'finish',state,**values)
            else:
                db.execute('UPDATE tasks SET ' + ','.join(k + '=?' for k in values) + ' WHERE id=? AND project=?',
                           (*values.values(), ident, self.project))

    def calls(self, ident):
        return [{**r, 'args': json.loads(r['args']), 'result': json.loads(r['result']) if r['result'] else None}
                for r in self.rows('SELECT c.* FROM calls c JOIN tasks t ON t.id=c.task_id '
                                   'WHERE c.task_id=? AND t.project=? ORDER BY c.created,c.rowid',
                                   (ident,self.project))]

    def interrupted(self):
        with self.transaction() as db:
            db.execute("UPDATE calls SET state='UNKNOWN' WHERE state IN ('IN_FLIGHT','PREPARED') "
                       "AND task_id IN (SELECT id FROM tasks WHERE project=?)", (self.project,))
            rows = db.execute("SELECT * FROM tasks WHERE project=? AND state IN ('RUNNING','QUEUED')",
                              (self.project,)).fetchall()
            for row in rows:
                self.transition_task_db(db, row, 'recover', 'PAUSED')

    def close(self):
        with self.lock:
            self._resources.close()
