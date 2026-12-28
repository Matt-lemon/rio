"""Fenced call ledger; transport attempts and observed outcomes are separate."""
from __future__ import annotations

import json
import re

from .types import ToolResult, encoded
from .lifecycle import call_binding, require_binding
from .capability import valid_output
from . import coding, media_commands


PHASE_RANK = {'LEGACY_UNCLASSIFIED': -1, 'PREPARED': 0, 'ATTEMPTED': 1, 'ACCEPTED': 2, 'RESULT_CONFIRMED': 3}
UNRESOLVED = {'UNKNOWN', 'DISPATCHED', 'IN_FLIGHT', 'PREPARED'}


class Progress:
    def __init__(self, runner, claim, key):
        self.runner, self.claim, self.key = runner, claim, key

    def attempted(self, source='ADAPTER_BOUNDARY'):
        # This commit must succeed before crossing the dispatch boundary.
        self.runner.phase(self.key, 'ATTEMPTED', source, self.claim, running=True)

    def accepted(self, source='STRUCTURED_RECEIPT'):
        self.runner.phase(self.key, 'ACCEPTED', source, self.claim)


class ToolRunner:
    def __init__(self, store, catalog, adapters):
        self.store, self.catalog, self.adapters = store, catalog, adapters

    @staticmethod
    def unresolved(call):
        # Old RETURNED recorded only delivery of an opaque reply, not execution.
        # Preserve that historical row while refusing to use it as completion.
        return call['state'] in UNRESOLVED or (call.get('phase') == 'LEGACY_UNCLASSIFIED'
                     and call.get('effect') == 'control' and call['state'] == 'RETURNED'
                    and call.get('name', '').startswith('legacy.'))

    @staticmethod
    def _confirmed_reviewed_result(row):
        if (row['name'] in (media_commands.NAMES | {coding.NAME}) and row['phase'] == 'RESULT_CONFIRMED'
                and not ToolRunner.unresolved(dict(row)) and row['result']):
            return ToolResult.restore(json.loads(row['result']))
        return None

    def phase(self, key, phase, source, claim=None, *, running=False, result=None, descriptor=None):
        with self.store.transaction(claim, running=running, revision=running) as db:
            row = db.execute('SELECT c.* FROM calls c JOIN tasks t ON t.id=c.task_id WHERE c.id=? AND t.project=?', (key,self.store.project)).fetchone()
            if row is None:
                raise ValueError('REQUEST_NOT_FOUND')
            if claim is not None and row['task_id'] != claim['id']:
                raise ValueError('REQUEST_ID_CONFLICT')
            if result is not None and (confirmed := self._confirmed_reviewed_result(row)) is not None:
                return confirmed
            state = result.status if result is not None else row['state']
            if result is None and phase == 'ATTEMPTED' and state == 'PREPARED':
                state = 'IN_FLIGHT'
            elif result is None and phase == 'ACCEPTED' and state in UNRESOLVED:
                state = 'DISPATCHED'
            current_phase = phase if PHASE_RANK[phase] >= PHASE_RANK[row['phase']] else row['phase']
            db.execute('INSERT INTO call_phases(call_id,phase,state,source,owner_token,fence,created) VALUES(?,?,?,?,?,?,?)',
                       (key, phase, state, source, self.store.executor_token or 0, claim['fence'] if claim else 0, self.store.clock()))
            db.execute('UPDATE calls SET phase=?,state=?,result=COALESCE(?,result),updated=? WHERE id=?',
                       (current_phase, state, encoded(result.public()) if result else None, self.store.clock(), key))
            if result is not None and phase == 'RESULT_CONFIRMED' and row['name'] == coding.NAME:
                proof = coding.test_pass_for_write(row, claim['session_id'], result) if claim is not None else None
                db.execute('UPDATE calls SET coding_test_pass=? WHERE id=?', (proof, key))
            if descriptor is not None and result is not None and state in {'OBSERVED','SUCCEEDED'} and phase=='RESULT_CONFIRMED':
                from .types import fingerprint
                proof={'call_id':key,'capability_id':descriptor['capability_id'],'capability_version':descriptor['version'],
                       'capability_revision':row['revision'],'implementation_revision':descriptor['implementation_revision'],
                       'task_revision':claim['revision'],'args_sha256':fingerprint(json.loads(row['args'])),
                       'result_sha256':fingerprint(result.public())}
                db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                    (row['task_id'],claim['session_id'],'CALL_CAPABILITY_EVIDENCE',encoded(proof),self.store.clock()))

    def call(self, task, name, arguments, request_id, revision, browser):
        if not re.fullmatch(r'[A-Za-z0-9_-]{8,100}', request_id):
            raise ValueError('INVALID_REQUEST_ID')
        tool = self.catalog.check(name, arguments, revision)
        effect = self.catalog.effect(tool, arguments)
        with self.store.transaction(task) as db:
            old = db.execute('SELECT * FROM calls WHERE id=?', (request_id,)).fetchone()
            if old:
                # An opaque legacy receipt is evidence of uncertainty only.
                # Its old catalog revision is preserved, never accepted for dispatch.
                opaque = old['state'] == 'RETURNED' and self.unresolved(dict(old))
                if old['args'] != encoded(arguments):
                    raise ValueError('REQUEST_ID_CONFLICT')
                require_binding(
                    call_binding(old['id'],old['task_id'],old['name'],old['args'],old['revision'],old['effect']),
                    call_binding(request_id,task['id'],name,encoded(arguments),old['revision'] if opaque else revision,effect),
                    self.store.lifecycle_pipe)
                if opaque:
                    return ToolResult('UNKNOWN', '과거 응답은 실행 결과의 증거가 아니야. 원본을 보존하고 재전송하지 않을게.', request_id=request_id)
                return ToolResult.restore(json.loads(old['result'])) if old['result'] else ToolResult(
                    'UNKNOWN', '이전 요청 결과가 미확정이야. 다시 보내지 않을게.', request_id=request_id)
            now = self.store.clock()
            db.execute('INSERT INTO calls(id,task_id,name,args,revision,effect,state,result,created,updated,owner_token,fence,phase,task_revision) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                       (request_id, task['id'], name, encoded(arguments), revision, effect, 'PREPARED', None, now, now,
                        task['owner_token'], task['fence'], 'PREPARED', task['revision'] if name == coding.NAME else None))
            db.execute('INSERT INTO call_phases(call_id,phase,state,source,owner_token,fence,created) VALUES(?,?,?,?,?,?,?)',
                       (request_id, 'PREPARED', 'PREPARED', 'DURABLE_RESERVATION', task['owner_token'], task['fence'], now))
        progress = Progress(self, task, request_id)
        try:
            # A takeover uses the same OS lock. It cannot overlap an old live
            # dispatch; death releases the lock. SQLite tokens fence late writes.
            with self.store.dispatch_lock():
                checked = self.catalog.check(name, arguments, revision)
                with self.store.transaction(task):
                    pass
                if hasattr(self.adapters, 'call_tracked'):
                    result = self.adapters.call_tracked(checked, arguments, request_id, browser, progress)
                else:
                    progress.attempted()
                    result = (self.adapters.call_checked(checked, arguments, request_id, browser)
                              if hasattr(self.adapters, 'call_checked') else self.adapters.call(name, arguments, request_id, browser))
                if not valid_output(result, request_id):
                    result = ToolResult('UNKNOWN', '도구 결과의 형식이나 요청 ID를 확인하지 못했어. 재전송하지 않을게.')
        except ValueError as error:
            if str(error) in {'EXECUTOR_FENCED', 'TASK_FENCED'}:
                raise
            code = str(error) if str(error) in {'TOOL_OR_ARGUMENTS_CHANGED', 'TOOL_REVISION_CHANGED'} else 'ADAPTER_ERROR'
            result = ToolResult('REJECTED' if code.startswith('TOOL_') else 'UNKNOWN',
                                '도구 설정이나 실행 결과를 확인하지 못했어. 자동으로 다시 보내지 않을게.', code=code)
        except Exception:
            result = ToolResult('UNKNOWN' if effect != 'read' else 'UNAVAILABLE',
                                '도구 연결이나 결과를 확인하지 못했어. 자동으로 다시 실행하지 않을게.', code='ADAPTER_UNAVAILABLE')
        result.request_id = request_id
        terminal = result.status not in UNRESOLVED
        if terminal:
            confirmed = self.phase(request_id, 'RESULT_CONFIRMED', 'STRUCTURED_ADAPTER_RESULT', task, result=result,
                                   descriptor=tool if 'capability_id' in tool else None)
            if confirmed is not None:
                return confirmed
        else:
            with self.store.transaction(task, running=False, revision=False) as db:
                if name == coding.NAME or name in media_commands.NAMES:
                    # A separate status lookup can win while the original
                    # approval-wait response is still in transit.
                    current = db.execute('SELECT * FROM calls WHERE id=?', (request_id,)).fetchone()
                    if (confirmed := self._confirmed_reviewed_result(current)) is not None:
                        return confirmed
                db.execute('UPDATE calls SET state=?,result=?,updated=? WHERE id=?',
                           (result.status, encoded(result.public()), self.store.clock(), request_id))
        return result

    def status(self, request_id, session):
        row = self.store.row('SELECT calls.*,tasks.session_id FROM calls JOIN tasks ON tasks.id=calls.task_id WHERE calls.id=? AND tasks.project=?', (request_id,self.store.project))
        if row is None or row['session_id'] != session:
            raise ValueError('REQUEST_NOT_FOUND')
        if row['result']:
            result = ToolResult.restore(json.loads(row['result']))
            if not self.unresolved(row):
                return result
        try:
            result = self.adapters.status(row['name'], json.loads(row['args']), request_id)
            if not valid_output(result, request_id):
                raise ValueError('RESULT_ID_MISMATCH')
            if result.status not in {'SUCCEEDED', 'OBSERVED', 'SCHEDULED', 'FAILED', 'REJECTED', 'CANCELLED', 'UNKNOWN', 'DISPATCHED'}:
                raise ValueError('NO_EXISTING_RESULT')
        except Exception:
            return ToolResult('UNKNOWN', '이전 결과 조회에 실패했어. 요청을 다시 보내지 않을게.',
                              request_id=request_id, code='RESULT_LOOKUP_UNAVAILABLE')
        result.request_id = request_id
        if row['name']=='pc.wake' and result.status=='DISPATCHED' and result.code=='ACCEPTED':
            # Acceptance is a durable historical observation, not boot success.
            # Preserve it once on manual resume/status without sending again.
            with self.store.transaction() as db:
                current=db.execute('SELECT * FROM calls WHERE id=?',(request_id,)).fetchone()
                if current['result'] and not self.unresolved(dict(current)):
                    return ToolResult.restore(json.loads(current['result']))
                if current['phase'] not in {'ACCEPTED','RESULT_CONFIRMED'}:
                    now=self.store.clock()
                    db.execute('INSERT INTO call_phases(call_id,phase,state,source,owner_token,fence,created) VALUES(?,?,?,?,?,?,?)',
                               (request_id,'ACCEPTED','DISPATCHED','EXISTING_ID_LOOKUP',self.store.executor_token or 0,0,now))
                    db.execute("UPDATE calls SET state='DISPATCHED',phase='ACCEPTED',result=?,updated=? WHERE id=?",
                               (encoded(result.public()),now,request_id))
            return result
        if (row['name']==coding.NAME and result.status=='UNKNOWN'
                and result.code=='CODING_RESULT_UNCONFIRMED'):
            # A reviewed runner's pending receipt supersedes the earlier
            # approval-wait message, but is not a confirmed terminal result.
            with self.store.transaction() as db:
                current=db.execute('SELECT * FROM calls WHERE id=?',(request_id,)).fetchone()
                if current['result'] and not self.unresolved(dict(current)):
                    return ToolResult.restore(json.loads(current['result']))
                value=encoded(result.public())
                if current['result']!=value or current['state']!='UNKNOWN':
                    db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                               (row['task_id'],session,'RESULT_LOOKUP_UNCONFIRMED',encoded({'request_id':request_id,
                                'previous_state':current['state'],'previous_result':json.loads(current['result']) if current['result'] else None,
                                'result':result.public()}),self.store.clock()))
                    db.execute("UPDATE calls SET state='UNKNOWN',result=?,updated=? WHERE id=?",(value,self.store.clock(),request_id))
            return result
        if result.status not in UNRESOLVED:
            # Result lookup is allowed under the new owner, never a new dispatch.
            with self.store.transaction() as db:
                current = db.execute('SELECT * FROM calls WHERE id=?', (request_id,)).fetchone()
                if current['result'] and not self.unresolved(dict(current)):
                    return ToolResult.restore(json.loads(current['result']))
                db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                           (row['task_id'], session, 'RESULT_RECONCILED', encoded({'request_id': request_id,
                            'previous_state': current['state'], 'previous_result': json.loads(current['result']) if current['result'] else None,
                            'result': result.public()}), self.store.clock()))
                # A definitive denial/expiry is a result, never a backend receipt.
                # Keep existing receipts intact without synthesizing a second one.
                phases = ['RESULT_CONFIRMED']
                if (current['phase'] != 'ACCEPTED' and result.completed
                        and result.evidence.get('commands_sent') != 0):
                    phases.insert(0, 'ACCEPTED')
                for phase in phases:
                    db.execute('INSERT INTO call_phases(call_id,phase,state,source,owner_token,fence,created) VALUES(?,?,?,?,?,?,?)',
                               (request_id, phase, result.status, 'EXISTING_ID_LOOKUP', self.store.executor_token or 0, 0, self.store.clock()))
                proof = coding.test_pass_for_write(current, session, result)
                db.execute("UPDATE calls SET state=?,result=?,phase='RESULT_CONFIRMED',coding_test_pass=?,updated=? WHERE id=?",
                           (result.status, encoded(result.public()), proof, self.store.clock(), request_id))
        return result

    def history(self, request_id, session):
        row = self.store.row('SELECT calls.id,calls.phase,calls.state,tasks.session_id FROM calls JOIN tasks ON tasks.id=calls.task_id WHERE calls.id=? AND tasks.project=?', (request_id,self.store.project))
        if row is None or row['session_id'] != session:
            raise ValueError('REQUEST_NOT_FOUND')
        return {'request_id': request_id, 'phase': row['phase'], 'state': row['state'],
                'transitions': self.store.rows('SELECT phase,state,source,owner_token,fence,created FROM call_phases WHERE call_id=? ORDER BY seq', (request_id,))}
