"""Reconcile ambiguous STARTED steps against committed tool receipts."""
import json

from runner.policy import Action
from runner.tools import PayloadMismatch, payload_hash


def pending_action(conn, run_id: str):
    """Return (Action, state) of the first non-COMPLETED step, or None."""
    row = conn.execute(
        "SELECT d.step, d.tool, d.args, s.state FROM steps s "
        "JOIN decisions d USING (run_id, logical_action_id) "
        "WHERE s.run_id=%s AND s.state IN ('PLANNED','STARTED') ORDER BY d.step LIMIT 1",
        (run_id,)).fetchone()
    if row is None:
        return None
    return Action(row[0], row[1], row[2]), row[3]


def reconcile(conn, run_id: str, action: Action) -> dict | None:
    """Return the committed receipt result if the effect happened, else None.

    The tool commits receipt+effect atomically, so receipt present <=> effect present.
    No receipt means the effect did not commit and re-execution is safe. For a real
    external service this check would need its own reconciliation API; if the effect
    cannot be verified, raise rather than guess.
    """
    row = conn.execute(
        "SELECT payload_hash, result FROM tool_receipts WHERE run_id=%s AND logical_action_id=%s",
        (run_id, action.logical_action_id)).fetchone()
    if row is None:
        return None
    if row[0] != payload_hash(action):
        raise PayloadMismatch(action.logical_action_id)
    return row[1]
