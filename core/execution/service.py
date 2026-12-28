"""Single persistent user service; JSON IPC is local-only and bounded."""
from __future__ import annotations

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import signal
import socket
import socketserver
import stat
import struct
import sys
import threading
import time
import uuid

from core.product_version import PRODUCT_VERSION

from .engine import Task
from .lifecycle import lifecycle_mode
from .platform_state import exclusive_lock, state_root
from .proactive import Suggestions
from .store import Store, private_directory
from .types import encoded, source_revision


class Application:
    def __init__(self, store, task=None, suggestions=None, *, wake_receipts=None):
        self.store = store
        self.wake_receipts = wake_receipts
        self.task = task or Task(store)
        self.suggestions = suggestions or Suggestions(store)
        self.presence = {}
        self.presence_lock = threading.RLock()
        self.source_revision = source_revision()

    def dispatch(self, data):
        if not isinstance(data, dict):
            raise ValueError('INVALID_REQUEST')
        op = data.get('op')
        fields = {
            'health': set(), 'catalog.list': {'search'}, 'catalog.describe': {'name'},
            'session.open': {'session'}, 'session.clear': {'session'},
            'task.submit': {'session', 'request'}, 'task.status': {'session', 'id'},
            'task.pause': {'session', 'id'}, 'task.resume': {'session', 'id'},
            'task.cancel': {'session', 'id'}, 'task.steer': {'session', 'id', 'request'},
            'task.events': {'session', 'after'}, 'tool.status': {'session', 'request_id'},
            'task.media_display': {'session', 'ids'},
            'tool.history': {'session', 'request_id'},
            'session.presence': {'session', 'client', 'busy', 'voice_ready', 'user_input'},
            'session.detach': {'session', 'client'},
            'suggestions.list': {'session'}, 'suggestions.claim': {'session', 'client', 'mode'},
            'suggestions.delivered': {'session', 'id', 'audio_ok', 'mode'},
            'interests.list': {'session'}, 'interests.update': {'session', 'id', 'action'},
            'work.recall': {'session', 'query', 'history'},
            'work.recipe': {'session', 'receipt_id'},
            'agency.ingest': {'kind', 'text', 'event_id', 'project'},
        }
        if op not in fields or set(data) - {'op'} - fields[op]:
            raise ValueError('PUBLIC_OPERATION_FORBIDDEN')
        if op == 'health':
            return {'ready': self.store.executor_valid() and not self.task.stopping.is_set(), 'version': 1, 'automatic_build': False, 'direct_docker': False,
                    'process_uid': os.geteuid() if os.name != 'nt' else None,
                    'docker_socket_access': os.name != 'nt' and os.access('/var/run/docker.sock', os.R_OK | os.W_OK),
                    'isolation_audit':getattr(self,'isolation_audit',None),
                    'executor_token': self.task.executor_token,
                    'source_revision': self.source_revision}
        if op == 'catalog.list':
            search = data.get('search', '')
            if not isinstance(search, str) or len(search) > 200:
                raise ValueError('INVALID_SEARCH')
            return self.task.catalog.list(search)
        if op == 'catalog.describe':
            return self.task.catalog.describe(data['name'])
        if op == 'agency.ingest':
            if 'project' in data and data['project'] != self.store.project:
                raise ValueError('AGENCY_PROJECT_MISMATCH')
            return self.suggestions.ingest(data['kind'], data['text'], data['event_id'])
        session = data.get('session')
        if op == 'session.open' and session is None:
            session = uuid.uuid4().hex
        if not isinstance(session, str) or not re.fullmatch(r'[a-f0-9]{32}', session):
            raise ValueError('INVALID_SESSION')
        if op == 'task.media_display':
            # A display cannot create a session or reconcile another receipt.
            # Both scopes are checked against existing rows in the query.
            from .media_status import core_display
            return core_display(self.store,self.task.adapters,session,data.get('ids'))
        # These operations require session authority, not a reconstruction of
        # dialogue history. The check includes empty polls and create-on-use.
        project = self.store.session_project(session)
        if op == 'session.open':
            pending = self.store.rows("SELECT id,state,request FROM tasks WHERE session_id=? AND project=? AND state NOT IN ('COMPLETED','FAILED','CANCELLED') ORDER BY created DESC LIMIT 10", (session,self.store.project))
            cursor = self.store.row('SELECT COALESCE(MAX(seq),0) AS n FROM events WHERE session_id=?', (session,))['n']
            return {'session': session, 'pending': pending, 'cursor': cursor}
        if op == 'session.clear':
            # Clearing context does not erase authority or unresolved effects.
            with self.store.transaction() as db:
                db.execute("UPDATE sessions SET messages='[]',summary='',browser='{}',scope='' WHERE id=?", (session,))
            self.store.event(session, None, 'SESSION_CLEARED', {})
            return {'cleared': True, 'task_history_preserved': True}
        if op == 'task.submit':
            return self.task.submit(session, data['request'])
        if op == 'work.recipe':
            from work_memory import WorkJournal
            from .recipes import lookup, render
            with WorkJournal.read_from_store(self.store) as journal:
                result = lookup(journal, self.task.catalog, project=project,
                                receipt_id=data.get('receipt_id'), now=self.store.clock())
                return {**result, 'text': render(result)}
        if op == 'work.recall':
            from work_memory import WorkJournal
            query = data.get('query', '')
            history = data.get('history', False)
            if not isinstance(query, str) or len(query) > 400 or type(history) is not bool:
                raise ValueError('INVALID_WORK_QUERY')
            with WorkJournal.read_from_store(self.store) as journal:
                result = journal.recall(
                    query, authorized_project=project, include_history=history,
                ).as_dict()
                result["pending"] = journal.pending_count(authorized_project=project)
            return result
        if op == 'task.status':
            if self.wake_receipts:
                self.wake_receipts.poll(session, data.get('id'))
            return self.task.status(session, data.get('id'))
        if op in {'task.pause', 'task.resume', 'task.cancel'}:
            return getattr(self.task, op.split('.')[1])(session, data.get('id'))
        if op == 'task.steer':
            return self.task.steer(session, data['id'], data['request'])
        if op == 'task.events':
            after = data.get('after', 0)
            if type(after) is not int or after < 0:
                raise ValueError('INVALID_CURSOR')
            if self.wake_receipts:
                self.wake_receipts.poll(session)
            return self.task.events(session, after)
        if op == 'tool.status':
            return self.task.runner.status(data['request_id'], session).public()
        if op == 'tool.history':
            return self.task.runner.history(data['request_id'], session)
        if op.startswith('session.'):
            client = data.get('client')
            if not isinstance(client, str) or not re.fullmatch(r'[a-f0-9]{32}', client):
                raise ValueError('INVALID_CLIENT')
            with self.presence_lock:
                if op == 'session.detach':
                    self.presence.pop((session, client), None)
                    return {'detached': True}
                if any(type(data.get(k)) is not bool for k in ('busy', 'voice_ready', 'user_input')):
                    raise ValueError('INVALID_PRESENCE')
                now = self.store.clock()
                prior = self.presence.get((session, client), {})
                self.presence[(session, client)] = {'heartbeat': now, 'busy': data['busy'], 'voice_ready': data['voice_ready'],
                                                     'last_user': now if data['user_input'] else prior.get('last_user', 0)}
                return {'present': True}
        if op == 'suggestions.list':
            return self.suggestions.listing(session)
        if op == 'suggestions.claim':
            with self.presence_lock:
                presence = self.presence.get((session, data['client']))
                mode = data.get('mode', 'voice')
                if mode not in {'text', 'voice'}:
                    raise ValueError('INVALID_DELIVERY_MODE')
                now=self.store.clock()
                # Foreground work and any live responding/speaking connection
                # take priority, including work detached from its terminal.
                if (any(p.get('busy') and 0<=now-p.get('heartbeat',0)<=5 for p in self.presence.values())
                        or self.store.row("SELECT id FROM tasks WHERE state IN ('QUEUED','RUNNING') LIMIT 1")
                        or self.store.row("SELECT id FROM calls WHERE state='IN_FLIGHT' LIMIT 1")):
                    return None
                return self.suggestions.claim_voice(session, presence) if mode == 'voice' else self.suggestions.claim_text(session, presence)
        if op == 'suggestions.delivered':
            if type(data['audio_ok']) is not bool:
                raise ValueError('INVALID_DELIVERY_RESULT')
            visible = self.store.row('SELECT suggestions.id FROM suggestions LEFT JOIN tasks ON tasks.id=suggestions.task_id WHERE suggestions.id=? AND ((tasks.session_id=? AND tasks.project=?) OR (suggestions.task_id LIKE ? AND suggestions.project=?))', (data['id'], session,self.store.project, 'event:%',self.store.project))
            if not visible:
                raise ValueError('SUGGESTION_NOT_FOUND')
            self.store.event(session, None, 'SUGGESTION_AUDIO_RESULT', {'id': data['id'], 'audio_ok': data['audio_ok'], 'mode': data.get('mode', 'voice')})
            return {'recorded': True, 'physical_speaker_confirmation': False}
        if op == 'interests.list':
            return self.suggestions.interests(session)
        if op == 'interests.update':
            return self.suggestions.interests(session, data['id'], data['action'])
        raise ValueError('INVALID_REQUEST')


