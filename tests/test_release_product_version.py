"""Public archive metadata tests; no real release, account, or service is touched."""
import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
from types import SimpleNamespace

import pytest


@pytest.fixture
def packager():
    if os.name == 'nt':
        pytest.skip('the existing account-separated packager is POSIX-only')
    path = Path(__file__).resolve().parents[1] / 'tools/rio-runtime/nas/rio-core-accounts.py'
    spec = importlib.util.spec_from_file_location('public_packager', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize('versioned', [False, True], ids=['legacy', 'versioned'])
def test_release_marker_uses_only_the_archived_product_label(packager, tmp_path, monkeypatch, versioned):
    commit = 'a' * 40
    sources = {'schema.sql': b'-- synthetic\n'}
    if versioned:
        sources[packager.PRODUCT_VERSION_SOURCE] = (
            Path(__file__).resolve().parents[1] / packager.PRODUCT_VERSION_SOURCE).read_bytes()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode='w') as archive:
        for name, data in sources.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            archive.addfile(member, io.BytesIO(data))

    def read_source(args):
        action = args[3]
        if action == 'rev-parse':
            return SimpleNamespace(stdout=(commit + '\n').encode())
        if action == 'ls-tree':
            return SimpleNamespace(stdout=('\n'.join(sources) + '\n').encode())
        if action == 'diff':
            return SimpleNamespace(stdout=b'')
        assert action == 'archive' and set(args[7:]) == set(sources)
        return SimpleNamespace(stdout=stream.getvalue())

    def protected_path(path):
        target = tmp_path/'releases' if Path(path).name == 'releases' else tmp_path
        target.mkdir(exist_ok=True)
        return target

    monkeypatch.setattr(packager, 'as_operator', read_source)
    monkeypatch.setattr(packager, 'root_directory', protected_path)
    monkeypatch.setattr(packager, 'root_file', lambda path, data: path.write_bytes(data))
    monkeypatch.setenv('RIO_PRODUCT_VERSION', 'v9.9')
    target = packager.source_release(commit)
    marker = json.loads((target/'RELEASE.json').read_bytes())
    assert marker == ({'commit': commit, 'files': len(sources), 'product_version': 'v0.2.1'}
                      if versioned else {'commit': commit, 'files': len(sources)})


def test_packager_rejects_computed_product_label(packager):
    with pytest.raises(ValueError, match='PRODUCT_VERSION_LITERAL_REQUIRED'):
        packager.archived_product_version(b"PRODUCT_VERSION = 'v' + '0.2'\n")


@pytest.mark.parametrize('label', ['v0.2', 'v0.2.1'])
def test_archived_literal_accepts_legacy_and_patch_versions(packager, label):
    source = f'PRODUCT_VERSION = {label!r}\n'.encode('ascii')
    assert packager.archived_product_version(source) == label


@pytest.mark.parametrize('label', ['v0.2.', 'v0.2.1.2', 'v0.2.1-preview', 'v.0.2.1', 'v0.2.1 '])
def test_archived_literal_rejects_malformed_product_versions(packager, label):
    source = f'PRODUCT_VERSION = {label!r}\n'.encode('ascii')
    with pytest.raises(ValueError, match='PRODUCT_VERSION_LITERAL_REQUIRED'):
        packager.archived_product_version(source)
