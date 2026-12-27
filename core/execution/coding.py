"""Opt-in local coding-job capability. No default runner, shell RPC, model API,
path selection or unrestricted command execution is registered here.

A trusted operator must separately supply an isolated runner for a fresh private
workspace. The Bridge's consumed Themis permit and its exact reservation are
checked again immediately before the runner boundary. This pilot deliberately
has no generic external coding-agent integration.
"""
from __future__ import annotations
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
from typing import Callable

from .types import ToolResult, encoded, fingerprint, SENSITIVE

NAME = 'plugin.coding.job'
CONTRACT = 'exact-v1'
INVALID_REQUEST = {
    'CODING_TEXT_LIMIT': '코딩 요청은 2,000자까지 받을 수 있어. 원문을 줄이거나 바꾸지 않고 멈췄어.',
    'CODING_TEXT_UNSAFE': '코딩 요청에 민감 정보로 보이는 문구나 안전하게 표시할 수 없는 문자가 있어. 내용을 바꾸지 않고 승인 전에 멈췄어.',
    'APPROVAL_REQUEST_LIMIT': '코딩 승인 요청의 직렬화 크기가 8,192바이트를 넘어. 원문을 자르지 않고 승인 전에 멈췄어.',
}
NEED_NEW_REQUEST = '현재 코딩 요청의 원문이나 실행 범위를 확인할 수 없어. 원래 경로에서 다시 요청해 새 승인을 받아 줘.'
UNAVAILABLE = '격리된 코딩 작업자가 등록되지 않았어. 코드 파일 작성이나 테스트 실행은 하지 않았어. 개발 작업자를 등록한 프로젝트에서 다시 요청해 줘.'
# Intentionally a narrow positive recognition, not a generic intent classifier.
# A vague request is never converted into a side effect.
_SUBJECT = re.compile(r'python|rust|kotlin|javascript|typescript|코드|프로그램|프로젝트|코딩|엔진|모듈|스크립트|테스트', re.I)
_CREATE = re.compile(r'(?:구현|작성|제작)(?:\s*(?:해\s*(?:줘|라|주세요)|하라|하세요|부탁해))|만들어\s*(?:줘|라|주세요)|코딩\s*해\s*줘|\b(?:implement|write|create|build)\b', re.I)
_NEGATIVE = re.compile(r'하지\s*마|하지\s*말|실행\s*금지|작성\s*금지|구현\s*금지|설명만|방법만|예시만|가능할까|할\s*수\s*있|가정하면|\b(?:do not|don.t|without|what if|can you explain)\b', re.I)
# These are views for classification only. Never return a view as an argument.
_QUOTED = re.compile(r'(?m:^[ \t]*>[^\n]*)|“[^”]*”|‘[^’]*’|「[^」]*」|『[^』]*』|"[^"]*"|(?<!\w)\'[^\']*\'(?!\w)')
_CONTAINER_PREFIX = re.compile(r'[ \t]*(?:(?:>|[-+*](?=[ \t])|\d{1,9}[.)](?=[ \t]))[ \t]*)*')
_FENCE = re.compile(r'(' + _CONTAINER_PREFIX.pattern + r')(`{3,}|~{3,})(.*)')
_CODE_INDENT = re.compile(r'(?: {4}| {0,3}\t)')
_BACKTICKS = re.compile(r'`+')
_CANCEL = re.compile(r'(?:취소|철회)\s*(?:해|하라|하세요|하고|한다|할게|합니다|할래|할\s*것|부탁|요청|[.!?]|$)'
                     r'|\bcancel\s+(?:it\b|that\b|(?:the\s+)?(?:earlier|previous|prior)\b|(?:the|my)\s+request\b)', re.I)
_DO_NOT_COMPLETE = re.compile(r'(?:완료|성공)(?:로|이라고|라고)?\s*(?:(?:판정|처리|보고|기록|간주|표시)\s*(?:은\s*)?)?하지\s*(?:마|말)'
                              r'|\b(?:do not|don.t)\s+(?:mark|report|declare|claim)\s+(?:it\s+)?(?:as\s+)?(?:complete|completion|success)\b', re.I)
