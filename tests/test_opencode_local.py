from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import threading
import pytest
import core.execution.opencode_local as opencode_local
from core.execution.opencode_local import OpenCodeLocalRunner, register_opencode, sha, _source
from core.execution.coding import RunReceipt, captured_binding
from core.execution.adapters import Adapters
from core.execution.bridge import Bridge
from core.execution.catalog import Catalog
from core.execution.engine import Task
from core.execution.isolated import RemoteAdapters, RemoteCatalog
from core.execution.plugins import PluginSet
from core.execution.store import Store
from core.execution.types import fingerprint
from test_coding_work_memory import assert_verified_publication
from test_p5_coding_job import SESSION,confirm

REQUEST='Python 합계 프로그램을 구현하라.\n정수 목록의 합을 반환하는 total 함수를 작성하고 테스트를 제출해 줘.'

MODEL_ID='registered-local-exact-model'
CODE='def total(numbers):\n    return sum(numbers)'

@contextmanager
def provider_server(document):
    requests=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def do_POST(self):
            body=json.loads(self.rfile.read(int(self.headers.get('Content-Length','0'))) or b'{}')
            requests.append(body)
            payload=json.dumps(document(body),ensure_ascii=False).encode()
            self.send_response(200)
            self.send_header('Content-Type','application/json')
            self.send_header('Content-Length',str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler)
    server.daemon_threads=True
    thread=threading.Thread(target=lambda:server.serve_forever(poll_interval=0.05),daemon=True)
    thread.start()
    try:
        yield requests,f'http://127.0.0.1:{server.server_address[1]}/v1/chat/completions'
    finally:
        server.shutdown()
        server.server_close()
VALIDATOR=b'''import unittest\nfrom solution import total\nclass Fixture(unittest.TestCase):\n    def test_positive(self): self.assertEqual(total([1,2,3]),6)\n    def test_empty(self): self.assertEqual(total([]),0)\n    def test_negative(self): self.assertEqual(total([-3,2]),-1)\n'''

def fixture_response(code):
    chunks=[]
    for delta,finish in [({'role':'assistant','content':code},None),({},'stop')]:
        obj={'id':'chatcmpl-fixture','object':'chat.completion.chunk','created':1,'model':'local-fixture',
             'choices':[{'index':0,'delta':delta,'finish_reason':finish}]}
        chunks.append('data: '+json.dumps(obj)+'\n\n')
    return (''.join(chunks)+'data: [DONE]\n\n').encode()

@pytest.mark.parametrize('code,expected',[('def total(numbers):\n    return sum(numbers)\n','OBSERVED'),
    ('def total(numbers):\n    return 0\n','FAILED'),('import os\ndef total(numbers):\n    return 0\n','UNKNOWN')])
@pytest.mark.skipif(os.environ.get('RIO_TEST_OPENCODE_SYNTHETIC_CLI')!='1',reason='optional synthetic OpenCode CLI lane')
def test_actual_opencode_cli_with_synthetic_provider_and_approval(tmp_path,code,expected):
    binary=shutil.which('opencode')
    if not binary or not Path('/usr/bin/bwrap').is_file():pytest.skip('local OpenCode/bwrap unavailable')
    root=tmp_path/'jobs';root.mkdir(mode=0o700);calls=[]
    def backend(request):
        calls.append(request)
        return fixture_response(code)
    runner=OpenCodeLocalRunner(binary=binary,expected_sha256=sha(binary),approved_request=REQUEST,validator=VALIDATOR,backend=backend)
    s=Store(tmp_path/'bridge',project='synthetic-coding');c=Store(tmp_path/'core',project='synthetic-coding')
    plugins=PluginSet([register_opencode(s,root,runner)])
    bridge=Bridge(s,catalog=Catalog(provider=lambda:{},plugins=plugins),adapters=Adapters(s,plugins=plugins),require_approval=True)
    assert bridge.catalog.resolve('Python 다른 프로그램을 구현하라.',None)['kind']=='clarify'
    class Peer:
        def request(self,op,**kwargs):return bridge.dispatch({'op':op,**kwargs})
    def unexpected(*a,**k):pytest.fail('unexpected model call')
    try:
        peer=Peer();task=Task(c,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,c,themis=True),
                             dialogue=unexpected,selector=unexpected,planner=unexpected,responder=unexpected)
        row=task.submit(SESSION,REQUEST);task.run(row['id']);call,=c.calls(row['id']);key=call['id']
        assert calls==[] and not list(root.iterdir())
        result=confirm(bridge,{'request_id':key})['result']
        assert result['status']==expected, result
        assert calls==[REQUEST]
        if expected=='OBSERVED':
            assert result['evidence']['tests_passed']==3 and result['evidence']['test_log_sha256']==sha(root/key/'test.log')
        elif expected=='FAILED':
            assert result['evidence']['tests_failed']==2
        else:assert not (root/key/'solution.py').exists()
        task.resume(SESSION,row['id']);task.run(row['id'])
        assert c.task(row['id'])['state']=={'OBSERVED':'COMPLETED','FAILED':'FAILED','UNKNOWN':'UNKNOWN'}[expected]
        assert bridge.status(SESSION,key)['result']['status']==expected and calls==[REQUEST]
    finally:c.close();s.close()


