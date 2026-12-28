"""Operator-side bounded adapters/model bridge; no shell or Builder operation."""
from __future__ import annotations

import argparse
from dataclasses import asdict
from datetime import datetime
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import select
import signal
import socketserver
import stat
import threading
import time

from .adapters import Adapters
from .catalog import Catalog
from .engine import Task
from . import media_commands
from .peers import admitted_peer, foreground_terminal, grant_socket, load_policy
from .store import Store
from .themis_policy import approval_class, check_public_read
from .types import ToolResult,encoded,fingerprint,source_revision


def operator_context():
    import rio_core
    names=('LLM_BASE_URL','LLM_MODEL','LLM_TIMEOUT','LLM_TEMPERATURE','LLM_TOP_P','LLM_TOP_K',
           'LLM_MIN_P','LLM_MAX_TOKENS','LLM_REPEAT_PENALTY','LLM_REPEAT_LAST_N','LLM_REASONING_EFFORT')
    return {'identity':hashlib.sha256(rio_core.IDENTITY_PATH.read_bytes()).hexdigest() if rio_core.IDENTITY_PATH.is_file() else None,
            'model':fingerprint({k:getattr(rio_core,k) for k in names}),
            'memory':fingerprint({k:os.getenv(k) for k in ('RIO_MEMORY_ENABLED','MEMORY_READ_ENABLED','MEMORY_API_URL','MEMORY_MIN_SCORE','MEMORY_SEARCH_LIMIT','RIO_MEMORY_SHADOW')})}


def _bridge_payload_history(payload):
    turns = payload.get('recent_turns') or []
    raw_texts = payload.get('recent_turn_texts')
    if not isinstance(raw_texts, list) or len(raw_texts) != len(turns):
        raw_texts = [
            str(m.get('content', '')) if isinstance(m, dict) else ''
            for m in turns
        ]
    history = []
    for index, message in enumerate(turns):
        if not isinstance(message, dict) or message.get('role') != 'user':
            continue
        history.append({
            'role': 'user',
            'content': str(raw_texts[index] if index < len(raw_texts)
                           else message.get('content', '')),
        })
    return history


def _bridge_local_request(payload):
    from rio_model_routing import local_only_memory_request, nas_scope_active
    if not isinstance(payload, dict):
        return False
    current = str(
        payload.get('current_user_full')
        or payload.get('current_user')
        or payload.get('original_request')
        or ''
    )
    if not current:
        return False
    if local_only_memory_request(current):
        return True
    scope = str(payload.get('session_scope') or '')
    return nas_scope_active(current, _bridge_payload_history(payload), scope=scope)


