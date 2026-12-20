"""Root upgrade orchestration in private temp paths; no privileged operations."""
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from unittest.mock import Mock

import pytest


@pytest.fixture
def install(tmp_path,monkeypatch):
    path=Path(__file__).resolve().parents[1]/'tools/rio-runtime/nas/rio-core-accounts.py'
    spec=importlib.util.spec_from_file_location('upgrade_candidate',path)
    app=importlib.util.module_from_spec(spec);spec.loader.exec_module(app)
    state=tmp_path/'root-state';state.mkdir();units=tmp_path/'units';units.mkdir()
    backups=tmp_path/'backups';backups.mkdir();policy_path=tmp_path/'peers.json'
    old=tmp_path/'old-release';old.mkdir();new=tmp_path/'new-release';new.mkdir()
    op=SimpleNamespace(pw_uid=os.getuid(),pw_gid=os.getgid(),pw_dir=str(tmp_path/'operator'))
    core=SimpleNamespace(pw_uid=991,pw_gid=990,pw_dir='/var/lib/rio-core',pw_shell='/usr/sbin/nologin')
    monkeypatch.setattr(app,'ROOT_STATE',state);monkeypatch.setattr(app,'SYSTEM_UNITS',units)
    monkeypatch.setattr(app,'BACKUPS',backups);monkeypatch.setattr(app,'POLICY',policy_path)
    monkeypatch.setattr(app.pwd,'getpwnam',lambda name:core if name==app.CORE else op)
    monkeypatch.setattr(app.grp,'getgrnam',lambda name:SimpleNamespace(gr_gid=990 if name==app.CORE else 115))
    monkeypatch.setattr(app.os,'getgrouplist',lambda *args:[990])
    monkeypatch.setattr(app.os,'chown',lambda *args:None)
    marker={'status':'ISOLATED_CORE_ACTIVE','core_uid':991,'operator_uid':op.pw_uid,
            'commit':'a'*40,'release':str(old),'backup':str(tmp_path/'initial-migration'),'user_core_enabled':True}
    (state/'current.json').write_text(json.dumps(marker))
    policy={'version':1,'core_uid':991,'operator_uid':op.pw_uid,'release':str(old),
            'operator_project':str(app.PROJECT),'core_socket':app.CORE_SOCKET,'bridge_socket':app.BRIDGE_SOCKET}
    policy_path.write_text(json.dumps(policy))
    for name in (app.CORE_UNIT,app.BRIDGE_UNIT):(units/name).write_text('old '+name)
    monkeypatch.setattr(app,'read_root_file',lambda path:Path(path).read_bytes())
    def write(path,data,mode=0o644):Path(path).write_bytes(data);Path(path).chmod(mode)
    monkeypatch.setattr(app,'root_file',write)
    monkeypatch.setattr(app,'root_directory',lambda path,mode=0o755:Path(path))
    idle=Mock();monkeypatch.setattr(app,'idle_check',idle)
    release=Mock(return_value=new);monkeypatch.setattr(app,'source_release',release)
    account=Mock(return_value={'uid':991,'docker_file_access':False,'docker_connect':'DENIED','docker_api_requests':0})
    monkeypatch.setattr(app,'inspect_core_account',account)
    dbs=[]
    for name in ('live-core.sqlite3','live-bridge.sqlite3'):
        db=tmp_path/name;c=sqlite3.connect(db);c.execute('CREATE TABLE calls(id TEXT PRIMARY KEY,state TEXT)')
        c.execute("INSERT INTO calls VALUES('old','OBSERVED')");c.commit();c.close();db.chmod(0o600);dbs.append(db)
    snapshot=app.snapshot_database;snapshots=[]
    def backup(source,target,uid,gid):
        db=dbs[0] if str(source).startswith('/var/lib/rio-core') else dbs[1]
        snapshots.append((db,Path(target)));snapshot(db,target,os.getuid(),os.getgid())
    monkeypatch.setattr(app,'snapshot_database',backup)
    system=Mock();monkeypatch.setattr(app,'system_unit',system)
    report=Mock();monkeypatch.setattr(app,'save_operator_report',report)
    context={'identity':'same','memory':'same','model':'same'}
    def operator(code,*,release=None,data=None):
        if 'load_policy' in code:return SimpleNamespace(stdout=json.dumps(policy).encode())
        if code==app.REGISTRY_PREFLIGHT:return SimpleNamespace(stdout=b'{"approved_srt_ready":true}')
        if code in (app.ACTIVE_CONTEXT,app.RESTORE_HEALTH):
            return SimpleNamespace(stdout=json.dumps({'process_uid':991,'operator_context':context}).encode())
        if code==app.SMOKE:
            for db in dbs:
                c=sqlite3.connect(db);c.execute("INSERT INTO calls VALUES('latest','UNKNOWN')");c.commit();c.close()
            if env.fail_smoke:raise RuntimeError('SMOKE_FAILED_AFTER_RESULT_RESERVATION')
            return SimpleNamespace(stdout=json.dumps({'health':{'process_uid':991,'isolation_audit':{'operator_context':context}}}).encode())
        return SimpleNamespace(stdout=json.dumps(context).encode())
    monkeypatch.setattr(app,'operator_python',operator)
    env=SimpleNamespace(app=app,state=state,units=units,policy=policy_path,old=old,new=new,
        marker=marker,dbs=dbs,idle=idle,release=release,system=system,report=report,
        snapshots=snapshots,account=account,fail_smoke=False)
    return env


def rows(path):
    c=sqlite3.connect(path)
    try:return c.execute('SELECT * FROM calls ORDER BY id').fetchall()
    finally:c.close()


