"""Synthetic ledgers/peer only; never use a configured model or service."""
from contextlib import closing
import hashlib
import json
import sqlite3

import pytest

import work_memory as wm
from core.execution import lifecycle
from core.execution.types import encoded, fingerprint
from test_p5_coding_job import Lane, REQ, SESSION, actual_runner, confirm
from test_work_memory_prototype import receipt as legacy_receipt
from test_work_memory_rust_contract import native_bin as native_bin


@pytest.fixture
def lane(tmp_path, monkeypatch):
    home = tmp_path/'empty-home'
    home.mkdir(mode=0o700)
    monkeypatch.setenv('HOME', str(home))
    obj = Lane(tmp_path, monkeypatch)
    try:
        yield obj
    finally:
        obj.close()


def _status(lane, key):
    return lane.app.dispatch({'op': 'tool.status', 'session': SESSION, 'request_id': key})


def _stage(lane, request=REQ):
    task = lane.submit(request)
    call, = lane.c.calls(task['id'])
    assert call['phase'] != 'RESULT_CONFIRMED'
    return task['id'], call['id']


def _approve(lane, key):
    return confirm(lane.bridge, {'request_id': key})


def _complete(lane, ident):
    lane.task.resume(SESSION, ident)
    lane.task.run(ident)
    assert lane.c.task(ident)['state'] == 'COMPLETED'


def _proofs(lane, ident):
    return lane.c.rows("SELECT * FROM events WHERE task_id=? AND kind='TEST_RUN'", (ident,))


def _outbox(lane, ident):
    return lane.c.rows('SELECT * FROM work_memory_outbox_v1 WHERE task_id=?', (ident,))


def _recall(lane, ident):
    with wm.WorkJournal.read_from_store(lane.c) as journal:
        record, = journal.recall(ident, authorized_project=lane.c.project).records
    assert record['task_id'] == ident
    return record


def assert_verified_publication(task, store, ident, key, *, expected_passed):
    """Compare exactly one new receipt against the persisted finished task."""
    proof, = store.rows("SELECT seq,payload FROM events WHERE task_id=? AND kind='TEST_RUN'", (ident,))
    payload = json.loads(proof['payload'])
    assert payload['passed'] == expected_passed and payload['failed'] == 0
    assert payload['status'] == 'PASSED' and payload['request_id'] == key
    assert payload['task_revision'] == store.task(ident)['revision']
    finished, = [e for e in store.rows("SELECT seq,payload FROM events WHERE task_id=? AND kind='TASK_FINISHED'", (ident,))
                 if json.loads(e['payload'])['state'] == 'COMPLETED']
    assert proof['seq'] < finished['seq']
    assert json.loads(finished['payload'])['coding_test_event_seq'] == proof['seq']
    outbox, = store.rows('SELECT * FROM work_memory_outbox_v1 WHERE task_id=?', (ident,))
    assert outbox['state'] == 'PENDING' and outbox['event_seq'] == finished['seq']
    assert not store.rows('SELECT * FROM work_memory_v1 WHERE task_id=?', (ident,))
    assert task.work_memory_tick(force=True)['processed'] == 1
    assert task.work_memory_tick(force=True)['processed'] == 0
    outbox, = store.rows('SELECT * FROM work_memory_outbox_v1 WHERE task_id=?', (ident,))
    stored, = store.rows('SELECT * FROM work_memory_v1 WHERE task_id=?', (ident,))
    assert outbox['state'] == 'DONE' and outbox['receipt_id'] == stored['receipt_id']
    with wm.WorkJournal.read_from_store(store) as journal:
        record, = journal.recall(ident, authorized_project=store.project).records
        assert not journal.recall(ident, authorized_project='other-project').records
    assert record['outcome'] == stored['outcome'] == 'VERIFIED'
    assert record['evidence'] == [{'kind': 'task_event', 'ref': f"event:{finished['seq']}"},
                                  {'kind': 'test_run', 'ref': payload['receipt'].removeprefix('test_run:')}]
    assert wm.canonical(record) == stored['receipt_json'] and wm.receipt_id(record) == stored['receipt_id']
    assert wm.build_candidate(store, project=store.project, task_id=ident, event_seq=finished['seq'],
                              task_revision=outbox['task_revision'], proof_mode='python') == record
    return record


