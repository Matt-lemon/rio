"""Opt-in OpenCode local Python fixture transport.

No ambient OpenCode account, network, shell tool, live repo or automatic
registration. A trusted operator pins one exact request and validator.
OpenCode sees only a private, disposable text-generation environment; the
host relay permits exactly one bounded request to a local llama.cpp endpoint.
"""
from __future__ import annotations
import ast
import hashlib
import json
from pathlib import Path
import socketserver
import subprocess
import tempfile
import threading
import time
import functools
import shutil
import urllib.request

from .coding import RunReceipt, registration, _private_directory
from .types import fingerprint

MAX_RESPONSE = 128 * 1024
MAX_CODE = 32 * 1024
SYSTEM = 'Output only solution.py: the requested pure Python function definitions. No imports, test code, examples, Markdown or commentary. The harness independently runs the registered tests and delivers their log. Stop immediately after the implementation.'
MODEL = 'local-fixture'
LOCAL_URL = 'http://127.0.0.1:8080/v1/chat/completions'
# The relay never accepts arbitrary hosts, credential headers or tool definitions.
# The only delivered prompt is already bound to the consumed Dike request.


def sha(path):
    with Path(path).open('rb') as f:return hashlib.file_digest(f,'sha256').hexdigest()


def _sandbox(binary,home,work,control,*,relay=None):
    argv=['/usr/bin/bwrap','--unshare-all','--die-with-parent','--new-session','--clearenv',
          '--ro-bind','/usr','/usr','--ro-bind','/lib','/lib','--ro-bind','/lib64','/lib64',
          '--symlink','usr/bin','/bin','--proc','/proc','--dev','/dev','--tmpfs','/tmp',
          '--bind',str(home),'/sandbox-home','--bind',str(work),'/work','--ro-bind',str(control),'/control',
          '--chdir','/work','--setenv','HOME','/sandbox-home','--setenv','PATH','/usr/bin:/bin',
          '--setenv','LANG','C.UTF-8','--setenv','XDG_CONFIG_HOME','/sandbox-home/config',
          '--setenv','XDG_DATA_HOME','/sandbox-home/data','--setenv','XDG_STATE_HOME','/sandbox-home/state',
          '--setenv','XDG_CACHE_HOME','/sandbox-home/cache','--setenv','OPENCODE_CONFIG','/control/opencode.json']
    if binary:argv+=['--ro-bind',str(binary),'/opencode']
    if relay:argv+=['--ro-bind',str(relay),'/relay']
    return ['/usr/bin/prlimit','--as=4294967296','--fsize=1048576','--cpu=45','--nofile=128','--',*argv,'--']


def _profile():
    return {'providers':{'rio-local':{'name':'Rio local','package':'@opencode/ai/providers/openai-compatible',
        'settings':{'baseURL':'http://127.0.0.1:19345/v1','apiKey':'local-only'},'models':{MODEL:{'name':'Rio local fixture',
        'capabilities':{'input':['text'],'output':['text'],'tools':False},'limit':{'context':4096,'output':256}}}}},
        'default_agent':'rio-fixture','agent':{'rio-fixture':{'description':'Scoped offline Python worker','mode':'primary',
        'model':'rio-local/'+MODEL,'prompt':SYSTEM,'permission':{'*':'deny'}}},'permission':{'*':'deny'}}


