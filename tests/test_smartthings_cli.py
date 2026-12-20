"""All CLI adapter tests are hermetic: no Docker/HTTP or real credential reads."""
import hashlib
import json
import os
from pathlib import Path
import subprocess
from types import SimpleNamespace

import pytest

from core.home.smartthings_cli import OfficialCliTransport
from core.home.smartthings_pc import PcController, PcError, WakeLedger

DEVICE = "12345678-1234-4234-8234-123456789abc"
BINDING = {"device_id": DEVICE, "label": "컴퓨터", "component": "main",
           "confirmed_pc_virtual_switch": True, "pc_host": "192.0.2.129"}


@pytest.fixture
def root(tmp_path):
    base = tmp_path / "private"
    base.mkdir(mode=0o700)
    for name in ("cli-config", "cli-cache", "cli-data", "cli-state"):
        (base / name).mkdir(mode=0o700)
    cred = base / "cli-data/@smartthings/cli"
    cred.mkdir(parents=True)
    cred.chmod(0o700)
    cred.parent.chmod(0o700)
    (cred / "credentials.json").write_text('{"placeholder":"FAKE_ONLY"}')
    (cred / "credentials.json").chmod(0o600)
    binary = base / "official-cli-2.1.2"
    binary.mkdir()
    (binary / "smartthings").write_bytes(b"fake cli executable")
    (binary / "smartthings").chmod(0o755)
    return base


def digest(root):
    return hashlib.sha256((root / "official-cli-2.1.2/smartthings").read_bytes()).hexdigest()


class FakeRunner:
    def __init__(self, *, exit_code=0):
        self.calls = []
        self.exit_code = exit_code

    def __call__(self, args, **kwargs):
        self.calls.append((args, kwargs))
        out = [s for s in args if s.startswith("type=bind,src=") and s.endswith(",dst=/out")]
        assert len(out) == 1
        folder = Path(out[0].split("src=", 1)[1].rsplit(",dst=/out", 1)[0])
        if "devices:status" in args:
            result = {"components":{"main":{"switch":{"switch":{"value":"off","timestamp":"t"}}}}}
        else:
            result = {"deviceId": DEVICE, "label": "컴퓨터",
                      "components":[{"id":"main","capabilities":[{"id":"switch"}]}]}
        (folder / "result.json").write_text(json.dumps(result))
        return subprocess.CompletedProcess(args, self.exit_code, stdout=b"SECRET!", stderr=b"NEVER_LOG")


def test_cli_read_only_observation_and_isolation(root, tmp_path):
    runner = FakeRunner()
    transport = OfficialCliTransport(BINDING, root=root, expected_sha256=digest(root), runner=runner)
    controller = PcController(BINDING, transport, tmp_path / "ledger.db", lambda _: False)
    value = controller.observe()
    assert value["switch"] == "off" and value["pc_ssh_reachable"] is False
    assert len(runner.calls) == 2
    args = runner.calls[0][0]
    for flag in ("--read-only", "--cap-drop", "--security-opt", "--pull", "never", "--log-driver"):
        assert flag in args
    assert args[-4:] == [DEVICE, "--json", "--output", "/out/result.json"]
    assert b"SECRET" not in str(value).encode()
    assert not list(root.glob(".rio-st-cli-*"))


def test_cli_readonly_never_sends_control_or_reserves(root, tmp_path):
    runner = FakeRunner()
    transport = OfficialCliTransport(BINDING, root=root, expected_sha256=digest(root), runner=runner)
    path = tmp_path / "ledger.db"
    controller = PcController(BINDING, transport, path, lambda _: False)
    value = controller.wake()
    assert value["result"] == "REJECTED" and value["commands_sent"] == 0
    assert value["code"] == "CLI_CONTROL_DISABLED"
    assert len(runner.calls) == 2
    with WakeLedger(path) as ledger:
        assert ledger.db.execute("SELECT COUNT(*) FROM wake_requests").fetchone()[0] == 0
    with pytest.raises(PcError, match="CLI_CONTROL_DISABLED"):
        transport.on()


