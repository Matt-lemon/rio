"""Local-only Work Journal for Rio (WorkReceiptV1 reference implementation).

The Core task ledger remains the authoritative owner of task/event IDs,
project binding and evidence. Python only proposes local summaries and renders
recall answers; work receipts are never projected into any model prompt.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import hashlib
import heapq
import itertools
import json
import os
import re
import sqlite3
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

SCHEMA_PATH = Path(__file__).with_name("schema.sql")
SCHEMA = SCHEMA_PATH.read_text(encoding="utf-8")
OUTCOMES = {"VERIFIED", "FAILED", "BLOCKED", "REPORTED"}
EVIDENCE_KINDS = {"task_event", "git_commit", "test_run", "observed", "review"}
FIELDS = {"schema_version", "project", "task_id", "event_seq", "task_revision",
          "outcome", "title", "problem", "decision", "changes", "verification",
          "next_step", "evidence"}
ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.:-]{0,127}\Z")
COMMIT = re.compile(r"[0-9a-f]{40,64}\Z")
WORDS = re.compile(r"[\w-]+", re.UNICODE)
MAX_LIMIT = 20
RECALL_BATCH = 256
OUTBOX_MIGRATION = {
    "attempt_count": "INTEGER NOT NULL DEFAULT 0",
    "next_attempt": "REAL NOT NULL DEFAULT 0",
    "last_error": "TEXT NOT NULL DEFAULT ''",
}

RECALL_ROUTE = "LOCAL_ONLY_WORK_HISTORY"
_CODING_VERIFIED_TEXT = "승인된 격리 코딩 실행의 테스트 통과 확인 (요청 전체의 완성도·배포는 별도)"


_KOREAN_SUFFIXES = (
    "에서", "으로", "에게", "까지", "부터", "처럼", "보다",
    "은", "는", "이", "가", "을", "를", "의", "에", "로", "와", "과", "도", "만",
)


def _search_terms(query: str) -> set:
    terms = set(WORDS.findall(query))
    expanded = set(terms)
    for term in terms:
        for suffix in _KOREAN_SUFFIXES:
            if len(term) > len(suffix) + 1 and term.endswith(suffix):
                expanded.add(term[:-len(suffix)])
    return expanded


def _identifier(value: Any, name: str) -> str:
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError(f"invalid {name}")
    return value


def _text(value: Any, name: str, limit: int, *, empty: bool = False) -> str:
    if not isinstance(value, str) or len(value) > limit or ("\x00" in value) or any(0xD800 <= ord(c) <= 0xDFFF for c in value):
        raise ValueError(f"invalid {name}")
    if not empty and not value.strip():
        raise ValueError(f"empty {name}")
    return value


def _natural(value: Any, minimum: int, name: str) -> int:
    if type(value) is not int or not minimum <= value <= (2**63 - 1):
        raise ValueError(f"invalid {name}")
    return value


def validate(receipt: dict) -> dict:
    if not isinstance(receipt, dict) or set(receipt) != FIELDS:
        raise ValueError("invalid receipt fields")
    if type(receipt["schema_version"]) is not int or receipt["schema_version"] != 1:
        raise ValueError("unknown schema_version")
    for field in ("project", "task_id"):
        _identifier(receipt[field], field)
    _natural(receipt["event_seq"], 1, "event_seq")
    _natural(receipt["task_revision"], 0, "task_revision")
    if receipt["outcome"] not in OUTCOMES:
        raise ValueError("invalid outcome")
    for name, bound in (("title", 100), ("problem", 500), ("decision", 500),
                        ("verification", 700), ("next_step", 400)):
        _text(receipt[name], name, bound, empty=name == "next_step")
    changes = receipt["changes"]
    if not isinstance(changes, list) or len(changes) > 12:
        raise ValueError("invalid changes")
    for change in changes:
        _text(change, "change", 300)
    evidence = receipt["evidence"]
    if not isinstance(evidence, list) or not 1 <= len(evidence) <= 16:
        raise ValueError("invalid evidence")
    kinds = set()
    for ref in evidence:
        if not isinstance(ref, dict) or set(ref) != {"kind", "ref"} or ref["kind"] not in EVIDENCE_KINDS:
            raise ValueError("invalid evidence")
        _identifier(ref["ref"], "evidence ref")
        if ref["kind"] == "git_commit" and not COMMIT.fullmatch(ref["ref"]):
            raise ValueError("commit hash must be full")
        kinds.add(ref["kind"])
    if "task_event" not in kinds:
        raise ValueError("ledger event evidence required")
    if receipt["outcome"] == "VERIFIED" and not kinds & {"test_run", "observed"}:
        raise ValueError("verification evidence required")
    # Roundtrip rejects non-JSON surprises and creates a private copy.
    return json.loads(json.dumps(receipt, ensure_ascii=False, allow_nan=False))


def canonical(value: dict) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def receipt_id(receipt: dict) -> str:
    key = [receipt["project"], receipt["task_id"], receipt["event_seq"]]
    return hashlib.sha256(
        json.dumps(key, ensure_ascii=False, separators=(",", ":")).encode()
    ).hexdigest()


def receipt_id_from_key(project: str, task_id: str, event_seq: int) -> str:
    return receipt_id({"project": project, "task_id": task_id, "event_seq": event_seq})


# Explicit staged migration. The default remains Python; the native path is
# local stdin/stdout only. Once selected, native failures are never silently
# retried through another implementation or a model.
def verify_native_binary() -> Path:
    # The POSIX verifier is not permission to launch a Windows binary after
    # its file and ancestor handles have been dropped.
    if os.name == 'nt':
        raise ValueError('Windows Rust work contract requires a pinned command')
    import stat
    binary = Path(os.getenv("RIO_WORK_CONTRACT_RUST_BIN", ""))
    if not binary.is_absolute() or not binary.is_file() or not os.access(binary, os.X_OK):
        raise ValueError("Rust work contract binary unavailable")
    expected = os.getenv("RIO_WORK_CONTRACT_RUST_SHA256")
    if expected is not None or str(binary).startswith('/opt/rio-core/releases/'):
        if not expected or not re.fullmatch(r'[0-9a-f]{64}', expected):
            raise ValueError("Rust work contract hash required")
        try:
            fd = os.open(binary, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(fd, 'rb') as stream:
                info = os.fstat(stream.fileno())
                if (not stat.S_ISREG(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022
                        or not 0 < info.st_size <= 8*1024*1024):
                    raise ValueError("Rust work contract binary unsafe")
                raw=stream.read(8*1024*1024+1)
            if not raw.startswith(b'\x7fELF') or hashlib.sha256(raw).hexdigest()!=expected:
                raise ValueError("Rust work contract hash mismatch")
        except OSError as exc:
            raise ValueError("Rust work contract binary unavailable") from exc
    return binary


@contextmanager
def _work_contract_command():
    if os.name == 'nt':
        from core.execution.windows_state import lifecycle_executable
        with lifecycle_executable(os.getenv('RIO_WORK_CONTRACT_RUST_BIN', ''),
                                  os.getenv('RIO_WORK_CONTRACT_RUST_SHA256', '')) as config:
            yield config
    else:
        yield verify_native_binary(), '/', {'PATH': '/usr/bin:/bin', 'LANG': 'C.UTF-8'}


def _rust_request(request: dict) -> dict:
    import subprocess

    try:
        # This is the receipt/proof one-shot protocol, not --lifecycle-v1.
        # Keep the Windows executable and its parents pinned until exit.
        with _work_contract_command() as (binary, cwd, env):
            try:
                wire = json.dumps(request, ensure_ascii=False, allow_nan=False,
                                  separators=(",", ":")).encode("utf-8")
            except (TypeError, ValueError, UnicodeError) as exc:
                raise ValueError("invalid work contract input") from exc
            if len(wire) > 65_536:
                raise ValueError("work contract input exceeds limit")
            result = subprocess.run([str(binary)], input=wire, capture_output=True,
                                    timeout=3, check=False, cwd=cwd, env=env)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Rust work contract unavailable") from exc
    if result.returncode != 0 or len(result.stdout) > 131_072:
        raise ValueError("Rust work contract rejected input")
    try:
        out = json.loads(result.stdout)
        if not isinstance(out, dict) or out.get("ok") is not True:
            raise ValueError()
        return out
    except (TypeError, ValueError, UnicodeError) as exc:
        raise ValueError("Rust work contract response invalid") from exc


def _rust_encode(receipt: dict) -> tuple[dict, str, str]:
    out = _rust_request({"op": "encode", "receipt": receipt})
    try:
        if set(out) != {"ok", "receipt_id", "canonical"}:
            raise ValueError()
        rid, body = out["receipt_id"], out["canonical"]
        if not isinstance(rid, str) or not re.fullmatch(r"[0-9a-f]{64}", rid) or not isinstance(body, str):
            raise ValueError()
        r = json.loads(body)
        if not isinstance(r, dict) or set(r) != FIELDS or r != receipt:
            raise ValueError()
        validate(r)
        # Native output must bind to exactly the submitted immutable key and
        # canonical representation, even in Rust-only mode.
        if rid != receipt_id(r) or body != canonical(r):
            raise ValueError()
    except (TypeError, ValueError, UnicodeError, KeyError) as exc:
        raise ValueError("Rust work contract response invalid") from exc
    return r, rid, body


def _contract_mode() -> str:
    mode = os.getenv("RIO_WORK_CONTRACT_MODE", "python")
    if mode not in {"python", "shadow", "rust"}:
        raise ValueError("unknown work contract mode")
    return mode


def encode_receipt(receipt: dict) -> tuple[dict, str, str]:
    mode = _contract_mode()
    if mode == "rust":
        return _rust_encode(receipt)
    r = validate(receipt)
    reference = (r, receipt_id(r), canonical(r))
    if mode == "shadow":
        native = _rust_encode(receipt)
        if native != reference:
            raise ValueError("Rust/Python work contract mismatch")
    return reference


@dataclass(frozen=True)
class LocalRecall:
    records: tuple[dict, ...]
    route: str = RECALL_ROUTE
    history: bool = False

    def render(self) -> str:
        if not self.records:
            return "해당 작업의 확인 가능한 기록을 찾지 못했어."
        chunks = []
        for r in self.records:
            # V1 observed references do not encode a deployment revision or
            # target. Do not infer deployment from words in an evidence ID.
            applied = "미확인"
            chunks.append(
                f"[{r['outcome']}] {r['title']} (revision {r['task_revision']})\n"
                f"문제: {r['problem']}\n판단: {r['decision']}\n"
                f"변경: {'; '.join(r['changes']) or '없음'}\n"
                f"검증: {r['verification']}\n"
                f"적용: {applied}\n"
                f"근거: {', '.join(e['kind'] + ':' + e['ref'] for e in r['evidence'])}\n"
                f"다음: {r['next_step'] or '없음'}"
                + (f"\n절차 확인: /work recipe {receipt_id(r)}" if r['outcome']=='VERIFIED' else "")
            )
        return "\n\n".join(chunks)

    def external_projection(self) -> tuple:
        """No data from local work receipts belongs in any model prompt."""
        return ()

    def as_dict(self) -> dict:
        return {
            "route": self.route,
            "history": self.history,
            "records": list(self.records),
            "text": self.render(),
            "external_projection": list(self.external_projection()),
        }


@contextmanager
def _read_snapshot(db: sqlite3.Connection):
    """Read one coherent ledger revision; never commit a caller's transaction."""
    owned = not db.in_transaction
    if owned:
        db.execute("BEGIN")
    try:
        yield
    finally:
        if owned:
            db.rollback()


