"""Bounded SQL and coherent snapshot regressions using only synthetic ledgers."""
import json
import math
import sqlite3
import threading

import pytest

import work_memory as wm
from core.execution.service import Application
from core.execution.store import Store

SESSION = 'a' * 32


def seed(store, n):
    """Bulk seed canonical, verified receipts with one proof/call each."""
    with store.transaction() as db:
        db.execute("INSERT INTO sessions(id,messages,updated,project,summary_version) VALUES (?, '[]', 0, 'rio', 1)", (SESSION,))
        tasks, events, calls, receipts = [], [], [], []
        for i in range(n):
            ident, seq = f't{i}', 2*i+1
            msg = f'synthetic task {i} test'
            tasks.append((ident, SESSION, msg, '', 'COMPLETED', 0, 0, 'rio'))
            events.extend([
                (seq, ident, SESSION, 'TASK_FINISHED', json.dumps({'task_revision': 0, 'state': 'COMPLETED', 'message': 'synthetic result'}), 0),
                (seq+1, ident, SESSION, 'TEST_RUN', json.dumps({'status': 'PASSED', 'task_revision': 0, 'receipt': f'test_run:proof-{i:06d}', 'passed': 1, 'failed': 0}), 0),
            ])
            calls.append((f'c{i}', ident, 'read.test', '{}', '0', 'READ', 'COMPLETED', 0, 0))
            receipt = {'schema_version': 1, 'project': 'rio', 'task_id': ident, 'event_seq': seq,
                       'task_revision': 0, 'outcome': 'VERIFIED', 'title': msg, 'problem': msg,
                       'decision': 'synthetic result', 'changes': ['도구 실행: read.test'],
                       'verification': 'Core가 기록한 구조화된 검증 근거 확인', 'next_step': '',
                       'evidence': [{'kind': 'task_event', 'ref': f'event:{seq}'}, {'kind': 'test_run', 'ref': f'proof-{i:06d}'}]}
            receipts.append(('rio', ident, seq, 0, wm.receipt_id(receipt), 'VERIFIED', wm.canonical(receipt)))
        db.executemany('INSERT INTO tasks(id,session_id,request,completion,state,created,updated,project) VALUES (?,?,?,?,?,?,?,?)', tasks)
        db.executemany('INSERT INTO events(seq,task_id,session_id,kind,payload,created) VALUES (?,?,?,?,?,?)', events)
        db.executemany('INSERT INTO calls(id,task_id,name,args,revision,effect,state,created,updated) VALUES (?,?,?,?,?,?,?,?,?)', calls)
        db.executemany('INSERT INTO work_memory_v1 VALUES (?,?,?,?,?,?,?)', receipts)


@pytest.mark.parametrize('mode', ['python', 'shadow', 'rust'])
def test_recall_bounded_batch_selects_and_native_calls(tmp_path, monkeypatch, mode):
    s = Store(tmp_path/'state', project='rio')
    try:
        count = 2 * wm.RECALL_BATCH + 1
        seed(s, count)
        monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', mode)
        def forbidden(_):
            raise AssertionError('read-side authoritative replay must not invoke native publication')
        monkeypatch.setattr(wm, '_rust_request', forbidden)
        queries = []
        with wm.WorkJournal.read_from_store(s) as journal:
            journal.db.set_trace_callback(queries.append)
            rec = journal.recall('synthetic', authorized_project='rio')
            assert [r['task_id'] for r in rec.records] == [f't{i}' for i in range(count-1, count-6, -1)]
            assert all(r['outcome'] == 'VERIFIED' for r in rec.records)
            assert len(queries) <= 3 * math.ceil(count / wm.RECALL_BATCH) + 3
            assert rec.external_projection() == ()
            queries.clear()
            assert journal.recall('', authorized_project='rio').records == rec.records
            assert len(queries) <= 6
            with pytest.raises(sqlite3.OperationalError):
                journal.db.execute('DELETE FROM work_memory_v1')
    finally:
        s.close()