def test_source_rejects_effectful_output_and_incomplete_session():
    def trace(code,reason='stop'):
        return '\n'.join(json.dumps(x) for x in [{'type':'step_start','sessionID':'x','part':{}},{'type':'text','sessionID':'x','part':{'text':code}},
            {'type':'step_finish','sessionID':'x','part':{'reason':reason}}]).encode()
    for code in ['import os\ndef total(numbers): return 0','def total(numbers): return open("x")','def total(numbers): return numbers.__class__']:
        with pytest.raises(ValueError):_source(trace(code))
    with pytest.raises(ValueError):_source(trace('def total(numbers): return sum(numbers)','length'))
    assert _source(trace('def total(numbers): return sum(numbers)'))==b'def total(numbers): return sum(numbers)\n'


@pytest.mark.skipif(os.environ.get('RIO_TEST_OPENCODE_SYNTHETIC_CLI')!='1',reason='optional synthetic OpenCode CLI lane')
def test_real_bridge_approval_socket_with_opencode(tmp_path):
    import multiprocessing
    import tempfile
    import time
    from core.execution.peers import PeerClient
    import core.execution.bridge as module
    binary=shutil.which('opencode')
    if not binary or not Path('/usr/bin/bwrap').is_file():pytest.skip('local OpenCode/bwrap unavailable')
    with tempfile.TemporaryDirectory(prefix='ocipc-') as directory:
        root=Path(directory);jobs=root/'jobs';jobs.mkdir(mode=0o700)
        def backend(request):
            assert request==REQUEST
            with (root/'model-calls').open('a') as f:f.write('1\n')
            return fixture_response('def total(numbers):\n    return sum(numbers)\n')
        runner=OpenCodeLocalRunner(binary=binary,expected_sha256=sha(binary),approved_request=REQUEST,validator=VALIDATOR,backend=backend)
        with pytest.raises(ValueError,match='OPENCODE_EXPLICIT_APPROVAL_REQUIRED'):
            module.serve(root/'blocked',root/'blocked.sock',os.getuid(),root,opencode_runner=runner,opencode_root=jobs)
        assert not (root/'blocked').exists()
        def child():
            os.environ['RIO_PROJECT_ID']='synthetic-coding'
            # Same-UID test lane, not an operating ACL bypass. Actual
            # SO_PEERCRED and distinct approval socket remain in use.
            module.grant_socket=lambda *_:None
            module.Catalog=lambda **kw:Catalog(provider=lambda:{},**kw)
            module.serve(root/'bridge',root/'core.sock',os.getuid(),root,require_approval=True,opencode_runner=runner,opencode_root=jobs)
        process=multiprocessing.get_context('fork').Process(target=child)
        process.start()
        store=None
        try:
            peer=PeerClient(root/'core.sock',os.getuid(),timeout=25)
            approval=PeerClient(root/'approval.sock',os.getuid(),timeout=25)
            deadline=time.monotonic()+8
            while time.monotonic()<deadline:
                if not process.is_alive():pytest.fail('Bridge exited')
                try:approval.request('pending',session=SESSION)
                except (OSError,ValueError):time.sleep(.05)
                else:break
            else:pytest.fail('Bridge startup timeout')
            store=Store(root/'core',project='synthetic-coding')
            def unexpected(*a,**k):pytest.fail('unexpected model call')
            task=Task(store,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,store,themis=True),dialogue=unexpected,selector=unexpected,planner=unexpected,responder=unexpected)
            row=task.submit(SESSION,REQUEST);task.run(row['id']);call,=store.calls(row['id']);key=call['id']
            assert not (root/'model-calls').exists() and not list(jobs.iterdir())
            preview=approval.request('preview',session=SESSION,request_id=key)
            decision=approval.request('confirm',session=SESSION,request_id=key,digest=preview['digest'],nonce=preview['nonce'])
            assert decision['result']['status']=='OBSERVED' and decision['result']['evidence']['tests_passed']==3
            task.resume(SESSION,row['id']);task.run(row['id'])
            assert store.task(row['id'])['state']=='COMPLETED'
            assert (root/'model-calls').read_text()=='1\n'
            assert peer.request('status',session=SESSION,request_id=key)['result']['status']=='OBSERVED'
            assert (root/'model-calls').read_text()=='1\n'
        finally:
            if store:store.close()
            process.terminate();process.join(8)
            if process.is_alive():process.kill();process.join(3)