class LocalApplication(Application):
    """Explicit standalone IPC policy; disabled capabilities never reach adapters."""

    def dispatch(self, data):
        op = data.get('op') if isinstance(data, dict) else None
        if op == 'health' and set(data) == {'op'}:
            return {'ready': self.store.executor_valid() and not self.task.stopping.is_set(),
                    'version': 1, 'executor_token': self.task.executor_token,
                    'source_revision': self.source_revision, 'transport': 'stdio',
                    'profile': 'standalone', 'lifecycle': self.store.lifecycle,
                    'direct_docker': False, 'automatic_build': False}
        if not isinstance(op, str) or op not in {
            'catalog.list', 'catalog.describe', 'session.open', 'session.clear',
            'task.submit', 'task.status', 'task.pause', 'task.resume', 'task.cancel',
            'task.steer', 'task.events', 'tool.status', 'tool.history', 'work.recall', 'work.recipe',
        }:
            raise ValueError('PUBLIC_OPERATION_FORBIDDEN')
        return super().dispatch(data)


REQUEST_LIMIT = 65536
RESPONSE_LIMIT = 524288


def _error_frame(error):
    code = str(error) if isinstance(error, ValueError) and re.fullmatch('[A-Z_]{1,80}', str(error)) else 'REQUEST_FAILED'
    return (encoded({'ok': False, 'code': code}) + '\n').encode()