class WorkJournal:
    def __init__(self, db: sqlite3.Connection, *, initialize: bool = True):
        self.db = db
        if initialize:
            # executescript commits implicitly; never run schema initialization
            # while the caller owns an execution-ledger transaction.
            if db.in_transaction:
                raise ValueError("work schema initialization requires idle DB")
            self.db.executescript(SCHEMA)
            columns = {row[1] for row in self.db.execute("PRAGMA table_info(work_memory_outbox_v1)")}
            with self.db:
                for name, declaration in OUTBOX_MIGRATION.items():
                    if name not in columns:
                        self.db.execute("ALTER TABLE work_memory_outbox_v1 ADD COLUMN " + name + " " + declaration)

    @classmethod
    def from_store(cls, store):
        # Store initializes and migrates the schema exactly once, before worker
        # threads start. A recall or publication never runs executescript.
        return cls(store.db, initialize=False)

    @classmethod
    @contextmanager
    def read_from_store(cls, store):
        """Dedicated WAL read snapshot, independent of the Core writer lock.

        Store owns and has already initialized this private database. Never
        open a writable connection, migrate, or hold store.lock during recall.
        Readers see only committed state, including an in-flight audit's old
        or new complete transaction, never a partially reconciled projection.
        """
        path = store.root / "core.sqlite3"
        if path.is_symlink() or not path.is_file():
            raise ValueError("PRIVATE_DATABASE_REQUIRED")
        uri = path.as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA query_only=ON")
            with _read_snapshot(db):
                yield cls(db, initialize=False)

    def enqueue(self, *, authorized_project: str, task_id: str,
                event_seq: int, task_revision: int) -> None:
        """Called in the same transaction as the trusted terminal task event."""
        project = _identifier(authorized_project, "project")
        _identifier(task_id, "task_id")
        _natural(event_seq, 1, "event_seq")
        _natural(task_revision, 0, "task_revision")
        key = (project, task_id, event_seq)
        self.db.execute(
            "INSERT INTO work_memory_outbox_v1(project,task_id,event_seq,task_revision,state) "
            "VALUES(?,?,?,?,'PENDING') ON CONFLICT(project,task_id,event_seq) DO NOTHING",
            (*key, task_revision))
        row = self.db.execute(
            "SELECT task_revision FROM work_memory_outbox_v1 "
            "WHERE project=? AND task_id=? AND event_seq=?", key).fetchone()
        if row[0] != task_revision:
            raise ValueError("outbox revision conflict")

    def pending(self, *, authorized_project: str, limit: int = 10,
                ready_at: float | None = None) -> tuple:
        project = _identifier(authorized_project, "project")
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError("invalid limit")
        sql = ("SELECT task_id,event_seq,task_revision FROM work_memory_outbox_v1 "
               "WHERE project=? AND state='PENDING'")
        params = [project]
        if ready_at is not None:
            sql += " AND next_attempt<=?"
            params.append(float(ready_at))
        sql += " ORDER BY event_seq LIMIT ?"
        params.append(limit)
        return tuple(tuple(row) for row in self.db.execute(sql, params))

    def pending_count(self, *, authorized_project: str) -> int:
        project = _identifier(authorized_project, "project")
        return self.db.execute(
            "SELECT COUNT(*) FROM work_memory_outbox_v1 WHERE project=? AND state='PENDING'",
            (project,)).fetchone()[0]

    def defer(self, *, authorized_project: str, task_id: str, event_seq: int,
              now: float) -> None:
        project = _identifier(authorized_project, "project")
        _identifier(task_id, "task_id")
        _natural(event_seq, 1, "event_seq")
        row = self.db.execute(
            "SELECT attempt_count FROM work_memory_outbox_v1 WHERE project=? AND task_id=? "
            "AND event_seq=? AND state='PENDING'", (project,task_id,event_seq)).fetchone()
        if row is None:
            return
        count = min(row[0]+1, 1000)
        delay = min(300, 2**min(count, 9))
        self.db.execute(
            "UPDATE work_memory_outbox_v1 SET attempt_count=?,next_attempt=?,last_error=? "
            "WHERE project=? AND task_id=? AND event_seq=? AND state='PENDING'",
            (count,float(now)+delay,"REVIEW_OR_RETRY_REQUIRED",project,task_id,event_seq))

    def publish(self, receipt: dict, *, authorized_project: str) -> str:
        """Call in one DB transaction after Core has verified evidence."""
        r, rid, body = encode_receipt(receipt)
        if r["project"] != _identifier(authorized_project, "project"):
            raise PermissionError("project mismatch")
        key = (r["project"], r["task_id"], r["event_seq"])
        row = self.db.execute(
            "SELECT task_revision,state,receipt_id FROM work_memory_outbox_v1 "
            "WHERE project=? AND task_id=? AND event_seq=?", key).fetchone()
        if row is None or row[0] != r["task_revision"]:
            raise ValueError("unbound task event")
        self._record_encoded(r, rid, body)
        if row[1] == "DONE" and row[2] != rid:
            raise ValueError("outbox receipt conflict")
        self.db.execute(
            "UPDATE work_memory_outbox_v1 SET state='DONE',receipt_id=?,last_error='',next_attempt=0 "
            "WHERE project=? AND task_id=? AND event_seq=?", (rid, *key))
        return rid

    def record(self, receipt: dict, *, authorized_project: str) -> str:
        """Only invoke from trusted Core after resolving/verifying ledger refs."""
        r, rid, body = encode_receipt(receipt)
        if r["project"] != _identifier(authorized_project, "project"):
            raise PermissionError("project mismatch")
        return self._record_encoded(r, rid, body)

    def _record_encoded(self, r: dict, rid: str, body: str) -> str:
        # Caller should insert alongside authoritative TASK_FINISHED in its
        # existing transaction. Do not commit here.
        self.db.execute(
            "INSERT INTO work_memory_v1 VALUES (?,?,?,?,?,?,?) "
            "ON CONFLICT(receipt_id) DO NOTHING",
            (r["project"], r["task_id"], r["event_seq"], r["task_revision"],
             rid, r["outcome"], body))
        old = self.db.execute(
            "SELECT receipt_json FROM work_memory_v1 WHERE receipt_id=?", (rid,)
        ).fetchone()
        if old[0] != body:
            raise ValueError("immutable receipt conflict")
        return rid

    def recall(self, query: str, *, authorized_project: str, limit: int = 5,
               include_history: bool = False) -> LocalRecall:
        from core.execution.coding import TEST_REF_PREFIX
        coding_prefix = TEST_REF_PREFIX.removeprefix('test_run:')
        project = _identifier(authorized_project, "project")
        query = _text(query, "query", 400, empty=True).casefold().strip()
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError("invalid limit")
        sql = ("SELECT w.receipt_json,w.project,w.task_id,w.event_seq,w.task_revision,w.receipt_id "
               "FROM work_memory_v1 w INDEXED BY work_memory_v1_recall WHERE w.project=? "
               + ("" if include_history else
                  "AND w.event_seq=(SELECT MAX(v.event_seq) FROM work_memory_v1 v INDEXED BY work_memory_v1_latest "
                  "WHERE v.project=w.project AND v.task_id=w.task_id) ")
               + "ORDER BY w.event_seq DESC,w.task_id LIMIT 20000")
        terms = _search_terms(query)
        with _read_snapshot(self.db):
            has_ledger = self.db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='tasks'").fetchone() is not None
            # Validate keys even in a standalone receipt DB. With a Core
            # ledger, never trust a cached outcome/text or audit watermark:
            # late, removed or changed evidence and project/revision changes
            # must affect the very next snapshot. Batch joins replace N*3 SQL
            # queries without changing the trusted local replay semantics.
            def candidates(cursor):
                batch_size = RECALL_BATCH if terms else min(RECALL_BATCH, max(limit, 16))
                while batch := cursor.fetchmany(batch_size):
                    receipts = []
                    for row in batch:
                        try:
                            r = validate(json.loads(row[0]))
                            if (r["project"], r['task_id'], r['event_seq'], r['task_revision'], receipt_id(r)) == tuple(row[1:]):
                                receipts.append(r)
                        except (KeyError, TypeError, ValueError, UnicodeError):
                            continue
                    ledger = None
                    if has_ledger:
                        try:
                            ledger = _ledger_rows_batch(self.db, project, [r['task_id'] for r in receipts])
                        except sqlite3.OperationalError as exc:
                            if not str(exc).startswith(('no such table:', 'no such column:', 'no such index:')):
                                raise
                            # A partial Core schema is not a standalone journal.
                            # Don't fall back to its cached projections.
                            ledger = {}
                    for r in receipts:
                        # Older projections can omit the coding ref when the
                        # evidence list is capped. The exact display text can
                        # identify that case, but cannot authorize a grade.
                        requires_coding = r['verification'] == _CODING_VERIFIED_TEXT or any(
                            ref['kind'] == 'test_run' and ref['ref'].startswith(coding_prefix) for ref in r['evidence'])
                        if ledger is None and requires_coding:
                            # No authoritative task or terminal event: exclude
                            # the whole record, including cached pass prose.
                            continue
                        if ledger is not None:
                            try:
                                r = _candidate_from_rows(ledger.get(r['task_id'], {}), project=project,
                                    task_id=r['task_id'], event_seq=r['event_seq'],
                                    task_revision=r['task_revision'], proof_mode='python',
                                    require_coding_proof=requires_coding)
                            except (KeyError, TypeError, ValueError, UnicodeError):
                                continue
                        yield r

            with closing(self.db.execute(sql, (project,))) as cursor:
                stream = candidates(cursor)
                if not terms:
                    records = tuple(itertools.islice(stream, limit))
                else:
                    # Score every authoritative candidate, retaining at most
                    # limit results in memory. Searching stale cached text
                    # before ledger replay would silently miss late evidence.
                    def scored():
                        for r in stream:
                            haystack = " ".join([r["title"], r["problem"], r["decision"], *r["changes"],
                                                r["verification"], r["next_step"], r["task_id"], r["outcome"],
                                                *[e["ref"] for e in r["evidence"]]]).casefold()
                            score = sum(term in haystack for term in terms)
                            if score:
                                yield (-score, -r['event_seq'], r['task_id'], r)
                    records = tuple(r for _, _, _, r in heapq.nsmallest(limit, scored(), key=lambda x: x[:3]))
                stream.close()
        return LocalRecall(records, history=bool(include_history))