def test_upgrade_preserves_accounts_history_and_original_legacy_backup(install):
    x=install;x.app.upgrade('b'*40)
    marker=json.loads((x.state/'current.json').read_text())
    assert marker['status']=='ISOLATED_CORE_ACTIVE' and marker['commit']=='b'*40
    assert marker['backup']==x.marker['backup'] and marker['last_upgrade']['status']=='APPLIED'
    assert json.loads(x.policy.read_text())['release']==str(x.new)
    assert all(rows(db)==[('latest','UNKNOWN'),('old','OBSERVED')] for db in x.dbs)
    assert all(rows(target)==[('old','OBSERVED')] for _,target in x.snapshots)
    assert all(target not in x.dbs for _,target in x.snapshots)
    assert x.idle.call_count==2
    x.system.assert_any_call('stop',x.app.CORE_UNIT,x.app.BRIDGE_UNIT)


def test_failed_upgrade_restores_code_but_keeps_latest_unknown_records(install):
    x=install;x.fail_smoke=True
    with pytest.raises(RuntimeError,match='SMOKE_FAILED'):x.app.upgrade('b'*40)
    marker=json.loads((x.state/'current.json').read_text())
    assert marker['commit']=='a'*40 and marker['status']=='ISOLATED_CORE_ACTIVE'
    assert marker['last_upgrade']['status']=='PREVIOUS_RELEASE_RESTORED_LATEST_HISTORY_PRESERVED'
    assert json.loads(x.policy.read_text())['release']==str(x.old)
    assert (x.units/x.app.CORE_UNIT).read_text()=='old '+x.app.CORE_UNIT
    assert all(rows(db)==[('latest','UNKNOWN'),('old','OBSERVED')] for db in x.dbs)
    assert len(x.snapshots)==2


def test_failed_recovery_is_recorded_without_automatic_retry(install):
    x=install;x.fail_smoke=True;starts=[]
    def system(*args):
        if args[0]=='start':
            starts.append(args)
            if len(starts)>1:raise OSError('RECOVERY_FAILED')
    x.system.side_effect=system
    with pytest.raises(OSError,match='RECOVERY_FAILED'):x.app.upgrade('b'*40)
    marker=json.loads((x.state/'current.json').read_text())
    assert marker['status']=='UPGRADE_RECOVERY_REQUIRED'
    assert marker['last_upgrade']['status']=='RECOVERY_REQUIRED_NO_AUTOMATIC_RETRY'
    assert len(starts)==2 and all(('latest','UNKNOWN') in rows(db) for db in x.dbs)


def test_active_client_blocks_upgrade_before_any_release_or_service_change(install):
    x=install;x.idle.side_effect=ValueError('CLOSE_CORE_CLIENT_FIRST')
    with pytest.raises(ValueError,match='CLOSE_CORE_CLIENT_FIRST'):x.app.upgrade('b'*40)
    x.release.assert_not_called();x.system.assert_not_called();assert not x.snapshots


def test_work_appearing_during_preparation_blocks_before_service_stop(install):
    x=install;x.idle.side_effect=[None,ValueError('WAIT_FOR_ACTIVE_TASKS')]
    with pytest.raises(ValueError,match='WAIT_FOR_ACTIVE_TASKS'):x.app.upgrade('b'*40)
    x.system.assert_not_called();assert not x.snapshots
    assert json.loads((x.state/'current.json').read_text())['commit']=='a'*40


def test_installed_policy_disagreement_blocks_before_release_creation(install):
    x=install;(x.state/'current.json').write_text(json.dumps({**x.marker,'release':'/different/release'}))
    with pytest.raises(ValueError,match='INSTALLED_POLICY_CHANGED'):x.app.upgrade('b'*40)
    x.release.assert_not_called();x.system.assert_not_called()


def test_host_docker_denial_failure_prevents_stopping_services(install):
    x=install;x.account.side_effect=ValueError('ACCOUNT_DOCKER_DENIAL_NOT_PROVEN')
    with pytest.raises(ValueError,match='ACCOUNT_DOCKER_DENIAL_NOT_PROVEN'):x.app.upgrade('b'*40)
    x.system.assert_not_called();assert not x.snapshots


@pytest.mark.parametrize('change',[{'status':'UPGRADE_RECOVERY_REQUIRED'},{'commit':'b'*40}])
def test_nonactive_and_same_commit_upgrade_do_not_change_services(install,change):
    x=install;(x.state/'current.json').write_text(json.dumps({**x.marker,**change}))
    with pytest.raises(ValueError):x.app.upgrade('b'*40)
    x.release.assert_not_called();x.system.assert_not_called()


def test_changed_account_group_rejects_upgrade(install,monkeypatch):
    x=install;monkeypatch.setattr(x.app.os,'getgrouplist',lambda *args:[990,115])
    with pytest.raises(ValueError,match='CORE_ACCOUNT_BOUNDARY_CHANGED'):x.app.upgrade('b'*40)
    x.release.assert_not_called();x.system.assert_not_called()


def test_nonroot_upgrade_never_attempts_privileged_operation(install,monkeypatch):
    import sys
    x=install;monkeypatch.setattr(x.app.os,'getuid',lambda:1000)
    monkeypatch.setattr(sys,'argv',['rio-core-accounts.py','--upgrade','--commit','b'*40])
    with pytest.raises(SystemExit,match='관리자 인증'):x.app.main()
    x.system.assert_not_called();x.release.assert_not_called()


