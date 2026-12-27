-- v1 local-only work receipt projection. No changes to operational tables.
CREATE TABLE IF NOT EXISTS work_memory_v1 (
  project TEXT NOT NULL,
  task_id TEXT NOT NULL,
  event_seq INTEGER NOT NULL CHECK(event_seq > 0),
  task_revision INTEGER NOT NULL CHECK(task_revision >= 0),
  receipt_id TEXT NOT NULL UNIQUE,
  outcome TEXT NOT NULL CHECK(outcome IN ('VERIFIED','FAILED','BLOCKED','REPORTED')),
  receipt_json TEXT NOT NULL,
  PRIMARY KEY (project, task_id, event_seq)
);
CREATE INDEX IF NOT EXISTS work_memory_v1_latest
  ON work_memory_v1(project, task_id, event_seq DESC);
CREATE INDEX IF NOT EXISTS work_memory_v1_recall
  ON work_memory_v1(project, event_seq DESC, task_id);
-- Durable handoff: enqueue in the TASK_FINISHED transaction; a later
-- local worker publishes a verified receipt and marks it done atomically.
CREATE TABLE IF NOT EXISTS work_memory_outbox_v1 (
  project TEXT NOT NULL,
  task_id TEXT NOT NULL,
  event_seq INTEGER NOT NULL CHECK(event_seq > 0),
  task_revision INTEGER NOT NULL CHECK(task_revision >= 0),
  state TEXT NOT NULL DEFAULT 'PENDING' CHECK(state IN ('PENDING','DONE')),
  receipt_id TEXT,
  attempt_count INTEGER NOT NULL DEFAULT 0,
  next_attempt REAL NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  PRIMARY KEY(project,task_id,event_seq)
);
CREATE INDEX IF NOT EXISTS work_memory_outbox_v1_pending
  ON work_memory_outbox_v1(project,state,event_seq);
-- Preserve prior projections verbatim on corrective migration; not a recall source.
CREATE TABLE IF NOT EXISTS work_memory_projection_audit_v1 (
  receipt_id TEXT PRIMARY KEY,
  original_digest TEXT NOT NULL,
  decision TEXT NOT NULL,
  last_evidence_seq INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS work_memory_quarantine_v1 (
  receipt_id TEXT NOT NULL,
  original_digest TEXT NOT NULL,
  reason TEXT NOT NULL,
  original_row TEXT NOT NULL,
  original_outbox TEXT,
  PRIMARY KEY(receipt_id,original_digest)
);
