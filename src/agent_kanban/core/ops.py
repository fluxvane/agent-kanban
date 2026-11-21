"""Idempotency: op_id is scoped per user, serialized with an advisory lock and replayed from the `ops` table."""

import json
import random

from agent_kanban import core as _k  # test seams, see core/__init__.py
from agent_kanban.auth import authz
from agent_kanban.core._base import OPS_TTL_SECS


def _scope_op(op_id):
    """Idempotency keys are per user: one user can neither replay nor probe another's op_id."""
    if op_id is not None and not isinstance(op_id, str):
        raise ValueError("op_id must be a string")
    uid = authz.stamp()
    return op_id if not op_id or uid is None else f"u{uid}:{op_id}"


def _op_stmts(op_id):
    """Batch prefix for an idempotent call: serialize concurrent callers with the same op_id
    (they used to be serialized by BEGIN IMMEDIATE), then read the stored result."""
    if not op_id:
        return []
    return [
        ("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (op_id,)),
        ("SELECT result, op_type FROM ops WHERE op_id=%s", (op_id,)),
    ]


def _op_replay(curs, op_id, op_type):
    """Return (hit, result) from the cursors of a batch that began with _op_stmts: hit=True
    means a stored result exists for op_id. An op_id stored by a different operation raises
    instead of replaying the wrong result. Rows with op_type '' (pre-v5 writes)
    still replay, so a retry that straddles the upgrade is not executed twice."""
    if not op_id:
        return False, None
    row = curs[1].fetchone()
    if row:
        if row["op_type"] and row["op_type"] != op_type:
            raise ValueError(f"op_id {op_id!r} was already used by a different operation ({row['op_type']})")
        result = json.loads(row["result"]) if row["result"] is not None else None
        if isinstance(result, dict) and result.get("board") and authz.effective().kind != "system":
            authz.require(result["board"], "read")  # a stored result is data of that board: not for someone who lost it
        return True, result
    return False, None


def _store_op_stmts(op_id, result, op_type):
    if not op_id:
        return []
    stmts = [
        (
            "INSERT INTO ops(op_id, result, ts, op_type) VALUES(%s,%s,%s,%s) ON CONFLICT (op_id) DO UPDATE "
            "SET result=excluded.result, ts=excluded.ts, op_type=excluded.op_type",
            (op_id, json.dumps(result, ensure_ascii=False, default=str), _k._now(), op_type),
        )
    ]
    if random.random() < 0.1:  # opportunistic TTL cleanup, no dedicated background job needed
        stmts.append(("DELETE FROM ops WHERE ts < %s", (_k._now() - OPS_TTL_SECS,)))
    return stmts