@pytest.mark.parametrize('mode', ['python', 'shadow', 'rust'])
@pytest.mark.parametrize('arrival', ['resume-only', 'lookup-before-restart', 'lookup-after-restart'])
def test_verified_test_receipt_publishes_once_and_recalls_after_restart(lane, monkeypatch, request, mode, arrival):
    if mode != 'python':
        request.getfixturevalue('native_bin')
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', mode)
    def run(body, job):
        lane.started.append((body.encode(), job.name))
        return actual_runner(body, job)

    lane.execute = run
    lane.bridge_for(lane.jobroot)
    ident, key = _stage(lane)
    assert not lane.started and not list(lane.jobroot.iterdir())
    assert not _proofs(lane, ident) and not _outbox(lane, ident)
    approved = _approve(lane, key)
    receipt = approved['result']
    assert receipt['status'] == 'OBSERVED' and receipt['evidence']['tests_passed'] == 2
    assert approved['coding_test_pass']['result_sha256'] == fingerprint(receipt)
    bridge = lane.s.row('SELECT * FROM bridge_calls WHERE request_id=?', (key,))
    approval = lane.bridge.themis.row(SESSION, key)
    assert lane.s.task(bridge['task_id'])['state'] == 'COMPLETED' and approval['state'] == 'CONSUMED'
    assert approved['coding_test_pass']['approval_digest'] == approval['digest']
    for name in ('artifact', 'test_log'):
        content = (lane.jobroot/key/receipt['evidence'][name]).read_bytes()
        assert receipt['evidence'][name+'_bytes'] == len(content)
        assert receipt['evidence'][name+'_sha256'] == hashlib.sha256(content).hexdigest()
    if arrival == 'lookup-before-restart':
        for _ in range(2):
            assert _status(lane, key) == receipt
    if arrival != 'resume-only':
        lane.close()
        lane.restart()
    if arrival == 'lookup-after-restart':
        assert _status(lane, key) == receipt
    assert not _proofs(lane, ident) and not _outbox(lane, ident)
    _complete(lane, ident)
    call, = lane.c.calls(ident)
    assert (call['state'], call['phase'], call['result']) == ('OBSERVED', 'RESULT_CONFIRMED', receipt)
    record = assert_verified_publication(lane.task, lane.c, ident, key, expected_passed=2)
    old, = [e for e in lane.c.rows("SELECT seq,payload FROM events WHERE task_id=? AND kind='TASK_FINISHED'", (ident,))
            if json.loads(e['payload'])['state'] == 'UNKNOWN']
    earlier = wm.build_candidate(lane.c, project=lane.c.project, task_id=ident, event_seq=old['seq'], task_revision=0)
    assert earlier['outcome'] == 'BLOCKED' and len(earlier['evidence']) == 1
    lane.close()
    lane.restart()
    assert _recall(lane, ident) == record
    assert wm.recall_text(ident, authorized_project=lane.c.project,
                          db_path=lane.c.root/'core.sqlite3').records == (record,)
    recalled = lane.app.dispatch({'op': 'work.recall', 'session': SESSION, 'query': ident, 'history': False})
    assert 'VERIFIED' in recalled['text'] and recalled['external_projection'] == []
    assert lane.task.work_memory_tick(force=True)['processed'] == 0
    assert _status(lane, key) == receipt
    with pytest.raises(ValueError, match='TASK_NOT_RESUMABLE'):
        lane.task.resume(SESSION, ident)
    assert len(_proofs(lane, ident)) == len(_outbox(lane, ident)) == len(lane.wire) == 1
    assert list(lane.jobroot.iterdir()) == [lane.jobroot/key]
    assert lane.started == [(REQ.encode(), key)]


