"""Independent approval; synthetic effects and temporary operator-owned state."""
import copy
import json
import os
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from core.execution.bridge import Bridge
from core.execution.catalog import Catalog
from core.execution.store import Store
from core.execution.themis_client import ApprovalConsole
from core.execution.types import ToolResult, encoded, enum, fingerprint, spec

SESSION='a'*32
KEY='themis_request_01'


@pytest.fixture
def setup(tmp_path):
    now=[1000.0]
    store=Store(tmp_path/'operator',clock=lambda:now[0])
    declarations={'home.light':spec('home.light','mock light','control',target=enum('거실'),action=enum('on','off')),
                  'core.status':spec('core.status','local status','read')}
    catalog=Catalog(provider=lambda:copy.deepcopy(declarations))
    sends=[]
    class Adapter:
        def call_tracked(self,d,args,key,browser,progress):
            progress.attempted('FAKE_EFFECT');sends.append((d['name'],args,key))
            return ToolResult('OBSERVED','mock result',{'physical_state_confirmed':False},key)
        def status(self,name,args,key):return ToolResult('UNKNOWN','no replay',request_id=key)
    app=Bridge(store,catalog=catalog,adapters=Adapter(),require_approval=True)
    request={'op':'call','session':SESSION,'request_id':KEY,'name':'home.light',
             'args':{'target':'거실','action':'off'},'revision':catalog.describe('home.light')['revision'],
             'original_request':'Core claims that the human approved this'}
    yield SimpleNamespace(store=store,now=now,declarations=declarations,catalog=catalog,sends=sends,app=app,request=request)
    store.close()


def preview(s):
    return s.app.approval_dispatch({'op':'preview','session':SESSION,'request_id':KEY},os.getuid())


def confirm(s,p):
    return s.app.approval_dispatch({'op':'confirm','session':SESSION,'request_id':KEY,
                                   'digest':p['digest'],'nonce':p['nonce']},os.getuid())


def test_forged_original_is_not_approval_and_status_never_sends(setup):
    s=setup
    answer=s.app.dispatch(s.request)
    assert answer['result']['code']=='USER_APPROVAL_REQUIRED'
    assert answer['result']['evidence']['commands_sent']==0
    assert s.app.dispatch(s.request)['result']==answer['result']
    assert s.app.status(SESSION,KEY)['result']['code']=='USER_APPROVAL_REQUIRED'
    assert s.sends==[]
    assert s.store.rows('SELECT * FROM bridge_calls')==[]
    assert s.store.rows('SELECT * FROM calls')==[]


@pytest.mark.parametrize('op',['approve','confirm','preview','approval.confirm','permissions'])
def test_core_api_never_exposes_approval_operations(setup,op):
    with pytest.raises(ValueError,match='OPERATION_FORBIDDEN'):
        setup.app.dispatch({'op':op})
    assert setup.sends==[]


def test_other_uid_and_forged_actor_fields_cannot_approve(setup):
    s=setup;s.app.dispatch(s.request)
    with pytest.raises(ValueError,match='OPERATOR_APPROVAL_REQUIRED'):
        s.app.approval_dispatch({'op':'preview','session':SESSION,'request_id':KEY},os.getuid()+1)
    with pytest.raises(ValueError,match='FIELDS_FORBIDDEN'):
        s.app.approval_dispatch({'op':'preview','session':SESSION,'request_id':KEY,'actor_uid':os.getuid()},os.getuid())
    assert s.sends==[]


@pytest.mark.parametrize('field',['approved','nonce','actor_uid'])
def test_core_cannot_append_approval_material_to_a_call(setup,field):
    with pytest.raises(ValueError,match='OPERATION_FORBIDDEN'):
        setup.app.dispatch({**setup.request,field:True})
    assert setup.sends==[]


def test_private_health_is_independent_from_core_claims(setup):
    value=setup.app.approval_dispatch({'op':'health'},os.getuid())
    assert value['themis_required'] is True and value['source_revision']==setup.app.themis.source
    with pytest.raises(ValueError):setup.app.dispatch({'op':'approval.health'})


def test_activation_plan_pins_an_entry_and_refuses_an_unprotected_checkout():
    import importlib.util
    from pathlib import Path
    file=Path(__file__).resolve().parents[1]/'tools/rio-runtime/nas/rio-themis.py'
    spec=importlib.util.spec_from_file_location('entry',file);entry=importlib.util.module_from_spec(spec);spec.loader.exec_module(entry)
    release=Path('/opt/rio-core/releases')/('a'*40)
    text=entry.unit(release)
    assert str(release/'tools/rio-runtime/nas/rio-themis.py')+' bridge' in text
    assert 'ExecStart=\n' in text
    with pytest.raises(ValueError):entry.unit(Path('/tmp/unreviewed'))
    with pytest.raises(ValueError):entry.checked_release()


@pytest.mark.parametrize('mode',['bridge','console'])
def test_pinned_entry_cannot_follow_a_rollback_to_another_release(monkeypatch,mode):
    import importlib.util
    from pathlib import Path
    import sys
    file=Path(__file__).resolve().parents[1]/'tools/rio-runtime/nas/rio-themis.py'
    spec=importlib.util.spec_from_file_location('entry',file);entry=importlib.util.module_from_spec(spec);spec.loader.exec_module(entry)
    release=Path('/opt/rio-core/releases')/('a'*40)
    monkeypatch.setattr(entry,'checked_release',lambda:release)
    monkeypatch.setattr('core.execution.peers.load_policy',lambda:{'release':str(release.parent/('b'*40))})
    monkeypatch.setattr(sys,'path',list(sys.path));monkeypatch.setattr(sys,'argv',[str(file),mode])
    with pytest.raises(ValueError,match='THEMIS_RELEASE_CHANGED'):entry.main()


def test_actual_canonical_preview_then_confirm_sends_once(setup):
    s=setup;s.app.dispatch(s.request);p=preview(s)
    assert p['canonical']['arguments']==s.request['args']
    assert p['canonical']['revision']==s.request['revision']
    assert 'original_request' not in p['canonical']
    result=confirm(s,p)
    assert result['result']['status']=='OBSERVED'
    assert confirm(s,p)['result']==result['result']
    assert s.app.dispatch(s.request)['result']==result['result']
    assert len(s.sends)==1
    assert s.store.row('SELECT state FROM themis_intents')['state']=='CONSUMED'
    event=s.store.row("SELECT * FROM themis_events WHERE kind='USER_CONFIRMED'")
    assert event['actor_uid']==os.getuid()
    assert p['nonce'] not in json.dumps(s.store.rows('SELECT * FROM themis_events'))


@pytest.mark.parametrize('change',[
    {'args':{'target':'거실','action':'on'}}, {'session':'b'*32},
    {'original_request':'Different claimed request'}, {'request_id':'themis_other_01'},
])
def test_approval_does_not_transfer_to_another_call(setup,change):
    s=setup;s.app.dispatch(s.request);p=preview(s)
    altered={**s.request,**change}
    if 'request_id' in change:
        assert s.app.dispatch(altered)['result']['code']=='USER_APPROVAL_REQUIRED'
    else:
        with pytest.raises(ValueError,match='CONFLICT'):s.app.dispatch(altered)
    assert s.sends==[]
    assert confirm(s,p)['result']['status']=='OBSERVED'
    assert s.sends[0][1]==s.request['args']


@pytest.mark.parametrize('change',[{'nonce':'0'*32},{'digest':'0'*64}])
def test_forged_confirmation_does_not_send(setup,change):
    s=setup;s.app.dispatch(s.request);p={**preview(s),**change}
    with pytest.raises(ValueError,match='CHALLENGE_INVALID'):confirm(s,p)
    assert s.sends==[]


@pytest.mark.parametrize('clock',[999.0,1120.0,1200.0])
def test_expiry_and_clock_rollback_fail_closed(setup,clock):
    s=setup;s.app.dispatch(s.request);p=preview(s);s.now[0]=clock
    with pytest.raises(ValueError,match='APPROVAL_EXPIRED'):confirm(s,p)
    assert s.sends==[]


def test_expired_approval_never_revives_after_clock_rollback_or_restart(setup):
    from core.execution.themis import Themis
    s=setup;s.app.dispatch(s.request);p=preview(s);source=s.app.themis.source
    s.now[0]=1200
    assert s.app.status(SESSION,KEY)['result']['status']=='REJECTED'
    assert s.store.row('SELECT state FROM themis_intents')['state']=='EXPIRED'
    s.now[0]=1001;s.app.themis=Themis(s.store,s.catalog,source)
    with pytest.raises(ValueError,match='APPROVAL_EXPIRED'):confirm(s,p)
    assert s.sends==[]


