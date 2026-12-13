import uuid

import pytest

from harness import controller
from runner import agents
from runner.db import connect
from runner.harness import load_harness

CUSTOM = "examples.checkpoint_only_harness:CheckpointOnlyHarness"


@pytest.fixture(scope="module")
def conn():
    try:
        c = connect()
    except Exception:
        pytest.skip("PostgreSQL not available")
    yield c
    c.close()


def _trial(conn, agent, mode, boundary, step, harness=None, seed=7):
    ref = controller.run_reference(conn, seed, agent)
    return controller.run_trial(conn, {
        "trial_id": f"p-{uuid.uuid4().hex[:6]}", "seed": seed, "mode": mode, "agent": agent,
        "harness": harness, "boundary": boundary, "step": step}, ref)


def test_harness_loader():
    assert load_harness("durable").run and load_harness("naive").run
    assert load_harness(CUSTOM).run
    with pytest.raises(SystemExit):
        load_harness("nonsense")
    with pytest.raises(SystemExit):
        load_harness("examples.checkpoint_only_harness:Missing")


def test_agent_registry():
    assert {"support_case", "refund_bot"} <= set(agents.AGENTS)
    with pytest.raises(SystemExit):
        agents.get("nope")


@pytest.mark.parametrize("boundary", list("ABCD"))
@pytest.mark.parametrize("step", [1, 3, 4, 5])
def test_refund_bot_durable_recovers(conn, boundary, step):
    row = _trial(conn, "refund_bot", "durable", boundary, step)
    assert row["crash_reached"] and row["duplicate_effects"] == 0 and row["resume_success"], row


def test_refund_bot_naive_double_pays_after_late_crash(conn):
    # seed 7 -> small amount -> issue_refund at step 3; crash at B of step 5 replays the whole task
    row = _trial(conn, "refund_bot", "naive", "B", 5)
    assert row["crash_reached"] and row["duplicate_effects"] > 0 and not row["resume_success"]


@pytest.mark.parametrize("boundary,expect_ok", [("A", True), ("B", False), ("C", True), ("D", True)])
def test_custom_checkpoint_only_harness_is_graded(conn, boundary, expect_ok):
    """A journal without receipts survives every boundary except 'after commit, before checkpoint'."""
    row = _trial(conn, "support_case", "checkpoint_only", boundary, 4, harness=CUSTOM)
    assert row["crash_reached"]
    assert row["resume_success"] is expect_ok, row
    assert (row["duplicate_effects"] == 0) is expect_ok