def test_opt_in_command_is_unknown_without_backend_receipt_and_never_retried(root, tmp_path):
    runner = FakeRunner()
    transport = OfficialCliTransport(BINDING, root=root, expected_sha256=digest(root),
                                     control_enabled=True, runner=runner)
    path = tmp_path / "ledger.db"
    controller = PcController(BINDING, transport, path, lambda _: False)
    result = controller.wake()
    assert result["result"] == "UNKNOWN" and result["commands_sent"] == 1
    assert len(runner.calls) == 3
    assert runner.calls[-1][0][-3:] == [ "devices:commands", DEVICE, "main:switch:on"]
    with WakeLedger(path) as ledger:
        assert ledger.db.execute("SELECT state FROM wake_requests").fetchone()[0] == "UNKNOWN"
    result2 = controller.wake()
    assert result2["result"] == "PENDING_DO_NOT_RETRY"
    assert len(runner.calls) == 5  # two subsequent reads only, no extra command


def test_bad_cli_hash_and_credentials_permissions_fail_closed(root):
    runner = FakeRunner()
    with pytest.raises(PcError, match="CLI_BINARY_CHANGED"):
        OfficialCliTransport(BINDING, root=root, expected_sha256="0"*64, runner=runner)
    creds = root / "cli-data/@smartthings/cli/credentials.json"
    creds.chmod(0o644)
    with pytest.raises(PcError, match="CLI_CREDENTIALS_UNSAFE"):
        OfficialCliTransport(BINDING, root=root, expected_sha256=digest(root), runner=runner)
    assert runner.calls == []


def test_cli_failure_never_reports_success_or_secrets(root, tmp_path):
    runner = FakeRunner(exit_code=1)
    transport = OfficialCliTransport(BINDING, root=root, expected_sha256=digest(root), runner=runner)
    with pytest.raises(PcError, match="^CLI_RUN_FAILED$") as error:
        transport.verify_target()
    assert "SECRET" not in str(error.value)


def test_cli_commands_are_strict_and_control_gate_is_explicit(root):
    runner = FakeRunner()
    transport = OfficialCliTransport(BINDING, root=root, expected_sha256=digest(root), runner=runner)
    for kwargs in ({"suffix":"/foobar"}, {"suffix":"/commands", "command":"reset"},
                   {"suffix":"/commands"}, {"suffix":"/status", "on":True}):
        with pytest.raises(PcError):
            transport.request(**kwargs)
    assert runner.calls == []


def test_private_operator_selection_uses_cli_without_pat(root, tmp_path, monkeypatch):
    import core.home.smartthings_pc as pc
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('RIO_PC_TRANSPORT', raising=False)
    monkeypatch.setattr(pc, 'load_binding', lambda path: BINDING)
    settings = tmp_path / '.config/rio'
    settings.mkdir(parents=True)
    settings.chmod(0o700)
    chosen = settings / 'pc-auth-provider.json'
    chosen.write_text(json.dumps({'schema_version': 1, 'provider': 'oauth-cli',
                                 'cli_root': str(root), 'cli_sha256': digest(root)}))
    chosen.chmod(0o600)
    instance = pc.controller_from_environment()
    assert isinstance(instance.transport, OfficialCliTransport)
    assert instance.transport.control_enabled is False


def test_operator_selection_rejects_extra_fields_or_exposed_file(root, tmp_path, monkeypatch):
    import core.home.smartthings_pc as pc
    monkeypatch.setenv('HOME', str(tmp_path))
    monkeypatch.delenv('RIO_PC_TRANSPORT', raising=False)
    monkeypatch.setattr(pc, 'load_binding', lambda path: BINDING)
    settings = tmp_path / '.config/rio'
    settings.mkdir(parents=True)
    settings.chmod(0o700)
    chosen = settings / 'pc-auth-provider.json'
    profile = {'schema_version': 1, 'provider': 'oauth-cli',
               'cli_root': str(root), 'cli_sha256': digest(root)}
    chosen.write_text(json.dumps(dict(profile, accidental_control=True)))
    chosen.chmod(0o600)
    with pytest.raises(PcError, match='INVALID_AUTH_PROVIDER'):
        pc.controller_from_environment()
    chosen.write_text(json.dumps(profile))
    chosen.chmod(0o644)
    with pytest.raises(PcError, match='PRIVATE_FILE_REQUIRED'):
        pc.controller_from_environment()


