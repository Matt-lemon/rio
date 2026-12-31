import json
import queue
import threading
from unittest.mock import Mock

import pytest

from core.execution import console


@pytest.mark.parametrize('reply,busy,message',[
    ({'ready':True},True,'상태는 아직 확인하지 못했어'),
    ({},True,'상태는 아직 확인하지 못했어'),
    ({'state':'future-state'},True,'상태는 아직 확인하지 못했어'),
    ({'state':'QUEUED'},True,'수정 요청을 저장했어'),
    ({'state':'RUNNING'},True,'수정 요청을 저장했어'),
    ({'state':'CANCELLED','answer':'미승인 작업을 취소했어.'},False,'미승인 작업을 취소했어.'),
    ({'state':'UNKNOWN','answer':'철회 여부를 확인하지 못했어.'},False,'철회 여부를 확인하지 못했어.'),
], ids=['ready','no-state','unknown-state','queued','running','cancelled','uncertain'])
def test_steer_reply_without_state_keeps_active_task_and_does_not_resend(tmp_path,monkeypatch,capsys,reply,busy,message):
    path=tmp_path/'session.json'
    monkeypatch.setattr(console,'saved_session',lambda:(None,path))
    calls=[]

    class Client:
        def request(self,op,**args):
            calls.append((op,args))
            if op=='session.open':return {'session':'a'*32,'cursor':0,'pending':[]}
            if op=='task.submit':return {'id':'fixture-task'}
            if op=='task.steer':return reply
            if op=='task.events':return []
            if op=='suggestions.claim':return None
            return {'ready':True}

    raw='  Python 합계 프로그램을 구현하라.\r\n\t완료 조건: `total`의 값 확인.  '
    inputs=iter(['시작',raw,'/status','/exit'])
    assert console.run(Mock(),client=Client(),read_input=lambda:next(inputs))
    assert [a['request'] for op,a in calls if op=='task.submit']==['시작']
    assert [(a['id'],a['request']) for op,a in calls if op=='task.steer']==[('fixture-task',raw)]
    assert [a['busy'] for op,a in calls if op=='session.presence' and a['user_input']]==[True,busy,busy]
    assert any(op=='health' for op,_ in calls)
    output=capsys.readouterr().out
    assert message in output
    if message.startswith('상태는'):
        assert '수정 요청을 저장했어' not in output and '취소했어' not in output


def test_reconnect_shows_offline_completion_once_as_text_and_saves_cursor(tmp_path, monkeypatch, capsys):
    session = 'a'*32
    path = tmp_path/'session.json'
    path.write_text(json.dumps({'session': session, 'cursor': 5}))
    path.chmod(0o600)
    monkeypatch.setattr(console, 'saved_session', lambda: (session, path))
    observed = []
    class Client:
        def request(self, op, **args):
            observed.append((op, args))
            if op == 'session.open':
                return {'session': session, 'cursor': 9, 'pending': []}
            if op == 'task.events':
                assert args['after'] == 5
                return [{'seq': 9, 'task_id': 'completed-while-away', 'kind': 'TASK_FINISHED',
                         'payload': {'state': 'COMPLETED', 'message': '접속을 끊은 동안 완료된 결과'}}]
            if op == 'suggestions.claim':
                return None
            return {'ready': True}
    voice = Mock()
    commands = iter(['/status', '/exit'])
    assert console.run(voice, client=Client(), read_input=lambda: next(commands))
    output = capsys.readouterr().out
    assert '리오 v0.2.1 실행 코어에 연결했어.' in output
    assert '접속을 끊은 동안 완료된 결과' in output
    assert json.loads(path.read_text())['cursor'] == 9
    voice.feed.assert_not_called()
    assert not any(op == 'task.submit' for op, _ in observed)


def test_cursor_file_is_private_and_written_atomically(tmp_path):
    path = tmp_path/'session.json'
    console.save_session(path, 'a'*32, 100)
    assert json.loads(path.read_text()) == {'session': 'a'*32, 'cursor': 100}
    assert path.stat().st_mode & 0o077 == 0
    assert not list(tmp_path.glob('.rio-session-*'))


