"""Virtual-clock tests of the opt-in scheduler, independent of NTFS timing."""
from unittest.mock import Mock

import pytest

from core.execution.standalone import local_task
from core.execution.service import LocalApplication
from core.execution.store import Store
import work_memory as wm


SESSION = 'a' * 32


@pytest.fixture
def worker(tmp_path):
    stamp = Mock(return_value=1000.0)
    store = Store(tmp_path/'state', clock=stamp, project='rio')
    try:
        task = local_task(store, ready_idle_publication=True)
        task.monotonic = stamp
        yield task, store, stamp
    finally:
        store.close()


@pytest.fixture
def paced_worker(tmp_path):
    stamp = Mock(return_value=1000.0)
    store = Store(tmp_path/'state', clock=stamp, project='rio')
    try:
        task = local_task(store, ready_idle_publication=True, pace_legacy_audit=True)
        task.monotonic = stamp
        yield task, store, stamp
    finally:
        store.close()


def submit(task):
    return task.submit(SESSION, '/core status')['id']


def count(store):
    return store.row('SELECT COUNT(*) AS n FROM work_memory_v1')['n']


def test_empty_boot_tick_does_not_hold_ready_work_or_open_empty_audit(worker, monkeypatch):
    task, store, stamp = worker
    audit = Mock(wraps=wm.audit_legacy_receipts)
    monkeypatch.setattr(wm, 'audit_legacy_receipts', audit)
    assert task._publish_ready_while_idle() is None
    audit.assert_not_called()
    for _ in range(3):
        submit(task)
    before = stamp.return_value

    def wait(timeout):
        assert timeout == 0.5 and count(store) == 3  # no wait until the drain is complete
        task.stopping.set()

    monkeypatch.setattr(task.wake, 'wait', wait)
    task.loop()
    assert stamp.return_value == before
    assert store.row("SELECT COUNT(*) AS n FROM work_memory_outbox_v1 WHERE state='DONE'") == {'n': 3}
    assert audit.call_count == 3  # before each subsequent receipt and on the final sweep


def test_a_new_foreground_commit_between_empty_lookup_and_wait_is_not_lost(worker, monkeypatch):
    task, store, _ = worker
    task.run(submit(task))  # leave a ready receipt
    publish = task._publish_ready_while_idle
    events = []

    def idle():
        events.append(submit(task))  # after loop found no queued task
        assert publish() is None  # rechecks under the ledger lock, instead of publishing

    def wait(timeout):
        assert timeout == 0.5 and task.wake.is_set()
        assert count(store) == 0

    def run(ident):
        assert events == [ident]
        task.stopping.set()

    monkeypatch.setattr(task, '_publish_ready_while_idle', idle)
    monkeypatch.setattr(task.wake, 'wait', wait)
    monkeypatch.setattr(task, 'run', run)
    task.loop()
    assert len(events) == 1 and count(store) == 0


def test_due_drain_rechecks_foreground_between_individual_receipts(worker, monkeypatch):
    task, store, _ = worker
    for _ in range(3):
        task.run(submit(task))
    original = wm.process_pending
    events = []

    def pending(*args, **kwargs):
        assert kwargs['limit'] == 1
        result = original(*args, **kwargs)
        events.append(submit(task))
        return result

    def run(ident):
        assert events == [ident] and count(store) == 1
        task.stopping.set()

    monkeypatch.setattr(wm, 'process_pending', pending)
    monkeypatch.setattr(task, 'run', run)
    task.loop()
    assert len(events) == 1 and count(store) == 1


def test_ready_receipt_yields_to_foreground_even_after_legacy_audit(worker, monkeypatch):
    task, store, _ = worker
    task.run(submit(task))
    assert task._publish_ready_while_idle()['processed'] == 1
    second = submit(task)
    task.run(second)
    old_audit = wm.audit_legacy_receipts

    def audit(*args, **kwargs):
        result = old_audit(*args, **kwargs)
        submit(task)  # model a committed foreground arrival during the audit pass
        return result

    monkeypatch.setattr(wm, 'audit_legacy_receipts', audit)
    assert task._publish_ready_while_idle() is None
    assert count(store) == 1
    assert store.row('SELECT state FROM work_memory_outbox_v1 WHERE task_id=?', (second,)) == {'state': 'PENDING'}


def test_receipt_retry_time_and_unexpected_error_backoff_are_independent(worker, monkeypatch):
    task, store, stamp = worker
    bad = submit(task)
    good = submit(task)
    for ident in (bad, good):
        task.run(ident)
    original = wm.build_candidate

    def build(store, **kwargs):
        if kwargs['task_id'] == bad:
            raise ValueError('synthetic retry')
        return original(store, **kwargs)

    with monkeypatch.context() as point:
        point.setattr(wm, 'build_candidate', build)
        result = task._publish_ready_while_idle()
        assert len(result['failed']) == 1 and result['processed'] == 0
    deferred = store.row('SELECT attempt_count,next_attempt,state FROM work_memory_outbox_v1 WHERE task_id=?', (bad,))
    assert deferred['attempt_count'] == 1 and deferred['state'] == 'PENDING'
    assert deferred['next_attempt'] > stamp.return_value
    assert task._publish_ready_while_idle()['processed'] == 1
    assert task._publish_ready_while_idle() is None
    assert store.rows('SELECT task_id FROM work_memory_v1') == [{'task_id': good}]
    stamp.return_value = deferred['next_attempt']
    with monkeypatch.context() as point:
        point.setattr(wm, 'process_pending', Mock(side_effect=RuntimeError('synthetic failure')))
        assert task._publish_ready_while_idle() is None
    task.run(submit(task))  # new ready outbox evidence must not break the global backoff
    stamp.return_value = deferred['next_attempt'] + 29.9
    assert task._publish_ready_while_idle() is None
    assert count(store) == 1
    stamp.return_value = deferred['next_attempt'] + 30.0
    assert task._publish_ready_while_idle()['processed'] == 1
    assert task._publish_ready_while_idle()['processed'] == 1
    pending_at_shutdown = submit(task)
    task.run(pending_at_shutdown)
    task.stopping.set()
    assert task._publish_ready_while_idle() is None
    assert count(store) == 3
    assert store.row('SELECT state FROM work_memory_outbox_v1 WHERE task_id=?', (pending_at_shutdown,)) == {'state': 'PENDING'}