def test_timeout_cleanup_uses_injected_runner_and_never_retries_command(root):
    calls=[]
    def runner(args,**kwargs):
        calls.append(args)
        if args[:2]==['docker','run']:
            raise subprocess.TimeoutExpired(args,30)
        return subprocess.CompletedProcess(args,0)
    transport=OfficialCliTransport(BINDING,root=root,expected_sha256=digest(root),control_enabled=True,runner=runner)
    with pytest.raises(PcError,match='CLI_TIMEOUT'):
        transport.request('/commands',command='on')
    assert len(calls)==2
    assert calls[0][-3:]==['devices:commands',DEVICE,'main:switch:on']
    assert calls[1][:3]==['docker','rm','-f']


@pytest.fixture
def broker(root, tmp_path, monkeypatch):
    """Real Themis, controller and CLI argv builder. No subprocess or socket I/O."""
    from core.execution.bridge import Bridge
    from core.execution.catalog import Catalog
    from core.execution.pc_power import wake_scope
    from core.execution.store import Store
    from core.execution.types import fingerprint, spec
    from core.home import smartthings_pc as pc

    monkeypatch.setenv('HOME', str(tmp_path))
    for var in ('RIO_PC_TRANSPORT', 'RIO_PC_TARGET_FILE', 'RIO_PC_WAKE_LEDGER',
                'RIO_ST_CLI_CONTROL_ENABLED', 'RIO_SMARTTHINGS_TOKEN_FILE'):
        monkeypatch.delenv(var, raising=False)
    config = tmp_path/'.config/rio'
    config.mkdir(mode=0o700, parents=True)
    binding = dict(BINDING, enabled=True, schema_version=1)
    profile = dict(schema_version=1, provider='oauth-cli', cli_root=str(root), cli_sha256=digest(root))
    policy = config/'themis-pc-wake.json'
    def write(path, value):
        path.write_text(json.dumps(value))
        path.chmod(0o600)
    write(config/'smartthings-pc.json', binding)
    write(config/'pc-auth-provider.json', profile)
    s = SimpleNamespace(now=1000, runner=FakeRunner(), controllers=[], config=config, policy=policy,
                        binding=binding, profile=profile, scope=wake_scope(fingerprint(binding), profile),
                        write=write, probe=lambda _: False)
    s.enable = lambda: write(policy, s.scope)
    s.commands = lambda: [args[-3:] for args, _ in s.runner.calls if 'devices:commands' in args]
    actual = pc.controller_from_environment
    def factory():
        controller = actual()
        assert isinstance(controller.transport, OfficialCliTransport)
        assert controller.transport.control_enabled is False
        controller.transport.runner = s.runner
        controller.probe = s.probe
        s.controllers.append(controller)
        return controller
    monkeypatch.setattr(pc, 'controller_from_environment', factory)
    s.store = Store(tmp_path/'operator', clock=lambda: s.now)
    s.catalog = Catalog(provider=lambda: {'pc.status': spec('pc.status', 'PC', 'read')})
    s.app = Bridge(s.store, catalog=s.catalog, require_approval=True)
    s.op = lambda op, session='b'*32, **kw: s.app.approval_dispatch(dict(op=op, session=session, **kw),
                                                   os.getuid(), interactive=True)
    s.direct = lambda key: s.op('direct_wake', request_id=key, original_request='메인 PC 켜줘')['result']
    def propose(key, action='on'):
        name = {'on':'pc.wake', 'off':'pc.shutdown', 'status':'pc.status'}[action]
        return s.app.dispatch(dict(op='call', session='a'*32, request_id=key, name=name, args={},
                                   revision=s.catalog.describe(name)['revision'],
                                   original_request='/pc '+action))['result']
    s.propose = propose
    s.decide = lambda p, choice='once': s.op('decide', request_id=p['request_id'],
        origin_session=p['origin_session'], digest=p['digest'], nonce=p['nonce'], choice=choice)['result']
    try:
        yield s
    finally:
        s.store.close()


