"""P4 lifecycle metadata contract; no model text, adapter calls, or DB writes.

Python owns the SQLite transaction. The optional native oracle independently
checks transition/claim/idempotency bindings before any authoritative mutation.
"""
from __future__ import annotations

import hashlib
import json
import os
import subprocess

from .types import encoded

STATES = frozenset(("QUEUED", "RUNNING", "PAUSED", "WAITING_INPUT", "UNKNOWN",
                    "COMPLETED", "FAILED", "CANCELLED"))
TERMINAL = frozenset(("COMPLETED", "FAILED", "CANCELLED"))
COUNTERS = ("revision", "owner_token", "fence")
KEYS = ("id", "project", "session_id", "state", *COUNTERS)
MAX_COUNTER = (1 << 63) - 1


def snapshot(row):
    return {k: row[k] for k in KEYS}


def _identifier(value):
    return (isinstance(value, str) and 1 <= len(value) <= 128
            and value.isascii() and value[0].isalnum()
            and all(c.isalnum() or c in "_.:-" for c in value))


def _counter(value):
    return type(value) is int and 0 <= value <= MAX_COUNTER


def valid_snapshot(row):
    return (isinstance(row, dict) and set(row) == set(KEYS)
            and all(_identifier(row[k]) for k in ("id", "project", "session_id"))
            and isinstance(row["state"], str) and row["state"] in STATES
            and all(_counter(row[k]) for k in COUNTERS))


def _bound(before, after):
    return (valid_snapshot(before) and valid_snapshot(after)
            and all(before[k] == after[k] for k in ("id", "project", "session_id")))


def transition_valid(action, before, after, executor):
    if not _bound(before, after) or not _counter(executor) or executor == 0:
        return False
    old, new = before["state"], after["state"]
    if action == "claim":
        return (old == "QUEUED" and new == "RUNNING"
                and after["owner_token"] == executor
                and after["fence"] == before["fence"] + 1
                and after["revision"] == before["revision"])
    if (before["owner_token"], before["fence"]) != (after["owner_token"], after["fence"]):
        return False
    increment = action in ("stop", "steer")
    if after["revision"] != before["revision"] + int(increment):
        return False
    if action == "stop":
        return old not in TERMINAL and new in {"PAUSED", "CANCELLED", "UNKNOWN"}
    if action == "stop_result":
        return old == "UNKNOWN" and new in {"PAUSED", "CANCELLED", "UNKNOWN"}
    if action == "steer":
        return old in {"RUNNING", "QUEUED", "PAUSED", "WAITING_INPUT"} and new == "QUEUED"
    if action == "resume":
        return old in {"PAUSED", "WAITING_INPUT", "UNKNOWN"} and new in {
            "QUEUED", "UNKNOWN", "FAILED", "WAITING_INPUT"}
    if action == "finish":
        return (old == "RUNNING" and before["owner_token"] == executor
                and new in {"COMPLETED", "FAILED", "PAUSED", "WAITING_INPUT", "UNKNOWN"})
    if action == "recover":
        return old in {"RUNNING", "QUEUED"} and new == "PAUSED"
    if action == "wake":
        return old in {"PAUSED", "UNKNOWN"} and new in {"COMPLETED", "FAILED", "UNKNOWN"}
    return False


def claim_valid(current, claim, project, executor, running, revision):
    return (_bound(current, claim) and _identifier(project) and _counter(executor)
            and executor > 0 and current["project"] == project
            and current["owner_token"] == claim["owner_token"] == executor
            and current["fence"] == claim["fence"] and current["fence"] > 0
            and (not running or current["state"] == "RUNNING")
            and (not revision or current["revision"] == claim["revision"]))


def call_binding(key, task_id, name, args, revision, effect):
    return {"id": key, "task_id": task_id, "name": name, "revision": revision,
            "effect": effect, "args_sha256": hashlib.sha256(args.encode("utf-8")).hexdigest()}


def binding_valid(old, new):
    keys = {"id", "task_id", "name", "revision", "effect", "args_sha256"}
    def valid(b):
        return (isinstance(b, dict) and set(b) == keys
                and all(_identifier(b[k]) for k in keys - {"args_sha256"})
                and isinstance(b["args_sha256"], str) and len(b["args_sha256"]) == 64
                and all(c in "0123456789abcdef" for c in b["args_sha256"]))
    return valid(old) and valid(new) and old == new


def _pairs(items):
    result = {}
    for k, v in items:
        if k in result:
            raise ValueError("duplicate key")
        result[k] = v
    return result


def compare_native(request, expected):
    if os.getenv("RIO_LIFECYCLE_RUST_SHADOW") != "1":
        return
    from work_memory import verify_native_binary
    try:
        wire = encoded(request).encode("utf-8")
        if len(wire) > 16384:
            raise ValueError()
        res = subprocess.run([str(verify_native_binary()), "--lifecycle-v1"],
                             input=wire, capture_output=True, timeout=3, check=False,
                             cwd="/", env={"PATH": "/usr/bin:/bin", "LANG": "C.UTF-8"})
        if res.returncode or len(res.stdout) > 512:
            raise ValueError()
        out = json.loads(res.stdout, object_pairs_hook=_pairs)
        if (not isinstance(out, dict) or set(out) != {"ok", "allowed", "input_sha256"}
                or out["ok"] is not True or out["allowed"] is not expected
                or out["input_sha256"] != hashlib.sha256(wire).hexdigest()):
            raise ValueError()
    except (OSError, subprocess.TimeoutExpired, TypeError, ValueError, UnicodeError) as exc:
        raise ValueError("LIFECYCLE_SHADOW_MISMATCH") from exc


def require_transition(action, before, after, executor):
    allowed = transition_valid(action, before, after, executor)
    compare_native({"kind": "transition", "action": action, "before": before,
                    "after": after, "executor": executor}, allowed)
    if not allowed:
        raise ValueError("INVALID_TASK_TRANSITION")


def require_claim(current, claim, project, executor, running, revision):
    allowed = claim_valid(current, claim, project, executor, running, revision)
    compare_native({"kind": "claim", "current": current, "claim": claim,
                    "project": project, "executor": executor, "running": running,
                    "revision": revision}, allowed)
    if not allowed:
        raise ValueError("TASK_FENCED")


def require_binding(old, new):
    allowed = binding_valid(old, new)
    compare_native({"kind": "idempotency", "old": old, "new": new}, allowed)
    if not allowed:
        raise ValueError("REQUEST_ID_CONFLICT")


def require_approval_binding(old, new):
    # Bind the frozen intent to the exact request and canonical digest again
    # inside the consuming transaction, not just at preview time.
    allowed = binding_valid(old, new)
    compare_native({"kind":"idempotency","old":old,"new":new}, allowed)
    if not allowed:
        raise ValueError("APPROVAL_SCOPE_CHANGED")


def require_outbox_binding(task, event, outbox):
    expected = (valid_snapshot(task) and task["state"] in {"COMPLETED","FAILED"}
                and event["task_id"] == task["id"] and event["session_id"] == task["session_id"]
                and event["state"] == task["state"] and _counter(event["revision"]) and event["revision"] == task["revision"]
                and _counter(event["seq"]) and event["seq"] > 0
                and _counter(outbox["event_seq"]) and _counter(outbox["task_revision"])
                and outbox == {"project":task["project"],"task_id":task["id"],"event_seq":event["seq"],
                               "task_revision":task["revision"],"state":"PENDING"})
    compare_native({"kind":"outbox","task":task,"event":event,"outbox":outbox}, expected)
    if not expected:
        raise ValueError("OUTBOX_BINDING_MISMATCH")
