"""Cross-language WorkReceiptV1 tests. Native binary is built separately."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from pathlib import Path

import pytest

import work_memory as wm
from test_work_memory_prototype import receipt


@pytest.fixture
def native_bin(monkeypatch):
    configured = os.getenv("RIO_WORK_CONTRACT_RUST_BIN")
    default = Path(__file__).resolve().parents[1] / "rust/work-contract/target/release/rio-work-contract"
    path = Path(configured) if configured else default
    if not path.is_file() or not os.access(path, os.X_OK):
        pytest.skip("build rust/work-contract or provide RIO_WORK_CONTRACT_RUST_BIN")
    monkeypatch.setenv("RIO_WORK_CONTRACT_RUST_BIN", str(path))
    return path


def test_exact_cross_language_canonical_and_digest(monkeypatch, native_bin):
    variants = [
        receipt(), receipt(outcome="FAILED"), receipt(outcome="BLOCKED"),
        receipt(outcome="REPORTED"), receipt(seq=2**63-1,revision=0),
    ]
    for title in ["한글😀", "😀"*100, "a\n\t\r\b\f\"\\", "a\u2028b\u2029c", "e\u0301", "a\u001cb"]:
        r = receipt()
        r["title"] = title
        variants.append(r)
    r = receipt()
    r["evidence"] = [{"kind":"task_event","ref":"event:1"},{"kind":"observed","ref":"local:one"}]
    variants.append(r)
    for r in variants:
        monkeypatch.setenv("RIO_WORK_CONTRACT_MODE","python")
        reference=wm.encode_receipt(r)
        monkeypatch.setenv("RIO_WORK_CONTRACT_MODE","shadow")
        assert wm.encode_receipt(r)==reference
        monkeypatch.setenv("RIO_WORK_CONTRACT_MODE","rust")
        assert wm.encode_receipt(r)==reference


@pytest.mark.parametrize("field,value",[
    ("schema_version",2),("event_seq",True),("event_seq",0),
    ("event_seq",2**63),("task_revision",-1),("project","../x"),
    ("task_id","한글"),("outcome","UNKNOWN"),("title"," "*2),
    ("title","\u001c\u2003"),("title","😀"*101),("title","a\x00b"),
    ("changes",["x"]*13),("changes",[" "]),("verification",""),
    ("evidence",[]),("evidence",[{"kind":"task_event","ref":"event:1"}]),
    ("evidence",[{"kind":"task_event","ref":"event:1"},{"kind":"git_commit","ref":"abc"},{"kind":"test_run","ref":"test:1"}]),
    ("evidence",[{"kind":"test_run","ref":"test:1"}]),
])
def test_both_languages_reject_invalid(monkeypatch, native_bin, field,value):
    r=receipt();r[field]=value
    for mode in ("python","rust"):
        monkeypatch.setenv("RIO_WORK_CONTRACT_MODE",mode)
        with pytest.raises(ValueError, match="Rust work contract rejected input" if mode == "rust" else None):
            wm.encode_receipt(r)


def test_unexpected_fields_rejected(monkeypatch,native_bin):
    r=receipt();r["raw_output"]="SYNTHETIC"
    for mode in ("python","rust"):
        monkeypatch.setenv("RIO_WORK_CONTRACT_MODE",mode)
        with pytest.raises(ValueError, match="Rust work contract rejected input" if mode == "rust" else None):
            wm.encode_receipt(r)


def test_binary_failure_does_not_fallback_or_publish(monkeypatch,tmp_path):
    monkeypatch.setenv("RIO_WORK_CONTRACT_MODE","rust")
    monkeypatch.setenv("RIO_WORK_CONTRACT_RUST_BIN",str(tmp_path/"missing"))
    db=sqlite3.connect(":memory:")
    j=wm.WorkJournal(db)
    r=receipt()
    with db:
        j.enqueue(authorized_project="rio",task_id=r["task_id"],event_seq=1,task_revision=1)
    with pytest.raises(ValueError), db:
        j.publish(r,authorized_project="rio")
    assert j.pending(authorized_project="rio")==(("recall-fix",1,1),)
    assert not j.recall("",authorized_project="rio").records
    db.close()


def test_shadow_mismatch_fail_closed(monkeypatch):
    monkeypatch.setenv("RIO_WORK_CONTRACT_MODE","shadow")
    monkeypatch.setattr(wm,"_rust_encode",lambda r:(r,"0"*64,wm.canonical(r)))
    with pytest.raises(ValueError,match="mismatch"):wm.encode_receipt(receipt())


def test_native_process_receives_no_environment_secrets(monkeypatch,native_bin):
    monkeypatch.setenv("RIO_WORK_CONTRACT_MODE","rust")
    monkeypatch.setenv("SYNTHETIC_SECRET_ENV","not for child")
    if os.name == 'nt':
        import ctypes
        from core.execution.windows_state import system_directory, windows_directory
        system, windows = ctypes.create_unicode_buffer(32768), ctypes.create_unicode_buffer(32768)
        assert 0 < system_directory(system, len(system)) < len(system)
        assert 0 < windows_directory(windows, len(windows)) < len(windows)
        expected_env, expected_cwd = {'SystemRoot': windows.value, 'PATH': system.value}, system.value
    else:
        expected_env, expected_cwd = {"PATH":"/usr/bin:/bin","LANG":"C.UTF-8"}, "/"
    original=subprocess.run
    def inspect(*args,**kwargs):
        assert args == ([str(native_bin)],)
        assert kwargs["env"]==expected_env
        assert kwargs["cwd"]==expected_cwd
        assert kwargs.get("shell",False) is False
        assert kwargs["timeout"]==3
        if os.name == 'nt':
            with pytest.raises(PermissionError), native_bin.open('r+b'):
                pass  # non-truncating: even opening a writer is forbidden during launch
        return original(*args,**kwargs)
    monkeypatch.setattr(subprocess,"run",inspect)
    wm.encode_receipt(receipt())


@pytest.mark.skipif(os.name != 'nt', reason='Windows NTFS pin and file identity')
def test_windows_contract_rejects_missing_pin_unprotected_root_and_hardlinks(tmp_path, monkeypatch, native_bin):
    import shutil
    from core.execution.windows_state import private_root

    pin = os.environ['RIO_WORK_CONTRACT_RUST_SHA256']
    monkeypatch.setenv('RIO_WORK_CONTRACT_MODE', 'rust')
    monkeypatch.setattr(subprocess, 'run', lambda *a, **k: pytest.fail('unsafe image reached launch'))
    monkeypatch.delenv('RIO_WORK_CONTRACT_RUST_SHA256')
    with pytest.raises(ValueError, match='WINDOWS_NATIVE_PIN_REQUIRED'):
        wm.encode_receipt(receipt())
    monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_SHA256', '0' * 64)
    with pytest.raises(ValueError, match='WINDOWS_NATIVE_PIN_REQUIRED'):
        wm.encode_receipt(receipt())
    monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_SHA256', pin)

    unprotected = tmp_path / 'unprotected'
    unprotected.mkdir()
    image = unprotected / native_bin.name
    shutil.copyfile(native_bin, image)
    monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_BIN', str(image))
    with pytest.raises(ValueError, match='PRIVATE_STATE_REQUIRED'):
        wm.encode_receipt(receipt())

    with private_root(tmp_path / 'linked') as root:
        image = root / native_bin.name
        shutil.copyfile(native_bin, image)
        os.link(image, root / 'second-name.exe')
        monkeypatch.setenv('RIO_WORK_CONTRACT_RUST_BIN', str(image))
        with pytest.raises(ValueError, match='PRIVATE_STATE_REQUIRED'):
            wm.encode_receipt(receipt())


def test_rust_writes_same_receipt_and_keeps_python_replay(monkeypatch,native_bin):
    db=sqlite3.connect(":memory:")
    j=wm.WorkJournal(db)
    r=receipt()
    with db:
        j.enqueue(authorized_project="rio",task_id=r["task_id"],event_seq=1,task_revision=1)
        monkeypatch.setenv("RIO_WORK_CONTRACT_MODE","rust")
        rid=j.publish(r,authorized_project="rio")
    row=db.execute("SELECT receipt_id,receipt_json FROM work_memory_v1").fetchone()
    assert row==(wm.receipt_id(r),wm.canonical(r))
    monkeypatch.setenv("RIO_WORK_CONTRACT_MODE","python")
    with db:assert j.publish(r,authorized_project="rio")==rid
    assert not j.pending(authorized_project="rio")
    assert j.recall("",authorized_project="rio").external_projection()==()
    db.close()


def test_typed_proof_parity_and_cross_batch_conflict(monkeypatch,native_bin):
    def event(kind,seq,**payload):
        return {"kind":kind,"seq":seq,"payload":json.dumps(payload)}
    rows={"events":[
        event("TASK_FINISHED",1,task_revision=3,receipt="test_run:fake",status="PASSED",passed=1,failed=0),
        event("TEST_RUN",2,task_revision=2,receipt="test_run:old",status="PASSED",passed=1,failed=0),
        event("TEST_RUN",3,task_revision=3,receipt="test_run:real",status="PASSED",passed=1,failed=0),
        *[event("WORK_REVIEW",n+10,task_revision=3,receipt=f"review:R{n}",status="PASSED") for n in range(128)],
        event("TEST_RUN",999,task_revision=3,receipt="test_run:real",status="FAILED",passed=1,failed=1),
        event("TEST_RUN",1000,task_revision=3,receipt="test_run:invalid",status="PASSED",passed=1,failed=1),
    ]}
    monkeypatch.setenv("RIO_WORK_CONTRACT_MODE","python")
    reference=wm._structured_refs(rows,3)
    assert len(reference)==129 and reference[0]==({"kind":"test_run","ref":"real"},"FAILED")
    for mode in ("shadow","rust"):
        monkeypatch.setenv("RIO_WORK_CONTRACT_MODE",mode)
        assert wm._structured_refs(rows,3)==reference
    assert all(ref["ref"] not in {"fake","old","invalid"} for ref,_ in reference)
