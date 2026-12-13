import copy
import json
import os
import threading
import time
import urllib.error
import urllib.request
import uuid
from http.server import ThreadingHTTPServer

import pytest

from harness import controller, tuner
from runner import agentcard, llm, llmagent
from runner.db import connect
from ui import server

CARD_PATH = os.path.join(os.path.dirname(__file__), "..", "agent_cards", "refund_assistant.json")
CARD = json.load(open(CARD_PATH, encoding="utf-8"))


@pytest.fixture(scope="module")
def conn():
    try:
        c = connect()
    except Exception:
        pytest.skip("PostgreSQL not available")
    yield c
    c.close()


def _trial(conn, mode, harness, boundary, step, seed=1):
    ref = controller.run_reference(conn, seed, CARD_PATH)
    return controller.run_trial(conn, {
        "trial_id": f"l-{uuid.uuid4().hex[:6]}", "seed": seed, "mode": mode, "agent": CARD_PATH,
        "harness": harness, "boundary": boundary, "step": step}, ref)


def _asks_per_step(conn, run_id):
    return dict(conn.execute("SELECT step, count(*) FROM llm_calls WHERE run_id=%s GROUP BY step", (run_id,)).fetchall())


# ------------------------------------------------------------ validation
def test_example_llm_card_is_valid_and_builds():
    assert agentcard.validate(CARD) == []
    a = agentcard.build(CARD)
    assert a.kind == "llm" and a.effect_steps == (1, 3, 4) and a.step_labels[2] == "issue_refund"
    assert a.task_fields["request"]["kind"] == "text"


@pytest.mark.parametrize("mutate,expected", [
    (lambda c: c.update(model="claude-sonnet-5-5"), "must be 'stub:plan'"),
    (lambda c: c.pop("instructions"), "instructions"),
    (lambda c: c.update(instructions="   "), "instructions"),
    (lambda c: c.update(max_steps=1), "max_steps"),
    (lambda c: c.update(stub_pick="chaos"), "stub_pick"),
    (lambda c: c["tools"][0].update(tool="finish"), "built in"),
    (lambda c: c["tools"][1].update(tool="open_ticket"), "used twice"),
    (lambda c: c["tools"][0].update(store="users"), "store"),
    (lambda c: c["tools"][0]["params"].update(amount="boolean"), "params"),
    (lambda c: c["stub_plan"][0][0].update(tool="ghost"), "stub_plan[1][1]"),
    (lambda c: c["stub_plan"][0][0]["args"].update(extra=1), "arguments must be exactly"),
    (lambda c: c["stub_plan"][0][0]["args"].update(amount="lots"), "must be a number"),
    (lambda c: c["stub_plan"][4].append({"final": "x", "tool": "open_ticket"}), "stub_plan[5][2]"),
    (lambda c: c.update(tools=[t for t in c["tools"] if "read" in t]), "at least one tool must have an effect"),
    (lambda c: c.update(task={"request": []}), "task"),
])
def test_invalid_llm_cards_rejected(mutate, expected):
    card = copy.deepcopy(CARD)
    mutate(card)
    errs = agentcard.validate(card)
    assert errs and any(expected in e for e in errs), errs


# ---------------------------------------------- the model's output is untrusted
def test_unknown_tool_from_the_model_is_refused():
    card = copy.deepcopy(CARD)
    card["stub_plan"][0] = [{"tool": "drop_all_tables", "args": {}}]          # bypass validate on purpose
    a = llmagent.build(card)
    with pytest.raises(llm.LLMDecisionError, match="unknown tool"):
        a.next_action(a.make_task(1), [])


def test_bad_arguments_from_the_model_are_refused():
    card = copy.deepcopy(CARD)
    card["stub_plan"][0] = [{"tool": "open_ticket", "args": {"amount": "twenty"}}]
    a = llmagent.build(card)
    with pytest.raises(llm.LLMDecisionError, match="must be a number"):
        a.next_action(a.make_task(1), [])


