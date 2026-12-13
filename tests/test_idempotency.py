import uuid

import pytest

from harness import verify
from runner import policy, tools
from runner.db import connect


@pytest.fixture
def conn():
    try:
        c = connect()
    except Exception:
        pytest.skip("PostgreSQL not available (run `docker compose up -d postgres`)")
    yield c
    c.close()


def test_policy_is_deterministic():
    task = policy.make_task(42)
    hist = [{"step": 1, "tool": "create_case", "result": {"priority": task["priority"]}},
            {"step": 2, "tool": "inspect_case", "result": {"priority": task["priority"]}}]
    assert policy.next_action(task, hist) == policy.next_action(task, hist)


def _new_run(conn):
    run_id = f"test-{uuid.uuid4().hex[:8]}"
    conn.execute("INSERT INTO runs (run_id, mode, seed) VALUES (%s,'durable',1)", (run_id,))
    return run_id


def test_same_key_same_payload_one_effect(conn):
    run_id = _new_run(conn)
    a = policy.Action(1, "create_case", {"title": "t", "priority": "low"})
    r1 = tools.call_durable(conn, run_id, a)
    r2 = tools.call_durable(conn, run_id, a)
    assert r1 == r2
    assert verify.duplicate_effects(conn, run_id) == 0
    assert conn.execute("SELECT count(*) FROM cases WHERE run_id=%s", (run_id,)).fetchone()[0] == 1


def test_same_key_different_payload_rejected(conn):
    run_id = _new_run(conn)
    tools.call_durable(conn, run_id, policy.Action(1, "create_case", {"title": "t", "priority": "low"}))
    with pytest.raises(tools.PayloadMismatch):
        tools.call_durable(conn, run_id, policy.Action(1, "create_case", {"title": "t", "priority": "high"}))
