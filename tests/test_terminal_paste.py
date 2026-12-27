import json
import os
from pathlib import Path
import select
import subprocess
import sys
import threading
import time
from unittest.mock import Mock

import pytest

from core import terminal_input
from core.execution import console
from core.execution.themis_client import ApprovalConsole


def test_raw_bracketed_paste_is_one_input(monkeypatch):
    monkeypatch.setattr(terminal_input, '_configure_line_editing', lambda: None)
    items = iter(['\x1b[200~Python 3.12', '  indent', '', 'last\x1b[201~', '/exit'])
    monkeypatch.setattr('builtins.input', lambda _: next(items))
    assert terminal_input.read_user_input() == 'Python 3.12\n  indent\n\nlast'
    assert terminal_input.read_user_input() == '/exit'


def test_unfinished_raw_paste_never_returns_partial_request(monkeypatch):
    monkeypatch.setattr(terminal_input, '_configure_line_editing', lambda: None)
    values = iter(['\x1b[200~first', 'second'])
    def next_line(_):
        try: return next(values)
        except StopIteration: raise EOFError
    monkeypatch.setattr('builtins.input', next_line)
    with pytest.raises(EOFError):
        terminal_input.read_user_input()


@pytest.mark.skipif(sys.platform == 'win32', reason='POSIX PTY test')
def test_real_threaded_pty_bracketed_paste_preserves_newlines(tmp_path):
    import pty
    pytest.importorskip('readline')
    project = Path(__file__).resolve().parents[1]
    child = """
import json, threading
from core.terminal_input import read_user_input
def run():
    print('RESULT='+json.dumps(read_user_input()),flush=True)
    print('RESULT='+json.dumps(read_user_input()),flush=True)
threading.Thread(target=run).start()
"""
    master, slave = pty.openpty()
    env = {'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin',
           'TERM': 'xterm-256color', 'LC_ALL':'C.UTF-8',
           'PYTHONPATH':str(project), 'PYTHONDONTWRITEBYTECODE':'1'}
    proc = subprocess.Popen([sys.executable,'-B','-c',child], cwd=project,
                            stdin=slave,stdout=slave,stderr=slave,env=env)
    os.close(slave)
    chunks=bytearray()
    def wait_for(marker):
        until=time.monotonic()+5
        while marker not in chunks and time.monotonic()<until:
            if select.select([master],[],[],.1)[0]:
                try: chunks.extend(os.read(master,4096))
                except OSError: break
        assert marker in chunks, bytes(chunks)
    try:
        wait_for(b'You: ')
        os.write(master,b'\x1b[200~first\nsecond\nthird\x1b[201~\r')
        wait_for(b'RESULT="first\\nsecond\\nthird"')
        os.write(master,b'/exit\r')
        wait_for(b'RESULT="/exit"')
        assert proc.wait(timeout=3)==0
    finally:
        if proc.poll() is None:
            proc.kill();proc.wait(timeout=3)
        os.close(master)


class FixtureClient:
    def __init__(self):
        self.calls=[]
    def request(self,op,**kwargs):
        self.calls.append((op,kwargs))
        if op=='session.open':
            return {'session':'a'*32,'cursor':0,'pending':[]}
        if op=='task.submit':
            return {'id':'fixture-task'}
        if op=='task.events':
            return []
        if op=='suggestions.claim':
            return None
        return {'ready':True}


def run_console(tmp_path,monkeypatch,commands):
    path=tmp_path/'session.json'
    def saved():
        if path.exists():
            return json.loads(path.read_text())['session'],path
        return None,path
    monkeypatch.setattr(console,'saved_session',saved)
    client=FixtureClient()
    inputs=iter(commands)
    assert console.run(Mock(), client=client, read_input=lambda:next(inputs),direct_wake=True)
    return client


def test_multiline_submission_preserved_once_and_no_approval_dispatch(tmp_path,monkeypatch):
    text='Python 문제\n  line 2\n/clear\nline 4'
    monkeypatch.setattr(ApprovalConsole,'handle',lambda *args:pytest.fail('multiline approval handler called'))
    monkeypatch.setattr(ApprovalConsole,'direct_wake',lambda *args:pytest.fail('multiline direct wake called'))
    client=run_console(tmp_path,monkeypatch,[text,'/exit'])
    assert [v['request'] for op,v in client.calls if op=='task.submit']==[text]
    assert not any(op in ('task.steer','session.clear') for op,_ in client.calls)


def test_multiline_approval_input_not_submitted_or_executed(tmp_path,monkeypatch):
    monkeypatch.setattr(ApprovalConsole,'handle',lambda *args:pytest.fail('approval handler called'))
    monkeypatch.setattr(ApprovalConsole,'direct_wake',lambda *args:pytest.fail('direct wake called'))
    client=run_console(tmp_path,monkeypatch,['text\n/confirm synthetic-code\nmore','/exit'])
    assert not any(op in ('task.submit','task.steer','session.clear') for op,_ in client.calls)


def test_busy_console_receives_one_multiline_steer(tmp_path,monkeypatch):
    monkeypatch.setattr(ApprovalConsole,'handle',lambda *args:False)
    monkeypatch.setattr(ApprovalConsole,'direct_wake',lambda *args:False)
    text='수정\n  second\nthird'
    client=run_console(tmp_path,monkeypatch,['start task',text,'/exit'])
    assert [v['request'] for op,v in client.calls if op=='task.submit']==['start task']
    assert [v['request'] for op,v in client.calls if op=='task.steer']==[text]