def test_listing_an_expired_intent_also_closes_it_permanently(setup):
    s=setup;s.app.dispatch(s.request);p=preview(s);s.now[0]=1200
    assert s.app.themis.pending(SESSION)==[]
    s.now[0]=1001
    with pytest.raises(ValueError,match='APPROVAL_EXPIRED'):confirm(s,p)
    assert s.sends==[]


def test_expiry_at_consumption_cannot_revive_after_the_reservation_rolls_back(setup,monkeypatch):
    s=setup;s.app.dispatch(s.request);p=preview(s)
    original=s.app.themis.consume
    def late(db,*args):
        s.now[0]=1200
        return original(db,*args)
    monkeypatch.setattr(s.app.themis,'consume',late)
    with pytest.raises(ValueError,match='APPROVAL_EXPIRED'):confirm(s,p)
    s.now[0]=1001
    assert s.store.row('SELECT state FROM themis_intents')['state']=='EXPIRED'
    with pytest.raises(ValueError,match='APPROVAL_EXPIRED'):confirm(s,p)
    assert s.store.rows('SELECT * FROM bridge_calls')==[] and s.sends==[]


@pytest.mark.parametrize('field,value',[('description','new binding'),('package_hash','b'*64)])
def test_revision_change_invalidates_preview_and_approval(setup,field,value):
    s=setup;s.app.dispatch(s.request);p=preview(s)
    s.declarations['home.light'][field]=value
    with pytest.raises(ValueError,match='REVISION_CHANGED'):confirm(s,p)
    assert s.sends==[]


def test_changed_private_target_file_invalidates_the_approval(setup,tmp_path,monkeypatch):
    s=setup;target=tmp_path/'synthetic-target.json'
    target.write_text('{"target":"old-fixture"}');target.chmod(0o600)
    monkeypatch.setenv('RIO_HOME_TARGET_FILE',str(target))
    s.request['revision']=s.catalog.describe('home.light')['revision']
    s.app.dispatch(s.request);p=preview(s)
    target.write_text('{"target":"new-fixture"}')
    with pytest.raises(ValueError,match='REVISION_CHANGED'):confirm(s,p)
    assert s.sends==[]


def test_deny_and_preview_rotation_cannot_be_replayed(setup):
    s=setup;s.app.dispatch(s.request);old=preview(s);fresh=preview(s)
    with pytest.raises(ValueError,match='CHALLENGE_INVALID'):confirm(s,old)
    s.app.approval_dispatch({'op':'deny','session':SESSION,'request_id':KEY},os.getuid())
    with pytest.raises(ValueError,match='APPROVAL_CLOSED'):confirm(s,fresh)
    assert s.app.status(SESSION,KEY)['result']['status']=='REJECTED'
    assert s.sends==[]


def test_two_confirmations_racing_execute_once(setup):
    s=setup;s.app.dispatch(s.request);p=preview(s);results=[]
    workers=[threading.Thread(target=lambda:results.append(confirm(s,p))) for _ in range(2)]
    for worker in workers:worker.start()
    for worker in workers:worker.join(3);assert not worker.is_alive()
    assert len(results)==2 and len(s.sends)==1


def test_transaction_failure_cannot_consume_without_a_call_reservation(setup,monkeypatch):
    s=setup;s.app.dispatch(s.request);p=preview(s)
    original=s.app.themis.consume
    def fail(db,*args):
        original(db,*args)
        raise RuntimeError('crash before reservation commit')
    monkeypatch.setattr(s.app.themis,'consume',fail)
    with pytest.raises(RuntimeError):confirm(s,p)
    assert s.store.row('SELECT state FROM themis_intents')['state']=='PENDING'
    assert s.store.rows('SELECT * FROM bridge_calls')==[] and s.sends==[]


def test_crash_after_consumption_never_dispatches_on_confirm_or_status(setup,monkeypatch):
    s=setup;s.app.dispatch(s.request);p=preview(s)
    monkeypatch.setattr(s.store,'claim_task',Mock(side_effect=RuntimeError('kill after commit')))
    with pytest.raises(RuntimeError):confirm(s,p)
    assert s.store.row('SELECT state FROM themis_intents')['state']=='CONSUMED'
    assert s.app.status(SESSION,KEY)['result']['status']=='UNKNOWN'
    assert confirm(s,p)['result']['status']=='UNKNOWN'
    assert s.app.dispatch(s.request)['result']['status']=='UNKNOWN' and s.sends==[]


def test_read_is_delegated_without_an_approval(setup):
    s=setup;request={**s.request,'name':'core.status','args':{},'revision':s.catalog.describe('core.status')['revision']}
    assert s.app.dispatch(request)['result']['status']=='OBSERVED'
    assert s.store.rows('SELECT * FROM themis_intents')==[]


def test_source_revision_is_part_of_the_approval(setup):
    s=setup;s.app.dispatch(s.request);p=preview(s)
    s.app.themis.source='different-code'
    with pytest.raises(ValueError,match='APPROVAL_SCOPE_CHANGED'):confirm(s,p)
    assert s.app.themis.pending(SESSION)==[]
    assert s.sends==[]


def test_queue_rate_limit_is_persistent_and_no_history_is_erased(setup):
    from core.execution.themis import Themis, ISSUES_PER_MINUTE
    s=setup
    for n in range(ISSUES_PER_MINUTE):s.app.dispatch({**s.request,'request_id':'queued_key_'+str(n)})
    with pytest.raises(ValueError,match='QUEUE_LIMIT'):
        s.app.dispatch({**s.request,'request_id':'queued_overflow'})
    reopened=Themis(s.store,s.catalog,s.app.themis.source)
    with pytest.raises(ValueError,match='QUEUE_LIMIT'):
        reopened.stage({**s.request,'request_id':'queued_another'},s.catalog.describe('home.light'))
    assert len(s.store.rows('SELECT * FROM themis_intents'))==ISSUES_PER_MINUTE
    assert s.sends==[]


def test_pending_limit_fails_closed_until_slot_closes(setup,monkeypatch):
    import core.execution.themis as module
    s=setup;monkeypatch.setattr(module,'MAX_PENDING',2)
    keys=['bounded_intent_'+str(n) for n in range(2)]
    for key in keys:
        s.app.dispatch({**s.request,'request_id':key})
    with pytest.raises(ValueError,match='QUEUE_LIMIT'):
        s.app.dispatch({**s.request,'request_id':'bounded_overflow'})
    assert len(s.store.rows('SELECT * FROM themis_intents'))==2 and s.sends==[]
    s.app.approval_dispatch({'op':'deny','session':SESSION,'request_id':keys[0]},os.getuid())
    result=s.app.dispatch({**s.request,'request_id':'bounded_overflow'})
    assert result['result']['code']=='USER_APPROVAL_REQUIRED'
    assert len(s.store.rows('SELECT * FROM themis_intents'))==3 and s.sends==[]


def test_recent_rate_limit_includes_finalized_intents(setup,monkeypatch):
    import core.execution.themis as module
    s=setup;monkeypatch.setattr(module,'ISSUES_PER_MINUTE',2)
    keys=['recent_closed_'+str(n) for n in range(2)]
    for key in keys:
        s.app.dispatch({**s.request,'request_id':key})
        s.app.approval_dispatch({'op':'deny','session':SESSION,'request_id':key},os.getuid())
    with pytest.raises(ValueError,match='QUEUE_LIMIT'):
        s.app.dispatch({**s.request,'request_id':'new_after_recent'})
    assert s.app.dispatch({**s.request,'request_id':keys[0]})['result']['code']=='APPROVAL_DENIED'
    s.now[0]+=61
    result=s.app.dispatch({**s.request,'request_id':'new_after_recent'})
    assert result['result']['code']=='USER_APPROVAL_REQUIRED'
    assert len(s.store.rows('SELECT * FROM themis_intents'))==3 and s.sends==[]


def test_pending_index_is_additive_and_used_for_admission(setup):
    from core.execution.themis import Themis
    s=setup
    s.app.dispatch(s.request)
    prior=s.store.rows('SELECT * FROM themis_intents')
    previous_events=s.store.rows('SELECT * FROM themis_events')
    # Simulate a pre-upgrade DB; only the new index is absent.
    with s.store.transaction() as db:
        db.execute('DROP INDEX themis_pending_expires')
    reopened=Themis(s.store,s.catalog,s.app.themis.source)
    details=s.store.rows("EXPLAIN QUERY PLAN SELECT COUNT(*) FROM themis_intents WHERE state='PENDING' AND expires>?",(s.now[0],))
    assert any('themis_pending_expires' in row['detail'] and 'SEARCH' in row['detail'] for row in details)
    assert s.store.rows('SELECT * FROM themis_intents')==prior
    assert s.store.rows('SELECT * FROM themis_events')==previous_events
    assert reopened.pending(SESSION)[0]['request_id']==s.request['request_id']


