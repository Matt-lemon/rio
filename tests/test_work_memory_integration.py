"""Integration tests for the local-only Work Journal in Core."""
from __future__ import annotations

import json

import pytest

import work_memory
from core.execution.engine import Task
from core.execution.service import Application
from core.execution.store import Store
from work_preview_fixtures import (
    SESSION, chat_responder, clean_router_state, configure_routing, gate_service, identity,
    json_server, make_core_task, memory_responder, run_request, store,
)


def _complete_work_task(monkeypatch, tmp_path, store, identity, request="회상 경계 수정해줘"):
    monkeypatch.setenv("RIO_MEMORY_ENABLED", "1")
    monkeypatch.setenv("RIO_MEMORY_LOCAL_ONLY", "1")
    with json_server(memory_responder([])) as (memory, memory_url), \
            json_server(chat_responder("수정 완료")) as (primary, primary_url), \
            json_server(chat_responder("local answer")) as (local, local_url):
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        configure_routing(monkeypatch, tmp_path, primary_url, local_url)
        with gate_service(monkeypatch):
            task, counts = make_core_task(store)
            status = run_request(task, request)
            assert status["state"] == "COMPLETED"
            return task, counts, (memory, primary, local)


def test_finish_enqueues_and_worker_publishes_local_receipt(
    monkeypatch, tmp_path, store, identity,
):
    monkeypatch.setenv("RIO_MEMORY_ENABLED", "1")
    monkeypatch.setenv("RIO_MEMORY_LOCAL_ONLY", "1")
    with json_server(memory_responder([])) as (memory, memory_url), \
            json_server(chat_responder("수정 완료")) as (primary, primary_url), \
            json_server(chat_responder("local answer")) as (local, local_url):
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        configure_routing(monkeypatch, tmp_path, primary_url, local_url)
        with gate_service(monkeypatch):
            task, counts = make_core_task(store)
            status = run_request(task, "회상 경계 수정해줘")
            assert status["state"] == "COMPLETED"
            outbox = store.rows("SELECT * FROM work_memory_outbox_v1")
            assert len(outbox) == 1 and outbox[0]["state"] == "PENDING"
            assert outbox[0]["project"] == "rio" and outbox[0]["task_revision"] == 0

            result = work_memory.process_pending(store, project="rio")
            assert result["processed"] == 1 and result["remaining"] == 0
            journal = work_memory.WorkJournal(store.db)
            recall = journal.recall("회상", authorized_project="rio")
            assert len(recall.records) == 1
            receipt = recall.records[0]
            assert receipt["outcome"] == "REPORTED"
            assert receipt["evidence"][0]["kind"] == "task_event"

            before = (len(primary.requests), len(local.requests), len(memory.requests),
                      dict(counts))
            status = run_request(task, "/work recall 회상")
            assert status["state"] == "COMPLETED"
            assert "회상 경계 수정" in status["answer"]
            assert "REPORTED" in status["answer"]
            assert (len(primary.requests), len(local.requests), len(memory.requests),
                    dict(counts)) == before

            natural = run_request(task, "지난번에 왜 고쳤어?")
            assert natural["state"] == "COMPLETED"
            assert "회상 경계 수정" in natural["answer"]
            assert (len(primary.requests), len(local.requests), len(memory.requests),
                    dict(counts)) == before


def test_finish_outbox_rolls_back_with_task_transaction(
    monkeypatch, tmp_path, store,
):
    store.session(SESSION)
    store.append_turn(SESSION, "user", "회상 경계 수정해줘")
    record = store.create_task(SESSION, "회상 경계 수정해줘")
    task = Task(store)
    claimed = store.claim_task(record["id"])
    original = store.append_turn_db
    monkeypatch.setattr(
        store, "append_turn_db",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("synthetic rollback")),
    )
    with pytest.raises(RuntimeError):
        task.finish(claimed, "COMPLETED", "done")
    monkeypatch.setattr(store, "append_turn_db", original)
    assert store.rows("SELECT * FROM work_memory_outbox_v1") == []
    assert store.rows("SELECT * FROM work_memory_v1") == []


