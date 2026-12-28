import json
from contextlib import closing
import os
import itertools
import subprocess
from pathlib import Path
import sqlite3
import pytest
from core.execution.lifecycle import (STATES, transition_valid, claim_valid, binding_valid, compare_native, snapshot, call_binding)
from core.execution.store import Store
from core.execution.engine import Task
from core.execution.platform_state import prepare_database, state_root
from core.execution.standalone import local_task
from core.execution.types import encoded

@pytest.fixture
def native(monkeypatch):
    path=Path(os.getenv("RIO_WORK_CONTRACT_RUST_BIN","/nonexistent"))
    if not path.is_file(): pytest.skip("build offline native contract")
    monkeypatch.setenv("RIO_LIFECYCLE_RUST_SHADOW","1")
    return path

def state(**kw):
    return dict(dict(id="task1",project="rio",session_id="session1",state="RUNNING",revision=1,owner_token=2,fence=3),**kw)

def test_full_transition_matrix(native):
    for action,old,new in itertools.product(("claim","stop","stop_result","steer","resume","finish","recover","wake"),sorted(STATES),sorted(STATES)):
        before=state(state=old)
        after=state(state=new,revision=1+int(action in {"stop","steer"}),fence=3+int(action=="claim"))
        expected=transition_valid(action,before,after,2)
        compare_native(dict(kind="transition",action=action,before=before,after=after,executor=2),expected)

def test_claim_and_binding_parity(native):
    now=state()
    for key,values in dict(project=["other"],session_id=["other"],id=["other"],state=["PAUSED"],revision=[0,2],owner_token=[0,1],fence=[0,2,4]).items():
        for v in values:
            claim=state(**{key:v})
            for run,rev in itertools.product((True,False),repeat=2):
                expected=claim_valid(now,claim,"rio",2,run,rev)
                compare_native(dict(kind="claim",current=now,claim=claim,project="rio",executor=2,running=run,revision=rev),expected)
    old=call_binding("request1","task1","web.search",'{"x":1}',"revision1","read")
    for key in old:
        new=dict(old,**{key:"0"*64 if key=="args_sha256" else "other"})
        compare_native(dict(kind="idempotency",old=old,new=new),binding_valid(old,new))
    compare_native(dict(kind="idempotency",old=old,new=old),True)

def test_strict_wire(native):
    req=dict(kind="transition",action="finish",before=state(),after=state(state="COMPLETED"),executor=2)
    raw=encoded(req).encode()
    for bad in (raw.replace(b'"executor":2',b'"executor":true'),raw.replace(b'"executor":2',b'"executor":18446744073709551616'),raw.replace(b'"executor":2',b'"executor":2,"executor":3'),raw[:-1]+b',"extra":1}',b'\xff',b' '*16385):
        r=subprocess.run([str(native),"--lifecycle-v1"],input=bad,capture_output=True,timeout=3)
        assert r.returncode!=0 and json.loads(r.stdout)=={"ok":False,"code":"INVALID_LIFECYCLE"}

def test_fenced_pause_resume_and_atomic_event(native,tmp_path):
    s=Store(tmp_path/"state",project="rio")
    try:
        t=Task(s)
        task=t.submit("session1","review local notes")
        claim=s.claim_task(task["id"])
        assert s.owns(claim)
        t.pause("session1",task["id"])
        assert not s.owns(claim)
        s.db.execute("CREATE TRIGGER fail_resume BEFORE INSERT ON events WHEN NEW.kind='USER_RESUMED' BEGIN SELECT RAISE(ABORT,'test fault'); END")
        with pytest.raises(sqlite3.IntegrityError): t.resume("session1",task["id"])
        assert s.task(task["id"])["state"]=="PAUSED"
        s.db.execute("DROP TRIGGER fail_resume")
        t.resume("session1",task["id"])
        claim2=s.claim_task(task["id"])
        assert claim2["fence"]==claim["fence"]+1
        assert not s.owns(claim,running=False,revision=False)
        t.finish(claim2,"COMPLETED","review complete")
        assert s.task(task["id"])["state"]=="COMPLETED"
    finally: s.close()

