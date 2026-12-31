"""Synthetic regressions for the v0.2.1 maintenance release."""
from datetime import datetime
from unittest.mock import patch

import httpx
import pytest

from core.memory.nas_client import NasMemoryClient
from core.memory.session import SessionStore
from rio_memory_context import build_memory_block


def test_memory_search_ignores_invalid_scores_and_empty_content(monkeypatch):
    monkeypatch.setenv('RIO_MEMORY_SHADOW', '0')
    rows = [
        {'content': 'valid fact', '_score': '0.90'},
        {'content': 'minimum score', 'score': 0.6},
        {'content': 'low score', 'score': 0.59},
        {'content': 'non-finite', 'score': 'nan'},
        {'content': 'non-finite', 'score': 'inf'},
        {'content': 'non-finite', 'score': '-inf'},
        {'content': 'invalid', 'score': True},
        {'content': ' ', 'score': 0.9},
        {'content': None, 'score': 0.9},
        {'score': 0.9},
    ]
    original = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: original(
        **kwargs, transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json={'results': rows}))))
    client = NasMemoryClient()
    result = client.search('synthetic question', min_score=0.6)
    assert [(row['content'], row['score']) for row in result] == [
        ('valid fact', 0.9), ('minimum score', 0.6)]


@pytest.mark.parametrize('rows', [
    [], [{'content': '    ', 'score': .9}], [{'score': .9}],
    [{'content': None, 'score': .9}], [None],
])
def test_memory_block_reports_no_usable_content(rows):
    block = build_memory_block(rows)
    assert 'memory_context_available=false' in block
    assert '검색된 관련 기억 없음.' in block


def test_memory_block_mixed_rows_uses_only_valid_content():
    block = build_memory_block([{'content': None}, {'content': ' good fact ', 'score': .8}, {}])
    assert 'memory_context_available=true' in block
    assert '- good fact (score=0.800)' in block
    assert '\n- None' not in block


def test_two_archives_in_same_second_keep_both_sessions(tmp_path):
    store = SessionStore(tmp_path / 'session.json')
    with patch('core.memory.session.datetime') as clock:
        clock.now.return_value = datetime(2026, 12, 31, 9, 0, 0)
        store.save([{'role': 'user', 'content': 'first'}])
        first = store.new_session()
        store.save([{'role': 'user', 'content': 'second'}])
        second = store.new_session()
    assert first != second
    assert 'first' in first.read_text(encoding='utf-8')
    assert 'second' in second.read_text(encoding='utf-8')
    assert store.load() == []


def test_libedit_before_backend_attribute_uses_literal_reader(monkeypatch):
    import sys
    from types import SimpleNamespace
    from unittest.mock import Mock
    from core import terminal_input

    old_libedit = SimpleNamespace(
        __doc__='Importing this module enables command line editing using libedit readline.',
        parse_and_bind=Mock(side_effect=AssertionError('not GNU readline')),
    )
    monkeypatch.setitem(sys.modules, 'readline', old_libedit)
    monkeypatch.setattr(terminal_input, '_readline_configured', False)
    monkeypatch.setattr(terminal_input, '_raw_terminal_input', False)
    monkeypatch.setattr(terminal_input.sys, 'stdin', SimpleNamespace(isatty=lambda: True))
    monkeypatch.setattr(terminal_input.sys, 'stdout', SimpleNamespace(isatty=lambda: True))
    assert terminal_input._configure_line_editing() is True
    old_libedit.parse_and_bind.assert_not_called()


def test_literal_reader_restores_terminal_after_incomplete_paste(monkeypatch, capsys):
    from core import terminal_input

    monkeypatch.setattr(terminal_input, '_configure_line_editing', lambda: True)
    values = iter(['\x1b[200~first'])

    def reader(prompt):
        try:
            return next(values)
        except StopIteration:
            raise EOFError

    monkeypatch.setattr(terminal_input, '_read_raw_line', reader)
    with pytest.raises(EOFError):
        terminal_input.read_user_input()
    assert capsys.readouterr().out == '\x1b[?2004h\x1b[?2004l'


def test_failed_archive_does_not_clear_source(tmp_path):
    store = SessionStore(tmp_path / 'session.json')
    messages = [{'role': 'user', 'content': 'preserve'}]
    store.save(messages)
    with patch('core.memory.session.json.dump', side_effect=OSError('synthetic failure')):
        with pytest.raises(OSError):
            store.new_session()
    assert store.load() == messages
    assert not list((tmp_path / 'archive').glob('*.json'))
