import uuid

import pytest

from harness import controller
from runner.db import connect


@pytest.fixture(scope="module")
def conn():
    try:
        c = connect()
    except Exception:
        pytest.skip("PostgreSQL not available")
    yield c
    c.close()


@pytest.mark.parametrize("mode", ["naive", "durable"])
def test_same_scenario_is_replayable(conn, mode):
    """Isolation: replaying seed+boundary+step+mode under fresh run_ids gives equivalent results."""
    seed = 11
    ref = controller.run_reference(conn, seed)
    rows = [controller.run_trial(
        conn, {"trial_id": f"rp-{uuid.uuid4().hex[:6]}", "seed": seed, "mode": mode,
               "boundary": "B", "step": 4}, ref) for _ in range(2)]
    keys = ("final_state_hash", "duplicate_effects", "missing_effects", "resume_success", "logical_action_id")
    assert all(r["crash_reached"] for r in rows)
    assert [rows[0][k] for k in keys] == [rows[1][k] for k in keys]


@pytest.mark.parametrize("boundary", list("ABCD"))
@pytest.mark.parametrize("step", [1, 3, 4, 5])
def test_durable_recovers_at_every_boundary(conn, boundary, step):
    seed = 7
    ref = controller.run_reference(conn, seed)
    row = controller.run_trial(
        conn, {"trial_id": f"t-{uuid.uuid4().hex[:6]}", "seed": seed, "mode": "durable",
               "boundary": boundary, "step": step}, ref)
    assert row["crash_reached"], "crash hook was never hit"
    assert row["duplicate_effects"] == 0
    assert row["resume_success"], row