@pytest.mark.parametrize('damage', ['missing', 'request-binding', 'log-digest', 'artifact-size', 'approval', 'unconfirmed',
                                    'capability-revision', 'legacy-call'])
def test_observed_without_matching_bridge_proof_stays_reported(lane, monkeypatch, damage):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    ident, key = _stage(lane)
    _approve(lane, key)
    if damage == 'approval':
        with lane.s.transaction() as db:
            db.execute('UPDATE themis_intents SET canonical=? WHERE id=?', ('{}', key))
    if damage == 'legacy-call':
        with lane.c.transaction() as db:
            db.execute('UPDATE calls SET task_revision=NULL WHERE id=?', (key,))
    if damage == 'capability-revision':
        with lane.c.transaction() as db:
            db.execute('UPDATE calls SET revision=? WHERE id=?', ('2'*64, key))
    status = lane.bridge.status

    def changed(session, request_id):
        value = status(session, request_id)
        if damage == 'missing':
            value.pop('coding_test_pass')
        elif damage == 'request-binding':
            value['coding_test_pass']['request_binding'] = '0'*64
        elif damage == 'log-digest':
            value['result']['evidence']['test_log_sha256'] = '0'*64
        elif damage == 'artifact-size':
            value['result']['evidence']['artifact_bytes'] += 1
        elif damage == 'approval':
            assert 'coding_test_pass' not in value
        elif damage == 'unconfirmed':
            value['history']['phase'] = 'ATTEMPTED'
        return value

    with monkeypatch.context() as patch:
        patch.setattr(lane.bridge, 'status', changed)
        _complete(lane, ident)
    assert not _proofs(lane, ident)
    assert _status(lane, key)['status'] == 'OBSERVED'  # A later read cannot add proof or republish.
    assert lane.task.work_memory_tick(force=True)['processed'] == 1
    assert _recall(lane, ident)['outcome'] == 'REPORTED'
    assert len(_outbox(lane, ident)) == len(lane.wire) == len(lane.started) == 1


def test_other_task_and_other_tool_cannot_reuse_receipt(lane, monkeypatch):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    first, first_key = _stage(lane)
    original = _approve(lane, first_key)['coding_test_pass']
    second, second_key = _stage(lane)  # Same exact request/project/session, but a different approval and call.
    _approve(lane, second_key)
    status = lane.bridge.status

    def transplanted(session, key):
        value = status(session, key)
        value['coding_test_pass'] = original
        if key == second_key:
            # Make the public-result digest match even though the approval binding isn't this call's.
            value['coding_test_pass'] = {**original, 'result_sha256': fingerprint(value['result'])}
        return value

    with monkeypatch.context() as patch:
        patch.setattr(lane.bridge, 'status', transplanted)
        _complete(lane, second)
    assert not _proofs(lane, second)
    _status(lane, first_key)
    with lane.c.transaction() as db:
        db.execute("UPDATE calls SET name='plugin.other.job' WHERE id=?", (first_key,))
    _complete(lane, first)
    assert not _proofs(lane, first)
    for ident in (second, first):
        assert lane.task.work_memory_tick(force=True)['processed'] == 1
        assert _recall(lane, ident)['outcome'] == 'REPORTED'


def test_prior_revision_is_not_current_verification(lane, monkeypatch):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    ident, key = _stage(lane)
    _approve(lane, key)
    assert _status(lane, key)['status'] == 'OBSERVED'
    assert lane.c.calls(ident)[0]['coding_test_pass']
    assert lane.task.pause(SESSION, ident)['revision'] == 1
    _complete(lane, ident)
    assert not _proofs(lane, ident)
    assert lane.task.work_memory_tick(force=True)['processed'] == 1
    assert _recall(lane, ident)['outcome'] == 'REPORTED'
    assert len(lane.wire) == len(lane.started) == 1