def test_read_only_route_reports_block_before_prompt_on_both_paths(broker, monkeypatch):
    s = broker
    monkeypatch.setenv('RIO_ST_CLI_CONTROL_ENABLED','1')  # No implicit private-profile grant.
    for key, request in [('via_core_01', s.propose), ('via_console_01', s.direct)]:
        blocked = request(key)
        assert blocked['status'] == 'REJECTED' and blocked['code'] == 'CLI_CONTROL_DISABLED'
        assert blocked['evidence']['commands_sent'] == 0 and not blocked['evidence']['approval_pending']
        assert s.op('lookup', request_id=key) == blocked
        with pytest.raises(ValueError, match='CLI_CONTROL_DISABLED'):
            s.op('review', request_id=key)
    assert not s.op('inbox') and not s.op('rules') and not s.runner.calls
    assert [r['kind'] for r in s.store.rows('SELECT kind FROM themis_events')] == ['CLI_CONTROL_DISABLED'] * 2
    status = s.propose('status_request', 'status')
    assert status['status'] == 'OBSERVED' and '읽기 전용' in status['message']
    assert status['evidence']['wake_policy'] == 'CLI_CONTROL_DISABLED' and not s.commands()
    s.enable()
    assert s.direct('via_console_01')['code'] == 'CLI_CONTROL_DISABLED'
    assert not s.op('inbox') and not s.commands()


@pytest.mark.parametrize('change', ['action','operator_uid','target_binding','provider_binding',
                                   'extra','world_readable','disabled','invalid'])
def test_scoped_transport_fails_closed(broker, monkeypatch, change):
    s = broker
    if change in ('action','operator_uid','target_binding','provider_binding','extra'):
        s.scope[change] = os.getuid()+1 if change == 'operator_uid' else 'other'
    s.enable()
    if change == 'world_readable': s.policy.chmod(0o644)
    if change == 'disabled': monkeypatch.setenv('RIO_ST_CLI_CONTROL_ENABLED','0')
    if change == 'invalid': s.policy.write_text('broken')
    result = s.direct('blocked_policy')
    assert result['status'] == 'REJECTED' and result['evidence']['commands_sent'] == 0
    assert not s.op('rules') and not s.op('inbox') and not s.runner.calls


def test_only_reviewed_cross_session_wake_passes_cli_boundary_once(broker):
    s = broker
    s.enable()
    assert s.propose('shutdown_01', 'off')['code'] == 'CLI_CONTROL_DISABLED'
    assert s.propose('wake_01_test')['code'] == 'USER_APPROVAL_REQUIRED'
    p = s.op('review', request_id='wake_01_test')
    assert p['origin_session'] == 'a'*32 and p['rule_scope'] is None and not s.runner.calls
    with pytest.raises(ValueError, match='APPROVAL_RULE_NOT_ALLOWED'): s.decide(p, 'always')
    assert not s.runner.calls
    result = s.decide(p)
    assert result['status'] == 'UNKNOWN' and result['evidence']['commands_sent'] == 1
    assert s.commands() == [['devices:commands', DEVICE, 'main:switch:on']]
    assert s.decide(p)['status'] == 'UNKNOWN'
    assert s.propose('wake_01_test')['status'] == 'UNKNOWN'
    assert s.propose('wake_02_test')['code'] == 'USER_APPROVAL_REQUIRED'
    assert s.decide(s.op('review', request_id='wake_02_test'))['code'] == 'PENDING_DO_NOT_RETRY'
    assert len(s.commands()) == 1 and not s.op('rules')
    assert s.store.row("SELECT COUNT(*) n FROM call_phases WHERE phase='ATTEMPTED'")['n'] == 1
    for method in ('off', 'on'):
        with pytest.raises(PcError, match='CLI_CONTROL_DISABLED'):
            getattr(s.controllers[0].transport, method)()
    assert len(s.commands()) == 1


@pytest.mark.parametrize('change', ['policy', 'target', 'profile', 'expired'])
def test_transport_rechecks_after_reads_before_cli_write(broker, change):
    s = broker
    s.enable()
    def change_during_read(_):
        if change == 'policy': s.policy.unlink()
        if change == 'target': s.write(s.config/'smartthings-pc.json', dict(s.binding, pc_host='192.0.2.20'))
        if change == 'profile': s.write(s.config/'pc-auth-provider.json', dict(s.profile, cli_sha256='1'*64))
        if change == 'expired': s.now += 120
        return False
    s.probe = change_during_read
    assert s.direct('mid_read_change')['code'] == 'USER_APPROVAL_REQUIRED'
    p = s.op('review', request_id='mid_read_change')
    blocked = s.decide(p)
    assert blocked['status'] == 'REJECTED' and blocked['evidence']['commands_sent'] == 0
    assert blocked['code'] == ('APPROVAL_EXPIRED' if change == 'expired' else 'PC_WAKE_SCOPE_CHANGED')
    assert len(s.runner.calls) == 2 and not s.commands()
    assert not s.store.rows("SELECT * FROM call_phases WHERE phase='ATTEMPTED'")
    assert s.decide(p) == blocked and not s.commands()


