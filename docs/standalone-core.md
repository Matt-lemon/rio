# Independent Core preview

Rio **v0.2** can run an independent Core as a supervised subprocess. The
product label is not an IPC schema version, Rust crate version, executable
digest, or commit ID. `python main.py --version` as a standalone option prints
the label even if application settings are invalid. It does not import the
application or start a model, Core, Home console, or other runtime route.

## Local stdio only

Use `python -m core.execution.service --stdio --state <absolute-private-path>`
with an explicit disposable state directory and a client that opens process
pipes. Pass one UTF-8 JSON request per LF-terminated line, starting with
`{"op":"health"}` and then `{"op":"session.open"}` before task operations.
The only live capability of this preview is `/core status`; no Bridge, network
listener, model, service access, device adapters, or automatic suggestions are
attached. Closing stdin requests graceful shutdown. Keep other tools away from
the active state root; opening the same root from a second Core is rejected.

On Windows, use an absolute path on local NTFS with an existing parent and a
new or already Core-created private child directory. The Core checks the
protected user/System DACL, rejects redirected/reparse paths and linked
database files, and pins the state location and process lock. Python mode does
not start a native helper. On other platforms the stdio lane uses private
POSIX permissions; the existing split Unix socket lane is a separate path.

## Lifecycle and work receipts

- `RIO_LIFECYCLE_MODE=python` is the default. In protected launch settings,
  `shadow` compares the native plan to Python and commits once, while `rust`
  uses the native plan inside the same Python/SQLite transaction. This setting
  is separate from `RIO_WORK_CONTRACT_MODE`, which governs receipt encoding and
  proof selection. For contract details see the [Rust work contract](../rust/work-contract/README.md).
- Windows native mode needs a locally built reviewed `.exe` in a protected
  local directory, an explicit absolute `RIO_WORK_CONTRACT_RUST_BIN` and exact
  `RIO_WORK_CONTRACT_RUST_SHA256`. The helper transports bounded lifecycle
  decisions, not ledger data or user commands. Windows stdio Rust mode uses a
  private job-managed child and sequenced frames; a failed frame is not replayed.
  The public preview does not download or install a native executable.
- Recovery fences stale owners. An interrupted action without a trusted receipt
  stays unresolved; recovery, resume, and protected state restoration do not
  infer success or resend old effects. Use a consistent SQLite backup, not a
  raw copy of a busy database/WAL. Restore only into a separately protected
  state root and verify integrity before opening the copy. Receipts remain
  bound to the project and original ledger evidence.
- Foreground work wins over idle outbox publication. The worker handles at
  most one due receipt per pass and rechecks foreground work before publishing
  another. The Windows Python path paces older evidence audits separately so
  they do not throttle ready receipts; failures can defer publication, not
  duplicate it. The local ledger, not a native helper or model, owns writes.

These are source-preview contracts, not a packaged Windows app or a deployment
guide. For independent verification use disposable state and synthetic data:
`python -m pytest -q tests/standalone tests/test_work_memory_idle_drain.py
tests/test_lifecycle_rust_backend.py tests/test_lifecycle_rust_shadow.py`.
Tests requiring a local native executable or Windows NTFS leave those cases
unverified when prerequisites are absent.