def test_newly_approved_correction_verifies_only_its_exact_request(lane, monkeypatch):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    ident = lane.task.submit(SESSION, REQ)['id']
    corrected = 'Python 새 합계 프로그램을 구현하라. 새 시험 로그를 제출해 줘.'
    assert lane.task.steer(SESSION, ident, corrected)['revision'] == 1
    lane.task.run(ident)
    call, = lane.c.calls(ident)
    assert call['args']['request'] == corrected
    _approve(lane, call['id'])
    _complete(lane, ident)
    record = assert_verified_publication(lane.task, lane.c, ident, call['id'], expected_passed=1)
    assert record['problem'] == corrected and record['task_revision'] == 1
    assert lane.started == [(corrected.encode(), call['id'])]


def test_cancelled_before_approval_has_no_test_evidence(lane):
    ident, key = _stage(lane)
    assert lane.task.cancel(SESSION, ident)['state'] == 'CANCELLED'
    result = _status(lane, key)
    assert result['status'] == 'REJECTED' and result['code'] == 'APPROVAL_CANCELLED'
    with pytest.raises(ValueError, match='APPROVAL_CLOSED'):
        _approve(lane, key)
    assert not lane.started and not _proofs(lane, ident) and not _outbox(lane, ident)


def test_cancel_after_consumption_fences_late_success(lane, monkeypatch):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    ident, key = _stage(lane)
    _approve(lane, key)
    stopped = lane.task.cancel(SESSION, ident)
    assert stopped['state'] == 'UNKNOWN' and stopped['revision'] == 1  # Withdrawal cannot undo the run.
    assert _status(lane, key)['status'] == 'OBSERVED'
    assert not _proofs(lane, ident) and not _outbox(lane, ident)
    _complete(lane, ident)
    assert not _proofs(lane, ident)
    assert lane.task.work_memory_tick(force=True)['processed'] == 1
    assert _recall(lane, ident)['outcome'] == 'REPORTED'


@pytest.mark.parametrize('before_recall', ['call-result', 'call-phase', 'task-request', 'test-event',
                                           'other-test-proof', 'terminal-link'])
def test_recall_revalidates_coding_evidence_not_cached_grade(lane, monkeypatch, before_recall):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    ident, key = _stage(lane)
    _approve(lane, key)
    _complete(lane, ident)
    verified = assert_verified_publication(lane.task, lane.c, ident, key, expected_passed=1)
    with lane.c.transaction() as db:
        if before_recall == 'call-result':
            result = lane.c.calls(ident)[0]['result']
            result['evidence']['test_log_bytes'] += 1
            db.execute('UPDATE calls SET result=? WHERE id=?', (encoded(result), key))
        elif before_recall == 'call-phase':
            db.execute("UPDATE calls SET phase='ACCEPTED' WHERE id=?", (key,))
        elif before_recall == 'task-request':
            db.execute('UPDATE tasks SET completion=? WHERE id=?', (REQ+' changed', ident))
        elif before_recall in {'test-event', 'other-test-proof'}:
            db.execute("DELETE FROM events WHERE task_id=? AND kind='TEST_RUN'", (ident,))
            if before_recall == 'other-test-proof':
                db.execute('INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)',
                           (ident, SESSION, 'TEST_RUN', encoded({'task_revision': verified['task_revision'],
                            'status': 'PASSED', 'receipt': 'test_run:another-suite', 'passed': 1, 'failed': 0}), lane.now))
        elif before_recall == 'terminal-link':
            terminal = db.execute('SELECT payload FROM events WHERE seq=?', (verified['event_seq'],)).fetchone()
            payload = json.loads(terminal['payload'])
            payload.pop('coding_test_event_seq')
            db.execute('UPDATE events SET payload=? WHERE seq=?', (encoded(payload), verified['event_seq']))
    recalled = _recall(lane, ident)
    expected_evidence = verified['evidence'][:1]
    if before_recall == 'other-test-proof':
        expected_evidence += [{'kind': 'test_run', 'ref': 'another-suite'}]
    assert recalled['outcome'] == 'REPORTED' and recalled['evidence'] == expected_evidence
    public = wm.recall_text(ident, authorized_project=lane.c.project, db_path=lane.c.root/'core.sqlite3')
    assert public.records == (recalled,)
    assert '[VERIFIED]' not in public.render() and '통과 기록을 확인했어' not in public.render()
    assert verified['verification'] not in public.render()
    assert lane.c.row('SELECT outcome,receipt_json FROM work_memory_v1 WHERE task_id=?', (ident,)) == {
        'outcome': 'VERIFIED', 'receipt_json': wm.canonical(verified),
    }
    with pytest.raises(ValueError, match='unknown typed evidence'):
        wm.verify_evidence(lane.c, project=lane.c.project, task_id=ident, evidence=verified['evidence'],
                           event_seq=verified['event_seq'], task_revision=verified['task_revision'])