_SAFE_REQUEST_ID = re.compile(r'[A-Za-z0-9_-]{8,100}\Z')
_SAFE_ARTIFACT = re.compile(r'[A-Za-z0-9][A-Za-z0-9_.-]{0,119}\Z')
_SHA256 = re.compile(r'[a-f0-9]{64}\Z')
_TASK_ID = re.compile(r'[a-f0-9]{32}\Z')
TEST_REF_PREFIX = 'test_run:rio-coding-v1:'

def _without_code_spans(paragraph):
    runs = list(_BACKTICKS.finditer(paragraph))
    next_at_width = {}
    spans = [None] * len(runs)
    for i in range(len(runs)-1, -1, -1):
        run = runs[i]
        start = escape = run.start()
        while escape and paragraph[escape-1]=='\\':
            escape -= 1
        start += (start-escape) % 2
        spans[i] = (start,next_at_width.get(run.end()-start))
        # Backslashes do not escape the closing run inside an open span.
        next_at_width[run.end()-run.start()] = run
    outside, end = [], 0
    for start, close in spans:
        if start < end or close is None:
            continue
        outside.extend((paragraph[end:start], ' ' + '\n'*paragraph.count('\n',start,close.end())))
        end = close.end()
    return ''.join(outside) + paragraph[end:]


def _without_markdown_code(text):
    """Do not use directives inside Markdown code as evidence of intent."""
    outside, paragraph = [], []
    fence = None

    def flush():
        if paragraph:
            outside.append(_without_code_spans(''.join(paragraph)))
            paragraph.clear()

    for line in text.splitlines(keepends=True):
        # A quoted fence cannot lazily continue onto a line outside its
        # blockquote. Reprocess that line normally (it can open a new fence).
        # A marked blank line still belongs to the quote, and a top-level
        # fence does not end at a blank line.
        if fence and fence[1] and _CONTAINER_PREFIX.match(line)[0].count('>') < fence[1]:
            fence = None
        marker = _FENCE.fullmatch(line.rstrip('\r\n'))
        if marker:
            prefix, run, tail = marker.groups()
            depth = prefix.count('>')
            # To close a fence opened on a list marker, continuation lines
            # must reach that content column, not open another list item.
            in_list = bool(prefix.strip(' \t>'))
        if fence is not None:
            # Closing fences must match the character, be at least as long,
            # and have only whitespace after them. Otherwise a fence spans
            # the rest of its quote (or EOF at the top level).
            opener, quote_depth, min_column = fence
            if (marker and run[0]==opener[0] and len(run)>=len(opener) and not tail.strip()
                    and depth==quote_depth and not in_list and len(prefix.expandtabs(4))>=min_column):
                fence = None
            outside.append('\n')
        elif marker and (run[0]=='~' or '`' not in tail):
            flush()
            fence = (run,depth,len(prefix.expandtabs(4)) if in_list else 0)
            outside.append('\n')
        elif not line.strip():
            flush()
            outside.append(line)
        elif not paragraph and _CODE_INDENT.match(line):
            outside.append('\n')
        else:
            paragraph.append(line)
    flush()
    return ''.join(outside)


def intent(request):
    if not isinstance(request, str):
        return None
    # Recognize even an unsafe near-match so ingress can explain refusal;
    # text_error() still checks every character of the unmodified input.
    request = ''.join(c for c in request if c.isprintable() or c in '\r\n\t')
    start = request.lstrip()
    if start.startswith('/'):
        return None
    outside = _QUOTED.sub(' ', _without_markdown_code(request)).strip()
    if _CANCEL.search(outside) and _SUBJECT.search(request) and _CREATE.search(request):
        return 'cancel'
    if (not (start.startswith(('"', "'", '```', '“', '‘', '「', '『')) and outside==start.strip())
            and '?' not in outside and not _NEGATIVE.search(_DO_NOT_COMPLETE.sub('', outside))
            and _SUBJECT.search(outside) and _CREATE.search(outside)):
        return 'coding'
    return None