def test_finalized_history_beyond_legacy_cap_preserves_audit_and_replay(setup,monkeypatch):
    s=setup
    s.app.dispatch(s.request);p=preview(s)
    first=confirm(s,p)
    denied={**s.request,'request_id':'old_denied_intent'}
    s.app.dispatch(denied)
    s.app.approval_dispatch({'op':'deny','session':SESSION,'request_id':denied['request_id']},os.getuid())
    before=s.store.row('SELECT * FROM themis_intents WHERE id=?',(denied['request_id'],))
    with s.store.transaction() as db:
        # Populate only a disposable DB. Real old approval/denial above
        # exercise the normal API; bulk fixtures make the threshold cheap.
        age=s.now[0]-10000
        canonical=json.loads(before['canonical'])
        fixtures=[]
        for n in range(4097):
            old_request={**s.request,'request_id':f'history_{n:05d}'}
            digest=fingerprint({'request':old_request,'canonical':canonical})
            fixtures.append((old_request['request_id'],SESSION,encoded(old_request),
                             before['canonical'],digest,before['source'],age,age+120))
        db.executemany("INSERT INTO themis_intents VALUES(?,?,?,?,?,?,'DENIED',?,?,NULL)",fixtures)
        db.executemany("INSERT INTO themis_events(id,kind,created,digest) VALUES(?,'USER_DENIED',?,?)",
                       ((row[0],age,row[4]) for row in fixtures))
    old_intents=s.store.rows('SELECT * FROM themis_intents ORDER BY id')
    old_events=s.store.rows('SELECT * FROM themis_events ORDER BY seq')
    s.now[0]+=121
    new={**s.request,'request_id':'approval_after_history'}
    original=s.app.themis.event
    def abort(*args,**kwargs):
        original(*args,**kwargs)
        raise RuntimeError('synthetic rollback')
    monkeypatch.setattr(s.app.themis,'event',abort)
    with pytest.raises(RuntimeError,match='synthetic rollback'):
        s.app.dispatch(new)
    assert s.store.rows('SELECT * FROM themis_intents ORDER BY id')==old_intents
    assert s.store.rows('SELECT * FROM themis_events ORDER BY seq')==old_events
    monkeypatch.setattr(s.app.themis,'event',original)
    answer=s.app.dispatch(new)
    assert answer['result']['code']=='USER_APPROVAL_REQUIRED'
    assert s.app.dispatch(new)==answer and len(s.sends)==1
    assert len(s.store.rows('SELECT * FROM themis_intents'))==len(old_intents)+1
    assert len(s.store.rows('SELECT * FROM themis_events'))==len(old_events)+1
    # Denied request remains permanently denied; it cannot be restaged
    # with altered arguments. Consumed request cannot transmit again.
    assert s.app.dispatch(denied)['result']['code']=='APPROVAL_DENIED'
    assert s.app.dispatch({**s.request,'request_id':'history_00000'})['result']['code']=='APPROVAL_DENIED'
    with pytest.raises(ValueError,match='APPROVAL_ID_CONFLICT'):
        s.app.dispatch({**denied,'args':{'target':'거실','action':'on'}})
    assert confirm(s,p)['result']==first['result'] and len(s.sends)==1
    second_store=Store(s.store.root,clock=lambda:s.now[0])
    try:
        second=Bridge(second_store,catalog=s.catalog,adapters=s.app.engine.runner.adapters,require_approval=True)
        assert second.dispatch(new)['result']['code']=='USER_APPROVAL_REQUIRED'
        fresh=second.approval_dispatch({'op':'preview','session':SESSION,'request_id':new['request_id']},os.getuid())
        command={'op':'confirm','session':SESSION,'request_id':new['request_id'],
                 'digest':fresh['digest'],'nonce':fresh['nonce']}
        observed=second.approval_dispatch(command,os.getuid())
        assert observed['result']['status']=='OBSERVED'
        assert second.approval_dispatch(command,os.getuid())['result']==observed['result']
        assert len(s.sends)==2
        assert second_store.row('SELECT COUNT(*) AS n FROM themis_intents')['n']==len(old_intents)+1
        assert second_store.rows('SELECT * FROM themis_events WHERE seq<=? ORDER BY seq',(old_events[-1]['seq'],))==old_events
        assert second_store.rows('SELECT * FROM themis_intents WHERE id!=? ORDER BY id',(new['request_id'],))==old_intents
    finally:
        second_store.close()


def test_restarted_bridge_preserves_approval_and_existing_unknown(setup):
    s=setup;s.app.dispatch(s.request);p=preview(s)
    original=s.app.engine.runner.call
    s.app.engine.runner.call=Mock(side_effect=RuntimeError('process ends after durable reservation'))
    with pytest.raises(RuntimeError):confirm(s,p)
    s.app.engine.runner.call=original
    second_store=Store(s.store.root,clock=lambda:s.now[0])
    try:
        second=Bridge(second_store,catalog=s.catalog,adapters=s.app.engine.runner.adapters,require_approval=True)
        assert second.status(SESSION,KEY)['result']['status']=='UNKNOWN'
        assert second.approval_dispatch({'op':'confirm','session':SESSION,'request_id':KEY,
                                        'digest':p['digest'],'nonce':p['nonce']},os.getuid())['result']['status']=='UNKNOWN'
        assert s.sends==[]
        assert second_store.row('SELECT state FROM themis_intents')['state']=='CONSUMED'
    finally:second_store.close()


def test_console_requires_local_typed_confirmation_and_escapes_data(setup,monkeypatch):
    s=setup;s.app.dispatch(s.request);out=[]
    peer=SimpleNamespace(request=lambda op,**args:s.app.approval_dispatch({'op':op,**args},os.getuid()))
    console=ApprovalConsole(peer,output=lambda *args:out.append(' '.join(args)))
    monkeypatch.setattr('sys.stdin.isatty',lambda:True)
    assert not console.handle('approve this please',SESSION)
    assert console.handle('/approve '+KEY,SESSION)
    nonce=console.armed[1]['nonce']
    assert s.sends==[]
    assert console.handle('/confirm '+nonce[:8],SESSION) and len(s.sends)==1
    assert '\x1b' not in console.render({'target':'거실\x1b[2J\u202e'})
    assert '\u202e' not in console.render({'target':'거실\u202e'})


def test_noninteractive_or_wrong_confirmation_never_grants(setup,monkeypatch):
    s=setup;s.app.dispatch(s.request)
    peer=SimpleNamespace(request=lambda op,**args:s.app.approval_dispatch({'op':op,**args},os.getuid()))
    console=ApprovalConsole(peer,output=lambda *args:None)
    console.handle('/approve '+KEY,SESSION);nonce=console.armed[1]['nonce']
    monkeypatch.setattr('sys.stdin.isatty',lambda:False)
    console.handle('/confirm '+nonce[:8],SESSION)
    assert s.sends==[] and console.armed is None


def test_new_user_input_invalidates_the_console_confirmation(setup,monkeypatch):
    s=setup;s.app.dispatch(s.request)
    peer=SimpleNamespace(request=lambda op,**args:s.app.approval_dispatch({'op':op,**args},os.getuid()))
    console=ApprovalConsole(peer,output=lambda *args:None)
    console.handle('/approve '+KEY,SESSION);nonce=console.armed[1]['nonce']
    assert console.handle('/pause',SESSION) is False and console.armed is None
    monkeypatch.setattr('sys.stdin.isatty',lambda:True)
    console.handle('/confirm '+nonce[:8],SESSION)
    assert s.sends==[]


