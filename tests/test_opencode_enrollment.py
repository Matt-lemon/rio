"""Operating entrypoint wiring; all fixtures use temporary HOME and state."""
import hashlib
import json
import os
from pathlib import Path
import sys

import pytest

from core.execution import bridge, opencode_enrollment as enrollment
from core.execution.opencode_local import register_opencode
from core.execution.store import Store
from core.execution.plugins import PluginSet
from core.execution.catalog import Catalog
from test_opencode_local import REQUEST, VALIDATOR

MODEL_ID = 'registered-local-exact-model'


def profile(digest='a'*64):
    return {'schema_version': 1, 'pilot': enrollment.PILOT,
            'binary_sha256': digest, 'local_model_id': MODEL_ID}


def test_fixed_fixture_is_same_as_reviewed():
    assert enrollment.REQUEST == REQUEST
    assert enrollment.VALIDATOR == VALIDATOR


@pytest.mark.parametrize('change', [
    {'schema_version': True}, {'schema_version': 2}, {'pilot': 'generic-shell'},
    {'binary_sha256': 'a'*63}, {'binary_sha256': 'A'*64}, {'local_model_id': ''},
    {'local_model_id': ' model '}, {'local_model_id': 'bad\nmodel'},
    {'local_model_id': 'x'*513}, {'url': 'http://example.invalid'},
    {'request': 'different'}, {'validator': 'other.py'}, {'binary': '/bin/sh'},
    {'workspace': '/tmp'}, {'approval': False},
])
def test_profile_rejects_unregistered_scope(change):
    with pytest.raises(ValueError, match='CODING_PILOT_PROFILE_INVALID'):
        enrollment.parse_profile(json.dumps(profile() | change).encode())


def test_profile_duplicates_and_invalid_bytes():
    raw=json.dumps(profile()).encode()
    assert enrollment.parse_profile(raw)==profile()
    for blob in (b'{}', b'\xff', b'x'*4097,
                 raw[:-1]+b', "pilot":"python-total-v1"}'):
        with pytest.raises(ValueError, match='CODING_PILOT_PROFILE_INVALID'):
            enrollment.parse_profile(blob)


def test_absent_profile_leaves_default_lane_untouched(tmp_path):
    state=tmp_path/'absent-state'
    assert enrollment.operating_pilot(state,require_approval=False,home=tmp_path,
                                      profile_path=tmp_path/'absent')==(None,None)
    assert not state.exists()


def test_user_owned_or_writable_profile_is_not_trusted(tmp_path):
    p=tmp_path/'profile';p.write_text(json.dumps(profile()));p.chmod(0o666)
    with pytest.raises(ValueError,match='CODING_PILOT_PROFILE_UNPROTECTED'):
        enrollment.read_profile(p)


@pytest.fixture
def registered(tmp_path,monkeypatch):
    home=Path.home()
    binary=home/'.local/bin/opencode';binary.parent.mkdir(parents=True)
    binary.write_bytes(b'#!/bin/sh\nexit 1\n');binary.chmod(0o700)
    state=home/'.local/state/rio/execution-bridge';state.mkdir(parents=True,mode=0o700)
    d=profile(hashlib.sha256(binary.read_bytes()).hexdigest())
    monkeypatch.setattr(enrollment,'read_profile',lambda _:d)
    return home,state,binary,d


def test_registration_needs_themis_and_pins_binary(registered):
    home,state,binary,d=registered
    with pytest.raises(ValueError,match='OPENCODE_EXPLICIT_APPROVAL_REQUIRED'):
        enrollment.operating_pilot(state,require_approval=False,home=home)
    assert not (state/'opencode-pilot-jobs').exists()
    binary.write_bytes(b'changed')
    with pytest.raises(ValueError,match='OPENCODE_PIN_INVALID'):
        enrollment.operating_pilot(state,require_approval=True,home=home)
    assert not (state/'opencode-pilot-jobs').exists()