def text_error(request):
    if not isinstance(request, str) or not 1 <= len(request) <= 2000:
        return 'CODING_TEXT_LIMIT'
    # Do not normalize CRLF, strip whitespace, or admit invisible format or
    # terminal controls (including lone CR and non-UTF-8 surrogates).
    if SENSITIVE.search(request) or any(not c.isprintable() and c not in '\t\n'
                                       for c in request.replace('\r\n', '\n')):
        return 'CODING_TEXT_UNSAFE'
    return None

def explicit_coding_request(request):
    return text_error(request) is None and intent(request) == 'coding'

def call_request(session, args, revision, key):
    # Completion is the whole request, not a separately editable second copy.
    body = {'op':'call','name':NAME,'session':session,'args':args,'revision':revision,
            'request_id':key,'coding_contract':CONTRACT}
    return {**body,'request_binding':fingerprint(body)}

def exact_call(request):
    if not isinstance(request, dict) or not isinstance(request.get('args'), dict):
        return False
    args = request['args']
    return (set(args) == {'project', 'request'} and explicit_coding_request(args['request'])
            and isinstance(args['project'],str) and re.fullmatch('[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}',args['project']) is not None
            and all(isinstance(request.get(k),str) and request[k].isascii() for k in ('session','revision','request_id'))
            and request == call_request(request['session'], args, request['revision'], request['request_id']))

def captured_binding(store, task):
    row = store.row("SELECT payload FROM events WHERE task_id=? AND kind IN ('USER_CORRECTION','TASK_QUEUED') ORDER BY seq DESC LIMIT 1", (task['id'],))
    return json.loads(row['payload']).get('coding_binding') if row else None

def exact_capture(task, request, binding):
    return (binding is not None and task['completion']==request and text_error(request) is None
            and binding==fingerprint(request))

def confirmed_test_failure(call, result):
    """Only a persisted, request-bound coding test failure is definitive."""
    saved=call['result']
    if isinstance(saved,str):
        try:saved=json.loads(saved)
        except ValueError:return False
    return (call['name']==NAME and call['state']=='FAILED'
            and call['phase']=='RESULT_CONFIRMED' and result.status=='FAILED'
            and result.code=='CODING_TEST_FAILED' and result.request_id==call['id']
            and saved==result.public())

def _matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def valid_test_pass(proof, result, args, session, revision, key):
    """Validate bindings, not authority. The authenticated Bridge vouches for
    the checks at the runner boundary; this digest is not a signature.
    """
    if (not isinstance(proof, dict)
            or set(proof) != {'bridge_task_id', 'approval_digest', 'request_binding', 'result_sha256'}
            or not _matches(_TASK_ID, proof['bridge_task_id'])
            or not all(_matches(_SHA256, proof[k]) for k in ('approval_digest', 'request_binding', 'result_sha256'))
            or not _matches(_SHA256, revision) or not _matches(_SAFE_REQUEST_ID, key)
            or not isinstance(args, dict) or set(args) != {'project', 'request'}
            or not isinstance(result, dict) or result.get('request_id') != key
            or result.get('status') != 'OBSERVED' or result.get('confirmation') != 'CODING_TEST_OBSERVED'
            or result.get('code') is not None):
        return False
    evidence = result.get('evidence')
    if (not isinstance(evidence, dict) or set(evidence) != {
            'project', 'artifact', 'artifact_sha256', 'artifact_bytes', 'test_log', 'test_log_sha256',
            'test_log_bytes', 'tests_passed', 'tests_failed', 'exit_code'}
            or evidence['project'] != args['project'] or evidence['artifact'] == evidence['test_log']):
        return False
    for name in ('artifact', 'test_log'):
        size = evidence[name+'_bytes']
        if (not _matches(_SAFE_ARTIFACT, evidence[name]) or not _matches(_SHA256, evidence[name+'_sha256'])
                or type(size) is not int or not 0 < size <= 1024*1024):
            return False
    if (type(evidence['tests_passed']) is not int or not 0 < evidence['tests_passed'] <= 999999999
            or any(type(evidence[k]) is not int or evidence[k] != 0 for k in ('tests_failed', 'exit_code'))):
        return False
    try:
        return (proof['request_binding'] == call_request(session, args, revision, key)['request_binding']
                and proof['result_sha256'] == fingerprint(result))
    except (ValueError, TypeError, UnicodeError):
        return False