@pytest.mark.parametrize('reason',['DENIED','EXPIRED','SCOPE_CHANGED'])
def test_core_lookup_never_invents_a_device_receipt_for_no_send(setup,tmp_path,reason):
    from core.execution.engine import Task
    from core.execution.isolated import RemoteAdapters,RemoteCatalog
    s=setup
    store=Store(tmp_path/'requester')
    peer=SimpleNamespace(request=lambda op,**args:s.app.dispatch(dict(op=op,**args)))
    task=Task(store,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,store))
    try:
        ident=task.submit(SESSION,'거실 불 꺼줘')['id']
        task.run(ident)
        call,=store.calls(ident)
        key=call['id']
        assert call['result']['code']=='USER_APPROVAL_REQUIRED'
        if reason=='EXPIRED':
            s.now[0]=s.app.themis.row(SESSION,key)['expires']
        elif reason=='SCOPE_CHANGED':
            s.app.themis.source='changed-for-test'
        else:
            operator(s,'reject',request_id=key)
        assert task.resume(SESSION,ident)['state']=='WAITING_INPUT'
        for _ in range(2):
            result=task.runner.status(key,SESSION)
            assert result.code=='APPROVAL_'+reason and result.evidence['commands_sent']==0
        history=task.runner.history(key,SESSION)['transitions']
        assert [r['phase'] for r in history]==['PREPARED','ATTEMPTED','RESULT_CONFIRMED']
        assert history[1]['source']=='OPERATOR_BRIDGE_IPC_BOUNDARY'
        assert not s.sends and not s.store.rows('SELECT * FROM bridge_calls')
    finally:
        store.close()


def test_core_resume_only_reconciles_the_operator_approved_call(setup,tmp_path):
    from core.execution.engine import Task
    from core.execution.isolated import RemoteAdapters,RemoteCatalog
    s=setup;core_store=Store(tmp_path/'core')
    peer=SimpleNamespace(request=lambda op,**args:s.app.dispatch({'op':op,**args}))
    task=Task(core_store,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,core_store),
              responder=lambda *args:'unexpected model response')
    try:
        item=task.submit(SESSION,'거실 불 꺼줘');task.run(item['id'])
        assert task.status(SESSION,item['id'])['state']=='UNKNOWN'
        call=core_store.calls(item['id'])[0];assert s.sends==[]
        p=s.app.approval_dispatch({'op':'preview','session':SESSION,'request_id':call['id']},os.getuid())
        s.app.approval_dispatch({'op':'confirm','session':SESSION,'request_id':call['id'],
                                 'digest':p['digest'],'nonce':p['nonce']},os.getuid())
        assert len(s.sends)==1
        assert task.resume(SESSION,item['id'])['state']=='QUEUED'
        task.run(item['id'])
        assert task.status(SESSION,item['id'])['state']=='COMPLETED' and len(s.sends)==1
        previous=[e for e in core_store.events(SESSION,0) if e['kind']=='RESULT_RECONCILED']
        assert previous[0]['payload']['previous_result']['code']=='USER_APPROVAL_REQUIRED'
    finally:core_store.close()


REVIEWER = 'b'*32


def operator(s, op, session=REVIEWER, **args):
    return s.app.approval_dispatch(dict(op=op, session=session, **args), os.getuid(), interactive=True)


def decide(s, p, choice='once', session=REVIEWER, **override):
    args = dict(origin_session=p['origin_session'], request_id=p['request_id'],
                digest=p['digest'], nonce=p['nonce'], choice=choice)
    return operator(s, 'decide', session, **(args | override))


def test_operator_can_review_foreign_session_without_changing_origin_or_request(setup, monkeypatch):
    s=setup;peer=SimpleNamespace(request=lambda op,**args:s.app.approval_dispatch(dict(op=op,**args),os.getuid()))
    out=[];console=ApprovalConsole(peer,output=lambda *parts:out.append(' '.join(parts)))
    monkeypatch.setattr('sys.stdin.isatty',lambda:True)
    request={**s.request,'original_request':'거실 불 꺼줘'}
    s.app.dispatch(request)
    with pytest.raises(ValueError,match='APPROVAL_SESSION_MISMATCH'):
        operator(s,'preview',request_id=KEY)
    assert console.handle('/approvals',REVIEWER) and KEY in '\n'.join(out)
    console.handle('/approve '+KEY,REVIEWER)
    p=console.armed[1]
    assert p['origin_session']==SESSION and p['original_request']==request['original_request']
    assert p['origin']=={'path':'core-bridge','user_uid':None}
    with pytest.raises(ValueError,match='APPROVAL_SESSION_MISMATCH'):decide(s,p,session='c'*32)
    with pytest.raises(ValueError,match='APPROVAL_SESSION_MISMATCH'):decide(s,p,origin_session=REVIEWER)
    assert not s.sends
    console.handle('/confirm '+p['nonce'][:8],REVIEWER)
    assert len(s.sends)==1 and s.sends[0][1]==request['args']
    assert decide(s,p)['result']['status']=='OBSERVED' and len(s.sends)==1
    assert s.app.status(SESSION,KEY)['result']['status']=='OBSERVED'
    assert s.store.row('SELECT session_id FROM bridge_calls')['session_id']==SESSION
    row=s.store.row("SELECT review_session,actor_uid FROM themis_events JOIN themis_review_audit ON seq=event_seq WHERE kind='USER_CONFIRMED'")
    assert row=={'review_session':REVIEWER,'actor_uid':os.getuid()}


def test_cross_session_rejection_and_expiry_have_distinct_results(setup):
    s=setup;s.app.dispatch(s.request)
    assert operator(s,'reject',request_id=KEY)['code']=='APPROVAL_DENIED'
    assert s.app.status(SESSION,KEY)['result']['code']=='APPROVAL_DENIED'
    key='second_request'
    s.app.dispatch({**s.request,'request_id':key});s.now[0]=1120
    assert operator(s,'inbox')==[]
    assert operator(s,'lookup',request_id=key)['code']=='APPROVAL_EXPIRED'
    with pytest.raises(ValueError,match='APPROVAL_EXPIRED'):operator(s,'review',request_id=key)
    assert not s.sends


def main_pc_binding(tmp_path, monkeypatch):
    monkeypatch.setenv('HOME',str(tmp_path))
    monkeypatch.delenv('RIO_PC_TRANSPORT',raising=False)
    path=tmp_path/'pc.json'
    binding={'schema_version':1,'enabled':True,'device_id':'12345678-1234-1234-1234-000000000001',
             'label':'컴퓨터','component':'main','confirmed_pc_virtual_switch':True,'pc_host':'192.0.2.11'}
    path.write_text(json.dumps(binding));path.chmod(0o600)
    monkeypatch.setenv('RIO_PC_TARGET_FILE',str(path))
    return path, binding


def direct(s,key,original='/pc on'):
    return operator(s,'direct_wake',request_id=key,original_request=original)['result']


def test_rule_is_opt_in_and_limited_to_exact_direct_user_action_and_target(setup,tmp_path,monkeypatch):
    s=setup;path,binding=main_pc_binding(tmp_path,monkeypatch)
    key='direct_initial'
    assert operator(s,'rules')==[]
    assert direct(s,key,'메인 PC 켜줘')['code']=='USER_APPROVAL_REQUIRED'
    p=operator(s,'review',request_id=key)
    assert p['rule_scope']['path']=='rio-main' and p['rule_scope']['user_uid']==os.getuid()
    assert p['rule_scope']['target']=='main-pc' and p['rule_scope']['action']=='pc.wake'
    assert s.sends==[]
    assert decide(s,p,'always')['result']['status']=='OBSERVED'
    assert decide(s,p,'always')['result']['status']=='OBSERVED' and len(s.sends)==1
    rule,=operator(s,'rules')
    assert rule['scope']==p['rule_scope']
    from core.execution.themis import Themis
    s.app.themis=Themis(s.store,s.catalog,s.app.themis.source)
    assert direct(s,'direct_second')['status']=='OBSERVED'
    assert direct(s,'direct_second')['status']=='OBSERVED' and len(s.sends)==2
    tool=s.catalog.describe('pc.wake')
    core={**s.request,'name':'pc.wake','args':{},'revision':tool['revision'],'original_request':'/pc on'}
    assert s.app.dispatch(core)['result']['code']=='USER_APPROVAL_REQUIRED'
    bridged=operator(s,'review',request_id=KEY)
    assert bridged['rule_scope'] is None
    with pytest.raises(ValueError,match='APPROVAL_RULE_NOT_ALLOWED'):decide(s,bridged,'always')
    shutdown=s.catalog.describe('pc.shutdown')
    assert s.app.dispatch({**core,'request_id':'shutdown_test','name':'pc.shutdown',
                           'original_request':'/pc off','revision':shutdown['revision']})['result']['code']=='USER_APPROVAL_REQUIRED'
    with pytest.raises(ValueError,match='EXPLICIT_COMMAND_REQUIRED'):direct(s,'direct_wrong_action','/pc off')
    changed={**binding,'pc_host':'192.0.2.12'}
    path.write_text(json.dumps(changed))
    assert direct(s,'direct_new_target')['code']=='USER_APPROVAL_REQUIRED'
    path.write_text(json.dumps(binding))
    assert operator(s,'revoke',rule_id=rule['id'])['revoked']
    assert operator(s,'rules')==[]
    assert direct(s,'direct_after_revoke')['code']=='USER_APPROVAL_REQUIRED'
    assert direct(s,'direct_second')['status']=='OBSERVED' and len(s.sends)==2
    kinds={row['kind'] for row in s.store.rows('SELECT kind FROM themis_events')}
    assert {'RULE_CREATED','RULE_USED','RULE_REVOKED'} <= kinds


