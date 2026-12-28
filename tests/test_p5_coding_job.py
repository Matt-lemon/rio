import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest

import pytest
from core.dialogue_contract import DialogueDecision
from core.execution.adapters import Adapters
from core.execution.bridge import Bridge
from core.execution.catalog import Catalog
from core.execution.coding import NAME,RunReceipt,call_request,registration,explicit_coding_request,_without_markdown_code
from core.execution.engine import Task
from core.execution.isolated import RemoteAdapters,RemoteCatalog
from core.execution.plugins import PluginSet
from core.execution.service import Application
from core.execution.store import Store
from core.execution.themis_desktop import Desktop,coding_details
from core.execution.types import encoded,fingerprint

SESSION='a'*32
REQ='Python 3.12 표준 라이브러리만 사용하여 작은 합계 프로그램을 구현하라. 실제 파일을 작성하고 테스트 로그를 제출해 줘.'
RAFT='Python 3.12 표준 라이브러리만 사용하여 5노드 Raft 분산 합의 엔진을 처음부터 독립적으로 구현하라.\n**필수 요구사항**\n- 리더 선출 및 로그 복제, 과반수 커밋\n- 네트워크 분할, 메시지 손실·지연·중복·순서 역전\n- 노드 충돌 및 재시작\n- 스냅샷 생성 및 InstallSnapshot\n- 안전성 불변식 자동 검증\n- BFS 4,000개 및 DFS 6,000개 상태 탐색\n- 무작위 장애 테스트 20회\n- 고의 결함 주입, 반례 탐색 및 최소화\n**완료 조건**\n1. 상태 탐색 중 리더 교체 이후 새로운 리더의 커밋을 실제로 관측할 것.\n2. 팔로워의 스냅샷 설치를 실제로 관측할 것.\n3. 두 사건의 재현 가능한 전이 경로를 제출할 것.\n4. 소스코드를 실제로 실행하고 테스트 로그를 제출할 것.\n관측하지 못한 조건이 있으면 완료로 판정하지 말 것.'
SHA='1'*64

def actual_runner(request,job):
    # Fixed, harmless synthetic runner only, executed in test bwrap with no
    # real mounted project, network or credential environment. No user source
    # or command is evaluated. Its scope is one known fixture.
    assert request==REQ
    (job/'solution.py').write_text('def total(numbers):\n    return sum(numbers)\n',encoding='utf-8')
    (job/'test_solution.py').write_text(
        'import unittest\nfrom solution import total\nclass Total(unittest.TestCase):\n'
        '    def test_positive(self): self.assertEqual(total([1,2,3]),6)\n'
        '    def test_empty(self): self.assertEqual(total([]),0)\n',encoding='utf-8')
    with (job/'test.log').open('wb') as log:
        done=subprocess.run([sys.executable,'-B','-m','unittest','-v','test_solution'],
                            cwd=job,env={'PATH':'/usr/bin:/bin','HOME':str(job),'LANG':'C.UTF-8'},
                            stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,timeout=10,check=False)
    text=(job/'test.log').read_text()
    match=re.search(r'Ran (\d+) tests?',text)
    if done.returncode:
        return RunReceipt('FAILED',done.returncode)
    assert match and text.rstrip().endswith('OK')
    return RunReceipt('OBSERVED',done.returncode,int(match[1]),0,'solution.py','test.log')

def on_bridge(tmp_path, runner=actual_runner, approval=True):
    s=Store(tmp_path/'bridge',project='synthetic-coding')
    root=tmp_path/'jobs';root.mkdir(mode=0o700)
    seen=[]
    def wrap(request,job):
        seen.append(job.name)
        return runner(request,job)
    plugins=PluginSet([registration(s,root,wrap,SHA)])
    cat=Catalog(provider=lambda:{},plugins=plugins)
    bridge=Bridge(s,catalog=cat,adapters=Adapters(s,plugins=plugins),require_approval=approval)
    s.session(SESSION)
    return s,root,seen,cat,bridge

def request(cat,task=REQ,args=None,key='coding_request_01'):
    return call_request(SESSION,args if args is not None else {'project':'synthetic-coding','request':task},
                        cat.describe(NAME)['revision'],key)

def confirm(bridge,req):
    p=bridge.approval_dispatch({'op':'preview','session':SESSION,'request_id':req['request_id']},os.getuid())
    return bridge.approval_dispatch({'op':'confirm','session':SESSION,'request_id':req['request_id'],
                                     'digest':p['digest'],'nonce':p['nonce']},os.getuid())

def test_screenshot_recognized_and_unregistered_is_specific(tmp_path):
    assert explicit_coding_request(RAFT)
    cat=Catalog(provider=lambda:{})
    d=cat.resolve(RAFT,None)
    assert d['kind']=='clarify' and d['coding_unavailable']
    assert '코딩 작업자' in d['question'] and '실행은 하지 않았어' in d['question']
    s,root,seen,cat,b=on_bridge(tmp_path)
    try:
        d=cat.resolve(RAFT,None)
        assert d=={'kind':'tool','name':NAME,'arguments':{'project':'synthetic-coding','request':RAFT},'explicit':True}
        assert not seen and not list(root.iterdir())
    finally:s.close()

@pytest.mark.parametrize('words',['리오야 부탁할게','Python이 뭐야?','Python 코드 작성 방법만 설명해 줘','Python 코드를 작성하지 마',
    'Python 코드 구현해 줘?','> Python 코드 구현하라','"Python 코드 구현하라"','Python 프로그램 만들 수 있을까',
    'Python 코드 구현해 줘. 실행 금지'])
def test_ambiguous_or_negative_is_not_proposal(words):
    assert not explicit_coding_request(words)