def relay_test_pass(value, result, key):
    # Only the authenticated Bridge envelope can convey the marker, never
    # fields inside the public result, a model reply, or generic tool evidence.
    history = value.get('history')
    if (isinstance(history, dict) and history.get('request_id') == key
            and history.get('state') == 'OBSERVED' and history.get('phase') == 'RESULT_CONFIRMED'):
        result._coding_test_pass = value.get('coding_test_pass')


def test_pass_for_write(call, session, result):
    if call['name'] != NAME or call['effect'] != 'compute' or call['task_revision'] is None:
        return None
    proof = getattr(result, '_coding_test_pass', None)
    if proof is None:
        return None
    try:
        args = json.loads(call['args'])
    except (ValueError, TypeError):
        return None
    if valid_test_pass(proof, result.public(), args, session, call['revision'], call['id']):
        return encoded(proof)
    return None


def saved_test_pass(call, session):
    if (call['name'] != NAME or call['effect'] != 'compute' or call['task_revision'] is None
            or call['state'] != 'OBSERVED' or call['phase'] != 'RESULT_CONFIRMED'
            or not call['coding_test_pass']):
        return None
    try:
        proof, result, args = (json.loads(call[k]) for k in ('coding_test_pass', 'result', 'args'))
        if valid_test_pass(proof, result, args, session, call['revision'], call['id']):
            return proof, result['evidence'], args
    except (ValueError, TypeError, UnicodeError):
        pass
    return None


def task_test_event(task, call):
    """Build the same scoped event at finish and on later WorkJournal replay."""
    key = call['id']
    if (task['direct'] != 1 or call['task_id'] != task['id'] or call['task_revision'] != task['revision']
            or not re.fullmatch(re.escape(task['id']) + r'_[0-9]+_[0-9]+', key)):
        return None
    saved = saved_test_pass(call, task['session_id'])
    if saved is None:
        return None
    proof, evidence, args = saved
    if args != {'project': task['project'], 'request': task['completion']}:
        return None
    binding = {**proof, 'project': task['project'], 'session_id': task['session_id'], 'task_id': task['id'],
               'task_revision': task['revision'], 'request_id': key, 'capability_revision': call['revision']}
    return {'task_revision': task['revision'], 'request_id': key, 'status': 'PASSED',
            'receipt': TEST_REF_PREFIX+fingerprint(binding), 'passed': evidence['tests_passed'], 'failed': 0}


def proposal(request, descriptor):
    """Use the *current exact* user request, not a model-rewritten job."""
    if not explicit_coding_request(request):
        return None
    if descriptor is None:
        return {'kind':'clarify','question':UNAVAILABLE,'coding_unavailable':True}
    properties=descriptor.get('parameters',{}).get('properties',{})
    scope=properties.get('request',{}).get('enum')
    if scope is not None and (not isinstance(scope,list) or request not in scope):
        return {'kind':'clarify','question':'등록된 격리 코딩 작업 범위와 일치하지 않아. 승인이나 실행을 시작하지 않았어.','coding_unavailable':True}
    projects=properties.get('project',{}).get('enum')
    if not isinstance(projects,list) or len(projects)!=1 or not isinstance(projects[0],str):
        return {'kind':'clarify','question':UNAVAILABLE,'coding_unavailable':True}
    return {'kind':'tool','name':NAME,'arguments':{'project':projects[0],'request':request},'explicit':True}

@dataclass(frozen=True)
class RunReceipt:
    """Trusted local runner reports actual completed process evidence.

    PENDING/UNKNOWN cannot claim test success. OBSERVED requires an actual
    exit 0, positive test count, zero failures, real artifact and log files.
    The trusted runner, not model text, must count observed tests. The pilot
    accepts success only when a complete standard unittest summary independently
    agrees with the receipt; other log formats remain unconfirmed.
    """
    state: str
    exit_code: int | None = None
    tests_passed: int = 0
    tests_failed: int = 0
    artifact: str = ''
    test_log: str = ''