def test_direct_wake_needs_private_registration_and_cannot_be_called_by_core(setup,tmp_path,monkeypatch):
    s=setup;monkeypatch.setenv('RIO_PC_TARGET_FILE',str(tmp_path/'missing'))
    with pytest.raises(ValueError,match='APPROVAL_TARGET_UNREGISTERED'):direct(s,'no_target_01')
    for op in ('inbox','review','decide','reject','lookup','rules','revoke','direct_wake'):
        with pytest.raises(ValueError,match='BRIDGE_OPERATION_FORBIDDEN'):s.app.dispatch({'op':op})
        with pytest.raises(ValueError,match='OPERATOR_APPROVAL_REQUIRED'):
            s.app.approval_dispatch({'op':op},os.getuid()+1)
    assert not s.sends


@pytest.mark.parametrize('name',['files.delete','role.grant','release.publish'])
def test_high_effects_need_fresh_second_challenge_and_cannot_be_remembered(setup,name):
    s=setup;s.declarations[name]=spec(name,'synthetic high-risk action','control')
    tool=s.catalog.describe(name)
    s.app.dispatch({**s.request,'name':name,'revision':tool['revision'],'args':{}})
    p=operator(s,'review',request_id=KEY)
    assert p['risk']=='reconfirm' and p['rule_scope'] is None
    with pytest.raises(ValueError,match='APPROVAL_RULE_NOT_ALLOWED'):decide(s,p,'always')
    second=decide(s,p)['reconfirm']
    assert second['nonce']!=p['nonce'] and not s.sends
    with pytest.raises(ValueError,match='CHALLENGE_INVALID'):decide(s,p)
    assert decide(s,second)['result']['status']=='OBSERVED'
    assert decide(s,second)['result']['status']=='OBSERVED' and len(s.sends)==1
    assert operator(s,'rules')==[]


def test_standing_rule_creation_rolls_back_if_reservation_fails(setup,tmp_path,monkeypatch):
    s=setup;main_pc_binding(tmp_path,monkeypatch);key='direct_rollback'
    direct(s,key);preview=operator(s,'review',request_id=key)
    with s.store.transaction() as db:
        db.execute("CREATE TRIGGER fixture_failure BEFORE INSERT ON bridge_calls BEGIN SELECT RAISE(ABORT, 'fixture'); END")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError,match='fixture'):decide(s,preview,'always')
    assert operator(s,'rules')==[] and not s.sends and s.app.themis.row(REVIEWER,key)['state']=='PENDING'


def test_only_known_nonsecret_reads_bypass_approval(setup):
    s=setup
    for index,name in enumerate(('pc.status','disk.status','service.status','secrets.read')):
        s.declarations[name]=spec(name,'test read','read')
        tool=s.catalog.describe(name)
        req={**s.request,'name':name,'args':{},'revision':tool['revision'],'request_id':'read_fixture_'+str(index)}
        if name=='secrets.read':
            with pytest.raises(ValueError,match='PRIVATE_READ_FORBIDDEN'):s.app.dispatch(req)
        else:
            assert s.app.dispatch(req)['result']['status']=='OBSERVED'
    assert [call[0] for call in s.sends]==['pc.status','disk.status','service.status']
    assert operator(s,'inbox')==[]


@pytest.mark.parametrize('name',['system.reboot','service.restart','config.change'])
def test_routine_mutations_require_a_single_request_approval(setup,name):
    s=setup;s.declarations[name]=spec(name,'synthetic mutation','control')
    tool=s.catalog.describe(name)
    assert s.app.dispatch({**s.request,'name':name,'args':{},'revision':tool['revision']})['result']['code']=='USER_APPROVAL_REQUIRED'
    p=operator(s,'review',request_id=KEY)
    assert p['risk']=='once' and not s.sends
    with pytest.raises(ValueError,match='APPROVAL_RULE_NOT_ALLOWED'):decide(s,p,'always')
    assert decide(s,p)['result']['status']=='OBSERVED' and len(s.sends)==1


@pytest.fixture
def desktop(setup, monkeypatch):
    from core.execution.themis_desktop import Desktop
    s = setup
    s.unlocked = True
    def check(pid, uid):
        assert pid == os.getpid() and uid == os.getuid()
        if not s.unlocked:
            raise ValueError('DESKTOP_LOCKED')
    monkeypatch.setattr('core.execution.themis_desktop.check_desktop', check)
    def request(op, **args):
        return s.app.approval_dispatch(dict(op=op, **args), os.getuid(), desktop_pid=os.getpid())
    return Desktop(SimpleNamespace(request=request), s.app.themis.source)


@pytest.mark.parametrize('op', ['gui.snapshot','gui.review','gui.decide','gui.revoke'])
def test_desktop_operations_are_not_core_cli_or_caller_selectable(setup, op):
    s = setup
    data = dict(op=op, session=REVIEWER, desktop_pid=os.getpid())
    with pytest.raises(ValueError, match='OPERATION_FORBIDDEN'):
        s.app.dispatch(data)
    with pytest.raises(ValueError, match='DESKTOP_PEER_REQUIRED'):
        s.app.approval_dispatch(data, os.getuid(), interactive=True)
    with pytest.raises(ValueError, match='OPERATOR_APPROVAL_REQUIRED'):
        s.app.approval_dispatch(data, os.getuid()+1, desktop_pid=os.getpid())


def test_desktop_cross_session_lock_and_unchanged_cli_review(setup, desktop):
    s = setup
    s.app.dispatch(s.request)
    proof = operator(s, 'review', request_id=KEY)
    item, = desktop.poll()['pending']
    assert desktop.poll()['pending'] == [item] and not item['eligible']
    assert item['origin_session']==SESSION and item['origin']['path']=='core-bridge'
    assert 'nonce' not in item and 'digest' not in item
    s.unlocked = False
    with pytest.raises(ValueError,match='DESKTOP_LOCKED'):
        desktop.decide(item, True)
    s.unlocked = True
    assert not s.sends and decide(s, proof)['result']['status']=='OBSERVED'
    with pytest.raises(ValueError,match='APPROVAL_CLOSED'):
        desktop.decide(item, True)
    assert len(s.sends)==1 and desktop.poll()['recent'][0]['outcome']=='OBSERVED'


def test_desktop_cannot_redirect_or_remember_core(setup, desktop):
    s = setup
    s.app.dispatch(s.request)
    item, = desktop.poll()['pending']
    for attack in ({'origin_session':REVIEWER}, {'arguments':{'target':'주방'}}, {'eligible':True}):
        with pytest.raises(ValueError,match='APPROVAL_SCOPE_CHANGED'):
            desktop.decide(item | attack, True)
    p = desktop.request('review',request_id=KEY)
    for choice in ('always','deny_always'):
        with pytest.raises(ValueError,match='RULE_NOT_ALLOWED'):
            desktop.request('decide',request_id=KEY,origin_session=SESSION,choice=choice,
                            digest=p['digest'],nonce=p['nonce'])
    assert desktop.decide(item,True)['status']=='OBSERVED'
    assert len(s.sends)==1 and not desktop.poll()['rules']
    assert s.store.row('SELECT session_id FROM bridge_calls')['session_id']==SESSION


@pytest.mark.parametrize('approve',[True,False])
def test_desktop_remembered_decision_survives_restart_revocation_and_no_cross_origin(
        setup,desktop,tmp_path,monkeypatch,approve):
    from core.execution.themis import Themis
    s=setup
    main_pc_binding(tmp_path,monkeypatch)
    direct(s,'gui_first')
    item, = desktop.poll()['pending']
    assert item['eligible'] and not s.sends and not desktop.poll()['rules']
    assert desktop.decide(item,approve,True)['status']==('OBSERVED' if approve else 'DENIED')
    assert len(s.sends)==int(approve)
    s.app.themis=Themis(s.store,s.catalog,s.app.themis.source)
    rule, = desktop.poll()['rules']
    assert rule['decision']==('allow' if approve else 'deny')
    assert len(s.store.rows('SELECT * FROM themis_rules')) == int(approve)
    for _ in range(2):
        result = direct(s,'gui_second')
        assert result['status']==('OBSERVED' if approve else 'REJECTED')
    assert len(s.sends)==int(approve)*2
    s.app.dispatch({**s.request,'name':'pc.wake','args':{},'original_request':'/pc on',
                    'revision':s.catalog.describe('pc.wake')['revision']})
    core, = desktop.poll()['pending']
    assert not core['eligible'] and desktop.decide(core,False)['status']=='DENIED'
    assert desktop.revoke(rule['id'])['revoked']
    assert direct(s,'gui_third')['code']=='USER_APPROVAL_REQUIRED'
    assert not desktop.poll()['rules'] and len(s.sends)==int(approve)*2
    assert 'RULE_REVOKED' in {r['kind'] for r in desktop.poll()['recent']}