# ---------------------------------------------------------------------------
# Local intent + command parsing
# ---------------------------------------------------------------------------
_WORK_COMMAND = re.compile(r"^/work(?:\s+(.*))?$", re.I)
_WORK_PAST_CUE = re.compile(
    r"지난\s*번|지난번|전에|아까|그때|어제|방금|최근|"
    r"어떻게|왜|뭐\s*고쳤|work\s+recall|work\s+history",
    re.I,
)
_WORK_ACTION_CUE = re.compile(
    r"고쳤|고친|수정했|수정한|수정된|바꿨|바꾼|변경했|검수|반려|복구|"
    r"배포|커밋|구현했|테스트|작업\s*(?:기억|내역|이력|결과)",
    re.I,
)
_WORK_HISTORY_CUE = re.compile(r"이력|히스토리|history|과거|전체|예전", re.I)
_WORK_EXCLUDE = re.compile(
    r"기억(?:해\s*둔|된|돼\s*있는|해\s*놓은)?\s*"
    r"(?:내용|것|거|기록|정보|자료)?\s*(?:은|는|을|를|도)?\s*"
    r"(?:읽지|보지|쓰지|찾지|꺼내지|참고하지|조회하지|가져오지)\s*(?:말|마)"
    r"|기억(?:은|을|는)?\s*(?:빼고|말고|없이|제외|안\s*읽고|읽지\s*말고)"
    r"|기억하지\s*(?:말|마)|기억(?:나지|하지)?\s*않아도",
    re.I,
)