def test_recovery_idle_check_uses_latest_isolated_database(install,monkeypatch):
    x=install;(x.state/'current.json').write_text(json.dumps({**x.marker,'status':'UPGRADE_RECOVERY_REQUIRED'}))
    # Use the actual guard, rather than the fixture's orchestration stand-in.
    path=Path(__file__).resolve().parents[1]/'tools/rio-runtime/nas/rio-core-accounts.py'
    spec=importlib.util.spec_from_file_location('guard_candidate',path)
    app=importlib.util.module_from_spec(spec);spec.loader.exec_module(app)
    monkeypatch.setattr(app,'ROOT_STATE',x.state)
    original_path=app.Path
    monkeypatch.setattr(app,'Path',lambda value:SimpleNamespace(iterdir=lambda:iter(())) if value=='/proc' else original_path(value))
    connection=Mock()
    connection.execute.side_effect=lambda sql:SimpleNamespace(fetchone=lambda:(1 if 'IN_FLIGHT' in sql else 0,))
    connect=Mock(return_value=connection);monkeypatch.setattr(app.sqlite3,'connect',connect)
    with pytest.raises(ValueError,match='WAIT_FOR_DISPATCH'):app.idle_check()
    assert '/var/lib/rio-core/core.sqlite3?mode=ro' in connect.call_args.args[0]
    connection.close.assert_called_once()


def test_reviewed_worktree_source_does_not_change_operator_policy(install):
    x=install;source=x.old.parent/'independent-worktree'
    x.app.upgrade('b'*40,source)
    x.release.assert_called_once_with('b'*40,source)
    policy=json.loads(x.policy.read_text())
    assert policy['operator_project']==str(x.app.PROJECT)
    assert policy['release']==str(x.new)


def test_alternate_checkout_from_another_repository_rejected_before_archive(install):
    x=install
    path=Path(__file__).resolve().parents[1]/'tools/rio-runtime/nas/rio-core-accounts.py'
    spec=importlib.util.spec_from_file_location('source_candidate',path)
    app=importlib.util.module_from_spec(spec);spec.loader.exec_module(app)
    calls=[]
    def operator(args):
        calls.append(args)
        return SimpleNamespace(stdout=('/tmp/one/.git' if args[2]=='/tmp/independent' else '/tmp/two/.git').encode())
    app.as_operator=operator
    with pytest.raises(ValueError,match='SAME_REPOSITORY'):app.source_release('b'*40,Path('/tmp/independent'))
    assert all('--git-common-dir' in call for call in calls)


def test_missing_registry_blocks_before_release_creation_and_service_stop(install,monkeypatch):
    x=install;operator=x.app.operator_python
    def fail(code,**kwargs):
        if code==x.app.REGISTRY_PREFLIGHT:
            raise x.app.subprocess.CalledProcessError(1,['private-check'],output=b'',
                stderr=b'RIO_DEPLOY_PROBE {"stage":"REGISTRY_SOCKET","code":"REGISTRY_UNAVAILABLE"}\n')
        return operator(code,**kwargs)
    monkeypatch.setattr(x.app,'operator_python',fail)
    with pytest.raises(x.app.DeploymentProbeError,match='REGISTRY_SOCKET / REGISTRY_UNAVAILABLE'):
        x.app.upgrade('b'*40)
    x.release.assert_not_called();x.system.assert_not_called();assert not x.snapshots
    assert json.loads((x.state/'current.json').read_text())==x.marker
    evidence=list(x.state.glob('probe-*/registry_preflight-stderr.txt'))
    assert len(evidence)==1 and evidence[0].stat().st_mode&0o077==0


def test_failed_smoke_keeps_private_error_and_reports_reason_after_rollback(install,monkeypatch):
    x=install;operator=x.app.operator_python
    def fail(code,**kwargs):
        if code==x.app.SMOKE:
            raise x.app.subprocess.CalledProcessError(1,['private-check'],output=b'private output',
                stderr=b'private detail\nRIO_DEPLOY_PROBE {"stage":"SRT_EXECUTION","code":"TOOL_OR_ARGUMENTS_CHANGED","state":"WAITING_INPUT","secret":"never publish"}\n')
        return operator(code,**kwargs)
    monkeypatch.setattr(x.app,'operator_python',fail)
    with pytest.raises(x.app.DeploymentProbeError,match='SRT_EXECUTION / TOOL_OR_ARGUMENTS_CHANGED'):
        x.app.upgrade('b'*40)
    marker=json.loads((x.state/'current.json').read_text());attempt=marker['last_upgrade']
    assert marker['commit']==x.marker['commit']
    assert attempt['status']=='PREVIOUS_RELEASE_RESTORED_LATEST_HISTORY_PRESERVED'
    assert attempt['failure']['state']=='WAITING_INPUT'
    assert 'secret' not in attempt['failure'] and 'private detail' not in json.dumps(attempt)
    private=Path(attempt['failure']['evidence_directory'])/'core_smoke-stderr.txt'
    assert private.stat().st_mode&0o077==0 and b'private detail' in private.read_bytes()
    assert json.loads(x.policy.read_text())['release']==str(x.old)


def test_probe_ignores_malformed_and_unbounded_diagnostic_fields(install,monkeypatch):
    x=install
    error=x.app.subprocess.CalledProcessError(1,['private'],stderr=(
        b'RIO_DEPLOY_PROBE []\nRIO_DEPLOY_PROBE invalid\n'
        b'RIO_DEPLOY_PROBE {"stage":"safe lower case","code":"Bearer private"}\n'))
    monkeypatch.setattr(x.app,'operator_python',Mock(side_effect=error))
    with pytest.raises(x.app.DeploymentProbeError) as caught:
        x.app.operator_probe('CORE_SMOKE',x.app.SMOKE,release=x.new)
    assert caught.value.diagnostic['stage']=='UNKNOWN'
    assert caught.value.diagnostic['code']=='SUBPROCESS_FAILED'