def test_missing_or_untrusted_oracle_is_fail_closed(monkeypatch,tmp_path):
    s=Store(tmp_path/"state",project="rio")
    try:
        t=Task(s)
        task=t.submit("session1","review local notes")
        monkeypatch.setenv("RIO_LIFECYCLE_RUST_SHADOW","1")
        monkeypatch.setenv("RIO_WORK_CONTRACT_RUST_BIN",str(tmp_path/"missing"))
        with pytest.raises(ValueError,match="LIFECYCLE_SHADOW_MISMATCH"): s.claim_task(task["id"])
        assert s.task(task["id"])["state"]=="QUEUED"
        fake=tmp_path/"fake"; fake.write_text('#!/bin/sh\nprintf \'{"ok":true,"allowed":true,"input_sha256":"bad"}\\n\'\n'); fake.chmod(0o700)
        monkeypatch.setenv("RIO_WORK_CONTRACT_RUST_BIN",str(fake))
        with pytest.raises(ValueError,match="LIFECYCLE_SHADOW_MISMATCH"): s.claim_task(task["id"])
        assert s.task(task["id"])["fence"]==0
    finally: s.close()

def test_cross_project_recovery(native,tmp_path):
    a=Store(tmp_path/"state",project="first")
    b=None
    try:
        ta=Task(a)
        item=ta.submit("session1","review notes")
        claim=a.claim_task(item["id"])
        b=Store(tmp_path/"state",project="second")
        tb=Task(b)
        own=tb.submit("session2","review notes")
        assert not a.owns(claim)
        assert b.claim_task(item["id"]) is None
        with pytest.raises(ValueError,match="TASK_NOT_FOUND"): b.update_task(item["id"],answer="wrong")
        assert not tb.status("session1")
        b.interrupted()
        assert b.task(own["id"])["state"]=="PAUSED"
        assert b.row("SELECT state FROM tasks WHERE id=?",(item["id"],))["state"]=="RUNNING"
        a.close(); a=Store(tmp_path/"state",project="first")
        Task(a)
        a.interrupted()
        assert a.task(item["id"])["state"]=="PAUSED"
    finally:
        a.close()
        if b: b.close()

def test_unresolved_cannot_complete(native,tmp_path):
    s=Store(tmp_path/"state",project="rio")
    try:
        t=Task(s); task=t.submit("session1","review notes")
        claim=s.claim_task(task["id"])
        with s.transaction(claim) as db:
            db.execute("INSERT INTO calls(id,task_id,name,args,revision,effect,state,created,updated) VALUES(?,?,?,?,?,?,?,?,?)",
                       ("request1",task["id"],"web.search","{}","rev","read","UNKNOWN",1,1))
        with pytest.raises(ValueError,match="UNCONFIRMED_TASK_COMPLETION"):
            t.finish(claim,"COMPLETED","not proven")
        assert s.task(task["id"])["state"]=="RUNNING"
        assert not s.rows("SELECT * FROM events WHERE task_id=? AND kind='TASK_FINISHED'",(task["id"],))
    finally:s.close()


