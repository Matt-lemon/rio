"""Synthetic HTTP fixtures for the public work-memory integration tests."""
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

import pytest

import rio_core
import rio_model_routing as routing
from core.execution.engine import Task
from core.execution.store import Store


SESSION = 'a' * 32


@pytest.fixture(autouse=True)
def clean_router_state():
    routing.reset_routing_state()
    yield
    routing.reset_routing_state()


@pytest.fixture
def identity(monkeypatch):
    monkeypatch.setattr(rio_core, 'load_identity', lambda: {})


@pytest.fixture
def store(tmp_path, clean_router_state):
    state = Store(tmp_path / 'core', project='rio')
    yield state
    state.close()


@contextmanager
def json_server(responder):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            return None

        def do_POST(self):
            raw = self.rfile.read(int(self.headers['Content-Length'])).decode('utf-8')
            self.server.requests.append({'raw': raw, 'body': json.loads(raw)})
            kind, value = responder(self.server.requests[-1]['body'], len(self.server.requests) - 1)
            if kind == 'status':
                status, text = value
                content = text.encode('utf-8')
                media = 'text/plain'
            elif kind == 'stream':
                status, content, media = 200, value.encode('utf-8'), 'text/event-stream'
            else:
                status, content, media = 200, json.dumps(value).encode('utf-8'), 'application/json'
            self.send_response(status)
            self.send_header('Content-Type', media)
            self.send_header('Content-Length', str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        server.requests = []
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server, f'http://127.0.0.1:{server.server_address[1]}'
        finally:
            server.shutdown()
            thread.join(timeout=3)


def chat_responder(text):
    def response(body, _index):
        # The PC and configured routes share the selector prompt, but neither
        # guarantees a response_format field. Only this lane returns a plan.
        messages = body['messages']
        selector = (not body.get('stream') and messages and messages[0]['role'] == 'system'
                    and messages[0]['content'].startswith('너는 Rio의 도구 선택기다.'))
        content = json.dumps({'kind': 'chat'}) if selector else text
        choice = {'finish_reason': 'stop'}
        if body.get('stream'):
            choice['delta'] = {'content': content}
        else:
            choice['message'] = {'content': content}
        payload = {'model': body['model'], 'choices': [choice]}
        if body.get('stream'):
            return 'stream', f'data: {json.dumps(payload)}\n\ndata: [DONE]\n\n'
        return 'json', payload
    return response


def memory_responder(rows):
    return lambda _body, _index: ('json', {'results': rows})


def configure_routing(monkeypatch, _tmp_path, primary, local):
    monkeypatch.setenv('RIO_MODEL_ROUTING', 'configured')
    monkeypatch.setattr(routing, '_configured_primary_provider', lambda: routing.Provider(
        'primary', primary + '/v1', 'synthetic-primary', 'fixture', 3, False))
    monkeypatch.setattr(routing, '_nas_local_provider', lambda: routing.Provider(
        'local', local + '/v1', 'synthetic-local', 'fixture', 3, False))


@contextmanager
def gate_service(monkeypatch):
    import main
    with monkeypatch.context() as patch:
        patch.setattr(main, 'RIO_GATE_ENABLED', True)
        patch.setattr(main, 'call_rio_gate', lambda *args, **kwargs: {'action': 'allow'})
        yield


def make_core_task(store):
    from core.execution.catalog import Catalog
    return Task(store, catalog=Catalog(provider=lambda: {})), {}


def run_request(task, text):
    row = task.submit(SESSION, text)
    task.run(row['id'])
    return task.status(SESSION, row['id'])
