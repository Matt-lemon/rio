import copy
import json
import os
from pathlib import Path

import pytest
import work_memory as wm
from core.execution.adapters import Adapters
from core.execution.capability import valid_output
from core.execution.catalog import Catalog
from core.execution.engine import Task
from core.execution.plugins import PluginSet
from core.execution.service import Application
from core.execution.store import Store
from core.execution.types import ToolResult, spec, fingerprint
from core.execution.bridge import Bridge

S='a'*32
DECL={
    'name':'plugin.synthetic.inspect','version':'1.2.3','description':'Synthetic fixture only',
    'effect':'compute','parameters':{'type':'object','properties':{'sample':{'type':'string','maxLength':64}},
                                   'required':['sample'],'additionalProperties':False},
    'artifact_sha256':'1'*64,
    'result_evidence_schema':{'type':'object','properties':{'count':{'type':'integer','minimum':0}},
                              'required':['count'],'additionalProperties':False},
}
A={'sample':'PRIVATE_SYNTH_ARGUMENT'}

class MockBrowser:
    session_id=S

def plugin_fixture(events, *, bad=False, declaration=None):
    def callback(args,key):
        events.append((copy.deepcopy(args),key))
        return ToolResult('OBSERVED','fixture result',{'count':'bad' if bad else 1},key,'VALIDATED_OUTPUT')
    return PluginSet([(declaration or DECL,callback)])

def test_standard_capability_and_current_request_policy():
    cat=Catalog(provider=lambda:{'spotify.control':spec('spotify.control','mock','control',action={'type':'string','enum':['play','status']})})
    tool=cat.describe('spotify.control')
    assert tool['capability_id']=='spotify.control'
    assert tool['version']=='1.0.0' and tool['input_schema']==tool['parameters']
    assert tool['output_schema']['required']==['status','message','evidence','request_id','confirmation','code']
    assert tool['evidence_level']=='backend_receipt_or_report' and 'fresh_user_request' in tool['preconditions']
    assert not tool['required_permission']['granted']
    base={k:v for k,v in tool.items() if k!='revision'}
    assert fingerprint(base)==tool['revision']
    assert cat.capability('spotify.control',{'action':'status'})['required_permission']['approval_class']=='read'
    assert cat.capability('spotify.control',{'action':'play'})['required_permission']['approval_class']=='once'

def test_plugin_registration_changes_revision_and_never_grants_permission():
    events=[]
    cat=Catalog(provider=lambda:{},plugins=plugin_fixture(events))
    t=cat.describe(DECL['name'])
    assert t['version']=='1.2.3' and not t['required_permission']['granted']
    assert 'current_local_adapter_artifact' in t['preconditions']
    assert t['output_schema']['allOf'][0]['then']['properties']['evidence']==DECL['result_evidence_schema']
    assert cat.capability(DECL['name'],A)['required_permission']['approval_class']=='once'
    changed=Catalog(provider=lambda:{},plugins=plugin_fixture(events,declaration={**DECL,'artifact_sha256':'2'*64}))
    with pytest.raises(ValueError,match='TOOL_REVISION_CHANGED'):
        changed.check(DECL['name'],A,t['revision'])
    with pytest.raises(ValueError,match='INVALID_PLUGIN_DECLARATION'):
        PluginSet([({**DECL,'permission_granted':True},lambda *_:None)])
    assert not events

def test_plugin_uses_existing_bridge_approval_then_only_once(tmp_path):
    s=Store(tmp_path/'state',project='rio');events=[]
    try:
        plugins=plugin_fixture(events)
        cat=Catalog(provider=lambda:{},plugins=plugins)
        bridge=Bridge(s,catalog=cat,adapters=Adapters(s,plugins=plugins),require_approval=True)
        s.session(S)
        req={'op':'call','session':S,'request_id':'plugin_request_01','name':DECL['name'],'args':A,
             'revision':cat.describe(DECL['name'])['revision'],'original_request':'inspect synthetic fixture'}
        first=bridge.dispatch(req)
        assert first['result']['code']=='USER_APPROVAL_REQUIRED' and events==[]
        preview=bridge.approval_dispatch({'op':'preview','session':S,'request_id':req['request_id']},os.getuid())
        result=bridge.approval_dispatch({'op':'confirm','session':S,'request_id':req['request_id'],
                                         'digest':preview['digest'],'nonce':preview['nonce']},os.getuid())
        assert result['result']['status']=='OBSERVED'
        assert len(events)==1
        again=bridge.dispatch(req)
        assert again['result']['status']=='OBSERVED' and len(events)==1
    finally:s.close()