def test_worker_failure_keeps_outbox_pending(monkeypatch, tmp_path, store, identity):
    _complete_work_task(monkeypatch, tmp_path, store, identity)
    monkeypatch.setattr(
        work_memory, "verify_evidence",
        lambda *args, **kwargs: (_ for _ in ()).throw(ValueError("synthetic mismatch")),
    )
    result = work_memory.process_pending(store, project="rio")
    assert result["processed"] == 0 and result["remaining"] == 1
    assert store.rows("SELECT * FROM work_memory_outbox_v1")[0]["state"] == "PENDING"


def test_work_recall_is_project_scoped_and_application_exposes_local_op(
    monkeypatch, tmp_path, store, identity,
):
    _complete_work_task(monkeypatch, tmp_path, store, identity)
    work_memory.process_pending(store, project="rio")
    app = Application(store)
    result = app.dispatch({
        "op": "work.recall", "session": SESSION,
        "query": "회상", "history": False,
    })
    assert result["route"] == "LOCAL_ONLY_WORK_HISTORY"
    assert result["external_projection"] == []
    assert "회상 경계 수정" in result["text"]
    assert work_memory.WorkJournal(store.db).recall(
        "회상", authorized_project="other").records == ()


def test_receipt_is_not_projected_into_normal_model_prompts(
    monkeypatch, tmp_path, store, identity,
):
    monkeypatch.setenv("RIO_MEMORY_ENABLED", "1")
    monkeypatch.setenv("RIO_MEMORY_LOCAL_ONLY", "1")
    with json_server(memory_responder([])) as (memory, memory_url), \
            json_server(chat_responder("수정 완료")) as (primary, primary_url), \
            json_server(chat_responder("local answer")) as (local, local_url):
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        configure_routing(monkeypatch, tmp_path, primary_url, local_url)
        with gate_service(monkeypatch):
            task, counts = make_core_task(store)
            assert run_request(task, "회상 경계 수정해줘")["state"] == "COMPLETED"
            work_memory.process_pending(store, project="rio")
            before_primary, before_local = len(primary.requests), len(local.requests)
            status = run_request(task, "오늘 기분 어때?")
            assert status["state"] == "COMPLETED", status
            for request in primary.requests[before_primary:] + local.requests[before_local:]:
                assert "회상 경계 수정" not in request["raw"]


def test_backfill_links_existing_ledger_without_duplicate(
    monkeypatch, tmp_path, store, identity,
):
    _complete_work_task(monkeypatch, tmp_path, store, identity)
    with store.transaction() as db:
        db.execute("DELETE FROM work_memory_outbox_v1")
        db.execute("DELETE FROM work_memory_v1")
    result = work_memory.backfill(store, project="rio", limit=20)
    assert result["backfilled"] == 1
    assert len(work_memory.WorkJournal(store.db).recall(
        "", authorized_project="rio").records) == 1
    assert work_memory.backfill(store, project="rio", limit=20)["backfilled"] == 0


def test_work_recall_answer_is_not_resent_to_models(
    monkeypatch, tmp_path, store, identity,
):
    monkeypatch.setenv("RIO_MEMORY_ENABLED", "1")
    monkeypatch.setenv("RIO_MEMORY_LOCAL_ONLY", "1")
    with json_server(memory_responder([])) as (memory, memory_url), \
            json_server(chat_responder("수정 완료")) as (primary, primary_url), \
            json_server(chat_responder("local answer")) as (local, local_url):
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        configure_routing(monkeypatch, tmp_path, primary_url, local_url)
        with gate_service(monkeypatch):
            task, counts = make_core_task(store)
            assert run_request(task, "회상 경계 수정해줘")["state"] == "COMPLETED"
            work_memory.process_pending(store, project="rio")
            recalled = run_request(task, "/work recall 회상")
            assert "회상 경계 수정" in recalled["answer"]
            before = len(primary.requests)
            assert run_request(task, "오늘 기분 어때?")["state"] == "COMPLETED"
            for request in primary.requests[before:]:
                assert "회상 경계 수정" not in request["raw"]
                assert "적용: 미확인" not in request["raw"]