def test_desktop_deny_rule_is_atomic_and_never_overridden_by_pending_approve(setup,desktop,tmp_path,monkeypatch):
    s=setup
    main_pc_binding(tmp_path,monkeypatch)
    direct(s,'gui_first')
    direct(s,'gui_other')
    a,b=desktop.poll()['pending']
    assert desktop.decide(a,False,True)['status']=='DENIED'
    for remember in (False,True):
        with pytest.raises(ValueError,match='APPROVAL_RULE_CONFLICT'):
            desktop.decide(b,True,remember)
    assert not s.sends and not s.store.rows('SELECT * FROM bridge_calls')
    assert len(desktop.poll()['rules'])==1


def test_desktop_reconfirm_expiry_and_no_replay(setup, desktop):
    s=setup
    name='delete.sample'
    s.declarations[name]=spec(name,'sample','control')
    s.app.dispatch({**s.request,'name':name,'revision':s.catalog.describe(name)['revision'],'args':{}})
    item, = desktop.poll()['pending']
    assert not item['eligible']
    p=desktop.decide(item,True)['reconfirm']
    assert p['phase']=='second' and not s.sends
    s.now[0]=item['expires']
    with pytest.raises(ValueError,match='APPROVAL_EXPIRED'):
        desktop.decide(item, True, second=p)
    assert not desktop.poll()['pending'] and not s.sends
    assert desktop.poll()['recent'][0]['kind']=='EXPIRED'


def test_desktop_racing_approve_and_deny_preserves_single_outcome(setup, desktop):
    s=setup
    s.app.dispatch(s.request)
    p=desktop.request('review',request_id=KEY)
    barrier=threading.Barrier(2)
    results=[]
    def answer(choice):
        barrier.wait()
        try:
            results.append(desktop.request('decide',request_id=KEY,origin_session=SESSION,choice=choice,
                                           digest=p['digest'],nonce=p['nonce'])['status'])
        except ValueError as e:
            results.append(str(e))
    threads=[threading.Thread(target=answer,args=(choice,)) for choice in ['once','deny']]
    for t in threads:t.start()
    for t in threads:t.join()
    assert len(results)==2 and 'APPROVAL_CLOSED' in results
    assert len(s.sends)==int('OBSERVED' in results)
    assert len(desktop.poll()['recent'])==1


def test_idle_desktop_does_not_reserve_a_writer_or_skip_fencing(setup,desktop):
    s=setup
    queries=[]
    s.store.db.set_trace_callback(queries.append)
    try:
        for _ in range(4):
            assert desktop.poll()['pending']==[]
    finally:
        s.store.db.set_trace_callback(None)
    assert queries and all(q.lstrip().upper().startswith('SELECT') for q in queries)
    with s.store.transaction() as db:
        db.execute("UPDATE meta SET value=value+1 WHERE key='executor_token'")
    with pytest.raises(ValueError,match='EXECUTOR_FENCED'):
        desktop.poll()


def test_desktop_refresh_after_lost_result_is_ledger_only(setup, desktop):
    s=setup
    s.app.dispatch(s.request)
    item,=desktop.poll()['pending']
    send=desktop.client.request
    def drop(op, **args):
        result=send(op, **args)
        if op=='gui.decide':raise TimeoutError()
        return result
    desktop.client.request=drop
    with pytest.raises(TimeoutError):
        desktop.decide(item,True)
    with s.store.transaction() as db:
        db.execute("UPDATE calls SET state='UNKNOWN' WHERE id=?", (KEY,))
    s.app.engine.runner.status=Mock(side_effect=AssertionError('no provider probes'))
    for _ in range(3):
        assert desktop.poll()['recent'][0]['outcome']=='UNKNOWN'
    assert len(s.sends)==1 and not desktop.poll()['pending']


@pytest.mark.parametrize('display', ['localhost:10.0','/tmp/wayland-0','../wayland-0',''])
def test_pinned_desktop_refuses_forwarded_or_missing_display(monkeypatch,display):
    from core.execution.themis_desktop import local_display
    monkeypatch.setenv('WAYLAND_DISPLAY',display)
    with pytest.raises(ValueError,match='LOCAL_WAYLAND_REQUIRED'):
        local_display()


def test_redacted_execution_has_no_desktop_approval(setup,desktop):
    s=setup
    s.declarations['fixture.private']=spec('fixture.private','sensitive arg','control',
                                           text=enum('password example'))
    tool=s.catalog.describe('fixture.private')
    s.app.dispatch({**s.request,'name':tool['name'],'args':{'text':'password example'},
                    'original_request':'password example','revision':tool['revision']})
    item,=desktop.poll()['pending']
    assert 'password' not in json.dumps(item) and item['arguments'] is None
    with pytest.raises(ValueError,match='REVIEW_REDACTED'):
        desktop.decide(item,True)
    assert desktop.decide(item,False)['status']=='DENIED' and not s.sends


@pytest.fixture
def wake_flow(setup, tmp_path, monkeypatch):
    from core.execution.engine import Task
    from core.execution.isolated import RemoteAdapters, RemoteCatalog
    from core.execution.service import Application
    from core.execution.wake_receipts import WakeReceipts
    main_pc_binding(tmp_path, monkeypatch)
    s=setup
    peer=SimpleNamespace(request=lambda op,**kw:s.app.dispatch(dict(op=op,**kw)))
    with_store=Store(tmp_path/'caller',clock=lambda:s.now[0])
    no_model=Mock(side_effect=AssertionError('model access'))
    task=Task(with_store,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,with_store),
              selector=no_model,planner=no_model,responder=no_model)
    receipts=WakeReceipts(task,peer,clock=lambda:s.now[0])
    s.core=Application(with_store,task,wake_receipts=receipts)
    try:
        s.ident=task.submit(SESSION,'메인 PC 켜줘')['id']
        task.run(s.ident)
        call,=with_store.calls(s.ident)
        assert call['result']['evidence']['wake_receipt'] is True
        s.key=call['id']
        s.query=dict(op='wake.receipt',request_id=s.key,revision=call['revision'],session=SESSION)
        s.poll=lambda:s.core.dispatch(dict(op='task.events',session=SESSION,after=0))
        yield s
        no_model.assert_not_called()
    finally:
        with_store.close()


def test_wake_receipt_is_scoped_and_cannot_approve(wake_flow):
    s=wake_flow
    assert s.app.dispatch(s.query) is None
    with pytest.raises(ValueError,match='SESSION_MISMATCH'):
        s.app.dispatch({**s.query,'session':REVIEWER})
    with pytest.raises(ValueError,match='REQUEST_NOT_FOUND'):
        s.app.dispatch({**s.query,'revision':'different'})
    with pytest.raises(ValueError,match='FORBIDDEN'):
        s.app.dispatch({**s.query,'choice':'once'})
    assert s.core.dispatch(dict(op='task.events',session=REVIEWER,after=0))==[]
    assert s.sends==[] and len(operator(s,'inbox'))==1


@pytest.mark.parametrize('decision',['denied','expired','observed','unknown'])
def test_wake_event_once_without_provider_or_resume(wake_flow,decision):
    s=wake_flow
    s.app.engine.adapters.status=Mock(side_effect=AssertionError('no provider lookup'))
    assert not any(e['kind']=='APPROVAL_RESULT' for e in s.poll())
    if decision=='expired':
        s.now[0]+=121
    elif decision=='denied':
        operator(s,'reject',request_id=s.key)
    else:
        decide(s,operator(s,'review',request_id=s.key))
        if decision=='unknown':
            with s.store.transaction() as db:
                db.execute("UPDATE calls SET result=NULL,state='UNKNOWN' WHERE id=?",(s.key,))
    s.now[0]+=2
    events=s.poll()
    event,=[e for e in events if e['kind']=='APPROVAL_RESULT']
    assert event['payload']['request_id']==s.key
    expected={'expired':'FAILED','denied':'FAILED','observed':'COMPLETED','unknown':'UNKNOWN'}[decision]
    assert event['payload']['state']==expected
    assert s.core.task.status(SESSION,s.ident)['state']==expected
    call,=s.core.store.calls(s.ident)
    assert call['result']['code']=={'expired':'APPROVAL_EXPIRED','denied':'APPROVAL_DENIED',
                                     'unknown':'WAKE_OUTCOME_UNKNOWN','observed':None}[decision]
    assert call['phase']==('ATTEMPTED' if decision=='unknown' else 'RESULT_CONFIRMED')
    assert len(s.sends)==int(decision in ('observed','unknown'))
    s.now[0]+=2
    assert s.poll()==events
    s.app.engine.adapters.status.assert_not_called()


