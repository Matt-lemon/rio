"""P5 local, read-only verified recipe references. No replay/dispatch interface."""
from __future__ import annotations

import json
import re
from .types import ToolResult, encoded, fingerprint
from .capability import valid_output
from .runner import ToolRunner

RECIPE_VERSION = 1
MAX_AGE_SECONDS = 7*86400
MAX_STEPS = 8
HEX = re.compile(r'[a-f0-9]{64}\Z')
_SUCCESS = frozenset({'OBSERVED','SUCCEEDED'})

def lookup(journal, catalog, *, project, receipt_id, now):
    """Resolve only a published, reverified, current recipe in one read snapshot.

    Returns local metadata and hashes, never input arguments, raw results, or a
    grant to execute. A new user turn must independently pass normal Core and
    Themis checks. Any stale/unknown context requires fresh verification.
    """
    from work_memory import _identifier, _ledger_rows_batch, _candidate_from_rows, validate, receipt_id as rid
    _identifier(project,'project')
    if not isinstance(receipt_id,str) or not HEX.fullmatch(receipt_id):
        raise ValueError('INVALID_RECIPE_RECEIPT')
    db=journal.db
    row=db.execute(
        "SELECT w.project,w.task_id,w.event_seq,w.task_revision,w.receipt_id,w.outcome,w.receipt_json "
        "FROM work_memory_v1 w JOIN work_memory_outbox_v1 o ON o.project=w.project AND o.task_id=w.task_id "
        "AND o.event_seq=w.event_seq AND o.task_revision=w.task_revision AND o.receipt_id=w.receipt_id "
        "WHERE w.project=? AND w.receipt_id=? AND o.state='DONE' AND w.outcome='VERIFIED'",
        (project,receipt_id)).fetchone()
    if row is None:raise ValueError('RECIPE_NOT_AVAILABLE')
    cached=validate(json.loads(row['receipt_json']))
    task,event_seq,revision=row['task_id'],row['event_seq'],row['task_revision']
    if rid(cached)!=receipt_id or (cached['project'],cached['task_id'],cached['event_seq'],cached['task_revision'])!=(project,task,event_seq,revision):
        raise ValueError('RECIPE_EVIDENCE_CHANGED')
    ledger=_ledger_rows_batch(db,project,[task]).get(task,{})
    try:
        current=_candidate_from_rows(ledger,project=project,task_id=task,event_seq=event_seq,
                                     task_revision=revision,proof_mode='python')
    except (ValueError,TypeError,KeyError) as exc:
        raise ValueError('RECIPE_EVIDENCE_CHANGED') from exc
    if current['outcome']!='VERIFIED' or current!=cached or ledger['task']['state']!='COMPLETED':
        raise ValueError('RECIPE_EVIDENCE_CHANGED')
    terminals=[e for e in ledger['events'] if e['kind']=='TASK_FINISHED']
    latest=terminals[-1]
    if latest['seq']!=event_seq or not 0<=now-latest['created']<=MAX_AGE_SECONDS:
        raise ValueError('RECIPE_STALE')
    calls=list(db.execute("SELECT * FROM calls WHERE task_id=? ORDER BY created,rowid LIMIT ?",(task,MAX_STEPS+1)))
    if not 1<=len(calls)<=MAX_STEPS:raise ValueError('RECIPE_NO_BOUND_STEPS')
    refs=list(db.execute("SELECT seq,payload FROM events WHERE task_id=? AND session_id=? AND kind='CALL_CAPABILITY_EVIDENCE' ORDER BY seq",(task,ledger['task']['session_id'])))
    if len(refs)!=len(calls) or any(not 0<e['seq']<event_seq for e in refs):
        raise ValueError('RECIPE_EVIDENCE_CHANGED')
    steps=[]
    for call in calls:
        call=dict(call)
        if (ToolRunner.unresolved(call) or call['phase']!='RESULT_CONFIRMED' or call['state'] not in _SUCCESS
                or not call['result'] or not latest['created']>=call['updated']>=call['created']):
            raise ValueError('RECIPE_UNVERIFIED_STEP')
        # The capability's revision incorporates its schema, implementation,
        # dynamic target/package binding and permissions.
        try:
            args=json.loads(call['args']);tool=catalog.check(call['name'],args,call['revision'])
            cap=catalog.capability(call['name'],args,call['revision'])
            saved=json.loads(call['result'])
            if not isinstance(saved,dict) or set(saved)!=set(ToolResult.__dataclass_fields__):
                raise ValueError('RECIPE_RESULT_FORMAT')
            result=ToolResult.restore(saved)
        except (ValueError,TypeError,KeyError,AttributeError) as exc:
            raise ValueError('RECIPE_ENVIRONMENT_CHANGED') from exc
        if cap['effect']!=call['effect'] or cap['required_permission']['approval_class']=='blocked':
            raise ValueError('RECIPE_ENVIRONMENT_CHANGED')
        if (not valid_output(result,call['id']) or result.request_id!=call['id']
                or result.status!=call['state'] or not result.evidence or result.confirmation=='NONE'
                or cap['evidence_level']=='opaque_return_only'):
            raise ValueError('RECIPE_UNVERIFIED_STEP')
        proof={'call_id':call['id'],'capability_id':cap['capability_id'],'capability_version':cap['version'],
               'capability_revision':cap['revision'],'implementation_revision':cap['implementation_revision'],
               'task_revision':revision,'args_sha256':fingerprint(args),'result_sha256':fingerprint(result.public())}
        matches=[e['seq'] for e in refs if e['payload']==encoded(proof)]
        if len(matches)!=1:raise ValueError('RECIPE_EVIDENCE_CHANGED')
        # No replay of ephemeral browser state or old physical-device bindings.
        # Typed historical evidence is only a recipe candidate; the new session
        # must establish all such preconditions independently if it uses one.
        steps.append({
            'capability_id':cap['capability_id'],'capability_version':cap['version'],
            'capability_revision':cap['revision'],'implementation_revision':cap['implementation_revision'],
            'effect':cap['effect'],'args_sha256':fingerprint(args),
            'preconditions':cap['preconditions'],'required_permission':cap['required_permission'],
            'evidence_level':cap['evidence_level'],'call_id':call['id'],
            'result_sha256':fingerprint(result.public()),'historical_status':result.status,
            'capability_evidence_event_seq':matches[0],
        })
    body={'version':RECIPE_VERSION,'project':project,'receipt_id':receipt_id,
          'task_id':task,'task_revision':revision,'event_seq':event_seq,
          'evidence':current['evidence'],'steps':steps,'authority':'NONE',
          'replay_allowed':False,'external_projection':[]}
    return {'recipe_id':fingerprint(body),**body}

def render(recipe):
    lines=[f"검증된 과거 절차: {recipe['recipe_id']} (v{recipe['version']})"]
    for no,step in enumerate(recipe['steps'],1):
        lines.append(f"{no}. {step['capability_id']} v{step['capability_version']} / 이전 관측 {step['historical_status']}")
    lines.append('이 절차는 참고 기록이야. 현재 사용자 요청과 전제조건·권한을 새로 확인해야 하고 자동 재실행하지 않아.')
    return '\n'.join(lines)