def work_command(text: str) -> dict | None:
    """Parse /work recall|history. None means this is not a /work command."""
    raw = str(text or "").strip()
    match = _WORK_COMMAND.match(raw)
    if not match:
        return None
    tail = (match.group(1) or "").strip()
    parts = tail.split(None, 1)
    action = parts[0].lower() if parts else ""
    query = parts[1].strip() if len(parts) > 1 else ""
    if action == "recipe":
        return {"action":"recipe","query":query,"history":False}
    if action in {"recall", "회상"}:
        return {"action": "recall", "query": query, "history": False}
    if action in {"history", "히스토리", "이력"}:
        return {"action": "history", "query": query, "history": True}
    return {"action": "help", "query": tail, "history": False}


WORK_HELP = (
    "/work recall <검색어> — 로컬 작업 기록 회상\n"
    "/work history [검색어] — 과거 결과까지 포함한 작업 이력\n"
    "/work recipe <영수증 ID> — 현재 근거를 재검토한 과거 절차 (실행하지 않음)\n"
    "작업 기록은 실행 권한이 아니며 외부 모델로 전송되지 않아."
)


def work_recall_requested(text: str) -> bool:
    raw = str(text or "").strip()
    if not raw or raw.startswith("/"):
        return False
    if _WORK_EXCLUDE.search(raw):
        return False
    if not _WORK_ACTION_CUE.search(raw):
        return False
    if not _WORK_PAST_CUE.search(raw):
        return False
    # A concrete work change/review question, not generic memory chatter.
    return bool(re.search(r"고쳤|수정|바꿨|변경|검수|반려|복구|배포|커밋|작업|오류|실패", raw))


def work_context_requested(text: str) -> bool:
    """A work-related turn is never sent again as ordinary model history."""
    return work_command(text) is not None or work_recall_requested(text) or meaningful_task(text, False)


def work_recall_history_requested(text: str) -> bool:
    return bool(_WORK_HISTORY_CUE.search(str(text or "")))


# ---------------------------------------------------------------------------
# Core evidence verification + local worker
# ---------------------------------------------------------------------------
def _ledger_rows(store, project: str, task_id: str) -> dict:
    db = store.db
    task = db.execute(
        "SELECT t.id,t.project,t.request,t.completion,t.direct,t.revision,t.state,t.session_id FROM tasks t JOIN sessions s ON s.id=t.session_id AND s.project=t.project WHERE t.id=? AND t.project=?",
        (task_id, project)).fetchone()
    if task is None:
        return {}
    task = dict(task)
    events = [dict(r) for r in db.execute(
        "SELECT seq,task_id,kind,payload,created FROM events WHERE task_id=? AND session_id=? "
        "AND kind IN ('TASK_FINISHED','TEST_RUN','WORK_OBSERVATION','WORK_REVIEW','GIT_COMMIT') ORDER BY seq",
        (task_id,task["session_id"]))]
    calls = [dict(r) for r in db.execute(
        "SELECT id,name,state,created,updated FROM calls WHERE task_id=? ORDER BY created,rowid",
        (task_id,))]
    rows = {"task": task, "events": events, "calls": calls}
    _load_coding_passes(db, {task_id: rows})
    return rows


