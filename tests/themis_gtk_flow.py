"""NAS integration test. Two temporary sockets and SQLite ledgers, mock adapter only."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'tests')]
from test_themis_ipc import launch, stop
from core.execution.engine import Task
from core.execution.isolated import RemoteAdapters, RemoteCatalog
from core.execution.peers import PeerClient
from core.execution.store import Store
from core.execution.themis_desktop import Desktop
from core.execution.themis_gtk import Inbox, GLib, Gdk
from core.execution.types import source_revision


def wait_until(condition):
    limit = time.monotonic()+8
    context = GLib.MainContext.default()
    while not condition():
        if time.monotonic() > limit:
            raise AssertionError('GTK_FLOW_TIMEOUT')
        context.iteration(False)
        time.sleep(.005)


def no_model(*args):
    raise AssertionError('Unexpected model access')


def exercise(root):
    session = 'd'*32
    peer = PeerClient(root/'core.sock', os.getuid(),timeout=4)
    desktop = Desktop(PeerClient(root/'approval.sock', os.getuid(),timeout=4),source_revision())
    def core(store):
        return Task(store,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,store),
                    planner=no_model,responder=no_model,selector=no_model)
    process = launch(root,desktop=True)
    store = Store(root/'requester')
    window = Inbox(desktop,preview=True)
    try:
        task = core(store)
        window.show_all()
        window.refresh()
        wait_until(lambda: window.online and not window.busy)
        assert not window.prompt and desktop.session != session
        for approve in (False, True):
            ident = task.submit(session,'메인 PC 켜줘')['id']
            task.run(ident)
            call, = store.calls(ident)
            assert call['name']=='pc.wake' and call['result']['code']=='USER_APPROVAL_REQUIRED'
            wait_until(lambda: window.prompt and window.prompt.approve.get_sensitive() and not window.busy)
            item = window.prompt.item
            assert item['origin_session']==session and item['request_id']==call['id']
            assert item['origin']['path']=='core-bridge' and not window.prompt.remember.get_visible()
            assert not (root/'sent.txt').exists()
            if not approve:
                window.prompt.reject.clicked()
                wait_until(lambda: not window.busy and not window.prompt)
                assert task.resume(session,ident)['state']=='WAITING_INPUT'
                denied, = store.calls(ident)
                assert denied['result']['code']=='APPROVAL_DENIED' and not (root/'sent.txt').exists()
                phases = [r['phase'] for r in task.runner.history(call['id'],session)['transitions']]
                assert phases == ['PREPARED','ATTEMPTED','RESULT_CONFIRMED']
                continue
            window.prompt.approve.clicked()
            wait_until(lambda: not window.busy and not window.prompt)
            assert (root/'sent.txt').read_text().splitlines()==[call['id']]
            # Lose both sides before the requester reconciles the pending result.
            store.close()
            process.kill()
            stop(process)
            window.refresh()
            wait_until(lambda: not window.busy and not window.online)
            process = launch(root,desktop=True)
            store = Store(root/'requester')
            task = core(store)
            window.refresh()
            wait_until(lambda: window.online and not window.busy)
            assert not window.prompt and desktop.poll()['rules']==[]
            assert task.resume(session,ident)['state']=='QUEUED'
            task.run(ident)
            assert task.status(session,ident)['state']=='COMPLETED'
            assert len(store.calls(ident))==1 and store.calls(ident)[0]['id']==call['id']
            assert (root/'sent.txt').read_text().splitlines()==[call['id']]
            print('GTK_FLOW_OK',Gdk.Display.get_default().__class__.__name__,'denied=0 approved=1 replay=0')
    finally:
        window.destroy()
        stop(process)
        store.close()


with tempfile.TemporaryDirectory(prefix='themis-flow-') as folder:
    root = Path(folder)
    target = root/'mock.json'
    target.write_text(json.dumps(dict(schema_version=1, enabled=True, device_id='0'*32,
        label='컴퓨터', component='main', confirmed_pc_virtual_switch=True, pc_host='192.0.2.1')))
    target.chmod(0o600)
    with patch.dict(os.environ,HOME=folder,RIO_PC_TARGET_FILE=str(target),RIO_PC_TRANSPORT='pat'):
        exercise(root)