def test_actual_process_death_and_backup_recovery(native,tmp_path):
    root=tmp_path/"state"
    child = """
import os,sys
from core.execution.store import Store
from core.execution.engine import Task
s=Store(sys.argv[1],project='rio')
t=Task(s); task=t.submit('session1','review local notes')
claim=s.claim_task(task['id'])
with s.transaction(claim) as db:
    db.execute("INSERT INTO calls(id,task_id,name,args,revision,effect,state,created,updated,owner_token,fence,phase) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
      ('crashkey1',task['id'],'web.search','{}','rev','read','IN_FLIGHT',1,1,claim['owner_token'],claim['fence'],'ATTEMPTED'))
os._exit(77)
"""
    r=subprocess.run([os.sys.executable,"-c",child,str(root)],capture_output=True,timeout=10)
    assert r.returncode==77, r.stderr
    before=Store(root,project="rio")
    try:
        task=before.row("SELECT * FROM tasks")
        assert task["state"]=="RUNNING"
        assert before.calls(task["id"])[0]["state"]=="IN_FLIGHT"
        copy=tmp_path/"restored"
        with state_root(copy) as protected:
            prepare_database(protected)
            with closing(sqlite3.connect(protected/"core.sqlite3")) as db:
                before.db.backup(db)
                assert db.execute("PRAGMA integrity_check").fetchall()==[("ok",)]
                assert db.execute("PRAGMA foreign_key_check").fetchall()==[]
        first=before.rows("SELECT * FROM events ORDER BY seq")
    finally: before.close()
    for location in (root,copy):
        s=Store(location,project="rio")
        try:
            assert s.task(task["id"])["state"]=="RUNNING"
            assert s.calls(task["id"])[0]["state"]=="IN_FLIGHT"
            t=local_task(s)
            s.interrupted()
            assert s.task(task["id"])["state"]=="PAUSED"
            assert s.calls(task["id"])[0]["state"]=="UNKNOWN"
            assert s.rows("SELECT * FROM events ORDER BY seq")==first
            assert s.rows("SELECT * FROM work_memory_outbox_v1")==[]
            assert not s.owns(task,running=False,revision=False)
            calls=s.calls(task["id"])
            # Actual explicit resume uses the standalone status-only adapter:
            # it cannot turn a legacy in-flight call into success or replay it.
            assert t.resume("session1",task["id"])["state"]=="UNKNOWN"
            assert s.calls(task["id"])==calls
            assert s.rows("SELECT * FROM events ORDER BY seq")==first
            assert s.rows("SELECT * FROM work_memory_outbox_v1")==[]
            assert s.rows("PRAGMA integrity_check")==[{"integrity_check":"ok"}]
            assert s.rows("PRAGMA foreign_key_check")==[]
        finally:s.close()
    # Still reject the unsafe setup, including an inherited (unprotected)
    # Windows DACL; chmod-style permissions are not an NTFS ACL check.
    unprotected=tmp_path/"unprotected"
    unprotected.mkdir(mode=0o755)
    if os.name != 'nt':
        unprotected.chmod(0o755)  # independent of the test process umask
    with pytest.raises(ValueError,match="PRIVATE_STATE_REQUIRED"):
        Store(unprotected,project="rio")


def test_outbox_binding_tamper_rolls_back_terminal_state(native,tmp_path):
    s=Store(tmp_path/"state",project="rio")
    try:
        t=Task(s); task=t.submit("session1","review and fix local notes")
        claim=s.claim_task(task["id"])
        s.db.execute("CREATE TRIGGER corrupt_outbox AFTER INSERT ON work_memory_outbox_v1 BEGIN UPDATE work_memory_outbox_v1 SET task_revision=task_revision+1 WHERE event_seq=NEW.event_seq; END")
        with pytest.raises(ValueError,match="OUTBOX_BINDING_MISMATCH"):
            t.finish(claim,"COMPLETED","review complete")
        assert s.task(task["id"])["state"]=="RUNNING"
        assert s.rows("SELECT * FROM work_memory_outbox_v1")==[]
        assert s.rows("SELECT * FROM events WHERE kind='TASK_FINISHED'")==[]
        s.db.execute("DROP TRIGGER corrupt_outbox")
        t.finish(claim,"COMPLETED","review complete")
        outbox=s.rows("SELECT * FROM work_memory_outbox_v1")
        assert len(outbox)==1 and outbox[0]["task_revision"]==claim["revision"]
        t.finish(claim,"COMPLETED","duplicate")
        assert len(s.rows("SELECT * FROM work_memory_outbox_v1"))==1
    finally:s.close()