@pytest.mark.parametrize('change,expected',[
    (None,None),('missing','REGISTRY_UNAVAILABLE'),('hash','SRT_PACKAGE_CHANGED'),
    ('approval','APPROVED_SRT_REQUIRED'),('image','SRT_IMAGE_CHANGED'),
    ('catalog','CORE_SRT_CATALOG_UNAVAILABLE'),
])
def test_real_preflight_script_only_reads_and_checks_pinned_approval(install,monkeypatch,capsys,change,expected):
    from core.execution import adapters,client
    item={'state':'ACTIVE','validated':1,'hash':'dc42b1830aec8838a7e111e7219c1b223b835a14d4ff728a3541cdce0d0a8e15',
          'contract':{'name':'srt_inspect','description':'inspect','input_schema':{'type':'object'},
                      'kind':'python','capability':'srt.readonly.inspect','permissions':['input.read','workspace.compute'],
                      'image_id':'sha256:55054f75a10b9d3cb7ab56a4fd38ddcbb3f72361eaea6414a8fe33db8dabdc08'}}
    if change=='hash':item['hash']='b'*64
    if change=='approval':item['validated']=0
    if change=='image':item['contract']['image_id']='sha256:'+'b'*64
    actions=[]
    def registry(action,**args):
        actions.append(action)
        if change=='missing':raise FileNotFoundError('private path')
        return {'expected_hash':True} if action=='capabilities' else item
    def request(op,**args):
        actions.append(op)
        return None if change=='catalog' else {'package_hash':item['hash']}
    monkeypatch.setattr(adapters,'registry_request',registry)
    monkeypatch.setattr(client,'CoreClient',lambda path:SimpleNamespace(request=request))
    if expected:
        with pytest.raises((OSError,ValueError)):exec(compile(install.app.REGISTRY_PREFLIGHT,'preflight','exec'),{})
        assert expected in capsys.readouterr().err
    else:
        exec(compile(install.app.REGISTRY_PREFLIGHT,'preflight','exec'),{})
        assert json.loads(capsys.readouterr().out)['approved_srt_ready'] is True
    assert set(actions)<={'capabilities','describe','catalog.describe'}


@pytest.mark.parametrize('failure',[None,'wrong_metrics','blocked'])
def test_real_smoke_uses_valid_srt_and_keeps_functional_and_error_gates(install,monkeypatch,capsys,failure):
    from core.execution import client,types
    package='dc42b1830aec8838a7e111e7219c1b223b835a14d4ff728a3541cdce0d0a8e15'
    metrics={'segments':1,'valid_segments':1,'total_duration_ms':1000,'timeline_duration_ms':1000,'invalid_times':[],'overlap_count':0}
    if failure=='wrong_metrics':metrics['segments']=0
    calls=[];tasks=[];health_reads=0
    def request(op,**args):
        nonlocal health_reads
        calls.append(op)
        if op=='health':
            health_reads+=1
            return {'ready':health_reads>1,'docker_socket_access':False,'isolation_audit':{'docker_connect':'DENIED'},'source_revision':'fixed'}
        if op=='catalog.describe':return {'package_hash':package}
        if op=='session.open':return {'session':'a'*32}
        if op=='task.submit':
            tasks.append(args['request'])
            if len(tasks)==2:
                payload=json.loads(tasks[-1].removeprefix('/tools call srt_inspect '))
                assert payload['text']=='1\n00:00:00,000 --> 00:00:01,000\nHello Rio\n'
                assert '\\n' not in payload['text']
            return {'id':str(len(tasks))}
        if op=='task.status':return {'state':'WAITING_INPUT' if failure=='blocked' and len(tasks)==2 else 'COMPLETED'}
        if op=='task.events':
            if failure=='blocked':return [{'kind':'EXECUTION_BLOCKED','task_id':'2','payload':{'code':'TOOL_OR_ARGUMENTS_CHANGED'}}]
            return [{'kind':'TOOL_RESULT','payload':{'name':'registered.srt_inspect','result':{'confirmation':'VALIDATED_OUTPUT',
                'evidence':{'package_hash':package,'output':{'image_id':'sha256:55054f75a10b9d3cb7ab56a4fd38ddcbb3f72361eaea6414a8fe33db8dabdc08','result':metrics}}}}}]
        raise AssertionError(op)
    monkeypatch.setattr(client,'CoreClient',lambda path:SimpleNamespace(request=request))
    monkeypatch.setattr(types,'source_revision',lambda:'fixed')
    if failure:
        with pytest.raises((RuntimeError,AssertionError)):exec(compile(install.app.SMOKE,'smoke','exec'),{})
        diagnostic=capsys.readouterr().err
        if failure=='blocked':assert 'TOOL_OR_ARGUMENTS_CHANGED' in diagnostic and 'WAITING_INPUT' in diagnostic
    else:
        exec(compile(install.app.SMOKE,'smoke','exec'),{})
        assert json.loads(capsys.readouterr().out)['srt']['confirmation']=='VALIDATED_OUTPUT'
    assert health_reads==2 and len(tasks)==2
    assert all(request=='/core status' or request.startswith('/tools call srt_inspect ') for request in tasks)


