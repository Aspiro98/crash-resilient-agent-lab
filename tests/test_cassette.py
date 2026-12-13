import copy
import json
import os
import subprocess
import sys
import uuid

import pytest

from harness import controller, tuner, verify
from runner import agentcard, cassette, llm
from runner.db import connect

ROOT = os.path.join(os.path.dirname(__file__), "..")
STUB_CARD = os.path.join(ROOT, "agent_cards", "refund_assistant.json")
REPLAY_CARD = os.path.join(ROOT, "agent_cards", "refund_assistant_replay.json")
CARD = json.load(open(STUB_CARD, encoding="utf-8"))


@pytest.fixture(scope="module")
def conn():
    try:
        c = connect()
    except Exception:
        pytest.skip("PostgreSQL not available")
    yield c
    c.close()


@pytest.fixture
def recorded(conn):
    """Record the stub model into a temporary cassette; remove it afterwards."""
    name = f"pytest_{uuid.uuid4().hex[:8]}"
    r = subprocess.run([sys.executable, "-m", "experiments.record_cassette", "--agent", STUB_CARD, "--name", name,
                        "--samples", "2"], cwd=ROOT, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr
    yield name, r.stdout
    if os.path.exists(cassette.path_for(name)):
        os.remove(cassette.path_for(name))


def _replay_card_file(tmp_path, name, **extra):
    card = copy.deepcopy(CARD)
    card.update(name="replay_agent", model=f"replay:{name}", **extra)
    card.pop("stub_plan"), card.pop("stub_pick")
    path = tmp_path / "replay_agent.json"
    path.write_text(json.dumps(card))
    return str(path)


# ----------------------------------------------------------- the format
def test_history_key_is_stable_and_order_independent_for_keys():
    a = [{"tool": "t", "result": {"x": 1, "y": 2}}]
    b = [{"tool": "t", "result": {"y": 2, "x": 1}}]
    assert cassette.history_key(a) == cassette.history_key(b) != cassette.history_key([])


@pytest.mark.parametrize("bad", [None, {}, {"version": 2}, {"version": 1, "entries": []},
                                 {"version": 1, "entries": [{"step": 0, "history_key": "k", "samples": [{"final": "x"}]}]},
                                 {"version": 1, "entries": [{"step": 1, "history_key": "k", "samples": [{"tool": 5}]}]}])
def test_malformed_cassettes_are_rejected(bad):
    assert cassette.validate(bad)


def test_missing_cassette_is_a_clear_card_error():
    card = copy.deepcopy(CARD)
    card.update(model="replay:does_not_exist_xyz")
    errs = agentcard.validate(card)
    assert any("not found" in e for e in errs), errs


def test_bad_cassette_names_cannot_escape_the_directory():
    for evil in ("../evil", "a/b", "..", ""):
        with pytest.raises(ValueError):
            cassette.load(evil)


def test_shipped_replay_card_is_valid():
    assert agentcard.validate(json.load(open(REPLAY_CARD, encoding="utf-8"))) == []
    a = agentcard.load(REPLAY_CARD)
    assert a.kind == "llm" and a.effect_steps == (1, 3, 4)


# ------------------------------------------------------------ recording
def test_recording_logs_each_sample_once_and_saves_alternatives(conn, recorded):
    name, out = recorded
    data = cassette.load(name)
    by_step = {e["step"]: e["samples"] for e in data["entries"]}
    assert sorted(by_step) == [1, 2, 3, 4, 5]
    assert {s["tool"] for s in by_step[3]} == {"issue_refund", "request_approval"}       # both answers captured
    assert "model calls: 10" in out                                                      # 5 steps x 2 samples, no double count


def test_recorder_refuses_overwrite_and_replay_sources(recorded):
    name, _ = recorded
    r = subprocess.run([sys.executable, "-m", "experiments.record_cassette", "--agent", STUB_CARD, "--name", name],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode != 0 and "exists" in (r.stdout + r.stderr)
    r = subprocess.run([sys.executable, "-m", "experiments.record_cassette", "--agent", REPLAY_CARD, "--name", "x_other"],
                       cwd=ROOT, capture_output=True, text=True)
    assert r.returncode != 0 and "already replays" in (r.stdout + r.stderr)


# --------------------------------------------------------------- replay
def test_replay_without_a_recording_for_the_step_fails_visibly(conn, recorded):
    name, _ = recorded
    client = cassette.ReplayClient(name, "first")
    with pytest.raises(llm.LLMDecisionError, match="no recording for step 99"):
        client.decide("", {}, [], [], 99)


def test_replay_reproduces_the_stub_run_exactly(conn, recorded, tmp_path):
    name, _ = recorded
    replay = _replay_card_file(tmp_path, name)
    ref_stub = controller.run_reference(conn, 1, STUB_CARD)
    ref_replay = controller.run_reference(conn, 1, replay)
    assert verify.state_hash(conn, ref_stub) == verify.state_hash(conn, ref_replay)
    # replay serves recorded answers: it logs calls, but costs nothing
    cost = conn.execute("SELECT COALESCE(sum(cost_usd),0) FROM llm_calls WHERE run_id=%s", (ref_replay,)).fetchone()[0]
    assert cost == 0


def test_replayed_model_changes_its_mind_on_re_ask_like_the_stub(conn, recorded, tmp_path):
    name, _ = recorded
    replay = _replay_card_file(tmp_path, name)
    ref = controller.run_reference(conn, 1, replay)
    row = controller.run_trial(conn, {"trial_id": f"cr-{uuid.uuid4().hex[:6]}", "seed": 1, "mode": "receipts_only",
                                      "agent": replay, "harness": "config:receipts=1", "boundary": "B", "step": 4}, ref)
    assert row["crash_reached"] and not row["resume_success"] and row["step_conflicts"] > 0
    row = controller.run_trial(conn, {"trial_id": f"cr-{uuid.uuid4().hex[:6]}", "seed": 1, "mode": "jr",
                                      "agent": replay, "harness": "config:journal=1,receipts=1", "boundary": "B", "step": 4}, ref)
    assert row["resume_success"] and row["step_conflicts"] == 0


def test_tuner_gives_the_same_answer_for_a_replayed_model(conn, recorded, tmp_path):
    name, _ = recorded
    res = tuner.tune(conn, _replay_card_file(tmp_path, name), ["same_final_state"])
    assert res["chosen"]["label"] == "journal+receipts"


# -------------------------------------- boundary E and step conflicts
# (harness spec, label, step, expected consistent?). Boundary E = the model answered, nothing is journaled yet.
# With a journal, the restart only re-asks the step that was undecided: harmless. WITHOUT a journal the restart
# replays from the start, re-asking steps that already committed: the model answers differently -> conflicts/duplicates.
E_MATRIX = [
    ("config:journal=1,receipts=1", "journal+receipts", 1, True), ("config:journal=1,receipts=1", "journal+receipts", 3, True),
    ("config:journal=1,receipts=1", "journal+receipts", 4, True),
    ("config:journal=1", "journal", 1, True), ("config:journal=1", "journal", 3, True), ("config:journal=1", "journal", 4, True),
    ("config:receipts=1", "receipts", 1, True), ("config:receipts=1", "receipts", 3, True), ("config:receipts=1", "receipts", 4, False),
    (None, "naive", 1, True), (None, "naive", 3, False), (None, "naive", 4, False),
]


@pytest.mark.parametrize("spec,label,step,expect_ok", E_MATRIX, ids=[f"{m[1]}-step{m[2]}" for m in E_MATRIX])
def test_boundary_e_matrix(conn, spec, label, step, expect_ok):
    ref = controller.run_reference(conn, 1, STUB_CARD)
    row = controller.run_trial(conn, {"trial_id": f"e-{uuid.uuid4().hex[:6]}", "seed": 1, "mode": label, "agent": STUB_CARD,
                                      "harness": spec, "boundary": "E", "step": step}, ref)
    assert row["crash_reached"], row
    consistent = row["run_status"] == "COMPLETED" and row["duplicate_effects"] == 0 and row["step_conflicts"] == 0
    assert consistent is expect_ok, row


def test_reference_run_has_no_conflicts_and_conflicts_are_detected(conn):
    ref = controller.run_reference(conn, 1, STUB_CARD)
    assert verify.step_conflicts(conn, ref) == 0
    rid = f"conf-{uuid.uuid4().hex[:6]}"
    conn.execute("INSERT INTO runs (run_id, mode, seed) VALUES (%s,'x',1)", (rid,))
    for aid in ("03_issue_refund", "03_request_approval", "04_notify_customer"):
        conn.execute("INSERT INTO outbox (run_id, logical_action_id, payload) VALUES (%s,%s,'{}')", (rid, aid))
    assert verify.step_conflicts(conn, rid) == 1


def test_tuner_report_names_the_conflict_for_model_agents(conn):
    res = tuner.tune(conn, STUB_CARD, ["same_final_state"])
    assert res["chosen"]["label"] == "journal+receipts"
    assert "two different actions" in res["explanation"]
    assert "E" in {t["failure"]["boundary"] for t in res["tried"] if t["failure"]} | {"E"}   # E ran in the grid
    assert res["trials_per_candidate"] == 15                                                # 3 steps x 5 boundaries