@pytest.mark.parametrize('capped', [False, True], ids=['scoped-ref', 'scoped-ref-capped'])
def test_receipt_only_copy_does_not_recall_coding_pass(lane, monkeypatch, tmp_path, capped):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    ident, key = _stage(lane)
    _approve(lane, key)
    if capped:
        # Older projections can hit the 16-ref cap before the later coding test.
        for n in range(15):
            lane.c.event(SESSION, ident, 'TEST_RUN', {'task_revision': 0, 'receipt': f'test_run:fixture:{n}',
                                                   'status': 'PASSED', 'passed': 1, 'failed': 0})
    _complete(lane, ident)
    assert wm.process_pending(lane.c)['processed'] == 1
    saved, = lane.c.rows('SELECT * FROM work_memory_v1 WHERE task_id=?', (ident,))
    verified = _recall(lane, ident)
    assert verified['outcome'] == saved['outcome'] == 'VERIFIED'
    assert wm.canonical(verified) == saved['receipt_json']
    assert any(ref['ref'].startswith('rio-coding-v1:') for ref in verified['evidence']) == (not capped)
    legacy = legacy_receipt(project=lane.c.project)
    path = tmp_path/'receipt-only.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        journal = wm.WorkJournal(db)
        with db:
            db.execute('INSERT INTO work_memory_v1 VALUES (?,?,?,?,?,?,?)', tuple(saved.values()))
            journal.record(legacy, authorized_project=lane.c.project)
        assert not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name IN ('tasks','events','calls','sessions')").fetchone()
        original = tuple(db.execute('SELECT * FROM work_memory_v1 ORDER BY receipt_id'))
        for recalled in (journal.recall('', authorized_project=lane.c.project),
                         wm.recall_text('', authorized_project=lane.c.project, db=db, history=True),
                         wm.recall_text('', authorized_project=lane.c.project, db_path=path)):
            assert recalled.records == (legacy,)
            assert 'rio-coding-v1:' not in recalled.render() and verified['verification'] not in recalled.render()
            assert '통과 기록을 확인했어' not in recalled.render()
        assert not journal.recall(ident, authorized_project=lane.c.project).records
        assert not wm.recall_text(ident, authorized_project=lane.c.project, db_path=path).records
        assert not wm.recall_text('', authorized_project='other-project', db_path=path).records
        assert tuple(db.execute('SELECT * FROM work_memory_v1 ORDER BY receipt_id')) == original
        assert not db.in_transaction


@pytest.mark.parametrize('missing', ['tasks', 'sessions', 'calls', 'events', 'events_work_evidence',
                                     'call-proof-columns', 'task-revision', 'task-project'])