def test_failed_task_and_verified_evidence_are_distinct(
    monkeypatch, tmp_path, store, identity,
):
    monkeypatch.setenv("RIO_MEMORY_ENABLED", "1")
    monkeypatch.setenv("RIO_MEMORY_LOCAL_ONLY", "1")
    with json_server(memory_responder([])) as (memory, memory_url), \
            json_server(chat_responder("ok")) as (primary, primary_url), \
            json_server(chat_responder("local answer")) as (local, local_url):
        monkeypatch.setenv("MEMORY_API_URL", memory_url)
        configure_routing(monkeypatch, tmp_path, primary_url, local_url)
        with gate_service(monkeypatch):
            task, _ = make_core_task(store)
            assert run_request(task, "검수 실패 원인 수정해줘")["state"] == "COMPLETED"
            rows = work_memory.process_pending(store, project="rio")
            assert rows["processed"] == 1
            receipt = work_memory.WorkJournal(store.db).recall(
                "", authorized_project="rio").records[0]
            assert receipt["outcome"] == "REPORTED"
            assert any(e["kind"] == "task_event" for e in receipt["evidence"])
            # Explicit VERIFIED requires test_run/observed evidence in the ledger.
            with store.transaction() as db:
                db.execute(
                    "INSERT INTO events(task_id,session_id,kind,payload,created) "
                    "VALUES(?,?,?,?,?)",
                    (receipt["task_id"], SESSION, "TEST_RUN", json.dumps(
                        {"receipt": "test_run:fixture-42", "task_revision": receipt["task_revision"],
                         "status": "PASSED", "passed": 42, "failed": 0}, ensure_ascii=False), 0),
                )
            verified = work_memory.build_candidate(
                store, project="rio", task_id=receipt["task_id"],
                event_seq=receipt["event_seq"],
                task_revision=receipt["task_revision"])
            assert verified["outcome"] == "VERIFIED"
            assert any(e["kind"] == "test_run" and e["ref"] == "fixture-42"
                       for e in verified["evidence"])


def test_existing_database_migration_adds_work_tables(tmp_path):
    import sqlite3
    root = tmp_path / "legacy-state"
    root.mkdir(mode=0o700)
    db = sqlite3.connect(root / "core.sqlite3")
    db.executescript(
        "CREATE TABLE sessions(id TEXT PRIMARY KEY,messages TEXT NOT NULL,"
        "summary TEXT NOT NULL DEFAULT '',browser TEXT NOT NULL DEFAULT '{}',"
        "scope TEXT NOT NULL DEFAULT '',updated REAL NOT NULL);"
        "CREATE TABLE tasks(id TEXT PRIMARY KEY,session_id TEXT NOT NULL,request TEXT NOT NULL,"
        "completion TEXT NOT NULL,state TEXT NOT NULL,steps INTEGER NOT NULL DEFAULT 0,"
        "elapsed REAL NOT NULL DEFAULT 0,created REAL NOT NULL,updated REAL NOT NULL,"
        "revision INTEGER NOT NULL DEFAULT 0,answer TEXT NOT NULL DEFAULT '',direct INTEGER NOT NULL DEFAULT 0);"
    )
    db.commit(); db.close()
    (root / "core.sqlite3").chmod(0o600)
    migrated = Store(root)
    try:
        columns = {row["name"] for row in migrated.db.execute("PRAGMA table_info(tasks)")}
        assert {"project", "tag"} <= columns
        assert migrated.db.execute(
            "SELECT name FROM sqlite_master WHERE name='work_memory_v1'"
        ).fetchone() is not None
    finally:
        migrated.close()
