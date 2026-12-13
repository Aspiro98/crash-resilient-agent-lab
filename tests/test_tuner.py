import pytest

from harness import controller, tuner
from runner.db import connect
from runner.harness import config_spec, load_harness, parse_config


@pytest.fixture(scope="module")
def conn():
    try:
        c = connect()
    except Exception:
        pytest.skip("PostgreSQL not available")
    yield c
    c.close()


def test_candidates_are_simplest_first_and_skip_meaningless_combos():
    cs = tuner.candidates()
    assert cs[0] == {"journal": False, "receipts": False, "reconcile": False}
    assert [sum(c.values()) for c in cs] == sorted(sum(c.values()) for c in cs)
    assert all(not (c["reconcile"] and not c["journal"]) for c in cs) and len(cs) == 6


def test_unknown_requirement_is_rejected(conn):
    with pytest.raises(ValueError):
        tuner.tune(conn, "support_case", ["be_nice"])


@pytest.mark.parametrize("opts,expect_ok", [
    ({"journal": 0, "receipts": 0}, False),   # nothing: repeats everything
    ({"journal": 1, "receipts": 0}, False),   # journal alone: duplicates after commit-before-checkpoint
    ({"journal": 0, "receipts": 1}, True),    # receipts alone work for a deterministic agent
    ({"journal": 1, "receipts": 1}, True),
    ({"journal": 1, "receipts": 1, "reconcile": 1}, True),
])
def test_switch_harness_at_the_ambiguous_boundary(conn, opts, expect_ok):
    spec = config_spec(parse_config(opts))
    ref = controller.run_reference(conn, 7, "refund_bot")
    row = controller.run_trial(conn, {"trial_id": f"sw-{abs(hash(spec)) % 10**6}", "seed": 7, "mode": "sw",
                                      "agent": "refund_bot", "harness": spec, "boundary": "B", "step": 4}, ref)
    assert row["crash_reached"] and row["resume_success"] is expect_ok, row


def test_tuner_picks_receipts_and_explains_why_others_fail(conn):
    events = []
    res = tuner.tune(conn, "refund_bot", ["same_final_state"], on_event=events.append)
    assert res["chosen"]["label"] == "receipts"
    assert [t["label"] for t in res["tried"]] == ["no-protection", "receipts"]
    assert res["tried"][0]["failure"]["boundary"] == "B"
    assert "deterministic" in res["explanation"]                       # honest caveat about the journal
    assert events[0]["event"] == "tune_start" and events[-1]["event"] == "tune_done"
    assert len(res["seeds"]) >= 2                                      # covers both branches of the agent


def test_tuner_works_on_a_card_agent(conn):
    import os
    card = os.path.join(os.path.dirname(__file__), "..", "agent_cards", "gift_card_bot.json")
    res = tuner.tune(conn, card, ["no_duplicate_effects", "no_lost_work"])
    assert res["chosen"] and res["chosen"]["options"]["receipts"]
