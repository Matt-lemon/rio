import json, sqlite3, threading
from pathlib import Path
import pytest
import work_memory as wm
from core.execution.store import Store
from core.execution.engine import Task
from core.execution.service import Application
from core.context_tools import _model_payload, _external_plan_input
from core.execution.planner import _protected_free_summary

SESSION='f'*32

def completed(tmp_path,project='rio'):
    store=Store(tmp_path/'state',project=project);task=Task(store)
    row=task.submit(SESSION,'SYNTH_PRIVATE_TASK 수정해줘')
    task.finish(store.claim_task(row['id']),'COMPLETED','SYNTH_PRIVATE_ANSWER [scope]')
    o=store.rows('SELECT * FROM work_memory_outbox_v1')[0]
    return store,task,row['id'],o['event_seq'],o['task_revision']

def test_late_failure_not_truncated(tmp_path):
    s,t,ident,seq,rev=completed(tmp_path)
    try:
        for i in range(15):s.event(SESSION,ident,'WORK_OBSERVATION',{'task_revision':rev,'status':'OBSERVED','receipt':f'observed:good-{i}'})
        s.event(SESSION,ident,'TEST_RUN',{'task_revision':rev,'status':'FAILED','receipt':'test_run:late','passed':1,'failed':1})
        r=wm.build_candidate(s,project='rio',task_id=ident,event_seq=seq,task_revision=rev)
        assert r['outcome']=='FAILED' and {'kind':'test_run','ref':'late'} in r['evidence'] and len(r['evidence'])==16
    finally:s.close()

def test_old_false_verified_repaired_and_misattributed_quarantined(tmp_path):
    s,t,ident,seq,rev=completed(tmp_path)
    try:
        valid=wm.build_candidate(s,project='rio',task_id=ident,event_seq=seq,task_revision=rev)
        fake={**valid,'outcome':'VERIFIED','evidence':valid['evidence']+[{'kind':'test_run','ref':'forged'}]}
        wrong={**fake,'project':'other'}
        with s.transaction():
            j=wm.WorkJournal.from_store(s);j.record(fake,authorized_project='rio');j.record(wrong,authorized_project='other')
        assert wm.WorkJournal.from_store(s).recall('',authorized_project='rio').records[0]['outcome']=='REPORTED'
        assert wm.WorkJournal.from_store(s).recall('',authorized_project='other').records==()
        assert wm.audit_legacy_receipts(s)==2
        assert wm.audit_legacy_receipts(s)==0
        assert s.rows('SELECT project,outcome FROM work_memory_v1')==[{'project':'rio','outcome':'REPORTED'}]
        assert len(s.rows('SELECT * FROM work_memory_quarantine_v1'))==2
    finally:s.close()

def test_scope_reuses_db_but_not_prior_project_session(tmp_path):
    s,t,ident,*_=completed(tmp_path,project='old');wm.process_pending(s,project='old');s.close()
    s=Store(tmp_path/'state',project='new');app=Application(s)
    try:
        with pytest.raises(ValueError,match='SESSION_PROJECT_MISMATCH'):
            app.dispatch({'op':'work.recall','session':SESSION,'query':'','history':True})
        assert app.dispatch({'op':'work.recall','session':'a'*32,'query':'','history':True})['records']==[]
        with pytest.raises(ValueError):s.task(ident)
    finally:s.close()

def test_work_original_context_and_marker_injection(tmp_path):
    s,t,ident,*_=completed(tmp_path)
    try:
        session=s.session(SESSION)
        assert [m['tag'] for m in session['messages']]==['work','work']
        p={'current_user':'그거 말고 다른 거 알려줘','recent_turns':session['messages'], 'recent_turn_tags':[m.get('tag') for m in session['messages']], 'recent_turn_texts':[m['content'] for m in session['messages']], 'tools':[]}
        assert 'SYNTH_PRIVATE' not in str(_model_payload(p))
        assert 'SYNTH_PRIVATE' not in str(_external_plan_input(p))
        assert 'SYNTH_PRIVATE' not in _protected_free_summary('assistant: SYNTH_PRIVATE [scope] [work]',nas_mode=False)
        for i in range(16):s.append_turn(SESSION,'user',f'가벼운 인사 {i}')
        assert 'SYNTH_PRIVATE' not in s.session(SESSION)['summary']
    finally:s.close()