def prepare_themis(x,monkeypatch,*,already=False):
    selected=x.new.with_name('b'*40);x.new.rename(selected);x.new=selected;x.release.return_value=selected
    entry=x.new/'tools/rio-runtime/nas/rio-themis.py';entry.parent.mkdir(parents=True);entry.write_text('# fixture')
    op=x.app.pwd.getpwnam(x.app.OPERATOR);front=x.app.frontend_path(op)
    front.parent.mkdir(parents=True);front.write_bytes(b'old frontend');front.chmod(0o755)
    monkeypatch.setattr(x.app,'check_themis_release',Mock())
    previous=x.app.operator_python
    def operator(code,**kwargs):
        if code==x.app.THEMIS_SMOKE:
            for db in x.dbs:
                with sqlite3.connect(db) as c:c.execute("INSERT OR IGNORE INTO calls VALUES('latest','UNKNOWN')")
            if x.fail_smoke:raise RuntimeError('SMOKE_FAILED_AFTER_RESULT_RESERVATION')
            context=json.loads(previous('context').stdout)
            return SimpleNamespace(stdout=json.dumps({'health':{'process_uid':991,'isolation_audit':{'operator_context':context}},'approval_health':{'themis_required':True}}).encode())
        return previous(code,**kwargs)
    monkeypatch.setattr(x.app,'operator_python',operator)
    if already:
        x.marker['themis_required']=True
        (x.state/'current.json').write_text(json.dumps(x.marker))
        for name,text in x.app.units(x.old,op,x.app.pwd.getpwnam(x.app.CORE),themis=True).items():
            (x.units/name).write_text(text)
        with sqlite3.connect(x.dbs[0]) as db:
            db.execute('CREATE TABLE tasks(state TEXT)')
        with sqlite3.connect(x.dbs[1]) as db:
            db.execute('CREATE TABLE themis_intents(state TEXT,expires REAL)')
            db.execute('CREATE TABLE themis_rules(revoked REAL)')
        front.write_bytes(x.app.frontend_bytes(x.old))
    return front


def test_themis_upgrade_pins_bridge_and_frontend_and_preserves_latest_history(install,monkeypatch):
    x=install;front=prepare_themis(x,monkeypatch)
    x.app.upgrade('b'*40,themis=True)
    marker=json.loads((x.state/'current.json').read_text())
    assert marker['themis_required'] is True and marker['last_upgrade']['status']=='APPLIED'
    assert front.read_bytes()==x.app.frontend_bytes(x.new)
    assert str(x.new/'tools/rio-runtime/nas/rio-themis.py')+' bridge' in (x.units/x.app.BRIDGE_UNIT).read_text()
    assert all(('latest','UNKNOWN') in rows(db) for db in x.dbs)
    assert (Path(marker['last_upgrade']['backup'])/'rio-main-before').read_bytes()==b'old frontend'


def test_first_themis_failure_stops_instead_of_downgrading_then_recovers_latest_history(install,monkeypatch):
    x=install;front=prepare_themis(x,monkeypatch);x.fail_smoke=True
    with pytest.raises(ValueError,match='NO_LEGACY_DOWNGRADE'):x.app.upgrade('b'*40,themis=True)
    marker=json.loads((x.state/'current.json').read_text())
    assert marker['status']=='UPGRADE_RECOVERY_REQUIRED' and marker['themis_required'] is True
    assert json.loads(x.policy.read_text())['release']==str(x.new)
    assert len([c for c in x.system.call_args_list if c.args[0]=='start'])==1
    with pytest.raises(ValueError,match='LEGACY_ROLLBACK_FORBIDDEN'):x.app.rollback(marker)
    x.fail_smoke=False;x.app.recover_themis()
    marker=json.loads((x.state/'current.json').read_text())
    assert marker['status']=='ISOLATED_CORE_ACTIVE' and marker['themis_required'] is True
    assert marker['last_upgrade']['status']=='RECOVERED_THEMIS_LATEST_HISTORY_PRESERVED'
    assert front.read_bytes()==x.app.frontend_bytes(x.new)
    assert all(('latest','UNKNOWN') in rows(db) for db in x.dbs)
    assert all(('latest','UNKNOWN') in rows(target) for _,target in x.snapshots[2:])


def test_existing_themis_upgrade_keeps_enforcement_on_code_rollback(install,monkeypatch):
    x=install;front=prepare_themis(x,monkeypatch,already=True);x.fail_smoke=True
    with pytest.raises(RuntimeError,match='SMOKE_FAILED'):x.app.upgrade('b'*40)
    marker=json.loads((x.state/'current.json').read_text())
    assert marker['status']=='ISOLATED_CORE_ACTIVE' and marker['themis_required'] is True
    assert front.read_bytes()==x.app.frontend_bytes(x.old)
    assert json.loads(x.policy.read_text())['release']==str(x.old)
    assert all(('latest','UNKNOWN') in rows(db) for db in x.dbs)


def test_process_death_during_activation_leaves_a_durable_recovery_gate(install,monkeypatch):
    x=install;prepare_themis(x,monkeypatch)
    pid=os.fork()
    if pid==0:
        x.system.side_effect=lambda *args,**kwargs:os._exit(73) if args[0]=='start' else None
        try:x.app.upgrade('b'*40,themis=True)
        finally:os._exit(74)
    _,status=os.waitpid(pid,0)
    assert os.waitstatus_to_exitcode(status)==73
    marker=json.loads((x.state/'current.json').read_text())
    assert marker['status']=='UPGRADE_RECOVERY_REQUIRED' and marker['themis_required'] is True
    assert json.loads(x.policy.read_text())['release']==str(x.new)
    with pytest.raises(ValueError,match='ACTIVE_ISOLATED_CORE_REQUIRED'):x.app.upgrade('c'*40)