def response_frame(dispatch, raw):
    try:
        if len(raw) > REQUEST_LIMIT or not raw.endswith(b'\n'):
            raise ValueError('REQUEST_LIMIT')
        frame = (encoded({'ok': True, 'result': dispatch(json.loads(raw))}) + '\n').encode()
        if len(frame) > RESPONSE_LIMIT:
            raise ValueError('RESPONSE_LIMIT')
        return frame
    except Exception as error:
        return _error_frame(error)


def serve(root, path, *, application=None, proactive=True, peer_uid=None):
    if os.name == 'nt':
        raise ValueError('WINDOWS_CORE_REQUIRES_STDIO')
    os.umask(0o077)
    root = private_directory(root)
    path = Path(path)
    if peer_uid is None:
        private_directory(path.parent)
    else:
        if not hasattr(socket,'SO_PEERCRED'):raise ValueError('PEER_CREDENTIALS_REQUIRED')
        info=path.parent.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o022:
            raise ValueError('PEER_DIRECTORY_UNSAFE')
    with exclusive_lock(root/'service.lock', blocking=False):
        _serve_unix(root, path, application, proactive, peer_uid)


def _serve_unix(root, path, application, proactive, peer_uid):
    class CoreServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        daemon_threads = True
        block_on_close = False

    store = application.store if application else Store(root, lifecycle=lifecycle_mode())
    app = application or Application(store)
    store.interrupted()
    if path.exists() or path.is_symlink():
        info = path.lstat()
        if not stat.S_ISSOCK(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) not in ({0o600} if peer_uid is None else {0o600,0o660}):
            raise ValueError('SOCKET_ALREADY_EXISTS')
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as test:
            try:
                test.connect(str(path))
            except ConnectionRefusedError:
                path.unlink()
            else:
                raise ValueError('SOCKET_ALREADY_EXISTS')

    class Handler(socketserver.StreamRequestHandler):
        def handle(self):
            self.request.settimeout(8)
            try:
                if hasattr(socket, 'SO_PEERCRED'):
                    _, uid, _ = struct.unpack('3i', self.request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))
                    if uid != (os.getuid() if peer_uid is None else peer_uid):
                        raise ValueError('LOCAL_OWNER_REQUIRED')
                frame = response_frame(app.dispatch, self.rfile.readline(REQUEST_LIMIT+1))
            except Exception as error:
                frame = _error_frame(error)
            try:
                self.wfile.write(frame)
            except OSError:
                pass

    server = CoreServer(str(path), Handler)
    path.chmod(0o600)
    if peer_uid is not None:
        from .peers import grant_socket
        grant_socket(path,peer_uid)
    worker = threading.Thread(target=app.task.loop, daemon=True)
    worker.start()
    def watch():
        while not app.task.stopping.wait(1):
            # Foreground work wins. No model or search for unchanged state.
            if app.store.row("SELECT id FROM tasks WHERE state IN ('RUNNING','QUEUED') LIMIT 1"):
                continue
            try:
                app.suggestions.tick()
            except Exception:
                pass
    watcher = threading.Thread(target=watch, daemon=True) if proactive else None
    if watcher:
        watcher.start()
    def stop(signum, frame):
        app.task.stopping.set()
        app.task.wake.set()
        threading.Thread(target=server.shutdown, daemon=True).start()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, stop)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        app.task.stopping.set()
        server.server_close()
        path.unlink(missing_ok=True)
        # Do not close a connection out from under an uncertain in-flight call.
        worker.join(timeout=2)
        if not worker.is_alive() and (watcher is None or not watcher.is_alive()):
            store.close()


