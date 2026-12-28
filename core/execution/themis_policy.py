"""Approval classes defined by trusted tool contracts and ingress."""
from .types import SENSITIVE, fingerprint


APPROVAL_TTL = 120
READ_TOOLS = frozenset({
    'pc.status', 'core.status', 'service.status', 'disk.status', 'home.status',
    'home.smartthings', 'dubbing.health', 'browser.status', 'web.search',
    'spotify.control', 'spotify.timer.status', 'registry.search', 'registry.describe',
})

SERVICE_TARGETS = {
    'core': ('rio-execution-isolated.service', False),
    'bridge': ('rio-execution-bridge.service', False),
    'llm': ('rio-llm.service', True),
    'memory': ('rio-memory.service', False),
}


def approval_class(catalog, tool, args):
    name = tool['name']
    if catalog.effect(tool, args) == 'read':
        return 'read' if name in READ_TOOLS else 'blocked'
    if name == 'pc.wake' and args == {}:
        return 'low'
    # Compatibility commands are opaque at this boundary. Require the same
    # two-step review as destructive, permission-changing and publishing actions.
    if tool.get('approval') == 'reconfirm' or name.startswith(('legacy.', 'delete.', 'permissions.', 'publish.')):
        return 'reconfirm'
    if name.rsplit('.', 1)[-1] in {'delete', 'purge', 'chmod', 'chown', 'grant', 'revoke', 'publish', 'share',
                                   'permanent_delete', 'permission_change', 'external_publish'}:
        return 'reconfirm'
    return 'once'


def direct_rule_scope(canonical, origin):
    if (origin['path'] != 'rio-main' or canonical['risk'] != 'low'
            or not canonical['target_binding']):
        return None
    return {'user_uid': origin['user_uid'], 'path': origin['path'], 'action': 'pc.wake',
            'target': 'main-pc', 'arguments': canonical['arguments'],
            'target_binding': canonical['target_binding'], 'revision': canonical['revision'],
            'code_revision': canonical['code_revision']}


def wake_binding():
    import os
    from pathlib import Path
    from core.home.smartthings_pc import load_binding, PcError

    path = Path(os.getenv('RIO_PC_TARGET_FILE', str(Path.home()/'.config/rio/smartthings-pc.json')))
    try:
        return fingerprint(load_binding(path))
    except (OSError, ValueError, TypeError, PcError):
        return None


def check_public_read(name, args):
    if name in {'web.search', 'registry.search', 'registry.describe'} and any(
            SENSITIVE.search(value) for value in args.values() if isinstance(value, str)):
        raise ValueError('PRIVATE_READ_FORBIDDEN')
