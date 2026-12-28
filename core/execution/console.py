"""Responsive terminal presentation; all execution lives in the service."""
from __future__ import annotations

import json
import os
from pathlib import Path
import queue
import stat
import threading
import tempfile
import time
import uuid

from .client import CoreClient
from .lifecycle import STATES
from core.product_version import PRODUCT_VERSION
from core.state_lock import private_file_lock
from core.terminal_input import multiline_slash_commands, normalize_user_input


class SessionPointerCorrupt(ValueError):
    """Corrupt state is never authority to pick or create a new session."""


def _private_info(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
            or getattr(info, 'st_file_attributes', 0) & getattr(stat, 'FILE_ATTRIBUTE_REPARSE_POINT', 0)
            or not hasattr(os, 'getuid') or info.st_uid != os.getuid() or info.st_mode & 0o077):
        raise ValueError('PRIVATE_SESSION_REQUIRED')


def _same_file(path, info):
    other = path.lstat()
    _private_info(other)
    if (info.st_dev, info.st_ino) != (other.st_dev, other.st_ino):
        raise ValueError('PRIVATE_SESSION_REQUIRED')


def _read_private_bytes(path, limit):
    """Read bounded private bytes, validating the exact opened inode."""
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    _private_info(info)
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
    fd = os.open(path, flags)
    with os.fdopen(fd, 'rb') as stream:
        opened = os.fstat(stream.fileno())
        _private_info(opened)
        _same_file(path, opened)
        if (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino):
            raise ValueError('PRIVATE_SESSION_REQUIRED')
        data = stream.read(limit + 1)
    if len(data) > limit:
        raise SessionPointerCorrupt('SESSION_POINTER_CORRUPT')
    return data


def _unique_fields(pairs):
    value = {}
    for key, field in pairs:
        if key in value:
            raise ValueError('DUPLICATE_SESSION_FIELD')
        value[key] = field
    return value


def _valid_position(session, cursor):
    return (isinstance(session, str) and 1 <= len(session) <= 128
            and type(cursor) is int and cursor >= 0)


def _decode_pointer(data):
    try:
        value = json.loads(data, object_pairs_hook=_unique_fields)
        if (not isinstance(value, dict) or set(value) - {'session', 'cursor'}
                or not _valid_position(value.get('session'), value.get('cursor', 0))):
            raise ValueError()
    except (ValueError, TypeError, RecursionError):
        raise SessionPointerCorrupt('SESSION_POINTER_CORRUPT') from None
    return value


def _read_pointer(path):
    data = _read_private_bytes(path, 1024)
    return (_decode_pointer(data), data) if data is not None else (None, None)