class Bridge:
    def __init__(self,store,*,catalog=None,adapters=None,project=None,require_approval=False,
                 enable_local_media=False,registrations=()):
        if enable_local_media:
            if not require_approval or catalog is not None or adapters is not None:
                raise ValueError('LOCAL_MEDIA_APPROVAL_REQUIRED')
            from .media_local import registrations as media_registrations
            registrations = (*registrations, *media_registrations(store))
        if registrations:
            from .plugins import PluginSet
            plugins = PluginSet(registrations)
            catalog, adapters = Catalog(plugins=plugins), Adapters(store,plugins=plugins)
        self.store=store
        self.local_media_enabled=enable_local_media
        self.catalog=catalog or Catalog()
        self.engine=Task(store,catalog=self.catalog,adapters=adapters or Adapters(store))
        self.lock=threading.RLock()
        self.project=Path(project or Path(__file__).resolve().parents[2])
        store.interrupted()
        with store.transaction() as db:
            db.execute('CREATE TABLE IF NOT EXISTS bridge_calls(request_id TEXT PRIMARY KEY,session_id TEXT NOT NULL,name TEXT NOT NULL,args TEXT NOT NULL,revision TEXT NOT NULL,task_id TEXT NOT NULL)')
        from .themis import Themis
        self.themis=Themis(store,self.catalog,source_revision()) if require_approval else None

    def snapshot(self,session):
        return self.store.session(session)['browser']

    def result(self,row,result):
        history=self.engine.runner.history(row['request_id'],row['session_id']) if self.store.row('SELECT id FROM calls WHERE id=?',(row['request_id'],)) else None
        value={'result':result.public(),'browser':{} if row['name'] in media_commands.NAMES else self.snapshot(row['session_id']),'history':history}
        from . import coding
        if self.themis and row['name'] == coding.NAME and result.status == 'OBSERVED':
            # Export only the original persisted proof, not a marker inferred
            # from a successful-looking result or reconstructed after upgrade.
            call = self.store.row("""SELECT c.*,i.digest AS approval_digest,
                i.request AS approved_request,i.canonical AS approved_scope FROM calls c
                JOIN themis_intents i ON i.id=c.id AND i.state='CONSUMED' AND i.session=?
                JOIN tasks t ON t.id=c.task_id AND t.session_id=i.session AND t.project=?
                WHERE c.id=? AND c.task_id=? AND c.args=? AND c.revision=?""",
                (row['session_id'], self.store.project, row['request_id'], row['task_id'], row['args'], row['revision']))
            saved = coding.saved_test_pass(call, row['session_id']) if call else None
            if saved is not None:
                proof, _, args = saved
                try:
                    request, scope = json.loads(call['approved_request']), json.loads(call['approved_scope'])
                    if (proof['bridge_task_id'] == row['task_id'] and request == coding.call_request(
                            row['session_id'], args, row['revision'], row['request_id'])
                            and proof['approval_digest'] == call['approval_digest'] == fingerprint({'request': request, 'canonical': scope})
                            and proof['result_sha256'] == fingerprint(value['result'])):
                        value['coding_test_pass'] = proof
                except (ValueError, TypeError, UnicodeError):
                    pass  # The public result is unchanged; no verified memory evidence.
        return value

    def call(self,request):
        from . import coding
        is_coding=request.get('name')==coding.NAME
        is_media=isinstance(request.get('name'),str) and request['name'] in media_commands.NAMES
        if set(request)!={'op','session','name','args','revision','request_id'}|(
                {'coding_contract','request_binding'} if is_coding else {'original_request'}):
            raise ValueError('BRIDGE_FIELDS_FORBIDDEN')
        session,key=request['session'],request['request_id']
        if not isinstance(session,str) or not re.fullmatch('[a-f0-9]{32}',session):raise ValueError('INVALID_SESSION')
        if not isinstance(key,str) or not re.fullmatch('[A-Za-z0-9_-]{8,100}',key):raise ValueError('INVALID_REQUEST_ID')
        if is_coding:
            args=request['args']
            if not isinstance(args,dict):raise ValueError('EXPLICIT_COMMAND_REQUIRED')
            original=args.get('request')
            if error:=coding.text_error(original):raise ValueError(error)
            if not coding.exact_call(request) or not isinstance(request['revision'],str) or not re.fullmatch('[a-f0-9]{64}',request['revision']):
                raise ValueError('EXPLICIT_COMMAND_REQUIRED')
        else:
            original=request['original_request']
            if not isinstance(original,str) or not 1<=len(original)<=2000:raise ValueError('PUBLIC_REQUEST_REQUIRED')
        if is_media:
            if self.themis is None:raise ValueError('LOCAL_MEDIA_APPROVAL_REQUIRED')
            if (not re.fullmatch(media_commands.KEY,key) or media_commands.parse(original)!=(request['name'],request['args'])):
                raise ValueError('EXPLICIT_COMMAND_REQUIRED')
        with self.lock:
            if is_media:self.store.session_project(session)
            old=self.store.row('SELECT * FROM bridge_calls WHERE request_id=?',(key,))
            if old:
                if (old['session_id'],old['name'],old['args'],old['revision'])!=(session,request['name'],encoded(request['args']),request['revision']):
                    raise ValueError('REQUEST_ID_CONFLICT')
                return self.status(session,key)
            tool=self.catalog.check(request['name'],request['args'],request['revision'])
            browser=self.engine.browser(session)
            if is_coding and self.themis is None:
                raise ValueError('CODING_APPROVAL_REQUIRED')
            if is_coding or tool['name'].startswith('legacy.') or tool['name'] in {'pc.wake','pc.shutdown','spotify.timer.schedule','spotify.timer.cancel','browser.open_url','home.smartthings'}:
                trusted=self.catalog.resolve(original,browser)
                if not trusted or trusted.get('name')!=tool['name'] or trusted.get('arguments')!=request['args']:
                    raise ValueError('EXPLICIT_COMMAND_REQUIRED')
            if self.themis:
                risk=approval_class(self.catalog,tool,request['args'])
                if risk=='blocked':raise ValueError('PRIVATE_READ_FORBIDDEN')
                if tool['name'] in {'pc.wake','pc.shutdown'} and not tool.get('target_binding'):
                    raise ValueError('APPROVAL_TARGET_UNREGISTERED')
                if risk!='read':
                    result=self.themis.stage(request,tool)
                    return {'result':result.public(),'browser':{} if is_media else self.snapshot(session),'history':None}
                check_public_read(tool['name'],request['args'])
            return self._execute(request,tool)

    def _execute(self,request,tool,*,permit=None,actor=None):
        session,key=request['session'],request['request_id']
        tool=self.catalog.check(request['name'],request['args'],request['revision'])
        from . import coding
        exact=tool['name']==coding.NAME
        media=tool['name'] in media_commands.NAMES
        if exact and (self.themis is None or permit is None or not coding.exact_call(request)):
            raise ValueError('CODING_APPROVAL_REQUIRED')
        if media and (self.themis is None or permit is None
                      or media_commands.parse(request['original_request'])!=(tool['name'],request['args'])):
            raise ValueError('LOCAL_MEDIA_APPROVAL_REQUIRED')
        if self.themis:
            risk=approval_class(self.catalog,tool,request['args'])
            if risk=='blocked':raise ValueError('PRIVATE_READ_FORBIDDEN')
            if risk!='read' and permit is None:raise ValueError('USER_APPROVAL_REQUIRED')
        # Never leave a queued Bridge task if a withdrawal wins between
        # challenge validation and transactional permit consumption.
        with self.store.transaction() as db:
            if permit is not None:self.themis.consume(db,key,permit,actor,request)
            original=request['args']['request'] if exact else request['original_request']
            task_id=self.store.create_task_db(db,session,original,exact=exact)
            db.execute('INSERT INTO bridge_calls VALUES(?,?,?,?,?,?)',(key,session,tool['name'],encoded(request['args']),request['revision'],task_id))
        claim=self.store.claim_task(task_id);browser=self.engine.browser(session)
        result=self.engine.runner.call(claim,tool['name'],request['args'],key,request['revision'],browser)
        if not media:self.engine.save_browser(session,browser,claim)
        state = ('COMPLETED' if result.completed else 'FAILED' if (
            media and result.status in {'FAILED','REJECTED'} or
            exact and result.status=='FAILED' and result.code=='CODING_TEST_FAILED') else 'UNKNOWN')
        self.store.update_task(task_id,claim=claim,state=state,answer=result.message)
        row=self.store.row('SELECT * FROM bridge_calls WHERE request_id=?',(key,))
        return self.result(row,result)

    def approval_dispatch(self,request,actor,*,interactive=False,desktop_pid=None):
        if actor!=os.getuid() or self.themis is None:raise ValueError('OPERATOR_APPROVAL_REQUIRED')
        if isinstance(request,dict) and str(request.get('op')).startswith('gui.'):
            from .themis_desktop import check_desktop, snapshot, challenge
            if not desktop_pid:raise ValueError('DESKTOP_PEER_REQUIRED')
            with self.lock:
                check_desktop(desktop_pid,actor)
                session=request.get('session')
                if not isinstance(session,str) or not re.fullmatch('[a-f0-9]{32}',session):
                    raise ValueError('INVALID_SESSION')
                fields=set(request)-{'session','op'}
                if request['op']=='gui.snapshot' and not fields:return snapshot(self.themis)
                if request['op']=='gui.review' and fields=={'request_id'}:
                    return challenge(self.themis.preview(None,request['request_id'],actor,reviewer=session))
                if request['op']=='gui.revoke' and fields=={'rule_id'}:
                    return self.themis.revoke(request['rule_id'],actor,session)
                if request['op']!='gui.decide' or fields!={'origin_session','request_id','digest','nonce','choice'}:
                    raise ValueError('APPROVAL_FIELDS_FORBIDDEN')
                choice=request['choice']
                if choice not in ('once','always','deny','deny_always'):raise ValueError('INVALID_APPROVAL_CHOICE')
                if not isinstance(request['origin_session'],str):raise ValueError('INVALID_SESSION')
                row,permit=self.themis.permit(request['origin_session'],request['request_id'],
                    request['digest'],request['nonce'],reviewer=session,actor=actor,choice=choice)
                if permit is None:raise ValueError('APPROVAL_CLOSED')
                if choice in ('deny','deny_always'):return {'status':'DENIED'}
                if isinstance(permit,dict):return {'reconfirm':challenge(permit)}
                result=self.execute_approval(row,permit,actor)['result']
                return {'status':result['status'],'code':result.get('code')}
        fields={'health':set(),'pending':{'session'},'preview':{'session','request_id'},
                'confirm':{'session','request_id','digest','nonce'},'deny':{'session','request_id'},
                'inbox':{'session'},'review':{'session','request_id'},'reject':{'session','request_id'},
                'lookup':{'session','request_id'},
                'decide':{'session','origin_session','request_id','digest','nonce','choice'},
                'rules':{'session'},'revoke':{'session','rule_id'},
                'direct_wake':{'session','request_id','original_request'}}
        if (not isinstance(request,dict) or not isinstance(request.get('op'),str)
                or request['op'] not in fields or set(request)!={'op'}|fields[request['op']]):
            raise ValueError('APPROVAL_FIELDS_FORBIDDEN')
        if request['op']=='health':
            return {'themis_required':True,'source_revision':self.themis.source,'operator_uid':os.getuid()}
        session=request['session'];key=request.get('request_id')
        if not isinstance(session,str) or not re.fullmatch('[a-f0-9]{32}',session):raise ValueError('INVALID_SESSION')
        with self.lock:
            if request['op']=='pending':return self.themis.pending(session)
            if request['op']=='inbox':return self.themis.pending(None)
            if request['op']=='preview':return self.themis.preview(session,key,actor)
            if request['op']=='review':return self.themis.preview(None,key,actor,reviewer=session)
            if request['op']=='deny':return self.themis.deny(session,key,actor)
            if request['op']=='reject':return self.themis.deny(None,key,actor,reviewer=session)
            if request['op']=='lookup':return self.status(self.themis.row(None,key)['session'],key)['result']
            if request['op']=='rules':return self.themis.rules()
            if request['op']=='revoke':return self.themis.revoke(request['rule_id'],actor,session)
            if request['op']=='direct_wake':
                if not interactive:raise ValueError('APPROVAL_TERMINAL_REQUIRED')
                return self.direct_wake(session,key,request['original_request'],actor)
            original_session=request.get('origin_session',session)
            if not isinstance(original_session,str) or not re.fullmatch('[a-f0-9]{32}',original_session):
                raise ValueError('INVALID_SESSION')
            choice=request.get('choice','once')
            if choice not in ('once','always'):raise ValueError('INVALID_APPROVAL_CHOICE')
            if choice=='always' and not interactive:raise ValueError('APPROVAL_TERMINAL_REQUIRED')
            row,permit=self.themis.permit(original_session,key,request['digest'],request['nonce'],
                                         reviewer=session,actor=actor,choice=choice)
            if permit is None:return self.status(row['session'],key)
            if isinstance(permit,dict):return {'reconfirm':permit}
            return self.execute_approval(row,permit,actor)

    def direct_wake(self,session,key,original,actor):
        from core.home.smartthings_pc import parse_pc_request

        if not isinstance(original,str) or not 1<=len(original)<=2000 or parse_pc_request(original)!='on':
            raise ValueError('EXPLICIT_COMMAND_REQUIRED')
        if not isinstance(key,str) or not re.fullmatch('[A-Za-z0-9_-]{8,100}',key):
            raise ValueError('INVALID_REQUEST_ID')
        origin={'path':'rio-main','user_uid':actor}
        old=self.store.row('SELECT * FROM themis_intents WHERE id=?',(key,))
        if old:
            if (old['session']!=session or json.loads(old['canonical']).get('origin')!=origin
                    or json.loads(old['request'])['original_request']!=original):
                raise ValueError('REQUEST_ID_CONFLICT')
            return self.status(session,key)
        if self.store.row('SELECT request_id FROM bridge_calls WHERE request_id=?',(key,)):
            raise ValueError('REQUEST_ID_CONFLICT')
        tool=self.catalog.check('pc.wake',{})
        if not tool.get('target_binding'):raise ValueError('APPROVAL_TARGET_UNREGISTERED')
        saved={'op':'call','session':session,'request_id':key,'name':'pc.wake',
               'args':{},'revision':tool['revision'],'original_request':original}
        staged=self.themis.stage(saved,tool,origin)
        if staged.status=='REJECTED':
            return {'result':staged.public(),'browser':self.snapshot(session),'history':None}
        row=self.themis.row(session,key)
        permit=self.themis.rule_permit(row,actor)
        return self.execute_approval(row,permit,actor) if permit else self.status(session,key)

    def execute_approval(self,row,permit,actor):
        saved,tool=self.themis.checked(row)
        try:return self._execute(saved,tool,permit=permit,actor=actor)
        except ValueError as error:
            if str(error)=='APPROVAL_EXPIRED':self.themis.close_stale(row,force=True)
            raise

    def status(self,session,key):
        from . import coding
        with self.lock:
            row=self.store.row('SELECT * FROM bridge_calls WHERE request_id=?',(key,))
            if not row and self.themis:
                result=self.themis.status(session,key)
                intent=self.themis.row(session,key)
                media=json.loads(intent['canonical']).get('name') in media_commands.NAMES
                return {'result':result.public(),'browser':{} if media else self.snapshot(session),'history':None}
            if not row or row['session_id']!=session:raise ValueError('REQUEST_NOT_FOUND')
            if row['name'] in media_commands.NAMES:self.store.session_project(session)
            if not self.store.row('SELECT id FROM calls WHERE id=?',(key,)):
                result=ToolResult('UNKNOWN','이전 중계 접수 뒤 실제 전송 여부가 미확정이야. 다시 보내지 않을게.',request_id=key)
            elif row['name']=='pc.wake' and self.themis:
                intent=self.store.row('SELECT canonical FROM themis_intents WHERE id=? AND session=?',(key,session))
                if intent and json.loads(intent['canonical']).get('origin') == {'path':'core-bridge','user_uid':None}:
                    value=self.wake_receipt(session,key,row['revision'])
                    result=ToolResult.restore(value) if value else ToolResult('UNKNOWN',
                        '전송 기록이 아직 미확정이야. 재전송하지 않을게.',request_id=key)
                else:
                    result=self.engine.runner.status(key,session)
            elif row['name']==coding.NAME:
                # This pilot has no external runner polling contract. Preserve
                # a recorded pending receipt instead of replacing it with a
                # generic adapter lookup message; never start the job again.
                call=self.store.row('SELECT * FROM calls WHERE id=? AND task_id=?',(key,row['task_id']))
                saved=ToolResult.restore(json.loads(call['result'])) if call and call['result'] else None
                if (saved and call['state']=='UNKNOWN' and saved.status=='UNKNOWN'
                        and saved.request_id==key and saved.code=='CODING_RESULT_UNCONFIRMED'
                        and call['args']==row['args'] and call['revision']==row['revision']):
                    result=saved
                else:
                    result=self.engine.runner.status(key,session)
            else:result=self.engine.runner.status(key,session)
            # Repair a prior interrupted/older Bridge's tracking state from
            # its own confirmed coding-call ledger, without dispatching again.
            if row['name']==coding.NAME and result.status=='FAILED':
                with self.store.transaction() as db:
                    persisted=db.execute('SELECT * FROM calls WHERE id=? AND task_id=?',(key,row['task_id'])).fetchone()
                    task=db.execute('SELECT * FROM tasks WHERE id=? AND session_id=? AND project=?',(row['task_id'],session,self.store.project)).fetchone()
                    if (persisted and task and persisted['args']==row['args'] and persisted['revision']==row['revision']
                            and coding.confirmed_test_failure(persisted,result)
                            and task['state'] in {'PAUSED','WAITING_INPUT','UNKNOWN'}):
                        self.store.transition_task_db(db,task,'resume','FAILED',answer=result.message)
            return self.result(row,result)

    def wake_receipt(self, session, key, revision):
        """Read only the original Core wake decision and persisted adapter result."""
        if not self.themis or not isinstance(session, str):
            raise ValueError('REQUEST_NOT_FOUND')
        # A live dispatch owns this lock. Never hold a conversation waiting
        # for a device, or infer a failed dispatch from an incomplete record.
        if not self.lock.acquire(blocking=False):
            return None
        try:
            row = self.themis.row(session, key)
            spec = json.loads(row['canonical'])
            if (spec.get('origin') != {'path':'core-bridge','user_uid':None}
                    or spec['name'] != 'pc.wake' or spec['arguments'] != {}
                    or spec['revision'] != revision):
                raise ValueError('REQUEST_NOT_FOUND')
            if row['state'] != 'CONSUMED':
                decision = self.themis.status(session, key)
                return None if decision.status == 'UNKNOWN' else decision.public()
            call = self.store.row("""
                SELECT c.result,c.state,c.phase,EXISTS(
                    SELECT 1 FROM call_phases p WHERE p.call_id=c.id AND p.phase='ACCEPTED'
                    AND p.state='DISPATCHED' AND p.owner_token=c.owner_token AND p.fence=c.fence
                ) AS accepted FROM bridge_calls b JOIN calls c
                  ON c.id=b.request_id AND c.task_id=b.task_id
                WHERE b.request_id=? AND b.session_id=? AND b.name='pc.wake'
                  AND b.args='{}' AND b.revision=? AND c.name=b.name
                  AND c.args=b.args AND c.revision=b.revision""", (key,session,revision))
            if not call or not call['result']:
                if (call and call['state']=='DISPATCHED' and call['phase']=='ACCEPTED'
                        and call['accepted']):
                    return ToolResult('DISPATCHED','메인 PC 켜기 요청의 접수 기록을 확인했어. 부팅 여부는 아직 몰라.',
                                      {'receipt_from_ledger':True},key,code='ACCEPTED').public()
                return ToolResult('UNKNOWN','승인은 처리됐지만 전송 결과를 확인하지 못했어. 다시 보내지 않을게.',
                                  request_id=key,code='WAKE_OUTCOME_UNKNOWN').public()
            value = json.loads(call['result'])
            if value.get('request_id') != key or value.get('status') != call['state']:
                raise ValueError('RESULT_ID_MISMATCH')
            return value
        finally:
            self.lock.release()

    def legacy_events(self):
        path=self.project/'data/agency/inbox.jsonl'
        if not path.is_file() or path.is_symlink():return []
        processed=set();state=path.parent/'state.json'
        if state.is_file() and not state.is_symlink() and state.stat().st_size<128*1024:
            try:processed=set(json.loads(state.read_text()).get('processed',[]))
            except (ValueError,TypeError,AttributeError):pass
        with path.open('rb') as stream:
            stream.seek(max(0,path.stat().st_size-512*1024));raw=stream.read(512*1024)
        rows=[]
        for line in raw.decode('utf-8',errors='replace').splitlines()[-500:]:
            try:
                item=json.loads(line)
                if item['id'] in processed or item.get('project') != self.store.project:continue
                if item.get('ts') and time.time()-datetime.fromisoformat(item['ts']).timestamp()>7*86400:continue
                rows.append({k:item[k] for k in ('id','kind','text','project')})
            except (ValueError,TypeError,KeyError):pass
        return rows

    def dispatch(self,request):
        if not isinstance(request,dict):raise ValueError('INVALID_REQUEST')
        op=request.get('op')
        from .coding import NAME as CODING_JOB
        fields={'health':set(),'catalog':{'search','planner'},'call':{'session','name','args','revision','request_id'}|(
                {'coding_contract','request_binding'} if request.get('name')==CODING_JOB else {'original_request'}),
                'wake.receipt':{'session','request_id','revision'},
                'media.peek':{'session','requests'},
                'intent.cancel':{'session','request_id','revision'},
                'status':{'session','request_id'},'model.select':{'payload'},'model.plan':{'payload'},
                'model.reply':{'session','request','results'},'model.dialogue.v1':{'session','request','context'},'research':{'query'},'legacy.events':set()}
        if op not in fields or set(request)!={'op'}|fields[op]:raise ValueError('BRIDGE_OPERATION_FORBIDDEN')
        if op=='health':return {'ready':True,'process_uid':os.getuid(),'docker_socket_access':os.access('/var/run/docker.sock',os.R_OK|os.W_OK),'automatic_build':False,
                                'source_revision':source_revision(),'operator_context':operator_context(),'themis_required':self.themis is not None}
        if op=='catalog':
            if type(request['planner']) is not bool or not isinstance(request['search'],str) or len(request['search'])>200:raise ValueError('INVALID_SEARCH')
            return self.catalog.list(request['search'],planner=request['planner'])
        if op=='call':return self.call(request)
        if op=='intent.cancel':
            if not self.themis:raise ValueError('APPROVAL_NOT_ENABLED')
            outcome=self.themis.cancel_core_intent(request['session'],request['request_id'],request['revision'])
            return {'request_id':request['request_id'],'outcome':outcome}
        if op=='wake.receipt':return self.wake_receipt(request['session'],request['request_id'],request['revision'])
        if op=='media.peek':
            from .media_status import bridge_display
            return bridge_display(self.store,self.themis,self.local_media_enabled,request['session'],request['requests'])
        if op=='status':return self.status(request['session'],request['request_id'])
        if op=='legacy.events':return self.legacy_events()
        if op=='model.select':
            from core.context_tools import local_plan
            if _bridge_local_request(request['payload']):
                return {'kind':'chat'}
            return local_plan(request['payload'])
        if op=='model.plan':
            from .planner import next_step
            if _bridge_local_request(request['payload']):
                results = request['payload'].get('results') or []
                return {'kind':'done'} if results else {'kind':'chat'}
            return next_step(request['payload'])
        if op=='model.dialogue.v1':
            from .planner import dialogue
            return dialogue(request['session'],request['request'],request['context'])
        if op=='model.reply':
            from .planner import reply
            return reply(request['session'],request['request'],request['results'])
        if op=='research':
            from core.current_knowledge import search_forbidden
            from web_search import web_search
            query=request['query']
            if not isinstance(query,str) or not 1<=len(query)<=160 or search_forbidden(query):raise ValueError('PUBLIC_QUERY_REQUIRED')
            return [asdict(r) for r in web_search(query,max_results=4,timeout=10)]
        raise ValueError('BRIDGE_OPERATION_FORBIDDEN')