def test_direct_rule_revocation_and_transport_revocation_are_independent(broker):
    s = broker
    s.enable()
    s.probe = lambda _: True
    assert s.direct('direct_first')['code'] == 'USER_APPROVAL_REQUIRED'
    assert s.decide(s.op('review', request_id='direct_first'), 'always')['code'] == 'ALREADY_REACHABLE'
    rule, = s.op('rules')
    assert not s.commands()
    assert s.propose('not_direct')['code'] == 'USER_APPROVAL_REQUIRED'
    s.probe = lambda _: False
    assert s.direct('direct_third')['status'] == 'UNKNOWN' and len(s.commands()) == 1
    assert s.op('revoke', rule_id=rule['id'])['revoked']
    assert s.direct('direct_fourth')['code'] == 'USER_APPROVAL_REQUIRED'
    s.policy.unlink()
    assert s.direct('direct_fifth')['code'] == 'CLI_CONTROL_DISABLED'
    assert s.op('inbox') == []
    assert s.op('lookup', request_id='direct_fourth')['code'] == 'CLI_CONTROL_DISABLED'
    assert len(s.commands()) == 1


def test_replacing_transport_policy_cannot_revive_old_challenge_or_auto_grant(broker):
    s = broker
    s.enable()
    s.probe = lambda _: True
    s.direct('create_old_rule')
    s.decide(s.op('review', request_id='create_old_rule'), 'always')
    s.propose('foreign_request')
    p = s.op('review', request_id='foreign_request')
    s.policy.rename(s.config/'retired-policy.json')
    s.enable()  # Same contents, distinct policy generation. No intermediate check.
    with pytest.raises(ValueError, match='APPROVAL_SCOPE_CHANGED'): s.decide(p)
    assert s.op('lookup', request_id='foreign_request')['code'] == 'APPROVAL_SCOPE_CHANGED'
    assert s.direct('new_generation')['code'] == 'USER_APPROVAL_REQUIRED'
    assert not s.commands()


def test_missing_private_profile_does_not_switch_a_scoped_wake_to_pat(broker):
    s = broker
    s.enable()
    (s.config/'pc-auth-provider.json').unlink()
    assert s.direct('no_profile')['code'] == 'PC_TRANSPORT_UNAVAILABLE'
    assert not s.op('inbox') and not s.runner.calls


def test_unprotected_adapter_has_no_consumed_permit_even_with_matching_policy(broker):
    from core.execution.bridge import Bridge
    s = broker
    s.enable()
    s.app = Bridge(s.store, catalog=s.catalog, require_approval=False)
    result = s.propose('no_consent_01')
    assert result['status'] == 'REJECTED' and result['evidence']['commands_sent'] == 0
    assert not s.runner.calls


def test_console_distinguishes_transport_denial_and_incomplete_code(broker, monkeypatch):
    from core.execution.themis_client import ApprovalConsole
    s = broker
    output = []
    peer = SimpleNamespace(request=lambda op, **kw: s.op(op, **kw))
    console = ApprovalConsole(peer, output=lambda *parts: output.append(' '.join(parts)))
    monkeypatch.setattr('sys.stdin.isatty', lambda: True)
    s.propose('disabled_pc')
    console.handle('/approve disabled_pc', 'b'*32)
    assert 'SmartThings' in output[-1] and console.armed is None
    s.enable()
    s.propose('ready_pc')
    console.handle('/approve ready_pc', 'b'*32)
    prefix = console.armed[1]['nonce'][:4]
    console.handle('/confirm '+prefix, 'b'*32)
    assert '확인 코드' in output[-1] and console.armed is None
    assert not s.runner.calls and not s.op('rules')