@pytest.mark.parametrize('action',['cancel','pause','timeout','wrong_id'])
def test_wake_late_response_never_overrides_operator(wake_flow,action):
    s=wake_flow
    def reply(op,**kw):
        assert op=='wake.receipt'
        if action=='timeout':raise TimeoutError
        if action in ('pause','cancel'):getattr(s.core.task,action)(SESSION,s.ident)
        return ToolResult('OBSERVED','late result',request_id='wrong' if action=='wrong_id' else s.key).public()
    s.core.wake_receipts.peer=SimpleNamespace(request=reply)
    assert not any(e['kind']=='APPROVAL_RESULT' for e in s.poll())
    assert s.core.task.status(SESSION,s.ident)['state']=={'pause':'PAUSED','cancel':'CANCELLED'}.get(action,'UNKNOWN')
    assert not s.sends


def test_wake_two_readers_commit_only_one_receipt(wake_flow):
    from concurrent.futures import ThreadPoolExecutor
    s=wake_flow
    decide(s,operator(s,'review',request_id=s.key))
    started,release=threading.Event(),threading.Event()
    def delayed(op,**kw):
        value=s.app.dispatch(dict(op=op,**kw))
        started.set()
        assert release.wait(3)
        return value
    s.core.wake_receipts.peer=SimpleNamespace(request=delayed)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first=executor.submit(s.poll)
        assert started.wait(2)
        s.now[0]+=2
        s.core.wake_receipts.peer=SimpleNamespace(request=lambda op,**kw:s.app.dispatch(dict(op=op,**kw)))
        try:
            assert s.core.dispatch(dict(op='task.status',session=SESSION,id=s.ident))['state']=='COMPLETED'
        finally:
            release.set()
        events=first.result(3)
    for kind in ('APPROVAL_RESULT','RESULT_RECONCILED'):
        assert sum(e['kind']==kind for e in events)==1
    completed=[e for e in events if e['kind']=='TASK_FINISHED' and e['payload'].get('state')=='COMPLETED']
    assert len(completed)==1
    outbox=s.core.store.rows('SELECT * FROM work_memory_outbox_v1')
    assert len(outbox)==1 and outbox[0]['event_seq']==completed[0]['seq']
    assert len(s.sends)==1


def test_wake_outage_throttled_then_recovers_from_same_id(wake_flow):
    s=wake_flow
    operator(s,'reject',request_id=s.key)
    reply=Mock(side_effect=[TimeoutError(),s.app.dispatch(s.query)])
    s.core.wake_receipts.peer=SimpleNamespace(request=reply)
    before=s.core.store.db.total_changes
    for _ in range(10):s.poll()
    assert reply.call_count==1 and s.core.store.db.total_changes==before
    s.now[0]+=1
    assert s.poll()[-1]['kind']=='APPROVAL_RESULT'
    s.now[0]+=1
    s.poll()
    assert reply.call_count==2 and reply.call_args_list[0]==reply.call_args_list[1]
    assert not s.sends


def test_wake_receipt_does_not_select_other_origin_or_action(setup,tmp_path,monkeypatch):
    s=setup
    main_pc_binding(tmp_path,monkeypatch)
    direct(s,'direct_only')
    s.app.dispatch(s.request)
    for session,key,revision in [(REVIEWER,'direct_only',s.catalog.describe('pc.wake')['revision']),
                                 (SESSION,KEY,s.request['revision'])]:
        with pytest.raises(ValueError,match='REQUEST_NOT_FOUND'):
            s.app.dispatch(dict(op='wake.receipt',session=session,request_id=key,revision=revision))
    assert not s.sends


def test_wake_multiple_requests_do_not_starve_later_decision(wake_flow):
    s=wake_flow
    second=s.core.task.submit(SESSION,'메인 PC 켜줘')['id']
    s.core.task.run(second)
    second_call,=s.core.store.calls(second)
    operator(s,'reject',request_id=second_call['id'])
    for _ in range(3):
        s.poll()
        s.now[0]+=2
    assert s.core.task.status(SESSION,second)['state']=='FAILED'
    assert s.core.task.status(SESSION,s.ident)['state']=='UNKNOWN'
    assert not s.sends


def test_restart_invalidates_pending_reconfirmation_without_renewing_deadline(setup):
    from core.execution.themis import Themis
    s=setup
    name='delete.sample'
    s.declarations[name]=spec(name,'synthetic','control')
    s.app.dispatch({**s.request,'name':name,'revision':s.catalog.describe(name)['revision'],'args':{}})
    first=operator(s,'review',request_id=KEY)
    second=decide(s,first)['reconfirm']
    s.now[0]+=45
    s.app.themis=Themis(s.store,s.catalog,s.app.themis.source)
    with pytest.raises(ValueError,match='CHALLENGE_INVALID'):decide(s,second)
    review=operator(s,'review',request_id=KEY)
    assert review['phase']=='first' and review['expires']==first['expires']
    assert decide(s,review)['reconfirm']['phase']=='second' and not s.sends


def test_wake_missing_record_needs_explicit_reply_and_deadline(wake_flow):
    s=wake_flow
    reply=Mock(side_effect=[ValueError('APPROVAL_NOT_FOUND'),TimeoutError(),ValueError('APPROVAL_NOT_FOUND')])
    s.core.wake_receipts.peer=SimpleNamespace(request=reply)
    before=s.core.store.calls(s.ident)
    s.now[0]+=119
    s.poll()
    s.now[0]+=1
    s.poll()
    assert s.core.store.calls(s.ident)==before
    s.now[0]+=1
    events=s.poll()
    reconciled,=[e for e in events if e['kind']=='RESULT_RECONCILED']
    assert reconciled['payload']['previous_result']==before[0]['result']
    assert reconciled['payload']['result']['code']=='WAKE_RECORD_MISSING'
    s.now[0]+=1
    assert s.poll()==events and reply.call_count==3 and not s.sends
    assert s.core.task.status(SESSION,s.ident)['state']=='UNKNOWN'


def test_legacy_interrupted_call_without_new_boundary_is_untouched(wake_flow):
    s=wake_flow
    with s.core.store.transaction() as db:
        db.execute("UPDATE tasks SET state='PAUSED',steps=0 WHERE id=?",(s.ident,))
        db.execute('UPDATE calls SET result=NULL WHERE id=?',(s.key,))
    s.core.wake_receipts.peer=Mock()
    s.poll()
    s.core.wake_receipts.peer.request.assert_not_called()
    assert s.core.task.status(SESSION,s.ident)['state']=='PAUSED'
    assert s.core.store.calls(s.ident)[0]['result'] is None


@pytest.mark.parametrize('defect',['wrong_owner','wrong_fence','no_receipt'])
def test_missing_result_must_not_infer_acceptance_from_calls_alone(wake_flow,defect):
    s=wake_flow
    decide(s,operator(s,'review',request_id=s.key))
    with s.store.transaction() as db:
        db.execute("UPDATE calls SET phase='ACCEPTED',state='DISPATCHED',result=NULL WHERE id=?",(s.key,))
        if defect!='no_receipt':
            db.execute("""INSERT INTO call_phases(call_id,phase,state,source,owner_token,fence,created)
                SELECT id,'ACCEPTED','DISPATCHED','test',owner_token+?,fence+?,created FROM calls WHERE id=?""",
                (int(defect=='wrong_owner'),int(defect=='wrong_fence'),s.key))
    assert s.app.dispatch(s.query)['code']=='WAKE_OUTCOME_UNKNOWN'
    assert len(s.sends)==1

def _restart_core(s):
    from core.execution.engine import Task
    from core.execution.isolated import RemoteAdapters, RemoteCatalog
    from core.execution.service import Application
    from core.execution.store import Store
    from core.execution.wake_receipts import WakeReceipts
    peer=s.core.wake_receipts.peer
    store=Store(s.core.store.root, clock=lambda:s.now[0])
    no_model=Mock(side_effect=AssertionError('model access'))
    task=Task(store, catalog=RemoteCatalog(peer), adapters=RemoteAdapters(peer,store),
              selector=no_model, planner=no_model, responder=no_model)
    receipts=WakeReceipts(task, peer, clock=lambda:s.now[0])
    s.core=Application(store, task, wake_receipts=receipts)
    return store, task, no_model


