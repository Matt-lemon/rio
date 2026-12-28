"""Capability V1 metadata and result contract; registration conveys no authority."""
from __future__ import annotations

import copy
import functools
import re

from .types import ToolResult, encoded, source_revision, validate

VERSION = 1
CAPABILITY_VERSION = '1.0.0'
STATUSES = frozenset({'SUCCEEDED','OBSERVED','RETURNED','SCHEDULED','FAILED','REJECTED',
    'CANCELLED','UNKNOWN','DISPATCHED','IN_FLIGHT','PREPARED','UNAVAILABLE','NEED_INPUT','PREVIEW'})
_ID = re.compile(r'[A-Za-z0-9_.\-\uac00-\ud7a3]{1,80}\Z')
OUTPUT_SCHEMA = {
    'type':'object','additionalProperties':False,
    'required':['status','message','evidence','request_id','confirmation','code'],
    'properties': {
        'status':{'type':'string','enum':sorted(STATUSES)},
        'message':{'type':'string'}, 'evidence':{'type':'object'},
        'request_id':{'type':['string','null']},
        'confirmation':{'type':'string'}, 'code':{'type':['string','null']},
    },
}

def valid_schema(schema, depth=0):
    """Validate the bounded dialect actually understood by types.validate."""
    if not isinstance(schema,dict) or depth>12:return False
    kind=schema.get('type')
    common={'type','description','enum'}
    extra={'object':{'properties','required','additionalProperties'},'string':{'minLength','maxLength'},
           'number':{'minimum','maximum'},'integer':{'minimum','maximum'},'boolean':set()}
    if not isinstance(kind,str) or kind not in extra or set(schema)-common-extra[kind]:return False
    if 'description' in schema and (not isinstance(schema['description'],str) or len(schema['description'])>400):return False
    if kind=='object':
        props=schema.get('properties'); required=schema.get('required',[])
        if (not isinstance(props,dict) or not isinstance(required,list) or any(not isinstance(k,str) for k in required)
                or len(required)!=len(set(required)) or not set(required)<=set(props)
                or schema.get('additionalProperties') is not False
                or not all(isinstance(k,str) and valid_schema(v,depth+1) for k,v in props.items())):return False
    elif kind=='string':
        low,high=schema.get('minLength',0),schema.get('maxLength',4096)
        if type(low) is not int or type(high) is not int or not 0<=low<=high<=16000:return False
    elif kind in {'number','integer'}:
        low,high=schema.get('minimum',-1e15),schema.get('maximum',1e15)
        if (type(low) not in (int,float) or type(high) not in (int,float) or not -1e15<=low<=high<=1e15):return False
    if 'enum' in schema:
        if kind=='object':return False
        values=schema['enum']
        if not isinstance(values,list) or not values or len(values)>256:return False
        base={k:v for k,v in schema.items() if k!='enum'}
        if not all(validate(base,v) for v in values):return False
    try:return len(encoded(schema).encode())<=16384
    except (ValueError,TypeError,UnicodeError,RecursionError):return False

@functools.lru_cache(maxsize=1)
def implementation_revision():
    # A protected release's code is immutable until a new process is launched.
    return source_revision()