def _sync_parent(path):
    """Durably order rename/unlink on the supported POSIX IPC platform."""
    fd = os.open(path.parent, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0)
                 | getattr(os, 'O_NOFOLLOW', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _atomic_private_write(path, data, prefix):
    try:
        _private_info(path.lstat())
    except FileNotFoundError:
        pass
    fd, temporary = tempfile.mkstemp(prefix=prefix, dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            os.fchmod(stream.fileno(), 0o600)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        _sync_parent(path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def saved_session():
    # Persistent Core IPC itself requires platform ownership validation.
    # Do not silently substitute an unverified Windows ACL for a POSIX mode.
    if not hasattr(os, 'getuid'):
        raise ValueError('PRIVATE_SESSION_PLATFORM_UNSUPPORTED')
    from .store import private_directory
    root = private_directory(Path.home()/'.local/state/rio/core-client')
    path = root/'session.json'
    with session_lock(path):
        _recover_session_switch(path)
        value, _ = _read_pointer(path)
        return value['session'] if value else None, path


def save_session(path, session, cursor):
    if not _valid_position(session, cursor):
        raise SessionPointerCorrupt('SESSION_POINTER_CORRUPT')
    # Validate an existing target even on a same-session cursor update.
    _read_pointer(path)
    data = json.dumps({'session': session, 'cursor': cursor}).encode()
    if len(data) > 1024:
        raise SessionPointerCorrupt('SESSION_POINTER_CORRUPT')
    _atomic_private_write(path, data, '.rio-session-')


def backup_session(path, data):
    """Rotate old private bytes only after a successful pointer switch."""
    backup = path.with_name(path.name + '.bak')
    _decode_pointer(data)
    _atomic_private_write(backup, data, '.rio-session-bak-')
    return backup


def _switch_path(path):
    return path.with_name(path.name + '.switch')


def _stage_session_switch(path, previous_bytes, session, cursor):
    """Preserve exact prior bytes before committing the new primary pointer.

    The older backup remains untouched until the primary commit succeeds.
    All callers hold session_lock; a pending marker must first be recovered.
    """
    previous = _decode_pointer(previous_bytes)
    if not _valid_position(session, cursor) or previous['session'] == session:
        raise SessionPointerCorrupt('SESSION_POINTER_CORRUPT')
    marker = _switch_path(path)
    if _read_private_bytes(marker, 4096) is not None:
        raise SessionPointerCorrupt('SESSION_POINTER_CORRUPT')
    backup = path.with_name(path.name + '.bak')
    try:
        _private_info(backup.lstat())
    except FileNotFoundError:
        pass
    data = json.dumps({'version': 1, 'previous': previous_bytes.hex(),
                       'session': session, 'cursor': cursor}).encode()
    if len(data) > 4096:
        raise SessionPointerCorrupt('SESSION_POINTER_CORRUPT')
    _atomic_private_write(marker, data, '.rio-session-switch-')


def _recover_session_switch(path):
    """Finalize or discard an interrupted switch without opening/replaying work.

    Only the private primary is authoritative. If it is still exactly the old
    pointer, the switch never committed: retain the older backup. If it is
    the new pointer, publish the old bytes as the backup. Any other state is
    ambiguous and must be preserved for explicit recovery.
    """
    marker = _switch_path(path)
    data = _read_private_bytes(marker, 4096)
    if data is None:
        return
    try:
        switch = json.loads(data, object_pairs_hook=_unique_fields)
        if (not isinstance(switch, dict) or set(switch) != {'version', 'previous', 'session', 'cursor'}
                or type(switch['version']) is not int or switch['version'] != 1
                or not _valid_position(switch['session'], switch['cursor'])):
            raise ValueError()
        previous_bytes = bytes.fromhex(switch['previous'])
        if len(previous_bytes) > 1024:
            raise ValueError()
        previous = _decode_pointer(previous_bytes)
        if previous['session'] == switch['session']:
            raise ValueError()
    except (ValueError, TypeError, RecursionError):
        raise SessionPointerCorrupt('SESSION_POINTER_CORRUPT') from None
    current, current_bytes = _read_pointer(path)
    if current_bytes == previous_bytes:
        # A crash before the primary rename must not overwrite the old backup.
        pass
    elif (current is not None and current['session'] == switch['session']
          and current.get('cursor', 0) >= switch['cursor']):
        # Even if the primary rename survived a crash before its directory
        # fsync, make it durable before replacing the older backup.
        _sync_parent(path)
        backup_session(path, previous_bytes)
    else:
        raise SessionPointerCorrupt('SESSION_POINTER_CORRUPT')
    marker.unlink()
    _sync_parent(marker)


def session_lock(path):
    """Serialize pointer read/open/save across concurrently starting consoles."""
    return private_file_lock(path.with_name(path.name + '.lock'))



def save_cursor_if_current(path, session, cursor):
    """Never overwrite another session or unreadable/corrupt pointer."""
    with session_lock(path):
        try:
            _recover_session_switch(path)
            saved, _ = _read_pointer(path)
        except (FileNotFoundError, SessionPointerCorrupt):
            return False
        if saved is None or saved['session'] != session:
            return False
        if saved.get('cursor', 0) >= cursor:
            return True
        save_session(path, session, cursor)
        return True


def speak(voice, text, *, presence, incoming, exit_requested, input_gate, interval=1):
    """Keep this speaker busy while waiting; queued user input wins new speech."""
    stop=threading.Event();failed=threading.Event()
    def heartbeat():
        while not stop.wait(interval):
            try:presence()
            except (OSError,ValueError):failed.set();return
    presence()
    worker=None;successful=False
    try:
        with input_gate:
            if exit_requested.is_set() or not incoming.empty():return False
            worker=threading.Thread(target=heartbeat,daemon=True);worker.start()
            if hasattr(voice,'begin_utterance'):voice.begin_utterance()
            voice.feed(text);voice.flush()
        voice.wait()
        successful=bool(getattr(voice,'audio_succeeded',False))
    finally:
        stop.set()
        if worker is not None:
            worker.join(timeout=9)
            if worker.is_alive():failed.set()
    return successful and not failed.is_set() and not exit_requested.is_set()


def run(voice, *, client=None, read_input=None, one_shot=None, approval_client=None, direct_wake=False, session=None):
    if client is None and not hasattr(os, 'getuid'):
        raise ValueError('PRIVATE_SESSION_PLATFORM_UNSUPPORTED')
    client = client or CoreClient()
    from .themis_client import APPROVAL_COMMANDS, ApprovalConsole
    from .coding import INVALID_REQUEST as CODING_INPUT_ERRORS, intent as coding_intent
    from . import media_commands, media_status
    approvals = ApprovalConsole(approval_client)
    def task_label(text, limit):
        if media_commands.intent(text):
            return '[로컬 미디어 요청]'
        return '[격리 코딩 요청]' if coding_intent(text) else text[:limit]
    def media_display(ids):
        if not ids:
            return {}
        try:
            result = client.request('task.media_display', session=session, ids=ids)
        except (ValueError, OSError):
            return {}
        return result if isinstance(result, dict) else {}
    try:
        _, path = saved_session()
        explicit = session is not None
        with session_lock(path):
            # Re-read under the lock; don't trust a previously observed
            # pointer when another console had time to change it.
            _recover_session_switch(path)
            previous, previous_bytes = _read_pointer(path)
            ident = session if explicit else (previous['session'] if previous else None)
            try:
                opened = client.request('session.open', session=ident)
            except ValueError as error:
                if explicit or ident is None or str(error) != 'SESSION_PROJECT_MISMATCH':
                    raise
                opened = client.request('session.open', session=None)
                print('현재 프로젝트의 새 세션으로 연결했어.')
            session, cursor = opened['session'], opened['cursor']
            if previous is not None and previous['session'] == session:
                cursor = max(0, min(cursor, previous.get('cursor', 0)))
            switching = previous is not None and previous['session'] != session
            if switching:
                _stage_session_switch(path, previous_bytes, session, cursor)
            save_session(path, session, cursor)
            if switching:
                try:
                    _recover_session_switch(path)
                except OSError:
                    # The new pointer is already committed. A pending marker
                    # preserves the previous bytes until recovery can finish.
                    print('Rio: 세션 전환은 완료했지만 이전 포인터 백업을 저장하지 못했어. 다음 접속에서 복구를 시도할게.')
    except SessionPointerCorrupt:
        print('Rio: 세션 포인터 손상을 확인했어. 원본과 백업은 보존했어. 관리자에게 복구를 요청해 줘.')
        return False
    connection = uuid.uuid4().hex
    incoming = queue.Queue()
    closed = threading.Event()
    exit_requested = threading.Event()
    input_gate = threading.RLock()
    active, busy, voice_ready = None, False, False
    last_heartbeat = 0
    if one_shot is None:
        print(f'리오 {PRODUCT_VERSION} 실행 코어에 연결했어. /tasks · /pause · /resume · /cancel · /suggestions · /interests · /exit')
        for pending in opened['pending']:
            print('저장된 작업:', pending['id'], pending['state'], task_label(pending['request'],80))
        def reader():
            while not closed.is_set():
                try:
                    from core.terminal_input import read_user_input
                    raw=read_input() if read_input else read_user_input('You: ')
                    value=raw if coding_intent(raw) or media_commands.intent(raw) else normalize_user_input(raw)
                except (EOFError, KeyboardInterrupt, StopIteration):
                    value='/exit'
                with input_gate:
                    if value in {'/exit','/quit'}:exit_requested.set()
                    incoming.put(value)
                if exit_requested.is_set():return
        threading.Thread(target=reader, daemon=True).start()
    else:
        incoming.put(one_shot)
    try:
        while not closed.is_set():
            try:
                text = incoming.get(timeout=0.2)
            except queue.Empty:
                text = None
            if text and text.strip():
                if busy and text in {'잠깐만', '그만', '그만해', '중지해줘', '작업 중지해줘', '멈춰'}:
                    text = '/pause'
                elif busy and text in {'취소해줘', '작업 취소해줘'}:
                    text = '/cancel'
                if text in {'/exit', '/quit'}:
                    if busy:
                        print('Rio: 연결만 닫고 요청한 작업은 계속 진행해. 다음 접속에서 /tasks로 확인할 수 있어.')
                    break
                parts = text.split(None, 1)
                op, tail = parts[0], parts[1] if len(parts) > 1 else None
                multiline = '\n' in text or '\r' in text
                if multiline:
                    if multiline_slash_commands(text) & APPROVAL_COMMANDS:
                        print('[THEMIS] 승인 명령은 한 줄씩 직접 입력해 줘. 여러 줄 입력은 전송하지 않았어.')
                        if one_shot is not None:
                            return False
                        continue
                    # A multiline paste is user text, never a sequence of
                    # slash commands or an interactive approval request.
                    op, tail = '', None
                try:
                    if one_shot is not None and op in APPROVAL_COMMANDS:
                        print('[THEMIS] 승인은 대화형 운영자 입력에서만 처리해. 자동 승인하지 않을게.')
                        return False
                    if not multiline and approvals.handle(text,session):
                        pass
                    elif op == '/work':
                        from work_memory import WORK_HELP, work_command
                        parsed = work_command(text) or {'action': 'help'}
                        if parsed['action'] == 'help':
                            print('Rio:', WORK_HELP)
                        elif parsed['action'] == 'recipe':
                            result=client.request('work.recipe',session=session,receipt_id=parsed['query'])
                            print('Rio:',result['text'])
                        else:
                            result = client.request(
                                'work.recall', session=session,
                                query=parsed['query'], history=parsed['history'])
                            print('Rio:', result.get('text') or '해당 작업의 확인 가능한 기록을 찾지 못했어.')
                        if one_shot is not None:
                            return True
                    elif op in {'/pause', '/resume', '/cancel'}:
                        result = client.request('task.' + op[1:], session=session, **({'id': tail} if tail else {}))
                        answer = result.get('answer') or result['state']
                        if media_commands.intent(result.get('request')) and (
                                (op == '/resume' and result['state'] == 'QUEUED') or
                                (op != '/resume' and media_status.approval_prompt(answer))):
                            # QUEUED still carries the previous task's answer.
                            # The normal final event will present the observed result.
                            answer = '같은 요청의 결과를 표시할게. 다시 실행하지 않아.' if op == '/resume' else media_status.UNKNOWN
                        print('Rio:', answer, result['id'])
                        if op == '/resume' and result['state'] == 'QUEUED':
                            active, busy = result['id'], True
                        elif result['id'] == active:
                            busy = False
                    elif op == '/tasks':
                        rows = client.request('task.status', session=session, **({'id': tail} if tail else {}))
                        rows = [rows] if isinstance(rows, dict) else rows
                        views = media_display([t['id'] for t in rows if media_commands.intent(t['request'])
                                               and t['state'] in {'UNKNOWN','PAUSED','WAITING_INPUT'}])
                        for task in rows:
                            print(task['id'], task['state'], task_label(task['request'],100))
                            answer = task.get('answer')
                            if media_commands.intent(task['request']):
                                current = views.get(task['id'])
                                if current:
                                    answer = current['message']
                                elif media_status.approval_prompt(answer) or task['state']=='UNKNOWN':
                                    answer = media_status.UNKNOWN
                            if answer:
                                print('Rio:', answer)
                    elif op == '/clear':
                        client.request('session.clear', session=session)
                        print('Rio: 대화 문맥은 비웠어. 실행·미확정 기록은 보존했어.')
                    elif op == '/suggestions':
                        for item in client.request('suggestions.list', session=session):
                            print('Rio:', item['text'])
                            for row in item['evidence'].get('results', []):
                                print(row['title'], row['url'])
                    elif op == '/interests':
                        if tail:
                            action, item = tail.split(None, 1)
                            rows = client.request('interests.update', session=session, id=item, action=action)
                        else:
                            rows = client.request('interests.list', session=session)
                        for item in rows:
                            print(item['id'], item['topic'], '제외' if item['excluded'] else '만료' if item.get('expired') else '유지' if item['kept'] else '작업 참고')
                    elif op in {'/status', '/system', '/memory'}:
                        if op == '/status':
                            print(client.request('health'))
                        elif op == '/system':
                            from rio_core import load_identity, build_system_prompt
                            print(build_system_prompt(load_identity()))
                        else:
                            from core.memory.nas_client import NasMemoryClient
                            print('기억 API:', NasMemoryClient().health())
                    elif active and busy:
                        result=client.request('task.steer', session=session, id=active, request=text)
                        state=result.get('state') if isinstance(result,dict) else None
                        if state in ('QUEUED','RUNNING'):
                            print('Rio: 수정 요청을 저장했어. 다음 도구 실행 전에 반영할게.')
                        elif isinstance(state,str) and state in STATES:
                            print('Rio:', result.get('answer') or state)
                            busy=False
                        else:
                            # An acknowledgement is not a task row. Keep the
                            # active task until a real state or event arrives.
                            print('Rio: 수정 요청의 상태는 아직 확인하지 못했어. 자동으로 다시 보내지 않을게.')
                    elif direct_wake and one_shot is None and not multiline and approvals.direct_wake(text,session):
                        pass
                    else:
                        task = client.request('task.submit', session=session, request=text)
                        active, busy = task['id'], True
                    client.request('session.presence', session=session, client=connection, busy=busy,
                                   voice_ready=voice_ready, user_input=True)
                except (ValueError, OSError) as error:
                    print('Rio:', {'LOCAL_MEDIA_COMMAND_REQUIRED': media_commands.HELP,
                                   'LOCAL_MEDIA_NEW_TASK_REQUIRED': media_commands.NEW_REQUEST}.get(str(error),
                          CODING_INPUT_ERRORS.get(str(error),'요청 전달이나 상태를 확인하지 못했어. 기존 실행기로 자동 재전송하지 않을게.')))
                    if one_shot is not None:
                        return False
            try:
                before_cursor = cursor
                for event in client.request('task.events', session=session, after=cursor):
                    cursor = event['seq']
                    payload = event['payload']
                    if event['kind'] == 'TASK_FINISHED':
                        answer = payload['message']
                        if payload.get('local_only') and media_status.approval_prompt(answer):
                            # Reading history is not proof that the approval is
                            # still open. Never query for each replayed event.
                            view = (media_display([active]).get(active) if event['task_id']==active else None)
                            answer = view['message'] if view else media_status.UNKNOWN
                        print('Rio:', answer)
                        if event['task_id'] == active:
                            if not payload.get('local_only'):
                                try:
                                    voice_ready = speak(voice,payload['message'],incoming=incoming,
                                        exit_requested=exit_requested,input_gate=input_gate,
                                        presence=lambda:client.request('session.presence',session=session,
                                            client=connection,busy=True,voice_ready=False,user_input=False))
                                except Exception:
                                    voice_ready = False
                            busy = False
                            if one_shot is not None:
                                save_cursor_if_current(path, session, cursor)
                                return payload['state'] == 'COMPLETED'
                    elif event['kind'] == 'APPROVAL_RESULT':
                        print('Rio: [메인 PC 켜기]', payload['message'])
                    elif event['kind'] in {'TASK_STOPPED','TASK_STOP_UNCERTAIN'}:
                        print('Rio:', payload['message'])
                        if event['task_id'] == active:
                            busy = False
                if cursor != before_cursor:
                    # Never recreate or rewind the saved session when another
                    # console switched it or it became unreadable.
                    save_cursor_if_current(path, session, cursor)
                if time.monotonic() - last_heartbeat >= 1:
                    client.request('session.presence', session=session, client=connection, busy=busy,
                                   voice_ready=voice_ready, user_input=False)
                    last_heartbeat = time.monotonic()
                if not busy and not exit_requested.is_set() and incoming.empty():
                    mode = 'voice' if voice_ready else 'text'
                    item = client.request('suggestions.claim', session=session, client=connection, mode=mode)
                    if item:
                        audio_ok = False
                        if not exit_requested.is_set() and incoming.empty():
                            print('Rio:', item['text'])
                            for row in item['evidence'].get('results', []):
                                print(row['title'], row['url'])
                            if mode == 'voice':
                                try:
                                    audio_ok = speak(voice,item['text'],incoming=incoming,
                                        exit_requested=exit_requested,input_gate=input_gate,
                                        presence=lambda:client.request('session.presence',session=session,
                                            client=connection,busy=True,voice_ready=False,user_input=False))
                                except Exception:
                                    pass
                                voice_ready = audio_ok
                        client.request('suggestions.delivered', session=session, id=item['id'], audio_ok=audio_ok, mode=mode)
            except (ValueError, OSError):
                print('Rio: 코어 연결이 끊겼어. 다음 접속에서 저장된 작업을 확인해 줘. 재전송하지 않을게.')
                return False
    finally:
        closed.set()
        try:
            client.request('session.detach', session=session, client=connection)
        except (ValueError, OSError):
            pass
    return True