def seed(tmp_path, *, bad=False, proof=True, duplicate=False):
    events=[];clock=[1000.0]
    s=Store(tmp_path/'state',project='rio',clock=lambda:clock[0])
    plugins=plugin_fixture(events,bad=bad);cat=Catalog(provider=lambda:{},plugins=plugins)
    task=Task(s,catalog=cat,adapters=Adapters(s,plugins=plugins))
    item=task.submit(S,'review synthetic fixture');claim=s.claim_task(item['id'])
    result=task.runner.call(claim,DECL['name'],A,'recipe_call_01',cat.describe(DECL['name'])['revision'],MockBrowser())
    if not bad:
        assert result.status=='OBSERVED' and len(events)==1
        if proof:
            s.event(S,item['id'],'WORK_OBSERVATION',{'task_revision':claim['revision'],'status':'OBSERVED','receipt':'observed:synthetic'})
        if duplicate:
            with s.transaction() as db:
                db.execute("INSERT INTO events(task_id,session_id,kind,payload,created) SELECT task_id,session_id,kind,payload,created FROM events WHERE kind='CALL_CAPABILITY_EVIDENCE'")
        task.finish(claim,'COMPLETED','review complete')
        wm.process_pending(s,project='rio')
    return s,task,events,clock,item,result

def recipe(app, rid, session=S):
    return app.dispatch({'op':'work.recipe','session':session,'receipt_id':rid})

def test_recipe_current_verified_native_path_and_no_dispatch(tmp_path):
    s,t,calls,clock,item,_=seed(tmp_path)
    try:
        app=Application(s,task=t)
        row=s.rows('SELECT * FROM work_memory_v1')[0]
        assert row['outcome']=='VERIFIED'
        raw=s.rows('SELECT * FROM calls');events_before=s.rows('SELECT * FROM events')
        r=recipe(app,row['receipt_id'])
        assert r['authority']=='NONE' and not r['replay_allowed'] and r['external_projection']==[]
        assert r['steps'][0]['args_sha256']==fingerprint(A)
        assert r['steps'][0]['required_permission']['approval_class']=='once'
        assert A['sample'] not in json.dumps(r,ensure_ascii=False)
        assert recipe(app,row['receipt_id'])==r
        assert s.rows('SELECT * FROM calls')==raw and s.rows('SELECT * FROM events')==events_before and len(calls)==1
        local=t.work_local_reply('/work recipe '+row['receipt_id'],{'project':'rio'})
        assert r['recipe_id'] in local and len(calls)==1
    finally:s.close()