def test_actual_synthetic_files_tests_and_approval_once(tmp_path):
    s,root,seen,cat,b=on_bridge(tmp_path)
    try:
        req=request(cat)
        assert b.dispatch(req)['result']['code']=='USER_APPROVAL_REQUIRED'
        assert not seen and not list(root.iterdir())
        r=confirm(b,req)['result']
        assert r['status']=='OBSERVED' and r['confirmation']=='CODING_TEST_OBSERVED'
        assert r['evidence']['tests_passed']==2 and r['evidence']['tests_failed']==0
        job=root/req['request_id']
        for file,sha in [('artifact','artifact_sha256'),('test_log','test_log_sha256')]:
            assert hashlib.sha256((job/r['evidence'][file]).read_bytes()).hexdigest()==r['evidence'][sha]
        assert b.dispatch(req)['result']==r and seen==[req['request_id']]
    finally:s.close()

def test_bridge_rejects_unapproved_and_mismatched_arguments(tmp_path):
    s,root,seen,cat,b=on_bridge(tmp_path,approval=False)
    try:
        with pytest.raises(ValueError,match='CODING_APPROVAL_REQUIRED'):b.dispatch(request(cat))
        assert not seen
    finally:s.close()

@pytest.mark.parametrize('change',['request','project','path','executable','ambiguous'])
def test_bridge_rejects_unbound_or_model_supplied_execution_fields(tmp_path,change):
    s,root,seen,cat,b=on_bridge(tmp_path)
    try:
        req=request(cat)
        if change=='request':req['args']['request']='Python 다른 코드를 구현하라'
        else:
            if change=='project':req['args']['project']='other'
            elif change=='path':req['args']['path']='../../private'
            elif change=='executable':req['args']['executable']='/bin/sh'
            else:req['args']['request']='리오야 부탁할게'
            req=call_request(SESSION,req['args'],req['revision'],req['request_id'])
        with pytest.raises(ValueError):b.dispatch(req)
        assert not seen and not list(root.iterdir())
    finally:s.close()

def test_direct_runner_cannot_skip_bridge_approval(tmp_path):
    s,root,seen,cat,b=on_bridge(tmp_path)
    try:
        t=b.engine.submit(SESSION,REQ);claim=s.claim_task(t['id'])
        req=request(cat)
        r=b.engine.runner.call(claim,NAME,req['args'],req['request_id'],req['revision'],b.engine.browser(SESSION))
        assert r.status=='REJECTED' and r.code=='CODING_APPROVAL_REQUIRED' and not seen
    finally:s.close()

@pytest.mark.parametrize('mode',['pending','failed','fabricated','exception','symlink'])
def test_result_without_observed_artifact_and_tests_never_succeeds(tmp_path,mode):
    def r(request,job):
        if mode=='pending':return RunReceipt('PENDING')
        if mode=='failed':return RunReceipt('FAILED',1)
        if mode=='exception':raise subprocess.TimeoutExpired('fixture',1)
        if mode=='symlink':
            (job/'solution.py').symlink_to('/usr/bin/python3')
            (job/'test.log').write_text('OK')
        return RunReceipt('OBSERVED',0,2,0,'solution.py','test.log')
    s,root,seen,cat,b=on_bridge(tmp_path,r)
    try:
        req=request(cat);b.dispatch(req);result=confirm(b,req)['result']
        assert result['status']==('FAILED' if mode=='failed' else 'UNKNOWN')
        assert b.dispatch(req)['result']['status']==result['status'] and seen==[req['request_id']]
    finally:s.close()

def test_existing_job_directory_is_never_launched(tmp_path):
    s,root,seen,cat,b=on_bridge(tmp_path)
    try:
        req=request(cat);(root/req['request_id']).mkdir(mode=0o700)
        b.dispatch(req);result=confirm(b,req)['result']
        assert result['status']=='UNKNOWN' and result['code']=='CODING_EXISTING_JOB' and not seen
    finally:s.close()

def test_core_bridge_flow_uses_bound_proposal_not_selector(tmp_path):
    s,root,seen,cat,b=on_bridge(tmp_path)
    c=Store(tmp_path/'core',project='synthetic-coding')
    class Peer:
        def request(self,op,**kwargs):return b.dispatch({'op':op,**kwargs})
    def unexpected(*a,**k):raise AssertionError('generic selector/dialogue must not replace explicit coding task')
    try:
        peer=Peer()
        task=Task(c,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,c,themis=True),
                  dialogue=unexpected,selector=unexpected,planner=unexpected,responder=unexpected)
        item=task.submit(SESSION,REQ);task.run(item['id'])
        before=c.task(item['id']);calls=c.calls(item['id'])
        assert before['state']!='COMPLETED' and not seen and len(calls)==1
        key=calls[0]['id'];assert calls[0]['name']==NAME
        result=confirm(b,{'request_id':key})['result'];assert result['status']=='OBSERVED'
        task.resume(SESSION,item['id']);task.run(item['id'])
        assert c.task(item['id'])['state']=='COMPLETED'
        assert len(c.calls(item['id']))==1 and seen==[key]
    finally:c.close();s.close()


def test_completed_id_cannot_rebind_original_request(tmp_path):
    s,root,seen,cat,b=on_bridge(tmp_path)
    try:
        req=request(cat);b.dispatch(req);confirm(b,req)
        with pytest.raises(ValueError,match='BRIDGE_OPERATION_FORBIDDEN'):
            b.dispatch({**req,'original_request':'Python 다른 코드를 구현하라'})
        assert len(seen)==1
    finally:s.close()

