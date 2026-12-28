"""Deliver a single explicit PC wake decision to its originating conversation.

Only read a persisted receipt while a client is reading its own task or events.
This path cannot submit, resume, dispatch, query a provider, or invoke a model.
"""
import json
import threading
import time

from .themis_policy import APPROVAL_TTL
from .types import ToolResult, encoded, safe_text


PENDING = """
SELECT c.id,c.task_id,c.result,c.revision,c.fence,c.created,t.session_id,t.state,
       t.request,t.project,t.revision AS task_revision,t.tag FROM calls c
JOIN tasks t ON t.id=c.task_id
WHERE t.session_id=? AND t.project=? AND (? IS NULL OR t.id=?)
  AND ((t.state='UNKNOWN' AND t.steps=1) OR (t.state='PAUSED' AND t.steps IN (0,1)))
  AND t.direct=1 AND t.revision=0 AND c.id=t.id||'_0_0'
  AND c.name='pc.wake' AND c.args='{}' AND c.state='UNKNOWN' AND c.phase='ATTEMPTED'
  AND ((json_valid(c.result) AND json_extract(c.result,'$.evidence.wake_receipt')=1 AND
       ((json_extract(c.result,'$.code')='USER_APPROVAL_REQUIRED'
         AND json_extract(c.result,'$.evidence.approval_pending')=1)
        OR json_extract(c.result,'$.code')='WAKE_REPLY_MISSING'))
    OR (c.result IS NULL AND t.state='PAUSED' AND EXISTS (
        SELECT 1 FROM call_phases p WHERE p.call_id=c.id AND p.phase='ATTEMPTED'
        AND p.source='THEMIS_WAKE_IPC_BOUNDARY' AND p.fence=c.fence AND p.owner_token=c.owner_token)))
ORDER BY c.created"""


class WakeReceipts:
    def __init__(self, task, peer, clock=time.monotonic):
        self.task, self.peer, self.clock = task, peer, clock
        self.lock = threading.Lock()
        self.last_read = {}
        # A console reads events five times per second. Keep unrelated tool
        # history out of this lookup even when the ledger grows.
        with task.store.transaction() as db:
            db.execute("CREATE INDEX IF NOT EXISTS wake_receipt_candidates ON calls(created,task_id) "
                       "WHERE name='pc.wake' AND state='UNKNOWN' AND phase='ATTEMPTED'")

    def poll(self, session, ident=None):
        if ident is not None and not isinstance(ident, str):
            return
        store = self.task.store
        with self.lock:
            now = self.clock()
            self.last_read = {k:t for k,t in self.last_read.items() if t > now-60}
            rows = store.rows(PENDING, (session,store.project,ident,ident))
            # Old pending requests must not starve newer decisions.
            def previous(r):
                return self.last_read.get(r['id'], float('-inf'))
            row = min(rows, key=previous, default=None)
            if not row or previous(row) > now-1:
                return
            key = row['id']
            self.last_read[key] = now
        try:
            data = self.peer.request('wake.receipt', session=session, request_id=key,
                                     revision=row['revision'])
        except (OSError, ValueError) as error:
            # Only a definitive missing-ID reply after the approval window
            # ends an orphaned lookup. Outages are never evidence of absence.
            if (not isinstance(error,ValueError) or str(error)!='APPROVAL_NOT_FOUND'
                    or store.clock()<row['created']+APPROVAL_TTL):
                return
            data=ToolResult('UNKNOWN','해당 요청의 승인 기록을 찾지 못했어. 전송 여부는 미확정이며 다시 보내지 않을게.',
                            request_id=key,code='WAKE_RECORD_MISSING').public()
        if not isinstance(data, dict) or data.get('request_id') != key:
            return
        if (data.get('status') not in ('OBSERVED','DISPATCHED','UNKNOWN','FAILED','REJECTED')
                or (data['status']=='DISPATCHED' and data.get('code')!='ACCEPTED')
                or not isinstance(data.get('message'), str) or not data['message'].strip()
                or not isinstance(data.get('evidence'), dict) or data['evidence'].get('approval_pending')):
            return
        result = ToolResult.restore(data)
        answer = safe_text(result.message, 8000)
        state = 'COMPLETED' if result.completed else (
            'UNKNOWN' if result.status in ('DISPATCHED','UNKNOWN') else 'FAILED')
        try:
            with self.task.gate, store.transaction() as db:
                # Re-evaluate after IPC. Pause, cancel, manual reconciliation and
                # executor takeover all take precedence over a late receipt.
                current = db.execute(PENDING, (session,store.project,row['task_id'],row['task_id'])).fetchone()
                if not current or dict(current) != row:
                    return
                stamp = store.clock()
                phase = {'DISPATCHED':'ACCEPTED','UNKNOWN':'ATTEMPTED'}.get(result.status,'RESULT_CONFIRMED')
                if phase != 'ATTEMPTED':
                    db.execute('INSERT INTO call_phases(call_id,phase,state,source,owner_token,fence,created) '
                               'VALUES(?,?,?,?,?,?,?)',(key,phase,result.status,'THEMIS_RECEIPT',
                                                        store.executor_token,row['fence'],stamp))
                db.execute('UPDATE calls SET state=?,phase=?,result=?,updated=? WHERE id=?',
                           (result.status,phase,encoded(result.public()),stamp,key))
                if state in {'COMPLETED','FAILED'}:
                    # Reuse the ordinary Task.finish bookkeeping in this same
                    # transaction: task state, turn, TASK_FINISHED and the
                    # work-memory outbox row bound to that event revision.
                    self.task.record_finish_db(db, row['task_id'], session, state,
                                               answer, revision=row['task_revision'],operation='wake')
                else:
                    task_row=store.task(row['task_id'],session)
                    store.transition_task_db(db,task_row,'wake',state,answer=answer)
                    store.append_turn_db(db, session,'assistant',answer)
                for kind,payload in (
                    ('RESULT_RECONCILED',dict(request_id=key,previous_state='UNKNOWN',
                                              previous_result=json.loads(row['result']) if row['result'] else None,
                                              result=result.public())),
                    ('APPROVAL_RESULT',dict(request_id=key,state=state,message=answer))):
                    db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                               (row['task_id'],session,kind,encoded(payload),stamp))
        except Exception:
            # A failed commit leaves the receipt pending; allow immediate retry
            # instead of waiting for the read throttle window.
            with self.lock:
                self.last_read.pop(key, None)
            raise