def test_exit_received_while_speaking_cannot_start_a_suggestion(tmp_path,monkeypatch):
    session='c'*32;path=tmp_path/'session.json'
    monkeypatch.setattr(console,'saved_session',lambda:(None,path))
    exit_queued=threading.Event();speaking=threading.Event();observed=[]
    base_queue=queue.Queue
    class InputQueue(base_queue):
        def put(self,item,*args,**kwargs):
            super().put(item,*args,**kwargs)
            if item=='/exit':exit_queued.set()
    monkeypatch.setattr(console.queue,'Queue',InputQueue)
    class Client:
        submitted=False
        def request(self,op,**args):
            observed.append((op,args))
            if op=='session.open':return {'session':session,'cursor':0,'pending':[]}
            if op=='task.submit':self.submitted=True;return {'id':'test_task'}
            if op=='task.events':
                return [{'seq':1,'task_id':'test_task','kind':'TASK_FINISHED','payload':{'state':'COMPLETED','message':'요청한 응답'}}] if self.submitted and args['after']==0 else []
            if op=='suggestions.claim':return {'id':'test_suggestion','text':'먼저 하는 제안','evidence':{}}
            return {}
    first=[True]
    def read():
        if first[0]:first[0]=False;return '짧게 대답해줘'
        assert speaking.wait(3);return '/exit'
    voice=Mock(audio_succeeded=True)
    def wait():speaking.set();assert exit_queued.wait(3)
    voice.wait.side_effect=wait
    assert console.run(voice,client=Client(),read_input=read)
    voice.feed.assert_called_once_with('요청한 응답')
    assert not any(op=='suggestions.claim' for op,_ in observed)
    assert observed[-1][0]=='session.detach'


def test_speaker_renews_busy_presence_until_audio_completes():
    pulses=[];renewed=threading.Event();voice=Mock(audio_succeeded=True)
    def presence():
        pulses.append(True)
        if len(pulses)>1:renewed.set()
    voice.wait.side_effect=lambda:renewed.wait(3)
    assert console.speak(voice,'모의 음성',presence=presence,incoming=queue.Queue(),
                         exit_requested=threading.Event(),input_gate=threading.RLock(),interval=.01)
    assert len(pulses)>=2
    count=len(pulses)
    assert not threading.Event().wait(.03)
    assert len(pulses)==count


def test_pending_correction_and_closed_session_skip_new_speech():
    incoming=queue.Queue();incoming.put('수정할게');voice=Mock(audio_succeeded=True)
    exit_requested=threading.Event()
    assert not console.speak(voice,'뒤늦은 제안',presence=lambda:None,incoming=incoming,
                             exit_requested=exit_requested,input_gate=threading.RLock())
    incoming.get();exit_requested.set()
    assert not console.speak(voice,'종료 뒤 제안',presence=lambda:None,incoming=incoming,
                             exit_requested=exit_requested,input_gate=threading.RLock())
    voice.feed.assert_not_called()


def test_saved_session_project_mismatch_reconnects_once_to_clean_project_session(tmp_path, monkeypatch, capsys):
    old = 'a'*32
    new = 'b'*32
    path = tmp_path/'session.json'
    path.write_text(json.dumps({'session': old, 'cursor': 7}))
    path.chmod(0o600)
    monkeypatch.setattr(console, 'saved_session', lambda: (old, path))
    opened = []
    class Client:
        def request(self, op, **args):
            opened.append((op, args))
            if op == 'session.open':
                if args['session'] == old:
                    raise ValueError('SESSION_PROJECT_MISMATCH')
                assert args['session'] is None
                return {'session': new, 'cursor': 0, 'pending': []}
            if op == 'session.detach':
                return {'detached': True}
            if op == 'task.events':
                return []
            if op == 'session.presence':
                return {'present': True}
            if op == 'suggestions.claim':
                return None
            raise AssertionError((op, args))
    commands = iter(['/exit'])
    assert console.run(Mock(), client=Client(), read_input=lambda: next(commands))
    assert [args for op, args in opened if op == 'session.open'] == [
        {'session': old}, {'session': None},
    ]
    assert json.loads(path.read_text()) == {'session': new, 'cursor': 0}
    output = capsys.readouterr().out
    assert old not in output and new not in output


def test_mismatch_fallback_failure_preserves_saved_state_and_does_not_retry(tmp_path, monkeypatch):
    old = 'a'*32
    path = tmp_path/'session.json'
    saved = {'session': old, 'cursor': 11}
    path.write_text(json.dumps(saved))
    path.chmod(0o600)
    monkeypatch.setattr(console, 'saved_session', lambda: (old, path))
    calls = []
    class Client:
        def request(self, op, **args):
            calls.append((op, args))
            if op == 'session.open' and args['session'] == old:
                raise ValueError('SESSION_PROJECT_MISMATCH')
            if op == 'session.open':
                raise ValueError('CORE_UNAVAILABLE')
            raise AssertionError((op, args))
    with pytest.raises(ValueError) as caught:
        console.run(Mock(), client=Client(), read_input=lambda: '/exit')
    assert str(caught.value) == 'CORE_UNAVAILABLE'
    assert calls == [
        ('session.open', {'session': old}),
        ('session.open', {'session': None}),
    ]
    assert json.loads(path.read_text()) == saved


