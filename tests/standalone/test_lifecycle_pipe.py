"""Synthetic private-pipe failures; real pinned helper in Windows integration."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
from queue import Queue
import shutil
import sqlite3
import subprocess
import sys
import threading

import pytest

from core.execution import lifecycle, lifecycle_pipe


HELPER = r'''
import json, struct, sys, time
h = struct.Struct('<QI')
source, sink = sys.stdin.buffer, sys.stdout.buffer
while head := source.read(h.size):
    seq, size = h.unpack(head)
    body = source.read(size)
    if body == b'eof':
        break
    if body in (b'hang', b'late'):
        time.sleep(30 if body == b'hang' else 2)
    if body == b'truncated':
        sink.write(h.pack(seq, 2) + b'x'); sink.flush(); break
    if body == b'oversize':
        sink.write(h.pack(seq, 1024)); sink.flush(); continue
    if body == b'out-of-order':
        seq -= 1
    if body.startswith(b'{'):
        body = json.dumps({'ok': True, 'after': None, 'input_sha256': 'wrong'}).encode()
    sink.write(h.pack(seq, len(body)) + body)
    sink.flush()
'''


@pytest.fixture
def channel(monkeypatch):
    children = []
    pins = []
    attaches = []
    real_popen = subprocess.Popen

    def popen(argv, **options):
        assert argv == [sys.executable, '--lifecycle-stream-v1']
        assert pins and options['close_fds'] and options['stderr'] == subprocess.DEVNULL
        child = real_popen([sys.executable, '-I', '-S', '-c', HELPER], **options)
        children.append(child)
        return child

    @contextmanager
    def pin():
        pins.append(True)
        try:
            yield sys.executable, Path(sys.executable).parent, None
        finally:
            pins.pop()

    @contextmanager
    def job():
        yield attaches.append

    monkeypatch.setattr(lifecycle_pipe.subprocess, 'Popen', popen)
    pipe = lifecycle_pipe.LifecyclePipe(pin, job)
    try:
        yield pipe, children, pins, attaches
    finally:
        pipe.close()
        assert not pins
        assert all(child.poll() is not None for child in children)


def echo(pipe, wire):
    return pipe.request(wire, bytes)


def test_concurrent_requests_share_one_child_and_close_is_final(channel):
    pipe, children, pins, attaches = channel
    payloads = [f'request-{i}'.encode() for i in range(24)]
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(lambda data: echo(pipe, data), payloads)) == payloads
    assert len(children) == len(attaches) == len(pins) == 1
    assert children[0].pid == attaches[0]
    pipe.close()
    assert not pins and children[0].poll() is not None
    with pytest.raises(ValueError, match='closed'):
        echo(pipe, b'forbidden')
    assert len(children) == 1


@pytest.mark.parametrize('fault', [b'eof', b'truncated', b'out-of-order', b'oversize', b'hang', b'late'])
def test_failed_frame_is_not_replayed_and_next_exchange_gets_new_pipes(channel, fault):
    pipe, children, pins, _ = channel
    assert echo(pipe, b'before') == b'before'
    pipe._timeout = 0.4 if fault in (b'hang', b'late') else 3
    with pytest.raises((ValueError, OSError, subprocess.TimeoutExpired)):
        echo(pipe, fault)
    assert len(children) == 1 and children[0].poll() is not None and not pins
    pipe._timeout = 3
    assert echo(pipe, b'after') == b'after'
    assert len(children) == 2 and len(pins) == 1


def test_bad_input_digest_discards_stream_before_another_request(channel):
    pipe, children, pins, _ = channel
    with pytest.raises(lifecycle.NativeTransitionError, match='LIFECYCLE_RUST_ERROR'):
        lifecycle.preflight_native_transition(pipe)
    assert len(children) == 1 and children[0].poll() is not None and not pins


@pytest.fixture
def windows_pin(tmp_path, monkeypatch):
    if os.name != 'nt':
        pytest.skip('requires ordinary-user Windows NTFS and job objects')
    from core.execution.windows_state import private_root
    release = Path(os.getenv('RIO_WORK_CONTRACT_RUST_BIN', ''))
    if not release.is_absolute() or not release.is_file():
        pytest.skip('provide the newly built lifecycle-stream executable')
    with private_root(tmp_path/'verified-helper') as root:
        path = Path(shutil.copyfile(release, root/'rio-work-contract.exe'))
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_BIN', str(path))
    monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_SHA256', digest)
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'python')
    return path, digest


def test_windows_bad_pin_fails_preflight_before_opening_the_ledger(tmp_path, monkeypatch, windows_pin):
    from core.execution.store import Store

    _, digest = windows_pin
    monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_SHA256', ('1' if digest[0] == '0' else '0') + digest[1:])
    root = tmp_path/'state'
    with pytest.raises(lifecycle.NativeTransitionError, match='LIFECYCLE_RUST_ERROR'):
        Store(root, lifecycle='rust')
    assert not root.exists()


def test_windows_stdio_grouped_schema_rolls_back_and_keeps_lock_and_full_wal(tmp_path, monkeypatch, windows_pin):
    _assert_windows_stdio_schema(tmp_path, monkeypatch, 'rust')


@pytest.mark.skipif(os.name != 'nt', reason='Windows private stdio root and FULL WAL')
def test_windows_python_stdio_groups_schema_without_starting_native_helper(tmp_path, monkeypatch):
    # A bad pin must not block the Python lifecycle default.
    monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_BIN', str(tmp_path/'missing.exe'))
    monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_SHA256', '0'*64)
    _assert_windows_stdio_schema(tmp_path, monkeypatch, 'python')


def _assert_windows_stdio_schema(tmp_path, monkeypatch, mode):
    from contextlib import closing
    from core.execution.store import Store
    import work_memory as wm

    root = tmp_path/'state'
    with monkeypatch.context() as point:
        point.setattr(wm, 'SCHEMA', wm.SCHEMA + '\nCREATE INDEX broken ON missing_table(id);')
        with pytest.raises(sqlite3.OperationalError, match='missing_table'):
            Store(root, lifecycle=mode, windows_stdio=True)
    with closing(sqlite3.connect(root/'core.sqlite3')) as db:
        assert db.execute('SELECT name FROM sqlite_master').fetchall() == []

    store = Store(root, lifecycle=mode, windows_stdio=True)
    try:
        assert (store.lifecycle_pipe is None) == (mode == 'python')
        assert store.db.execute('PRAGMA journal_mode').fetchone()[0] == 'wal'
        assert store.db.execute('PRAGMA synchronous').fetchone()[0] == 2  # FULL
        assert store.db.execute('PRAGMA integrity_check').fetchone()[0] == 'ok'
        with pytest.raises(BlockingIOError, match='CORE_LOCK_HELD'):
            Store(root, lifecycle=mode, windows_stdio=True)
    finally:
        store.close()
    Store(root, lifecycle=mode, windows_stdio=True).close()


@pytest.mark.parametrize('mode', ['python', 'rust', 'shadow'])
def test_windows_preflight_reuses_pinned_child_and_ledger_remains_single(tmp_path, monkeypatch, windows_pin, mode):
    from core.execution.standalone import local_task
    from core.execution.store import Store

    path, _ = windows_pin
    monkeypatch.setenv('RIO_LIFECYCLE_RUST_SHADOW', '1' if mode == 'shadow' else '0')
    store = Store(tmp_path/'state', lifecycle=mode)
    session = 'd'*32
    child = None
    try:
        if mode != 'python':
            child = store.lifecycle_pipe._process
            assert child.poll() is None and store.lifecycle_pipe._sequence == 1
            with pytest.raises(PermissionError):
                path.open('r+b').close()
        else:
            assert store.lifecycle_pipe is None
        task = local_task(store)
        submitted = []
        for _ in range(2):
            ident = task.submit(session, '/core status')['id']
            task.run(ident)
            submitted.append(ident)
            assert task.status(session, ident)['state'] == 'COMPLETED'
        if child is not None:
            assert child is store.lifecycle_pipe._process and child.poll() is None
            assert store.lifecycle_pipe._sequence >= 5  # preflight and two sets of claim/finish
        for _ in submitted:
            assert task.work_memory_tick(force=True)['processed'] == 1
        assert store.rows('PRAGMA integrity_check') == [{'integrity_check': 'ok'}]
        assert not store.rows('PRAGMA foreign_key_check')
        for ident in submitted:
            assert store.row('SELECT COUNT(*) AS n FROM calls WHERE task_id=?', (ident,))['n'] == 1
            rows = store.rows('''SELECT o.task_revision,w.receipt_id FROM events e
                JOIN work_memory_outbox_v1 o ON o.event_seq=e.seq AND o.task_id=e.task_id
                JOIN work_memory_v1 w ON w.event_seq=o.event_seq AND w.task_id=o.task_id
                     AND w.project=o.project AND w.task_revision=o.task_revision
                WHERE e.task_id=? AND e.kind='TASK_FINISHED' AND o.state='DONE' ''', (ident,))
            assert len(rows) == 1 and rows[0]['task_revision'] == 0
    finally:
        store.close()
    if child is not None:
        assert child.poll() is not None
        path.open('r+b').close()


def test_windows_helper_loss_rolls_back_a_claim_and_restart_repins(tmp_path, monkeypatch, windows_pin):
    from core.execution.standalone import local_task
    from core.execution.store import Store

    path, _ = windows_pin
    monkeypatch.delenv('RIO_LIFECYCLE_RUST_SHADOW', raising=False)
    root = tmp_path/'state'
    session = 'f'*32
    store = Store(root, lifecycle='rust')
    try:
        task = local_task(store)
        ident = task.submit(session, '/core status')['id']
        child = store.lifecycle_pipe._process
        child.kill()
        child.wait(5)
        with pytest.raises(lifecycle.NativeTransitionError, match='LIFECYCLE_RUST_ERROR'):
            task.run(ident)
        assert store.lifecycle_pipe._process is None  # no replay in a new child
        assert store.task(ident)['state'] == 'QUEUED' and not store.calls(ident)
        original = path.read_bytes()
        path.write_bytes(b'MZ changed')
        with pytest.raises(lifecycle.NativeTransitionError, match='LIFECYCLE_RUST_ERROR'):
            task.run(ident)
        assert store.task(ident)['state'] == 'QUEUED' and not store.calls(ident)
        path.write_bytes(original)
    finally:
        store.close()
    store = Store(root, lifecycle='rust')
    try:
        task = local_task(store)
        store.interrupted()
        assert store.task(ident)['state'] == 'PAUSED' and not store.calls(ident)
        task.resume(session, ident)
        task.run(ident)
        assert store.task(ident)['state'] == 'COMPLETED'
        assert len(store.calls(ident)) == 1
    finally:
        store.close()


def test_windows_finishing_failure_does_not_dispatch_an_existing_call_again(tmp_path, monkeypatch, windows_pin):
    from core.execution.standalone import local_task
    from core.execution.store import Store

    monkeypatch.delenv('RIO_LIFECYCLE_RUST_SHADOW', raising=False)
    root = tmp_path/'state'
    session = 'a'*32
    store = Store(root, lifecycle='rust')
    try:
        task = local_task(store)
        ident = task.submit(session, '/core status')['id']
        finish = task.record_finish_db

        def lose_helper_then_finish(*args, **kwargs):
            helper = store.lifecycle_pipe._process
            helper.kill()
            helper.wait(5)
            return finish(*args, **kwargs)

        monkeypatch.setattr(task, 'record_finish_db', lose_helper_then_finish)
        with pytest.raises(lifecycle.NativeTransitionError, match='LIFECYCLE_RUST_ERROR'):
            task.run(ident)
        assert store.task(ident)['state'] == 'RUNNING' and len(store.calls(ident)) == 1
        assert not store.rows("SELECT seq FROM events WHERE kind='TASK_FINISHED' AND task_id=?", (ident,))
        assert not store.rows('SELECT event_seq FROM work_memory_outbox_v1 WHERE task_id=?', (ident,))
    finally:
        store.close()
    store = Store(root, lifecycle='rust')
    try:
        task = local_task(store)
        store.interrupted()
        assert store.task(ident)['state'] == 'PAUSED'
        task.resume(session, ident)
        task.run(ident)
        (call,) = store.calls(ident)
        assert call['id'] == ident + '_0_0'
        assert store.task(ident)['state'] == 'COMPLETED'
        assert len(store.rows("SELECT seq FROM call_phases WHERE call_id=? AND phase='ATTEMPTED'", (call['id'],))) == 1
        assert len(store.rows("SELECT seq FROM events WHERE kind='TASK_FINISHED' AND task_id=?", (ident,))) == 1
        assert task.work_memory_tick(force=True)['processed'] == 1
        assert len(store.rows('SELECT receipt_id FROM work_memory_v1 WHERE task_id=?', (ident,))) == 1
    finally:
        store.close()


def test_windows_job_terminates_helper_when_core_is_killed(tmp_path, windows_pin):
    from core.execution.windows_state import C, DWORD, HANDLE, api, close_handle, kernel, open_process

    wait = api(kernel, 'WaitForSingleObject', DWORD, HANDLE, DWORD)
    script = ('from pathlib import Path; import sys; from core.execution.store import Store; '
              'store=Store(Path(sys.argv[1]), lifecycle="rust"); '
              'print(store.lifecycle_pipe._process.pid, flush=True); sys.stdin.buffer.read()')
    core = subprocess.Popen([sys.executable, '-B', '-c', script, str(tmp_path/'state')],
                            cwd=Path(__file__).resolve().parents[2], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    replies = Queue()
    thread = threading.Thread(target=lambda: replies.put(core.stdout.readline()), daemon=True)
    thread.start()
    helper = None
    try:
        pid = int(replies.get(timeout=10))
        helper = open_process(0x00100000, False, pid)  # SYNCHRONIZE
        assert helper, C.WinError(C.get_last_error())
        assert wait(helper, 0) == 258  # WAIT_TIMEOUT (still alive)
        core.kill()
        core.wait(5)
        assert wait(helper, 5000) == 0  # WAIT_OBJECT_0, without a Store.close()
    finally:
        core.kill()
        core.wait(5)
        if helper:
            close_handle(helper)
        thread.join(5)
        core.stdin.close()
        core.stdout.close()