def test_native_id_rejected(tmp_path,monkeypatch):
    s,t,ident,seq,rev=completed(tmp_path)
    try:
        receipt=wm.build_candidate(s,project='rio',task_id=ident,event_seq=seq,task_revision=rev,proof_mode='python')
        monkeypatch.setattr(wm,'_rust_request',lambda _: {'ok':True,'receipt_id':'0'*64,'canonical':wm.canonical(receipt)})
        with pytest.raises(ValueError,match='response invalid'):wm._rust_encode(receipt)
        bad={**receipt,'title':'bad\ud800'}
        with pytest.raises(ValueError):wm.validate(bad)
    finally:s.close()

def test_readonly_empty_does_not_create_database(tmp_path):
    path=tmp_path/'absent'/'work.sqlite3';assert wm.recall_text('',authorized_project='rio',db_path=path).records==()
    assert not path.exists() and not path.parent.exists()
    with sqlite3.connect(':memory:') as db:
        db.execute('BEGIN');assert wm.recall_text('',authorized_project='rio',db=db).records==()
        assert db.in_transaction


def test_late_failure_reaudits_published_receipt(tmp_path):
    s,t,ident,seq,rev=completed(tmp_path)
    try:
        s.event(SESSION,ident,'TEST_RUN',{'task_revision':rev,'status':'PASSED','receipt':'test_run:yes','passed':1,'failed':0})
        assert wm.process_pending(s)['processed']==1
        wm.audit_legacy_receipts(s)
        assert s.rows('SELECT outcome FROM work_memory_v1')[0]['outcome']=='VERIFIED'
        s.event(SESSION,ident,'TEST_RUN',{'task_revision':rev,'status':'FAILED','receipt':'test_run:no','passed':1,'failed':1})
        assert wm.WorkJournal.from_store(s).recall('',authorized_project='rio').records[0]['outcome']=='FAILED'
        assert wm.audit_legacy_receipts(s)==1
        assert s.rows('SELECT outcome FROM work_memory_v1')[0]['outcome']=='FAILED'
    finally:s.close()

def test_long_invalid_proof_events_are_filtered_before_wire(tmp_path):
    s,t,ident,seq,rev=completed(tmp_path)
    try:
        for i in range(130):s.event(SESSION,ident,'WORK_OBSERVATION',{'task_revision':rev,'status':'OBSERVED','receipt':'observed:'+'㐀'*100})
        s.event(SESSION,ident,'TEST_RUN',{'task_revision':rev,'status':'FAILED','receipt':'test_run:real-failure','passed':0,'failed':1})
        r=wm.build_candidate(s,project='rio',task_id=ident,event_seq=seq,task_revision=rev)
        assert r['outcome']=='FAILED' and {'kind':'test_run','ref':'real-failure'} in r['evidence']
    finally:s.close()

def test_two_workers_only_one_counts_publication(tmp_path,monkeypatch):
    s,t,ident,*_=completed(tmp_path)
    other=Store(tmp_path/'state',project='rio')
    barrier=threading.Barrier(2);original=wm.WorkJournal.pending
    def pending(j,**kw):
        values=original(j,**kw);barrier.wait(5);return values
    monkeypatch.setattr(wm.WorkJournal,'pending',pending)
    results=[];errors=[]
    def run(store):
        try:results.append(wm.process_pending(store)['processed'])
        except Exception as exc:errors.append(exc)
    a=threading.Thread(target=run,args=(s,));b=threading.Thread(target=run,args=(other,))
    try:
        a.start();b.start();a.join(10);b.join(10)
        assert not errors and sorted(results)==[0,1]
        assert len(s.rows('SELECT * FROM work_memory_v1'))==1
    finally:s.close();other.close()

def test_legacy_summary_preserved_outside_model_context(tmp_path):
    s,t,ident,*_=completed(tmp_path)
    with s.transaction() as db:
        db.execute("UPDATE sessions SET summary='LEGACY_TRUNCATED_SECRET [scope]',summary_version=0 WHERE id=?",(SESSION,))
    s.close();s=Store(tmp_path/'state',project='rio')
    try:
        assert s.session(SESSION)['summary']==''
        assert s.rows('SELECT project,summary FROM session_summary_legacy_v1')==[{'project':'rio','summary':'LEGACY_TRUNCATED_SECRET [scope]'}]
    finally:s.close()

def test_previous_project_pending_can_publish_without_session_access(tmp_path):
    s,t,ident,*_=completed(tmp_path,project='old');s.close()
    s=Store(tmp_path/'state',project='new');t=Task(s)
    try:
        result=t.work_memory_tick(force=True)
        assert result['project']=='old' and result['processed']==1
        assert wm.WorkJournal.from_store(s).recall('',authorized_project='new').records==()
        with pytest.raises(ValueError,match='SESSION_PROJECT_MISMATCH'):s.session(SESSION)
    finally:s.close()