def test_registered_scope_mismatch_stops_without_dialogue_or_tool_records(tmp_path):
    binary=tmp_path/'unused-opencode';binary.write_text('#!/bin/sh\n');binary.chmod(0o700)
    def backend(request):pytest.fail('out-of-scope request must not reach runner')
    runner=OpenCodeLocalRunner(binary=binary,expected_sha256=sha(binary),approved_request=REQUEST,validator=VALIDATOR,backend=backend)
    s=Store(tmp_path/'bridge',project='synthetic-coding');c=Store(tmp_path/'core',project='synthetic-coding')
    root=tmp_path/'jobs';root.mkdir(mode=0o700)
    plugins=PluginSet([register_opencode(s,root,runner)])
    bridge=Bridge(s,catalog=Catalog(provider=lambda:{},plugins=plugins),adapters=Adapters(s,plugins=plugins),require_approval=True)
    out_of_scope='Python 다른 프로그램을 구현하라.'
    mismatch={'kind':'clarify','question':'등록된 격리 코딩 작업 범위와 일치하지 않아. 승인이나 실행을 시작하지 않았어.','coding_unavailable':True}
    assert bridge.catalog.resolve(out_of_scope,None)==mismatch
    assert bridge.catalog.resolve(REQUEST,None)=={'kind':'tool','name':'plugin.coding.job','arguments':{'project':'synthetic-coding','request':REQUEST},'explicit':True}
    class Peer:
        def request(self,op,**kwargs):return bridge.dispatch({'op':op,**kwargs})
    dialogue_calls=[]
    def dialogue(session,request,capabilities):
        dialogue_calls.append(request)
        return {'version':1,'kind':'reply','message':'Python은 코드를 작성하는 언어야.'}
    def unexpected(*a,**k):pytest.fail('unexpected model call')
    try:
        peer=Peer();task=Task(c,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,c,themis=True),
                             dialogue=dialogue,selector=unexpected,planner=unexpected,responder=unexpected)
        row=task.submit(SESSION,out_of_scope);task.run(row['id'])
        stored=c.task(row['id'])
        assert stored['state']=='WAITING_INPUT' and stored['request']==out_of_scope
        assert stored['answer']==mismatch['question']
        assert dialogue_calls==[] and c.calls(row['id'])==[] and s.rows('SELECT * FROM calls')==[]
        assert captured_binding(c,stored)==fingerprint(out_of_scope)
        assert not list(root.iterdir())
        question='Python 코드 작성 방법만 설명해 줘'
        row=task.submit(SESSION,question);task.run(row['id'])
        stored=c.task(row['id'])
        assert stored['state']=='COMPLETED' and stored['answer']=='Python은 코드를 작성하는 언어야.'
        assert dialogue_calls==[question] and c.calls(row['id'])==[] and not list(root.iterdir())
    finally:c.close();s.close()


@pytest.mark.parametrize('variant,error',[
    ('exact',None),('missing','LOCAL_RESPONSE_MODEL_MISMATCH'),
    ('mismatch','LOCAL_RESPONSE_MODEL_MISMATCH'),
    ('fixture_alias','LOCAL_RESPONSE_MODEL_MISMATCH'),
    ('truncated','LOCAL_RESPONSE_LENGTH')])