def test_paced_audit_does_not_throttle_due_receipts_or_spin_when_empty(paced_worker, monkeypatch):
    task, store, stamp = paced_worker
    audit = Mock(wraps=wm.audit_legacy_receipts)
    publish = Mock(wraps=wm.process_pending)
    monkeypatch.setattr(wm, 'audit_legacy_receipts', audit)
    monkeypatch.setattr(wm, 'process_pending', publish)
    assert task._publish_ready_while_idle() is None  # empty startup
    publish.assert_not_called()
    ids = [submit(task) for _ in range(6)]
    waits = []

    def wait(timeout):
        assert timeout == 0.5 and count(store) == len(ids)
        waits.append(timeout)
        if len(waits) == 3:
            task.stopping.set()

    monkeypatch.setattr(task.wake, 'wait', wait)
    task.loop()
    assert stamp.return_value == 1000.0
    audit.assert_called_once_with(store, limit=10)
    assert publish.call_count == len(ids) and all(c.kwargs['limit'] == 1 for c in publish.call_args_list)
    assert store.rows("SELECT DISTINCT state FROM work_memory_outbox_v1") == [{'state': 'DONE'}]
    assert store.rows("SELECT DISTINCT outcome FROM work_memory_v1") == [{'outcome': 'REPORTED'}]


@pytest.mark.parametrize('error_type, delay', [(ValueError, 1.0), (RuntimeError, 30.0)])
def test_paced_audit_still_repairs_late_evidence_and_honors_global_backoff(paced_worker, monkeypatch, error_type, delay):
    task, store, stamp = paced_worker
    ident = submit(task)
    task.run(ident)
    assert task._publish_ready_while_idle()['processed'] == 1
    assert task._publish_ready_while_idle() is None  # establish the audit watermark
    store.event(SESSION, ident, 'TEST_RUN', {'task_revision': 0, 'receipt': 'test_run:late',
                                            'status': 'FAILED', 'passed': 0, 'failed': 1})
    assert task._publish_ready_while_idle() is None
    assert store.row('SELECT outcome FROM work_memory_v1') == {'outcome': 'REPORTED'}
    with wm.WorkJournal.read_from_store(store) as journal:
        assert journal.recall('', authorized_project='rio').records[0]['outcome'] == 'FAILED'

    queued = submit(task)
    task.run(queued)
    with monkeypatch.context() as point:
        point.setattr(wm, 'process_pending', Mock(side_effect=error_type('synthetic worker failure')))
        assert task._publish_ready_while_idle() is None
    stamp.return_value = 1000.0 + delay - 0.1
    assert task._publish_ready_while_idle() is None
    assert store.row('SELECT state FROM work_memory_outbox_v1 WHERE task_id=?', (queued,)) == {'state': 'PENDING'}
    stamp.return_value = 1000.0 + delay
    assert task._publish_ready_while_idle()['processed'] == 1
    assert store.rows('SELECT outcome FROM work_memory_v1 ORDER BY event_seq') == [
        {'outcome': 'FAILED'}, {'outcome': 'REPORTED'},
    ]
    assert len(store.rows('SELECT * FROM work_memory_quarantine_v1')) == 1


def test_ipc_authority_only_reads_keep_project_isolation_and_queue_limit(paced_worker, monkeypatch):
    task, store, _ = paced_worker
    app = LocalApplication(store, task)
    foreign = 'f' * 32
    with store.transaction() as db:
        db.execute("INSERT INTO sessions(id,messages,updated,project,summary_version) VALUES(?,'[]',0,'other',1)",
                   (foreign,))

    def send(op, session=SESSION, **fields):
        return app.dispatch({'op': op, 'session': session, **fields})

    # An accidental full history load must fail this test, not supply test data.
    with monkeypatch.context() as point:
        point.setattr(store, 'session', Mock(side_effect=AssertionError('unexpected context reconstruction')))
        assert send('session.open')['session'] == SESSION
        assert send('task.events', after=0) == []
        assert send('work.recall')['pending'] == 0
        for op in ('task.events', 'task.status', 'work.recall', 'task.submit'):
            with pytest.raises(ValueError, match='SESSION_PROJECT_MISMATCH'):
                send(op, foreign, **({'request': '/core status'} if op == 'task.submit' else {}))
        ids = [send('task.submit', request='/core status')['id'] for _ in range(16)]
        with pytest.raises(ValueError, match='TASK_QUEUE_FULL'):
            send('task.submit', request='/core status')
        assert len(set(ids)) == 16 and send('task.status', id=ids[0])['state'] == 'QUEUED'
    task.run(ids[0])
    assert send('task.status', id=ids[0])['state'] == 'COMPLETED'
    assert len(store.calls(ids[0])) == 1