def _source(data):
    if len(data)>MAX_RESPONSE:raise ValueError('OPENCODE_OUTPUT_LIMIT')
    events=[json.loads(line) for line in data.splitlines() if line.strip()]
    if not events or any(e.get('type') not in {'step_start','text','step_finish'} for e in events):raise ValueError('OPENCODE_UNEXPECTED_EVENT')
    sessions={e.get('sessionID') for e in events}
    if len(sessions)!=1 or None in sessions:raise ValueError('OPENCODE_SESSION_MISMATCH')
    starts=[e for e in events if e['type']=='step_start']
    finish=[e for e in events if e['type']=='step_finish']
    if len(starts)!=1 or events[0]!=starts[0] or len(finish)!=1 or finish[0]['part'].get('reason')!='stop' or events[-1]!=finish[0]:raise ValueError('OPENCODE_INCOMPLETE')
    text=''.join(e['part']['text'] for e in events if e['type']=='text').strip()
    if text.startswith('```python\n') and text.endswith('\n```'):text=text[10:-4].strip()
    raw=(text+'\n').encode('utf-8')
    if len(raw)>MAX_CODE or b'\x00' in raw:raise ValueError('OPENCODE_SOURCE_LIMIT')
    # This pilot intentionally handles pure functions only. No imports,
    # attributes, dynamic execution, file/network access, top-level effects.
    tree=ast.parse(text)
    if not tree.body or any(not isinstance(n,ast.FunctionDef) for n in tree.body):raise ValueError('OPENCODE_SOURCE_SCOPE')
    permitted=(ast.Module,ast.FunctionDef,ast.arguments,ast.arg,ast.Return,ast.Assign,ast.Expr,ast.Constant,
               ast.Name,ast.Load,ast.Store,ast.Call,ast.BinOp,ast.UnaryOp,ast.Add,ast.Sub,ast.Mult,ast.Div,ast.FloorDiv,
               ast.Mod,ast.USub,ast.UAdd,ast.List,ast.Tuple,ast.Compare,ast.Eq,ast.NotEq,ast.Lt,ast.LtE,ast.Gt,ast.GtE,
               ast.If,ast.IfExp,ast.BoolOp,ast.And,ast.Or,ast.Not,ast.Subscript,ast.Slice,ast.keyword)
    functions={n.name for n in tree.body}
    for node in ast.walk(tree):
        if not isinstance(node,permitted):raise ValueError('OPENCODE_SOURCE_SCOPE')
        if isinstance(node,ast.FunctionDef) and (node.decorator_list or node.name.startswith('_')):raise ValueError('OPENCODE_SOURCE_SCOPE')
        if isinstance(node,ast.Name) and node.id.startswith('_'):raise ValueError('OPENCODE_SOURCE_SCOPE')
        if isinstance(node,ast.Call) and (not isinstance(node.func,ast.Name) or node.func.id not in {'sum','len','min','max','abs','round'}|functions):raise ValueError('OPENCODE_SOURCE_SCOPE')
    return raw


class _Relay(socketserver.UnixStreamServer):
    def __init__(self,path,request,backend):
        self.request_text=request;self.backend=backend;self.calls=0;self.matched=False;self.outcome='NO_REQUEST'
        super().__init__(str(path),_RelayHandler)


class _RelayHandler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            raw=self.rfile.readline(MAX_RESPONSE+1)
            if len(raw)>MAX_RESPONSE:raise ValueError()
            body=json.loads(raw)
            messages=body.get('messages',[])
            users=[m.get('content') for m in messages if m.get('role')=='user']
            if len(users)!=1:raise ValueError()
            content=users[0]
            if isinstance(content,list):
                if any(not isinstance(x,dict) or x.get('type')!='text' for x in content):raise ValueError()
                content=''.join(x.get('text','') for x in content)
            if (content!=self.server.request_text or body.get('tools') or self.server.calls
                    or body.get('model')!=MODEL):raise ValueError()
            self.server.calls+=1;self.server.matched=True;self.server.outcome='LOCAL_REQUEST_STARTED'
            # Rebuild the upstream request. No OpenCode metadata, environment,
            # system history, tool definitions, paths or credentials forwarded.
            reply=self.server.backend(self.server.request_text)
            if not isinstance(reply,bytes) or len(reply)>MAX_RESPONSE:raise ValueError()
            self.server.outcome='LOCAL_RESPONSE_RECEIVED';self.wfile.write(reply)
        except urllib.error.HTTPError as exc:
            self.server.outcome='LOCAL_HTTP_'+str(exc.code);return
        except ValueError as exc:
            self.server.outcome=str(exc) if str(exc) in {'LOCAL_RESPONSE_LENGTH','LOCAL_RESPONSE_LIMIT','LOCAL_RESPONSE_INCOMPLETE','LOCAL_RESPONSE_MODEL_MISMATCH'} else 'LOCAL_RESPONSE_UNCONFIRMED';return
        except (OSError,TypeError,KeyError):
            self.server.outcome='LOCAL_RESPONSE_UNCONFIRMED';return