def _named_rows(db, sql: str, params: tuple):
    # `recall_text(db=...)` also accepts bare SQLite connections. Scope the
    # row format to these queries without changing the caller's connection.
    with closing(db.cursor()) as cursor:
        cursor.row_factory = sqlite3.Row
        yield from cursor.execute(sql, params)


def _ledger_rows_batch(db, project: str, task_ids: list[str]) -> dict[str, dict]:
    """Read the bound task keys first, then their evidence, in one snapshot.

    Without SQLite statistics, the optimizer can otherwise start from every
    task in a project and revisit its entire session's evidence per task.
    Drive each join from the bounded key set and use the migrated Core
    task-evidence index; do not rely on ANALYZE or mutate the read snapshot.
    """
    ids = tuple(dict.fromkeys(task_ids))
    if not ids:
        return {}
    # Store's TEXT PRIMARY KEY declarations create these unique indexes.
    # Pin them too: stale statistics can otherwise choose a full session scan
    # after the session count grows significantly.
    values = ','.join('(?)' for _ in ids)
    tasks = {t['id']: {"task": t, "events": [], "calls": []} for t in (dict(r) for r in _named_rows(db,
        "WITH requested(task_id) AS (VALUES " + values + ") "
        "SELECT t.id,t.project,t.request,t.completion,t.direct,t.revision,t.state,t.session_id FROM requested r "
        "CROSS JOIN tasks t INDEXED BY sqlite_autoindex_tasks_1 ON t.id=r.task_id "
        "CROSS JOIN sessions s INDEXED BY sqlite_autoindex_sessions_1 ON s.id=t.session_id AND s.project=t.project "
        "WHERE t.project=?", (*ids, project)))}
    if not tasks:
        return {}
    ids = tuple(tasks)
    placeholders = ','.join('?' for _ in ids)
    values = ','.join('(?,?)' for _ in ids)
    keys = tuple(value for task_id in ids for value in (task_id, tasks[task_id]['task']['session_id']))
    for event in _named_rows(db,
        "WITH requested(task_id,session_id) AS (VALUES " + values + ") "
        "SELECT e.seq,e.task_id,e.kind,e.payload,e.created FROM requested r "
        "CROSS JOIN events e INDEXED BY events_work_evidence "
        "ON e.task_id=r.task_id AND e.session_id=r.session_id WHERE e.kind IN "
        "('TASK_FINISHED','TEST_RUN','WORK_OBSERVATION','WORK_REVIEW','GIT_COMMIT') ORDER BY e.task_id,e.seq", keys):
        tasks[event['task_id']]['events'].append(dict(event))
    for call in _named_rows(db,
        "SELECT task_id,id,name,state,created,updated FROM calls WHERE task_id IN (" + placeholders + ") "
        "ORDER BY task_id,created,rowid", ids):
        tasks[call['task_id']]['calls'].append(dict(call))
    _load_coding_passes(db, tasks)
    return tasks


def _load_coding_passes(db, ledger: dict) -> None:
    from core.execution.coding import NAME, TEST_REF_PREFIX
    # Full results are needed only for the bounded, new coding proof path.
    # Do not fetch arbitrary tool output during existing work-history scans.
    ids = tuple(key for key, rows in ledger.items() if any(
        e['kind'] == 'TEST_RUN' and isinstance(e['payload'], str) and TEST_REF_PREFIX in e['payload']
        for e in rows['events']))
    if not ids:
        return
    required = {'coding_test_pass', 'task_revision', 'effect', 'phase', 'result', 'args', 'revision'}
    if not required <= {r[0] for r in db.execute("SELECT name FROM pragma_table_info('calls')")}:
        return
    for call in _named_rows(db,
        'SELECT * FROM calls WHERE task_id IN ('+','.join('?' for _ in ids)+') '
        'AND name=? AND coding_test_pass IS NOT NULL', (*ids, NAME)):
        ledger[call['task_id']].setdefault('coding_passes', {})[call['id']] = call


def _bound_coding_test(rows: dict, event: dict, payload: dict, event_seq: int | None) -> bool:
    from core.execution.coding import task_test_event
    task = rows.get('task', {})
    key = payload.get('request_id')
    if task.get('state') != 'COMPLETED' or not isinstance(key, str):
        return False
    call = rows.get('coding_passes', {}).get(key)
    if call is None or payload != task_test_event(task, call):
        return False
    for terminal in rows['events']:
        if (terminal['kind'] != 'TASK_FINISHED' or terminal['seq'] <= event['seq']
                or (event_seq is not None and terminal['seq'] != event_seq)):
            continue
        try:
            bound = json.loads(terminal['payload'])
        except (ValueError, TypeError):
            continue
        if (isinstance(bound, dict) and bound.get('state') == 'COMPLETED'
                and type(bound.get('coding_test_event_seq')) is int and bound['coding_test_event_seq'] == event['seq']
                and type(bound.get('task_revision')) is int and bound['task_revision'] == task['revision']):
            return True
    return False


def _proof_events(rows: dict, event_seq: int | None = None) -> list[dict]:
    # Project only trusted event types and bounded metadata; omit all generic
    # messages, tool arguments, tool results, and candidate prose.
    from core.execution.coding import TEST_REF_PREFIX
    candidates = []
    for event in rows["events"]:
        if event["kind"] not in {"TEST_RUN", "WORK_OBSERVATION", "WORK_REVIEW", "GIT_COMMIT"}:
            continue
        try:
            payload = json.loads(event["payload"])
            if not isinstance(payload, dict):
                continue
            revision = payload.get("task_revision")
            state, ref = payload.get("status"), payload.get("receipt")
            if type(revision) is not int or not 0 <= revision <= 2**63-1:
                continue
            if not isinstance(state, str) or len(state) > 16 or not isinstance(ref, str) or len(ref) > 150:
                continue
            # Proof IDs are ASCII by contract, so skip invalid Unicode and
            # overlong wire fragments before batching in every mode.
            if state not in {'PASSED','FAILED','OBSERVED'} or not ref.isascii() or not re.fullmatch(r'[A-Za-z0-9_.:-]+',ref):
                continue
            if (event['kind'] == 'TEST_RUN' and ref.startswith(TEST_REF_PREFIX)
                    and not _bound_coding_test(rows, event, payload, event_seq)):
                continue
            data = {"task_revision": revision, "status": state, "receipt": ref}
            for name in ("passed", "failed"):
                count = payload.get(name)
                if type(count) is int and 0 <= count <= 2**63-1:
                    data[name] = count
            candidates.append({"kind": event["kind"], "payload": data})
        except (ValueError, KeyError, TypeError):
            continue
    return candidates


