"""Operator input path; Core/model output can never confirm an action here."""
from __future__ import annotations

import json
import os
import sys
import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from .peers import BRIDGE_SOCKET, PeerClient, load_policy
from .pc_power import BLOCKS


APPROVAL_COMMANDS = frozenset({
    '/approvals', '/approve', '/confirm', '/deny', '/approval-status', '/approval-rules', '/revoke-approval',
})

ERROR_MESSAGES = {
    **BLOCKS,
    'APPROVAL_NOT_FOUND': '해당 승인 요청을 찾지 못했어.',
    'APPROVAL_EXPIRED': '승인 요청 시간이 만료됐어. 원래 경로에서 새로 요청해 줘.',
    'APPROVAL_SESSION_MISMATCH': '요청 세션 또는 확인 코드를 받은 콘솔 세션이 달라.',
    'OPERATOR_APPROVAL_REQUIRED': '운영자 계정의 승인 권한이 필요해.',
    'OPERATOR_ACCOUNT_REQUIRED': '인증된 운영자 계정으로 연결해 줘.',
    'APPROVAL_CHALLENGE_INVALID': '확인 코드가 맞지 않거나 새 코드가 발급됐어.',
    'APPROVAL_CLOSED': '이미 처리되거나 닫힌 요청이야. /approval-status로 확인해 줘.',
    'APPROVAL_SCOPE_CHANGED': '승인 화면을 연 뒤 요청의 실행 조건이 바뀌었어.',
    'TOOL_REVISION_CHANGED': '등록된 도구나 대상이 바뀌었어. 원래 경로에서 새로 요청해 줘.',
    'TOOL_OR_ARGUMENTS_CHANGED': '도구 또는 요청 인자가 현재 권한과 일치하지 않아.',
    'APPROVAL_TARGET_UNREGISTERED': '현재 등록된 메인 PC 대상을 확인하지 못했어.',
    'APPROVAL_RULE_NOT_ALLOWED': '이 요청에는 상시 승인을 만들 수 없어.',
    'APPROVAL_RULE_REVOKED': '상시 승인이 철회됐어.',
    'APPROVAL_RULE_NOT_FOUND': '해당 상시 승인 규칙을 찾지 못했어.',
    'APPROVAL_RULE_LIMIT': '상시 승인 규칙이 가득 찼어. 기존 규칙을 조회하고 필요 없는 규칙을 철회해 줘.',
    'APPROVAL_TERMINAL_REQUIRED': '운영자 계정의 대화형 rio-main 터미널에서 입력해 줘.',
}


class ApprovalClient:
    def __init__(self):
        policy=load_policy()
        if os.getuid()!=policy['operator_uid']:raise ValueError('OPERATOR_ACCOUNT_REQUIRED')
        from pathlib import Path
        self.peer=PeerClient(Path(BRIDGE_SOCKET).with_name('approval.sock'),policy['operator_uid'])

    def request(self,op,**args):
        return self.peer.request(op,**args)