def test_themis_frontend_symlink_is_rejected_before_stopping_services(install,monkeypatch):
    x=install;front=prepare_themis(x,monkeypatch)
    target=front.with_name('other-file');target.write_bytes(b'never follow')
    front.unlink();front.symlink_to(target)
    with pytest.raises(ValueError,match='UNSAFE_OPERATOR_FRONTEND'):x.app.upgrade('b'*40,themis=True)
    x.system.assert_not_called();assert not x.snapshots
    assert target.read_bytes()==b'never follow'


def test_existing_themis_unit_tamper_blocks_upgrade_before_stopping_services(install,monkeypatch):
    x=install;prepare_themis(x,monkeypatch,already=True)
    (x.units/x.app.BRIDGE_UNIT).write_text('legacy bridge without approval')
    with pytest.raises(ValueError,match='THEMIS_INSTALLED_ENTRY_CHANGED'):x.app.upgrade('b'*40)
    x.system.assert_not_called();assert not x.snapshots


def test_known_original_frontend_link_is_replaced_without_modifying_its_target(install,monkeypatch):
    x=install;front=prepare_themis(x,monkeypatch)
    monkeypatch.setattr(x.app,'PROJECT',x.old)
    policy=json.loads(x.policy.read_text());policy['operator_project']=str(x.old)
    previous=x.app.operator_python
    monkeypatch.setattr(x.app,'operator_python',lambda code,**kw:SimpleNamespace(stdout=json.dumps(policy).encode()) if 'load_policy' in code else previous(code,**kw))
    target=x.old/'tools/rio-runtime/nas/rio-main-client.py';target.parent.mkdir(parents=True)
    target.write_bytes(b'original shared launcher');target.chmod(0o755)
    front.unlink();front.symlink_to(target)
    x.app.upgrade('b'*40,themis=True)
    assert not front.is_symlink() and front.read_bytes()==x.app.frontend_bytes(x.new)
    assert target.read_bytes()==b'original shared launcher'
    marker=json.loads((x.state/'current.json').read_text())
    assert json.loads((Path(marker['last_upgrade']['backup'])/'rio-main-link-before.json').read_text())['symlink_target']==str(target)


def test_real_themis_smoke_never_confirms_or_executes_compute(install,monkeypatch,capsys):
    from core.execution import client,themis_client,types
    calls=[];tasks=[];key='safe_probe_request'
    def request(op,**args):
        calls.append(op)
        if op=='health':return {'ready':True,'source_revision':'fixed','docker_socket_access':False,'isolation_audit':{'docker_connect':'DENIED'}}
        if op=='session.open':return {'session':'a'*32}
        if op=='task.submit':tasks.append(args['request']);return {'id':str(len(tasks))}
        if op=='task.status':return {'state':'COMPLETED' if len(tasks)==1 else 'UNKNOWN'}
        if op=='task.events':return [{'kind':'TOOL_RESULT','payload':{'name':'registered.srt_inspect','result':{'code':'USER_APPROVAL_REQUIRED','request_id':key,'evidence':{'commands_sent':0}}}}]
        if op=='task.cancel':return {'state':'CANCELLED'}
        if op=='tool.status':return {'status':'REJECTED','evidence':{'commands_sent':0}}
        raise AssertionError(op)
    def approval(op,**args):
        calls.append('approval.'+op)
        if op=='health':return {'themis_required':True,'source_revision':'fixed'}
        if op=='pending':return [{'request_id':key,'canonical':{'name':'registered.srt_inspect'}}]
        if op=='deny':return {'status':'REJECTED','evidence':{'commands_sent':0}}
        raise AssertionError(op)
    monkeypatch.setattr(client,'CoreClient',lambda path:SimpleNamespace(request=request))
    monkeypatch.setattr(themis_client,'ApprovalClient',lambda:SimpleNamespace(request=approval))
    monkeypatch.setattr(types,'source_revision',lambda:'fixed')
    exec(compile(install.app.THEMIS_SMOKE,'themis-smoke','exec'),{})
    out=json.loads(capsys.readouterr().out)
    assert out['real_device_commands']==out['approved_compute_commands']==0
    assert 'approval.confirm' not in calls and 'approval.preview' not in calls
    assert len(tasks)==2 and tasks[0]=='/core status' and tasks[1].startswith('/tools call srt_inspect ')


def test_live_bridge_settings_are_baseline_and_drift_still_rolls_back(install,monkeypatch):
    x=install;previous=x.app.operator_python
    baseline={'identity':'a'*64,'model':'b'*64,'memory':'c'*64}
    smoke={'identity':'a'*64,'model':'b'*64,'memory':'d'*64}
    def operator(code,**kwargs):
        if code==x.app.ACTIVE_CONTEXT:
            assert kwargs['release']==x.old
            return SimpleNamespace(stdout=json.dumps({'process_uid':991,'operator_context':baseline}).encode())
        if code==x.app.SMOKE:
            return SimpleNamespace(stdout=json.dumps({'health':{'process_uid':991,'isolation_audit':{'operator_context':smoke}}}).encode())
        assert 'import operator_context' not in code
        return previous(code,**kwargs)
    monkeypatch.setattr(x.app,'operator_python',operator)
    with pytest.raises(ValueError,match='UPGRADE_CONTEXT_MISMATCH'):
        x.app.upgrade('b'*40)
    record=json.loads((x.state/'current.json').read_text())['last_upgrade']
    assert record['status']=='PREVIOUS_RELEASE_RESTORED_LATEST_HISTORY_PRESERVED'
    assert record['operator_context_before']==baseline
    smoke.update(baseline)
    x.app.upgrade('b'*40)
    assert json.loads((x.state/'current.json').read_text())['operator_context_before']==baseline