def test_incomplete_or_unbound_core_copy_never_uses_cached_coding_grade(lane, monkeypatch, tmp_path, missing):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    ident, key = _stage(lane)
    _approve(lane, key)
    _complete(lane, ident)
    verified = assert_verified_publication(lane.task, lane.c, ident, key, expected_passed=1)
    path = tmp_path/'partial-core.sqlite3'
    with closing(sqlite3.connect(path)) as db:
        lane.c.db.backup(db)
        with db:
            if missing == 'events_work_evidence':
                db.execute('DROP INDEX events_work_evidence')
            elif missing == 'call-proof-columns':
                db.execute('ALTER TABLE calls RENAME TO original_calls')
                db.execute('CREATE TABLE calls AS SELECT id,task_id,name,state,created,updated,coding_test_pass FROM original_calls')
                db.execute('DROP TABLE original_calls')
            elif missing == 'task-revision':
                db.execute('UPDATE tasks SET revision=revision+1 WHERE id=?', (ident,))
            elif missing == 'task-project':
                db.execute('UPDATE tasks SET project=? WHERE id=?', ('other-project', ident))
            else:
                db.execute(f'DROP TABLE {missing}')
        original, = db.execute('SELECT outcome,receipt_json FROM work_memory_v1 WHERE task_id=?', (ident,))
        assert original == ('VERIFIED', wm.canonical(verified))
        for recalled in (wm.WorkJournal(db, initialize=False).recall(ident, authorized_project=lane.c.project),
                         wm.recall_text(ident, authorized_project=lane.c.project, db=db, history=True),
                         wm.recall_text(ident, authorized_project=lane.c.project, db_path=path)):
            if missing == 'call-proof-columns':
                record, = recalled.records
                assert record['outcome'] == 'REPORTED' and record['evidence'] == verified['evidence'][:1]
            else:
                assert not recalled.records
            assert 'VERIFIED' not in recalled.render() and '통과 기록을 확인했어' not in recalled.render()
        assert db.execute('SELECT outcome,receipt_json FROM work_memory_v1 WHERE task_id=?', (ident,)).fetchone() == original
        assert not db.in_transaction and db.row_factory is None


def test_completion_proof_and_outbox_rollback_together(lane, monkeypatch):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    ident, key = _stage(lane)
    receipt = _approve(lane, key)['result']
    lane.task.resume(SESSION, ident)
    claim = lane.c.claim_task(ident)

    def fail(*_args):
        assert lane.c.task(ident)['state'] == 'COMPLETED'
        assert len(_proofs(lane, ident)) == len(_outbox(lane, ident)) == 1
        raise ValueError('SYNTHETIC_ROLLBACK')

    with monkeypatch.context() as patch:
        patch.setattr(lifecycle, 'require_outbox_binding', fail)
        with pytest.raises(ValueError, match='SYNTHETIC_ROLLBACK'):
            lane.task.finish(claim, 'COMPLETED', receipt['message'])
    assert lane.c.task(ident)['state'] == 'RUNNING'
    assert not _proofs(lane, ident) and not _outbox(lane, ident)
    lane.task.finish(claim, 'COMPLETED', receipt['message'])
    assert_verified_publication(lane.task, lane.c, ident, key, expected_passed=1)


def test_late_approval_wait_response_does_not_overwrite_observed_pass(lane, monkeypatch):
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    dispatch = lane.bridge.dispatch
    received = []

    def approval_and_status_before_reply(wire):
        response = dispatch(wire)
        if wire['op'] == 'call':
            key = wire['request_id']
            assert response['result']['code'] == 'USER_APPROVAL_REQUIRED'
            _approve(lane, key)
            received.append(_status(lane, key))
        return response

    monkeypatch.setattr(lane.bridge, 'dispatch', approval_and_status_before_reply)
    task = lane.submit(REQ)
    call, = lane.c.calls(task['id'])
    assert received[0]['status'] == 'OBSERVED' and call['result'] == received[0]
    assert task['state'] == 'COMPLETED' and len(lane.started) == len(lane.wire) == 1
    assert_verified_publication(lane.task, lane.c, task['id'], call['id'], expected_passed=1)
