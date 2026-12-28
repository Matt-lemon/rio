"""Dialogue-first Core behavior with an injected model and no external tools."""
from unittest.mock import Mock

from core.execution.catalog import Catalog
from core.execution.engine import Task
from core.execution.store import Store
from core.execution.types import TEXT, spec


SESSION = 'a' * 32


def test_one_dialogue_reply_without_an_adapter_call(tmp_path, monkeypatch):
    monkeypatch.setenv('RIO_MODEL_ROUTING', 'off')
    model = Mock(return_value={'version': 1, 'kind': 'reply', 'message': '안녕하세요.'})
    adapters = Mock()
    with_store = Store(tmp_path / 'state', project='synthetic')
    try:
        task = Task(with_store, Catalog(provider=lambda: {}), adapters,
                    dialogue=model, responder=Mock(side_effect=AssertionError('second responder')))
        row = task.submit(SESSION, '안녕')
        task.run(row['id'])
        assert task.status(SESSION, row['id'])['answer'] == '안녕하세요.'
        model.assert_called_once()
        assert with_store.calls(row['id']) == []
        assert not adapters.method_calls
    finally:
        with_store.close()


def test_vague_opening_cannot_authorize_a_read_proposal(tmp_path, monkeypatch):
    monkeypatch.setenv('RIO_MODEL_ROUTING', 'off')
    tool = spec('web.search', 'Preview search', 'read', query=TEXT)
    model = Mock(return_value={'version': 1, 'kind': 'tool_proposal',
                              'name': 'web.search', 'arguments': {'query': 'synthetic'}})
    adapters = Mock()
    state = Store(tmp_path / 'state', project='synthetic')
    try:
        task = Task(state, Catalog(provider=lambda: {tool['name']: tool}), adapters, dialogue=model)
        row = task.submit(SESSION, '부탁이 있어')
        task.run(row['id'])
        assert task.status(SESSION, row['id'])['state'] == 'WAITING_INPUT'
        model.assert_called_once()
        assert state.calls(row['id']) == []
        assert not adapters.method_calls
    finally:
        state.close()