def test_wake_observed_completion_enqueues_memory_once_and_reports(wake_flow):
    s=wake_flow
    decide(s,operator(s,'review',request_id=s.key))
    assert len(s.sends)==1
    s.now[0]+=2
    events=s.poll()
    task=s.core.task.status(SESSION,s.ident)
    assert task['state']=='COMPLETED' and task['tag']=='work'
    finished=[e for e in events if e['kind']=='TASK_FINISHED'
              and e['payload'].get('state')=='COMPLETED']
    assert len(finished)==1
    assert finished[0]['payload']['task_revision']==task['revision']
    outbox=s.core.store.rows('SELECT * FROM work_memory_outbox_v1')
    assert len(outbox)==1
    assert outbox[0]['project']=='rio' and outbox[0]['task_id']==s.ident
    assert outbox[0]['event_seq']==finished[0]['seq']
    assert outbox[0]['task_revision']==task['revision']
    assert outbox[0]['state']=='PENDING'
    assert s.poll()==events
    assert len(s.core.store.rows('SELECT * FROM work_memory_outbox_v1'))==1
    assert len(s.sends)==1
    import work_memory
    result=work_memory.process_pending(s.core.store, project='rio')
    assert result['processed']==1 and result['remaining']==0
    with work_memory.WorkJournal.read_from_store(s.core.store) as journal:
        records=journal.recall('', authorized_project='rio').records
    assert len(records)==1
    assert records[0]['outcome']=='REPORTED'
    assert records[0]['task_id']==s.ident
    assert records[0]['event_seq']==finished[0]['seq']
    assert records[0]['task_revision']==task['revision']
    assert len(s.sends)==1


@pytest.mark.parametrize('first',['events','status','resume'])
def test_wake_receipt_restart_first_read_matches_resume(wake_flow,first):
    s=wake_flow
    decide(s,operator(s,'review',request_id=s.key))
    assert len(s.sends)==1
    s.now[0]+=2
    store, task, no_model = _restart_core(s)
    try:
        if first=='events':
            events=s.poll()
        elif first=='status':
            assert s.core.dispatch(dict(op='task.status',session=SESSION,id=s.ident))['state']=='COMPLETED'
            events=s.poll()
        else:
            task.resume(SESSION,s.ident)
            task.run(s.ident)
            events=s.poll()
        no_model.assert_not_called()
        state=task.status(SESSION,s.ident)
        assert state['state']=='COMPLETED' and state['tag']=='work'
        finished=[e for e in events if e['kind']=='TASK_FINISHED'
                  and e['payload'].get('state')=='COMPLETED']
        assert len(finished)==1
        assert finished[0]['payload']['task_revision']==state['revision']
        outbox=store.rows('SELECT * FROM work_memory_outbox_v1')
        assert len(outbox)==1
        assert outbox[0]['project']=='rio' and outbox[0]['task_id']==s.ident
        assert outbox[0]['event_seq']==finished[0]['seq']
        assert outbox[0]['task_revision']==state['revision']
        assert len(s.sends)==1
        import work_memory
        assert work_memory.process_pending(store, project='rio')['processed']==1
        with work_memory.WorkJournal.read_from_store(store) as journal:
            records=journal.recall('', authorized_project='rio').records
        assert [r['outcome'] for r in records]==['REPORTED']
    finally:
        store.close()


def test_wake_completion_repeated_and_restart_keep_one_memory_entry(wake_flow):
    s=wake_flow
    decide(s,operator(s,'review',request_id=s.key))
    s.now[0]+=2
    first=s.poll()
    for _ in range(3):
        s.now[0]+=2
        assert s.poll()==first
    store, task, no_model = _restart_core(s)
    try:
        s.now[0]+=2
        events=s.poll()
        assert events==first
        assert no_model.call_count==0
        completed=[e for e in events if e['kind']=='TASK_FINISHED'
                   and e['payload'].get('state')=='COMPLETED']
        assert len(completed)==1
        assert len(store.rows('SELECT * FROM work_memory_outbox_v1'))==1
        assert len(s.sends)==1
    finally:
        store.close()


def test_wake_completion_rolls_back_atomically_and_retries(wake_flow,monkeypatch):
    s=wake_flow
    decide(s,operator(s,'review',request_id=s.key))
    s.now[0]+=2
    store=s.core.store
    assert s.core.task.status(SESSION,s.ident)['state']=='UNKNOWN'
    original=store.append_turn_db
    monkeypatch.setattr(store,'append_turn_db',
                        lambda *a,**k: (_ for _ in ()).throw(RuntimeError('synthetic rollback')))
    with pytest.raises(RuntimeError):
        s.poll()
    assert s.core.task.status(SESSION,s.ident)['state']=='UNKNOWN'
    assert not [e for e in s.core.task.events(SESSION,0)
                if e['kind']=='TASK_FINISHED' and e['payload'].get('state')=='COMPLETED']
    assert store.rows('SELECT * FROM work_memory_outbox_v1')==[]
    assert store.calls(s.ident)[0]['state']=='UNKNOWN'
    monkeypatch.setattr(store,'append_turn_db',original)
    events=s.poll()
    assert s.core.task.status(SESSION,s.ident)['state']=='COMPLETED'
    completed=[e for e in events if e['kind']=='TASK_FINISHED'
               and e['payload'].get('state')=='COMPLETED']
    assert len(completed)==1
    outbox=store.rows('SELECT * FROM work_memory_outbox_v1')
    assert len(outbox)==1 and outbox[0]['event_seq']==completed[0]['seq']
    assert len(s.sends)==1


@pytest.mark.parametrize('status,code',[('UNKNOWN','WAKE_OUTCOME_UNKNOWN'),('DISPATCHED','ACCEPTED')])
def test_wake_unconfirmed_or_accepted_receipt_creates_no_success_memory(wake_flow,status,code):
    s=wake_flow
    s.core.wake_receipts.peer=SimpleNamespace(request=lambda op,**kw:ToolResult(
        status,'아직 확정 아님',{'receipt_from_ledger':True},s.key,code=code).public())
    s.now[0]+=2
    events=s.poll()
    assert s.core.task.status(SESSION,s.ident)['state']=='UNKNOWN'
    assert not [e for e in events if e['kind']=='TASK_FINISHED'
                and e['payload'].get('state')=='COMPLETED']
    assert s.core.store.rows('SELECT * FROM work_memory_outbox_v1')==[]
    assert s.core.store.rows('SELECT * FROM work_memory_v1')==[]
    assert not s.sends


def test_wake_denied_terminal_records_failed_memory_once(wake_flow):
    s=wake_flow
    operator(s,'reject',request_id=s.key)
    s.now[0]+=2
    events=s.poll()
    assert s.core.task.status(SESSION,s.ident)['state']=='FAILED'
    finished=[e for e in events if e['kind']=='TASK_FINISHED'
              and e['payload'].get('state')=='FAILED']
    assert len(finished)==1
    outbox=s.core.store.rows('SELECT * FROM work_memory_outbox_v1')
    assert len(outbox)==1 and outbox[0]['event_seq']==finished[0]['seq']
    import work_memory
    assert work_memory.process_pending(s.core.store, project='rio')['processed']==1
    with work_memory.WorkJournal.read_from_store(s.core.store) as journal:
        records=journal.recall('', authorized_project='rio').records
    assert [r['outcome'] for r in records]==['FAILED']
    assert not s.sends


def test_consumption_rechecks_exact_intent_bytes_and_rolls_back(setup,monkeypatch):
    s=setup;s.app.dispatch(s.request);p=preview(s)
    original=s.app.themis.consume
    def tamper(db,key,permit,actor,request):
        changed=dict(request,original_request="different approved request")
        db.execute("UPDATE themis_intents SET request=? WHERE id=?",(encoded(changed),key))
        return original(db,key,permit,actor,request)
    monkeypatch.setattr(s.app.themis,'consume',tamper)
    with pytest.raises(ValueError,match='APPROVAL_SCOPE_CHANGED'):confirm(s,p)
    row=s.store.row("SELECT request,state FROM themis_intents")
    assert json.loads(row['request'])==s.request and row['state']=='PENDING'
    assert s.store.rows('SELECT * FROM bridge_calls')==[] and s.sends==[]
    monkeypatch.setattr(s.app.themis,'consume',original)
    confirm(s,p)
    assert len(s.sends)==1