def serve_stdio(root, reader, writer):
    """Same Core and ledger; only the owner's inherited stdin/stdout handles.

    There is no listener, world-accessible endpoint, network bind or Bridge
    fallback. A supervising client can re-open the same explicit state root.
    """
    from .standalone import local_task

    if os.name == 'nt':
        from .windows_state import require_stdio_handles
        require_stdio_handles(reader, writer)
    mode = lifecycle_mode()
    windows_python_stdio = os.name == 'nt' and mode == 'python'
    windows_stdio = windows_python_stdio or (os.name == 'nt' and mode == 'rust')
    with ExitStack() as stack:
        if not windows_stdio:
            root = stack.enter_context(state_root(root))
            stack.enter_context(exclusive_lock(root/'service.lock', blocking=False))
        store = Store(root, lifecycle=mode, windows_stdio=windows_stdio)
        stack.callback(store.close)
        task = local_task(store, ready_idle_publication=windows_stdio,
                          pace_legacy_audit=windows_python_stdio)
        app = LocalApplication(store, task, Suggestions(store, search=lambda *args: []))
        store.interrupted()
        worker = threading.Thread(target=app.task.loop, daemon=True)
        worker.start()
        try:
            while raw := reader.readline(REQUEST_LIMIT+1):
                writer.write(response_frame(app.dispatch, raw))
                writer.flush()
                if len(raw) > REQUEST_LIMIT or not raw.endswith(b'\n'):
                    break  # do not interpret the tail as a new IPC request
        except (BrokenPipeError, KeyboardInterrupt):
            pass
        finally:
            app.task.stopping.set()
            app.task.wake.set()
            worker.join()  # no external adapter; keep the lock until local writes finish


def main(argv=None):
    parser = argparse.ArgumentParser()
    parser.add_argument('--version', action='version', version=f'Rio {PRODUCT_VERSION}')
    parser.add_argument('--state', type=Path)
    parser.add_argument('--socket', type=Path)
    parser.add_argument('--stdio', action='store_true', help='standalone local Core, inherited JSON pipes only')
    parser.add_argument('--no-proactive', action='store_true')
    args = parser.parse_args(argv)
    if args.stdio:
        if args.state is None or args.socket is not None:
            parser.error('--stdio requires explicit --state and does not accept --socket')
        serve_stdio(args.state, sys.stdin.buffer, sys.stdout.buffer)
    elif os.name == 'nt':
        parser.error('Windows independent Core requires --stdio --state <absolute private NTFS path>')
    else:
        root = args.state or Path.home()/'.local/state/rio/core'
        serve(root, args.socket or root/'service.sock', proactive=not args.no_proactive)


if __name__ == '__main__':
    main()
