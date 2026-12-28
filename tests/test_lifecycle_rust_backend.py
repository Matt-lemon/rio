"""Integration parity on separate synthetic Core DBs; no model/adapter dispatch."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sqlite3
import threading
from unittest.mock import Mock, call

import pytest

from core.execution.engine import Task
from core.execution.lifecycle import preflight_native_transition
from core.execution.service import Application
from core.execution.store import Store
from core.execution.types import ToolResult
from core.execution.wake_receipts import WakeReceipts
from work_memory import process_pending


SESSION = 'a' * 32
IDENT = 'b' * 32
KEY = IDENT + '_0_0'


@pytest.fixture(autouse=True)
def native(monkeypatch):
    path = Path(os.getenv('RIO_WORK_CONTRACT_RUST_BIN', ''))
    if not path.is_absolute() or not path.is_file():
        pytest.skip('set RIO_WORK_CONTRACT_RUST_BIN to the built contract executable')
    for key in ('RIO_LIFECYCLE_RUST_SHADOW', 'RIO_WORK_CONTRACT_MODE'):
        monkeypatch.delenv(key, raising=False)


def new_core(root, mode):
    store = Store(root, clock=lambda: 1000., project='rio-test', lifecycle=mode)
    adapters = Mock(themis=True)
    adapters.withdraw_approval.return_value = 'REVOKED'
    adapters.status.return_value = ToolResult('UNKNOWN', 'unconfirmed', request_id=KEY)
    task = Task(store, adapters=adapters)
    app = Application(store, task)
    app.dispatch({'op': 'session.open', 'session': SESSION})
    return app, adapters


def invoke(app, op, session=SESSION):
    return app.dispatch({'op': 'task.' + op, 'session': session, 'id': IDENT})


def seed(store, *, legacy=False):
    store.create_task(SESSION, 'review repository test logs', ident=IDENT, record_turn=True)
    claim = store.claim_task(IDENT)
    if legacy:
        with store.transaction(claim) as db:
            # Before dispatch provenance existed, delivery of an opaque control
            # reply was recorded as RETURNED with no verifiable result.
            db.execute("INSERT INTO calls(id,task_id,name,args,revision,effect,state,created,updated) "
                       "VALUES(?,?,'legacy.control','{}','v1','control','RETURNED',1000,1000)", (KEY, IDENT))
    return claim


@contextmanager
def backend_loss(store, monkeypatch, missing):
    if os.name != 'nt':
        # The non-Windows one-shot launcher still resolves the path per call.
        with monkeypatch.context() as point:
            point.setenv('RIO_WORK_CONTRACT_RUST_BIN', str(missing))
            yield None
        return
    pipe = store.lifecycle_pipe
    child = pipe._process
    assert child.poll() is None
    child.kill()
    child.wait(5)
    yield child
    assert pipe._process is None  # failing operation did not replay in a fresh child


def trace(root, mode):
    app, adapters = new_core(root, mode)
    store = app.store
    try:
        old = seed(store)
        out = [invoke(app, 'pause'), invoke(app, 'resume')]
        current = store.claim_task(IDENT)
        assert current['revision'] == 1 and current['fence'] == old['fence'] + 1
        app.task.finish(old, 'COMPLETED', 'stale result')
        app.task.finish(current, 'COMPLETED', 'review complete')
        app.task.finish(current, 'COMPLETED', 'duplicate result')
        out.append(invoke(app, 'cancel'))  # terminal is a no-op
        events = store.rows("SELECT * FROM events WHERE kind='TASK_FINISHED'")
        event, = events
        pending, = store.rows('SELECT * FROM work_memory_outbox_v1')
        assert (pending['event_seq'], pending['task_revision'], pending['task_id'], pending['project']) == (
            event['seq'], current['revision'], IDENT, store.project)
        process_pending(store, project=store.project, limit=10)
        process_pending(store, project=store.project, limit=10)
        finalized, = store.rows('SELECT * FROM work_memory_outbox_v1')
        assert finalized['state'] != 'PENDING' and finalized['receipt_id']
        assert not adapters.mock_calls
        return out, '\n'.join(store.db.iterdump())
    finally:
        store.close()


def test_same_input_python_rust_and_single_write_shadow(tmp_path):
    expected = trace(tmp_path/'python', 'python')
    assert trace(tmp_path/'rust', 'rust') == expected
    assert trace(tmp_path/'shadow', 'shadow') == expected


def test_backend_error_and_sql_failure_roll_back_without_reexecution(tmp_path, monkeypatch):
    app, adapters = new_core(tmp_path/'core', 'rust')
    store = app.store
    try:
        old = seed(store)
        before = list(store.db.iterdump())
        with backend_loss(store, monkeypatch, tmp_path/'missing') as child:
            with pytest.raises(ValueError, match='LIFECYCLE_RUST_ERROR'):
                invoke(app, 'pause')
        assert list(store.db.iterdump()) == before
        assert store.task(IDENT) == old
        invoke(app, 'pause')
        if child is not None:
            assert store.lifecycle_pipe._process is not child
            assert store.lifecycle_pipe._process.poll() is None
        store.db.execute("CREATE TRIGGER fail_resume BEFORE INSERT ON events WHEN NEW.kind='USER_RESUMED' "
                         "BEGIN SELECT RAISE(ABORT,'test fault'); END")
        before = list(store.db.iterdump())
        with pytest.raises(sqlite3.IntegrityError):
            invoke(app, 'resume')
        assert list(store.db.iterdump()) == before
        assert not adapters.mock_calls
    finally:
        store.close()


def test_recovery_legacy_uncertainty_and_session_scope(tmp_path):
    root = tmp_path/'core'
    first, _ = new_core(root, 'python')
    try:
        old = seed(first.store, legacy=True)
        # Project-bound v1 databases predate call-phase and task-revision
        # columns. Reopening must restore columns, not promote old evidence.
        first.store.db.execute('ALTER TABLE calls DROP COLUMN phase')
        first.store.db.execute('ALTER TABLE calls DROP COLUMN task_revision')
    finally:
        first.store.close()
    app, adapters = new_core(root, 'rust')
    store = app.store
    try:
        store.interrupted()
        state = store.task(IDENT)
        assert state['state'] == 'PAUSED' and state['owner_token'] == old['owner_token']
        with pytest.raises(ValueError, match='TASK_NOT_FOUND'):
            invoke(app, 'resume', 'c' * 32)
        assert invoke(app, 'resume')['state'] == 'UNKNOWN'
        assert invoke(app, 'resume')['state'] == 'UNKNOWN'
        legacy, = store.calls(IDENT)
        assert (legacy['state'], legacy['phase'], legacy['task_revision']) == ('RETURNED', 'LEGACY_UNCLASSIFIED', None)
        assert [call[0] for call in adapters.mock_calls] == ['status', 'status']
        assert store.claim_task(IDENT) is None
        assert store.rows('SELECT * FROM work_memory_outbox_v1') == []
    finally:
        store.close()


def test_recover_rolls_back_call_uncertainty_with_task_update(tmp_path, monkeypatch):
    app, adapters = new_core(tmp_path/'core', 'rust')
    store = app.store
    try:
        claim = seed(store, legacy=True)
        store.db.execute("UPDATE calls SET state='IN_FLIGHT' WHERE id=?", (KEY,))
        before = list(store.db.iterdump())
        with backend_loss(store, monkeypatch, tmp_path/'missing') as child:
            with pytest.raises(ValueError, match='LIFECYCLE_RUST_ERROR'):
                store.interrupted()
        assert list(store.db.iterdump()) == before
        assert store.task(IDENT) == claim
        assert store.calls(IDENT)[0]['state'] == 'IN_FLIGHT'
        store.interrupted()
        assert store.task(IDENT)['state'] == 'PAUSED'
        assert store.calls(IDENT)[0]['state'] == 'UNKNOWN'
        assert not adapters.mock_calls and not store.rows('SELECT * FROM work_memory_outbox_v1')
        if child is not None:
            assert store.lifecycle_pipe._process is not child
            assert store.lifecycle_pipe._process.poll() is None
    finally:
        store.close()


@pytest.mark.skipif(os.name != 'nt', reason='Windows fixed lifecycle child')
def test_windows_selected_image_and_digest_stay_fixed_after_environment_changes(tmp_path, monkeypatch):
    app, adapters = new_core(tmp_path/'core', 'rust')
    store = app.store
    try:
        before = list(store.db.iterdump())
        pipe = store.lifecycle_pipe
        old = pipe._process
        monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_BIN', str(tmp_path/'missing.exe'))
        monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_SHA256', '0' * 64)
        preflight_native_transition(pipe)
        assert pipe._process is old and old.poll() is None
        with backend_loss(store, monkeypatch, tmp_path/'missing.exe'):
            with pytest.raises(ValueError, match='LIFECYCLE_RUST_ERROR'):
                preflight_native_transition(pipe)
        preflight_native_transition(pipe)
        assert pipe._process is not old and pipe._process.poll() is None
        assert list(store.db.iterdump()) == before and not adapters.mock_calls
    finally:
        store.close()


def test_claim_race_across_connections_and_takeover(tmp_path):
    root = tmp_path/'core'
    app, _ = new_core(root, 'rust')
    a = app.store
    b = Store(root, project=a.project, lifecycle='rust')
    try:
        a.create_task(SESSION, 'review logs', ident=IDENT)
        b.executor_token = a.executor_token  # two connections of the same generation
        barrier = threading.Barrier(2, timeout=5)

        def claim(store):
            barrier.wait()
            return store.claim_task(IDENT)

        with ThreadPoolExecutor(max_workers=2) as pool:
            won, = [row for row in pool.map(claim, [a, b]) if row is not None]
        assert won['fence'] == 1
        b.executor_token = None
        b.activate_executor()
        b.interrupted()
        assert b.task(IDENT)['state'] == 'PAUSED'
        assert not a.owns(won, running=False, revision=False)
    finally:
        b.close()
        a.close()


def test_crashed_stop_only_retries_bound_withdrawal(tmp_path):
    class ProcessLoss(BaseException):
        pass

    root = tmp_path/'core'
    app, adapters = new_core(root, 'rust')
    try:
        seed(app.store, legacy=True)
        adapters.withdraw_approval.side_effect = ProcessLoss
        with pytest.raises(ProcessLoss):
            invoke(app, 'cancel')
        assert app.store.task(IDENT)['state'] == 'UNKNOWN'
    finally:
        app.store.close()
    app, adapters = new_core(root, 'rust')
    try:
        app.store.interrupted()
        app.task.recover_interrupted_stops()
        app.task.recover_interrupted_stops()
        assert app.store.task(IDENT)['state'] == 'CANCELLED'
        session, call = adapters.withdraw_approval.call_args.args
        assert session == SESSION and call['id'] == KEY
        assert [call[0] for call in adapters.mock_calls] == ['withdraw_approval']
    finally:
        app.store.close()


def test_wake_receipt_rolls_back_and_is_not_published_twice(tmp_path):
    def finish_binding(store):
        # Count all terminal events/outbox rows in this fixture, so a duplicate
        # or a misbound row is not hidden by a filter on the expected scope.
        event, = store.rows("SELECT seq,task_id,session_id,payload FROM events WHERE kind='TASK_FINISHED'")
        outbox, = store.rows('SELECT * FROM work_memory_outbox_v1')
        finished = store.task(IDENT, SESSION)
        payload = json.loads(event['payload'])
        assert event['task_id'] == outbox['task_id'] == finished['id'] == IDENT
        assert event['session_id'] == finished['session_id'] == SESSION
        assert outbox['project'] == finished['project'] == store.project
        assert payload['task_revision'] == outbox['task_revision'] == finished['revision']
        assert payload['state'] == finished['state'] == 'COMPLETED'
        assert event['seq'] == outbox['event_seq']
        return event, outbox

    root = tmp_path/'core'
    peer = Mock()
    receipt_result = ToolResult('OBSERVED', 'wake observed', request_id=KEY).public()
    peer.request.return_value = receipt_result
    clock = Mock(return_value=1000.)
    app, adapters = new_core(root, 'rust')
    store = app.store
    try:
        claim = seed(store)
        with store.transaction(claim) as db:
            db.execute("UPDATE tasks SET direct=1,steps=1 WHERE id=?", (IDENT,))
            db.execute("INSERT INTO calls(id,task_id,name,args,revision,effect,state,result,created,updated,phase) "
                       "VALUES(?,?,'pc.wake','{}','v1','control','UNKNOWN',?,1000,1000,'ATTEMPTED')",
                       (KEY, IDENT, '{"evidence":{"wake_receipt":true},"code":"WAKE_REPLY_MISSING"}'))
            store.transition_task_db(db, claim, 'finish', 'UNKNOWN')
        app.wake_receipts = WakeReceipts(app.task, peer, clock=clock)
        store.db.execute("CREATE TRIGGER fail_outbox BEFORE INSERT ON work_memory_outbox_v1 "
                         "BEGIN SELECT RAISE(ABORT,'test fault'); END")
        before = list(store.db.iterdump())
        with pytest.raises(sqlite3.IntegrityError):
            invoke(app, 'status')
        assert list(store.db.iterdump()) == before
        store.db.execute('DROP TRIGGER fail_outbox')
        assert invoke(app, 'status')['state'] == 'COMPLETED'
        clock.return_value += 2  # Do not let the lookup throttle hide a duplicate.
        assert invoke(app, 'status')['state'] == 'COMPLETED'
        events_request = {'op': 'task.events', 'session': SESSION}
        events = app.dispatch(events_request)
        assert [item['kind'] for item in events if item['kind'] in {'RESULT_RECONCILED', 'APPROVAL_RESULT'}] == [
            'RESULT_RECONCILED', 'APPROVAL_RESULT']
        reads = [call.request('wake.receipt', session=SESSION, request_id=KEY, revision='v1')] * 2
        assert peer.mock_calls == reads  # first transaction rolled back; retry reads the same receipt only
        event, pending = finish_binding(store)
        assert pending['state'] == 'PENDING' and pending['receipt_id'] is None
        assert store.rows('SELECT * FROM work_memory_v1') == []
        observed_call, = store.calls(IDENT)
        assert (observed_call['id'], observed_call['state'], observed_call['phase'], observed_call['result']) == (
            KEY, 'OBSERVED', 'RESULT_CONFIRMED', receipt_result)
        phases = store.rows('SELECT * FROM call_phases')
        phase, = phases
        assert (phase['call_id'], phase['phase'], phase['source']) == (KEY, 'RESULT_CONFIRMED', 'THEMIS_RECEIPT')
        assert process_pending(store)['processed'] == 1
        _, published = finish_binding(store)
        receipt, = store.rows('SELECT * FROM work_memory_v1')
        assert published['state'] == 'DONE' and published['receipt_id'] == receipt['receipt_id']
        assert (receipt['project'], receipt['task_id'], receipt['event_seq'], receipt['task_revision']) == (
            store.project, IDENT, event['seq'], published['task_revision'])
        assert not adapters.mock_calls
        executor = store.executor_token
    finally:
        store.close()

    app, adapters = new_core(root, 'rust')
    store = app.store
    try:
        assert store.executor_token > executor
        store.interrupted()
        app.wake_receipts = WakeReceipts(app.task, peer, clock=clock)
        assert invoke(app, 'status')['state'] == 'COMPLETED'
        assert app.dispatch(events_request) == events
        sweep = process_pending(store)
        assert (sweep['processed'], sweep['failed'], sweep['remaining']) == (0, [], 0)
        assert peer.mock_calls == reads and not adapters.mock_calls
        assert store.calls(IDENT) == [observed_call]
        assert store.rows('SELECT * FROM call_phases') == phases
        assert store.rows('SELECT * FROM work_memory_v1') == [receipt]
        assert finish_binding(store) == (event, published)
    finally:
        store.close()
