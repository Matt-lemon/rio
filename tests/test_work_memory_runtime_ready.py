"""Worker lifecycle, migration and local-only projection; synthetic ledgers."""
import sqlite3
import threading
import time

import pytest
from core.execution.store import Store
from core.execution.engine import Task
from core.context_tools import _model_payload
from core.execution.planner import _protected_free_summary
import work_memory as wm

SESSION="b"*32


def finish(store, task, text):
    row=task.submit(SESSION,text)
    claim=store.claim_task(row["id"])
    task.finish(claim,"COMPLETED","합성 결과")
    return row["id"]


def test_idle_core_worker_publishes_without_manual_cli(tmp_path):
    root=tmp_path/"state";root.mkdir(mode=0o700)
    store=Store(root,project="rio");task=Task(store)
    finish(store,task,"합성 회상 오류 수정해줘")
    thread=threading.Thread(target=task.loop)
    thread.start()
    try:
        deadline=time.monotonic()+5
        while time.monotonic()<deadline:
            with store.lock:
                rows=wm.WorkJournal.from_store(store).recall("",authorized_project="rio").records
            if rows:break
            time.sleep(.02)
        assert len(rows)==1 and rows[0]["outcome"]=="REPORTED"
    finally:
        task.stopping.set();task.wake.set();thread.join(5)
        assert not thread.is_alive()
        store.close()


def test_retry_defers_failed_item_without_starvation(tmp_path,monkeypatch):
    now=[100.0]
    root=tmp_path/"state";root.mkdir(mode=0o700)
    store=Store(root,clock=lambda:now[0],project="rio");task=Task(store)
    first=finish(store,task,"첫 작업 수정해줘");second=finish(store,task,"다음 작업 수정해줘")
    original=wm.build_candidate
    def fail_first(*args,**kwargs):
        if kwargs["task_id"]==first:raise ValueError("synthetic failure")
        return original(*args,**kwargs)
    monkeypatch.setattr(wm,"build_candidate",fail_first)
    try:
        first_result=wm.process_pending(store,limit=1)
        assert first_result["processed"]==0 and first_result["remaining"]==2
        result=wm.process_pending(store,limit=1)
        assert result["processed"]==1 and result["remaining"]==1
        rec=wm.WorkJournal.from_store(store).recall("",authorized_project="rio").records
        assert rec[0]["task_id"]==second
        now[0]+=3
        monkeypatch.setattr(wm,"build_candidate",original)
        assert wm.process_pending(store,limit=1)["processed"]==1
        assert wm.WorkJournal.from_store(store).pending_count(authorized_project="rio")==0
    finally:store.close()


def test_schema_migrates_existing_outbox_and_does_not_commit_on_read(tmp_path):
    root=tmp_path/"state";root.mkdir(mode=0o700)
    db=sqlite3.connect(root/"core.sqlite3")
    db.execute("""CREATE TABLE work_memory_outbox_v1
        (project TEXT,task_id TEXT,event_seq INTEGER,task_revision INTEGER,state TEXT,
        receipt_id TEXT,PRIMARY KEY(project,task_id,event_seq))""")
    db.execute("INSERT INTO work_memory_outbox_v1 VALUES('rio','legacy',1,0,'PENDING',NULL)")
    db.commit();db.close();(root/"core.sqlite3").chmod(0o600)
    s=Store(root,project="rio")
    try:
        cols={r[1] for r in s.db.execute("PRAGMA table_info(work_memory_outbox_v1)")}
        assert set(wm.OUTBOX_MIGRATION)<=cols
        assert wm.WorkJournal.from_store(s).pending_count(authorized_project="rio")==1
        with pytest.raises(RuntimeError),s.transaction():
            j=wm.WorkJournal.from_store(s)
            j.enqueue(authorized_project="rio",task_id="rollback",event_seq=2,task_revision=0)
            assert j.pending_count(authorized_project="rio")==2
            raise RuntimeError("rollback")
        assert wm.WorkJournal.from_store(s).pending_count(authorized_project="rio")==1
    finally:s.close()


def test_work_receipt_filtered_even_when_nas_routing_disabled():
    normal={"role":"user","content":"보통 질의"}
    payload={"recent_turns":[{"role":"user","content":"/work recall SYNTHETIC_WORK"},
                             {"role":"assistant","content":"SYNTHETIC_ANSWER"},normal],
             "recent_turn_tags":["work","work",""],"current_user":"그거 알려줘"}
    cleaned=_model_payload(payload)
    assert cleaned["recent_turns"]==[normal]
    summary="user: /work recall SYNTHETIC_WORK [work]\nassistant: SYNTHETIC_ANSWER [work]\nuser: 보통"
    assert "SYNTHETIC" not in _protected_free_summary(summary,nas_mode=False)