def _local_backend(request,*,model_id):
    body={'model':model_id,'messages':[{'role':'system','content':SYSTEM},{'role':'user','content':request}],
          'stream':False,'max_tokens':256,'temperature':0.0}
    req=urllib.request.Request(LOCAL_URL,data=json.dumps(body,ensure_ascii=False).encode(),headers={'Content-Type':'application/json'})
    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self,*args,**kwargs):return None
    # Local server's non-streaming protocol is independently verified.
    # Convert its *actual* completion into the OpenCode SSE envelope; do not
    # invent a stop reason or successful content for a truncated response.
    with urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect()).open(req,timeout=38) as r:
        raw=r.read(MAX_RESPONSE+1)
    if len(raw)>MAX_RESPONSE:raise ValueError('LOCAL_RESPONSE_LIMIT')
    result=json.loads(raw)
    if not isinstance(result,dict):raise ValueError('LOCAL_RESPONSE_INCOMPLETE')
    # Bind the actual upstream completion to the exact operator-registered
    # model ID, not merely the request alias or OpenCode-facing fixture name.
    if result.get('model')!=model_id:raise ValueError('LOCAL_RESPONSE_MODEL_MISMATCH')
    choices=result.get('choices',[])
    if len(choices)!=1:raise ValueError('LOCAL_RESPONSE_INCOMPLETE')
    choice=choices[0];message=choice.get('message',{});content=message.get('content')
    if choice.get('finish_reason')=='length':raise ValueError('LOCAL_RESPONSE_LENGTH')
    if not isinstance(content,str) or not content or message.get('tool_calls') or choice.get('finish_reason')!='stop':
        raise ValueError('LOCAL_RESPONSE_INCOMPLETE')
    common={'id':'chatcmpl-rio-local','object':'chat.completion.chunk','created':int(time.time()),'model':MODEL}
    events=[{**common,'choices':[{'index':0,'delta':{'role':'assistant','content':content},'finish_reason':None}]},
            {**common,'choices':[{'index':0,'delta':{},'finish_reason':choice['finish_reason']}]}]
    return (''.join('data: '+json.dumps(event,ensure_ascii=False)+'\n\n' for event in events)+'data: [DONE]\n\n').encode('utf-8')


# Static code for the isolated HTTP-to-Unix transport. It can reach no other
# host or service; the broker validates one exact request and one model call.
PROXY = '''from http.server import BaseHTTPRequestHandler,HTTPServer
import socket,json
class H(BaseHTTPRequestHandler):
 def log_message(self,*a):pass
 def do_POST(self):
  if self.path!='/v1/chat/completions':self.send_error(404);return
  try:
   n=int(self.headers['Content-Length']);assert 0<n<=131072
   raw=self.rfile.read(n);body=json.loads(raw)
   with socket.socket(socket.AF_UNIX) as s:
    s.settimeout(50);s.connect('/relay/model.sock');s.sendall(json.dumps(body,ensure_ascii=False).encode()+b'\\n');s.shutdown(socket.SHUT_WR)
    data=b''
    while len(data)<=131072:
     chunk=s.recv(8192)
     if not chunk:break
     data+=chunk
   if not data or len(data)>131072:raise ValueError()
   self.send_response(200);self.send_header('Content-Type','text/event-stream');self.end_headers();self.wfile.write(data)
  except Exception:self.send_error(400)
HTTPServer(('127.0.0.1',19345),H).serve_forever()
'''