@pytest.mark.parametrize('change',[None,'bad_hash','bad_revision','bad_docker'])
def test_active_context_probe_is_read_only_and_pins_the_running_release(install,monkeypatch,capsys,change):
    from core.execution import client,types
    operator_context={'identity':None,'model':'a'*64,'memory':'b'*64}
    health={'ready':True,'source_revision':'old','docker_socket_access':False,'process_uid':991,
            'isolation_audit':{'docker_connect':'DENIED','operator_context':operator_context}}
    if change=='bad_hash':operator_context['memory']='invalid'
    if change=='bad_revision':health['source_revision']='different'
    if change=='bad_docker':health['docker_socket_access']=True
    def request(op):
        assert op=='health'
        return health
    monkeypatch.setattr(client,'CoreClient',lambda path:SimpleNamespace(request=request))
    monkeypatch.setattr(types,'source_revision',lambda:'old')
    probe=compile(install.app.ACTIVE_CONTEXT,'active_context','exec')
    if change:
        with pytest.raises(ValueError,match='ACTIVE_CORE_'):exec(probe,{})
        assert 'ACTIVE_CORE_HEALTH' in capsys.readouterr().err
    else:
        exec(probe,{})
        assert json.loads(capsys.readouterr().out)=={'process_uid':991,'operator_context':operator_context}


def test_idle_guard_blocks_running_desktop_before_upgrade(install,monkeypatch,tmp_path):
    path=Path(__file__).resolve().parents[1]/'tools/rio-runtime/nas/rio-core-accounts.py'
    spec=importlib.util.spec_from_file_location('desktop_guard',path)
    app=importlib.util.module_from_spec(spec);spec.loader.exec_module(app)
    proc=tmp_path/'proc'
    process=proc/'2468'
    process.mkdir(parents=True)
    (process/'cmdline').write_bytes(b'/usr/bin/python3\0-I\0-B\0/test/rio-themis.py\0gui\0')
    monkeypatch.setattr(app,'Path',lambda value:proc if value=='/proc' else Path(value))
    with pytest.raises(ValueError,match='CLOSE_CORE_CLIENT_FIRST'):
        app.idle_check()


def installed_pair(x,monkeypatch):
    app=x.app
    x.old.rename(x.old.parent/x.marker['commit'])
    x.old=x.old.parent/x.marker['commit']
    x.marker['release']=str(x.old)
    x.policy.write_text(json.dumps({**json.loads(x.policy.read_text()),'release':str(x.old)}))
    (x.old/'RELEASE.json').write_text(json.dumps({'commit':x.old.name}))
    entry=x.old/'tools/rio-runtime/nas/rio-themis.py'
    entry.parent.mkdir(parents=True)
    entry.write_text('# previous protected launcher')
    front=prepare_themis(x,monkeypatch,already=True)
    original=app.operator_python
    def operator(code,**kwargs):
        if 'load_policy' in code:return SimpleNamespace(stdout=x.policy.read_bytes())
        return original(code,**kwargs)
    monkeypatch.setattr(app,'operator_python',operator)
    app.upgrade(x.new.name)
    x.system.reset_mock()
    return front


def test_protected_previous_release_keeps_both_latest_ledgers(install,monkeypatch):
    x=install
    front=installed_pair(x,monkeypatch)
    for path in x.dbs:
        with sqlite3.connect(path) as db:
            db.execute("INSERT INTO calls VALUES('after_upgrade','UNKNOWN')")
    with sqlite3.connect(x.dbs[1]) as db:
        db.execute('CREATE TABLE themis_denials(revoked REAL)')
        db.execute('INSERT INTO themis_denials VALUES(123)')
        db.execute("INSERT INTO themis_intents VALUES('PENDING',1)")
    x.app.upgrade(x.old.name,previous=True)
    active=json.loads((x.state/'current.json').read_text())
    assert active['commit']==x.old.name and active['themis_required'] is True
    assert active['last_upgrade']['operation']=='THEMIS_ROLLBACK'
    assert active['last_upgrade']['database_restore'] is False
    assert all(('after_upgrade','UNKNOWN') in rows(db) for db in x.dbs)
    assert len(x.snapshots)==4 and all(('after_upgrade','UNKNOWN') in rows(p) for _,p in x.snapshots[2:])
    assert front.read_bytes()==x.app.frontend_bytes(x.old)
    assert json.loads(x.policy.read_text())['release']==str(x.old)
    assert all(str(x.old) in (x.units/n).read_text() for n in (x.app.CORE_UNIT,x.app.BRIDGE_UNIT))
    assert x.release.call_count==1
    with pytest.raises(ValueError,match='LEGACY_ROLLBACK_FORBIDDEN'):x.app.rollback(active)


@pytest.mark.parametrize('change',['wrong_commit','legacy','unit','frontend','policy','release','active_core','backup_link'])
def test_protected_return_fails_closed_before_stop(install,monkeypatch,change):
    x=install
    front=installed_pair(x,monkeypatch)
    marker=json.loads((x.state/'current.json').read_text())
    backup=Path(marker['last_upgrade']['backup'])
    if change=='legacy':
        p=backup/'marker-before.json'
        p.write_text(json.dumps({**json.loads(p.read_text()),'themis_required':False}))
    if change=='unit':(backup/x.app.BRIDGE_UNIT).write_text('different')
    if change=='active_core':(x.units/x.app.CORE_UNIT).write_text('different')
    if change=='frontend':(backup/'rio-main-before').write_text('different')
    if change=='policy':(backup/'peers-before.json').write_text('{}')
    if change=='release':(x.old/'RELEASE.json').write_text('{"commit":"other"}')
    if change=='backup_link':
        backup.rename(backup.parent/'elsewhere')
        backup.symlink_to(backup.parent/'elsewhere')
    with pytest.raises(ValueError,match='THEMIS_'):
        x.app.upgrade('c'*40 if change=='wrong_commit' else x.old.name,previous=True)
    x.system.assert_not_called()
    assert front.read_bytes()==x.app.frontend_bytes(x.new)


