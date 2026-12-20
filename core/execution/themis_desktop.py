"""Local desktop admission and operator-only view of the approval ledger."""
import os
from pathlib import Path
import re
import secrets
import stat

from .types import encoded, fingerprint, safe_text


def local_display():
    """The pinned NAS launcher accepts only the local operator's Wayland socket."""
    runtime = Path('/run/user')/str(os.getuid())
    name = os.getenv('WAYLAND_DISPLAY','')
    if ('WAYLAND_SOCKET' in os.environ or not re.fullmatch(r'wayland-[0-9]+', name)
            or os.getenv('XDG_RUNTIME_DIR') != str(runtime)):
        raise ValueError('LOCAL_WAYLAND_REQUIRED')
    info = (runtime/name).lstat()
    if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError('LOCAL_WAYLAND_REQUIRED')
    os.environ['GDK_BACKEND'] = 'wayland'


def unlocked(uid):
    """Ask the system bus, never a client-supplied session or environment variable."""
    from gi.repository import Gio, GLib
    bus = Gio.bus_get_sync(Gio.BusType.SYSTEM, None)
    service = 'org.freedesktop.login1'
    def call(path, interface, method, signature, args):
        return bus.call_sync(service, path, interface, method, GLib.Variant(signature, args),
                             None, Gio.DBusCallFlags.NONE, 1000, None).unpack()[0]
    props = 'org.freedesktop.DBus.Properties'
    user = call('/org/freedesktop/login1', service+'.Manager', 'GetUser', '(u)', (uid,))
    sid, path = call(user, props, 'Get', '(ss)', (service+'.User', 'Display'))
    if not sid:
        return False
    info = call(path, props, 'GetAll', '(s)', (service+'.Session',))
    return (info['User'][0] == uid and info['Id'] == sid and info['Seat'][0] and
            info['Active'] is True and info['Remote'] is False and info['LockedHint'] is False
            and info['Type'] == 'wayland')


def check_desktop(pid, uid):
    # The operator account remains trusted. argv is a deployment guard, not a
    # cryptographic identity or protection against a compromised operator UID.
    root = Path(__file__).resolve().parents[2]
    process = Path('/proc') / str(pid)
    launcher = root / 'tools/rio-runtime/nas/rio-themis.py'
    expected = ['/usr/bin/python3', '-I', '-B', str(launcher), 'gui']
    try:
        if (uid != os.getuid() or not re.fullmatch('/opt/rio-core/releases/[a-f0-9]{40}', str(root))
                or process.stat().st_uid != uid
                or (process/'exe').resolve(strict=True) != Path(expected[0]).resolve(strict=True)
                or (process/'cmdline').read_bytes() != os.fsencode(chr(0).join(expected)+chr(0))):
            raise ValueError('DESKTOP_PEER_REQUIRED')
    except OSError:
        raise ValueError('DESKTOP_PEER_REQUIRED') from None
    try:
        if unlocked(uid):
            return
    except Exception:
        raise ValueError('DESKTOP_UNAVAILABLE') from None
    raise ValueError('DESKTOP_LOCKED')


def view(item):
    """Bind the exact reviewed object without returning internal bindings or proofs."""
    canonical = item['canonical']
    raw = encoded(canonical['arguments'])
    redacted = safe_text(raw, 4096) != raw
    return {k: item[k] for k in ('request_id', 'origin_session', 'origin', 'risk', 'expires')} | {
        'title': canonical['name'], 'arguments': None if redacted else canonical['arguments'],
        'original': safe_text(item['original_request'], 180).replace('\n', ' '),
        'eligible': item['rule_scope'] is not None,
        'binding': fingerprint({k: item[k] for k in ('request_id','origin_session','canonical','expires')})}


def snapshot(themis):
    return {'source': themis.source, 'pending': [view(x) for x in themis.pending(None)],
            'rules': [{'id': r['id'], 'decision': r['decision'], 'created': r['created'],
                       'uid': r['scope']['user_uid'], 'same_release': r['scope']['code_revision'] == themis.source}
                      for r in themis.rules()],
            'recent': themis.recent()}


class Desktop:
    """No direct device operations. Never retry a decision after a lost reply."""
    def __init__(self, client, revision):
        self.client, self.revision = client, revision
        self.session = secrets.token_hex(16)

    def request(self, op, **args):
        return self.client.request('gui.'+op, session=self.session, **args)

    def poll(self):
        data = self.request('snapshot')
        if data['source'] != self.revision:
            raise ValueError('THEMIS_RELEASE_CHANGED')
        return data

    def decide(self, item, approve, remember=False, second=None):
        if remember and not item['eligible']:
            raise ValueError('APPROVAL_RULE_NOT_ALLOWED')
        if approve and item['arguments'] is None:
            raise ValueError('REVIEW_REDACTED')
        key = item['request_id']
        proof = second or self.request('review', request_id=key)
        if proof['item'] != item or proof['phase'] != ('second' if second else 'first'):
            raise ValueError('APPROVAL_SCOPE_CHANGED')
        choice = ('always' if remember else 'once') if approve else ('deny_always' if remember else 'deny')
        return self.request('decide', origin_session=item['origin_session'], request_id=key,
                            digest=proof['digest'], nonce=proof['nonce'], choice=choice)

    def revoke(self, rule_id):
        return self.request('revoke', rule_id=rule_id)


def challenge(item):
    return {'item': view(item), **{k: item[k] for k in ('digest', 'nonce', 'phase')}}