def _private_directory(root):
    root=Path(root).absolute()
    if any(p.is_symlink() for p in [root,*root.parents]):
        raise ValueError('CODING_WORKSPACE_SYMLINK')
    info=root.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid!=os.getuid() or info.st_mode&0o077:
        raise ValueError('PRIVATE_CODING_WORKSPACE_REQUIRED')
    return root

def _file_bytes(root,name):
    if not isinstance(name,str) or not _SAFE_ARTIFACT.fullmatch(name) or name in {'.','..'}:
        raise ValueError('CODING_ARTIFACT_INVALID')
    fd=os.open(root/name,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        info=os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid!=os.getuid() or info.st_nlink!=1
                or not 0<info.st_size<=1024*1024):
            raise ValueError('CODING_ARTIFACT_INVALID')
        with os.fdopen(fd,'rb',closefd=False) as f:
            raw=f.read(1024*1024+1)
        if len(raw)!=info.st_size:raise ValueError('CODING_ARTIFACT_CHANGED')
        return raw
    finally:os.close(fd)

def _file_evidence(root,name):
    raw=_file_bytes(root,name)
    return hashlib.sha256(raw).hexdigest(),len(raw)

def _observed_unittest_count(raw):
    """Accept only one complete, unambiguous standard unittest success summary.

    A digest proves which bytes were seen, not whether they report success.
    Do not infer success for other runners, skipped/expected-failure tests,
    multiple runs or incomplete logs. This is a consistency check, not an
    attestation against a runner that fabricates both the log and receipt.
    """
    lines=raw.decode('utf-8',errors='strict').splitlines()
    summary=[(i,m) for i,line in enumerate(lines)
             if (m:=re.fullmatch(r'Ran ([0-9]{1,9}) tests? in [0-9]+(?:\.[0-9]+)?s',line))]
    if len(summary)!=1:
        raise ValueError('CODING_TEST_SUMMARY_UNCONFIRMED')
    i,m=summary[0]
    if (i==0 or lines[i-1]!='-'*70 or int(m[1])<=0
            or [line for line in lines[i+1:] if line.strip()]!=['OK']
            or any(re.fullmatch(r'(?:FAILED|OK)(?: \(.*\))?',line) for line in lines[:i])):
        raise ValueError('CODING_TEST_SUMMARY_UNCONFIRMED')
    return int(m[1])

def _approved(store,args,key,target,artifact):
    """Check exact already-consumed Themis + Bridge + task/call binding.
    No permit is manufactured, no stored record grants a second execution.
    """
    row=store.row("""SELECT i.request,i.canonical,i.digest,i.state,i.session,i.source,i.created,i.expires,
        b.name,b.args,b.revision,b.task_id,b.session_id AS bridge_session,t.project,t.session_id,
        t.request AS task_request,t.completion,t.state AS task_state,
        c.task_id AS call_task,c.name AS call_name,c.args AS call_args,c.revision AS call_revision,c.phase,c.state AS call_state,
        c.owner_token AS call_owner,c.fence AS call_fence,t.owner_token,t.fence
        FROM themis_intents i JOIN bridge_calls b ON b.request_id=i.id
        JOIN tasks t ON t.id=b.task_id JOIN calls c ON c.id=b.request_id
        WHERE i.id=?""",(key,))
    if (not row or row['state']!='CONSUMED' or row['name']!=NAME or row['call_name']!=NAME
            or row['task_id']!=row['call_task'] or row['project']!=store.project
            or row['project']!=args.get('project') or row['session']!=row['session_id']
            or row['session']!=row['bridge_session'] or not row['created']<=store.clock()<row['expires']
            or row['task_request']!=args['request'] or row['completion']!=args['request'] or row['task_state']!='RUNNING'
            or row['args']!=encoded(args) or row['call_args']!=row['args']
             or row['revision']!=row['call_revision'] or row['phase']!='ATTEMPTED' or row['call_state']!='IN_FLIGHT'
             or row['call_owner']!=row['owner_token'] or row['call_fence']!=row['fence']):
        return None
    request=json.loads(row['request']);canonical=json.loads(row['canonical'])
    from .capability import implementation_revision
    if (row['source']==implementation_revision()
             and request==call_request(row['session'],args,row['revision'],key)
             and canonical=={'name':NAME,'arguments':args,'revision':row['revision'],
                             'code_revision':row['source'],'package_hash':None,'artifact_sha256':artifact,
                             'effect':'compute','risk':'once','target_binding':target,
                             'origin':{'path':'core-bridge','user_uid':None}}
            and row['digest']==fingerprint({'request':request,'canonical':canonical})):
        return {'bridge_task_id': row['task_id'], 'approval_digest': row['digest'],
                'request_binding': request['request_binding']}
    return None

