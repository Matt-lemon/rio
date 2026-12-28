# WorkReceiptV1 native contract — Phase 1

This crate deliberately owns only deterministic structural validation, canonical
JSON and receipt identity. It performs no DB operations, evidence verification,
tool execution, network calls or model calls. The Python execution ledger still
owns publication and SQLite transactions.

From this directory (with the toolchain and locked dependencies available):
    cargo build --release --locked
    cargo test --locked --offline
    cargo clippy --locked --offline --all-targets -- -D warnings

Wire: one compact UTF-8 JSON object on stdin (max 65,536 bytes), with op "encode"
and receipt fields matching receipt-v1.schema.json. Successful stdout contains
ok, canonical and receipt_id; return code 1 has only an error code, never a
copy of the input. Cargo.lock is committed; binary output is not.

Python modes (set only in trusted runtime configuration):
- python (default): reference validation and encoding; no new dependency.
- shadow: run both local implementations, compare key and canonical bytes,
  fail closed on divergence or native unavailability.
- rust: opt-in native encoding when recording/publishing; no fallback on error.

Set RIO_WORK_CONTRACT_RUST_BIN to the absolute path of the audited release binary.
The subprocess receives a minimal environment without credentials and has no
model/remote endpoint. Never configure the executable path from a model or
user task text. Production packaging, UID policy and deployment are not changed
by this phase. Build and run tests in a separate workspace first.

Phase 2: establish typed evidence provenance and authoritative transaction
ownership before moving ledger writes into Rust. Do not launch a separate
Rust SQLite writer alongside Python; migrate ownership and outbox publication
together. Phase 3: migrate query/index primitives; retain Python local
answer rendering, models and adapters. Run failure/reconnect and DB compatibility
tests at every phase.

## Phase 2: typed proof selection

The local wire also provides op "collect_proofs", with revision and up to 128
projected trusted ledger events. The reply contains refs (kind/ref/outcome).
Python selects only dedicated Core event kinds (TEST_RUN, WORK_OBSERVATION,
WORK_REVIEW, GIT_COMMIT) and bounds their revision/status/receipt/counts fields;
the Rust library decides which are structurally valid and resolves conflicting
statuses conservatively. Batches are merged in order; shadow mode compares
both implementations. TASK_FINISHED text, model response strings and tool
argument strings are not test evidence, even if they contain "test_run:".
Project/task ownership and the terminal event are bound in the ledger adapter.
Unbound legacy task projects are skipped, not silently assigned; they need an
explicit migration mapping. V1 observation IDs do not prove a deployed
revision, so deployment stays unconfirmed.

The registered coding runner can now produce a `TEST_RUN` after checking the
actual unittest log and its positive receipt. Its `test_run:rio-coding-v1:`
namespace is reserved: Core checks the consumed approval and confirmed call
binding and writes the proof, completed terminal event and outbox atomically.
The ledger adapter rechecks that per-terminal binding before passing the same
proof fields (revision, status, receipt, passed and failed) to both contract
implementations. The Rust wire, schema, and legacy proof handling are unchanged;
Rust does not attest the Bridge or read the workspace. A past untyped result
does not become a test event on upgrade.

## v0.2 preview integration

Python owns SQLite migrations, task/outbox transactions and revalidation. Rust
is a local, separately built binary; public packaging defaults to Python and
never builds or downloads it during startup. No real deployment is claimed.
Dialogue shadow remains validation only. Separately, `RIO_LIFECYCLE_MODE`
selects Python (default), a shadow comparison, or a Rust transition plan;
Python/SQLite still commits the transition and any related event or outbox row.
The [independent Core](../../docs/standalone-core.md) documents the Windows
stdio helper, digest requirement, and recovery boundary.
