"""Typed provenance regressions; no model or real task/tool execution."""
import json

import pytest

from core.execution.engine import Task
from core.execution.store import Store
from work_memory import (
    WorkJournal, backfill, build_candidate, process_pending, verify_evidence,
)

SESSION = "1" * 32


@pytest.fixture
def completed(tmp_path):
    root = tmp_path / "state"
    root.mkdir(mode=0o700)
    store = Store(root, project="rio")
    task = Task(store)
    row = task.submit(SESSION, "합성 테스트 결과 검수해줘")
    claimed = store.claim_task(row["id"])
    task.finish(claimed, "COMPLETED",
                "test_run:fake-fixture observed:deploy-fake " + "a" * 40)
    outbox = store.rows("SELECT * FROM work_memory_outbox_v1")[0]
    yield store, row["id"], outbox["event_seq"], outbox["task_revision"]
    store.close()


def append_test_event(store, task_id, revision, status, passed, failed):
    with store.transaction() as db:
        db.execute(
            "INSERT INTO events(task_id,session_id,kind,payload,created) VALUES(?,?,?,?,?)",
            (task_id, SESSION, "TEST_RUN", json.dumps({
                "receipt": "test_run:typed-1", "task_revision": revision,
                "status": status, "passed": passed, "failed": failed
            }), 0),
        )


def candidate(ctx):
    store, task_id, seq, revision = ctx
    return build_candidate(store, project="rio", task_id=task_id,
                           event_seq=seq, task_revision=revision)


def test_raw_model_claim_cannot_become_verified_or_deployed(completed):
    store, task_id, _, _ = completed
    assert not store.calls(task_id)
    assert process_pending(store, project="rio")["processed"] == 1
    local = WorkJournal(store.db).recall("", authorized_project="rio")
    assert local.records[0]["outcome"] == "REPORTED"
    assert [e["kind"] for e in local.records[0]["evidence"]] == ["task_event"]
    assert "적용: 미확인" in local.render()
    with pytest.raises(ValueError):
        verify_evidence(store, project="rio", task_id=task_id,
                        evidence=[{"kind":"test_run","ref":"fake-fixture"}])


def test_real_typed_success_and_failed_test_have_distinct_status(completed):
    store, task_id, _, revision = completed
    append_test_event(store, task_id, revision, "PASSED", 3, 0)
    assert candidate(completed)["outcome"] == "VERIFIED"
    append_test_event(store, task_id, revision, "FAILED", 1, 2)
    # Same receipt ID is a conflicting re-use, never silently ignore failure.
    # Subsequent validation must not trust contradictory status for a ref.
    assert candidate(completed)["outcome"] != "VERIFIED"


def test_failed_typed_test_does_not_report_success(completed):
    store, task_id, _, revision = completed
    append_test_event(store, task_id, revision, "FAILED", 1, 2)
    assert candidate(completed)["outcome"] == "FAILED"


def test_wrong_revision_and_inconsistent_counts_are_not_evidence(completed):
    store, task_id, _, revision = completed
    append_test_event(store, task_id, revision+1, "PASSED", 3, 0)
    append_test_event(store, task_id, revision, "PASSED", 3, 1)
    assert candidate(completed)["outcome"] == "REPORTED"


def test_unbound_legacy_task_is_not_claimed_by_other_project(completed):
    store, task_id, seq, revision = completed
    with store.transaction() as db:
        db.execute("UPDATE tasks SET project='' WHERE id=?", (task_id,))
    assert backfill(store, project="other")["backfilled"] == 0
    with pytest.raises(ValueError):
        build_candidate(store, project="other", task_id=task_id,
                        event_seq=seq, task_revision=revision)