@pytest.mark.parametrize('change',['pending','allow','deny','inflight','queued'])
def test_change_during_stop_blocks_switch_preserving_evidence(install,monkeypatch,change):
    x=install
    front=installed_pair(x,monkeypatch)
    def arriving(*args):
        if args[0]!='stop' or x.system.call_count!=1:return
        with sqlite3.connect(x.dbs[1]) as db:
            if change=='pending':db.execute("INSERT INTO themis_intents VALUES('PENDING',unixepoch()+120)")
            if change=='allow':db.execute('INSERT INTO themis_rules VALUES(NULL)')
            if change=='deny':
                db.execute('CREATE TABLE themis_denials(revoked REAL)')
                db.execute('INSERT INTO themis_denials VALUES(NULL)')
            if change=='inflight':db.execute("INSERT INTO calls VALUES('new','IN_FLIGHT')")
        if change=='queued':
            with sqlite3.connect(x.dbs[0]) as db:db.execute("INSERT INTO tasks VALUES('QUEUED')")
    x.system.side_effect=arriving
    with pytest.raises(ValueError,match='WAIT_FOR_|REVIEW_REMEMBERED'):
        x.app.upgrade(x.old.name,previous=True)
    assert json.loads(x.policy.read_text())['release']==str(x.new)
    assert front.read_bytes()==x.app.frontend_bytes(x.new)
    assert json.loads((x.state/'current.json').read_text())['commit']==x.new.name
    assert x.system.call_args_list[-1].args==('start',x.app.BRIDGE_UNIT,x.app.CORE_UNIT)


def test_failed_restore_health_never_claims_success(install,monkeypatch):
    x=install
    prepare_themis(x,monkeypatch,already=True)
    x.fail_smoke=True
    previous=x.app.operator_python
    def probe(code,**kwargs):
        if code==x.app.RESTORE_HEALTH:return SimpleNamespace(stdout=b'{}')
        return previous(code,**kwargs)
    monkeypatch.setattr(x.app,'operator_python',probe)
    with pytest.raises(ValueError,match='RESTORED_CONTEXT_MISMATCH'):x.app.upgrade(x.new.name)
    assert json.loads((x.state/'current.json').read_text())['status']=='UPGRADE_RECOVERY_REQUIRED'
    assert all(('latest','UNKNOWN') in rows(db) for db in x.dbs)


@pytest.mark.parametrize('fault',['revision','protection','docker',None])
def test_restore_health_reads_only(install,monkeypatch,capsys,fault):
    from core.execution import client,themis_client,types
    calls=[]
    def health(op):
        calls.append(op)
        return {'ready':True,'process_uid':991,'source_revision':'old','docker_socket_access':fault=='docker',
                'isolation_audit':{'docker_connect':'DENIED','operator_context':{}}}
    def approval(op):
        calls.append(op)
        return {'source_revision':'other' if fault=='revision' else 'old','themis_required':fault!='protection'}
    monkeypatch.setattr(types,'source_revision',lambda:'old')
    monkeypatch.setattr(client,'CoreClient',lambda path:SimpleNamespace(request=health))
    monkeypatch.setattr(themis_client,'ApprovalClient',lambda:SimpleNamespace(request=approval))
    if fault:
        with pytest.raises(ValueError,match='RESTORED_PAIR_MISMATCH'):exec(install.app.RESTORE_HEALTH,{})
    else:
        exec(install.app.RESTORE_HEALTH,{})
        assert json.loads(capsys.readouterr().out)=={'process_uid':991,'operator_context':{}}
    assert calls==['health','health']


def test_rollback_after_failed_switch_can_be_retried_with_same_reviewed_target(install,monkeypatch):
    x=install
    installed_pair(x,monkeypatch)
    x.fail_smoke=True
    with pytest.raises(RuntimeError,match='SMOKE_FAILED'):x.app.upgrade(x.old.name,previous=True)
    assert json.loads(x.policy.read_text())['release']==str(x.new)
    x.fail_smoke=False
    x.app.upgrade(x.old.name,previous=True)
    assert json.loads(x.policy.read_text())['release']==str(x.old)


def test_recovery_rechecks_approval_state_after_process_death(install,monkeypatch):
    x=install
    installed_pair(x,monkeypatch)
    pid=os.fork()
    if pid==0:
        x.system.side_effect=lambda *args:os._exit(73) if args[0]=='stop' else None
        try:x.app.upgrade(x.old.name,previous=True)
        finally:os._exit(74)
    assert os.waitstatus_to_exitcode(os.waitpid(pid,0)[1])==73
    with sqlite3.connect(x.dbs[1]) as db:
        db.execute("INSERT INTO themis_intents VALUES('PENDING',unixepoch()+120)")
    with pytest.raises(ValueError,match='WAIT_FOR_THEMIS_REVIEW'):x.app.recover_themis()
    assert all(c.args[0]!='start' for c in x.system.call_args_list)
    assert json.loads(x.policy.read_text())['release']==str(x.new)
    assert json.loads((x.state/'current.json').read_text())['status']=='UPGRADE_RECOVERY_REQUIRED'
