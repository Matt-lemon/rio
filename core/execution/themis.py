"""Bridge-owned intent approvals. Core can propose; only the operator can decide."""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
from dataclasses import dataclass

from . import coding, media_commands
from .pc_power import BLOCKS, changed_power_scope
from .themis_policy import APPROVAL_TTL as TTL, approval_class, direct_rule_scope
from .types import ToolResult, encoded, fingerprint, safe_text

MAX_PENDING = 32
ISSUES_PER_MINUTE = 16
MAX_RULES = 128


@dataclass(frozen=True)
class Permit:
    digest: str
    challenge: str | None = None
    reviewer: str | None = None
    rule_id: str | None = None
    remember: bool = False


class Themis:
    def __init__(self, store, catalog, source):
        self.store, self.catalog, self.source = store, catalog, source
        with store.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS themis_intents '
                '(id TEXT PRIMARY KEY,session TEXT NOT NULL,request TEXT NOT NULL,'
                'canonical TEXT NOT NULL,digest TEXT NOT NULL,source TEXT NOT NULL,'
                'state TEXT NOT NULL,created REAL NOT NULL,expires REAL NOT NULL,nonce_hash TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS themis_events '
                '(seq INTEGER PRIMARY KEY AUTOINCREMENT,id TEXT NOT NULL,kind TEXT NOT NULL,'
                'created REAL NOT NULL,actor_uid INTEGER,digest TEXT NOT NULL)')
            db.execute('CREATE INDEX IF NOT EXISTS themis_created ON themis_intents(created)')
            # Pre-stage withdrawals have a zero-duration, terminal fence in
            # the original table for rollback compatibility. They were never
            # admitted. Keep their audit and ID, but bound the admission scan
            # independently of any number of such fences.
            db.execute("CREATE INDEX IF NOT EXISTS themis_stage_created "
                       "ON themis_intents(created) "
                       "WHERE NOT (state='CANCELLED' AND created=expires)")
            # Keep the durable audit/ID ledger intact; admission and idle
            # polling must not scan all previously finalized requests.
            db.execute("CREATE INDEX IF NOT EXISTS themis_pending_expires "
                       "ON themis_intents(expires) WHERE state='PENDING'")
            # A Core request can be stopped after its IPC boundary but before
            # staging. Retain an immutable key fence for that arrival order.
            db.execute('CREATE TABLE IF NOT EXISTS themis_stop_requests '
                       '(id TEXT PRIMARY KEY,session TEXT NOT NULL,revision TEXT NOT NULL,created REAL NOT NULL)')
            db.execute('CREATE TABLE IF NOT EXISTS themis_review_audit ('
                       'event_seq INTEGER PRIMARY KEY,review_session TEXT,rule_id TEXT)')
            db.execute('CREATE TABLE IF NOT EXISTS themis_rules ('
                       'id TEXT PRIMARY KEY,scope TEXT NOT NULL,created REAL NOT NULL,'
                       'created_by INTEGER NOT NULL,request_id TEXT NOT NULL,revoked REAL)')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS themis_active_scope ON themis_rules(scope) WHERE revoked IS NULL')
            # Older Bridges interpret every themis_rules row as an allow, even after rollback.
            db.execute('CREATE TABLE IF NOT EXISTS themis_denials ('
                       'id TEXT PRIMARY KEY,scope TEXT NOT NULL,created REAL NOT NULL,'
                       'created_by INTEGER NOT NULL,request_id TEXT NOT NULL,revoked REAL)')
            db.execute('CREATE UNIQUE INDEX IF NOT EXISTS themis_denied_scope ON themis_denials(scope) WHERE revoked IS NULL')
            # Older reviewed Bridges only check themis_intents for duplicate
            # IDs. Backfill terminal fences for any earlier stop-only records.
            for stopped in db.execute(
                    'SELECT s.* FROM themis_stop_requests s LEFT JOIN themis_intents i ON i.id=s.id '
                    'WHERE i.id IS NULL').fetchall():
                self._reserve_stopped_id(db, stopped)
            # An older Bridge might already have restaged a withdrawn ID. Do
            # not permit it after this release starts; preserve its audit.
            for row in db.execute("SELECT i.* FROM themis_intents i JOIN themis_stop_requests s "
                                  "ON s.id=i.id WHERE i.state='PENDING'").fetchall():
                db.execute("UPDATE themis_intents SET state='CANCELLED',nonce_hash=NULL WHERE id=?",(row['id'],))
                self.event(db,row,'CORE_CANCELLED_AFTER_ROLLBACK')
            # An in-flight decision may have rolled back when the Bridge died.
            # Preserve the request and deadline, but require a fresh review.
            # Private media is stricter: no review of a proposal from a prior
            # Bridge instance, even while its original deadline is live.
            for row in db.execute("SELECT * FROM themis_intents WHERE state='PENDING' AND expires>?",
                                  (self.store.clock(),)).fetchall():
                scope = json.loads(row['canonical'])
                if scope.get('name') in media_commands.NAMES and scope.get('media_project')==fingerprint(self.store.project):
                    db.execute("UPDATE themis_intents SET state='CANCELLED',nonce_hash=NULL WHERE id=?", (row['id'],))
                    self.event(db, row, 'MEDIA_CANCELLED_ON_RESTART')
            for row in db.execute("SELECT id,digest FROM themis_intents WHERE state='PENDING' AND nonce_hash IS NOT NULL").fetchall():
                db.execute('UPDATE themis_intents SET nonce_hash=NULL WHERE id=?', (row['id'],))
                self.event(db, row, 'REVIEW_RESET')

    @staticmethod
    def _stop_fence(stopped):
        # No call arguments or approval authority have arrived. The canonical
        # sentinel is explicitly a withdrawal, not an invented tool request.
        request = {'op':'intent.cancel','session':stopped['session'],'request_id':stopped['id'],
                   'revision':stopped['revision'],'original_request':''}
        canonical = {'name':'core.intent.cancelled','arguments':{},'revision':stopped['revision'],
                     'origin':{'path':'core-bridge','user_uid':None},'withdrawn_before_stage':True}
        return request, canonical, fingerprint({'request':request,'canonical':canonical})

    def _reserve_stopped_id(self, db, stopped):
        request, canonical, digest = self._stop_fence(stopped)
        db.execute("INSERT INTO themis_intents VALUES(?,?,?,?,?,?,'CANCELLED',?,?,NULL)",
                   (stopped['id'],stopped['session'],encoded(request),encoded(canonical),
                    digest,self.source,stopped['created'],stopped['created']))
        self.event(db,{'id':stopped['id'],'digest':digest},'CORE_CANCELLED_BEFORE_STAGE')

    def canonical(self, request, tool, origin):
        return {'name': tool['name'], 'arguments': request['args'], 'revision': tool['revision'],
                'package_hash': tool.get('package_hash'), 'code_revision': self.source,
                'effect': self.catalog.effect(tool, request['args']),
                'risk': approval_class(self.catalog, tool, request['args']),
                'target_binding': tool.get('target_binding'), 'origin': origin,
                **({'artifact_sha256':tool['artifact_sha256']} if tool['name']==coding.NAME else {}),
                **({'media_project':fingerprint(self.store.project), 'media_session':request['session'],
                    'artifact_sha256':tool['artifact_sha256']} if tool['name'] in media_commands.NAMES else {}),
                **({'power_route': tool['power_route']} if 'power_route' in tool else {})}

    def event(self, db, row, kind, actor=None, *, reviewer=None, rule_id=None):
        event = db.execute('INSERT INTO themis_events(id,kind,created,actor_uid,digest) VALUES(?,?,?,?,?)',
                           (row['id'], kind, self.store.clock(), actor, row['digest']))
        if reviewer is not None or rule_id is not None:
            db.execute('INSERT INTO themis_review_audit VALUES(?,?,?)', (event.lastrowid, reviewer, rule_id))

    def row(self, session, key):
        if session is not None and (not isinstance(session, str) or not re.fullmatch('[a-f0-9]{32}', session)):
            raise ValueError('INVALID_SESSION')
        if not isinstance(key, str) or not re.fullmatch('[A-Za-z0-9_-]{8,100}', key):
            raise ValueError('INVALID_REQUEST_ID')
        row = self.store.row('SELECT * FROM themis_intents WHERE id=?', (key,))
        if row is None:raise ValueError('APPROVAL_NOT_FOUND')
        if session is not None and row['session'] != session:raise ValueError('APPROVAL_SESSION_MISMATCH')
        if not self.visible(row):raise ValueError('APPROVAL_NOT_FOUND')
        return row

    def visible(self,row):
        scope = json.loads(row['canonical'])
        return (scope.get('name') not in media_commands.NAMES or
                scope.get('media_project')==fingerprint(self.store.project))

    def live(self, row):
        return row['source'] == self.source and row['created'] <= self.store.clock() < row['expires']

    def close_stale(self, row, *, force=False):
        if row['state'] != 'PENDING':
            return row
        if force or not self.live(row):
            state = 'SCOPE_CHANGED' if row['source'] != self.source else 'EXPIRED'
        else:
            canonical = json.loads(row['canonical'])
            state = changed_power_scope(canonical)
            if canonical.get('name')==coding.NAME:
                try:
                    bound = self.coding_bound(row,json.loads(row['request']),canonical)
                except (ValueError, TypeError):
                    bound = False
                if not bound:
                    state = 'SCOPE_CHANGED'
            if canonical.get('name') in media_commands.NAMES:
                try:
                    self.checked(row)
                except (ValueError, TypeError, KeyError):
                    state = 'SCOPE_CHANGED'
        if state:
            with self.store.transaction() as db:
                changed=db.execute("UPDATE themis_intents SET state=?,nonce_hash=NULL WHERE id=? AND state='PENDING'",(state,row['id']))
                if changed.rowcount:self.event(db,row,state)
            return self.row(row['session'],row['id'])
        return row

    def stage(self, request, tool, origin=None):
        origin = origin or {'path': 'core-bridge', 'user_uid': None}
        if tool['name']==coding.NAME and (not coding.exact_call(request) or origin!={'path':'core-bridge','user_uid':None}):
            raise ValueError('APPROVAL_SCOPE_CHANGED')
        if tool['name'] in media_commands.NAMES and (
                media_commands.parse(request.get('original_request')) != (tool['name'],request['args'])
                or origin != {'path':'core-bridge','user_uid':None}):
            raise ValueError('APPROVAL_SCOPE_CHANGED')
        canonical = self.canonical(request, tool, origin)
        body = encoded(request)
        if len(body.encode()) > 8192:raise ValueError('APPROVAL_REQUEST_LIMIT')
        digest = fingerprint({'request': request, 'canonical': canonical})
        with self.store.transaction() as db:
            old = db.execute('SELECT * FROM themis_intents WHERE id=?', (request['request_id'],)).fetchone()
            stopped = db.execute('SELECT * FROM themis_stop_requests WHERE id=?',
                                 (request['request_id'],)).fetchone()
            if stopped and (origin != {'path':'core-bridge','user_uid':None}
                    or stopped['session'] != request['session'] or stopped['revision'] != request['revision']):
                raise ValueError('APPROVAL_ID_CONFLICT')
            if old:
                if old['digest'] != digest:
                    if (not stopped or old['state']!='CANCELLED'
                            or old['digest']!=self._stop_fence(stopped)[2]):
                        raise ValueError('APPROVAL_ID_CONFLICT')
                    # Bind the first delayed call to its real digest for
                    # subsequent replay checks. Never reopen the fence. The
                    # prior stop event retains its independently hashed proof.
                    db.execute('UPDATE themis_intents SET request=?,canonical=?,digest=?,source=? '
                               'WHERE id=?',
                               (body,encoded(canonical),digest,self.source,request['request_id']))
                    self.event(db,{'id':request['request_id'],'digest':digest},'CANCELLED_STAGE_IGNORED')
            else:
                now = self.store.clock()
                # Retained history is an audit and replay-prevention ledger,
                # not a live queue. Never evict it to make room for a new ID.
                # Pending and rate bounds still apply transactionally.
                pending = db.execute("SELECT COUNT(*) FROM themis_intents WHERE state='PENDING' AND expires>?", (now,)).fetchone()[0]
                # Only the zero-duration terminal marker written by
                # _reserve_stopped_id is excluded. A genuinely staged
                # request still counts after denial, expiry or cancellation.
                # Force the partial index even when SQLite has no statistics;
                # cap the count at the admission threshold.
                recent = db.execute("SELECT COUNT(*) FROM (SELECT 1 FROM themis_intents "
                                    "INDEXED BY themis_stage_created WHERE "
                                    "NOT (state='CANCELLED' AND created=expires) "
                                    "AND created>? LIMIT ?)",
                                    (now-60,ISSUES_PER_MINUTE)).fetchone()[0]
                if pending >= MAX_PENDING or recent >= ISSUES_PER_MINUTE:
                    raise ValueError('APPROVAL_QUEUE_LIMIT')
                mode = tool.get('power_route', {}).get('mode')
                state = 'CANCELLED' if stopped else mode if mode in BLOCKS else 'PENDING'
                db.execute('INSERT INTO themis_intents VALUES(?,?,?,?,?,?,?,?,?,NULL)',
                           (request['request_id'], request['session'], body, encoded(canonical),
                            digest, self.source, state, now, now+TTL))
                self.event(db, {'id': request['request_id'], 'digest': digest},
                           'PROPOSED' if state == 'PENDING' else state)
        return self.status(request['session'], request['request_id'])

    def cancel_core_intent(self, session, key, revision):
        # Core may withdraw its own proposal, but cannot authorize or revoke
        # a direct operator request. The same DB transaction serializes this
        # decision with consume(), independently of the live dispatch lock.
        if not isinstance(session, str) or not re.fullmatch('[a-f0-9]{32}', session):
            raise ValueError('INVALID_SESSION')
        if not isinstance(key, str) or not re.fullmatch('[A-Za-z0-9_-]{8,100}', key):
            raise ValueError('INVALID_REQUEST_ID')
        if not isinstance(revision, str) or not re.fullmatch('[a-f0-9]{64}', revision):
            raise ValueError('INVALID_REVISION')
        with self.store.transaction() as db:
            row = db.execute('SELECT * FROM themis_intents WHERE id=?',(key,)).fetchone()
            if row:
                saved = json.loads(row['canonical'])
                if (not self.visible(row) or row['session'] != session or saved.get('revision') != revision
                        or saved.get('origin') != {'path':'core-bridge','user_uid':None}):
                    raise ValueError('APPROVAL_NOT_FOUND')
                if row['state'] == 'PENDING':
                    db.execute("UPDATE themis_intents SET state='CANCELLED',nonce_hash=NULL WHERE id=?",(key,))
                    self.event(db,row,'CORE_CANCELLED')
                    return 'REVOKED'
                if row['state'] in BLOCKS or row['state'] in {'DENIED','EXPIRED','SCOPE_CHANGED','CANCELLED'}:
                    return 'REVOKED'
                # CONSUMED can mean anything from pre-send crash to success;
                # no further dispatch, replay or cancellation is authorized.
                return 'DISPATCH_UNCERTAIN'
            if db.execute('SELECT 1 FROM bridge_calls WHERE request_id=?',(key,)).fetchone():
                return 'DISPATCH_UNCERTAIN'
            old = db.execute('SELECT * FROM themis_stop_requests WHERE id=?',(key,)).fetchone()
            if old and (old['session'] != session or old['revision'] != revision):
                raise ValueError('APPROVAL_NOT_FOUND')
            if not old:
                old={'id':key,'session':session,'revision':revision,'created':self.store.clock()}
                db.execute('INSERT INTO themis_stop_requests VALUES(?,?,?,?)',
                           (key,session,revision,old['created']))
            # Persist a rollback-readable terminal ID at the same boundary as
            # the stop record. An older Bridge cannot restage it as PENDING.
            self._reserve_stopped_id(db, old)
            return 'REVOKED'

    def status(self, session, key):
        row = self.close_stale(self.row(session, key))
        if row['state'] in BLOCKS:
            return ToolResult('REJECTED', BLOCKS[row['state']],
                              {'approval_required': False, 'approval_pending': False, 'commands_sent': 0},
                              key, code=row['state'])
        pending = row['state'] == 'PENDING' and self.live(row)
        rejected = row['state'] in {'DENIED','EXPIRED','SCOPE_CHANGED','CANCELLED'}
        canonical = json.loads(row['canonical'])
        follow = (pending and canonical.get('name') == 'pc.wake'
                  and canonical.get('origin', {}).get('path') == 'core-bridge')
        message = ('메인 PC 켜기 요청을 디케에 보냈어. 승인 전에는 전원 명령을 보내지 않아. 승인창이나 운영자 콘솔의 /approvals에서 확인해 줘.'
                   if follow else '사용자 승인이 필요해. 운영자 rio-main에서 /approve '+key+'로 확인할 수 있어.')
        return ToolResult('REJECTED' if rejected else 'UNKNOWN',
            message if pending
            else {'EXPIRED': '승인 요청이 만료됐어.', 'DENIED': '운영자가 거절했어.',
                  'SCOPE_CHANGED': '승인 요청의 대상, 권한 또는 실행 버전이 달라졌어.',
                  'CANCELLED': '원래 작업의 승인 요청이 철회됐어.'}.get(row['state'], '기존 실행 결과를 확인해야 해.'),
            {'approval_required': True, 'approval_pending': pending,
             **({'wake_receipt': True} if follow else {}),
             'commands_sent': None if row['state']=='CONSUMED' else 0},
            key, code='USER_APPROVAL_REQUIRED' if pending else {
                'EXPIRED': 'APPROVAL_EXPIRED', 'DENIED': 'APPROVAL_DENIED',
                'SCOPE_CHANGED': 'APPROVAL_SCOPE_CHANGED', 'CANCELLED': 'APPROVAL_CANCELLED'}.get(row['state'], 'APPROVAL_CLOSED'))

    @staticmethod
    def coding_bound(row, request, canonical):
        return (canonical.get('name')==coding.NAME and coding.exact_call(request)
                and request['request_id']==row['id'] and request['session']==row['session']
                and request['args']==canonical.get('arguments') and request['revision']==canonical.get('revision')
                and canonical.get('code_revision')==row['source']
                and canonical.get('origin')=={'path':'core-bridge','user_uid':None}
                and row['digest']==fingerprint({'request':request,'canonical':canonical}))

    def checked(self, row):
        request = json.loads(row['request'])
        previous = json.loads(row['canonical'])
        if coding.NAME in (previous.get('name'),request.get('name')) and not self.coding_bound(row,request,previous):
            raise ValueError('APPROVAL_SCOPE_CHANGED')
        if previous.get('name') in media_commands.NAMES or request.get('name') in media_commands.NAMES:
            if (media_commands.parse(request.get('original_request')) != (previous.get('name'),previous.get('arguments'))
                    or request.get('session') != row['session'] or request.get('request_id') != row['id']
                    or row['digest'] != fingerprint({'request':request,'canonical':previous})):
                raise ValueError('APPROVAL_SCOPE_CHANGED')
        tool = self.catalog.check(request['name'], request['args'], request['revision'])
        if 'origin' not in previous or self.canonical(request, tool, previous['origin']) != previous:
            raise ValueError('APPROVAL_SCOPE_CHANGED')
        return request, tool

    def describe(self, row):
        canonical = json.loads(row['canonical'])
        origin = canonical.get('origin', {'path': 'core-bridge', 'user_uid': None})
        scope = direct_rule_scope(canonical, origin)
        return {'request_id': row['id'], 'origin_session': row['session'],
                'original_request': '' if canonical.get('name')==coding.NAME else safe_text(json.loads(row['request'])['original_request']),
                'canonical': canonical, 'origin': origin, 'risk': canonical.get('risk'),
                'rule_scope': scope, 'expires': row['expires']}

    def challenge(self, row, reviewer, actor, *, phase='first'):
        nonce = secrets.token_hex(16)
        proof = self.proof(reviewer, phase, nonce)
        with self.store.transaction() as db:
            current=db.execute('SELECT * FROM themis_intents WHERE id=?',(row['id'],)).fetchone()
            self.require_open(current)
            db.execute('UPDATE themis_intents SET nonce_hash=? WHERE id=? AND state=?',
                       (proof, row['id'], 'PENDING'))
            self.event(db, row, 'PREVIEWED' if phase == 'first' else 'RECONFIRM_REQUIRED',
                       actor, reviewer=reviewer)
        return {**self.describe(row), 'digest': row['digest'], 'nonce': nonce, 'phase': phase}

    @staticmethod
    def proof(reviewer, phase, nonce):
        return f'{reviewer}:{phase}:{hashlib.sha256(nonce.encode()).hexdigest()}'

    def require_open(self, row):
        if row['state'] in BLOCKS:raise ValueError(row['state'])
        if row['state']=='SCOPE_CHANGED' or row['source']!=self.source:
            raise ValueError('APPROVAL_SCOPE_CHANGED')
        if row['state'] == 'EXPIRED' or (row['state'] == 'PENDING' and not self.live(row)):
            raise ValueError('APPROVAL_EXPIRED')
        if row['state'] != 'PENDING':raise ValueError('APPROVAL_CLOSED')

    def preview(self, session, key, actor, *, reviewer=None):
        row = self.close_stale(self.row(session, key))
        self.require_open(row)
        self.checked(row)
        return self.challenge(row, reviewer or session, actor)

    def permit(self, session, key, digest, nonce, *, reviewer, actor, choice):
        row = self.close_stale(self.row(session, key))
        if row['state'] != 'CONSUMED':self.require_open(row)
        stored = (row['nonce_hash'] or '').split(':')
        if len(stored) == 3 and stored[0] != reviewer:
            raise ValueError('APPROVAL_SESSION_MISMATCH')
        phase = stored[1] if len(stored) == 3 else 'first'
        if (not isinstance(nonce, str) or not re.fullmatch('[a-f0-9]{32}', nonce)
                or not isinstance(digest, str) or digest != row['digest']
                or not row['nonce_hash']
                or not hmac.compare_digest(self.proof(reviewer, phase, nonce), row['nonce_hash'])):
            raise ValueError('APPROVAL_CHALLENGE_INVALID')
        if row['state'] == 'CONSUMED':return row, None
        self.checked(row)
        view = self.describe(row)
        if choice in ('always', 'deny_always') and view['rule_scope'] is None:
            raise ValueError('APPROVAL_RULE_NOT_ALLOWED')
        if choice in ('deny', 'deny_always'):
            return row, self.deny(session, key, actor, reviewer=reviewer, remember=choice=='deny_always',
                                  challenge=row['nonce_hash'])
        if view['rule_scope'] and self.store.row('SELECT id FROM themis_denials WHERE scope=? AND revoked IS NULL',
                                                (encoded(view['rule_scope']),)):
            raise ValueError('APPROVAL_RULE_CONFLICT')
        if view['risk'] == 'reconfirm' and phase == 'first':
            return row, self.challenge(row, reviewer, actor, phase='second')
        return row, Permit(row['digest'], row['nonce_hash'], reviewer, remember=choice == 'always')

    def rule_permit(self, row, actor):
        self.require_open(row)
        self.checked(row)
        scope = self.describe(row)['rule_scope']
        if scope is None or scope['user_uid'] != actor:return None
        denied = self.store.row('SELECT id FROM themis_denials WHERE scope=? AND revoked IS NULL', (encoded(scope),))
        if denied:
            self.deny(row['session'], row['id'], actor, rule_id=denied['id'])
            return None
        rule = self.store.row('SELECT id FROM themis_rules WHERE scope=? AND revoked IS NULL', (encoded(scope),))
        return Permit(row['digest'], rule_id=rule['id']) if rule else None

    def remember(self, db, row, actor, reviewer, *, deny):
        scope = self.describe(row)['rule_scope']
        if scope is None or scope['user_uid'] != actor:raise ValueError('APPROVAL_RULE_NOT_ALLOWED')
        table, other = ('themis_denials','themis_rules') if deny else ('themis_rules','themis_denials')
        args = (encoded(scope),)
        if db.execute(f'SELECT id FROM {other} WHERE scope=? AND revoked IS NULL', args).fetchone():
            raise ValueError('APPROVAL_RULE_CONFLICT')
        active = db.execute(f'SELECT id FROM {table} WHERE scope=? AND revoked IS NULL', args).fetchone()
        if active:return active['id']
        if db.execute('SELECT (SELECT COUNT(*) FROM themis_rules WHERE revoked IS NULL) + '
                      '(SELECT COUNT(*) FROM themis_denials WHERE revoked IS NULL)').fetchone()[0] >= MAX_RULES:
            raise ValueError('APPROVAL_RULE_LIMIT')
        rule_id = secrets.token_hex(16)
        db.execute(f'INSERT INTO {table} VALUES(?,?,?,?,?,NULL)',
                   (rule_id, args[0], self.store.clock(), actor, row['id']))
        self.event(db, row, 'DENY_RULE_CREATED' if deny else 'RULE_CREATED', actor,
                   reviewer=reviewer, rule_id=rule_id)
        return rule_id

    def consume(self, db, key, permit, actor, request):
        row = db.execute('SELECT * FROM themis_intents WHERE id=?', (key,)).fetchone()
        if row is None:raise ValueError('APPROVAL_NOT_FOUND')
        self.require_open(row)
        if row['digest'] != permit.digest:raise ValueError('APPROVAL_SCOPE_CHANGED')
        from .lifecycle import call_binding, require_approval_binding
        saved, tool = self.checked(row)
        canonical = json.loads(row['canonical'])
        if (row['digest'] != fingerprint({'request':saved,'canonical':canonical})
                or row['id'] != saved['request_id'] or row['session'] != saved['session']):
            raise ValueError('APPROVAL_SCOPE_CHANGED')
        require_approval_binding(
            call_binding(key,row['session'],'themis.approval',encoded(saved),row['digest'],'approval'),
            call_binding(request['request_id'],request['session'],'themis.approval',encoded(request),permit.digest,'approval'),
            self.store.lifecycle_pipe)
        scope = self.describe(row)['rule_scope']
        rule_id = permit.rule_id
        if scope and db.execute('SELECT id FROM themis_denials WHERE scope=? AND revoked IS NULL',
                                (encoded(scope),)).fetchone():
            raise ValueError('APPROVAL_RULE_CONFLICT')
        if rule_id:
            rule = db.execute('SELECT scope,revoked FROM themis_rules WHERE id=?', (rule_id,)).fetchone()
            if not rule or rule['revoked'] is not None:raise ValueError('APPROVAL_RULE_REVOKED')
            if scope is None or scope['user_uid'] != actor or encoded(scope) != rule['scope']:
                raise ValueError('APPROVAL_SCOPE_CHANGED')
        elif not permit.challenge or row['nonce_hash'] != permit.challenge:
            raise ValueError('APPROVAL_CHALLENGE_INVALID')
        elif permit.remember:
            rule_id = self.remember(db, row, actor, permit.reviewer, deny=False)
        changed = db.execute("UPDATE themis_intents SET state='CONSUMED' WHERE id=? AND state='PENDING' AND digest=?", (key,permit.digest))
        if changed.rowcount != 1:
            raise ValueError('APPROVAL_SCOPE_CHANGED')
        self.event(db, row, 'RULE_USED' if permit.rule_id else 'USER_CONFIRMED', actor,
                   reviewer=permit.reviewer, rule_id=rule_id)

    def deny(self, session, key, actor, *, reviewer=None, remember=False, challenge=None, rule_id=None):
        row = self.close_stale(self.row(session, key))
        self.require_open(row)
        with self.store.transaction() as db:
            row = db.execute('SELECT * FROM themis_intents WHERE id=?', (key,)).fetchone()
            self.require_open(row)
            if (remember or challenge) and (not challenge or row['nonce_hash'] != challenge):
                raise ValueError('APPROVAL_CHALLENGE_INVALID')
            automatic = rule_id is not None
            if automatic:
                scope = self.describe(row)['rule_scope']
                if not scope or scope['user_uid'] != actor or not db.execute(
                        'SELECT id FROM themis_denials WHERE id=? AND scope=? AND revoked IS NULL',
                        (rule_id, encoded(scope))).fetchone():
                    raise ValueError('APPROVAL_RULE_REVOKED')
            elif remember:
                rule_id = self.remember(db, row, actor, reviewer, deny=True)
            db.execute("UPDATE themis_intents SET state='DENIED',nonce_hash=NULL WHERE id=?", (key,))
            self.event(db, row, 'DENY_RULE_USED' if automatic else 'USER_DENIED', actor,
                       reviewer=reviewer or session, rule_id=rule_id)
        return self.status(row['session'], key).public()

    def pending(self, session):
        # Idle desktop polls need neither a SQLite write reservation nor a
        # new challenge. Still reject reads from a superseded executor.
        with self.store.lock:
            self.store.assert_executor(self.store.db)
            if not self.store.db.execute("SELECT 1 FROM themis_intents WHERE state='PENDING' LIMIT 1").fetchone():
                return []
        with self.store.transaction() as db:
            now=self.store.clock()
            closed=db.execute("SELECT id,digest,source FROM themis_intents WHERE (? IS NULL OR session=?) AND state='PENDING' AND (source!=? OR created>? OR expires<=?)",
                              (session,session,self.source,now,now)).fetchall()
            for row in closed:
                state='SCOPE_CHANGED' if row['source']!=self.source else 'EXPIRED'
                db.execute("UPDATE themis_intents SET state=? WHERE id=?",(state,row['id']))
                self.event(db,row,state)
        return [self.describe(row) for row in self.store.rows(
            "SELECT * FROM themis_intents WHERE (? IS NULL OR session=?) AND source=? AND state='PENDING' AND created<=? AND expires>? ORDER BY created LIMIT 32",
            (session, session, self.source, now, now)) if self.visible(row) and self.close_stale(row)['state'] == 'PENDING']

    def rules(self):
        return [{**row, 'scope': json.loads(row['scope'])} for row in self.store.rows(
            "SELECT *, 'allow' AS decision FROM themis_rules WHERE revoked IS NULL UNION ALL "
            "SELECT *, 'deny' AS decision FROM themis_denials WHERE revoked IS NULL ORDER BY created")]

    def recent(self):
        # Never perform a provider status query while redrawing a window.
        rows = self.store.rows("""
            SELECT i.canonical,i.state,e.kind,e.created,c.state AS outcome
            FROM themis_events e JOIN themis_intents i ON i.id=e.id
            LEFT JOIN calls c ON c.id=i.id AND i.state='CONSUMED'
            WHERE e.kind NOT IN ('PROPOSED','PREVIEWED','RECONFIRM_REQUIRED','REVIEW_RESET')
            ORDER BY e.seq DESC LIMIT 40""")
        rows = [row for row in rows if self.visible(row)]
        for row in rows:
            data = json.loads(row.pop('canonical'))
            row['name'] = data['name']
            row['path'] = data.get('origin', {}).get('path')
            if row['name'].startswith('home.') or row['name']=='spotify.control':
                row['summary'] = {k:safe_text(v, 50) for k,v in data['arguments'].items()
                                  if k in ('target','action')}
        return rows

    def revoke(self, rule_id, actor, reviewer):
        if not isinstance(rule_id, str) or not re.fullmatch('[a-f0-9]{32}', rule_id):
            raise ValueError('INVALID_RULE_ID')
        with self.store.transaction() as db:
            for table in ('themis_rules', 'themis_denials'):
                rule = db.execute(f'SELECT * FROM {table} WHERE id=?', (rule_id,)).fetchone()
                if rule:break
            if not rule:raise ValueError('APPROVAL_RULE_NOT_FOUND')
            if rule['revoked'] is None:
                db.execute(f'UPDATE {table} SET revoked=? WHERE id=?', (self.store.clock(), rule_id))
                row = db.execute('SELECT * FROM themis_intents WHERE id=?', (rule['request_id'],)).fetchone()
                self.event(db, row, 'RULE_REVOKED', actor, reviewer=reviewer, rule_id=rule_id)
        return {'rule_id': rule_id, 'revoked': True}
