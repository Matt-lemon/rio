"""Synthetic fixtures through the existing Core, Bridge, Runner and Dike."""
from contextlib import ExitStack
import hashlib
import io
import json
import math
import os
from pathlib import Path
import socket
import struct
import subprocess
import sys
import time
import wave
from unittest.mock import Mock

import pytest

from core.execution import media_commands as commands
from core.execution.bridge import Bridge
from core.execution.engine import Task
from core.execution.isolated import RemoteAdapters, RemoteCatalog
from core.execution.peers import PeerClient
from core.execution.service import Application
from core.execution.store import Store
from core.execution.types import fingerprint


pytestmark = pytest.mark.skipif(not sys.platform.startswith('linux'), reason='opt-in POSIX operator Bridge')
SESSION, OTHER, REVIEWER, SLOT = (c * 32 for c in 'abcd')
MARKER = 'SYNTHETIC_ORIGINAL /synthetic/fixture-only/한글'


def stamp(ms):
    return '00:{:02d}:{:02d},{:03d}'.format(ms // 60000, ms // 1000 % 60, ms % 1000)


def subtitles(fixed=False):
    rows = []
    for i in range(128):
        start = i * 1000
        tail = (1000 if fixed else 1300) if i in (19, 98) else 700
        rows.append(f'{i+1}\r\n{stamp(start)} --> {stamp(start+tail)}\r\n{MARKER} {i+1}  ')
    return ('\ufeff' + '\r\n\r\n'.join(rows) + '\r\n').encode()


def independent_srt(raw):
    def ms(text):
        h, m, s, part = map(int, text.replace(',', ':').split(':'))
        assert m < 60 and s < 60
        return part + 1000 * (s + 60 * m + 3600 * h)
    segments = [block.split('\r\n') for block in raw.decode('utf-8-sig').removesuffix('\r\n').split('\r\n\r\n')]
    intervals = [tuple(map(ms, cue[1].split(' --> '))) for cue in segments]
    assert all(0 <= start < end for start, end in intervals)
    pairs = sum(max(a, c) < min(b, d) for i, (a, b) in enumerate(intervals) for c, d in intervals[i + 1:])
    return [(cue[0], cue[2:]) for cue in segments], pairs


def audio():
    stream = io.BytesIO()
    samples = (0, 3000, -32768, 32767) * 2000
    with wave.open(stream, 'wb') as output:
        output.setparams((1, 2, 8000, 0, 'NONE', 'not compressed'))
        output.writeframes(struct.pack('<8000h', *samples))
    return stream.getvalue(), samples


def screen(top_down=False, blank=False):
    dark = b'\x01\x02\x03'
    background = dark * 3 + b'PAD'
    stripe = dark + b'\x10\x20\x30' * 2 + b'TOP'
    data = (background + (background if blank else stripe)) if top_down else ((background if blank else stripe) + background)
    return struct.pack('<2sIHHIIiiHHIIiiII', b'BM', 54+len(data), 0, 0, 54, 40,
                       3, -2 if top_down else 2, 1, 24, 0, len(data), 0, 0, 0, 0) + data


def stage(root, action, data, *, session=SESSION, project='test-media'):
    directory = root/'local-media'/fingerprint(project)/session
    for folder in (root/'local-media', directory.parent, directory):
        folder.mkdir(mode=0o700, exist_ok=True)
    path = directory / (SLOT + {'audio':'.wav','screen':'.bmp','repair':'.srt'}[action])
    path.write_bytes(data)
    path.chmod(0o600)
    return path, '/local-media ' + action + ' ' + SLOT + ' ' + hashlib.sha256(data).hexdigest()


def no_model(*args):
    pytest.fail('private command or result reached a model')


class Harness:
    def __init__(self, path, lifecycle):
        self.clock = [1000.0]
        self.core = Store(path/'core', project='test-media', lifecycle=lifecycle)
        self.bridge_store = Store(path/'bridge', project='test-media', clock=lambda:self.clock[0])
        self.restart_bridge()
        self.restart_core(interrupted=False)

    def restart_bridge(self):
        self.bridge = Bridge(self.bridge_store, require_approval=True, enable_local_media=True)

    def restart_core(self, interrupted=True):
        self.calls = []
        def request(op, **fields):
            self.calls.append(op)
            assert not op.startswith('model.')
            return self.bridge.dispatch({'op':op, **fields})
        peer = type('LocalPeer', (), {'request': staticmethod(request)})
        self.task = Task(self.core, catalog=RemoteCatalog(peer), adapters=RemoteAdapters(peer,self.core,themis=True),
                         planner=no_model, selector=no_model, responder=no_model, dialogue=no_model)
        self.app = Application(self.core,self.task)
        if interrupted:
            self.core.interrupted()

    def api(self, op, **fields):
        return self.app.dispatch({'op':op, 'session':SESSION, **fields})

    def begin(self, text):
        task = self.api('task.submit', request=text)
        self.task.run(task['id'])
        calls = self.core.calls(task['id'])
        assert len(calls)==1 and calls[0]['state']=='UNKNOWN'
        assert calls[0]['result']['code']=='USER_APPROVAL_REQUIRED'
        return task['id'], calls[0]['id']

    def dike(self, op, **fields):
        return self.bridge.approval_dispatch({'op':op, 'session':REVIEWER, **fields}, os.getuid(), interactive=True)

    def review(self, key):
        return self.dike('review', request_id=key)

    def approve(self, key, challenge=None, choice='once'):
        review = challenge or self.review(key)
        return self.dike('decide', origin_session=SESSION, request_id=key,
                         digest=review['digest'], nonce=review['nonce'], choice=choice)['result']

    def observe(self, key):
        return self.api('tool.status',request_id=key)

    def finish(self, ident, state='COMPLETED'):
        task = self.api('task.resume', id=ident)
        if task['state']=='QUEUED':
            self.task.run(ident)
        assert self.api('task.status',id=ident)['state']==state


@pytest.fixture(params=['python', 'shadow', 'rust'])
def h(request, tmp_path, monkeypatch):
    from core.execution import bridge as bridge_module
    from core.execution.catalog import Catalog
    monkeypatch.setattr(bridge_module,'Catalog',lambda **kw:Catalog(provider=dict,**kw))
    monkeypatch.delenv('RIO_LIFECYCLE_RUST_SHADOW',raising=False)
    if request.param != 'python':
        configured = os.environ.get('RIO_WORK_CONTRACT_RUST_BIN')
        if not configured or not Path(configured).is_file():
            pytest.skip('set RIO_WORK_CONTRACT_RUST_BIN to the previously reviewed local binary')
    harness = Harness(tmp_path,request.param)
    yield harness
    harness.core.close()
    harness.bridge_store.close()


def test_wav_actual_samples_and_private_evidence(h):
    raw, samples = audio()
    path, command = stage(h.bridge_store.root,'audio',raw)
    task, key = h.begin(command)
    result = h.approve(key)
    assert result['status']=='OBSERVED'
    assert result['evidence']=={'sample_rate_hz':8000,'channels':1,'frames':8000,'duration_ms':1000,
        'peak_pcm':max(abs(s) for s in samples),'rms_pcm':int(math.sqrt(sum(s*s for s in samples)/8000)),
        'clipped_samples':4000,'zero_samples':2000,'input_sha256':hashlib.sha256(raw).hexdigest()}
    assert h.observe(key)==result
    h.finish(task)
    assert not h.core.session(SESSION)['messages']
    assert not h.core.rows('SELECT * FROM work_memory_outbox_v1')
    assert str(path) not in json.dumps(h.api('task.events'))
    final = [e for e in h.api('task.events') if e['kind']=='TASK_FINISHED'][-1]
    assert final['payload']['local_only'] is True


@pytest.mark.parametrize('top_down,blank',[(False,False),(True,False),(True,True)])
def test_bmp_layout_padding_and_empty_bounds(h,top_down,blank):
    raw = screen(top_down,blank)
    _, command = stage(h.bridge_store.root,'screen',raw)
    task,key = h.begin(command)
    e = h.approve(key)['evidence']
    assert (e['width'],e['height'],e['changed_pixels'])==(3,2,0 if blank else 2)
    assert (e['left'],e['top'],e['right_exclusive'],e['bottom_exclusive'])==((0,0,0,0) if blank else (1,1,3,2))
    h.finish(task)


def test_srt_128_byte_preserving_single_publish_and_live_reread(h):
    raw = subtitles()
    path, command = stage(h.bridge_store.root,'repair',raw)
    task,key = h.begin(command)
    review = h.review(key)
    scope = review['canonical']
    assert scope['name']==commands.TOOLS['repair'] and scope['media_session']==SESSION
    assert scope['media_project']==fingerprint('test-media') and review['rule_scope'] is None
    assert scope['arguments']==commands.parse(command)[1]
    from core.execution.themis_desktop import view, media_details
    details = media_details(view(review))
    assert scope['arguments']['input_sha256'] in details and SESSION in details and MARKER not in details
    with pytest.raises(ValueError,match='APPROVAL_RULE_NOT_ALLOWED'):
        h.approve(key,review,choice='always')
    assert not list(path.parent.glob('out-*'))
    result = h.approve(key,review)
    copied = path.with_name('out-'+key+'.srt')
    actual = copied.read_bytes()
    assert actual==subtitles(fixed=True) and path.read_bytes()==raw
    assert independent_srt(raw)[1]==2 and independent_srt(actual)==(independent_srt(raw)[0],0)
    assert result['status']=='SUCCEEDED' and result['confirmation']=='LOCAL_COPY_REREAD'
    assert result['evidence']=={'copy_id':key,'segments':128,'overlaps_before':2,'overlaps_after':0,'changed_ends':2,
        'input_sha256':hashlib.sha256(raw).hexdigest(),'output_sha256':hashlib.sha256(actual).hexdigest()}
    h.finish(task)
    assert h.approve(key,review)==result  # consumed review looks up; never republishes
    assert list(path.parent.glob('out-*'))==[copied]
    check,verify = h.begin('/local-media verify '+key)
    assert h.approve(verify)['evidence']['output_sha256']==hashlib.sha256(actual).hexdigest()
    h.finish(check)
    copied.write_bytes(actual.replace(b'fixture-only', b'tampered'))
    assert h.observe(key)==result  # history isn't a new observation of the disk
    check,verify = h.begin('/local-media verify '+key)
    assert h.approve(verify)['code']=='MEDIA_OUTPUT_INVALID'
    h.finish(check,'FAILED')
    assert MARKER not in '\n'.join(h.core.db.iterdump()) + '\n'.join(h.bridge_store.db.iterdump())
    assert str(path) not in '\n'.join(h.core.db.iterdump()) + '\n'.join(h.bridge_store.db.iterdump())


@pytest.mark.parametrize('action,raw,code',[
    ('audio', audio()[0][:-3], 'MEDIA_FORMAT'),
    ('screen', screen()[:-1], 'MEDIA_FORMAT'),
    ('repair', b'1\n00:00:00,000 --> 00:00:00,001\na\n\n2\n00:00:00,000 --> 00:00:00,002\nb','MEDIA_TIMELINE_UNSUPPORTED'),
    ('repair', b'1\n00:00:00,200 --> 00:00:00,100\ninvalid','MEDIA_TIMELINE_UNSUPPORTED'),
])
def test_bad_input_fails_without_output_after_approved(h,action,raw,code):
    path,command = stage(h.bridge_store.root,action,raw)
    task,key = h.begin(command)
    result = h.approve(key)
    assert (result['status'],result['code'])==('FAILED',code)
    assert not list(path.parent.glob('out-*'))
    assert h.observe(key)==result  # explicit status can arrive before resume
    h.finish(task,'FAILED')


@pytest.mark.parametrize('change,expected', [('content','MEDIA_INPUT_CHANGED'),('symlink','MEDIA_NOT_AVAILABLE'),
    ('fifo','MEDIA_NOT_AVAILABLE'),('hardlink','MEDIA_NOT_AVAILABLE'),('unsafe_mode','MEDIA_NOT_AVAILABLE')])
def test_input_binding_after_review(h,change,expected):
    path,command = stage(h.bridge_store.root,'repair',subtitles())
    task,key = h.begin(command)
    review = h.review(key)
    new = path.with_name('another')
    if change=='content':
        path.write_bytes(subtitles(fixed=True))
    elif change=='unsafe_mode':
        path.chmod(0o644)
    else:
        path.rename(new)
        if change=='symlink':path.symlink_to(new)
        elif change=='hardlink':os.link(new,path)
        else:os.mkfifo(path,0o600)
    assert h.approve(key,review)['code']==expected
    assert not list(path.parent.glob('out-*'))
    h.finish(task,'FAILED')


@pytest.mark.parametrize('stop', ['deny','cancel','steer','expired','bridge-restart','core-restart'])
def test_withdrawal_denial_edit_expiry_and_restart_never_dispatch(h,stop):
    path,cmd = stage(h.bridge_store.root,'repair',subtitles())
    task,key = h.begin(cmd)
    review = h.review(key)
    if stop=='deny':h.dike('reject',request_id=key)
    elif stop=='cancel':assert h.api('task.cancel',id=task)['state']=='CANCELLED'
    elif stop=='steer':
        assert h.api('task.steer',id=task,request=cmd.replace(SLOT,OTHER))['state']=='CANCELLED'
        assert h.api('task.status',id=task)['completion']==cmd
    elif stop=='expired':h.clock[0] += 121
    elif stop=='bridge-restart':h.restart_bridge()
    else:
        h.restart_core()
        h.task.recover_media_approvals()
    with pytest.raises(ValueError,match='APPROVAL_(CLOSED|EXPIRED)'):
        h.approve(key,review)
    assert h.observe(key)['status']=='REJECTED'
    assert not h.bridge_store.rows('SELECT * FROM bridge_calls')
    assert not list(path.parent.glob('out-*'))
    assert h.calls.count('call')==(0 if stop=='core-restart' else 1)


def test_recovery_of_consumed_approval_with_unconfirmed_publish(h,monkeypatch):
    from core.execution import media_local
    class Interrupted(BaseException):
        pass
    original = media_local.published
    def interrupt(*args):
        original(*args)
        raise Interrupted
    monkeypatch.setattr(media_local,'published',interrupt)
    path,cmd = stage(h.bridge_store.root,'repair',subtitles())
    task,key = h.begin(cmd)
    with pytest.raises(Interrupted):
        h.approve(key)
    output = path.with_name('out-'+key+'.srt')
    assert output.read_bytes()==subtitles(fixed=True)
    h.restart_bridge()
    h.restart_core()
    assert h.observe(key)['status']=='UNKNOWN'
    assert h.api('task.resume',id=task)['state']=='UNKNOWN'
    assert not ('call' in h.calls)
    assert list(path.parent.glob('out-*'))==[output]
    _,verify = h.begin('/local-media verify '+key)
    assert h.approve(verify)['code']=='MEDIA_NOT_AVAILABLE'  # presence alone is not a result


def test_no_overwrite_and_no_unowned_or_unenabled_access(h, tmp_path):
    path,cmd = stage(h.bridge_store.root,'repair',subtitles())
    name,args = commands.parse(cmd)
    tool = h.bridge.catalog.describe(name)
    assert not any(d['name'] in commands.NAMES for d in h.bridge.catalog.list(planner=True))
    assert h.bridge.catalog.capability(name,args)['required_permission']['approval_class']=='once'
    with StoreContext(Store(tmp_path/'disabled',project='test-media')) as disabled:
        assert Bridge(disabled,require_approval=True).catalog.describe(name) is None
        with pytest.raises(ValueError,match='LOCAL_MEDIA_APPROVAL_REQUIRED'):
            Bridge(disabled,enable_local_media=True)
    task,key = h.begin(cmd)
    with pytest.raises(ValueError,match='LOCAL_MEDIA_COMMAND_REQUIRED'):
        h.api('task.submit',request='/local-media repair /synthetic/must-not-leak.srt')
    with pytest.raises(ValueError,match='LOCAL_MEDIA_COMMAND_REQUIRED'):
        h.api('task.submit',request='some pasted text\n  /LOCAL-MEDIA repair /synthetic/must-not-leak.srt')
    with pytest.raises(ValueError,match='LOCAL_MEDIA_COMMAND_REQUIRED'):
        h.api('task.submit',request='\x00'+cmd.replace('media','me\u200bdia'))
    with pytest.raises(ValueError,match='APPROVAL_SESSION_MISMATCH'):
        h.bridge.status(OTHER,key)
    with pytest.raises(ValueError,match='EXPLICIT_COMMAND_REQUIRED'):
        h.bridge.call(dict(op='call',name=name,args=args,session=SESSION,revision=tool['revision'],
                           request_id='e'*32+'_0_0',original_request='other request'))
    output=path.with_name('out-'+key+'.srt')
    output.write_bytes(b'KEEP')
    assert h.approve(key)['code']=='MEDIA_OUTPUT_EXISTS'
    assert output.read_bytes()==b'KEEP' and path.read_bytes()==subtitles()
    h.finish(task,'FAILED')
    assert not list(path.parent.glob('.stage-*'))
    assert 'must-not-leak' not in '\n'.join(h.core.db.iterdump())


def test_same_opaque_slot_does_not_cross_sessions_or_projects(h):
    _, cmd = stage(h.bridge_store.root,'repair',subtitles(),session=OTHER)
    _, key = h.begin(cmd)
    assert h.approve(key)['code']=='MEDIA_NOT_AVAILABLE'
    # Same state root, separate project, no binding transplant or read.
    with StoreContext(Store(h.bridge_store.root,project='other-project')) as other:
        different = Bridge(other,require_approval=True,enable_local_media=True)
        assert different.themis.pending(None)==[]
        assert all(row['name'] not in commands.NAMES for row in different.themis.recent())
        with pytest.raises(ValueError,match='SESSION_PROJECT_MISMATCH'):
            different.status(SESSION,key)


def test_recovery_of_task_that_never_reached_bridge(h):
    path,cmd = stage(h.bridge_store.root,'repair',subtitles())
    task=h.api('task.submit',request=cmd)['id']
    h.restart_core()
    h.task.recover_media_approvals()
    assert h.api('task.resume',id=task)['state']=='PAUSED'
    assert not h.core.calls(task) and 'call' not in h.calls
    assert not list(path.parent.glob('out-*'))


def ledgers(h):
    return tuple('\n'.join(s.db.iterdump()) for s in (h.core,h.bridge_store))


@pytest.mark.parametrize('decision', ['pending','approve','deny','cancel','expire'])
def test_media_display_reads_current_decision_without_reconciling(h,decision):
    path,cmd = stage(h.bridge_store.root,'repair',subtitles())
    task,key = h.begin(cmd)
    if decision=='approve':
        confirmed = h.approve(key)
    elif decision=='deny':
        h.dike('reject',request_id=key)
    elif decision=='cancel':
        h.api('task.cancel',id=task)
    elif decision=='expire':
        h.clock[0] += 121
    before, offset = ledgers(h), len(h.calls)
    view = h.api('task.media_display',ids=[task])[task]
    assert h.calls[offset:]==['media.peek']
    assert ledgers(h)==before
    assert h.core.calls(task)[0]['result']['code']=='USER_APPROVAL_REQUIRED'
    assert ('/approve '+key in view['message']) == (decision=='pending')
    if decision=='approve':
        assert view=={'status':'SUCCEEDED','message':confirmed['message']}
        assert len(list(path.parent.glob('out-*.srt')))==1
    else:
        assert view['status']==('PENDING' if decision=='pending' else 'REJECTED')
        assert not list(path.parent.glob('out-*.srt'))
    if decision=='expire':
        assert h.bridge.themis.row(SESSION,key)['state']=='PENDING'  # display never closes it


@pytest.mark.parametrize('action', ['repair','verify'])
def test_console_tasks_and_first_resume_after_dike_result(h,action,tmp_path,monkeypatch,capsys):
    from core.execution import console
    path,cmd = stage(h.bridge_store.root,'repair',subtitles())
    if action=='verify':
        previous,copy_id = h.begin(cmd)
        h.approve(copy_id)
        h.finish(previous)
        cmd = '/local-media verify '+copy_id
    ident,key = h.begin(cmd)
    confirmed=h.approve(key)
    assert confirmed['status']==('SUCCEEDED' if action=='repair' else 'OBSERVED')
    assert '/approve '+key in h.api('task.status',id=ident)['answer']  # reproduced historical row
    pointer=tmp_path/'console-session.json'
    cursor=max(e['seq'] for e in h.api('task.events') if e['task_id']==ident and e['kind']=='TASK_FINISHED')-1
    console.save_session(pointer,SESSION,cursor)
    monkeypatch.setattr(console,'saved_session',lambda:(SESSION,pointer))

    class Client:
        def request(self,op,**args):
            reply=h.app.dispatch({'op':op,**args})
            if op=='task.resume' and reply['state']=='QUEUED':
                # Keep the original immediate reply while the real engine
                # emits its separate final event for this same task ID.
                assert '/approve '+key in reply['answer']
                h.task.run(ident)
            return reply

    offset=len(h.calls)
    text=iter(['/tasks '+ident,'/resume '+ident,'/tasks '+ident,'/exit'])
    voice=Mock()
    assert console.run(voice,client=Client(),read_input=lambda:next(text))
    output=capsys.readouterr().out
    assert '사용자 승인이 필요해' not in output and '/approve' not in output
    assert confirmed['message'] in output
    assert output.index(confirmed['message']) < output.index('같은 요청의 결과를 표시할게')
    assert output.rfind(confirmed['message']) > output.index('같은 요청의 결과를 표시할게')
    assert h.api('task.status',id=ident)['state']=='COMPLETED'
    assert h.calls[offset:]==['media.peek','status']
    assert len(list(path.parent.glob('out-*.srt')))==1
    voice.feed.assert_not_called()


def test_media_display_after_consumption_and_publish_before_confirmed_reread(h,monkeypatch):
    from core.execution import media_local
    class Interrupted(BaseException):
        pass
    original=media_local.published
    def interrupt(*args):
        original(*args)
        raise Interrupted
    monkeypatch.setattr(media_local,'published',interrupt)
    path,cmd=stage(h.bridge_store.root,'repair',subtitles())
    task,key=h.begin(cmd)
    with pytest.raises(Interrupted):
        h.approve(key)
    h.restart_bridge()
    h.restart_core()
    assert h.bridge.themis.row(SESSION,key)['state']=='CONSUMED'
    before=ledgers(h)
    view=h.api('task.media_display',ids=[task])[task]
    assert ledgers(h)==before and h.calls==['media.peek']
    assert view['status']=='UNKNOWN' and '이미 처리' in view['message'] and '/approve' not in view['message']
    assert h.core.calls(task)[0]['result']['code']=='USER_APPROVAL_REQUIRED'
    assert h.api('task.resume',id=task)['state']=='UNKNOWN'
    assert h.calls==['media.peek','status']
    assert len(list(path.parent.glob('out-*.srt')))==1


@pytest.mark.parametrize('unavailable', [False,True])
def test_console_initial_pending_or_neutral_on_peek_timeout(h,unavailable,tmp_path,monkeypatch,capsys):
    from core.execution import console
    _,cmd=stage(h.bridge_store.root,'audio',audio()[0])
    if unavailable:
        h.task.adapters.media_peer=Mock()
        h.task.adapters.media_peer.request.side_effect=TimeoutError()
    pointer=tmp_path/'console-new.json'
    monkeypatch.setattr(console,'saved_session',lambda:(None,pointer))
    created=[]

    class Client:
        def request(self,op,**args):
            reply=h.app.dispatch({'op':op,**args})
            if op=='task.submit':
                created.append(reply['id'])
                h.task.run(reply['id'])
            return reply

    text=iter([cmd,'/exit'])
    assert console.run(Mock(),client=Client(),read_input=lambda:next(text),session=SESSION)
    output=capsys.readouterr().out
    key=h.core.calls(created[0])[0]['id']
    if unavailable:
        assert '현재 결과를 확인하지 못했어' in output and '/approve' not in output
        assert h.task.adapters.media_peer.request.call_count==1
    else:
        assert '/approve '+key in output
    assert h.calls.count('call')==1 and 'status' not in h.calls and 'intent.cancel' not in h.calls


def test_media_display_bounded_snapshot_and_isolated_authority(h):
    _,cmd=stage(h.bridge_store.root,'repair',subtitles())
    task,key=h.begin(cmd)
    revision=h.core.calls(task)[0]['revision']
    class NoDispatchLock:
        def __enter__(self):
            pytest.fail('display should not wait for the Bridge execution lock')
    h.bridge.lock=NoDispatchLock()
    before=ledgers(h)
    assert h.api('task.media_display',ids=[task])[task]['status']=='PENDING'
    assert h.app.dispatch({'op':'task.media_display','session':OTHER,'ids':[task]})=={}
    request={'op':'media.peek','session':SESSION,'requests':{key:revision}}
    assert h.bridge.dispatch({**request,'session':OTHER})=={}
    assert h.bridge.dispatch({**request,'requests':{key:'0'*64}})=={}
    with pytest.raises(ValueError,match='INVALID_MEDIA_DISPLAY'):
        h.api('task.media_display',ids=[task]*21)
    assert ledgers(h)==before

    # Same database, but wrong project cannot peek at either ledger.
    with StoreContext(Store(h.core.root,project='other-project')) as core, \
            StoreContext(Store(h.bridge_store.root,project='other-project')) as bridge_store:
        from core.execution.media_status import bridge_display, core_display
        assert bridge_display(bridge_store,h.bridge.themis,True,SESSION,request['requests'])=={}
        assert core_display(core,h.task.adapters,SESSION,[task])=={}


class StoreContext:
    def __init__(self, store):self.store=store
    def __enter__(self):return self.store
    def __exit__(self,*args):self.store.close()


BRIDGE_PROCESS = r'''
import os,sys
from pathlib import Path
from core.execution import bridge
from core.execution.catalog import Catalog
root=Path(sys.argv[1])
bridge.operator_context=lambda:{'synthetic':True}
bridge.Catalog=lambda **kw:Catalog(provider=dict,**kw)
bridge.grant_socket=lambda *args:None  # same-UID fixture, not an ACL proof
dispatch=bridge.Bridge.dispatch
def guarded(self,request):
    assert not request['op'].startswith('model.')
    return dispatch(self,request)
bridge.Bridge.dispatch=guarded
bridge.serve(root/'bridge',root/'b.sock',os.getuid(),root,require_approval=True,enable_local_media=True)
'''
CORE_PROCESS = r'''
import os,socket,sys
from pathlib import Path
from core.execution.engine import Task
from core.execution.isolated import RemoteAdapters,RemoteCatalog
from core.execution.peers import PeerClient
from core.execution.service import Application,serve
from core.execution.store import Store

with socket.socket(fileno=int(sys.argv[2])) as sync:
    sync.settimeout(15)

    def checkpoint(mark):
        sync.sendall(mark)
        assert sync.recv(1) == mark

    class CheckpointStore(Store):
        def event(self, session, task, kind, payload, **kwargs):
            super().event(session, task, kind, payload, **kwargs)
            if kind == 'TOOL_RESULT' and payload['result']['code'] == 'USER_APPROVAL_REQUIRED':
                checkpoint(b'E')  # The event is committed and readable, but finish has not run.
                with self.lock:
                    checkpoint(b'L')  # A concurrent best-effort display cannot read Core now.

    class CheckpointTask(Task):
        def run(self, ident):
            super().run(ident)
            checkpoint(b'D')  # Park the worker outside the ledger lock, including after resume.

    root=Path(sys.argv[1]);store=CheckpointStore(root/'core')
    peer=PeerClient(root/'b.sock',os.getuid(),timeout=4)
    def no_model(*args):raise AssertionError('unexpected model route')
    task=CheckpointTask(store,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,store,themis=True),
                        planner=no_model,selector=no_model,responder=no_model,dialogue=no_model)
    serve(store.root,root/'c.sock',application=Application(store,task),proactive=False)
'''


def test_real_ipc_three_synthetic_inputs(tmp_path):
    root=tmp_path/'ipc'
    root.mkdir(mode=0o700)
    home=root/'empty-home'
    home.mkdir(mode=0o700)
    env={'PATH':os.environ.get('PATH',''),'HOME':str(home),'RIO_PROJECT_ID':'test-media',
         'PYTHON_DOTENV_DISABLED':'1','XDG_CONFIG_HOME':str(home)}

    def until(probe):
        for _ in range(200):
            value=probe()
            if value:return value
            time.sleep(.025)
        pytest.fail('bounded IPC wait exhausted')

    def start(stack,script,sock,control_fd=None):
        fds=() if control_fd is None else (control_fd,)
        process=subprocess.Popen([sys.executable,'-B','-u','-c',script,str(root),*map(str,fds)],env=env,
                                 stdout=subprocess.DEVNULL,stderr=subprocess.PIPE,pass_fds=fds)
        def stop():
            if process.poll() is None:
                process.terminate()
            try:process.wait(timeout=4)
            except subprocess.TimeoutExpired:process.kill();process.wait(timeout=3)
            process.stderr.close()
        stack.callback(stop)
        peer=PeerClient(root/sock,os.getuid(),timeout=2)
        def ready():
            assert process.poll() is None, process.stderr.read().decode() if process.poll() is not None else ''
            try:return peer if peer.request('health')['ready'] else None
            except (OSError,ValueError):return None
        return until(ready)

    with ExitStack() as stack:
        start(stack,BRIDGE_PROCESS,'b.sock')
        control, child=socket.socketpair()
        stack.enter_context(control)
        control.settimeout(15)
        with child:
            core=start(stack,CORE_PROCESS,'c.sock',child.fileno())
        stack.callback(control.close)  # Release any blocked checkpoint before stopping the child.
        operator=PeerClient(root/'approval.sock',os.getuid(),timeout=3)
        for action,raw,metric,expected in [('audio',audio()[0],'peak_pcm',32768),('screen',screen(),'changed_pixels',2),
                                          ('repair',subtitles(),'overlaps_before',2)]:
            path,cmd=stage(root/'bridge',action,raw)
            task=core.request('task.submit',session=SESSION,request=cmd)['id']
            assert control.recv(1)==b'E'
            events=[e for e in core.request('task.events',session=SESSION) if e['task_id']==task]
            result, = [e['payload']['result'] for e in events if e['kind']=='TOOL_RESULT']
            assert (result['status'],result['code'],result['confirmation'])==('UNKNOWN','USER_APPROVAL_REQUIRED','NONE')
            key=result['request_id']
            assert not any(e['kind']=='TASK_FINISHED' for e in events)
            control.sendall(b'E')
            assert control.recv(1)==b'L'
            # TOOL_RESULT is history, not a guarantee that a live view is readable.
            assert core.request('task.media_display',session=SESSION,ids=[task])=={}
            control.sendall(b'L')
            assert control.recv(1)==b'D'
            assert core.request('task.status',session=SESSION,id=task)['state']=='UNKNOWN'
            assert core.request('task.media_display',session=SESSION,ids=[task])[task]['status']=='PENDING'
            assert not list(path.parent.glob('out-*'))
            review=operator.request('review',session=REVIEWER,request_id=key)
            actual=operator.request('decide',session=REVIEWER,origin_session=SESSION,request_id=key,
                                    digest=review['digest'],nonce=review['nonce'],choice='once')['result']
            assert actual['evidence'][metric]==expected
            assert core.request('task.media_display',session=SESSION,ids=[task])[task]=={
                'status':actual['status'],'message':actual['message']}
            assert core.request('tool.status',session=SESSION,request_id=key)==actual
            core.request('task.resume',session=SESSION,id=task)
            control.sendall(b'D')
            assert control.recv(1)==b'D'
            assert core.request('task.status',session=SESSION,id=task)['state']=='COMPLETED'
            starts=[e['payload']['request_id'] for e in core.request('task.events',session=SESSION)
                    if e['task_id']==task and e['kind']=='TOOL_START']
            assert starts==[key]
            if action=='repair':assert path.with_name('out-'+key+'.srt').read_bytes()==subtitles(fixed=True)
            control.sendall(b'D')