def test_step_limit_forces_a_clean_finish():
    card = copy.deepcopy(CARD)
    card["max_steps"] = 2
    a = llmagent.build(card)
    hist = [{"step": 1, "tool": "open_ticket", "result": {"amount": 20}}]
    act = a.next_action(a.make_task(1), hist)
    assert act.tool == "finish" and "step limit" in act.args["message"]
    assert a.next_action(a.make_task(1), hist + [{"step": 2, "tool": "finish", "result": {}}]) is None


# ---------------------------------------- what the journal buys (the point)
def test_model_calls_are_logged(conn):
    ref = controller.run_reference(conn, 1, CARD_PATH)
    rows = conn.execute("SELECT step, prompt_tokens, completion_tokens, model FROM llm_calls WHERE run_id=%s ORDER BY step",
                        (ref,)).fetchall()
    assert [r[0] for r in rows] == [1, 2, 3, 4, 5] and all(r[3] == "stub:plan" and r[2] > 0 for r in rows)


@pytest.mark.parametrize("boundary", list("ABCD"))
@pytest.mark.parametrize("step", [1, 3, 4])
def test_journal_plus_receipts_recovers_and_never_re_asks_the_model(conn, boundary, step):
    row = _trial(conn, "journal+receipts", "config:journal=1,receipts=1,reconcile=0", boundary, step)
    assert row["crash_reached"] and row["resume_success"] and row["duplicate_effects"] == 0, row
    assert set(_asks_per_step(conn, row["run_id"]).values()) == {1}      # each decision was asked once, then reused


def test_receipts_only_fails_because_the_model_changes_its_mind(conn):
    row = _trial(conn, "receipts_only", "config:receipts=1", "B", 4)
    assert row["crash_reached"] and not row["resume_success"], row       # replay re-asked and got a different answer
    assert max(_asks_per_step(conn, row["run_id"]).values()) >= 2


def test_journal_only_fails_on_duplicates_not_on_the_model(conn):
    row = _trial(conn, "journal_only", "config:journal=1", "B", 4)
    assert row["crash_reached"] and row["duplicate_effects"] > 0 and not row["resume_success"], row
    assert set(_asks_per_step(conn, row["run_id"]).values()) == {1}      # decisions reused; the gap is missing receipts


def test_tuner_now_requires_the_journal(conn):
    res = tuner.tune(conn, CARD_PATH, ["same_final_state"])
    assert res["chosen"]["options"]["journal"] and res["chosen"]["options"]["receipts"]
    failed = {t["label"] for t in res["tried"] if not t["passed"]}
    assert {"no-protection", "receipts", "journal"} <= failed            # each simpler candidate is rejected
    assert "deterministic" not in res["explanation"]                      # the old caveat no longer applies


# ----------------------------------------------------------- UI / real runs
@pytest.fixture(scope="module")
def ui():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def _post(base, path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def test_ui_lists_llm_agent_and_runs_it_with_a_typed_request(ui):
    meta = json.load(urllib.request.urlopen(ui + "/api/meta"))
    entry = next(a for a in meta["agents"] if a["id"] == "card:refund_assistant")
    assert entry["kind"] == "llm" and entry["task_fields"]["request"]["kind"] == "text"
    status, data = _post(ui, "/api/runs", {"agent": "card:refund_assistant", "harness": "durable", "delay": 0,
                                           "inputs": {"request": "Please refund my order"}})
    assert status == 200
    for _ in range(120):
        r = json.load(urllib.request.urlopen(f"{ui}/api/events?job={data['job']}&since=0"))
        if r["done"]:
            break
        time.sleep(0.5)
    assert [e for e in r["events"] if e["event"] == "run_done"][0]["exit_code"] == 0
    hist = [h for h in json.load(urllib.request.urlopen(ui + "/api/history"))["runs"] if h["run_id"] == data["run_id"]]
    assert hist and hist[0]["task"]["request"] == "Please refund my order"


@pytest.mark.parametrize("bad", [123, "x" * 2001, "bell"])
def test_ui_rejects_bad_text_inputs(ui, bad):
    assert _post(ui, "/api/runs", {"agent": "card:refund_assistant", "harness": "durable",
                                   "inputs": {"request": bad}})[0] == 400