def _merge_proof(found: list, ref: dict, outcome: str) -> None:
    existing = next((i for i, (previous, _) in enumerate(found) if previous == ref), None)
    if existing is None:
        found.append((ref, outcome))
    elif found[existing][1] != outcome:
        found[existing] = (ref, "FAILED")


def _structured_refs_python(events: list[dict], task_revision: int) -> list[tuple[dict, str]]:
    found = []
    for event in events:
        try:
            payload = event["payload"]
            if payload["task_revision"] != task_revision:
                continue
            kind, state = event["kind"], payload["status"]
            if kind == "TEST_RUN":
                passed, failed = payload.get("passed"), payload.get("failed")
                if type(passed) is not int or type(failed) is not int:
                    continue
                if state == "PASSED" and passed > 0 and failed == 0:
                    outcome = "PASSED"
                elif state == "FAILED" and failed > 0:
                    outcome = "FAILED"
                else:
                    continue
                ref_kind = "test_run"
            elif kind == "WORK_OBSERVATION" and state == "OBSERVED":
                ref_kind, outcome = "observed", "PASSED"
            elif kind == "WORK_REVIEW" and state in {"PASSED", "FAILED"}:
                ref_kind, outcome = "review", state
            elif kind == "GIT_COMMIT" and state == "OBSERVED":
                ref_kind, outcome = "git_commit", "RECORDED"
            else:
                continue
            value = payload["receipt"]
            prefix = ref_kind + ":"
            if not value.startswith(prefix):
                continue
            value = _identifier(value[len(prefix):], "evidence ref")
            if ref_kind == "git_commit" and not COMMIT.fullmatch(value):
                continue
            _merge_proof(found, {"kind": ref_kind, "ref": value}, outcome)
        except (ValueError, KeyError, TypeError):
            continue
    return found


def _structured_refs_rust(events: list[dict], task_revision: int) -> list[tuple[dict, str]]:
    found = []
    # Bounded batches preserve order and merge conflicts across batches.
    # Even an empty batch tests native availability if configured.
    for start in range(0, max(len(events), 1), 128):
        out = _rust_request({"op": "collect_proofs", "revision": task_revision,
                             "events": events[start:start+128]})
        if set(out) != {"ok", "refs"} or not isinstance(out["refs"], list) or len(out["refs"]) > 128:
            raise ValueError("Rust proof contract response invalid")
        for item in out["refs"]:
            if not isinstance(item, dict) or set(item) != {"kind", "ref", "outcome"}:
                raise ValueError("Rust proof contract response invalid")
            if item["kind"] not in EVIDENCE_KINDS - {"task_event"} or item["outcome"] not in {"PASSED", "FAILED", "RECORDED"}:
                raise ValueError("Rust proof contract response invalid")
            value = _identifier(item["ref"], "evidence ref")
            _merge_proof(found, {"kind": item["kind"], "ref": value}, item["outcome"])
    return found


def _structured_refs(rows: dict, task_revision: int, *, mode: str | None = None,
                     event_seq: int | None = None) -> list[tuple[dict, str]]:
    """Resolve only typed Core events. Structural verification is not proof
    of truth; the Core assigns the trusted event identity and type."""
    events = _proof_events(rows, event_seq)
    mode = mode or _contract_mode()
    if mode == "rust":
        return _structured_refs_rust(events, task_revision)
    reference = _structured_refs_python(events, task_revision)
    if mode == "shadow" and _structured_refs_rust(events, task_revision) != reference:
        raise ValueError("Rust/Python proof contract mismatch")
    return reference


def verify_evidence(store, *, project: str, task_id: str,
                    evidence: Iterable[dict], event_seq: int | None = None,
                    task_revision: int | None = None) -> None:
    """Replay exact typed evidence references for the bound project/task."""
    rows = _ledger_rows(store, project, task_id)
    if not rows:
        raise ValueError("unknown task")
    revision = rows["task"]["revision"]
    if task_revision is not None and task_revision != revision:
        raise ValueError("task revision mismatch")
    typed = [ref for ref, _ in _structured_refs(rows, revision, event_seq=event_seq)]
    terminal = {f"event:{e['seq']}" for e in rows["events"]
                if e["kind"] == "TASK_FINISHED" and (event_seq is None or e["seq"] == event_seq)}
    for ref in evidence:
        if ref["kind"] == "task_event":
            if ref["ref"] not in terminal:
                raise ValueError("unknown terminal event evidence")
        elif ref not in typed:
            raise ValueError("unknown typed evidence")

def _clip(value: Any, limit: int, *, empty: bool = False) -> str:
    text = " ".join(str(value or "").split())
    if not text and not empty:
        text = "(기록 없음)"
    return text[:limit]


def meaningful_task(request: str, has_calls: bool) -> bool:
    raw = str(request or "").strip()
    if raw.startswith("/work") or work_command(raw) is not None:
        return False
    if work_recall_requested(raw):
        return False
    if has_calls:
        return True
    return bool(re.search(
        r"수정|고쳐|고쳤|구현|검수|반려|복구|배포|테스트|커밋|설정|변경|"
        r"오류|장애|실패|fix|review|test|deploy|commit|bug",
        raw, re.I))


_meaningful_task = meaningful_task


def build_candidate(store, *, project: str, task_id: str, event_seq: int,
                    task_revision: int, proof_mode: str | None = None) -> dict:
    """Build a bounded local WorkReceiptV1 candidate from real ledger rows."""
    rows = _ledger_rows(store, project, task_id)
    return _candidate_from_rows(rows, project=project, task_id=task_id, event_seq=event_seq,
                                task_revision=task_revision, proof_mode=proof_mode)


