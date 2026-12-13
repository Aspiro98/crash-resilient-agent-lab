import json
import os
import time

import psycopg

from harness.crash_hooks import crash_point
from runner import agents, policy, recovery, tools
from runner.db import log

MAX_TOOL_RETRIES = 3


def _pause() -> None:
    """Optional per-step delay so a human can watch the run (UI only; 0 in experiments)."""
    delay = float(os.environ.get("LAB_STEP_DELAY", "0") or 0)
    if delay > 0:
        time.sleep(delay)


def _retry(fn):
    """Bounded retries for transient DB errors; then surface the error."""
    for attempt in range(1, MAX_TOOL_RETRIES + 1):
        try:
            return fn()
        except psycopg.OperationalError:
            if attempt == MAX_TOOL_RETRIES:
                raise
            time.sleep(0.2 * attempt)


# ---------------------------------------------------------------- naive mode
def run_naive(conn, run_id: str, task: dict, agent=None, receipts: bool = False) -> None:
    """All progress lives in memory; a restart re-runs the task from the beginning.

    With receipts=True the tools use idempotency receipts, so re-running from the start returns the
    stored result of every action that already happened instead of repeating it.
    """
    agent = agent or agents.get("support_case")
    history: list[dict] = []
    while (action := agent.next_action(task, history)) is not None:
        aid = action.logical_action_id
        crash_point("E", action.step, aid)          # decided, nothing recorded or executed yet
        crash_point("A", action.step, aid)
        call = tools.call_durable if receipts else tools.call_naive
        result = call(conn, run_id, action, agent.apply_effect)
        log("effect_committed", run_id=run_id, action=aid)
        crash_point("B", action.step, aid)
        history.append({"step": action.step, "tool": action.tool, "result": result})
        crash_point("C", action.step, aid)          # in-memory "checkpoint" only
        _pause()


# -------------------------------------------------------------- durable mode
def _load_history(conn, run_id: str) -> list[dict]:
    rows = conn.execute(
        "SELECT d.step, d.tool, s.result FROM steps s JOIN decisions d USING (run_id, logical_action_id) "
        "WHERE s.run_id=%s AND s.state='COMPLETED' ORDER BY d.step", (run_id,)).fetchall()
    return [{"step": r[0], "tool": r[1], "result": r[2]} for r in rows]


def _persist_plan(conn, run_id: str, action: policy.Action, observation: dict) -> None:
    with conn.transaction():                          # decision + PLANNED step, atomically
        conn.execute(
            "INSERT INTO decisions (run_id, logical_action_id, step, tool, args, observation) "
            "VALUES (%s,%s,%s,%s,%s::jsonb,%s::jsonb) ON CONFLICT DO NOTHING",
            (run_id, action.logical_action_id, action.step, action.tool,
             json.dumps(action.args), json.dumps(observation)))
        conn.execute(
            "INSERT INTO steps (run_id, logical_action_id, state) VALUES (%s,%s,'PLANNED') "
            "ON CONFLICT DO NOTHING", (run_id, action.logical_action_id))


def _set_state(conn, run_id, aid, state, result=None, bump=False) -> None:
    log("step_state", run_id=run_id, action=aid, state=state)
    conn.execute(
        "UPDATE steps SET state=%s, result=COALESCE(%s::jsonb, result), attempts=attempts+%s, "
        "updated_at=now() WHERE run_id=%s AND logical_action_id=%s",
        (state, json.dumps(result) if result is not None else None, 1 if bump else 0, run_id, aid))


def run_durable(conn, run_id: str, task: dict, agent=None) -> None:
    run_journaled(conn, run_id, task, agent, receipts=True, reconcile=True)


def run_journaled(conn, run_id: str, task: dict, agent=None, receipts: bool = True, reconcile: bool = True) -> None:
    """Journal decisions and step state; optionally use receipts and reconcile STARTED steps on restart."""
    agent = agent or agents.get("support_case")
    call = tools.call_durable if receipts else tools.call_naive
    while True:
        pending = recovery.pending_action(conn, run_id)
        if pending:
            action, state = pending
            aid = action.logical_action_id
            if state == "STARTED" and reconcile:      # ambiguous: did the effect commit?
                receipt = recovery.reconcile(conn, run_id, action)
                if receipt is not None:
                    log("reconciled", run_id=run_id, action=aid, outcome="receipt_found_mark_completed")
                    _set_state(conn, run_id, aid, "COMPLETED", receipt)
                    continue
                log("reconciled", run_id=run_id, action=aid, outcome="no_receipt_reexecute")
        else:
            history = _load_history(conn, run_id)
            action = agent.next_action(task, history)
            if action is None:
                return
            crash_point("E", action.step, action.logical_action_id)   # decided, not yet journaled
            observation = history[-1]["result"] if history else {}
            _persist_plan(conn, run_id, action, observation)
            aid = action.logical_action_id

        _set_state(conn, run_id, aid, "STARTED", bump=True)
        crash_point("A", action.step, aid)
        try:
            result = _retry(lambda: call(conn, run_id, action, agent.apply_effect))
        except tools.PayloadMismatch:
            _set_state(conn, run_id, aid, "FAILED")
            raise
        log("effect_committed", run_id=run_id, action=aid)
        crash_point("B", action.step, aid)
        _set_state(conn, run_id, aid, "COMPLETED", result)
        crash_point("C", action.step, aid)
        _pause()