class ApprovalConsole:
    def __init__(self,client=None,output=print):
        self.client,self.output,self.armed=client,output,None

    def request(self, op, **args):
        if self.client is None:self.client=ApprovalClient()
        return self.client.request(op, **args)

    def compatible(self, op, legacy, **args):
        try:return self.request(op, **args)
        except ValueError as error:
            if str(error) != 'APPROVAL_FIELDS_FORBIDDEN':raise
            return self.request(legacy, **args)

    def show_review(self, session, value):
        self.armed=(session,value)
        if value.get('origin_session'):
            when=datetime.fromtimestamp(value['expires'],ZoneInfo('Asia/Seoul')).strftime('%H:%M:%S KST')
            self.output('[THEMIS] 요청:', self.render(value['original_request']),
                        '출처:', self.render(value['origin']), '원래 세션:', value['origin_session'], '만료:', when)
        self.output('[THEMIS] 실행 내용:',self.render(value['canonical']))
        code=value['nonce'][:8]
        if value.get('phase')=='second':
            self.output('[THEMIS] 재확인 /confirm '+code)
        else:
            self.output('[THEMIS] 이번만 승인 /confirm '+code+' · 거절 /deny '+value['request_id'])
            if value.get('rule_scope') is not None:
                self.output('[THEMIS] 이 조건이면 항상 승인 /confirm '+code+' always',
                            self.render(value['rule_scope']))

    def direct_wake(self, text, session):
        from core.home.smartthings_pc import parse_pc_request

        if not sys.stdin.isatty() or parse_pc_request(text)!='on':return False
        key='direct_'+uuid.uuid4().hex
        try:
            value=self.request('direct_wake', session=session, request_id=key, original_request=text)
            self.output('[THEMIS]',value['result']['message'], '요청 ID', key)
        except ValueError as error:
            if str(error)=='APPROVAL_FIELDS_FORBIDDEN':return False
            self.output('[THEMIS]',ERROR_MESSAGES.get(str(error),'요청 결과를 확인하지 못했어.'),
                        '/approval-status '+key)
        except PermissionError:
            self.output('[THEMIS]',ERROR_MESSAGES['OPERATOR_ACCOUNT_REQUIRED'])
        except OSError:
            self.output('[THEMIS] 요청 결과를 확인하지 못했어. /approval-status '+key)
        return True

    def handle(self,text,session):
        parts=text.split(None,1)
        op,tail=parts[0],parts[1] if len(parts)>1 else None
        if op not in APPROVAL_COMMANDS:
            self.armed=None
            return False
        try:
            if op=='/approvals':
                self.armed=None
                rows=self.compatible('inbox','pending',session=session)
                if not rows:self.output('[THEMIS] 승인 대기 요청이 없어.')
                for row in rows:
                    self.output('[THEMIS]',row['request_id'], self.render(row.get('origin', {})),
                                row.get('origin_session',session),self.render(row['canonical']))
            elif op=='/approve' and tail:
                self.armed=None
                self.show_review(session,self.compatible('review','preview',session=session,request_id=tail))
            elif op=='/confirm' and self.armed:
                armed,self.armed=self.armed,None  # A failed RPC never auto-retries.
                owner,value=armed
                if owner!=session:raise ValueError('APPROVAL_SESSION_MISMATCH')
                code=value['nonce'][:8]
                if not sys.stdin.isatty() or tail not in (code,code+' always'):raise ValueError('APPROVAL_CHALLENGE_INVALID')
                args=dict(session=session,request_id=value['request_id'],digest=value['digest'],nonce=value['nonce'])
                if 'origin_session' in value:
                    result=self.request('decide',**args,origin_session=value['origin_session'],
                                        choice='always' if tail.endswith(' always') else 'once')
                else:
                    if tail!=code:raise ValueError('APPROVAL_RULE_NOT_ALLOWED')
                    result=self.request('confirm',**args)
                if 'reconfirm' in result:
                    self.show_review(session,result['reconfirm'])
                    return True
                payload=result.get('result',result)
                self.output('[THEMIS] 결과:',self.render(payload))
                if value.get('origin',{}).get('path')=='rio-main':
                    self.output('[THEMIS] 결과 조회 /approval-status '+value['request_id'])
                else:
                    self.output('[THEMIS] 원래 대화에서 /resume으로 기존 결과를 확인할 수 있어.')
            elif op=='/deny' and tail:
                self.armed=None
                self.output('[THEMIS]',self.render(self.compatible('reject','deny',session=session,request_id=tail)))
            elif op=='/approval-status' and tail:
                self.armed=None
                self.output('[THEMIS]',self.render(self.request('lookup',session=session,request_id=tail)))
            elif op=='/approval-rules' and not tail:
                self.armed=None
                self.output('[THEMIS]',self.render(self.request('rules',session=session)))
            elif op=='/revoke-approval' and tail:
                self.armed=None
                self.output('[THEMIS]',self.render(self.request('revoke',session=session,rule_id=tail)))
            else:raise ValueError('APPROVAL_COMMAND_REQUIRED')
        except (ValueError,OSError) as error:
            self.armed=None
            code='OPERATOR_ACCOUNT_REQUIRED' if isinstance(error,PermissionError) else str(error)
            self.output('[THEMIS]',ERROR_MESSAGES.get(code,'승인을 확인하지 못했어. /approval-status로 확인해 줘.'))
        return True

    @staticmethod
    def render(value):
        raw=json.dumps(value,ensure_ascii=False,sort_keys=True,allow_nan=False)
        return ''.join(c if c.isprintable() else '\\u'+format(ord(c),'04x') for c in raw)