def _candidate_from_rows(rows: dict, *, project: str, task_id: str, event_seq: int,
                         task_revision: int, proof_mode: str | None = None,
                         require_coding_proof: bool = False) -> dict:
    """Pure canonical projection of already project/session-bound ledger rows."""
    from core.execution.coding import TEST_REF_PREFIX
    if not rows:
        raise ValueError("unknown task")
    task, events, calls = rows["task"], rows["events"], rows["calls"]
    if task.get('id') != task_id or task.get('project') != project:
        raise ValueError("task binding mismatch")
    if task.get("revision") != task_revision:
        raise ValueError("task revision mismatch")
    terminal = next((e for e in events if e["seq"] == event_seq
                     and e["kind"] == "TASK_FINISHED"), None)
    if terminal is None:
        raise ValueError("unknown terminal task event")
    try:
        terminal_payload = json.loads(terminal["payload"])
    except (ValueError, TypeError):
        raise ValueError("invalid terminal event") from None
    if not isinstance(terminal_payload, dict):
        raise ValueError("invalid terminal event")
    if "task_revision" in terminal_payload and terminal_payload["task_revision"] != task_revision:
        raise ValueError("terminal event revision mismatch")
    # Legacy terminal records without a revision may only describe the latest
    # terminal event after the task's project is explicitly bound.
    if "task_revision" not in terminal_payload and any(
        e["kind"] == "TASK_FINISHED" and e["seq"] > event_seq for e in events
    ):
        raise ValueError("unbound legacy terminal revision")
    typed = _structured_refs(rows, task_revision, mode=proof_mode, event_seq=event_seq)
    coding_prefix = TEST_REF_PREFIX.removeprefix('test_run:')
    coding_verified = any(ref['kind'] == 'test_run' and ref['ref'].startswith(coding_prefix) and status == 'PASSED'
                          for ref, status in typed)
    coding_unconfirmed = (require_coding_proof or 'coding_test_event_seq' in terminal_payload) and not coding_verified
    request = _clip(task.get("completion" if coding_verified else "request"), 500)
    # A terminal answer can also repeat the test pass. When the scoped proof
    # is no longer available, do not surface that prose as a decision.
    answer = "" if coding_unconfirmed else _clip(terminal_payload.get("message"), 500, empty=True)
    state = str(terminal_payload.get("state") or "")
    call_names = [c["name"] for c in calls if c.get("name")]
    changes = [f"도구 실행: {name}" for name in dict.fromkeys(call_names)][:12]
    if not changes:
        changes = [_clip(request, 300)]
    evidence = [{"kind": "task_event", "ref": f"event:{event_seq}"}]
    verified = any(ref["kind"] in {"test_run", "observed"} and status == "PASSED"
                   for ref, status in typed)
    failed = any(status == "FAILED" for _, status in typed)
    # Decide from ALL proofs. Display at most 15, prioritizing failures and
    # then positive verification, rather than dropping late evidence.
    selected = sorted(typed, key=lambda pair: (0 if pair[1] == "FAILED" else
                      1 if pair[1] == "PASSED" and pair[0]["kind"] in {"test_run", "observed"} else 2))[:15]
    evidence += [ref for ref, _ in selected]
    if state == "FAILED" or failed:
        outcome = "FAILED"
        verification = "작업 또는 구조화된 검증 결과: FAILED"
    elif state == "COMPLETED" and verified and not coding_unconfirmed:
        outcome = "VERIFIED"
        verification = _CODING_VERIFIED_TEXT if coding_verified else "Core가 기록한 구조화된 검증 근거 확인"
    elif state != "COMPLETED":
        outcome = "BLOCKED"
        verification = "작업 상태: " + _clip(state, 50)
    else:
        outcome = "REPORTED"
        verification = ("현재 작업 원장에서 등록 코딩 시험 통과를 확인하지 못했어."
                        if coding_unconfirmed else "작업 상태: COMPLETED (별도 구조화된 검증 근거 없음)")
    title = _clip(request, 100)
    return validate({
        "schema_version": 1,
        "project": project,
        "task_id": task_id,
        "event_seq": event_seq,
        "task_revision": task_revision,
        "outcome": outcome,
        "title": title,
        "problem": request,
        "decision": answer or "원본 작업 장부에 응답이 기록되어 있음",
        "changes": changes,
        "verification": verification,
        "next_step": "",
        "evidence": evidence[:16],
    })


def audit_legacy_receipts(store, *, limit: int = 20) -> int:
    """Repair bounded old projections without discarding their original bytes.

    Read paths also re-derive against the ledger until auditing has completed.
    No claim about a prior project is inferred from a session or receipt alone.
    """
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError("invalid audit limit")
    with store.transaction() as db:
        records = list(db.execute(
            "SELECT w.* FROM work_memory_v1 w LEFT JOIN work_memory_projection_audit_v1 a "
            "ON a.receipt_id=w.receipt_id WHERE a.receipt_id IS NULL OR a.last_evidence_seq < "
            "COALESCE((SELECT MAX(e.seq) FROM events e WHERE e.task_id=w.task_id AND e.kind IN ('TASK_FINISHED','TEST_RUN','WORK_OBSERVATION','WORK_REVIEW','GIT_COMMIT')),0) "
            "ORDER BY w.event_seq LIMIT ?", (limit,)))
        for row in records:
            row = dict(row)
            body = row["receipt_json"]
            digest = hashlib.sha256(body.encode('utf-8')).hexdigest()
            rid = row["receipt_id"]
            key = (row["project"], row["task_id"], row["event_seq"])
            replacement = None
            reason = "UNBOUND_OR_UNVERIFIABLE"
            try:
                original = validate(json.loads(body))
                if (original['project'],original['task_id'],original['event_seq']) != key or original['task_revision']!=row['task_revision']:
                    raise ValueError('receipt key mismatch')
                replacement = build_candidate(store, project=key[0], task_id=key[1], event_seq=key[2],
                                              task_revision=row['task_revision'], proof_mode='python')
                correct_id = receipt_id(replacement)
                if correct_id!=rid:raise ValueError('receipt id mismatch')
                reason = "REVALIDATED" if canonical(replacement)==body and replacement['outcome']==row['outcome'] else "CORRECTED_FROM_LEDGER"
            except (TypeError, ValueError, KeyError, UnicodeError):
                replacement = None
            if reason != "REVALIDATED":
                outbox = db.execute("SELECT * FROM work_memory_outbox_v1 WHERE project=? AND task_id=? AND event_seq=?", key).fetchone()
                db.execute("INSERT OR IGNORE INTO work_memory_quarantine_v1 VALUES(?,?,?,?,?)",
                           (rid,digest,reason,canonical(row),canonical(dict(outbox)) if outbox else None))
                if replacement is None:
                    db.execute("DELETE FROM work_memory_v1 WHERE receipt_id=?", (rid,))
                    db.execute("DELETE FROM work_memory_outbox_v1 WHERE project=? AND task_id=? AND event_seq=?", key)
                else:
                    db.execute("UPDATE work_memory_v1 SET outcome=?,receipt_json=? WHERE receipt_id=?",
                               (replacement['outcome'],canonical(replacement),rid))
            watermark = db.execute("SELECT COALESCE(MAX(seq),0) FROM events WHERE task_id=? AND kind IN ('TASK_FINISHED','TEST_RUN','WORK_OBSERVATION','WORK_REVIEW','GIT_COMMIT')", (key[1],)).fetchone()[0]
            db.execute("INSERT OR REPLACE INTO work_memory_projection_audit_v1 VALUES(?,?,?,?)", (rid,digest,reason,watermark))
    return len(records)