def test_batched_projection_searches_fresh_proof_and_filters_stale_scope(tmp_path):
    s = Store(tmp_path/'state', project='rio')
    try:
        seed(s, wm.RECALL_BATCH+1)
        with s.transaction() as db:
            db.execute("INSERT INTO events(task_id,session_id,kind,payload,created) VALUES ('t0',?,'TEST_RUN',?,0)", (SESSION,json.dumps({'task_revision':0,'status':'FAILED','receipt':'test_run:late-failure', 'passed':0,'failed':1})))
            db.execute("DELETE FROM events WHERE task_id='t1' AND kind='TEST_RUN'")
            db.execute("UPDATE tasks SET revision=1 WHERE id='t2'")
            db.execute("UPDATE tasks SET project='other' WHERE id='t3'")
            # Same project, wrong session evidence must not leak into recall.
            db.execute("INSERT INTO events(task_id,session_id,kind,payload,created) VALUES ('t1',?,'TEST_RUN',?,0)", ('b'*32,json.dumps({'task_revision':0,'status':'PASSED','receipt':'test_run:wrong-session','passed':1,'failed':0})))
        with wm.WorkJournal.read_from_store(s) as journal:
            rows = journal.recall('late-failure', authorized_project='rio').records
            assert len(rows) == 1 and rows[0] == wm.build_candidate(s,project='rio',task_id='t0',event_seq=1,task_revision=0,proof_mode='python')
            assert rows[0]['outcome'] == 'FAILED'
            assert journal.recall('proof-000001', authorized_project='rio').records == ()
            assert journal.recall('wrong-session', authorized_project='rio').records == ()
            assert journal.recall('proof-000002', authorized_project='rio').records == ()
            assert journal.recall('proof-000003', authorized_project='rio').records == ()
            assert journal.recall('', authorized_project='other').records == ()
        # Use an unambiguous new ledger decision to locate revoked evidence.
        with s.transaction() as db:
            db.execute("UPDATE events SET payload=? WHERE task_id='t1' AND kind='TASK_FINISHED'", (json.dumps({'task_revision':0,'state':'COMPLETED','message':'unique-revocation-marker'}),))
        assert wm.WorkJournal.from_store(s).recall('unique-revocation-marker',authorized_project='rio').records[0]['outcome'] == 'REPORTED'
    finally:
        s.close()


def test_large_same_session_recall_is_bounded_without_or_with_sqlite_statistics(tmp_path):
    # SQLite without statistics used to repeatedly scan all events sharing
    # a session for each project task, even for an empty latest-five query.
    # Measure VM instructions, not machine-specific wall-clock timings.
    count = 10_000
    s = Store(tmp_path/'state', project='rio')
    try:
        seed(s, count)
        expected = [f't{i}' for i in range(count-1, count-6, -1)]
        app = Application(s)
        for analyzed in (False, True, 'stale'):
            if analyzed is True:
                s.db.execute("ANALYZE")
            elif analyzed == 'stale':
                # Statistics still say there is only one session. A later
                # session-table scan per key must not grow quadratically.
                with s.transaction() as db:
                    db.executemany(
                        "INSERT INTO sessions(id,messages,updated,project,summary_version) VALUES (?, '[]', 0, 'other', 1)",
                        ((f'other{i}',) for i in range(count)))
            assert bool(s.db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()) == bool(analyzed)
            with wm.WorkJournal.read_from_store(s) as journal:
                for query, budget in (('', 50_000), ('synthetic', 3_000_000)):
                    steps = 0
                    def progress():
                        nonlocal steps
                        steps += 1000
                        return steps > budget
                    journal.db.set_progress_handler(progress, 1000)
                    try:
                        result = journal.recall(query, authorized_project='rio')
                    finally:
                        journal.db.set_progress_handler(None, 0)
                    assert steps <= budget
                    assert [r['task_id'] for r in result.records] == expected
                    assert all(r['outcome'] == 'VERIFIED' for r in result.records)
                    assert result.external_projection() == ()
                # No migration/ANALYZE or other writes by read-side replay.
                assert bool(journal.db.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_stat1'").fetchone()) == bool(analyzed)
            assert [r['task_id'] for r in app.dispatch({'op':'work.recall','session':SESSION,'query':''})['records']] == expected
    finally:
        s.close()


def test_public_recall_snapshot_does_not_block_writer_and_refreshes_next_call(tmp_path, monkeypatch):
    s = Store(tmp_path/'state', project='rio')
    entered, release, written = threading.Event(), threading.Event(), threading.Event()
    answers, errors = [], []
    readers = []
    try:
        seed(s, wm.RECALL_BATCH+1)
        app = Application(s)
        original = wm._ledger_rows_batch
        def slow(db, project, ids):
            # Candidate SELECT has already fixed the read snapshot. Pause
            # before it fetches authoritative proofs, not while SQL is busy.
            if not entered.is_set():
                entered.set()
                if not release.wait(5):
                    raise AssertionError('reader timed out')
            return original(db, project, ids)
        monkeypatch.setattr(wm, '_ledger_rows_batch', slow)
        request = {'op':'work.recall','session':SESSION,'query':'proof-000000'}
        def reader():
            try:
                answers.append(app.dispatch(request))
            except Exception as exc:
                errors.append(exc)
        def writer():
            try:
                with s.transaction() as db:
                    db.execute("UPDATE events SET payload=? WHERE task_id='t0' AND kind='TEST_RUN'", (json.dumps({'task_revision':0,'status':'FAILED','receipt':'test_run:proof-000000','passed':0,'failed':1}),))
                written.set()
            except Exception as exc:
                errors.append(exc)
        readers = [threading.Thread(target=reader), threading.Thread(target=writer)]
        readers[0].start()
        assert entered.wait(3)
        readers[1].start()
        assert written.wait(3), 'read-side held Core writer lock'
        release.set()
        for thread in readers:
            thread.join(5)
        assert not errors and not any(t.is_alive() for t in readers)
        assert answers[0]['records'][0]['outcome'] == 'VERIFIED'
        assert app.dispatch(request)['records'][0]['outcome'] == 'FAILED'
    finally:
        release.set()
        for thread in readers:
            if thread.ident is not None:
                thread.join(5)
        s.close()