class OpenCodeLocalRunner:
    """Trusted operator-controlled, single approved request + validator.

    The default backend is the already-running *local* llama.cpp only. This
    adapter is not suitable for general project edits or external APIs.
    """
    def __init__(self,*,binary,expected_sha256,approved_request,validator,backend=None,local_model_id=None):
        self.binary=Path(binary).resolve(strict=True)
        self.binary_sha=expected_sha256;self.request=approved_request
        self.validator=bytes(validator)
        if backend is None and (not isinstance(local_model_id,str) or not 1<=len(local_model_id)<=512):raise ValueError('LOCAL_MODEL_PIN_REQUIRED')
        self.backend=backend or functools.partial(_local_backend,model_id=local_model_id)
        if sha(self.binary)!=self.binary_sha or not 0<len(self.validator)<=MAX_CODE:raise ValueError('OPENCODE_PIN_INVALID')
        # The validator is trusted operator content, not model-produced code.
        self.artifact_sha256=fingerprint({'binary':self.binary_sha,'adapter':sha(__file__),
            'request':approved_request,'validator':hashlib.sha256(self.validator).hexdigest(),
            'backend':'local-llama' if backend is None else 'synthetic-fixture','local_model_id':local_model_id})

    def __call__(self,request,job):
        if request!=self.request or sha(self.binary)!=self.binary_sha:return RunReceipt('UNKNOWN')
        root=_private_directory(job)
        started=time.monotonic()
        def diagnostic(stage,calls=0,matched=False):
            (root/'worker-status.json').write_text(json.dumps({'stage':stage,'model_calls':calls,'exact_prompt':matched,
                'elapsed_seconds':round(time.monotonic()-started,3)}),encoding='utf-8')
        with tempfile.TemporaryDirectory(prefix='oc-',dir='/tmp') as temp:
            temp=Path(temp);control=temp/'control';home=temp/'home';work=temp/'work';relay=temp/'relay'
            for p in (control,home,work,relay):p.mkdir(mode=0o700)
            # Freeze the exact executable consumed by the sandbox. Avoid a
            # later modification of the user-installed CLI changing consent.
            pinned=temp/'opencode';shutil.copyfile(self.binary,pinned);pinned.chmod(0o500)
            if sha(pinned)!=self.binary_sha:diagnostic('CLI_PIN_CHANGED');return RunReceipt('UNKNOWN')
            (control/'opencode.json').write_text(json.dumps(_profile(),ensure_ascii=False),encoding='utf-8')
            (control/'proxy.py').write_text(PROXY,encoding='utf-8')
            with _Relay(relay/'model.sock',request,self.backend) as broker:
                broker.timeout=1
                t=threading.Thread(target=broker.serve_forever,daemon=True);t.start()
                try:
                    # The shell text is fixed, not user/model-controlled. The
                    # exact request is its separate positional argument, never
                    # shell interpolation. No --auto or existing session.
                    argv=_sandbox(pinned,home,work,control,relay=relay)+['/bin/sh','-c',
                        'python3 /control/proxy.py & p=$!; trap "kill $p 2>/dev/null || true" EXIT; sleep .3; /opencode run --standalone --format json --agent rio-fixture --model rio-local/local-fixture -- "$1"','rio',request]
                    with (temp/'cli.log').open('wb') as output:
                        done=subprocess.run(argv,stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT,timeout=50,check=False)
                    if (done.returncode or broker.calls!=1 or not broker.matched
                            or broker.outcome!='LOCAL_RESPONSE_RECEIVED'):
                        diagnostic('CLI_NONZERO_OR_SCOPE:'+broker.outcome,broker.calls,broker.matched);return RunReceipt('UNKNOWN')
                    with (temp/'cli.log').open('rb') as f:code=_source(f.read(MAX_RESPONSE+1))
                except subprocess.TimeoutExpired:
                    diagnostic('CLI_TIMEOUT:'+broker.outcome,broker.calls,broker.matched);return RunReceipt('UNKNOWN')
                except (OSError,ValueError,TypeError,KeyError,SyntaxError):
                    diagnostic('CLI_OUTPUT_UNCONFIRMED',broker.calls,broker.matched);return RunReceipt('UNKNOWN')
                finally:broker.shutdown();t.join(timeout=2)
            with (root/'solution.py').open('xb') as f:f.write(code)
            diagnostic('SOURCE_OBSERVED',broker.calls,broker.matched)
            # The validator never trusts a model-reported test summary. Run a
            # pinned operator unittest inside a second, networkless namespace.
            (control/'test_fixture.py').write_bytes(self.validator)
            test_home=temp/'test-home';test_work=temp/'test-work'
            test_home.mkdir(mode=0o700);test_work.mkdir(mode=0o700)
            (test_work/'solution.py').write_bytes(code)
            try:
                with (root/'test.log').open('wb') as output:
                    done=subprocess.run(_sandbox(None,test_home,test_work,control)+['/usr/bin/python3','-B','-m','unittest','discover','-s','/control','-p','test_fixture.py','-v'],stdin=subprocess.DEVNULL,stdout=output,stderr=subprocess.STDOUT,timeout=12,check=False)
                log=(root/'test.log').read_text(encoding='utf-8',errors='replace')
                import re
                count=re.search(r'Ran (\d+) tests? in ',log)
                failed=re.search(r'FAILED \((?:failures=(\d+))?(?:, )?(?:errors=(\d+))?\)',log)
                if done.returncode==0 and count and int(count[1])>0 and log.rstrip().endswith('OK'):
                    return RunReceipt('OBSERVED',0,int(count[1]),0,'solution.py','test.log')
                if done.returncode!=0 and count and failed:
                    failures=sum(int(x or 0) for x in failed.groups())
                    if failures>0:return RunReceipt('FAILED',done.returncode,max(0,int(count[1])-failures),failures,'solution.py','test.log')
                return RunReceipt('UNKNOWN')
            except (OSError,subprocess.TimeoutExpired):return RunReceipt('UNKNOWN')


def register_opencode(store,private_root,runner):
    if not isinstance(runner,OpenCodeLocalRunner):raise ValueError('OPENCODE_RUNNER_REQUIRED')
    declaration,execute=registration(store,private_root,runner,runner.artifact_sha256)
    # Exact operator-enrolled pilot scope, not a generic coding/command tool.
    declaration['parameters']['properties']['request']['enum']=[runner.request]
    return declaration,execute
