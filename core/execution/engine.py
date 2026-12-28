"""Single-lane goal execution, independent of a connected terminal."""
from __future__ import annotations

from contextlib import nullcontext
from core.browser_url import requested_url, public_url

import json
import re
import sys
import threading
import time

from core.context_tools import ContextTools, SENSITIVE
from core.terminal_input import APPROVAL_COMMANDS, multiline_slash_commands
from core.research_browser import BrowserConversation
from .catalog import Catalog
from . import coding, media_commands
from .adapters import Adapters
from .lifecycle import NativeTransitionError
from .runner import ToolRunner
from .types import ToolResult, fingerprint, safe_text
from . import planner as models


class Task:
    def __init__(self, store, catalog=None, adapters=None, *, planner=models.next_step,
                 responder=models.reply, selector=None, dialogue=None, monotonic=time.monotonic,
                 ready_idle_publication=False, pace_legacy_audit=False):
        self.store = store
        self.executor_token = store.activate_executor()
        self.catalog = catalog or Catalog()
        self.adapters = adapters or Adapters(store)
        self.runner = ToolRunner(store, self.catalog, self.adapters)
        self.planner, self.responder, self.selector = planner, responder, selector
        self.dialogue = dialogue
        self.monotonic = monotonic
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.gate = threading.RLock()
        self._next_work_memory_tick = 0.0
        self._ready_idle_publication = ready_idle_publication
        self._work_memory_error_until = 0.0
        self._pace_legacy_audit = pace_legacy_audit
        self._next_legacy_audit = 0.0

    def submit(self, session, request):
        media = media_commands.intent(request)
        if media and media_commands.parse(request) is None:
            raise ValueError('LOCAL_MEDIA_COMMAND_REQUIRED')
        exact = self.coding_input(request)
        if not isinstance(request, str) or not 1 <= len(request) <= 2000 or SENSITIVE.search(request):
            raise ValueError('PUBLIC_REQUEST_REQUIRED')
        if multiline_slash_commands(request) & APPROVAL_COMMANDS:
            raise ValueError('MULTILINE_APPROVAL_FORBIDDEN')
        self.store.session_project(session)
        # create_task_db enforces the same queue bound in the write transaction.
        task = self.store.create_task(session, request, record_turn=not media, exact=exact)
        self.wake.set()
        return task

    def status(self, session, ident=None):
        if ident:
            return self.store.task(ident, session)
        from .types import bounded_response_rows
        return bounded_response_rows(self.store.rows(
            'SELECT * FROM tasks WHERE session_id=? AND project=? ORDER BY created DESC LIMIT 20', (session,self.store.project)))

    def _target(self, session, ident):
        if ident:
            return self.store.task(ident, session)
        row = self.store.row("SELECT * FROM tasks WHERE session_id=? AND project=? AND state NOT IN ('COMPLETED','FAILED','CANCELLED') ORDER BY created DESC LIMIT 1", (session,self.store.project))
        if not row:
            raise ValueError('NO_ACTIVE_TASK')
        return row

    def pause(self, session, ident=None):
        return self._stop(session, ident, 'PAUSED')

    def cancel(self, session, ident=None):
        return self._stop(session, ident, 'CANCELLED')

    def _stop(self, session, ident, state):
        with self.gate:
            with self.store.transaction() as db:
                task = self._target(session, ident)
                if task['state'] in {'COMPLETED', 'FAILED', 'CANCELLED'}:
                    return task
                # Fence the local planner before querying the Bridge. A crash
                # before the withdrawal acknowledgement remains UNKNOWN, never
                # a falsely successful cancellation. No DB lock spans IPC.
                pending = []
                if getattr(self.adapters,'themis',False) and hasattr(self.adapters,'withdraw_approval'):
                    pending = [dict(c) for c in db.execute("SELECT * FROM calls WHERE task_id=? AND effect!='read'",
                                                           (task['id'],)) if self.runner.unresolved(dict(c))]
                uncertain = '작업을 멈췄지만 디케 승인 철회 또는 전송 여부는 아직 확인하지 못했어. 다시 보내지 않을게.'
                stopped = self.store.transition_task_db(
                    db, task, 'stop', 'UNKNOWN' if pending else state,
                    observation={'target': state, 'withdrawal_pending': bool(pending)},
                    **({'answer': uncertain} if pending else {}))
                if pending:
                    db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                               (task['id'],session,'TASK_STOP_REQUESTED',json.dumps({'requested_state':state,
                                'request_ids':[call['id'] for call in pending],'revision':stopped['revision']},ensure_ascii=False),self.store.clock()))
                else:
                    db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                               (task['id'],session,'TASK_STOPPED',json.dumps({'state':stopped['state'],
                                'message':'다음 단계는 멈췄어. 이미 전송된 요청의 취소나 원상복구를 뜻하지는 않아.'},ensure_ascii=False),self.store.clock()))
                    return stopped
            outcomes = []
            for call in pending:
                try:
                    outcome = self.adapters.withdraw_approval(session,call)
                except Exception:
                    outcome = 'WITHDRAWAL_UNKNOWN'
                outcomes.append({'request_id':call['id'],'outcome':outcome})
            revoked = all(item['outcome']=='REVOKED' for item in outcomes)
            final_state = state if revoked else 'UNKNOWN'
            answer = ('다음 단계와 미전송 디케 승인 요청을 멈췄어. 이미 전송된 다른 요청의 원상복구를 뜻하지는 않아.'
                      if revoked else uncertain)
            with self.store.transaction() as db:
                current = self.store.task(task['id'], session)
                if current['revision'] != stopped['revision'] or current['state'] != 'UNKNOWN':
                    # Never record a stale withdrawal as the new revision's outcome.
                    return current
                resolved = self.store.transition_task_db(
                    db, current, 'stop_result', final_state, answer=answer,
                    observation={'target': state, 'revoked': revoked})
                db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                           (task['id'],session,'TASK_STOPPED' if revoked else 'TASK_STOP_UNCERTAIN',
                            json.dumps({'state':resolved['state'],'message':answer,'withdrawals':outcomes},ensure_ascii=False),self.store.clock()))
            return resolved

    def resume(self, session, ident=None):
        with self.gate:
            task = self._target(session, ident)
            if task['state'] not in {'PAUSED', 'WAITING_INPUT', 'UNKNOWN'}:
                raise ValueError('TASK_NOT_RESUMABLE')
            prefix = task['id'] + '_' + str(self.request_epoch(task)) + '_'
            calls = self.store.calls(task['id'])
            private_media = media_commands.intent(self.effective_request(task))
            if private_media:
                parsed = media_commands.parse(self.effective_request(task))
                if (len(calls) != 1 or not parsed or not task['direct'] or
                        not calls[0]['id'].startswith(prefix) or (calls[0]['name'],calls[0]['args'])!=parsed):
                    self.store.update_task(task['id'],answer=media_commands.NEW_REQUEST)
                    return self.store.task(task['id'])
            for call in calls:
                unresolved = self.runner.unresolved(call)
                is_coding = call['name']==coding.NAME
                if unresolved:
                    result = self.runner.status(call['id'], session)
                    if is_coding:
                        call = next(c for c in self.store.calls(task['id']) if c['id']==call['id'])
                else:
                    result = ToolResult.restore(call['result']) if (is_coding or private_media) and call['result'] else None
                # A status lookup can persist a confirmed result before resume.
                # Reconcile both orders using the same terminal/outbox transaction,
                # and never attribute an earlier correction's failure to this one.
                if (result is not None and call['id'].startswith(prefix)
                        and coding.confirmed_test_failure(call,result)
                        and call['args']=={'project':self.store.project,'request':self.effective_request(task)}
                        and coding.exact_capture(task,self.effective_request(task),coding.captured_binding(self.store,task))):
                    from .types import safe_answer
                    with self.store.transaction() as db:
                        self.record_finish_db(db,task['id'],session,'FAILED',safe_answer(result.message),
                                              revision=task['revision'],request=self.effective_request(task),operation='resume')
                    if self._ready_idle_publication:
                        self.wake.set()  # committed outbox from a request thread
                    return self.store.task(task['id'])
                if is_coding and result is not None and result.status=='FAILED' and result.code=='CODING_TEST_FAILED':
                    # A failure without the current request binding is not a
                    # terminal verdict for this task. Keep it for inspection.
                    self.store.update_task(task['id'],answer=coding.NEED_NEW_REQUEST)
                    return self.store.task(task['id'])
                if unresolved or (private_media and result is not None):
                    if not result.completed:
                        state = 'UNKNOWN' if result.status in {'PREPARED', 'IN_FLIGHT', 'UNKNOWN', 'DISPATCHED'} else 'FAILED' if result.status == 'FAILED' else 'WAITING_INPUT'
                        with self.store.transaction() as db:
                            self.store.transition_task_db(db,task,'resume',state,answer=result.message,
                                                          observation={'status': result.status})
                        return self.store.task(task['id'])
                elif call['state'] not in {'SUCCEEDED', 'OBSERVED', 'RETURNED', 'SCHEDULED'}:
                    self.store.update_task(task['id'], answer='이전 단계는 실행 완료가 아니야. 같은 명령을 재전송하지 않고, 수정한 요청을 기다릴게.')
                    return self.store.task(task['id'])
            # Explicit user continuation replenishes only this execution slice.
            # Prior calls, their keys and evidence remain immutable history.
            with self.store.transaction() as db:
                self.store.transition_task_db(db,task,'resume','QUEUED',steps=0,elapsed=0)
                db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                           (task['id'],session,'USER_RESUMED','{}',self.store.clock()))
            self.wake.set()
            return self.store.task(task['id'])

    @staticmethod
    def coding_input(text):
        if coding.intent(text) in {'coding', 'cancel'}:
            if error := coding.text_error(text):
                raise ValueError(error)
            return True
        return False

    def steer(self, session, ident, text):
        with self.gate:
            task = self.store.task(ident, session)
            if media_commands.intent(self.effective_request(task)):
                # An edit is not consent to a different byte stream. Withdraw
                # the old proposal first, discard the edit, and require submit.
                previous = self._stop(session, ident, 'CANCELLED')
                if previous['state']=='CANCELLED':
                    self.store.update_task(ident,answer=media_commands.NEW_REQUEST)
                    return self.store.task(ident,session)
                return previous
            if media_commands.intent(text):
                raise ValueError('LOCAL_MEDIA_NEW_TASK_REQUIRED')
            if isinstance(text,str) and text.strip() and coding.intent(self.effective_request(task)) == 'coding':
                if coding.intent(text) == 'cancel':
                    return self._stop(session, ident, 'CANCELLED')
                pending = any(call['name']==coding.NAME and self.runner.unresolved(call)
                              for call in self.store.calls(ident))
                if task['state'] in {'RUNNING', 'UNKNOWN'} or pending:
                    # Fence the old revision before accepting a correction.
                    # If consent already won the race or withdrawal can't be
                    # verified, do not stage the replacement automatically.
                    task = self._stop(session, ident, 'PAUSED')
                    if task['state'] != 'PAUSED':
                        return task
                    for call in self.store.calls(ident):
                        if self.runner.unresolved(call):
                            self.runner.status(call['id'], session)
            exact = self.coding_input(text)
            if not isinstance(text, str) or not 1 <= len(text) <= 2000 or SENSITIVE.search(text):
                raise ValueError('PUBLIC_REQUEST_REQUIRED')
            if multiline_slash_commands(text) & APPROVAL_COMMANDS:
                raise ValueError('MULTILINE_APPROVAL_FORBIDDEN')
            with self.store.transaction() as db:
                task = self.store.task(ident, session)
                if task['state'] not in {'RUNNING', 'QUEUED', 'PAUSED', 'WAITING_INPUT'}:
                    raise ValueError('TASK_NOT_STEERABLE')
                correction = {'request_epoch': task['revision'] + 1,
                              **({'coding_binding':fingerprint(text)} if exact else {'request':text})}
                db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                           (ident, session, 'USER_CORRECTION', json.dumps(correction, ensure_ascii=False), self.store.clock()))
                user_tag = self.store.append_turn_db(db, session, 'user', text, task_id=ident)
                task_scope = db.execute('SELECT scope FROM sessions WHERE id=? AND project=?', (session,self.store.project)).fetchone()
                self.store.transition_task_db(db,task,'steer','QUEUED',
                    completion=text if exact else safe_text(text,2000),steps=0,elapsed=0,direct=0,
                    tag=str(user_tag or ''),scope=task_scope['scope'] if task_scope else '')
        self.wake.set()
        return self.store.task(ident)

    def events(self, session, after=0):
        from .types import bounded_response_rows
        # The console advances to the last returned seq and polls again.
        # Prefix pagination preserves every event without violating IPC limits.
        return bounded_response_rows(self.store.events(session, after))

    def effective_request(self, task):
        row = self.store.row("SELECT payload FROM events WHERE task_id=? AND kind='USER_CORRECTION' ORDER BY seq DESC LIMIT 1", (task['id'],))
        return json.loads(row['payload']).get('request', task['completion']) if row else task['request']

    def request_epoch(self, task):
        row = self.store.row("SELECT payload FROM events WHERE task_id=? AND kind='USER_CORRECTION' ORDER BY seq DESC LIMIT 1", (task['id'],))
        return json.loads(row['payload']).get('request_epoch', 0) if row else 0

    def browser(self, session):
        browser = BrowserConversation()
        browser.session_id = session
        saved = self.store.session(session, enrich_legacy=False)['browser']
        age = self.store.clock() - saved.get('checked_at', 0)
        if 0 <= age < 600:
            browser.results = saved.get('results', [])
            browser.index = saved.get('index')
            browser.required_host = saved.get('required_host')
            browser.checked = time.monotonic() - age
        return browser

    def save_browser(self, session, browser, claim):
        self.store.browser(session, {'results': browser.results, 'index': browser.index,'required_host':browser.required_host,
                                    'checked_at': self.store.clock() - (time.monotonic() - browser.checked)}, claim=claim)

    def router(self, session):
        router = ContextTools(catalog_provider=lambda: {t['name']: t for t in self.catalog.list(planner=True)})
        router.scope = self.store.session(session, enrich_legacy=False).get('scope', '')
        if self.selector is not None:
            router.planner = self.selector
        # Only structured, successful outcomes ground implicit follow-up targets.
        rows = self.store.rows('SELECT calls.*,tasks.request,tasks.tag FROM calls JOIN tasks ON tasks.id=calls.task_id WHERE tasks.session_id=? AND tasks.project=? ORDER BY calls.created DESC LIMIT 6', (session,self.store.project))
        cleared = self.store.row("SELECT created FROM events WHERE session_id=? AND kind='SESSION_CLEARED' ORDER BY seq DESC LIMIT 1", (session,))
        from work_memory import work_context_requested
        from rio_model_routing import tag_protected
        for row in reversed(rows):
            if work_context_requested(row['request']):
                continue
            if cleared and row['created'] <= cleared['created']:
                continue
            if self.store.clock() - row['updated'] > 600 or not row['result']:
                continue
            result = ToolResult.restore(json.loads(row['result']))
            if result.status in {'SUCCEEDED', 'OBSERVED', 'SCHEDULED'}:
                protected = tag_protected(row.get('tag'))
                # Keep the local structured result for authority checks, but
                # never project private work arguments/results into another model request.
                router.remember(row['name'], row['request'], result.message,
                                json.loads(row['args']), status=result.status, protected=protected)
                if row['name'].startswith('browser.'):
                    router.protected_browser = protected
        return router

    def record_finish_db(self, db, task_id, session, state, message, *, revision=0, request=None,
                         operation='finish'):
        """Write a task finish, any verified proof, turn, terminal event and outbox.

        The caller owns the transaction and has already checked task ownership
        or the pending wake receipt, so these records commit exactly once.
        """
        stamp = self.store.clock()
        row = db.execute('SELECT * FROM tasks WHERE id=? AND session_id=? AND project=?',
                         (task_id,session,self.store.project)).fetchone()
        if row is None or row['revision'] != revision:
            raise ValueError('TASK_FENCED')
        coding_proof_seq = None
        if state == 'COMPLETED':
            calls = db.execute('SELECT * FROM calls WHERE task_id=?',(task_id,)).fetchall()
            if any(self.runner.unresolved(dict(call)) for call in calls):
                raise ValueError('UNCONFIRMED_TASK_COMPLETION')
            coding_calls = [call for call in calls if call['name'] == coding.NAME and call['coding_test_pass']]
            if coding_calls and coding.exact_capture(row, self.effective_request(row), coding.captured_binding(self.store, row)):
                proofs = [payload for call in coding_calls if (payload := coding.task_test_event(row, call)) is not None]
                if len(proofs) == 1:
                    coding_proof_seq = db.execute(
                        'INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                        (task_id, session, 'TEST_RUN', json.dumps(proofs[0]), stamp)).lastrowid
        finished = self.store.transition_task_db(db,row,operation,state,answer=message)
        from work_memory import meaningful_task
        if request is None:
            request = row['request']
        reply_tag = row['tag']
        private_media = media_commands.intent(request)
        is_work = not private_media and state in {'COMPLETED','FAILED'} and meaningful_task(request, bool(db.execute(
            'SELECT 1 FROM calls WHERE task_id=? LIMIT 1', (task_id,)).fetchone()))
        if is_work:
            reply_tag = 'work'
            db.execute('UPDATE tasks SET tag=? WHERE id=?', ('work',task_id))
        if not private_media:
            self.store.append_turn_db(db, session, 'assistant', message,
                                      reply_tag=reply_tag, task_id=task_id)
        event_seq = db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                   (task_id, session, 'TASK_FINISHED', json.dumps({
                        'state': finished['state'], 'message': message,
                        'task_revision': finished['revision'],
                        **({'local_only': True} if private_media else {}),
                        **({'coding_test_event_seq': coding_proof_seq} if coding_proof_seq is not None else {}),
                   }, ensure_ascii=False), stamp)).lastrowid
        if is_work and row['project']:
            terminal_event = db.execute(
                "SELECT seq,task_id,session_id,payload FROM events WHERE seq=? AND kind='TASK_FINISHED'", (event_seq,)
            ).fetchone()
            if terminal_event is None:
                raise ValueError('OUTBOX_BINDING_MISMATCH')
            db.execute(
                'INSERT INTO work_memory_outbox_v1(project,task_id,event_seq,task_revision,state) '
                "VALUES(?,?,?,?,'PENDING') ON CONFLICT(project,task_id,event_seq) DO NOTHING",
                (row['project'], task_id, event_seq, row['revision']),
            )
            from .lifecycle import snapshot, require_outbox_binding
            payload = json.loads(terminal_event['payload'])
            outbox = db.execute("SELECT project,task_id,event_seq,task_revision,state FROM work_memory_outbox_v1 "
                                "WHERE project=? AND task_id=? AND event_seq=?", (row['project'],task_id,event_seq)).fetchone()
            if outbox is None:
                raise ValueError('OUTBOX_BINDING_MISMATCH')
            require_outbox_binding(snapshot(finished),
                {"task_id":terminal_event['task_id'],"session_id":terminal_event['session_id'],
                 "seq":event_seq,"state":payload['state'],"revision":payload['task_revision']},
                dict(outbox), self.store.lifecycle_pipe)

    def finish(self, task, state, message):
        from .types import safe_answer
        with self.gate:
            if not self.store.owns(task):
                return
            message = safe_answer(message)
            with self.store.transaction(task) as db:
                self.record_finish_db(db, task['id'], task['session_id'], state,
                                      message, revision=task.get('revision', 0),
                                      request=task.get('request', ''))

    @staticmethod
    def grounded_message(request, results, message, calls=None):
        """Reject specific unsupported execution/content claims in final prose."""
        from rio_model_routing import (
            file_search_explanation_requested, file_search_requested,
        )
        execution = r'실행했|켰어|껐어|열었어|재생했|등록했|제작했|완료했'
        if not results and re.search(r'켜|꺼|실행|열어|재생|정지|등록|제작', request) and re.search(execution, message):
            return '이번 요청에서 실제 도구를 실행한 기록은 없어. 필요한 동작을 확인한 뒤 진행할게.'
        if file_search_requested(request) and not file_search_explanation_requested(request):
            # Only a completed file-search call in this request can establish
            # a search result. Unrelated result dictionaries, scheduled jobs,
            # and generic file-like names are not execution evidence.
            file_search_names = {
                'nas.file.search', 'file.search', 'filesystem.search',
                'registered.nas.file.search', 'registered.file.search',
                'registered.filesystem.search',
            }
            evidence_keys = ('files', 'entries', 'matches', 'paths',
                             'file_results')
            search_calls = [
                call.get('result') for call in calls or []
                if isinstance(call, dict)
                and str(call.get('name', '')).lower() in file_search_names
                and isinstance(call.get('result'), dict)
            ]
            completed = [
                result for result in search_calls
                if result.get('status') in {'SUCCEEDED', 'OBSERVED', 'RETURNED'}
            ]
            result_lists = []
            for result in completed:
                evidence = result.get('evidence')
                if not isinstance(evidence, dict):
                    continue
                result_lists.extend(evidence[key] for key in evidence_keys
                                    if isinstance(evidence.get(key), (list, tuple)))
            if result_lists:
                if not any(result_lists):
                    return '파일 검색 결과가 0건이야.'
            elif completed:
                return '파일 검색 호출은 완료됐지만 확인 가능한 검색 결과가 없어. 실제 파일은 확인하지 못했어.'
            elif any(result.get('status') == 'SCHEDULED' for result in search_calls):
                return '파일 검색은 예약 상태야. 실제 검색 결과는 아직 확인하지 못했어.'
            elif search_calls:
                return '파일 검색을 완료하지 못했어. 실제 파일은 확인하지 못했어.'
            else:
                return '요청한 파일 검색 도구를 실행한 기록은 없어. 실제 파일은 확인하지 못했어.'
        if results and all(not r.get('evidence', {}).get('content_read') for r in results):
            if re.search(r'본문(?:을)?\s*(?:읽었|확인했)|페이지\s*내용(?:을)?\s*(?:읽었|확인했)', message):
                return '\n'.join(r['message'] for r in results[-2:]) + '\n페이지 본문은 읽지 않았어. 확인한 제목·주소·검색 요약문까지만 근거로 삼을 수 있어.'
        if any(r.get('confirmation') == 'SDK_ACK' for r in results) and not any(
                r.get('confirmation') in {'PHYSICAL_OBSERVATION', 'HUMAN_CONFIRMED'} for r in results):
            if re.search(r'실제.*(?:켜졌|꺼졌|작동.*확인|동작.*확인)', message):
                return '\n'.join(r['message'] for r in results[-2:]) + '\nSDK 응답이며 실제 기기 상태는 별도 확인이 필요해.'
        sources = [row for r in results if r.get('confirmation') == 'SEARCH_SNIPPETS'
                   for row in r.get('evidence', {}).get('results', []) if row.get('url')]
        if sources and not any(row['url'] in message for row in sources):
            message += '\n\n검색 요약 출처:\n' + '\n'.join(row['url'] for row in sources[:2])
        return message

    @staticmethod
    def browser_step_valid(name, arguments, browser):
        if name not in {'browser.open_result', 'browser.back_results'}:
            return True
        return bool(browser.results) and (name != 'browser.open_result' or
               arguments.get('index') in {r['index'] for r in browser.results})

    def work_local_reply(self, request, task):
        """Answer explicit/natural work-history questions before any model call."""
        from work_memory import (
            WORK_HELP, WorkJournal, work_command, work_recall_history_requested,
            work_recall_requested,
        )
        parsed = work_command(request)
        if parsed is None:
            if not work_recall_requested(request):
                return None
            query = request
            history = work_recall_history_requested(request)
        else:
            if parsed['action'] == 'help':
                return WORK_HELP
            query = parsed['query']
            history = parsed['history']
        project = str(task.get('project') or getattr(self.store, 'project', 'rio'))
        try:
            if parsed and parsed['action']=='recipe':
                from .recipes import lookup, render
                with WorkJournal.read_from_store(self.store) as journal:
                    return render(lookup(journal,self.catalog,project=project,receipt_id=query,now=self.store.clock()))
            # This path runs on the Core task worker; drain at most one due
            # item before recall, without invoking the model or browser.
            self.work_memory_tick(project=project, force=True)
            with WorkJournal.read_from_store(self.store) as journal:
                result = journal.recall(
                    query, authorized_project=project, include_history=history,
                )
                if not result.records and parsed is None and re.fullmatch(
                    r"(?:지난\s*번(?:에)?|그때|아까|방금|최근(?:에)?)?\s*"
                    r"(?:왜|어떻게|뭐(?:를)?)\s*(?:고쳤|수정했|바꿨|변경했|했)(?:어|니|지|나요)?[?!. ]*",
                    request.strip(), re.I,
                ):
                    # A generic prior-work question may fall back to recent
                    # history in the same snapshot, not a specific query.
                    result = journal.recall(
                        "", authorized_project=project, include_history=history,
                    )
                pending = journal.pending_count(authorized_project=project)
            suffix = f"\n작업 기억 등록 대기: {pending}건." if pending else ""
            return result.render() + suffix
        except (ValueError, TypeError):
            return '작업 기록을 조회하지 못했어. 요청 형식을 확인해 줘.'

    def model_session(self, task, request):
        # A queued task must be interpreted in the context that existed when
        # its own user turn was submitted, not the latest queued topic.
        session = dict(self.store.session(task['session_id']))
        messages = session['messages']
        own = [i for i,m in enumerate(messages)
               if m.get('task_id') == task['id'] and m.get('role') == 'user'
               and m.get('content') == safe_text(request, 8000)]
        if own:
            messages = messages[:own[-1]+1]
            # A correction can occur after another queued request. Exclude
            # those later tasks even when they precede the correction in the log.
            newer = {r['id'] for r in self.store.rows(
                'SELECT id FROM tasks WHERE session_id=? AND project=? AND rowid>(SELECT rowid FROM tasks WHERE id=?)',
                (task['session_id'], self.store.project, task['id']))}
            messages = [m for m in messages if m.get('task_id') not in newer]
            if newer:
                # A compacted answer cannot be reliably associated with a
                # task from flat summary prose, so fail closed here.
                session['summary'] = ''
        else:
            # The current turn was compacted under a long queue. It is not
            # safe to use the current session's later-turn summary or history.
            messages = [{'role':'user','content':safe_text(request, 8000),
                         'tag':task.get('tag',''),'task_id':task['id']}]
            session['summary'] = ''
        session['messages'] = messages
        session['scope'] = 'nas' if (task.get('scope') == 'nas' or task.get('tag') == 'scope') else ''
        return session

    def run(self, ident):
        with self.gate:
            task = self.store.claim_task(ident)
            if task is None:
                return
        began = self.monotonic()
        session = task['session_id']
        request = self.effective_request(task)
        private_media = media_commands.intent(request)
        browser = self.browser(session)
        router = self.router(session)
        # All previously saved numbered results are prior-task data. Keep
        # indexes locally for explicit follow-ups, not their titles/hosts.
        router.protected_browser = bool(browser.results)
        try:
            pasted_commands = multiline_slash_commands(request)
            if pasted_commands & APPROVAL_COMMANDS:
                self.finish(task, 'FAILED', '여러 줄 입력에 승인 명령이 있어 실행하지 않았어.')
                return
            coding_intent = coding.intent(request)
            binding = coding.captured_binding(self.store,task)
            captured = coding.exact_capture(task,request,binding)
            if (binding is not None or coding_intent=='coding') and not captured:
                self.finish(task, 'WAITING_INPUT', coding.NEED_NEW_REQUEST)
                return
            if coding_intent=='cancel':
                self.finish(task, 'WAITING_INPUT', '취소 문구를 새 코딩 작업으로 보내지 않았어. 기존 요청을 철회하려면 /cancel에 작업 ID를 지정해 줘.')
                return
            if coding_intent=='coding' and pasted_commands:
                self.finish(task, 'WAITING_INPUT', '여러 줄 코딩 요청에 슬래시 명령 줄이 있어 승인으로 보내지 않았어.')
                return
            work_reply = None if pasted_commands or private_media else self.work_local_reply(request, task)
            if work_reply is not None:
                self.finish(task, 'COMPLETED', work_reply)
                return
            while not self.stopping.is_set():
                current = self.store.task(ident)
                planning_tools=None
                router.proposed_capability=None
                if not self.store.owns(task):
                    return
                if current['steps'] >= 8 or current['elapsed'] + self.monotonic() - began >= 300:
                    self.finish(task, 'PAUSED', '여기까지 진행 내용을 저장했어. 한도에 도달했으니 /resume으로 이어갈 수 있어.')
                    return
                calls = self.store.calls(ident)
                unresolved = [c for c in calls if self.runner.unresolved(c)]
                if unresolved:
                    self.finish(task, 'UNKNOWN', '이전 요청 결과가 미확정이라 다음 단계를 멈췄어. /resume은 결과 조회만 먼저 하고 재전송하지 않아.')
                    return
                # Pausing changes the execution generation, not user authority.
                # Completed calls under the same request survive pause/resume.
                prefix = ident + '_' + str(self.request_epoch(task)) + '_'
                this_revision = [c for c in calls if c['id'].startswith(prefix)]
                session_row = {'messages': []} if private_media else self.model_session(current, request)
                history = session_row['messages']
                router.scope = session_row.get('scope', '')
                if private_media:
                    if not this_revision and not calls:
                        decision = media_commands.resolve(self.catalog, request)
                    elif (len(this_revision)==len(calls)==1 and current['direct'] and this_revision[0]['result']
                          and media_commands.parse(request)==(this_revision[0]['name'],this_revision[0]['args'])):
                        decision = {'kind': 'done'}
                    else:
                        self.finish(task, 'WAITING_INPUT', media_commands.NEW_REQUEST)
                        return
                elif not this_revision:
                    from rio_model_routing import nas_scope_active
                    # Scope is a Core-owned session fact; it must not depend on
                    # the Core process having the routing env variable.
                    scope_active = nas_scope_active(
                        request, history, scope=session_row.get('scope', '')
                    )
                    # An active NAS-only scope must not be bypassed by the
                    # legacy direct browser parser (e.g. "NAS에서만 파일 검색해줘").
                    decision = (
                        {'kind': 'chat'} if pasted_commands else
                        self.catalog.resolve(request,browser) if coding_intent=='coding' else
                        None if scope_active and not request.startswith('/')
                        else self.catalog.resolve(request, browser)
                    )
                    if self.dialogue is not None and not pasted_commands and not scope_active and not request.startswith('/'):
                        # Exact direct contracts remain authoritative during
                        # the transition (PC/timers etc.). A legacy parser's
                        # generic clarification may not preempt the dialogue.
                        direct = (isinstance(decision,dict) and decision.get('kind')=='tool'
                                  and decision.get('explicit') is True)
                        unavailable=(isinstance(decision,dict) and decision.get('coding_unavailable') is True)
                        if not direct and not unavailable:
                            decision = router.choose(request, history[:-1], browser,
                                dialogue=lambda capabilities:self.dialogue(session_row,request,capabilities))
                    elif decision is None:
                        decision = router.choose(request, history[:-1], browser)
                elif task['direct']:
                    decision = {'kind': 'done'}
                elif self.dialogue is not None:
                    # The same identity-aware model receives only the current
                    # task revision's confirmed tool results, not a separate
                    # selector/planner. Existing execution guards still apply.
                    if any(not ToolResult.restore(c['result']).completed for c in this_revision if c['result']):
                        raise ValueError('INCOMPLETE_STEP')
                    router=self.router(session)
                    router.scope=session_row.get('scope','')
                    from rio_model_routing import tag_protected
                    fresh_browser=not tag_protected(current.get('tag')) and any(
                        c['name'] in {'browser.search','browser.open_topic'} and c['result']
                        and ToolResult.restore(c['result']).completed for c in this_revision)
                    router.protected_browser=bool(browser.results) and not fresh_browser
                    actual_calls=[{k:c[k] for k in ('id','name','args','result')}
                                  for c in this_revision if c['result']][-2:]
                    decision=router.choose(request,history[:-1],browser,continuation=True,
                        dialogue=lambda capabilities:self.dialogue(session_row,request,
                            {**capabilities,'completed_calls':actual_calls}))
                else:
                    planning_tools = self.catalog.list(planner=True)
                    if not browser.results:
                        planning_tools = [t for t in planning_tools if t['name'] not in
                                          {'browser.open_result', 'browser.back_results'}]
                    authorized_url = (request[len('/browse url '):].strip()
                                      if request.startswith('/browse url ') else requested_url(request))
                    if not public_url(authorized_url):
                        planning_tools = [t for t in planning_tools if t['name'] != 'browser.open_url']
                    payload = {'original_request': task['request'], 'current_user': request,
                               'completion_condition': task['completion'],
                               'tools': planning_tools,
                               'results': [{'name': c['name'], 'arguments': c['args'], 'result': c['result']} for c in calls],
                               'browser_results': [{'index': r['index'], 'title': ('(이전 로컬 작업 결과)' if router.protected_browser else r['title'])} for r in browser.results]}
                    decision = self.planner(payload)
                    if isinstance(decision, dict) and decision.get('kind') == 'tool':
                        feedback = None
                        try:
                            offered=next((t for t in planning_tools if t['name']==decision.get('name')),None)
                            if offered is None:
                                # Preserve the dedicated browser-precondition
                                # feedback; this is metadata validation only.
                                self.catalog.check(decision.get('name'),decision.get('arguments'))
                                if self.browser_step_valid(decision['name'],decision['arguments'],browser):
                                    raise ValueError('CAPABILITY_NOT_OFFERED')
                            else:
                                self.catalog.check(decision.get('name'),decision.get('arguments'),offered['revision'])
                        except (ValueError, TypeError):
                            feedback = {'code': 'TOOL_OR_ARGUMENTS_CHANGED',
                                        'proposed_name': safe_text(decision.get('name', ''), 100),
                                        'argument_names': sorted(str(k)[:80] for k in decision.get('arguments', {}))
                                            if isinstance(decision.get('arguments'), dict) else [],
                                        'allowed_tools': [t['name'] for t in planning_tools]}
                            expected = self.catalog.describe(decision.get('name'))
                            if expected:
                                feedback['expected_arguments'] = list(expected['parameters'].get('properties', {}))
                        if feedback is None and not self.browser_step_valid(decision['name'], decision['arguments'], browser):
                            feedback = {'code': 'BROWSER_RESULTS_REQUIRED',
                                        'instruction': 'web.search snippets are not numbered browser.search results. Use existing evidence and choose done if sufficient; otherwise choose an available necessary tool or clarify.'}
                        if feedback is None and any(c['name'] == decision.get('name') and c['args'] == decision.get('arguments') for c in this_revision):
                            feedback = {'code': 'STEP_ALREADY_RECORDED',
                                        'proposed_name': safe_text(decision.get('name', ''), 100),
                                        'instruction': '이미 기록된 결과를 사용한다. 질문의 답과 출처가 확보됐으면 {"kind":"done"}으로 최종 답변 단계로 간다. 같은 호출은 반복하지 않는다. 추가로 필요한 동작만 선택하거나 clarify한다.'}
                        if feedback is not None:
                            self.store.event(session, ident, 'PLAN_REJECTED', feedback, claim=task)
                            current = self.store.task(ident)
                            if not self.store.owns(task):
                                return
                            if current['elapsed'] + self.monotonic() - began >= 300:
                                self.finish(task, 'PAUSED', '계획 확인 중 한도에 도달해 저장했어. /resume으로 이어갈 수 있어.')
                                return
                            # One bounded model-only correction. No adapter call,
                            # new request ID or replay occurs during this repair.
                            decision = self.planner({**payload, 'validation_feedback': feedback})
                current = self.store.task(ident)
                if not self.store.owns(task):
                    return
                if self.stopping.is_set():
                    self.finish(task, 'PAUSED', '서비스 중단으로 다음 단계를 멈췄어. /resume으로 이어갈 수 있어.')
                    return
                if not isinstance(decision, dict):
                    raise ValueError('INVALID_PLAN')
                kind = decision.get('kind')
                if kind in {'chat', 'done'}:
                    if kind == 'done' and not calls:
                        raise ValueError('NO_COMPLETION_EVIDENCE')
                    if kind == 'done' and any(not ToolResult.restore(c['result']).completed for c in this_revision if c['result']):
                        raise ValueError('INCOMPLETE_STEP')
                    results = [c['result'] for c in
                               (this_revision if 'dialogue_reply' in decision else calls) if c['result']]
                    # Single explicit tools return their own factual description.
                    # Only conversational/research synthesis uses the model.
                    if task['direct'] and this_revision:
                        message = this_revision[-1]['result']['message']
                    elif kind=='chat' and 'dialogue_reply' in decision:
                        message = decision['dialogue_reply']
                    else:
                        # The 300s tool-advancement budget remains unchanged.
                        # Final synthesis has its own bounded reply deadline;
                        # it cannot authorize or execute another tool.
                        message = self.responder(self.model_session(current, request), request, results)
                    if not isinstance(message, str) or not message.strip():
                        raise ValueError('EMPTY_REPLY')
                    from .types import MAX_ANSWER_CHARS
                    if len(message) > MAX_ANSWER_CHARS:
                        raise ValueError('MODEL_ANSWER_LIMIT')
                    if not private_media:
                        message = self.grounded_message(request, results, message, calls=this_revision)
                    self.finish(task, 'COMPLETED', message)
                    return
                if kind == 'clarify':
                    question = decision.get('question')
                    if not isinstance(question, str) or not 1 <= len(question) <= 500 or SENSITIVE.search(question):
                        raise ValueError('INVALID_CLARIFICATION')
                    self.finish(task, 'WAITING_INPUT', question)
                    return
                if kind != 'tool' or not {'name', 'arguments'} <= set(decision):
                    raise ValueError('INVALID_PLAN')
                if current['elapsed'] + self.monotonic() - began >= 300:
                    self.finish(task, 'PAUSED', '다음 도구 실행 전에 시간 한도에 도달해 저장했어. /resume으로 이어갈 수 있어.')
                    return
                name, args = decision['name'], decision['arguments']
                if name in media_commands.NAMES and (not private_media or not decision.get('explicit')
                                                     or media_commands.parse(request)!=(name,args)):
                    raise ValueError('EXPLICIT_COMMAND_REQUIRED')
                if name==coding.NAME and (coding_intent!='coding' or not decision.get('explicit')
                                          or not coding.exact_capture(current, request, binding)
                                          or not isinstance(args,dict) or args.get('request')!=request
                                          or args.get('project')!=current['project']):
                    self.finish(task, 'WAITING_INPUT', coding.NEED_NEW_REQUEST)
                    return
                offered_revision=None
                offered=getattr(router,'proposed_capability',None)
                if offered is not None:
                    if offered[0]!=name:raise ValueError('CAPABILITY_NOT_OFFERED')
                    offered_revision=offered[1]
                elif planning_tools is not None:
                    descriptor=next((t for t in planning_tools if t['name']==name),None)
                    if descriptor is None:
                        self.catalog.check(name,args)
                        if not self.browser_step_valid(name,args,browser):
                            raise ValueError('BROWSER_RESULTS_REQUIRED')
                        raise ValueError('CAPABILITY_NOT_OFFERED')
                    offered_revision=descriptor['revision']
                tool = self.catalog.check(name, args, offered_revision)
                if not self.browser_step_valid(name, args, browser):
                    raise ValueError('BROWSER_RESULTS_REQUIRED')
                effect = self.catalog.effect(tool, args)
                if name == 'browser.open_url':
                    requested = (request[len('/browse url '):].strip()
                                 if request.startswith('/browse url ') else requested_url(request))
                    if not public_url(args['url']) or requested != args['url']:
                        raise ValueError('UNREQUESTED_URL')
                if 'query' in args and (SENSITIVE.search(args['query']) or re.search(r'https?://|[\\/]|\b\d{6,}\b|[\n\r\t]', args['query'])):
                    raise ValueError('PRIVATE_QUERY_REJECTED')
                if name.startswith('legacy.') and (not decision.get('explicit') or args['command'] != request):
                    raise ValueError('EXPLICIT_COMMAND_REQUIRED')
                if name in {'pc.wake', 'pc.shutdown'} and not decision.get('explicit'):
                    raise ValueError('EXPLICIT_PC_COMMAND_REQUIRED')
                if effect == 'control' and not decision.get('explicit') and not router.control_allowed(name, args, request, history):
                    self.finish(task, 'WAITING_INPUT', '어느 기기에 어떤 동작을 할지 정확히 알려줘. 요청 범위를 넓혀 실행하지 않을게.')
                    return
                if name.startswith('spotify.timer.') and effect == 'control' and not decision.get('explicit'):
                    raise ValueError('EXPLICIT_TIMER_REQUIRED')
                if any(c['name'] == name and c['args'] == args for c in this_revision):
                    self.finish(task, 'WAITING_INPUT', '이미 처리한 단계를 반복하려 해서 멈췄어. 결과를 확인하고 다음 요청을 알려줘.')
                    return
                # A model cannot forge `explicit`: only local resolution creates it.
                trusted = self.catalog.resolve(request, browser) if decision.get('explicit') else None
                if decision.get('explicit') and trusted != decision:
                    raise ValueError('UNTRUSTED_EXPLICIT_FLAG')
                if not this_revision and decision.get('explicit'):
                    with self.store.transaction(task) as db:
                        db.execute('UPDATE tasks SET direct=1 WHERE id=?', (ident,))
                    task['direct'] = 1
                # A planner response or local validation may have finished
                # after shutdown was requested. Do not begin a new dispatch.
                if self.stopping.is_set():
                    self.finish(task, 'PAUSED', '서비스 중단으로 다음 단계를 멈췄어. /resume으로 이어갈 수 있어.')
                    return
                key = prefix + str(len(calls))
                self.store.event(session, ident, 'TOOL_START', {'name': name, 'request_id': key}, claim=task)
                result = self.runner.call(task, name, args, key, tool['revision'], browser)
                if name in {'browser.search','browser.open_topic'} and result.completed:
                    # The user asked for this task's fresh search. Results are
                    # current-task evidence, unlike a re-open of a prior list.
                    router.protected_browser = False
                if not private_media:self.save_browser(session, browser, task)
                current = self.store.task(ident)
                if not self.store.owns(task):
                    return
                self.store.update_task(ident, claim=task, steps=current['steps'] + 1)
                self.store.event(session, ident, 'TOOL_RESULT', {'name': name, 'result': result.public()}, claim=task)
                if not result.completed:
                    state = 'UNKNOWN' if result.status in {'UNKNOWN', 'DISPATCHED'} else 'WAITING_INPUT' if result.status in {'NEED_INPUT', 'PREVIEW'} else 'FAILED'
                    self.finish(task, state, result.message)
                    return
        except NativeTransitionError:
            # Do not turn a backend failure into a different attempted finish.
            raise
        except Exception as error:
            if not self.store.owns(task):
                return
            code = str(error) if isinstance(error, ValueError) and re.fullmatch('[A-Z_]{1,80}', str(error)) else 'EXECUTION_OR_MODEL_UNAVAILABLE'
            self.store.event(session, ident, 'EXECUTION_BLOCKED', {'error_type': type(error).__name__, 'code': code}, claim=task)
            if code == 'MODEL_REPLY_CANCELLED':
                # In-flight reply generation has no effect authority. Keep
                # prior call evidence intact and only resume by user request.
                self.finish(task, 'PAUSED', '서비스 중단으로 답변 생성을 멈췄어. 진행 기록을 보존했고 /resume으로 이어갈 수 있어.')
                return
            message = '다음 단계나 응답을 확정하지 못해 진행 내용을 저장했어. 도구를 자동으로 재전송하지 않을게.'
            if code == 'MODEL_OUTPUT_TRUNCATED':
                message = '모델 출력 토큰 한도에 도달해 답변이 중단됐어. 미완성 답변을 완료 처리하지 않았어. 필요하면 답변 한도를 높이거나 범위를 나눠 다시 요청해 줘.'
            elif code == 'MODEL_PRIMARY_REQUEST_REJECTED':
                message = '외부 모델이 요청 또는 출력 토큰 한도를 거절했어. 다른 한도로 자동 재전송하지 않았어. 외부 모델 출력 한도 설정을 확인해 줘.'
            elif code == 'MODEL_CONTEXT_LIMIT':
                message = '로컬 모델의 문맥/출력 여유가 부족해 원문을 자르지 않고 멈췄어. 문맥 설정 또는 요청 범위를 확인해 줘.'
            elif code in {'MODEL_TOOL_FORMAT_INVALID', 'MODEL_TOOL_RECOVERY_FAILED'}:
                message = '모델이 정상적인 도구 호출 형식을 반환하지 못했어. 도구는 자동 재전송하지 않고 진행 내용을 보존했어.'
            elif code in {'MODEL_OUTPUT_INCOMPLETE', 'MODEL_REPLY_BUDGET_INVALID', 'MODEL_ANSWER_LIMIT'}:
                message = '모델이 완결된 답변을 반환하지 못했어. 미완성 답변은 완료 처리하지 않았어.'
            if code in {'BROWSER_RESULTS_REQUIRED', 'UNREQUESTED_URL'}:
                searches = [c['result'] for c in self.store.calls(ident) if c['name'] == 'web.search'
                            and c['id'].startswith(prefix) and c['result']
                            and ToolResult.restore(c['result']).completed]
                if searches:
                    message += '\n\n이미 확인한 검색 요약은 남길게. 본문을 읽은 것은 아니야.\n' + searches[-1]['message']
            self.finish(task, 'WAITING_INPUT', message)
        finally:
            # Never charge an old planner's elapsed time to a newer correction.
            if not isinstance(sys.exc_info()[1], NativeTransitionError) and self.store.owns(task, running=False):
                current = self.store.task(ident)
                try:
                    self.store.update_task(ident, claim=task, running=False, elapsed=current['elapsed'] + self.monotonic() - began)
                except ValueError as error:
                    if str(error) not in {'EXECUTOR_FENCED', 'TASK_FENCED'}:
                        raise

    def _foreground_work_exists(self):
        return self.store.row("SELECT 1 FROM tasks WHERE project=? AND state IN ('QUEUED','RUNNING') LIMIT 1",
                              (self.store.project,)) is not None

    def work_memory_tick(self, *, project=None, force=False, _ready_idle=False):
        """Only the Core worker writes the outbox; foreground tasks win."""
        if self.stopping.is_set():
            return
        now = self.monotonic()
        if _ready_idle:
            if now < self._work_memory_error_until:
                return
        else:
            if not force and now < self._next_work_memory_tick:
                return
            self._next_work_memory_tick = now + 1.0
        from work_memory import process_pending, audit_legacy_receipts
        try:
            guard = self.store.lock if _ready_idle else nullcontext()
            with guard:
                if _ready_idle:
                    if self.stopping.is_set() or self._foreground_work_exists():
                        return
                    if not self._pace_legacy_audit and now < self._next_work_memory_tick and not self.store.row(
                            "SELECT 1 FROM work_memory_outbox_v1 WHERE state='PENDING' AND next_attempt<=? LIMIT 1",
                            (self.store.clock(),)):
                        return
                    self._next_work_memory_tick = now + 1.0
                # Modern due work doesn't need a full old-projection audit
                # before each receipt. Pace it independently, with the same
                # bounded repair and read-time re-derivation for late evidence.
                paced = _ready_idle and self._pace_legacy_audit
                if (not paced or now >= self._next_legacy_audit) and (
                        not _ready_idle or self.store.row('SELECT 1 FROM work_memory_v1 LIMIT 1')):
                    audit_legacy_receipts(self.store, limit=10)
                    if paced:
                        self._next_legacy_audit = self.monotonic() + 1.0
            with guard:
                # The audit is not part of a receipt write. Yield the lock
                # and recheck arrivals after it, then publish at most one.
                if _ready_idle and (self.stopping.is_set() or self._foreground_work_exists()):
                    return
                if project is None:
                    due = self.store.row("SELECT project FROM work_memory_outbox_v1 WHERE state='PENDING' AND next_attempt<=? ORDER BY event_seq LIMIT 1", (self.store.clock(),))
                    if _ready_idle and not due:
                        return
                    project = due['project'] if due else self.store.project
                result = process_pending(self.store, project=project, limit=1)
            # While idle, a completed publication (or a durably deferred
            # attempt) permits another tick immediately. The worker loop
            # checks foreground tasks and shutdown again before every item.
            # Forced recall still processes only one item and keeps its pace.
            if not force and (result['processed'] or result['failed']):
                self._next_work_memory_tick = now
            return result
        except ValueError as error:
            if str(error) in {"EXECUTOR_FENCED", "TASK_FENCED"}:
                self.stopping.set()
                raise
            # No raw record or external error payload is logged.
            if _ready_idle:
                self._work_memory_error_until = now + 1.0
        except Exception:
            self._next_work_memory_tick = now + 30.0
            self._work_memory_error_until = self._next_work_memory_tick
        return None

    def _publish_ready_while_idle(self):
        """Opt-in standalone scheduler: an empty tick never defers a due receipt."""
        return self.work_memory_tick(_ready_idle=True)

    def recover_interrupted_stops(self):
        # Only an unacknowledged withdrawal is continued after executor
        # restart. This replays the idempotent revocation, not the tool.
        if not getattr(self.adapters,'themis',False) or not hasattr(self.adapters,'withdraw_approval'):
            return
        with self.gate:
            rows=self.store.rows("""SELECT t.id,t.session_id,t.revision,e.payload FROM tasks t
                JOIN events e ON e.seq=(SELECT seq FROM events WHERE task_id=t.id
                    AND kind IN ('TASK_STOP_REQUESTED','TASK_STOPPED','TASK_STOP_UNCERTAIN')
                    ORDER BY seq DESC LIMIT 1)
                WHERE t.project=? AND t.state='UNKNOWN' AND e.kind='TASK_STOP_REQUESTED'""",(self.store.project,))
            for row in rows:
                payload=json.loads(row['payload'])
                if payload.get('revision')==row['revision'] and payload.get('requested_state') in {'PAUSED','CANCELLED'}:
                    self._stop(row['session_id'],row['id'],payload['requested_state'])

    def recover_media_approvals(self):
        if not getattr(self.adapters,'themis',False) or not hasattr(self.adapters,'withdraw_approval'):
            return
        # A proposal can outlive its Core process. Withdraw or look up only;
        # recovery never proposes, approves or resubmits a media call.
        names = sorted(media_commands.NAMES)
        places = ','.join('?' for _ in names)
        for row in self.store.rows(f"""SELECT t.id,t.session_id,c.id AS call_id FROM tasks t JOIN calls c ON c.task_id=t.id
                WHERE t.project=? AND t.state IN ('PAUSED','UNKNOWN') AND c.name IN ({places})
                  AND c.state IN ('UNKNOWN','DISPATCHED','PREPARED','IN_FLIGHT')""", (self.store.project,*names)):
            stopped = self._stop(row['session_id'],row['id'],'PAUSED')
            if stopped['state']=='PAUSED':
                self.runner.status(row['call_id'],row['session_id'])

    def loop(self):
        try:
            self.recover_interrupted_stops()
            self.recover_media_approvals()
        except NativeTransitionError:
            self.stopping.set()
            raise
        while True:
            if self._ready_idle_publication:
                # Clear before reading durable work, never between the empty
                # read and the wait: arrivals there must wake the next pass.
                self.wake.clear()
            if self.stopping.is_set():
                return
            row = self.store.row("SELECT id FROM tasks WHERE state='QUEUED' AND project=? ORDER BY created LIMIT 1", (self.store.project,))
            if row:
                try:
                    self.run(row['id'])
                except NativeTransitionError:
                    self.stopping.set()
                    raise
                except ValueError as error:
                    if str(error) != 'EXECUTOR_FENCED':
                        raise
                    self.stopping.set()
                    return
            else:
                try:
                    result = (self._publish_ready_while_idle() if self._ready_idle_publication
                              else self.work_memory_tick())
                    if result and (result['processed'] or result['failed']):
                        continue
                except ValueError as error:
                    if str(error) == 'EXECUTOR_FENCED':
                        self.stopping.set()
                        return
                    raise
                self.wake.wait(0.5)
                if not self._ready_idle_publication:
                    self.wake.clear()
