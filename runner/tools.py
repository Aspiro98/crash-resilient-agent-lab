"""Fake local tools. Effects only touch local PostgreSQL tables."""
import hashlib
import json

from harness.crash_hooks import crash_point
from runner.policy import Action

EFFECT_TABLE = {
    "create_case": "cases",
    "write_summary": "cases",
    "escalate": "cases",
    "queue_notification": "outbox",
    "reserve_credit": "credit_ledger",
}


class PayloadMismatch(Exception):
    """Same idempotency key reused with different arguments."""


def payload_hash(action: Action) -> str:
    blob = json.dumps({"tool": action.tool, "args": action.args}, sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()


def _insert(cur, table: str, run_id: str, aid: str, payload: dict) -> None:
    cur.execute(  # table name comes from the constant EFFECT_TABLE, never from input
        f"INSERT INTO {table} (run_id, logical_action_id, payload) VALUES (%s, %s, %s::jsonb)",
        (run_id, aid, json.dumps(payload)),
    )


def apply_effect(cur, run_id: str, action: Action) -> dict:
    """Perform the tool's local effect on an open transaction; return its observation."""
    aid, a = action.logical_action_id, action.args
    if action.tool == "create_case":
        _insert(cur, "cases", run_id, aid, {"kind": "case", "title": a["title"], "priority": a["priority"]})
        return {"priority": a["priority"]}
    if action.tool == "inspect_case":                      # read-only
        cur.execute(
            "SELECT payload->>'priority' FROM cases WHERE run_id=%s AND payload->>'kind'='case' "
            "ORDER BY id LIMIT 1", (run_id,))
        return {"priority": cur.fetchone()[0]}
    if action.tool == "write_summary":
        _insert(cur, "cases", run_id, aid, {"kind": "summary", "text": "routine case summary"})
    elif action.tool == "escalate":
        _insert(cur, "cases", run_id, aid, {"kind": "escalation", "level": "L2"})
    elif action.tool == "queue_notification":
        _insert(cur, "outbox", run_id, aid, {"to": "ops@example.invalid", "branch": a["branch"]})
    elif action.tool == "reserve_credit":
        _insert(cur, "credit_ledger", run_id, aid, {"amount": a["amount"]})
    else:
        raise ValueError(f"unknown tool {action.tool}")
    return {"ok": True}


def call_naive(conn, run_id: str, action: Action, apply=None) -> dict:
    """Naive tool: no receipt, no dedup. Repeated calls repeat the effect."""
    with conn.transaction():
        with conn.cursor() as cur:
            result = (apply or apply_effect)(cur, run_id, action)
            crash_point("D", action.step, action.logical_action_id)
    return result


def call_durable(conn, run_id: str, action: Action, apply=None) -> dict:
    """Receipt + effect commit atomically; a retry returns the original receipt."""
    aid, h = action.logical_action_id, payload_hash(action)
    with conn.transaction():
        with conn.cursor() as cur:
            cur.execute(
                "INSERT INTO tool_receipts (run_id, logical_action_id, payload_hash) "
                "VALUES (%s, %s, %s) ON CONFLICT (run_id, logical_action_id) DO NOTHING RETURNING 1",
                (run_id, aid, h))
            if cur.fetchone() is not None:                  # we own the key: do the effect
                result = (apply or apply_effect)(cur, run_id, action)
                cur.execute(
                    "UPDATE tool_receipts SET result=%s::jsonb WHERE run_id=%s AND logical_action_id=%s",
                    (json.dumps(result), run_id, aid))
                crash_point("D", action.step, aid)
                return result
            cur.execute(
                "SELECT payload_hash, result FROM tool_receipts WHERE run_id=%s AND logical_action_id=%s",
                (run_id, aid))
            stored_hash, result = cur.fetchone()
            if stored_hash != h:
                raise PayloadMismatch(f"{aid}: key reused with different payload")
            return result
