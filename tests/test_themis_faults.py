"""Process-boundary fault injection for Themis. No real transports or service sockets."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from core.execution.client import CoreClient
from core.execution.peers import PeerClient
from core.execution.themis_desktop import Desktop
from core.execution.types import source_revision
from test_themis_ipc import CORE, SESSION, launch, stop


def until(read, timeout=5):
    end=time.monotonic()+timeout
    while time.monotonic()<end:
        data=read()
        if data:return data
        time.sleep(.02)
    raise AssertionError('CHECKPOINT_TIMEOUT')


class Rig:
    def __init__(self,root):
        self.root=root
        self.broker=self.core=None
        self.caller=CoreClient(root/'requester.sock')
        self.operator=PeerClient(root/'approval.sock',os.getuid(),timeout=4)
        self.desktop=Desktop(self.operator,source_revision())

    def start(self,hold=None):
        if hold:(self.root/'hold').write_text(hold)
        self.broker=launch(self.root,desktop=True)
        self.start_core()

    def start_core(self):
        self.core=subprocess.Popen([sys.executable,'-B','-c',CORE,str(self.root)],
            cwd=Path(__file__).resolve().parents[1],stderr=subprocess.PIPE)
        def ready():
            if self.core.poll() is not None:raise AssertionError(self.core.stderr.read().decode())
            try:return self.caller.request('health')['ready']
            except (OSError,ValueError):return False
        until(ready)

    def kill(self,side):
        process=getattr(self,side)
        process.kill()
        stop(process)
        setattr(self,side,None)

    def rows(self,side,sql,*args):
        path=self.root/side/'core.sqlite3'
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            return db.execute(sql,args).fetchall()

    def sent(self):
        path=self.root/'sent.txt'
        return path.read_text().splitlines() if path.exists() else []

    def submit(self,wait=True):
        self.task=self.caller.request('task.submit',session=SESSION,request='메인 PC 켜줘')['id']
        self.key=self.task+'_0_0'
        if wait:
            until(lambda:self.rows('requester','SELECT state FROM tasks WHERE id=?',self.task)==[('UNKNOWN',)])
            item,=self.desktop.poll()['pending']
            assert item['request_id']==self.key and item['origin_session']==SESSION and not item['eligible']
            proof=self.desktop.request('review',request_id=self.key)
            self.proof=dict(origin_session=SESSION,request_id=self.key,digest=proof['digest'],nonce=proof['nonce'])

    def wait_for_hold(self):
        marker=self.root/'reached'
        until(lambda:marker.exists() and marker.read_text()==(self.root/'hold').read_text())

    def decide(self,choice='once'):
        return self.desktop.request('decide',choice=choice,**self.proof)['status']

    def check_result(self,state,phase,sends):
        def receipts():
            events=self.caller.request('task.events',session=SESSION,after=0)
            return [r for r in events if r['kind']=='APPROVAL_RESULT' and r['task_id']==self.task]
        result,=until(receipts,timeout=2.5)
        assert result['payload']['state']==state and result['payload']['request_id']==self.key
        assert self.caller.request('task.status',session=SESSION,id=self.task)['state']==state
        assert self.rows('requester','SELECT phase FROM calls WHERE id=?',self.key)==[(phase,)]
        assert self.rows('requester',"SELECT COUNT(*) FROM events WHERE task_id=? AND kind='RESULT_RECONCILED'",self.task)==[(1,)]
        assert not self.desktop.poll()['pending'] and not self.desktop.poll()['rules']
        assert receipts()==[result] and self.sent().count(self.key)==sends
        assert not (self.root/'adapter-status').exists()
        for side in ('private','requester'):
            assert self.rows(side,'PRAGMA integrity_check')==[('ok',)]


@contextmanager
def disposable(monkeypatch):
    with tempfile.TemporaryDirectory(prefix='rio-fault-') as folder:
        root=Path(folder)
        target=root/'mock.json'
        target.write_text(json.dumps(dict(schema_version=1,enabled=True,device_id='0'*32,
            label='컴퓨터',component='main',confirmed_pc_virtual_switch=True,pc_host='192.0.2.1')))
        target.chmod(0o600)
        monkeypatch.setenv('HOME',folder)
        monkeypatch.setenv('RIO_PC_TARGET_FILE',str(target))
        monkeypatch.setenv('RIO_PC_TRANSPORT','pat')
        r=Rig(root)
        try:yield r
        finally:
            (root/'release').touch()
            for process in (r.core,r.broker):
                if process:stop(process)


@pytest.fixture
def rig(monkeypatch):
    with disposable(monkeypatch) as r:yield r


@pytest.mark.parametrize('point,sends,phase',[
    ('uncommitted',0,'RESULT_CONFIRMED'),('reserved',0,'ATTEMPTED'),
    ('prepared',0,'ATTEMPTED'),('attempted',0,'ATTEMPTED'),('sent',1,'ATTEMPTED'),
    ('accepted',1,'ACCEPTED'),('saved',1,'RESULT_CONFIRMED')])
def test_power_loss_at_decision_boundaries(rig,point,sends,phase):
    r=rig
    if point=='accepted':(r.root/'accept-only').touch()
    r.start(point)
    r.submit()
    assert not r.sent()
    with ThreadPoolExecutor(max_workers=1) as worker:
        response=worker.submit(r.decide)
        r.wait_for_hold()
        r.kill('broker')
        with pytest.raises((ValueError,OSError)):response.result(3)
    r.kill('core')
    assert r.sent()==[r.key]*sends
    (r.root/'release').touch()
    r.start()
    if point=='uncommitted':
        assert r.rows('private','SELECT state FROM themis_intents')==[('PENDING',)]
        assert not r.rows('private','SELECT * FROM bridge_calls')
        with pytest.raises(ValueError,match='APPROVAL_CHALLENGE_INVALID'):r.decide()
        item,=r.desktop.poll()['pending']
        assert r.desktop.decide(item,False)['status']=='DENIED'
        state='FAILED'
    else:
        assert r.rows('private','SELECT state FROM themis_intents')==[('CONSUMED',)]
        assert r.rows('private','SELECT request_id FROM bridge_calls')==[(r.key,)]
        with pytest.raises(ValueError,match='APPROVAL_CLOSED'):r.decide()
        state='COMPLETED' if point=='saved' else 'UNKNOWN'
    r.check_result(state,phase,sends)
    assert r.rows('private',"SELECT count(*) FROM themis_events WHERE kind='USER_CONFIRMED'")==[(int(point!='uncommitted'),)]


@pytest.mark.parametrize('side',['core','broker'])
def test_loss_of_staging_ack_reconciles_without_resume(rig,side):
    r=rig
    r.start('staged')
    r.submit(wait=False)
    r.wait_for_hold()
    r.kill(side)
    (r.root/'release').touch()
    if side=='broker':
        r.broker=launch(r.root,desktop=True)
        until(lambda:r.rows('requester','SELECT state FROM tasks')==[('UNKNOWN',)])
    item,=r.desktop.poll()['pending']
    assert item['request_id']==r.key and not r.sent()
    assert r.desktop.decide(item,True)['status']=='OBSERVED'
    if side=='core':r.start_core()
    r.check_result('COMPLETED','RESULT_CONFIRMED',1)


def elapsed_expiry(r):
    """Optional wall-clock check. Run directly outside the quick root suite."""
    started=time.monotonic()
    r.start()
    r.submit()
    item,=r.desktop.poll()['pending']
    r.kill('broker')
    r.kill('core')
    time.sleep(max(0,item['expires']-time.time())+.25)
    r.start()
    with pytest.raises(ValueError,match='APPROVAL_EXPIRED'):r.decide()
    r.check_result('FAILED','RESULT_CONFIRMED',0)
    assert r.rows('private',"SELECT kind FROM themis_events WHERE kind='EXPIRED'")==[('EXPIRED',)]
    assert not r.sent()
    print(f'EXPIRY_RESTART_OK elapsed={time.monotonic()-started:.2f}s expired=1 sends=0')


@pytest.mark.parametrize('race',['same','opposite','two_windows','console'])
def test_two_decisions_one_effect_across_real_sockets(rig,race):
    r=rig
    r.start()
    other=Desktop(r.operator,source_revision())
    counts={'OBSERVED':0,'DENIED':0}
    for _ in range(10):
        r.submit()
        barrier=threading.Barrier(2)
        def left():return r.decide()
        if race=='two_windows':
            fresh=other.request('review',request_id=r.key)
            def right():
                return other.request('decide',origin_session=SESSION,request_id=r.key,
                    choice='once',nonce=fresh['nonce'],digest=fresh['digest'])['status']
        elif race=='console':
            def right():
                return r.operator.request('reject',session=other.session,request_id=r.key)['code']
        else:
            def right():return r.decide('deny' if race=='opposite' else 'once')
        def compete(action):
            barrier.wait(3)
            try:return action()
            except ValueError as e:return str(e)
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies=list(pool.map(compete,[left,right]))
        winning,=[x for x in replies if x in ('OBSERVED','DENIED','APPROVAL_DENIED')]
        assert any(x in ('APPROVAL_CLOSED','APPROVAL_SESSION_MISMATCH') for x in replies)
        accepted=winning=='OBSERVED'
        if race in ('same','two_windows'):assert accepted
        counts['OBSERVED' if accepted else 'DENIED']+=1
        r.check_result('COMPLETED' if accepted else 'FAILED','RESULT_CONFIRMED',int(accepted))
        assert r.rows('private',"SELECT kind FROM themis_events WHERE id=? AND kind IN ('USER_CONFIRMED','USER_DENIED')",
                      r.key)==[('USER_CONFIRMED' if accepted else 'USER_DENIED',)]
    assert len(set(r.sent()))==len(r.sent())==counts['OBSERVED']
    print('RACE_OK',race,counts,'duplicates=0')


def test_slow_backend_disconnects_then_finishes_once(rig):
    r=rig
    r.start('sent')
    r.submit()
    r.operator.timeout=.2
    with pytest.raises(TimeoutError):r.decide()
    r.wait_for_hold()
    assert r.sent()==[r.key]
    # The dispatch holds the lock. An incomplete receipt cannot conclude failure.
    assert not any(e['kind']=='APPROVAL_RESULT' for e in r.caller.request('task.events',session=SESSION,after=0))
    (r.root/'release').touch()
    r.operator.timeout=3
    assert not r.desktop.poll()['pending']
    r.check_result('COMPLETED','RESULT_CONFIRMED',1)


def test_review_does_not_survive_restart_or_transfer_to_another_window(rig):
    r=rig
    r.start()
    r.submit()
    original,=r.desktop.poll()['pending']
    r.kill('broker')
    with pytest.raises(OSError):r.desktop.poll()
    r.broker=launch(r.root,desktop=True)
    with pytest.raises(ValueError,match='APPROVAL_CHALLENGE_INVALID'):r.decide()
    assert not r.sent()
    assert r.rows('private',"SELECT kind FROM themis_events WHERE kind='REVIEW_RESET'")==[('REVIEW_RESET',)]
    assert r.desktop.poll()['pending']==[original]
    assert r.desktop.decide(original,True)['status']=='OBSERVED'
    r.check_result('COMPLETED','RESULT_CONFIRMED',1)


if __name__=='__main__':
    with pytest.MonkeyPatch.context() as env, disposable(env) as temporary:
        elapsed_expiry(temporary)
