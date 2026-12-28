"""Core-side clients: no operator credentials, Docker or device transports."""
from __future__ import annotations

import os
import time
from pathlib import Path

from core.research_browser import BrowserConversation
from .catalog import Catalog
from . import media_commands
from .engine import Task
from .lifecycle import lifecycle_mode
from .peers import PeerClient,load_policy
from .proactive import Suggestions
from .service import Application,serve
from .store import Store
from .types import ToolResult,source_revision
from .wake_receipts import WakeReceipts


class RemoteCatalog(Catalog):
    def __init__(self,peer):self.peer=peer
    def list(self,search='',*,planner=False):return self.peer.request('catalog',search=search,planner=planner)
    def legacy(self):return {t['name']:t for t in self.list(planner=True)}


class RemoteAdapters:
    def __init__(self,peer,store,*,themis=False,cancel_peer=None,media_peer=None):
        self.peer,self.store,self.themis=peer,store,themis
        self.cancel_peer=cancel_peer or peer
        self.media_peer=media_peer or peer

    def media_peek(self,session,requests):
        if not self.themis:return {}
        return self.media_peer.request('media.peek',session=session,requests=requests)

    def withdraw_approval(self,session,call):
        # The separately authenticated Core may revoke only its own proposal.
        # Never replay a tool call, even if the withdrawal response is lost.
        value=self.cancel_peer.request('intent.cancel',session=session,
            request_id=call['id'],revision=call['revision'])
        if (not isinstance(value,dict) or value.get('request_id')!=call['id']
                or value.get('outcome') not in {'REVOKED','DISPATCH_UNCERTAIN'}):
            raise ValueError('APPROVAL_CANCEL_OUTCOME_UNKNOWN')
        return value['outcome']

    def call_tracked(self,descriptor,args,key,browser,progress):
        from . import coding
        is_coding=descriptor['name']==coding.NAME
        is_media=descriptor['name'] in media_commands.NAMES
        if is_coding:
            claim=progress.claim
            body=args.get('request')
            if (not self.themis or claim['session_id']!=browser.session_id
                    or not claim['project']==self.store.project==args.get('project')
                    or not coding.explicit_coding_request(body)
                    or not coding.exact_capture(claim,body,coding.captured_binding(self.store,claim))):
                return ToolResult('REJECTED',coding.NEED_NEW_REQUEST,request_id=key,code='CODING_SCOPE_REQUIRED')
            request=coding.call_request(browser.session_id,args,descriptor['revision'],key)
            request.pop('op')
        else:
            request=dict(session=browser.session_id,name=descriptor['name'],args=args,
                         revision=descriptor['revision'],request_id=key,original_request=progress.claim['completion'])
        if is_media and (not self.themis or progress.claim['session_id']!=browser.session_id
                         or progress.claim['project']!=self.store.project
                         or media_commands.parse(request['original_request'])!=(descriptor['name'],args)):
            return ToolResult('REJECTED',media_commands.DISABLED,request_id=key,code='LOCAL_MEDIA_APPROVAL_REQUIRED')
        wake=self.themis and descriptor['name']=='pc.wake' and args=={}
        progress.attempted('THEMIS_WAKE_IPC_BOUNDARY' if wake else 'OPERATOR_BRIDGE_IPC_BOUNDARY')
        try:
            value=self.peer.request('call',**request)
        except (OSError,ValueError) as error:
            if is_coding and isinstance(error,ValueError):
                code=str(error)
                if code in coding.INVALID_REQUEST:
                    return ToolResult('REJECTED',coding.INVALID_REQUEST[code],request_id=key,code=code)
                if code in {'EXPLICIT_COMMAND_REQUIRED','APPROVAL_SCOPE_CHANGED','TOOL_REVISION_CHANGED'}:
                    return ToolResult('REJECTED',coding.NEED_NEW_REQUEST,request_id=key,code=code)
            if not wake or (isinstance(error,ValueError) and str(error)!='RESPONSE_LIMIT'):
                raise
            return ToolResult('UNKNOWN','디케 응답이 끊겼어. 같은 요청의 기록만 확인하고 다시 보내지 않을게.',
                              {'wake_receipt':True},key,code='WAKE_REPLY_MISSING')
        result=ToolResult.restore(value['result'])
        if result.request_id!=key:raise ValueError('RESULT_ID_MISMATCH')
        if is_coding:
            coding.relay_test_pass(value, result, key)
        if is_media:
            from .capability import valid_output
            from .types import validate
            if (not valid_output(result,key) or (result.completed and (
                    result.status not in {'OBSERVED','SUCCEEDED'} or
                    not validate(descriptor['result_evidence_schema'],result.evidence)))):
                raise ValueError('PLUGIN_RESULT_INVALID')
            return result  # No browser or model context belongs to this call.
        history=value.get('history') or {}
        if any(r['phase']=='ACCEPTED' for r in history.get('transitions',[])):
            progress.accepted('BRIDGE_OBSERVED_BACKEND_RECEIPT')
        saved=value.get('browser',{})
        age=self.store.clock()-saved.get('checked_at',0)
        if 0<=age<600:
            browser.results=saved.get('results',[]);browser.index=saved.get('index');browser.required_host=saved.get('required_host');browser.checked=time.monotonic()-age
        else:browser.clear()
        return result

    def status(self,name,args,key):
        row=self.store.row('SELECT tasks.session_id FROM calls JOIN tasks ON tasks.id=calls.task_id WHERE calls.id=?',(key,))
        if not row:raise ValueError('REQUEST_NOT_FOUND')
        value=self.peer.request('status',session=row['session_id'],request_id=key)
        result=ToolResult.restore(value['result'])
        if name in media_commands.NAMES and (result.request_id!=key or (result.completed and
                result.status not in {'OBSERVED','SUCCEEDED'})):
            raise ValueError('RESULT_ID_MISMATCH')
        from . import coding
        if self.themis and name == coding.NAME:
            coding.relay_test_pass(value, result, key)
        return result