@pytest.mark.parametrize('variant',['stale','foreign','late_fail','changed_revision','unresolved','fake_result','valid_shape_tamper','missing_call_proof','duplicate_call_proof','old_terminal','missing_outbox','unverified'])
def test_recipe_refuses_invalid_history(tmp_path,variant):
    s,t,calls,clock,item,_=seed(tmp_path,proof=variant!='unverified',duplicate=variant=='duplicate_call_proof')
    try:
        row=s.rows('SELECT * FROM work_memory_v1')[0];app=Application(s,task=t)
        if variant=='stale':clock[0]+=86400*8
        elif variant=='foreign':
            from core.execution.recipes import lookup
            with wm.WorkJournal.read_from_store(s) as j:
                with pytest.raises(ValueError):lookup(j,t.catalog,project='other',receipt_id=row['receipt_id'],now=clock[0])
            return
        elif variant=='late_fail':
            s.event(S,item['id'],'TEST_RUN',{'task_revision':row['task_revision'],'status':'FAILED','receipt':'test_run:later','passed':1,'failed':1})
        elif variant=='changed_revision':
            t.catalog=Catalog(provider=lambda:{},plugins=plugin_fixture(calls,declaration={**DECL,'artifact_sha256':'3'*64}))
        elif variant=='unresolved':
            with s.transaction() as db:db.execute("UPDATE calls SET state='UNKNOWN'")
        elif variant=='fake_result':
            with s.transaction() as db:db.execute("UPDATE calls SET result='{}'")
        elif variant=='valid_shape_tamper':
            with s.transaction() as db:
                result=json.loads(db.execute("SELECT result FROM calls").fetchone()[0])
                result['evidence']['count']=99
                db.execute("UPDATE calls SET result=?",(json.dumps(result),))
        elif variant=='missing_call_proof':
            with s.transaction() as db:db.execute("DELETE FROM events WHERE kind='CALL_CAPABILITY_EVIDENCE'")
        elif variant=='duplicate_call_proof':
            assert len(s.rows("SELECT * FROM events WHERE kind='CALL_CAPABILITY_EVIDENCE'"))==2
        elif variant=='old_terminal':
            s.event(S,item['id'],'TASK_FINISHED',{'state':'COMPLETED','task_revision':row['task_revision'],'message':'different'})
        elif variant=='missing_outbox':
            with s.transaction() as db:db.execute("UPDATE work_memory_outbox_v1 SET state='PENDING'")
        with pytest.raises(ValueError,match='RECIPE_'):recipe(app,row['receipt_id'])
        assert len(calls)==1
    finally:s.close()

def test_invalid_plugin_result_is_unknown_never_repeated(tmp_path):
    s,t,calls,_,item,result=seed(tmp_path,bad=True)
    try:
        assert result.status=='UNKNOWN' and result.code=='PLUGIN_RESULT_INVALID'
        again=t.runner.call(s.task(item['id']),DECL['name'],A,'recipe_call_01',t.catalog.describe(DECL['name'])['revision'],MockBrowser())
        assert again.status=='UNKNOWN' and len(calls)==1
    finally:s.close()

def test_output_shape_rejects_unserializable_or_invalid_values():
    for result in (ToolResult('MADE_UP','x'),ToolResult('OBSERVED','x',{'n':float('nan')}),
                   ToolResult('OBSERVED','x',[],None),ToolResult('OBSERVED','x',{},'different')):
        assert not valid_output(result,'key')


def test_dialogue_proposal_is_bound_to_exact_offered_revision(tmp_path):
    s=Store(tmp_path/'state',project='rio');calls=[]
    current=[spec('web.search','synthetic search','read',query={'type':'string'})]
    cat=Catalog(provider=lambda:{'web.search':current[0]})
    try:
        def dialogue(session,request,context):
            assert any(x['name']=='web.search' for x in context['native_definitions'])
            current[0]={**current[0],'description':'changed implementation contract'}
            return {'version':1,'kind':'tool_proposal','name':'web.search','arguments':{'query':'fixture'}}
        class NoDispatch:
            def call_tracked(self,*args):calls.append(args);raise AssertionError('stale proposal must not run')
        t=Task(s,catalog=cat,adapters=NoDispatch(),dialogue=dialogue)
        item=t.submit(S,'synthetic informational request')
        t.run(item['id'])
        assert calls==[] and s.calls(item['id'])==[]
        assert s.task(item['id'])['state']!='COMPLETED'
    finally:s.close()

def test_registered_package_version_declared_and_bound():
    from tests.test_execution_adapters import generated
    row=generated()
    row['contract']['version']='1.5.0'
    row['contract']['output_schema']={'type':'object'}
    cat=Catalog(provider=lambda:{},registry_provider=lambda:[row])
    cap=cat.capability('registered.srt_inspect',{'text':'fixture'})
    assert cap['version']=='1.5.0' and cap['backend_output_schema']=={'type':'object'}
    revision=cap['revision']
    row['contract']['version']='1.5.1'
    with pytest.raises(ValueError,match='TOOL_REVISION_CHANGED'):
        cat.capability('registered.srt_inspect',{'text':'fixture'},revision)