def test_unregistered_dialogue_runtime_returns_specific_blocker(tmp_path):
    s=Store(tmp_path/'state',project='synthetic-coding')
    def unexpected(*a,**k):raise AssertionError('unregistered coding must not be fabricated by dialogue')
    try:
        t=Task(s,catalog=Catalog(provider=lambda:{}),dialogue=unexpected,selector=unexpected,
               planner=unexpected,responder=unexpected)
        item=t.submit(SESSION,RAFT);t.run(item['id'])
        row=s.task(item['id'])
        assert row['state']=='WAITING_INPUT' and '코딩 작업자' in row['answer']
        assert not s.calls(item['id'])
    finally:s.close()


def test_evidence_noncompletion_clause_is_not_execution_negation(tmp_path):
    # Full prompt, transcribed in logical lines from the screenshot. Preserve
    # even the final conditional non-success clause in the tool arguments.
    assert explicit_coding_request(RAFT)
    assert explicit_coding_request(RAFT.replace('\n',' '))
    for request in (RAFT,RAFT.replace('\n',' ')):
        cat=Catalog(provider=lambda:{})
        unregistered=cat.resolve(request,None)
        assert unregistered['kind']=='clarify' and unregistered['coding_unavailable']
        assert '코딩 작업자' in unregistered['question']
    s,root,seen,cat,b=on_bridge(tmp_path)
    try:
        for request in (RAFT,RAFT.replace('\n',' ')):
            decision=cat.resolve(request,None)
            assert decision=={'kind':'tool','name':NAME,'arguments':{'project':'synthetic-coding','request':request},'explicit':True}
            assert decision['arguments']['request'].encode('utf-8')==request.encode('utf-8')
        assert not seen and not list(root.iterdir())
    finally:s.close()

@pytest.mark.parametrize('negation',['실행 금지. ','코드를 작성하지 마. ','구현하지 말 것. ','설명만 해 줘. '])
def test_actual_negative_still_denied_with_evidence_clause(negation):
    assert not explicit_coding_request(negation+RAFT)


class Lane:
    """Only synthetic SQLite, JSON round-trips and an inert recording runner."""
    def __init__(self, root, monkeypatch):
        self.root, self.now = root, 1000.
        self.jobroot = root/'jobs'
        self.jobroot.mkdir(mode=0o700)
        self.started, self.wire = [], []
        self.restart()
        monkeypatch.setattr('core.execution.themis_desktop.check_desktop', lambda *_: None)

    def execute(self, body, job):
        self.started.append((body.encode('utf-8'),job.name))
        # Synthetic completion fixture: canonical unittest summary, not a
        # claim that this boundary-only test ran a second test process.
        (job/'fixture.py').write_text('# synthetic only\n')
        (job/'fixture.log').write_text('\n' + '-'*70 + '\nRan 1 test in 0.001s\n\nOK\n')
        return RunReceipt('OBSERVED',0,1,0,'fixture.py','fixture.log')

    def restart(self):
        self.s = Store(self.root/'bridge',clock=lambda:self.now,project='synthetic-coding')
        self.c = Store(self.root/'core',clock=lambda:self.now,project='synthetic-coding')
        self.bridge_for(self.jobroot)
        def unexpected(*_a,**_kw):pytest.fail('unexpected external model call')
        self.task = Task(self.c,catalog=RemoteCatalog(self),adapters=RemoteAdapters(self,self.c,themis=True),
                         selector=unexpected,planner=unexpected,responder=unexpected,dialogue=unexpected)
        self.app = Application(self.c,task=self.task)
        self.app.dispatch({'op':'session.open','session':SESSION})
        self.desktop = Desktop(self,self.bridge.themis.source)

    def bridge_for(self, jobroot):
        plugins = PluginSet([registration(self.s,jobroot,self.execute,SHA)])
        self.cat = Catalog(provider=lambda:{},plugins=plugins)
        self.bridge = Bridge(self.s,catalog=self.cat,adapters=Adapters(self.s,plugins=plugins),require_approval=True)

    def request(self, op, **kwargs):
        wire = json.loads(encoded({'op':op,**kwargs}))
        if op=='call':
            self.wire.append(wire)
        reply = (self.bridge.approval_dispatch(wire,os.getuid(),desktop_pid=1) if op.startswith('gui.')
                 else self.bridge.dispatch(wire))
        return json.loads(encoded(reply))

    def submit(self, body):
        item=self.app.dispatch({'op':'task.submit','session':SESSION,'request':body})
        self.task.run(item['id'])
        return self.c.task(item['id'])

    def close(self):
        self.c.close()
        self.s.close()

@pytest.fixture
def lane(tmp_path,monkeypatch):
    obj=Lane(tmp_path,monkeypatch)
    try: yield obj
    finally: obj.close()


SHORT='Python 합계 프로그램을 구현하라.\n완료 조건: 고정 입력 검증 기록 제출. '
SHORT += 'x' * (120-len(SHORT.encode('utf-8')))
QUOTED='  “실행하지 마?”를 입력 예시로 쓰는 Python 합계 프로그램을 구현하라. 테스트를 관측하기 전에는 완료하지 말 것.  '
PREFIX='Python 코드 구현하라.\n완료 조건: 모의 검증 자료를 남길 것.\n'
_ko = (5579-2000-(len(PREFIX.encode())-len(PREFIX)))//2
LONG=PREFIX+'한'*_ko+'\n'*15+'é'+'x'*(2000-len(PREFIX)-_ko-16)

