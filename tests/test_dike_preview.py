"""Exercise the public demo without GTK, user credentials or a running Bridge."""
from pathlib import Path
import runpy
import socket
import subprocess
import sys

import pytest


def test_disposable_inbox_is_offline_and_rules_stay_in_the_demo(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("The offline demo attempted an external connection or process")

    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(sys, "dont_write_bytecode", True)
    entry = Path(__file__).resolve().parents[1] / "tools/rio-runtime/nas/themis-preview.py"
    fixture = runpy.run_path(str(entry))["fixture"]
    with fixture() as (desktop, adapter):
        items = {item["request_id"]: item for item in desktop.poll()["pending"]}
        assert set(items) == {"demo_direct", "demo_other", "demo_delete"}
        assert not adapter.sent and not desktop.poll()["rules"]
        desktop.decide(items["demo_direct"], False, remember=True)
        assert desktop.poll()["rules"][0]["decision"] == "deny"
        with pytest.raises(ValueError, match="APPROVAL_RULE_NOT_ALLOWED"):
            desktop.decide(items["demo_other"], True, remember=True)
        assert not adapter.sent
        desktop.decide(items["demo_other"], True)
        assert desktop.decide(items["demo_delete"], True)["reconfirm"]
        assert adapter.sent == ["demo_other"]
    with fixture() as (desktop, adapter):
        assert not adapter.sent and not desktop.poll()["rules"]
        assert len(desktop.poll()["pending"]) == 3
