"""Operator-side PC transport policy. No credentials, network or policy writes."""
import json
import os
from pathlib import Path
import sqlite3
import stat

from core.home.smartthings_pc import PcError, pc_auth_provider, read_private
from .themis_policy import wake_binding
from .types import encoded, fingerprint


BLOCKS = {
    'CLI_CONTROL_DISABLED': '메인 PC의 SmartThings 연결이 이 전원 동작을 허용하지 않아. '
                            '디케 승인만으로는 보낼 수 없어. 전원 명령은 보내지 않았어.',
    'PC_TRANSPORT_UNAVAILABLE': '메인 PC의 전송 정책을 확인하지 못해 승인과 전송을 중단했어.',
}


def wake_scope(target, profile):
    return {'schema_version': 1, 'operator_uid': os.getuid(), 'action': 'pc.wake',
            'target_binding': target, 'provider_binding': fingerprint(profile)}


def power_route(name, target, metadata=None):
    """Snapshot the selected channel into the tool revision, never its paths."""
    try:
        provider, profile = metadata if metadata is not None else pc_auth_provider()
        path = Path.home()/'.config/rio/themis-pc-wake.json'
        if provider == 'pat':
            if os.getenv('RIO_PC_TRANSPORT') is None and (path.exists() or path.is_symlink()):
                return {'mode': 'PC_TRANSPORT_UNAVAILABLE'}  # Never fall through from a scoped CLI policy.
            return {'mode': 'pat'}
        if profile is None:
            enabled = os.getenv('RIO_ST_CLI_CONTROL_ENABLED') == '1'
            return {'mode': 'cli' if enabled else 'CLI_CONTROL_DISABLED',
                    'binding': fingerprint([os.getenv('RIO_ST_CLI_ROOT'), os.getenv('RIO_ST_CLI_SHA256')])}
        scope = wake_scope(target, profile)
        route = {'mode': 'CLI_CONTROL_DISABLED', 'binding': scope['provider_binding']}
        if name != 'pc.wake' or not target or os.getenv('RIO_ST_CLI_CONTROL_ENABLED') == '0':
            return route
        try:
            info = path.lstat()
            if stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1:
                return {'mode': 'PC_TRANSPORT_UNAVAILABLE'}
            policy = json.loads(read_private(path))
        except FileNotFoundError:
            return route
        current = path.lstat()
        if (info.st_dev, info.st_ino, info.st_ctime_ns) != (current.st_dev, current.st_ino, current.st_ctime_ns):
            return {'mode': 'PC_TRANSPORT_UNAVAILABLE'}
        # Strict typed equality. A generic control switch cannot enable this route.
        if encoded(policy) == encoded(scope):
            route['mode'] = 'themis-wake-only'
            # Replacing the opt-in must not revive an old code or standing rule.
            route['generation'] = fingerprint([info.st_dev, info.st_ino, info.st_ctime_ns])
        return route
    except (OSError, PcError, ValueError, TypeError, RecursionError):
        return {'mode': 'PC_TRANSPORT_UNAVAILABLE'}


def changed_power_scope(canonical):
    previous = canonical.get('power_route')
    if not previous:
        return None
    target = wake_binding()
    if not target or target != canonical['target_binding']:
        return 'SCOPE_CHANGED'
    route = power_route(canonical['name'], target)
    if route != previous:
        return route['mode'] if route['mode'] in BLOCKS else 'SCOPE_CHANGED'
    return None


def arm_approved_wake(controller, tool, store, key, progress):
    """Bind one CLI write to the exact consumed Bridge permit and original task."""
    from core.home.smartthings_cli import OfficialCliTransport

    transport = controller.transport
    if (tool['name'] != 'pc.wake' or type(transport) is not OfficialCliTransport
            or transport.control_enabled or not progress):
        return False

    def current():
        target = wake_binding()
        if (not target or target != tool['target_binding'] or fingerprint(controller.binding) != target
                or power_route('pc.wake', target) != tool['power_route']
                or power_route('pc.wake', target, controller.provider_metadata) != tool['power_route']):
            return False
        # Direct, cross-session and remembered consent all consume a permit in
        # the Bridge transaction. A standalone adapter has no such reservation.
        row = store.row("""
            SELECT i.created,i.expires FROM themis_intents i
            JOIN bridge_calls b ON b.request_id=i.id AND b.session_id=i.session
            JOIN calls c ON c.id=b.request_id AND c.task_id=b.task_id
            JOIN themis_events e ON e.id=i.id AND e.digest=i.digest
            LEFT JOIN themis_review_audit a ON a.event_seq=e.seq
            LEFT JOIN themis_rules r ON r.id=a.rule_id
            WHERE i.id=? AND i.state='CONSUMED'
              AND b.name='pc.wake' AND b.args='{}' AND b.revision=? AND b.task_id=?
              AND c.name=b.name AND c.args=b.args AND c.revision=b.revision AND c.phase='PREPARED'
              AND e.actor_uid=? AND e.kind IN ('USER_CONFIRMED','RULE_USED')
              AND ((a.rule_id IS NULL AND e.kind='USER_CONFIRMED')
                OR (r.id IS NOT NULL AND r.revoked IS NULL))
            """, (key, tool['revision'], progress.claim['id'], os.getuid()))
        if not row:
            return False
        if not row['created'] <= store.clock() < row['expires']:
            raise PcError('APPROVAL_EXPIRED')
        return True

    def before_send():
        if not current():
            return False
        progress.attempted('PC_WAKE_CLI')
        return True

    try:
        ready = current()
    except (sqlite3.Error, PcError):
        return False
    if not ready:
        return False
    transport.arm_one_wake(before_send)
    return True
