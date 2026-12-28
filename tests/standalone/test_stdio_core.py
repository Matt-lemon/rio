"""Independent Core process, isolated state and inherited pipes on Linux/Windows.

On Windows run with --confcutdir=tests/standalone so unrelated POSIX adapter
fixtures are not imported. No accounts, services, device/remote paths or sockets.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
from queue import Empty, Queue
import shutil
import sqlite3
import subprocess
import sys
import threading
import time

import pytest


PROJECT = Path(__file__).resolve().parents[2]
TASK = '1'*32
KEY = TASK + '_0_0'


def command(root):
    return [sys.executable, '-m', 'core.execution.service', '--stdio', '--state', str(root)]


def environment(tmp_path, mode):
    home = tmp_path/'home'
    home.mkdir()
    # Start in an empty home; carry only Python/Windows runtime essentials.
    env = {key: os.environ[key] for key in ('SystemRoot', 'WINDIR', 'PATH', 'TEMP', 'TMP') if key in os.environ}
    env.update(HOME=str(home), USERPROFILE=str(home), PYTHONDONTWRITEBYTECODE='1',
               RIO_PROJECT_ID='standalone-test', RIO_LIFECYCLE_MODE=mode)
    if mode == 'rust':
        binary = Path(os.getenv('RIO_WORK_CONTRACT_RUST_BIN', ''))
        if not binary.is_absolute() or not binary.is_file():
            pytest.skip('set RIO_WORK_CONTRACT_RUST_BIN to the built contract executable')
        if os.name == 'nt':
            from core.execution.windows_state import private_root
            with private_root(tmp_path/'helper') as parent:
                binary = Path(shutil.copyfile(binary, parent/'rio-work-contract.exe'))
            env['RIO_WORK_CONTRACT_RUST_SHA256'] = hashlib.sha256(binary.read_bytes()).hexdigest()
        env['RIO_WORK_CONTRACT_RUST_BIN'] = str(binary)
    return env


@contextmanager
def launch(root, env):
    child = subprocess.Popen(command(root), env=env, cwd=PROJECT, stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    replies = Queue()

    def read():
        for line in child.stdout:
            replies.put(line)
        replies.put(None)

    thread = threading.Thread(target=read, daemon=True)
    thread.start()

    def exchange(op, **data):
        child.stdin.write((json.dumps({'op': op, **data})+'\n').encode())
        child.stdin.flush()
        try:
            raw = replies.get(timeout=10)
        except Empty as exc:
            raise AssertionError('standalone IPC timeout') from exc
        if raw is None:
            assert child.wait(5) == 0, child.stderr.read().decode(errors='replace')
            raise AssertionError('standalone IPC closed without a response')
        return json.loads(raw)

    try:
        yield child, exchange
    finally:
        try:
            child.stdin.close()
            child.wait(10)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(5)
        finally:
            thread.join(5)
            child.stdout.close()
            child.stderr.close()


def wait_state(send, session, ident, state):
    until = time.monotonic() + 10
    while time.monotonic() < until:
        reply = send('task.status', session=session, id=ident)
        if reply['ok'] and reply['result']['state'] == state:
            return reply['result']
        time.sleep(.02)
    pytest.fail(f'missing {state} for {ident}: {reply!r}')


@pytest.mark.parametrize('mode', ['python', 'rust'])
def test_standalone_is_local_and_recovers_after_process_death(tmp_path, mode):
    root = tmp_path/'state'
    env = environment(tmp_path, mode)
    with launch(root, env) as (child, send):
        health = send('health')['result']
        assert health['ready'] and health['profile'] == 'standalone' and health['lifecycle'] == mode
        assert not (root/'service.sock').exists()
        competitor = subprocess.run(command(root), cwd=PROJECT, env=env, input=b'',
                                    capture_output=True, timeout=10)
        assert competitor.returncode != 0 and not competitor.stdout
        if os.name == 'nt':
            assert b'CORE_LOCK_HELD' in competitor.stderr
        assert send('health')['result']['executor_token'] == health['executor_token']
        assert send('agency.ingest') == {'ok': False, 'code': 'PUBLIC_OPERATION_FORBIDDEN'}
        assert [item['name'] for item in send('catalog.list')['result']] == ['core.status']
        session = send('session.open')['result']['session']
        done = send('task.submit', session=session, request='/core status')['result']['id']
        wait_state(send, session, done, 'COMPLETED')
        blocked = send('task.submit', session=session, request='/pc on')['result']['id']
        wait_state(send, session, blocked, 'WAITING_INPUT')
        # Fixture only: model the exact DB rows at a killed executor boundary,
        # without adding an adapter capable of external effects to the child.
        with sqlite3.connect(root/'core.sqlite3') as db:
            db.execute("INSERT INTO tasks(id,session_id,request,completion,state,created,updated,project,owner_token,fence) "
                       "VALUES(?,?,'review fixture','review fixture','RUNNING',1,1,?,?,1)",
                       (TASK, session, 'standalone-test', health['executor_token']))
            db.execute("INSERT INTO calls(id,task_id,name,args,revision,effect,state,created,updated,phase) "
                       "VALUES(?,?,'legacy.fixture','{}','v1','control','IN_FLIGHT',1,1,'ATTEMPTED')", (KEY, TASK))
        db.close()
        child.kill()
        child.wait(5)
    with launch(root, env) as (_, send):
        assert send('health')['result']['executor_token'] > health['executor_token']
        resumed = send('session.open', session=session)['result']
        assert any(row['id'] == TASK and row['state'] == 'PAUSED' for row in resumed['pending'])
        assert send('task.resume', session=session, id=TASK)['result']['state'] == 'UNKNOWN'
        assert send('task.cancel', session=session, id=TASK)['result']['state'] == 'CANCELLED'
        assert send('task.resume', session=session, id=TASK) == {'ok': False, 'code': 'TASK_NOT_RESUMABLE'}
        wait_state(send, session, done, 'COMPLETED')
    db = sqlite3.connect(root/'core.sqlite3')
    try:
        assert db.execute('SELECT id,state FROM calls WHERE task_id=?', (TASK,)).fetchall() == [(KEY, 'UNKNOWN')]
        assert db.execute('SELECT COUNT(*) FROM calls WHERE task_id=?', (done,)).fetchone() == (1,)
        assert db.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    finally:
        db.close()


@pytest.mark.skipif(os.name != 'nt', reason='Windows NTFS and ACL invariants')
def test_windows_refuses_unprotected_root_and_hardlinked_database(tmp_path):
    env = environment(tmp_path, 'python')
    unsafe = tmp_path/'ambient-acl'
    unsafe.mkdir(mode=0o777)
    rejected = subprocess.run(command(unsafe), cwd=PROJECT, env=env, input=b'',
                              capture_output=True, timeout=10)
    assert rejected.returncode != 0 and b'PRIVATE_STATE_REQUIRED' in rejected.stderr
    assert not (unsafe/'core.sqlite3').exists()

    root = tmp_path/'private'
    with launch(root, env) as (_, send):
        assert send('health')['result']['ready']
    os.link(root/'core.sqlite3', root/'additional-link')
    rejected = subprocess.run(command(root), cwd=PROJECT, env=env, input=b'',
                              capture_output=True, timeout=10)
    assert rejected.returncode != 0 and b'PRIVATE_STATE_REQUIRED' in rejected.stderr


@pytest.mark.skipif(os.name != 'nt', reason='Windows reparse-point path invariant')
def test_windows_refuses_redirected_state_path(tmp_path):
    env = environment(tmp_path, 'python')
    real = tmp_path/'real'
    real.mkdir()
    alias = tmp_path/'alias'
    try:
        alias.symlink_to(real, target_is_directory=True)
    except OSError as exc:
        if getattr(exc, 'winerror', None) == 1314:
            pytest.skip('symlinks are unavailable to this unelevated test account')
        raise
    rejected = subprocess.run(command(alias/'state'), cwd=PROJECT, env=env, input=b'',
                              capture_output=True, timeout=10)
    assert rejected.returncode != 0 and b'PRIVATE_STATE_REQUIRED' in rejected.stderr
    assert not (real/'state').exists()