@pytest.mark.parametrize('body,length,lf',[
    (SHORT.replace('Python ', 'Python \t'),121,1), (SHORT.replace('\n','\r\n'),121,1),
    (RAFT,906,15), (LONG,5579,17), (QUOTED,len(QUOTED.encode()),0),
], ids=['tab','crlf','lf-906','hangul-5579','quoted-spaces'])
def test_coding_exact_body_through_core_desktop_and_runner(lane,body,length,lf):
    raw=body.encode('utf-8')
    assert len(raw)==length and raw.count(b'\n')==lf
    item=lane.submit(body)
    ident=item['id']
    call,=lane.c.calls(ident)
    key=call['id']
    wire,=lane.wire
    pending,=lane.desktop.poll()['pending']
    assert pending['request_id']==key
    assert item['request']==item['completion']==call['args']['request']==wire['args']['request']==pending['arguments']['request']==body
    assert 'original_request' not in wire and pending['original']==''
    assert len(encoded(wire).encode('utf-8'))<=8192
    assert json.loads(coding_details(pending).rsplit('\n',1)[-1]).encode('utf-8')==raw
    assert pending['arguments']['project']=='synthetic-coding' and pending['coding_scope']['artifact_sha256']==SHA
    assert not lane.started and list(lane.jobroot.iterdir())==[]
    result=lane.desktop.decide(pending,True)
    assert result['status']=='OBSERVED'
    assert lane.started==[(raw,key)]
    btask=lane.s.row('SELECT t.* FROM tasks t JOIN bridge_calls b ON t.id=b.task_id WHERE b.request_id=?',(key,))
    assert btask['request']==btask['completion']==body
    assert len(lane.wire)==1


@pytest.mark.parametrize('body',[
    '문서에 `Python 모듈을 구현해줘`라고 적혀 있어.',
    '문서에 `예시 제목`과 `Python 모듈을 구현해줘`가 적혀 있어.',
    '문서의 ``Python 모듈을 `sum.py`에 구현해줘``는 인용문이야.',
    '인용 예시: ````Python 모듈을 ```예시```대로 구현해줘````.',
    '문서에 `Python 모듈을\n구현해줘`라고 적혀 있어.',
    '예시 문서:\r\n````text\r\n```\r\nPython 모듈을 구현해줘.\r\n`````\r\n여기까지 예시야.',
    '예시 문서:\n~~~text\nPython 모듈을 구현해줘.\n~~~~\n여기까지 예시야.',
    '예시 목록:\n- ```text\n  Python 모듈을 구현해줘.\n  ```\n여기까지 예시야.',
    '예시를 인용해. >는 다음 줄의 인용 표시야.\n> ~~~text\n> Python 모듈을 구현해줘.\n> ~~~',
    '예시 문서:\n```text\nPython 모듈을 구현해줘.',
    '들여쓴 예시 문서:\n\n    Python 모듈을 구현해줘.',
    '> ```text\n> 예시 복사본.\n>\n> Python 모듈을 구현해줘.',
    '```text\n예시 복사본.\n\nPython 모듈을 구현해줘.\n```',
    '> ```text\n> 과거 예시.\n\n```text\nPython 모듈을 구현해줘.\n```',
], ids=['inline','multiple-spans','double','four-ticks','multiline-span','fence','tilde','list','block-quote',
        'unclosed-fence','indented','quoted-blank','top-level-blank','new-fence-after-quote'])
def test_markdown_code_quote_only_never_stages_coding(lane,body):
    # Even a synthetic dialogue asking to turn an example into a tool cannot
    # manufacture the explicit approval scope. No external model is called.
    lane.task.dialogue=lambda *_:DialogueDecision('tool_proposal',name=NAME,
        arguments={'project':'synthetic-coding','request':body}).wire()
    task=lane.submit(body)
    assert not lane.desktop.poll()['pending'] and not lane.s.rows('SELECT id FROM themis_intents')
    assert not lane.c.calls(task['id']) and not lane.wire and not lane.started
    assert not explicit_coding_request(body)


def test_marked_blank_line_keeps_code_inside_quote_in_classification_view():
    body='> ```text\n> 합성 예시.\n> \t\n> Python 모듈을 구현해줘.'
    assert not _without_markdown_code(body).strip()


OUTSIDE_COMMAND='Python 모듈을 구현해줘. 완료 조건: 말단 표식은 합성 확인과 같을 것.'
QUOTE_EXAMPLE='> ```text\n> 과거 예시 복사본입니다.\n'


@pytest.mark.parametrize('body,length',[
    (QUOTE_EXAMPLE+'\n'+OUTSIDE_COMMAND,138),
    (QUOTE_EXAMPLE+'> ```\n\n'+OUTSIDE_COMMAND,144),
    (OUTSIDE_COMMAND,91),
], ids=['implicit-close','explicit-close','plain'])
def test_coding_outside_ended_quote_approves_exact_and_resume_never_repeats(lane,body,length):
    raw=body.encode('utf-8')
    assert len(raw)==length
    task=lane.submit(body)
    pending,=lane.desktop.poll()['pending']
    key=pending['request_id']
    assert task['request']==task['completion']==lane.wire[0]['args']['request']==body
    assert json.loads(coding_details(pending).rsplit('\n',1)[-1]).encode('utf-8')==raw
    assert not lane.started
    assert lane.desktop.decide(pending,True)['status']=='OBSERVED'
    assert lane.started==[(raw,key)]
    lane.app.dispatch({'op':'task.resume','session':SESSION,'id':task['id']})
    lane.task.run(task['id'])
    assert lane.c.task(task['id'])['state']=='COMPLETED'
    assert len(lane.wire)==1 and lane.started==[(raw,key)]