def serve(root,path,allowed_uid,project,*,require_approval=False,opencode_runner=None,opencode_root=None,
          enable_local_media=False):
    if (opencode_runner is None)!=(opencode_root is None) or (opencode_runner is not None and not require_approval):
        raise ValueError('OPENCODE_EXPLICIT_APPROVAL_REQUIRED')
    if enable_local_media and not require_approval:raise ValueError('LOCAL_MEDIA_APPROVAL_REQUIRED')
    root=Path(root);store=Store(root)
    fd=os.open(root/'service.lock',os.O_CREAT|os.O_RDWR|os.O_NOFOLLOW,0o600)
    fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
    registrations=()
    if opencode_runner is not None:
        from .opencode_local import register_opencode
        registrations=(register_opencode(store,opencode_root,opencode_runner),)
    app=Bridge(store,project=project,
               require_approval=require_approval,enable_local_media=enable_local_media,
               registrations=registrations)
    path=Path(path);parent=path.parent.lstat()
    if parent.st_uid!=os.getuid() or not stat.S_ISDIR(parent.st_mode) or parent.st_mode&0o022:raise ValueError('PEER_DIRECTORY_UNSAFE')
    def clear_stale(selected):
        if selected.exists():
            from .peers import check_socket
            import socket
            check_socket(selected,os.getuid())
            with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as check:
                try:check.connect(str(selected))
                except ConnectionRefusedError:selected.unlink()
                else:raise ValueError('SOCKET_ALREADY_EXISTS')
    stopping=threading.Event()
    def handler(owner,dispatch,limit,*,approval=False):
        slots=threading.BoundedSemaphore(limit)
        class Handler(socketserver.StreamRequestHandler):
            def handle(self):
                self.request.settimeout(5)
                peer=admitted_peer(self.request,owner)
                if peer is None:return
                pid,uid=peer
                if not slots.acquire(blocking=False):return
                try:
                    raw=self.rfile.readline(65537)
                    if len(raw)>65536 or not raw.endswith(b'\n'):raise ValueError('REQUEST_LIMIT')
                    data=json.loads(raw)
                    if approval:
                        direct=isinstance(data,dict) and (data.get('op')=='direct_wake' or data.get('choice')=='always')
                        result=dispatch(data,uid,interactive=direct and foreground_terminal(pid),desktop_pid=pid)
                    elif isinstance(data,dict) and data.get('op') in {'model.reply','model.dialogue.v1'}:
                        from rio_model_routing import reply_cancellation
                        # One request per authenticated peer connection. Any
                        # further readable data (including EOF) during reply
                        # means the caller has left or violated that contract.
                        poll=select.poll()
                        poll.register(self.request,select.POLLIN|select.POLLHUP|select.POLLERR)
                        def cancelled():
                            return stopping.is_set() or bool(poll.poll(0))
                        with reply_cancellation(cancelled):
                            result=dispatch(data)
                    else:result=dispatch(data)
                    response={'ok':True,'result':result}
                    if len(encoded(response).encode())>524288:raise ValueError('RESPONSE_LIMIT')
                except Exception as error:
                    code=str(error) if isinstance(error,ValueError) and re.fullmatch('[A-Z_]{1,80}',str(error)) else 'BRIDGE_REQUEST_FAILED'
                    response={'ok':False,'code':code}
                finally:slots.release()
                try:self.wfile.write((encoded(response)+'\n').encode())
                except OSError:pass
        return Handler
    class Server(socketserver.ThreadingMixIn,socketserver.UnixStreamServer):
        daemon_threads=True
    clear_stale(path)
    os.umask(0o077);server=Server(str(path),handler(allowed_uid,app.dispatch,16))
    approval_server=None;approval_path=path.with_name('approval.sock')
    try:
        path.chmod(0o600);grant_socket(path,allowed_uid)
        if require_approval:
            clear_stale(approval_path)
            approval_server=Server(str(approval_path),handler(os.getuid(),app.approval_dispatch,2,approval=True))
            approval_path.chmod(0o600)  # Never grant this endpoint to Core.
            threading.Thread(target=lambda:approval_server.serve_forever(poll_interval=.5),daemon=True).start()
        def stop(*_):
            stopping.set()
            threading.Thread(target=server.shutdown,daemon=True).start()
        for sig in (signal.SIGTERM,signal.SIGINT):
            signal.signal(sig,stop)
        server.serve_forever(poll_interval=.2)
    finally:
        stopping.set()
        if approval_server is not None:
            approval_server.shutdown();approval_server.server_close();approval_path.unlink(missing_ok=True)
        server.server_close();path.unlink(missing_ok=True);os.close(fd)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--themis',action='store_true',help='Require independent operator approval for effectful calls')
    parser.add_argument('--local-media',action='store_true',help='Explicitly enable private local media plugins (requires --themis)')
    args=parser.parse_args()
    if args.local_media and not args.themis:
        parser.error('--local-media requires --themis')
    policy=load_policy()
    if os.getuid()!=policy['operator_uid']:raise ValueError('OPERATOR_ACCOUNT_REQUIRED')
    from dotenv import load_dotenv
    project=Path(policy['operator_project'])
    load_dotenv(project/'.env')
    # Immutable code lives under /opt; identity/data continue to refer to the
    # existing operator project. Credentials never cross to the Core account.
    import rio_core
    rio_core.ROOT=project
    identity=Path(os.getenv('RIO_IDENTITY_PATH',str(project/'config/identity.yaml'))).expanduser()
    rio_core.IDENTITY_PATH=identity if identity.is_absolute() else project/identity
    os.environ.setdefault('RIO_MEMORY_SHADOW_LOG',str(project/'data/memory-shadow.jsonl'))
    import rio_agent
    rio_agent.ROOT=project;rio_agent.CONFIG_PATH=project/'config/agency.yaml';rio_agent.DATA_DIR=project/'data/agency'
    from .opencode_enrollment import operating_pilot
    home=Path.home()
    state_root=home/'.local/state/rio/execution-bridge'
    runner,jobs=operating_pilot(state_root,require_approval=args.themis,home=home)
    serve(state_root,policy['bridge_socket'],policy['core_uid'],policy['operator_project'],
          require_approval=args.themis,opencode_runner=runner,opencode_root=jobs,enable_local_media=args.local_media)


if __name__=='__main__':main()