def test_local_backend_binds_exact_provider_response_model(monkeypatch,variant,error):
    def document(body):
        doc={'choices':[{'message':{'content':CODE},'finish_reason':'length' if variant=='truncated' else 'stop'}]}
        if variant in {'exact','truncated'}:doc['model']=MODEL_ID
        elif variant=='mismatch':doc['model']=MODEL_ID+'-other'
        elif variant=='fixture_alias':doc['model']=opencode_local.MODEL
        return doc
    with provider_server(document) as (requests,url):
        monkeypatch.setattr(opencode_local,'LOCAL_URL',url)
        if error:
            with pytest.raises(ValueError,match=error):
                opencode_local._local_backend(REQUEST,model_id=MODEL_ID)
        else:
            raw=opencode_local._local_backend(REQUEST,model_id=MODEL_ID)
            events=[json.loads(line[6:]) for line in raw.decode().splitlines() if line.startswith('data: {')]
            assert [e['choices'][0]['delta'].get('content') for e in events
                    if e['choices'][0]['delta'].get('content')]==[CODE]
            assert events[-1]['choices'][0]['finish_reason']=='stop'
        assert len(requests)==1 and requests[0]['model']==MODEL_ID
        assert requests[0]['messages'][-1]=={'role':'user','content':REQUEST}


@pytest.mark.parametrize('variant',['missing','mismatch','truncated'])
def test_runner_provider_model_failure_is_unknown_without_replay(tmp_path,monkeypatch,variant):
    binary=tmp_path/'fake-opencode';binary.write_text('#!/bin/sh\n');binary.chmod(0o700)
    def document(body):
        doc={'choices':[{'message':{'content':CODE},'finish_reason':'length' if variant=='truncated' else 'stop'}]}
        if variant=='mismatch':doc['model']=MODEL_ID+'-other'
        elif variant=='truncated':doc['model']=MODEL_ID
        return doc
    with provider_server(document) as (requests,url):
        monkeypatch.setattr(opencode_local,'LOCAL_URL',url)
        runner=OpenCodeLocalRunner(binary=binary,expected_sha256=sha(binary),approved_request=REQUEST,
                                   validator=VALIDATOR,local_model_id=MODEL_ID)
        def fake_run(argv,**kwargs):
            assert '/bin/sh' in argv
            relay=Path(argv[argv.index('/relay')-1])
            body={'model':opencode_local.MODEL,'messages':[{'role':'user','content':argv[-1]}]}
            with socket.socket(socket.AF_UNIX) as sock:
                sock.settimeout(5);sock.connect(str(relay/'model.sock'))
                sock.sendall(json.dumps(body,ensure_ascii=False).encode()+b'\n');sock.shutdown(socket.SHUT_WR)
                while sock.recv(4096):pass
            return subprocess.CompletedProcess(argv,0)
        monkeypatch.setattr(opencode_local.subprocess,'run',fake_run)
        root=tmp_path/'jobs';root.mkdir(mode=0o700)
        s=Store(tmp_path/'bridge',project='synthetic-coding');c=Store(tmp_path/'core',project='synthetic-coding')
        plugins=PluginSet([register_opencode(s,root,runner)])
        bridge=Bridge(s,catalog=Catalog(provider=lambda:{},plugins=plugins),adapters=Adapters(s,plugins=plugins),require_approval=True)
        class Peer:
            def request(self,op,**kwargs):return bridge.dispatch({'op':op,**kwargs})
        def unexpected(*a,**k):pytest.fail('unexpected model call')
        try:
            peer=Peer();task=Task(c,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,c,themis=True),
                                 dialogue=unexpected,selector=unexpected,planner=unexpected,responder=unexpected)
            row=task.submit(SESSION,REQUEST);task.run(row['id']);call,=c.calls(row['id']);key=call['id']
            assert requests==[] and not list(root.iterdir())
            result=confirm(bridge,{'request_id':key})['result']
            assert result['status']=='UNKNOWN' and result['code']=='CODING_RESULT_UNCONFIRMED',result
            assert len(requests)==1 and requests[0]['model']==MODEL_ID
            job=root/key
            assert not (job/'solution.py').exists() and not (job/'test.log').exists()
            status=json.loads((job/'worker-status.json').read_text())
            expected='LOCAL_RESPONSE_LENGTH' if variant=='truncated' else 'LOCAL_RESPONSE_MODEL_MISMATCH'
            assert expected in status['stage'] and status['model_calls']==1 and status['exact_prompt'] is True
            task.resume(SESSION,row['id']);task.run(row['id'])
            assert c.task(row['id'])['state']=='UNKNOWN'
            assert len(requests)==1 and bridge.status(SESSION,key)['result']['status']=='UNKNOWN'
        finally:c.close();s.close()