class RemoteSuggestions(Suggestions):
    def __init__(self,store,peer):
        super().__init__(store,lambda query:peer.request('research',query=query));self.peer=peer
    def import_legacy_events(self):
        for row in self.peer.request('legacy.events'):
            # Old peers without a project claim cannot authorize a new local
            # attribution. Even a project-tagged row must match this Core.
            if row.get('project') == self.store.project:
                self.ingest(row['kind'],row['text'],row['id'])


def wait_for_bridge(path, owner, revision, *, timeout=20, clock=time.monotonic,
                    sleep=time.sleep, client=PeerClient):
    """Only retry startup health reads; never retry a tool or model operation."""
    deadline=clock()+timeout
    while True:
        remaining=deadline-clock()
        if remaining<=0:raise ValueError('BRIDGE_START_TIMEOUT')
        peer=client(path,owner,timeout=min(2,remaining))
        try:
            health=peer.request('health')
        except (FileNotFoundError,ConnectionRefusedError,TimeoutError):
            health=None
        if health is not None:
            if not isinstance(health,dict) or health.get('source_revision')!=revision:
                raise ValueError('BRIDGE_SOURCE_CHANGED')
            if health.get('ready') is True:return health
        remaining=deadline-clock()
        if remaining<=0:raise ValueError('BRIDGE_START_TIMEOUT')
        sleep(min(.2,remaining))


def _model_exchange(peer, op, session, request, extra):
    from .types import encoded
    # Session metadata/browser state are not model context. Keep the newest
    # complete messages and their authoritative tags. Never clip a single
    # protected turn's text in transit (would change its classification).
    projected = {k: session[k] for k in ('scope', 'summary', 'summary_version')
                 if k in session}
    turns = [{k: m[k] for k in ('role','content','tag','task_id') if k in m}
             for m in session.get('messages', []) if isinstance(m, dict)]
    projected['messages'] = turns
    def fits():
        return len((encoded({'op':op,'session':projected,'request':request,**extra})+'\n').encode()) <= 65536
    # Long Korean/code conversations may exceed the small request limit.
    # Remove oldest whole turns/pairs, retaining recent context when possible.
    # The current request also travels independently and must never be clipped.
    while turns and not fits():
        if len(turns) > 1 and turns[0].get('role') == 'user' and turns[1].get('role') == 'assistant':
            del turns[:2]
        else:
            del turns[:1]
    return peer.request(op, session=projected, request=request, **extra)


def model_reply(peer, session, request, results):
    return _model_exchange(peer,'model.reply',session,request,{'results':results[-2:]})


def model_dialogue(peer, session, request, context):
    return _model_exchange(peer,'model.dialogue.v1',session,request,{'context':context})


def main():
    policy=load_policy()
    if os.getuid()!=policy['core_uid']:raise ValueError('CORE_ACCOUNT_REQUIRED')
    if os.access('/var/run/docker.sock',os.R_OK|os.W_OK):raise ValueError('CORE_DOCKER_ACCESS_FORBIDDEN')
    from .isolation_audit import audit
    inspected=audit()
    if inspected['docker_connect']=='ALLOWED':raise ValueError('CORE_DOCKER_ACCESS_FORBIDDEN')
    peer=PeerClient(policy['bridge_socket'],policy['operator_uid'])
    # Separate, bounded reply IPC wait accommodates a slow remote reply and
    # one independent local fallback. Tool/approval deadlines stay unchanged.
    from rio_model_routing import MODEL_REPLY_IPC_TIMEOUT
    reply_peer=PeerClient(policy['bridge_socket'],policy['operator_uid'],timeout=MODEL_REPLY_IPC_TIMEOUT)
    bridge_health=wait_for_bridge(policy['bridge_socket'],policy['operator_uid'],source_revision())
    inspected['bridge_uid']=bridge_health['process_uid'];inspected['operator_context']=bridge_health['operator_context']
    store=Store(Path.home(),lifecycle=lifecycle_mode())
    themis=bridge_health.get('themis_required') is True
    task=Task(store,catalog=RemoteCatalog(peer),adapters=RemoteAdapters(peer,store,themis=themis,
            cancel_peer=PeerClient(policy['bridge_socket'],policy['operator_uid'],timeout=2),
            media_peer=PeerClient(policy['bridge_socket'],policy['operator_uid'],timeout=.35)),
        selector=lambda payload:peer.request('model.select',payload=payload),
        planner=lambda payload:peer.request('model.plan',payload=payload),
        responder=lambda session,request,results:model_reply(reply_peer,session,request,results),
        dialogue=(lambda session,request,context:model_dialogue(reply_peer,session,request,context))
                 if os.getenv('RIO_DIALOGUE_V2')=='1' else None)
    # Closing this reply IPC promptly on shutdown also lets the Bridge
    # cancel its model I/O. Effectful adapter and approval IPC are unchanged.
    reply_peer.cancel_event=task.stopping
    receipts=None
    if themis:
        receipts=WakeReceipts(task,PeerClient(policy['bridge_socket'],policy['operator_uid'],timeout=.5))
    app=Application(store,task,RemoteSuggestions(store,peer),wake_receipts=receipts)
    app.isolation_audit=inspected
    serve(store.root,policy['core_socket'],application=app,peer_uid=policy['operator_uid'])


if __name__=='__main__':main()
