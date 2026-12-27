"""Exact follow-up after work recall, against synthetic HTTP in PC/NAS modes."""
import time
import pytest
from work_preview_fixtures import (clean_router_state, identity,store,SESSION,
  json_server,chat_responder,configure_routing,gate_service,make_core_task,run_request,memory_responder)
import rio_core
import work_memory as wm

@pytest.mark.parametrize('mode',['nas','pc'])
def test_work_current_then_recall_followup_and_fallback(monkeypatch,tmp_path,store,identity,mode):
    state={'down':False,'answer':'WORK-RESULT-SYNTH-091 [scope]'}
    def primary_reply(body,index):
        if state['down']:return 'status',(503,'synthetic retry')
        return chat_responder(state['answer'])(body,index)
    def local_reply(body,index):return chat_responder(state['answer'])(body,index)
    marker='WORK-REQUEST-SYNTH-090'
    with json_server(primary_reply) as (primary,pu), json_server(local_reply) as (local,lu), json_server(memory_responder([])) as (memory,mu):
        monkeypatch.setenv('RIO_MEMORY_ENABLED','0')
        monkeypatch.setenv('RIO_MEMORY_LOCAL_ONLY','1')
        if mode=='nas':
            configure_routing(monkeypatch,tmp_path,pu,lu)
            monkeypatch.setenv('RIO_PRIMARY_COOLDOWN','0.01')
        else:
            monkeypatch.setenv('RIO_MODEL_ROUTING','off')
            monkeypatch.setenv('LLM_BASE_URL',lu+'/v1')
            monkeypatch.setenv('LLM_MODEL','synthetic-pc')
            monkeypatch.setattr(rio_core,'LLM_BASE_URL',lu+'/v1')
            monkeypatch.setattr(rio_core,'LLM_MODEL','synthetic-pc')
            monkeypatch.setattr(rio_core,'LLM_API_KEY','synthetic-pc')
            monkeypatch.setattr(rio_core,'LLM_TIMEOUT',3.)
        with gate_service(monkeypatch):
            t,_=make_core_task(store)
            result=run_request(t,marker+' 회상 경계 수정해줘')
            assert result['state']=='COMPLETED' and 'WORK-RESULT-SYNTH-091' in result['answer'],result
            assert wm.process_pending(store)['processed']==1
            assert run_request(t,'/work recall '+marker)['state']=='COMPLETED'
            p0,l0=len(primary.requests),len(local.requests)
            state['answer']='NORMAL'
            assert run_request(t,'그거 말고 다른 추천을 알려줘')['state']=='COMPLETED'
            for i in range(15):store.append_turn(SESSION,'user',f'평범한 대화 {i}')
            if mode=='nas':state['down']=True
            assert run_request(t,'그거 말고 다른 추천도 알려줘')['state']=='COMPLETED'
            if mode=='nas':
                assert local.requests[l0:]
                state['down']=False;time.sleep(.04)
                assert run_request(t,'그거 말고 세번째 추천도 알려줘')['state']=='COMPLETED'
            requests=primary.requests[p0:]+local.requests[l0:]
            assert requests
            assert all(marker not in r['raw'] and 'WORK-RESULT-SYNTH-091' not in r['raw'] for r in requests)