def _target_binding(root):
    info = _private_directory(root).stat()
    return fingerprint({'path':str(root),'device':info.st_dev,'inode':info.st_ino})

def registration(store,private_root,runner:Callable[[str,Path],RunReceipt],artifact_sha256):
    """Explicit trusted registration; callers must independently isolate runner.
    The model supplies neither a command, interpreter, path nor environment.
    A new 0700 per-ID directory is the durable no-replay reservation. If a
    process dies or times out, an existing directory is never re-executed.
    """
    root=_private_directory(private_root)
    if not callable(runner) or not isinstance(artifact_sha256,str) or not re.fullmatch('[a-f0-9]{64}',artifact_sha256):
        raise ValueError('CODING_RUNNER_REQUIRED')
    project=store.project
    target=_target_binding(root)
    declaration={'name':NAME,'version':'1.0.2','target_binding':target,
        'description':'현재 등록된 격리 프로젝트에 명시적 코딩 요청을 전달하고 실제 파일·테스트 증거를 확인한다. 새 승인 필요.',
        'effect':'compute','artifact_sha256':artifact_sha256,
        'parameters':{'type':'object','properties':{
            'project':{'type':'string','enum':[project]},
            'request':{'type':'string','minLength':1,'maxLength':2000}},
            'required':['project','request'],'additionalProperties':False},
        'result_evidence_schema':{'type':'object','properties':{
            'project':{'type':'string','enum':[project]},'artifact':{'type':'string','maxLength':120},
            'artifact_sha256':{'type':'string','maxLength':64},'artifact_bytes':{'type':'integer','minimum':1},
            'test_log':{'type':'string','maxLength':120},'test_log_sha256':{'type':'string','maxLength':64},
            'test_log_bytes':{'type':'integer','minimum':1},'tests_passed':{'type':'integer','minimum':1},
            'tests_failed':{'type':'integer','minimum':0,'maximum':0},'exit_code':{'type':'integer','minimum':0,'maximum':0}},
            'required':['project','artifact','artifact_sha256','artifact_bytes','test_log','test_log_sha256','test_log_bytes','tests_passed','tests_failed','exit_code'],
            'additionalProperties':False}}
    def result(status,message,key,code,evidence=None):
        return ToolResult(status,message,evidence or {},key,'NONE',code)
    def execute(args,key):
        if (set(args)!={'project','request'} or args['project']!=project
                or not explicit_coding_request(args['request']) or not _SAFE_REQUEST_ID.fullmatch(key)):
            return result('REJECTED','명시적인 현재 코딩 요청과 프로젝트 범위가 일치하지 않아 실행하지 않았어.',key,'CODING_SCOPE_REQUIRED')
        job=root/key
        try:
            if _target_binding(root)!=target or not _approved(store,args,key,target,artifact_sha256):
                return result('REJECTED',NEED_NEW_REQUEST,key,'CODING_APPROVAL_REQUIRED')
            job.mkdir(mode=0o700)
        except FileExistsError:
            return result('UNKNOWN','이전 코딩 요청의 기록이 남아 있어. 같은 작업을 재전송하지 않을게.',key,'CODING_EXISTING_JOB')
        except OSError:
            return result('REJECTED','격리 작업 공간을 만들지 못해 실행하지 않았어.',key,'CODING_WORKSPACE_UNAVAILABLE')
        except Exception: # unavailable or invalid approval ledger: fail closed
            return result('REJECTED',NEED_NEW_REQUEST,key,'CODING_APPROVAL_REQUIRED')
        try:
            # The durable directory is a no-replay fence, not approval. A
            # disappeared/replaced target or elapsed permit cannot start it.
            approval = _target_binding(root)==target and _approved(store,args,key,target,artifact_sha256)
        except Exception:
            approval = None
        if not approval:
            return result('REJECTED',NEED_NEW_REQUEST,key,'CODING_APPROVAL_REQUIRED')
        try:
            receipt=runner(args['request'],job)
            if not isinstance(receipt,RunReceipt):raise ValueError('CODING_RECEIPT_INVALID')
            if receipt.state in {'PENDING','UNKNOWN'}:
                return result('UNKNOWN','코딩 작업의 실제 완료 결과가 아직 확인되지 않았어. 다시 시작하지 않을게.',key,'CODING_RESULT_UNCONFIRMED')
            if receipt.state=='FAILED' and type(receipt.exit_code) is int and receipt.exit_code!=0:
                evidence={'exit_code':receipt.exit_code}
                # The trusted runner's exit status is definitive; only attach
                # a test-log digest and counts when the local file is valid.
                if receipt.test_log:
                    try:
                        _private_directory(job)
                        log_sha,n=_file_evidence(job,receipt.test_log)
                        evidence.update(test_log=receipt.test_log,test_log_sha256=log_sha,test_log_bytes=n)
                        if (type(receipt.tests_failed) is int and receipt.tests_failed>0
                                and type(receipt.tests_passed) is int and receipt.tests_passed>=0):
                            evidence.update(tests_failed=receipt.tests_failed,tests_passed=receipt.tests_passed)
                    except (OSError,ValueError):
                        pass
                return result('FAILED','코딩 작업의 테스트가 실패했어. 완성으로 기록하지 않았어.',key,'CODING_TEST_FAILED',evidence)
            if (receipt.state!='OBSERVED' or type(receipt.exit_code) is not int or receipt.exit_code!=0
                    or type(receipt.tests_passed) is not int or receipt.tests_passed<=0
                    or type(receipt.tests_failed) is not int or receipt.tests_failed!=0
                    or receipt.artifact==receipt.test_log):
                raise ValueError('CODING_RECEIPT_INVALID')
            _private_directory(job)
            artifact_sha,n=_file_evidence(job,receipt.artifact)
            # Parse and hash the exact same bounded file read. The runner's
            # positive summary alone cannot promote a failed/incomplete log.
            log_raw=_file_bytes(job,receipt.test_log)
            try:
                observed_passed=_observed_unittest_count(log_raw)
                if observed_passed!=receipt.tests_passed:
                    raise ValueError('CODING_TEST_SUMMARY_MISMATCH')
            except (UnicodeError,ValueError):
                return result('UNKNOWN','시험 로그와 실행 영수증의 성공 기록이 일치하지 않거나 확인할 수 없어. 완료로 기록하지 않고 같은 요청을 다시 실행하지 않을게.',key,'CODING_RESULT_UNCONFIRMED')
            log_sha,m=hashlib.sha256(log_raw).hexdigest(),len(log_raw)
            e={'project':project,'artifact':receipt.artifact,'artifact_sha256':artifact_sha,'artifact_bytes':n,
               'test_log':receipt.test_log,'test_log_sha256':log_sha,'test_log_bytes':m,
               'tests_passed':receipt.tests_passed,'tests_failed':0,'exit_code':0}
            confirmed = ToolResult('OBSERVED',f'격리 작업 파일과 실제 테스트 {receipt.tests_passed}건 통과 기록을 확인했어. 요청의 전체 완성도는 별도 검수가 필요해.',e,key,'CODING_TEST_OBSERVED')
            # Not part of ToolResult.public() or the generic tool evidence
            # schema. Mint only here, after the same log bytes are parsed and hashed.
            confirmed._coding_test_pass = {**approval, 'result_sha256': fingerprint(confirmed.public())}
            return confirmed
        except Exception:
            return result('UNKNOWN','코딩 작업의 파일·테스트 증거를 확인하지 못했어. 같은 요청을 다시 실행하지 않을게.',key,'CODING_RESULT_UNCONFIRMED')
    return declaration,execute
