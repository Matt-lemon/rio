#!/usr/bin/python3 -I
"""Disposable GTK demo. No production client, peer socket, registry or device adapter."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest.mock import patch

sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
from core.execution.bridge import Bridge
from core.execution.catalog import Catalog
from core.execution.store import Store
from core.execution.themis_desktop import Desktop
from core.execution.types import ToolResult, spec


class Simulation:
    def __init__(self):
        self.sent = []

    def call_tracked(self, tool, args, key, browser, progress):
        progress.attempted('SIMULATION_ONLY')
        self.sent.append(key)
        return ToolResult('SUCCEEDED', '모의 실행 완료', request_id=key)

    def status(self, name, args, key):
        return ToolResult('UNKNOWN', '모의 결과 미확정', request_id=key)


@contextmanager
def fixture():
    with tempfile.TemporaryDirectory(prefix='themis-preview-') as folder:
        root = Path(folder)
        target = root/'mock.json'
        target.write_text(json.dumps(dict(schema_version=1, enabled=True, device_id='0'*32,
            label='컴퓨터', component='main', confirmed_pc_virtual_switch=True, pc_host='192.0.2.1')))
        target.chmod(0o600)
        with patch.dict(os.environ, HOME=folder, RIO_PC_TARGET_FILE=str(target), RIO_PC_TRANSPORT='pat'):
            store = Store(root/'state')
            adapter = Simulation()
            catalog = Catalog(provider=lambda: {'delete.sample':spec('delete.sample','모의 삭제','control')})
            bridge = Bridge(store, catalog=catalog, adapters=adapter, require_approval=True)
            class Local:
                def request(self, op, **args):
                    # Only this disposable in-process mock. No connection to a running Bridge.
                    with bridge.lock, patch('core.execution.themis_desktop.check_desktop'):
                        return bridge.approval_dispatch(dict(op=op, **args), os.getuid(), desktop_pid=os.getpid())
            try:
                bridge.approval_dispatch(dict(op='direct_wake', session='a'*32, request_id='demo_direct',
                    original_request='메인 PC 켜줘'), os.getuid(), interactive=True)
                for name, key, text in [('pc.wake','demo_other','메인 PC 켜줘'),
                                        ('delete.sample','demo_delete','연습 파일 영구 삭제')]:
                    bridge.dispatch(dict(op='call', session='b'*32, request_id=key, name=name, args={},
                        revision=catalog.describe(name)['revision'], original_request=text))
                yield Desktop(Local(), bridge.themis.source), adapter
            finally:
                store.close()


if __name__=='__main__':
    from core.execution.themis_gtk import run
    with fixture() as (desktop, _):
        run(desktop, preview=True)
