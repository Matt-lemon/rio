"""Read-only, best-effort display of one local-media request's current receipt."""
import json
import re

from . import media_commands
from .types import encoded, fingerprint, safe_text


MAX_ROWS = 20  # same bound as task.status
UNKNOWN = '로컬 미디어 요청의 현재 결과를 확인하지 못했어. 다시 보내지 않을게.'
CONSUMED = '승인은 이미 처리됐지만 결과는 아직 확인되지 않았어. 같은 요청은 다시 보내지 않을게.'
CLOSED = {
    'DENIED': '운영자가 거절했어.',
    'CANCELLED': '원래 작업의 승인 요청이 철회됐어.',
    'EXPIRED': '승인 요청이 만료됐어.',
    'SCOPE_CHANGED': '승인 요청의 대상, 권한 또는 실행 버전이 달라졌어.',
}
TERMINAL = frozenset({'SUCCEEDED', 'OBSERVED', 'FAILED', 'REJECTED', 'CANCELLED'})
DISPLAY_STATES = TERMINAL | {'PENDING', 'UNKNOWN'}


def approval_prompt(text):
    return isinstance(text, str) and ('사용자 승인이 필요해' in text or '/approve ' in text)


def read_rows(store, sql, args):
    # Neither query waits for a busy ledger owner or acquires Bridge.lock,
    # which can span the actual plugin run. Never keep a lock across IPC.
    if not store.lock.acquire(blocking=False):
        return []
    try:
        return store.rows(sql, args)
    finally:
        store.lock.release()


def display(state, message):
    return {'status': state, 'message': message}


def receipt(row, key):
    """Only a confirmed result with the same ID and outcome may be displayed."""
    if row['phase'] != 'RESULT_CONFIRMED' or row['call_state'] not in TERMINAL or not row['result']:
        return None
    result = json.loads(row['result'])
    if (not isinstance(result, dict) or result.get('request_id') != key or result.get('status') != row['call_state']
            or not isinstance(result.get('message'), str) or approval_prompt(result['message'])):
        return None
    copy = row['name'] in {media_commands.TOOLS['repair'],media_commands.TOOLS['verify']}
    if result['status'] in {'SUCCEEDED','OBSERVED'} and (
            result['status'] != ('SUCCEEDED' if row['name']==media_commands.TOOLS['repair'] else 'OBSERVED')
            or result.get('confirmation') != ('LOCAL_COPY_REREAD' if copy else 'LOCAL_BYTES_OBSERVED')):
        return None
    return display(result['status'], safe_text(result['message']))


def core_display(store, adapters, session, ids):
    if (not isinstance(ids, list) or not 1 <= len(ids) <= MAX_ROWS
            or not all(isinstance(i, str) and re.fullmatch(media_commands.TOKEN, i) for i in ids)):
        raise ValueError('INVALID_MEDIA_DISPLAY')
    marks = ','.join('?' for _ in ids)
    rows = read_rows(store, f'''SELECT t.id AS task_id,t.request,c.id,c.name,c.args,c.revision,
        c.state AS call_state,c.phase,c.result FROM tasks t JOIN sessions s ON s.id=t.session_id AND s.project=t.project
        JOIN calls c ON c.task_id=t.id AND c.id=t.id||'_0_0'
        WHERE t.project=? AND t.session_id=? AND t.direct=1 AND t.id IN ({marks})''',
        (store.project, session, *ids))
    result, wanted = {}, {}
    for row in rows:
        parsed = media_commands.parse(row['request'])
        if row['name'] not in media_commands.NAMES or not parsed or (row['name'],row['args']) != (parsed[0],encoded(parsed[1])):
            continue
        if confirmed := receipt(row,row['id']):
            result[row['task_id']] = confirmed
        else:
            wanted[row['id']] = row['revision']
    if wanted and hasattr(adapters, 'media_peek'):
        try:
            value = adapters.media_peek(session, wanted)
        except (OSError, ValueError):
            value = {}
        if isinstance(value, dict):
            for key in wanted:
                item = value.get(key)
                if (isinstance(item, dict) and isinstance(item.get('status'), str) and item['status'] in DISPLAY_STATES
                        and isinstance(item.get('message'), str)
                        and (item['status']=='PENDING' or not approval_prompt(item['message']))):
                    result[key.split('_',1)[0]] = display(item['status'],safe_text(item['message']))
    return result


def bridge_display(store, themis, enabled, session, requests):
    if (not isinstance(session, str) or not re.fullmatch(media_commands.TOKEN, session)
            or not isinstance(requests, dict) or not 1 <= len(requests) <= MAX_ROWS
            or not all(isinstance(key, str) and re.fullmatch(media_commands.KEY, key) and isinstance(revision, str)
                       and re.fullmatch(media_commands.DIGEST, revision) for key, revision in requests.items())):
        raise ValueError('INVALID_MEDIA_DISPLAY')
    if themis is None:
        return {}
    marks = ','.join('?' for _ in requests)
    # One SQLite snapshot: a consumed intent and its bridge reservation commit
    # together; only a matching, confirmed call supplies a successful receipt.
    rows = read_rows(store, f'''SELECT i.id,i.state,i.source,i.created,i.expires,i.canonical,i.request,i.digest,
        b.task_id AS bridge_task,b.name,b.args,b.revision,c.state AS call_state,c.phase,c.result
        FROM themis_intents i JOIN sessions s ON s.id=i.session
        LEFT JOIN bridge_calls b ON b.request_id=i.id AND b.session_id=i.session
        LEFT JOIN tasks t ON t.id=b.task_id AND t.session_id=i.session AND t.project=s.project
        LEFT JOIN calls c ON c.id=i.id AND c.task_id=t.id AND c.args=b.args AND c.name=b.name AND c.revision=b.revision
        WHERE s.project=? AND i.session=? AND i.id IN ({marks})''', (store.project, session, *requests))
    answer = {}
    project = fingerprint(store.project)
    now = store.clock()
    for row in rows:
        key, state = row['id'], row['state']
        scope, original = json.loads(row['canonical']), json.loads(row['request'])
        if (scope.get('name') not in media_commands.NAMES or scope.get('media_project') != project
                or scope.get('media_session') != session or scope.get('revision') != requests[key]
                or original.get('session') != session or original.get('request_id') != key
                or original.get('name') != scope['name'] or original.get('revision') != requests[key]
                or original.get('args') != scope.get('arguments')
                or media_commands.parse(original.get('original_request')) != (scope['name'],scope.get('arguments'))
                or row['digest'] != fingerprint({'request':original,'canonical':scope})):
            continue
        if state == 'CONSUMED':
            bound = (row['name'],row['revision'],row['args']) == (scope['name'],requests[key],encoded(original['args']))
            answer[key] = (receipt(row,key) if bound else None) or display('UNKNOWN', CONSUMED)
            continue
        if state == 'PENDING' and row['bridge_task'] is None:
            if not enabled or row['source'] != themis.source:
                state = 'SCOPE_CHANGED'
            elif row['created'] <= now < row['expires']:
                answer[key] = display('PENDING', '사용자 승인이 필요해. 운영자 rio-main에서 /approve '+key+'로 확인할 수 있어.')
                continue
            else:
                state = 'EXPIRED'
        if state in CLOSED:
            answer[key] = display('REJECTED', CLOSED[state])
    return answer
