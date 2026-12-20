"""Real console, Core, Bridge and GTK. Temporary sockets, simulated power only."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT/'tests')]
from test_themis_ipc import CORE, launch, stop
from core.execution.client import CoreClient
from core.execution.peers import PeerClient
from core.execution.themis_desktop import Desktop
from core.execution.themis_gtk import Inbox, GLib, Gdk
from core.execution.types import source_revision

CONSOLE = """
import sys
from unittest.mock import Mock
from core.execution.client import CoreClient
from core.execution.console import run
assert run(Mock(audio_succeeded=False),client=CoreClient(sys.argv[1]),direct_wake=False)
"""


def wait_for(predicate):
    deadline=time.monotonic()+9
    while not predicate():
        if time.monotonic()>deadline: raise AssertionError('GTK_DELIVERY_TIMEOUT')
        GLib.MainContext.default().iteration(False)
        time.sleep(.01)


def exercise(root):
    log=root/'console.log'
    marker=root/'sent.txt'
    path=root/'requester.sock'
    client=CoreClient(path)
    desktop=Desktop(PeerClient(root/'approval.sock',os.getuid(),timeout=3),source_revision())
    window=Inbox(desktop,preview=True)
    processes=[]
    def start(script,argument):
        with log.open('a') as output:
            p=subprocess.Popen([sys.executable,'-B','-u','-c',script,str(argument)],cwd=ROOT,
                               stdin=subprocess.PIPE,stdout=output,stderr=subprocess.PIPE,text=True)
        processes.append(p)
        return p
    def ready():
        if core.poll() is not None: raise AssertionError(core.stderr.read())
        try:return client.request('health')['ready']
        except (OSError, ValueError):return False
    def write(line):
        console.stdin.write(line+'\n')
        console.stdin.flush()
    def sent():return marker.read_text().splitlines() if marker.exists() else []
    try:
        processes.append(launch(root,desktop=True))
        core=start(CORE,root)
        wait_for(ready)
        console=start(CONSOLE,path)
        window.show_all()
        window.refresh()
        wait_for(lambda: window.online and not window.busy)
        expected=[]
        for index,mode in enumerate(('deny','observed','accepted'),1):
            if mode=='accepted':(root/'accept-only').touch()
            write('메인 PC 켜줘')
            wait_for(lambda:window.prompt and window.prompt.approve.get_sensitive() and not window.busy)
            item=window.prompt.item
            session=item['origin_session']
            key=item['request_id']
            assert session!=desktop.session and item['origin']['path']=='core-bridge'
            assert not window.prompt.remember.get_visible() and sent()==expected
            wait_for(lambda:log.read_text().count('디케에 보냈어')==index)
            if mode=='accepted':
                write('/exit')
                assert console.wait(3)==0
                core.kill()
                core.wait(3)
            if mode=='deny':window.prompt.reject.clicked()
            else:
                expected.append(key)
                window.prompt.approve.clicked()
            wait_for(lambda:not window.busy and not window.prompt)
            assert sent()==expected and desktop.poll()['rules']==[]
            if mode=='accepted':
                core=start(CORE,root)
                wait_for(ready)
                console=start(CONSOLE,path)
            wait_for(lambda:log.read_text().count('[메인 PC 켜기]')==index)
            events=client.request('task.events',session=session,after=0)
            results=[e for e in events if e['kind']=='APPROVAL_RESULT']
            assert len(results)==index and results[-1]['payload']['request_id']==key
            state={'deny':'FAILED','observed':'COMPLETED','accepted':'UNKNOWN'}[mode]
            task=client.request('task.status',session=session,id=results[-1]['task_id'])
            assert task['state']==state and task['answer'] in log.read_text()
            assert client.request('task.events',session=desktop.session,after=0)==[]
            assert sent()==expected
        assert '부팅은 확인되지 않았어' in log.read_text()
        write('/exit')
        assert console.wait(3)==0
        print('GTK_DELIVERY_OK',Gdk.Display.get_default().__class__.__name__,
              'denied=0 observed=1 accepted_only=1 replay=0 receipts=3 manual_resume=0')
    finally:
        window.destroy()
        for process in reversed(processes):
            if process.stdin:process.stdin.close()
            stop(process)


if __name__=='__main__':
    with tempfile.TemporaryDirectory(prefix='themis-delivery-') as folder:
        root=Path(folder)
        target=root/'mock.json'
        target.write_text(json.dumps(dict(schema_version=1,enabled=True,device_id='0'*32,
            label='컴퓨터',component='main',confirmed_pc_virtual_switch=True,pc_host='192.0.2.1')))
        target.chmod(0o600)
        with patch.dict(os.environ,HOME=folder,RIO_PC_TARGET_FILE=str(target),RIO_PC_TRANSPORT='pat'):
            exercise(root)