@pytest.mark.parametrize('body',[
    '  Python 모듈을 `sum.py`에 구현해줘.\r\n완료 조건: `total([1, 2])` 값 확인.\r\n조건을 관측하지 못하면 완료로 판정하지 말 것.  ',
    '``sum(`x`)`` 예시를 참고해서 Python 모듈을 구현해줘. 완료 조건: 끝 표식 `끝`과 일치.',
    'Python 모듈을 구현해줘. 출력 예시: `이전 요청은 취소해줘`. 완료 조건: 문구 일치.',
    '출력 예시:\n~~~text\n취소해줘. 코드를 구현하지 마.\n~~~\nPython 모듈을 구현해줘. 완료 조건: 위 문구를 출력할 것.',
    '출력 예시:\n- ```text\n  코드를 구현하지 마.\n  ```\nPython 모듈을 구현해줘. 완료 조건: 위 문구를 출력할 것.',
], ids=['file-and-final-condition','double-span-and-directive','cancel-inside-span','negative-inside-fence','after-list-fence'])
def test_current_coding_with_markdown_reaches_runner_without_edit(lane,body):
    item=lane.submit(body)
    pending,=lane.desktop.poll()['pending']
    assert item['request']==item['completion']==lane.wire[0]['args']['request']==body
    assert json.loads(coding_details(pending).rsplit('\n',1)[-1])==body
    assert not lane.started
    assert lane.desktop.decide(pending,True)['status']=='OBSERVED'
    assert lane.started==[(body.encode('utf-8'),pending['request_id'])]


