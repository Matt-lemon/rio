from pathlib import Path
import shutil
import subprocess
import sys
from unittest.mock import Mock

import pytest


@pytest.fixture
def version_only_source(tmp_path):
    root = Path(__file__).resolve().parents[1]
    source = tmp_path / 'source'
    (source / 'core').mkdir(parents=True)
    for path in ('main.py', 'core/product_version.py'):
        shutil.copyfile(root / path, source / path)
    # No app modules or site packages are needed. An attempted app import fails
    # before any chat, model, device or other runtime path could be entered.
    (source / 'httpx.py').write_text("raise RuntimeError('fixture: runtime import reached')\n", encoding='ascii')
    return source


@pytest.mark.parametrize('invalid_source', ['environment', 'dotenv'])
def test_standalone_version_ignores_broken_settings(version_only_source, monkeypatch, invalid_source):
    if invalid_source == 'environment':
        monkeypatch.setenv('LLM_TIMEOUT', 'synthetic-invalid')
    else:
        monkeypatch.delenv('LLM_TIMEOUT', raising=False)
        (version_only_source / '.env').write_text('LLM_TIMEOUT=synthetic-invalid\n', encoding='ascii')

    result = subprocess.run([sys.executable, '-B', '-E', '-S', 'main.py', '--version'],
                            cwd=version_only_source, capture_output=True, text=True, timeout=10)
    assert (result.returncode, result.stdout, result.stderr) == (0, 'Rio v0.2.1\n', '')


@pytest.mark.parametrize('mode', ['normal', 'combined', 'import'])
def test_version_shortcut_does_not_intercept_other_invocations(version_only_source, mode):
    if mode == 'import':
        args = ['-c', 'import sys; module = sys.argv[1]; sys.argv[1:] = ["--version"]; __import__(module)',
                'main']
    else:
        args = ['main.py', '--version', '--text-only'] if mode == 'combined' else ['main.py', '--text-only']
    result = subprocess.run([sys.executable, '-B', '-E', '-S', *args], cwd=version_only_source,
                            capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert result.stdout == ''
    assert 'RuntimeError: fixture: runtime import reached' in result.stderr


def test_standalone_core_product_query_exits_without_serving_or_opening_state(monkeypatch, capsys):
    from core.execution import service

    for name in ('serve', 'serve_stdio', 'Store'):
        monkeypatch.setattr(service, name, Mock(side_effect=AssertionError(f'{name} called')))
    with pytest.raises(SystemExit) as exit_info:
        service.main(['--stdio', '--version'])
    assert exit_info.value.code == 0
    assert capsys.readouterr().out == 'Rio v0.2.1\n'