def process_pending(store, *, project: str | None = None, limit: int = 10) -> dict:
    """Single Core writer: process due references, durably defer failures."""
    project = project or getattr(store, "project", "rio")
    journal = WorkJournal.from_store(store)
    with store.lock:
        pending = journal.pending(authorized_project=project, limit=limit, ready_at=store.clock())
    done, failed = 0, []
    for task_id, event_seq, task_revision in pending:
        try:
            # One bounded operation; the ledger and typed references must
            # describe the same revision when publication is committed.
            with store.transaction():
                current = store.db.execute("SELECT state,task_revision FROM work_memory_outbox_v1 WHERE project=? AND task_id=? AND event_seq=?", (project,task_id,event_seq)).fetchone()
                if current is None or current[0] != "PENDING" or current[1] != task_revision:
                    continue
                receipt = build_candidate(
                    store, project=project, task_id=task_id,
                    event_seq=event_seq, task_revision=task_revision)
                verify_evidence(store, project=project, task_id=task_id,
                                evidence=receipt["evidence"], event_seq=event_seq,
                                task_revision=task_revision)
                journal.publish(receipt, authorized_project=project)
            done += 1
        except (ValueError, KeyError, TypeError) as exc:
            if str(exc) in {"EXECUTOR_FENCED", "TASK_FENCED"}:
                raise
            with store.transaction():
                journal.defer(authorized_project=project, task_id=task_id,
                              event_seq=event_seq, now=store.clock())
            failed.append({"task_id": task_id, "event_seq": event_seq,
                           "error": "REVIEW_OR_RETRY_REQUIRED"})
    with store.lock:
        remaining=journal.pending_count(authorized_project=project)
    return {"project": project, "processed": done, "failed": failed,
            "remaining": remaining}


def backfill(store, *, project: str | None = None, limit: int = 20) -> dict:
    """One-way backfill from existing authoritative ledger rows (read-only)."""
    project = project or getattr(store, "project", "rio")
    db = store.db
    journal = WorkJournal.from_store(store)
    rows = db.execute(
        "SELECT t.id,t.request,t.state,t.revision FROM tasks t "
        "WHERE t.project=? "
        "AND t.state IN ('COMPLETED','FAILED') ORDER BY t.created DESC LIMIT ?",
        (project, limit)).fetchall()
    added = 0
    for row in rows:
        task_id = row["id"]
        existing = db.execute(
            "SELECT 1 FROM work_memory_v1 WHERE project=? AND task_id=? LIMIT 1",
            (project, task_id)).fetchone()
        if existing:
            continue
        call_count = db.execute(
            "SELECT COUNT(*) AS n FROM calls WHERE task_id=?", (task_id,)).fetchone()["n"]
        if not _meaningful_task(row["request"], bool(call_count)):
            continue
        event = db.execute(
            "SELECT seq FROM events WHERE task_id=? AND kind='TASK_FINISHED' "
            "ORDER BY seq DESC LIMIT 1", (task_id,)).fetchone()
        if event is None:
            continue
        try:
            receipt = build_candidate(
                store, project=project, task_id=task_id,
                event_seq=event["seq"], task_revision=row["revision"])
            verify_evidence(store, project=project, task_id=task_id,
                            evidence=receipt["evidence"], event_seq=receipt["event_seq"],
                            task_revision=receipt["task_revision"])
            with store.transaction():
                journal.record(receipt, authorized_project=project)
            added += 1
        except (ValueError, KeyError, TypeError):
            continue
    return {"project": project, "backfilled": added}


def recall_text(query: str, *, authorized_project: str, db: sqlite3.Connection | None = None,
                history: bool = False, limit: int = 5,
                db_path: str | Path | None = None) -> LocalRecall:
    own = db is None
    if own:
        path = Path(db_path or Path.home() / ".local/state/rio/work-memory.sqlite3")
        if not path.is_file():
            return LocalRecall((), history=history)
        db = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
    try:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_memory_v1'").fetchone() is None:
            return LocalRecall((), history=history)
        return WorkJournal(db, initialize=False).recall(
            query, authorized_project=authorized_project, limit=limit,
            include_history=history)
    finally:
        if own:
            db.close()


def handle_work_command(text: str, *, authorized_project: str = "rio",
                        db: sqlite3.Connection | None = None,
                        db_path: str | Path | None = None) -> str | None:
    """Render /work locally without any model or network call."""
    parsed = work_command(text)
    if parsed is None:
        return None
    if parsed["action"] == "help":
        return WORK_HELP
    if parsed["action"] == "recipe":
        return "절차 재검토는 격리 Core에서만 가능해. 기록을 자동 실행하지 않았어."
    result = recall_text(
        parsed["query"], authorized_project=authorized_project, db=db,
        history=parsed["history"], db_path=db_path)
    return result.render()


# ---------------------------------------------------------------------------
# CLI: python work_memory.py process --db <core.sqlite3> [--project rio]
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="Rio local Work Journal")
    parser.add_argument("action", choices=["process", "recall", "history", "backfill"])
    parser.add_argument("query", nargs="?", default="")
    parser.add_argument("--db", required=True)
    parser.add_argument("--project", default=os.getenv("RIO_PROJECT_ID", "rio"))
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)
    if args.action in {"recall", "history"}:
        result = recall_text(args.query, authorized_project=args.project,
                             limit=min(args.limit, MAX_LIMIT), history=args.action == "history", db_path=args.db)
        print(result.render())
        return 0
    db = sqlite3.connect(args.db)
    db.row_factory = sqlite3.Row
    try:
        # process/backfill need the Core Store shape (tasks/events/calls).
        from core.execution.store import Store
        root = Path(args.db).resolve().parent
        store = Store(root, project=args.project)
        result = (process_pending(store, project=args.project, limit=args.limit)
                  if args.action == "process"
                  else backfill(store, project=args.project, limit=args.limit))
        print(json.dumps(result, ensure_ascii=False))
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