def test_registration_preserves_private_jobs_and_scope(registered):
    home,state,binary,d=registered
    a,jobs=enrollment.operating_pilot(state,require_approval=True,home=home)
    (jobs/'existing').mkdir(mode=0o700)
    b,second=enrollment.operating_pilot(state,require_approval=True,home=home)
    assert a.artifact_sha256==b.artifact_sha256 and second==jobs and (jobs/'existing').is_dir()
    s=Store(state,project='synthetic-coding')
    try:
        cat=Catalog(provider=lambda:{},plugins=PluginSet([register_opencode(s,jobs,a)]))
        assert cat.resolve(REQUEST,None)['name']=='plugin.coding.job'
        assert cat.resolve('Python 다른 프로그램을 구현하라.',None)['coding_unavailable']
    finally:s.close()


def test_registered_fresh_state_is_initialized(registered):
    home,state,_,_=registered
    state.rmdir()
    assert not state.exists()
    runner,jobs=enrollment.operating_pilot(state,require_approval=True,home=home)
    assert runner.request==REQUEST and jobs==state/'opencode-pilot-jobs'
    assert state.stat().st_mode & 0o777 == 0o700
    assert jobs.stat().st_mode & 0o777 == 0o700


def test_registered_unsafe_existing_state_fails_closed(registered):
    home,state,_,_=registered
    state.chmod(0o755)
    with pytest.raises(ValueError,match='PRIVATE_STATE_REQUIRED'):
        enrollment.operating_pilot(state,require_approval=True,home=home)
    assert not (state/'opencode-pilot-jobs').exists()
    assert state.stat().st_mode & 0o777 == 0o755


def test_symlinked_jobroot_fails_closed(registered,tmp_path):
    home,state,_,_=registered
    target=tmp_path/'target';target.mkdir(mode=0o700)
    (state/'opencode-pilot-jobs').symlink_to(target,target_is_directory=True)
    with pytest.raises(ValueError,match='CODING_WORKSPACE_SYMLINK'):
        enrollment.operating_pilot(state,require_approval=True,home=home)
    assert not list(target.iterdir())


@pytest.mark.parametrize('enabled',[False,True])
def test_production_bridge_main_threads_registration_to_serve(tmp_path,registered,monkeypatch,enabled):
    home,state,binary,d=registered
    project=tmp_path/'operator-project';project.mkdir()
    monkeypatch.setattr(enrollment,'read_profile',lambda _:d if enabled else None)
    monkeypatch.setattr(bridge,'load_policy',lambda: {
        'operator_uid':os.getuid(),'core_uid':os.getuid()+1,
        'bridge_socket':str(tmp_path/'private.sock'),'operator_project':str(project)})
    monkeypatch.setattr(sys,'argv',['bridge','--themis'])
    # main() also updates module context; preserve it across tests.
    import rio_core,rio_agent
    for module,keys in ((rio_core,('ROOT','IDENTITY_PATH')),(rio_agent,('ROOT','CONFIG_PATH','DATA_DIR'))):
        for key in keys:monkeypatch.setattr(module,key,getattr(module,key))
    monkeypatch.delenv('RIO_MODEL_ROUTING',raising=False)
    monkeypatch.setenv('RIO_MEMORY_SHADOW_LOG',str(tmp_path/'shadow.jsonl'))
    calls=[]
    monkeypatch.setattr(bridge,'serve',lambda *a,**kw:calls.append((a,kw)))
    bridge.main()
    (args,kw),=calls
    assert args[0]==state and kw['require_approval'] is True
    if enabled:
        assert kw['opencode_runner'].request==REQUEST and kw['opencode_runner'].validator==VALIDATOR
        assert kw['opencode_root']==state/'opencode-pilot-jobs'
    else:
        assert kw['opencode_runner'] is None and kw['opencode_root'] is None
        assert not (state/'opencode-pilot-jobs').exists()