def metadata(tool):
    """Derive from the trusted catalog, never from a model/recipe proposal."""
    name, effect = tool['name'], tool['effect']
    if not isinstance(name,str) or not _ID.fullmatch(name) or effect not in {'read','control','compute','navigate'}:
        raise ValueError('INVALID_CAPABILITY')
    if not isinstance(tool.get('parameters'),dict) or tool['parameters'].get('type') != 'object':
        raise ValueError('INVALID_CAPABILITY')
    if not isinstance(tool.get('description'),str) or not tool['description'].strip():
        raise ValueError('INVALID_CAPABILITY')
    if not isinstance(tool.get('permissions'),list) or any(not isinstance(v,str) for v in tool['permissions']):
        raise ValueError('INVALID_CAPABILITY')
    pre = ['current_capability_revision','current_project_session','fresh_user_request','current_policy']
    if name in {'browser.open_result','browser.back_results'}:
        pre.append('same_session_browser_result')
    if name.startswith(('home.','pc.')) and (name not in {'home.status','pc.status'}):
        pre.append('current_device_binding')
    if name in {'pc.wake','pc.shutdown'} or name.startswith('legacy.'):
        pre.append('explicit_command')
    if name.startswith('plugin.'):
        pre.append('current_local_adapter_artifact')
    from .media_commands import NAMES as MEDIA_TOOLS
    if name in MEDIA_TOOLS:
        pre.extend(('explicit_local_media_command', 'private_project_session_slot', 'single_operator_approval'))
    if name.startswith('registered.'):
        pre.append('current_validated_package_hash')
    if effect != 'read':
        pre.append('effect_permission_check')
    evidence = ('opaque_return_only' if name.startswith('legacy.') else
                'search_snippets_only' if name=='web.search' else
                'navigation_observation_only' if effect=='navigate' else
                'backend_receipt_or_report' if effect=='control' else
                'verified_local_bytes' if name in MEDIA_TOOLS else
                'workspace_result' if effect=='compute' else 'reported_observation')
    output_schema=copy.deepcopy(OUTPUT_SCHEMA)
    if 'result_evidence_schema' in tool:
        # Adapter evidence schema applies to successful results; refusals and
        # errors retain the common envelope.
        output_schema['allOf']=[{'if':{'properties':{'status':{'enum':['SUCCEEDED','OBSERVED','RETURNED','SCHEDULED']}}},
                                 'then':{'properties':{'evidence':copy.deepcopy(tool['result_evidence_schema'])}}}]
    return {
        'capability_contract_version': VERSION,
        'capability_id':name, 'input_schema':copy.deepcopy(tool['parameters']),
        'output_schema':output_schema, 'preconditions':pre,
        'evidence_level':evidence,
        'required_permission':{'scopes':list(tool['permissions']),
                               'policy':'fresh_dispatch_policy','granted':False},
        'implementation_revision':implementation_revision(),
    }

def effective(catalog, tool, args):
    """A request-specific view, not permission issuance; use existing policy."""
    from .themis_policy import approval_class
    effect=catalog.effect(tool,args)
    scopes={'read':['external.read'],'navigate':['browser.navigate'],'compute':['workspace.compute'],'control':['device.control']}[effect]
    return {
        'capability_id':tool['capability_id'],'version':tool['version'],'revision':tool['revision'],
        'effect':catalog.effect(tool,args),'input_schema':tool['input_schema'],
        'output_schema':tool['output_schema'],'preconditions':list(tool['preconditions']),
        'evidence_level':tool['evidence_level'],
        'required_permission':{**tool['required_permission'],'scopes':scopes,
                               'approval_class':approval_class(catalog,tool,args)},
        'implementation_revision':tool['implementation_revision'],
        **({'backend_output_schema':copy.deepcopy(tool['backend_output_schema'])} if 'backend_output_schema' in tool else {}),
    }

def valid_output(result, request_id):
    """Common adapter envelope. Evidence content is still interpreted by its owner."""
    if not isinstance(result,ToolResult):
        return False
    if (not isinstance(result.status,str) or result.status not in STATUSES
            or not isinstance(result.message,str) or not isinstance(result.evidence,dict)
            or not isinstance(result.confirmation,str)
            or result.request_id not in (None,request_id)
            or (result.code is not None and not isinstance(result.code,str))):
        return False
    def strict_json(v, depth=0):
        if depth>24:return False
        if type(v) in (str,int,bool,float) or v is None:return True
        if isinstance(v,list):return all(strict_json(x,depth+1) for x in v)
        if isinstance(v,dict):return all(type(k) is str and strict_json(x,depth+1) for k,x in v.items())
        return False
    try:
        return strict_json(result.evidence) and len(encoded(result.public()).encode('utf-8'))<=500000
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        return False
