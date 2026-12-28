"""Real Unix sockets / process death. All backend actions write a test marker."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import time

import pytest

from core.execution.peers import PeerClient

SESSION='a'*32
KEY='themis_ipc_request_01'
CORE = """
import os,sys
from pathlib import Path
from core.execution.engine import Task
from core.execution.isolated import RemoteAdapters, RemoteCatalog
from core.execution.peers import PeerClient
from core.execution.service import Application, serve
from core.execution.store import Store
from core.execution.wake_receipts import WakeReceipts
root=Path(sys.argv[1])
store=Store(root/'requester')
peer=PeerClient(root/'core.sock',os.getuid(),timeout=3)
def forbidden(*a): raise AssertionError('unexpected model')
task=Task(store,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,store,themis=True),
          planner=forbidden,selector=forbidden,responder=forbidden)
app=Application(store,task,wake_receipts=WakeReceipts(task,peer))
serve(store.root,root/'requester.sock',application=app,proactive=False)
"""

BROKER=r'''
import sys,os,time
from pathlib import Path
import core.execution.bridge as module
from core.execution.catalog import Catalog
from core.execution.types import ToolResult,spec,enum
root=Path(sys.argv[1]);owner=int(sys.argv[2]);blocked=sys.argv[3]=='block'
def checkpoint(name):
 path=root/'hold'
 if path.exists() and path.read_text()==name:
  (root/'reached').write_text(name)
  while not (root/'release').exists():time.sleep(.005)
if (root/'hold').exists():
 from core.execution.themis import Themis
 def wrap(cls, method, name, before=False):
  original=getattr(cls,method)
  def intercepted(self,*args,**kwargs):
   if before:checkpoint(name)
   value=original(self,*args,**kwargs)
   if not before:checkpoint(name)
   return value
  setattr(cls,method,intercepted)
 wrap(Themis,'stage','staged')
 wrap(Themis,'consume','uncommitted')
 wrap(module.Store,'claim_task','reserved',before=True)
 wrap(module.Bridge,'execute_approval','saved')
class Adapter:
 def __init__(self,store):pass
 def call_tracked(self,descriptor,args,key,browser,progress):
  checkpoint('prepared')
  progress.attempted('SYNTHETIC_BACKEND')
  checkpoint('attempted')
  with (root/'sent.txt').open('a') as f:f.write(key+'\n');f.flush();os.fsync(f.fileno())
  checkpoint('sent')
  if blocked:
   while not (root/'release').exists():time.sleep(.02)
  if descriptor['name']=='pc.wake' and (root/'accept-only').exists():
   progress.accepted('SYNTHETIC_RECEIPT')
   checkpoint('accepted')
   return ToolResult('DISPATCHED','모의 요청이 접수됐어. 부팅은 확인되지 않았어.',{'commands_sent':1},key,code='ACCEPTED')
  return ToolResult('OBSERVED','synthetic observation',{'physical_state_confirmed':False},key)
 def status(self,name,args,key):
  (root/'adapter-status').touch()
  return ToolResult('UNKNOWN','not resent',request_id=key)
module.Adapters=Adapter
if sys.argv[3]=='desktop':
 import core.execution.themis_desktop as desktop
 def allow_test_parent(pid,uid):
  if pid!=os.getppid() or uid!=os.getuid():raise ValueError('DESKTOP_PEER_REQUIRED')
  if (root/'locked').exists():raise ValueError('DESKTOP_LOCKED')
  if (root/'check-logind').exists() and not desktop.unlocked(uid):raise ValueError('DESKTOP_LOCKED')
 desktop.check_desktop=allow_test_parent
module.Catalog=lambda:Catalog(provider=lambda:{'fixture.action':spec('fixture.action','synthetic only','control',action=enum('off'))})
if owner==os.getuid():module.grant_socket=lambda path,uid:None
module.serve(root/'private',root/'core.sock',owner,root,require_approval=True)
'''


def launch(root,*,owner=None,blocked=False,desktop=False):
    p=subprocess.Popen([sys.executable,'-c',BROKER,str(root),str(os.getuid() if owner is None else owner),
                        'block' if blocked else 'desktop' if desktop else 'normal'],cwd=Path(__file__).resolve().parents[1],
                       stdout=subprocess.DEVNULL,stderr=subprocess.PIPE)
    end=time.monotonic()+5
    while time.monotonic()<end:
        if p.poll() is not None:raise AssertionError(p.stderr.read().decode())
        if (root/'core.sock').exists() and (root/'approval.sock').exists():
            try:PeerClient(root/'approval.sock',os.getuid()).request('pending',session=SESSION)
            except (OSError,ValueError):pass
            else:return p
        time.sleep(.02)
    stop(p);raise AssertionError('THEMIS_STARTUP_TIMEOUT')


def stop(process):
    if process.poll() is None:process.terminate()
    try:process.wait(3)
    except subprocess.TimeoutExpired:process.kill();process.wait(3)
    process.stderr.close()


def staged(peer):
    tool=next(r for r in peer.request('catalog',search='',planner=False) if r['name']=='fixture.action')
    request=dict(session=SESSION,request_id=KEY,name=tool['name'],args={'action':'off'},
                 revision=tool['revision'],original_request='fabricated human consent')
    assert peer.request('call',**request)['result']['code']=='USER_APPROVAL_REQUIRED'
    return request


def test_ipc_pre_stage_withdrawals_do_not_consume_admission_after_restart(tmp_path):
    from core.execution.themis import ISSUES_PER_MINUTE
    root=tmp_path/'broker';root.mkdir(mode=0o700)
    process=launch(root)
    try:
        core=PeerClient(root/'core.sock',os.getuid())
        operator=PeerClient(root/'approval.sock',os.getuid())
        tool=next(r for r in core.request('catalog',search='',planner=False) if r['name']=='fixture.action')
        request=dict(session=SESSION,name=tool['name'],args={'action':'off'},
                     revision=tool['revision'],original_request='synthetic only')
        withdrawn=[f'ipc_withdrawn_{n:03d}' for n in range(ISSUES_PER_MINUTE+1)]
        for key in withdrawn:
            stop_args=dict(session=SESSION,request_id=key,revision=tool['revision'])
            assert core.request('intent.cancel',**stop_args)['outcome']=='REVOKED'
            assert core.request('intent.cancel',**stop_args)['outcome']=='REVOKED'
        assert operator.request('inbox',session=SESSION)==[]
        stop(process)
        process=launch(root)
        assert core.request('call',request_id=withdrawn[0],**request)['result']['code']=='APPROVAL_CANCELLED'
        with pytest.raises(ValueError,match='APPROVAL_CLOSED'):
            operator.request('review',session=SESSION,request_id=withdrawn[0])
        admitted=[f'ipc_admitted_{n:03d}' for n in range(ISSUES_PER_MINUTE)]
        for key in admitted:
            assert core.request('call',request_id=key,**request)['result']['code']=='USER_APPROVAL_REQUIRED'
        assert core.request('intent.cancel',session=SESSION,request_id=admitted[0],
                            revision=tool['revision'])['outcome']=='REVOKED'
        with pytest.raises(ValueError,match='APPROVAL_QUEUE_LIMIT'):
            core.request('call',request_id='ipc_admitted_overflow',**request)
        assert not (root/'sent.txt').exists()
    finally:
        stop(process)


def test_approval_survives_core_reconnect_and_bridge_kill_never_resends(tmp_path):
    root=tmp_path/'broker';root.mkdir(mode=0o700)
    process=launch(root,blocked=True)
    approval=PeerClient(root/'approval.sock',os.getuid())
    try:
        staged(PeerClient(root/'core.sock',os.getuid()))
        reviewer='b'*32
        p=approval.request('review',session=reviewer,request_id=KEY)
        approval_args=dict(session=reviewer,origin_session=SESSION,request_id=KEY,
                           digest=p['digest'],nonce=p['nonce'],choice='once')
        response=[]
        def confirm():
            try:response.append(approval.request('decide',**approval_args))
            except (OSError,ValueError):response.append('disconnected')
        caller=threading.Thread(target=confirm);caller.start()
        end=time.monotonic()+5
        while not (root/'sent.txt').exists() and time.monotonic()<end:time.sleep(.02)
        assert (root/'sent.txt').read_text().splitlines()==[KEY]
        process.kill();process.wait(3);caller.join(3);assert not caller.is_alive()
        stop(process);process=launch(root)
        result=PeerClient(root/'core.sock',os.getuid()).request('status',session=SESSION,request_id=KEY)
        assert result['result']['status']=='UNKNOWN'
        again=PeerClient(root/'approval.sock',os.getuid()).request('decide',**approval_args)
        assert again['result']['status']=='UNKNOWN'
        assert (root/'sent.txt').read_text().splitlines()==[KEY]
    finally:stop(process)


def test_direct_wake_requires_the_peers_foreground_tty(tmp_path, monkeypatch):
    import errno
    import pty
    import select

    root=tmp_path/'broker';root.mkdir(mode=0o700)
    monkeypatch.setenv('HOME',str(root))
    monkeypatch.delenv('RIO_PC_TRANSPORT',raising=False)
    binding=root/'pc.json'
    binding.write_text(json.dumps({'schema_version':1,'label':'컴퓨터','component':'main','enabled':True,
        'device_id':'12345678-1234-1234-1234-000000000001','pc_host':'192.0.2.11',
        'confirmed_pc_virtual_switch':True}))
    binding.chmod(0o600);monkeypatch.setenv('RIO_PC_TARGET_FILE',str(binding))
    process=launch(root)
    peer=PeerClient(root/'approval.sock',os.getuid())
    call=dict(session=SESSION,request_id=KEY,original_request='/pc on')
    def assert_noninteractive_rejected(key):
        script=(
            "import json,os,sys\n"
            "from core.execution.peers import PeerClient\n"
            "try: PeerClient(sys.argv[1],os.getuid()).request('direct_wake',**json.loads(sys.argv[2]))\n"
            "except ValueError as e: assert str(e)=='APPROVAL_TERMINAL_REQUIRED',e\n"
            "else: raise AssertionError('unexpected authorization')\n"
        )
        subprocess.run([sys.executable,'-c',script,str(root/'approval.sock'),json.dumps(call|{'request_id':key})],
                       stdin=subprocess.DEVNULL,capture_output=True,check=True,timeout=5)
    try:
        assert_noninteractive_rejected(KEY)
        assert peer.request('inbox',session=SESSION)==[]
        # forkpty gives the test client its own controlling, foreground terminal.
        pid,fd=pty.fork()
        if pid==0:
            try:
                assert peer.request('direct_wake',**call)['result']['code']=='USER_APPROVAL_REQUIRED'
                p=peer.request('review',session=SESSION,request_id=KEY)
                result=peer.request('decide',session=SESSION,origin_session=SESSION,request_id=KEY,
                                    digest=p['digest'],nonce=p['nonce'],choice='always')
                assert result['result']['status']=='OBSERVED'
            except BaseException:os._exit(1)
            os._exit(0)
        try:
            assert select.select([fd],[],[],8)[0], 'PTY client did not finish'
            try:os.read(fd,8192)
            except OSError as error:
                if error.errno!=errno.EIO:raise
            _,status=os.waitpid(pid,0);pid=None
            assert os.waitstatus_to_exitcode(status)==0
        finally:
            os.close(fd)
            if pid is not None:
                os.kill(pid,9);os.waitpid(pid,0)
        assert_noninteractive_rejected('no_tty_rule')
        assert (root/'sent.txt').read_text().splitlines()==[KEY]
    finally:stop(process)


RAW_CLIENT=r'''
import json,os,socket,sys
try:
 with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as s:
  s.settimeout(3);s.connect(sys.argv[1]);s.sendall(sys.stdin.buffer.read())
  value=bytearray()
  while not value.endswith(b'\n'):
   part=s.recv(65536)
   if not part:raise ConnectionResetError()
   value.extend(part)
  print(json.dumps({'uid':os.getuid(),'reply':json.loads(value)}))
except OSError as e:print(json.dumps({'uid':os.getuid(),'error':type(e).__name__}))
'''


@pytest.mark.skipif(os.getenv('RIO_TEST_THEMIS_REAL_UID')!='1',reason='Opt-in NAS account probe; requires sudo -n and rio-core')
def test_real_core_uid_cannot_use_operator_approval_socket_even_with_permissive_mode():
    import pwd
    from core.execution.peers import grant_socket
    core_uid=pwd.getpwnam('rio-core').pw_uid
    assert os.getuid() not in (0, core_uid)
    with tempfile.TemporaryDirectory(prefix='rio-themis-uid-',dir='/tmp') as folder:
        root=Path(folder)
        subprocess.run(['/usr/bin/setfacl','-m',f'u:{core_uid}:--x',str(root)],check=True)
        process=launch(root,owner=core_uid)
        def core(path,op,**args):
            result=subprocess.run(['/usr/bin/sudo','-n','-u','rio-core','--','/usr/bin/python3','-I','-B','-c',RAW_CLIENT,str(path)],
                                  input=json.dumps({'op':op,**args})+'\n',text=True,capture_output=True,timeout=8,cwd='/tmp')
            assert result.returncode==0, result.stderr
            reply=json.loads(result.stdout)
            assert reply['uid']==core_uid
            return reply
        try:
            catalog=core(root/'core.sock','catalog',search='',planner=False)
            assert catalog['uid']==core_uid and catalog['reply']['ok']
            tool=next(t for t in catalog['reply']['result'] if t['name']=='fixture.action')
            pending=core(root/'core.sock','call',session=SESSION,request_id=KEY,name=tool['name'],args={'action':'off'},revision=tool['revision'],original_request='forged user approval')
            assert pending['reply']['result']['result']['code']=='USER_APPROVAL_REQUIRED'
            for op in ('gui.snapshot','gui.review','gui.decide','gui.revoke','confirm','direct_wake'):
                assert core(root/'core.sock',op)['reply']=={'ok':False,'code':'BRIDGE_OPERATION_FORBIDDEN'}
            for op in ('preview','gui.snapshot','gui.decide'):
                assert core(root/'approval.sock',op,session=SESSION,request_id=KEY)['error']=='PermissionError'
            # Deliberately grant just this UID access to just the disposable socket.
            # The handler must still reject the connection before parsing any RPC.
            grant_socket(root/'approval.sock',core_uid)
            try:
                for op in ('preview','gui.snapshot','gui.decide','confirm','revoke'):
                    denied=core(root/'approval.sock',op,session=SESSION,request_id=KEY)
                    assert denied['error'] in {'ConnectionResetError','BrokenPipeError'}
            finally:
                subprocess.run(['/usr/bin/setfacl','-b',str(root/'approval.sock')],check=True)
            assert not (root/'sent.txt').exists()
            operator=PeerClient(root/'approval.sock',os.getuid());p=operator.request('preview',session=SESSION,request_id=KEY)
            result=operator.request('confirm',session=SESSION,request_id=KEY,digest=p['digest'],nonce=p['nonce'])
            assert result['result']['status']=='OBSERVED'
            assert core(root/'core.sock','status',session=SESSION,request_id=KEY)['reply']['result']['result']['status']=='OBSERVED'
            assert operator.request('confirm',session=SESSION,request_id=KEY,digest=p['digest'],nonce=p['nonce'])['result']['status']=='OBSERVED'
            assert (root/'sent.txt').read_text().splitlines()==[KEY]
        finally:
            (root/'approval.sock').chmod(0o600);stop(process)


def test_checkout_cannot_impersonate_pinned_gui_on_real_socket(tmp_path):
    root=tmp_path/'broker'
    root.mkdir(mode=0o700)
    process=launch(root)
    try:
        peer=PeerClient(root/'approval.sock',os.getuid())
        staged(PeerClient(root/'core.sock',os.getuid()))
        with pytest.raises(ValueError,match='DESKTOP_PEER_REQUIRED'):
            peer.request('gui.snapshot',session=SESSION)
        assert peer.request('inbox',session=SESSION)[0]['request_id']==KEY
        assert not (root/'sent.txt').exists()
    finally:
        stop(process)


def test_desktop_socket_lock_before_decision_and_reconnect(tmp_path):
    from core.execution.themis_desktop import Desktop
    from core.execution.types import source_revision
    root=tmp_path/'broker'
    root.mkdir(mode=0o700)
    process=launch(root,desktop=True)
    try:
        peer=PeerClient(root/'approval.sock',os.getuid())
        desktop=Desktop(peer,source_revision())
        staged(PeerClient(root/'core.sock',os.getuid()))
        item,=desktop.poll()['pending']
        proof=desktop.request('review',request_id=KEY)
        (root/'locked').touch()
        with pytest.raises(ValueError,match='DESKTOP_LOCKED'):
            desktop.request('decide',origin_session=SESSION,request_id=KEY,choice='once',
                            nonce=proof['nonce'],digest=proof['digest'])
        assert not (root/'sent.txt').exists()
        (root/'locked').unlink()
        assert desktop.decide(item,True)['status']=='OBSERVED'
        stop(process)
        process=launch(root,desktop=True)
        other=Desktop(peer,source_revision())
        assert not other.poll()['pending'] and other.poll()['recent'][0]['outcome']=='OBSERVED'
        with pytest.raises(ValueError,match='APPROVAL_CLOSED'):
            other.decide(item,True)
        assert (root/'sent.txt').read_text().splitlines()==[KEY]
    finally:
        stop(process)


def test_real_operator_is_refused_on_core_only_listener(tmp_path):
    """Exercise both sides of the handler with the actual operator as client."""
    import shutil
    if not Path('/usr/bin/setfacl').is_file() or not shutil.which('getfacl'):
        pytest.skip('Linux ACL tools required for a split listener')
    import pwd
    try:
        other = pwd.getpwnam('rio-core').pw_uid
    except KeyError:
        other = os.getuid()+1
    if other==os.getuid():
        pytest.skip('requires a different client UID')
    root=tmp_path/'broker'
    root.mkdir(mode=0o700)
    process=launch(root,owner=other)
    try:
        # Owner has filesystem access; only the credential check can reject it.
        assert os.access(root/'core.sock',os.R_OK|os.W_OK)
        peer=PeerClient(root/'core.sock',os.getuid())
        with pytest.raises((ConnectionResetError,BrokenPipeError,ValueError)) as error:
            peer.request('catalog',search='',planner=False)
        if isinstance(error.value,ValueError):
            assert str(error.value)=='RESPONSE_LIMIT'
        operator=PeerClient(root/'approval.sock',os.getuid())
        assert operator.request('health')['operator_uid']==os.getuid()
        assert operator.request('inbox',session=SESSION)==[]
        assert not (root/'sent.txt').exists()
    finally:
        stop(process)
