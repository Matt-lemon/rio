"""Explicit, trusted-local adapter registration; no arbitrary import/discovery.

A plugin declaration is not execution permission. The existing Core/Bridge
validates the current request, capability revision and Themis approval first.
"""
from __future__ import annotations
import copy
import re
from .types import ToolResult, encoded, validate
from .capability import valid_output, valid_schema
from .coding import NAME as CODING_JOB
from .media_commands import NAMES as MEDIA_TOOLS

_NAME = re.compile(r'plugin\.[a-z][a-z0-9_.-]{1,71}\Z')
_VERSION = re.compile(r'[0-9]+\.[0-9]+\.[0-9]+\Z')
_SHA = re.compile(r'[a-f0-9]{64}\Z')

class PluginSet:
    def __init__(self, registrations=()):
        self._items={}
        for declaration, execute in registrations:
            fields={'name','version','description','effect','parameters','artifact_sha256','result_evidence_schema'}
            if isinstance(declaration,dict) and declaration.get('name')==CODING_JOB:
                fields.add('target_binding')
                binding=declaration.get('target_binding')
                if not isinstance(binding,str) or not _SHA.fullmatch(binding):
                    raise ValueError('INVALID_PLUGIN_DECLARATION')
            if (not isinstance(declaration,dict) or set(declaration)!=fields
                    or not callable(execute) or not isinstance(declaration['name'],str)
                    or not _NAME.fullmatch(declaration['name'])
                    or not isinstance(declaration['version'],str) or not _VERSION.fullmatch(declaration['version'])
                    or not isinstance(declaration['artifact_sha256'],str) or not _SHA.fullmatch(declaration['artifact_sha256'])
                    or declaration['effect'] not in {'read','compute','control','navigate'}
                    or not isinstance(declaration['description'],str) or not 1<=len(declaration['description'])<=400
                    or not valid_schema(declaration['parameters']) or declaration['parameters'].get('type')!='object'
                    or not valid_schema(declaration['result_evidence_schema']) or declaration['result_evidence_schema'].get('type')!='object'
                    or declaration['name'] in self._items):
                raise ValueError('INVALID_PLUGIN_DECLARATION')
            # Copy, validate JSON serializability, and never accept permission
            # or approval flags from a plugin declaration.
            value=copy.deepcopy(declaration)
            encoded(value)
            self._items[value['name']]=(value,execute)
    def declarations(self):
        return [copy.deepcopy(item[0]) for item in self._items.values()]
    def dispatch(self, descriptor, args, key, progress):
        item=self._items.get(descriptor['name'])
        if not item:
            return ToolResult('REJECTED','등록 어댑터를 확인하지 못했어.',request_id=key,code='TOOL_REVISION_CHANGED')
        decl, execute=item
        if any(descriptor.get(k)!=v for k,v in decl.items()) or not validate(decl['parameters'],args,crlf=decl['name']==CODING_JOB):
            return ToolResult('REJECTED','등록 어댑터 규격이 달라 실행하지 않았어.',request_id=key,code='TOOL_REVISION_CHANGED')
        # Only reachable through tracked existing runner; no approval API here.
        progress.attempted('LOCAL_PLUGIN_BOUNDARY')
        result=execute(copy.deepcopy(args),key,progress.claim) if decl['name'] in MEDIA_TOOLS else execute(copy.deepcopy(args),key)
        if not valid_output(result,key) or (result.completed and not validate(decl['result_evidence_schema'],result.evidence)):
            # A bad result after dispatch does not imply no execution.
            return ToolResult('UNKNOWN','어댑터의 결과 규격 불일치. 다시 전송하지 않을게.',request_id=key,code='PLUGIN_RESULT_INVALID')
        return result