@pytest.mark.parametrize('error', [
    ValueError('SESSION_PROJECT_MISMATCH '),
    ValueError('SESSION_PROJECT_MISMATCH_2'),
    ValueError('OTHER_SESSION_PROJECT_MISMATCH'),
    OSError('SESSION_PROJECT_MISMATCH'),
])
def test_saved_session_other_errors_and_similar_codes_are_not_fallback(tmp_path, monkeypatch, error):
    old = 'a'*32
    path = tmp_path/'session.json'
    saved = {'session': old, 'cursor': 3}
    path.write_text(json.dumps(saved))
    path.chmod(0o600)
    monkeypatch.setattr(console, 'saved_session', lambda: (old, path))
    calls = []
    class Client:
        def request(self, op, **args):
            calls.append((op, args))
            raise error
    with pytest.raises(type(error)) as caught:
        console.run(Mock(), client=Client(), read_input=lambda: '/exit')
    assert caught.value is error
    assert calls == [('session.open', {'session': old})]
    assert json.loads(path.read_text()) == saved


def test_explicit_session_mismatch_stays_failure_without_fallback(tmp_path, monkeypatch):
    explicit = 'c'*32
    path = tmp_path/'session.json'
    monkeypatch.setattr(console, 'saved_session', lambda: (None, path))
    calls = []
    class Client:
        def request(self, op, **args):
            calls.append((op, args))
            raise ValueError('SESSION_PROJECT_MISMATCH')
    with pytest.raises(ValueError) as caught:
        console.run(Mock(), client=Client(), read_input=lambda: '/exit', session=explicit)
    assert str(caught.value) == 'SESSION_PROJECT_MISMATCH'
    assert calls == [('session.open', {'session': explicit})]
    assert not path.exists()


def test_mismatch_fallback_leaves_original_session_and_tasks_intact(tmp_path, monkeypatch):
    from core.execution.store import Store
    root = tmp_path/'state'
    root.mkdir(mode=0o700)
    old = 'a'*32
    new = 'b'*32
    old_store = Store(root, project='old')
    old_store.session(old)
    old_store.append_turn(old, 'user', '이전 대화')
    old_store.create_task(old, '이전 작업')
    old_store.close()
    store = Store(root, project='rio')
    path = tmp_path/'session.json'
    path.write_text(json.dumps({'session': old, 'cursor': 4}))
    path.chmod(0o600)
    monkeypatch.setattr(console, 'saved_session', lambda: (old, path))
    class Client:
        def request(self, op, **args):
            if op == 'session.open':
                ident = args['session']
                if ident is None:
                    ident = new
                    store.session(ident)
                else:
                    store.session(ident)
                return {'session': ident, 'cursor': 0, 'pending': []}
            if op == 'session.detach':
                return {'detached': True}
            if op == 'task.events':
                return []
            if op == 'session.presence':
                return {'present': True}
            if op == 'suggestions.claim':
                return None
            raise AssertionError((op, args))
    try:
        commands = iter(['/exit'])
        assert console.run(Mock(), client=Client(), read_input=lambda: next(commands))
        assert json.loads(path.read_text()) == {'session': new, 'cursor': 0}
        old_row = store.row('SELECT messages,project FROM sessions WHERE id=?', (old,))
        assert old_row['project'] == 'old'
        assert json.loads(old_row['messages'])[0]['content'] == '이전 대화'
        assert store.row('SELECT request FROM tasks WHERE session_id=?', (old,)) == {'request': '이전 작업'}
        assert store.row('SELECT messages,project FROM sessions WHERE id=?', (new,)) == {'messages': '[]', 'project': 'rio'}
    finally:
        store.close()


def test_concurrent_mismatch_recovery_reuses_one_new_session_and_backs_up_pointer(tmp_path, monkeypatch):
    old = 'a' * 32
    new = 'b' * 32
    path = tmp_path / 'session.json'
    path.write_text(json.dumps({'session': old, 'cursor': 7}))
    path.chmod(0o600)
    monkeypatch.setattr(console, 'saved_session', lambda: (old, path))
    created = []
    barrier = threading.Barrier(2)
    lock = threading.Lock()

    class Client:
        def request(self, op, **args):
            if op == 'session.open':
                ident = args['session']
                if ident == old:
                    raise ValueError('SESSION_PROJECT_MISMATCH')
                if ident is None:
                    with lock:
                        created.append(new)
                    return {'session': new, 'cursor': 0, 'pending': []}
                assert ident == new
                return {'session': new, 'cursor': 0, 'pending': []}
            if op == 'session.detach':
                return {'detached': True}
            if op == 'task.events':
                return []
            if op == 'session.presence':
                return {'present': True}
            if op == 'suggestions.claim':
                return None
            raise AssertionError((op, args))

    results = []
    def worker():
        barrier.wait(3)
        commands = iter(['/exit'])
        results.append(console.run(Mock(), client=Client(), read_input=lambda: next(commands)))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert all(not thread.is_alive() for thread in threads)
    assert created == [new]
    assert results == [True, True]
    assert json.loads(path.read_text()) == {'session': new, 'cursor': 0}
    backup = path.with_name(path.name + '.bak')
    assert backup.exists()
    assert json.loads(backup.read_text()) == {'session': old, 'cursor': 7}
    assert backup.stat().st_mode & 0o777 == 0o600