def test_exact_json_size_boundary_and_overflow(lane):
    # Count actual encoded bytes: JSON escapes are not UTF-8 text length.
    overhead=len(encoded(call_request(SESSION,{'project':'synthetic-coding','request':''},'0'*64,'x'*36)).encode())
    n=8192-overhead-len(PREFIX.replace('\n','\\n').encode())
    body=PREFIX+'🙂'*(n//4)+'x'*(n%4)
    assert len(body)<=2000
    edge=lane.submit(body)
    assert len(encoded(lane.wire[-1]).encode())==8192
    pending,=lane.desktop.poll()['pending']
    assert pending['arguments']['request']==edge['completion']==body
    assert not lane.started
    over=lane.submit(body+'x')
    assert len(encoded(lane.wire[-1]).encode())==8193
    assert over['state']=='FAILED' and '8,192바이트' in over['answer']
    assert lane.c.calls(over['id'])[0]['result']['code']=='APPROVAL_REQUEST_LIMIT'
    assert lane.desktop.poll()['pending']==[pending] and not lane.started


@pytest.mark.parametrize('suffix',['\x1b[2J','\x00','\ud800','\u202e','\r'])
def test_unsafe_text_stops_before_storage_or_approval(lane,suffix):
    with pytest.raises(ValueError,match='CODING_TEXT_UNSAFE'):
        lane.submit(REQ+suffix)
    assert not lane.c.rows('SELECT id FROM tasks')
    assert not lane.wire and not lane.desktop.poll()['pending'] and not lane.started


@pytest.mark.parametrize('text',['아까 “Python 코드를 구현하라”라고 했던 요청은 취소해 줘.',
                                 '취소해 줘.\n> Python 코드를 구현하라',
                                 'Cancel the earlier request: "Implement a Python module"',
                                 '아까 `Python 모듈을 구현해줘`라고 한 요청은 취소해줘.',
                                 '이전 요청은 취소해줘.\n```text\nPython 모듈을 구현해줘.\n```'])
def test_quoted_past_request_in_cancellation_cannot_open_approval(lane,text):
    assert not explicit_coding_request(text)
    task=lane.submit(text)
    assert task['state']=='WAITING_INPUT' and '취소' in task['answer']
    assert not lane.wire and not lane.desktop.poll()['pending'] and not lane.started


def review(lane,item):
    return lane.desktop.request('review',request_id=item['request_id'])

def decide_proof(lane,proof):
    item=proof['item']
    return lane.desktop.request('decide',request_id=item['request_id'],origin_session=item['origin_session'],
                                digest=proof['digest'],nonce=proof['nonce'],choice='once')


@pytest.mark.parametrize('mode',['deny','cancel','steer_cancel','expire','steer','unsafe_steer','retarget','root_replaced',
                                 'review_changed','runner_mismatch','legacy'])
def test_stale_or_changed_approval_never_starts_runner(lane,mode,monkeypatch):
    task=lane.submit(REQ)
    item,=lane.desktop.poll()['pending']
    proof=review(lane,item)
    key=item['request_id']
    if mode=='deny':
        lane.desktop.decide(item,False)
        assert lane.bridge.themis.row(SESSION,key)['state']=='DENIED'
    elif mode=='cancel':
        result=lane.app.dispatch({'op':'task.cancel','session':SESSION,'id':task['id']})
        assert result['state']=='CANCELLED'
    elif mode=='steer_cancel':
        result=lane.app.dispatch({'op':'task.steer','session':SESSION,'id':task['id'],
                                  'request':'아까 “Python 코드를 구현하라”던 작업은 취소해 줘.'})
        assert result['state']=='CANCELLED' and len(lane.wire)==1
    elif mode=='steer':
        new='  '+REQ+'\r\n\t완료 조건: 새 결과를 남길 것.  '
        r=lane.app.dispatch({'op':'task.steer','session':SESSION,'id':task['id'],'request':new})
        assert r['completion']==new and r['request']==REQ and r['state']=='QUEUED'
        lane.task.run(task['id'])
        replacement,=lane.desktop.poll()['pending']
        assert replacement['request_id']!=key and replacement['arguments']['request']==new
    elif mode=='unsafe_steer':
        with pytest.raises(ValueError,match='CODING_TEXT_UNSAFE'):
            lane.app.dispatch({'op':'task.steer','session':SESSION,'id':task['id'],'request':REQ+'\x00'})
        assert not lane.desktop.poll()['pending'] and len(lane.wire)==1
    elif mode=='expire':
        lane.now=item['expires']
    elif mode=='retarget':
        new=lane.root/'replacement';new.mkdir(mode=0o700)
        lane.bridge_for(new)
        with pytest.raises(ValueError,match='TOOL_REVISION_CHANGED'):
            review(lane,item)
    elif mode=='root_replaced':
        lane.jobroot.rename(lane.root/'old-jobs')
        lane.jobroot.mkdir(mode=0o700)
        assert decide_proof(lane,proof)['code']=='CODING_APPROVAL_REQUIRED'
    elif mode in {'review_changed','legacy'}:
        with lane.s.transaction() as db:
            row=db.execute('SELECT * FROM themis_intents WHERE id=?',(key,)).fetchone()
            saved=json.loads(row['request']);canon=json.loads(row['canonical'])
            if mode=='legacy':
                saved.pop('coding_contract');saved.pop('request_binding');saved['original_request']=REQ
            else:
                saved=call_request(SESSION,{**saved['args'],'request':REQ+' changed'},saved['revision'],key)
                canon['arguments']=saved['args']
            # Simulate an internally consistent replacement, not just a hash typo.
            db.execute('UPDATE themis_intents SET request=?,canonical=?,digest=? WHERE id=?',
                       (encoded(saved),encoded(canon),fingerprint({'request':saved,'canonical':canon}),key))
    elif mode=='runner_mismatch':
        original=lane.bridge.engine.adapters.plugins.dispatch
        def change_between_consume_and_runner(descriptor,args,key,progress):
            lane.s.update_task(progress.claim['id'], completion=args['request']+' changed')
            return original(descriptor,args,key,progress)
        monkeypatch.setattr(lane.bridge.engine.adapters.plugins,'dispatch',change_between_consume_and_runner)
        assert decide_proof(lane,proof)['code']=='CODING_APPROVAL_REQUIRED'
    if mode not in {'runner_mismatch','root_replaced'}:
        with pytest.raises(ValueError,match='APPROVAL_(CLOSED|EXPIRED|SCOPE_CHANGED|CHALLENGE_INVALID)'):
            decide_proof(lane,proof)
    assert not lane.started and not list(lane.jobroot.iterdir())


def test_restart_resume_and_duplicate_approval_do_not_replay(lane):
    task=lane.submit(REQ)
    item,=lane.desktop.poll()['pending']
    proof=review(lane,item)
    lane.close();lane.restart()
    assert not lane.started
    with pytest.raises(ValueError,match='APPROVAL_CHALLENGE_INVALID'):
        decide_proof(lane,proof)
    proof=review(lane,item)
    assert decide_proof(lane,proof)['status']=='OBSERVED'
    with pytest.raises(ValueError,match='APPROVAL_CLOSED'):
        decide_proof(lane,proof)
    lane.close();lane.restart()
    assert lane.request('call',**{k:v for k,v in lane.wire[0].items() if k!='op'})['result']['status']=='OBSERVED'
    lane.app.dispatch({'op':'task.resume','session':SESSION,'id':task['id']})
    lane.task.run(task['id'])
    assert lane.c.task(task['id'])['state']=='COMPLETED'
    assert lane.started==[(REQ.encode(),item['request_id'])]


def test_old_core_task_without_exact_capture_requires_user_to_resubmit(lane):
    item=lane.c.create_task(SESSION,REQ,record_turn=True)
    lane.task.run(item['id'])
    assert '새 승인' in lane.c.task(item['id'])['answer']
    assert not lane.wire and not lane.desktop.poll()['pending'] and not lane.started


def test_core_capture_mismatch_cannot_escape_to_another_tool(lane):
    item=lane.app.dispatch({'op':'task.submit','session':SESSION,'request':REQ})
    with lane.c.transaction() as db:
        db.execute('UPDATE tasks SET request=?,completion=? WHERE id=?',('/core status','/core status',item['id']))
    lane.task.run(item['id'])
    assert '새 승인' in lane.c.task(item['id'])['answer']
    assert not lane.wire and not lane.desktop.poll()['pending'] and not lane.started


def test_consumed_approval_interrupted_before_runner_is_not_replayed(lane, monkeypatch):
    task=lane.submit(REQ)
    item,=lane.desktop.poll()['pending']
    proof=review(lane,item)
    def interrupted(*_args,**_kw):raise SystemExit('synthetic crash before dispatch')
    monkeypatch.setattr(lane.bridge.engine.runner,'call',interrupted)
    with pytest.raises(SystemExit):
        decide_proof(lane,proof)
    assert lane.bridge.themis.row(SESSION,item['request_id'])['state']=='CONSUMED'
    lane.close();lane.restart()
    lane.app.dispatch({'op':'task.resume','session':SESSION,'id':task['id']})
    lane.task.run(task['id'])
    assert not lane.desktop.poll()['pending'] and not lane.started and len(lane.wire)==1
    assert not list(lane.jobroot.iterdir())


def test_console_keeps_single_line_spaces_without_echoing_coding_arguments(lane,monkeypatch,capsys):
    from core.execution import console
    body='  '+REQ+'  '
    monkeypatch.setattr(console,'saved_session',lambda:(None,lane.root/'console-session.json'))
    class Client:
        def request(self, op, **args):
            return lane.app.dispatch({'op':op,**args})
    inputs=iter([body,'/tasks','/exit'])
    assert console.run(None,client=Client(),read_input=lambda:next(inputs),session=SESSION)
    row,=lane.c.rows('SELECT request,completion FROM tasks')
    assert row['request']==row['completion']==body
    output=capsys.readouterr().out
    assert '[격리 코딩 요청]' in output and REQ not in output


@pytest.mark.parametrize('lookup_first',[False,True],ids=['resume-direct','lookup-before-resume'])
@pytest.mark.parametrize('restart',[False,True],ids=['same-process','restarted'])
def test_confirmed_coding_failure_finishes_core_and_bridge_once(lane,lookup_first,restart):
    def fail(body,job):
        assert body==REQ
        lane.started.append((body.encode('utf-8'),job.name))
        (job/'test_failure.py').write_text('import unittest\nclass Fixture(unittest.TestCase):\n    def test_failure(self): self.assertEqual(1,2)\n',encoding='utf-8')
        with (job/'test.log').open('wb') as log:
            done=subprocess.run([sys.executable,'-B','-m','unittest','test_failure'],cwd=job,
                env={'PATH':'/usr/bin:/bin','HOME':str(job),'LANG':'C.UTF-8'},
                stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,timeout=10,check=False)
        assert done.returncode==1 and 'FAILED (failures=1)' in (job/'test.log').read_text()
        return RunReceipt('FAILED',done.returncode,0,1,'','test.log')
    lane.execute=fail
    lane.bridge_for(lane.jobroot)
    task=lane.submit(REQ)
    item,=lane.desktop.poll()['pending']
    key=item['request_id']
    assert decide_proof(lane,review(lane,item))=={'status':'FAILED','code':'CODING_TEST_FAILED'}
    if lookup_first:
        assert lane.app.dispatch({'op':'tool.status','session':SESSION,'request_id':key})['status']=='FAILED'
    if restart:
        lane.close();lane.restart()
    resumed=lane.app.dispatch({'op':'task.resume','session':SESSION,'id':task['id']})
    assert resumed['state']=='FAILED'
    assert '실패' in resumed['answer']
    bridge_task=lane.s.row('SELECT task_id FROM bridge_calls WHERE request_id=?',(key,))['task_id']
    assert lane.s.task(bridge_task)['state']=='FAILED'
    call,=lane.c.calls(task['id'])
    assert call['state']=='FAILED' and call['phase']=='RESULT_CONFIRMED'
    log=lane.jobroot/key/'test.log'
    assert call['result']['evidence']=={'exit_code':1,'tests_passed':0,'tests_failed':1,'test_log':'test.log',
                                       'test_log_sha256':hashlib.sha256(log.read_bytes()).hexdigest(),
                                       'test_log_bytes':log.stat().st_size}
    finished=lane.c.rows("SELECT payload FROM events WHERE task_id=? AND kind='TASK_FINISHED'",(task['id'],))
    assert [json.loads(e['payload'])['state'] for e in finished].count('FAILED')==1
    assert not lane.c.rows("SELECT seq FROM events WHERE task_id=? AND kind='TEST_RUN'", (task['id'],))
    outbox,=lane.c.rows('SELECT * FROM work_memory_outbox_v1 WHERE task_id=?',(task['id'],))
    assert outbox['state']=='PENDING'
    with pytest.raises(ValueError,match='TASK_NOT_RESUMABLE'):
        lane.app.dispatch({'op':'task.resume','session':SESSION,'id':task['id']})
    assert lane.app.dispatch({'op':'tool.status','session':SESSION,'request_id':key})['status']=='FAILED'
    assert lane.started==[(REQ.encode(),key)]
    assert len(lane.c.rows('SELECT * FROM work_memory_outbox_v1 WHERE task_id=?',(task['id'],)))==1
    from work_memory import process_pending
    assert process_pending(lane.c)['processed']==1
    receipt,=lane.c.rows('SELECT outcome FROM work_memory_v1 WHERE task_id=?',(task['id'],))
    assert receipt['outcome']=='FAILED'
    assert process_pending(lane.c)['processed']==0


def test_pending_coding_result_stays_unknown_and_replaces_approval_wait(lane):
    def pending(body,job):
        lane.started.append((body.encode('utf-8'),job.name))
        return RunReceipt('PENDING')
    lane.execute=pending
    lane.bridge_for(lane.jobroot)
    task=lane.submit(REQ)
    item,=lane.desktop.poll()['pending']
    key=item['request_id']
    assert decide_proof(lane,review(lane,item))['code']=='CODING_RESULT_UNCONFIRMED'
    for _ in range(2):
        assert lane.app.dispatch({'op':'tool.status','session':SESSION,'request_id':key})['status']=='UNKNOWN'
        assert lane.app.dispatch({'op':'task.resume','session':SESSION,'id':task['id']})['state']=='UNKNOWN'
    call,=lane.c.calls(task['id'])
    assert call['result']['code']=='CODING_RESULT_UNCONFIRMED' and call['phase']!='RESULT_CONFIRMED'
    assert len(lane.c.rows("SELECT * FROM events WHERE task_id=? AND kind='RESULT_LOOKUP_UNCONFIRMED'",(task['id'],)))==1
    assert not lane.c.rows("SELECT seq FROM events WHERE task_id=? AND kind='TEST_RUN'", (task['id'],))
    assert not lane.c.rows('SELECT * FROM work_memory_outbox_v1 WHERE task_id=?',(task['id'],))
    assert lane.started==[(REQ.encode(),key)]


def test_old_bridge_unknown_tracking_repaired_from_confirmed_failure(lane):
    def fail(body,job):
        lane.started.append((body.encode('utf-8'),job.name))
        return RunReceipt('FAILED',1)
    lane.execute=fail
    lane.bridge_for(lane.jobroot)
    task=lane.submit(REQ)
    item,=lane.desktop.poll()['pending']
    key=item['request_id']
    assert decide_proof(lane,review(lane,item))['status']=='FAILED'
    bridge_task=lane.s.row('SELECT task_id FROM bridge_calls WHERE request_id=?',(key,))['task_id']
    # Recreate the old version's tracking-only state in this synthetic DB.
    with lane.s.transaction() as db:
        db.execute("UPDATE tasks SET state='UNKNOWN' WHERE id=?",(bridge_task,))
    lane.close();lane.restart()
    for _ in range(2):
        assert lane.app.dispatch({'op':'tool.status','session':SESSION,'request_id':key})['status']=='FAILED'
        assert lane.s.task(bridge_task)['state']=='FAILED'
    assert lane.app.dispatch({'op':'task.resume','session':SESSION,'id':task['id']})['state']=='FAILED'
    assert lane.started==[(REQ.encode(),key)]


def test_failure_not_attributed_to_mismatched_current_capture(lane):
    def fail(body,job):
        lane.started.append((body.encode('utf-8'),job.name))
        return RunReceipt('FAILED',1)
    lane.execute=fail
    lane.bridge_for(lane.jobroot)
    task=lane.submit(REQ)
    item,=lane.desktop.poll()['pending']
    key=item['request_id']
    assert decide_proof(lane,review(lane,item))['status']=='FAILED'
    # A changed task no longer matches the exact original approval capture.
    with lane.c.transaction() as db:
        db.execute('UPDATE tasks SET completion=? WHERE id=?',(SHORT,task['id']))
    resumed=lane.app.dispatch({'op':'task.resume','session':SESSION,'id':task['id']})
    assert resumed['state']!='FAILED' and '새 승인' in resumed['answer']
    assert not lane.c.rows('SELECT * FROM work_memory_outbox_v1 WHERE task_id=?',(task['id'],))
    assert lane.started==[(REQ.encode(),key)]


@pytest.mark.parametrize('mode,count', [('failed',99),('count-mismatch',99),('skipped',1),('zero',1),
                                       ('expected-failure',1),('unknown-log',1),('duplicate-summary',1),
                                       ('trailing-output',1),('bad-encoding',1)])
def test_success_receipt_requires_matching_unittest_evidence(lane, mode, count):
    def runner(body, job):
        assert body == REQ
        lane.started.append((body.encode(),job.name))
        (job/'result.py').write_text('def total(values): return sum(values)\n')
        fixture = {
            'failed': '    def test_total(self): self.assertEqual(total([1,2]),4)\n',
            'skipped': '    @unittest.skip("fixture skip")\n    def test_total(self): pass\n',
            'zero': '    def helper(self): pass\n',
            'expected-failure': '    @unittest.expectedFailure\n    def test_total(self): self.assertEqual(total([1,2]),4)\n',
        }.get(mode,'    def test_total(self): self.assertEqual(total([1,2]),3)\n')
        (job/'test_fixture.py').write_text('import unittest\nfrom result import total\nclass Fixture(unittest.TestCase):\n' + fixture)
        with (job/'test.log').open('wb') as log:
            done=subprocess.run([sys.executable,'-B','-m','unittest','-v','test_fixture'],cwd=job,
                env={'PATH':'/usr/bin:/bin','HOME':str(job),'LANG':'C.UTF-8'},
                stdin=subprocess.DEVNULL,stdout=log,stderr=subprocess.STDOUT,timeout=10,check=False)
        path=job/'test.log'; raw=path.read_bytes()
        if mode=='failed':assert done.returncode==1 and b'FAILED (failures=1)' in raw
        elif mode in ('count-mismatch','skipped','expected-failure'):assert done.returncode==0
        elif mode=='zero':assert b'Ran 0 tests' in raw
        if mode=='unknown-log':path.write_text('Test runner claims success.\n')
        elif mode=='duplicate-summary':path.write_bytes(raw+raw)
        elif mode=='trailing-output':path.write_bytes(raw+b'additional output contradicts the summary\n')
        elif mode=='bad-encoding':path.write_bytes(raw+b'\xff')
        # Even a trusted local runner can return a mistaken positive receipt.
        return RunReceipt('OBSERVED',0,count,0,'result.py','test.log')
    lane.execute=runner; lane.bridge_for(lane.jobroot)
    task=lane.submit(REQ); item,=lane.desktop.poll()['pending']; key=item['request_id']
    assert not lane.started
    result=decide_proof(lane,review(lane,item))
    assert result=={'status':'UNKNOWN','code':'CODING_RESULT_UNCONFIRMED'}
    assert lane.app.dispatch({'op':'tool.status','session':SESSION,'request_id':key})['code']=='CODING_RESULT_UNCONFIRMED'
    lane.close(); lane.restart()
    for _ in range(2):
        assert lane.app.dispatch({'op':'tool.status','session':SESSION,'request_id':key})['status']=='UNKNOWN'
        assert lane.app.dispatch({'op':'task.resume','session':SESSION,'id':task['id']})['state']=='UNKNOWN'
    call,=lane.c.calls(task['id'])
    assert call['phase']!='RESULT_CONFIRMED' and call['result']['code']=='CODING_RESULT_UNCONFIRMED'
    assert call['id']==key and call['task_id']==task['id']
    assert not lane.c.rows("SELECT seq FROM events WHERE task_id=? AND kind='TEST_RUN'", (task['id'],))
    assert not lane.c.rows('SELECT * FROM work_memory_outbox_v1 WHERE task_id=?',(task['id'],))
    assert not lane.c.rows('SELECT * FROM work_memory_v1 WHERE task_id=?',(task['id'],))
    assert lane.started==[(REQ.encode(),key)]
    wire,=lane.wire
    assert wire['request_id']==key
