"""Agent registry.

An Agent is the thing being crash-tested: a deterministic policy (what to do next, given persisted
observations) plus the local effects its tools perform. Harnesses (runner/harness.py) execute agents.
Effects must go to the shared stores (cases / outbox / credit_ledger) so the verifier can read them.
"""
import random
from dataclasses import dataclass
from typing import Callable

from runner import policy, tools
from runner.policy import Action


@dataclass(frozen=True)
class Agent:
    name: str
    description: str
    make_task: Callable[[int], dict]
    next_action: Callable[[dict, list], "Action | None"]
    apply_effect: Callable            # (cursor, run_id, action) -> observation dict
    effect_steps: tuple               # steps that have a real effect (valid crash targets)
    step_labels: tuple = ()           # human-readable name per step (UI / reports)
    task_fields: dict = None          # inputs a user may set for a real run: {field: {kind, options|suggestions}}
    kind: str = "scripted"            # 'scripted' (fixed rules) or 'llm' (a model chooses the next action)


# ------------------------------------------------------------ refund_bot
def _refund_task(seed: int) -> dict:
    return {"seed": seed, "amount": random.Random(seed).choice([20, 35, 200, 500])}


def _refund_next(task: dict, history: list) -> "Action | None":
    n = len(history)
    if n == 0:
        return Action(1, "open_ticket", {"amount": task["amount"]})
    if n == 1:
        return Action(2, "inspect_ticket", {})
    small = history[1]["result"]["amount"] <= 50        # branch on a persisted observation
    if n == 2:
        return Action(3, "issue_refund" if small else "request_approval", {"amount": history[1]["result"]["amount"]})
    if n == 3:
        return Action(4, "notify_customer", {"branch": history[2]["tool"]})
    if n == 4:
        return Action(5, "close_ticket", {})
    return None


def _refund_effect(cur, run_id: str, action: Action) -> dict:
    aid, a = action.logical_action_id, action.args
    if action.tool == "open_ticket":
        tools._insert(cur, "cases", run_id, aid, {"kind": "ticket", "amount": a["amount"]})
        return {"amount": a["amount"]}
    if action.tool == "inspect_ticket":                  # read-only
        cur.execute("SELECT (payload->>'amount')::int FROM cases WHERE run_id=%s "
                    "AND payload->>'kind'='ticket' ORDER BY id LIMIT 1", (run_id,))
        return {"amount": cur.fetchone()[0]}
    if action.tool == "issue_refund":                    # money moves: duplicates here = paid twice
        tools._insert(cur, "credit_ledger", run_id, aid, {"refund": a["amount"]})
    elif action.tool == "request_approval":
        tools._insert(cur, "outbox", run_id, aid, {"to": "approver@example.invalid", "amount": a["amount"]})
    elif action.tool == "notify_customer":
        tools._insert(cur, "outbox", run_id, aid, {"to": "customer@example.invalid", "branch": a["branch"]})
    elif action.tool == "close_ticket":
        tools._insert(cur, "cases", run_id, aid, {"kind": "closure"})
    else:
        raise ValueError(f"unknown tool {action.tool}")
    return {"ok": True}


AGENTS = {
    "support_case": Agent(
        "support_case",
        "Creates a support case, inspects it, escalates or summarizes, queues a notification, reserves a credit.",
        policy.make_task, policy.next_action, tools.apply_effect, (1, 3, 4, 5),
        ("create_case", "inspect_case", "escalate / write_summary", "queue_notification", "reserve_credit"),
        {"priority": {"kind": "choice", "options": ["high", "low"]}}),
    "refund_bot": Agent(
        "refund_bot",
        "Opens a ticket, then refunds directly (small amounts) or requests approval (large), notifies the customer, closes the ticket.",
        _refund_task, _refund_next, _refund_effect, (1, 3, 4, 5),
        ("open_ticket", "inspect_ticket", "issue_refund / request_approval", "notify_customer", "close_ticket"),
        {"amount": {"kind": "number", "suggestions": [20, 35, 200, 500]}}),
}


def get(name: str) -> Agent:
    """A built-in agent name, or the path of an agent card (.json); see runner/agentcard.py."""
    if name in AGENTS:
        return AGENTS[name]
    if name.endswith(".json"):
        from runner import agentcard            # lazy: agentcard imports this module
        return agentcard.load(name)
    raise SystemExit(f"unknown agent {name!r}; available: {', '.join(AGENTS)} (or a path to a .json agent card)")
