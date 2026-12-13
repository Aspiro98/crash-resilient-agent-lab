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

from harness import controller
from runner import agentcard
from runner.db import connect
from ui import server

CARD_PATH = os.path.join(os.path.dirname(__file__), "..", "agent_cards", "gift_card_bot.json")
CARD = json.load(open(CARD_PATH, encoding="utf-8"))


@pytest.fixture(scope="module")
def conn():
    try:
        c = connect()
    except Exception:
        pytest.skip("PostgreSQL not available")
    yield c
    c.close()


# ------------------------------------------------------------ validation
def test_example_card_is_valid():
    assert agentcard.validate(CARD) == []


@pytest.mark.parametrize("mutate,expected", [
    (lambda c: c.update(name="Bad Name"), "name"),
    (lambda c: c["steps"][0].update(store="users"), "store"),
    (lambda c: c["steps"][0]["payload"].update(value="$task.nope"), "not a field declared"),
    (lambda c: c["steps"][1]["read"].update(fields=[]), "read"),
    (lambda c: c["steps"][3]["payload"].update(path="$step9.tool"), "EARLIER step"),
    (lambda c: c["steps"][3]["payload"].update(path="$step2.nothing"), "no field"),
    (lambda c: c["steps"][4].update(tool="open_request"), "used twice"),
    (lambda c: c["steps"][2]["choose"]["when"].update(op="**"), "choose"),
    (lambda c: c.update(steps=c["steps"][:1]), "steps"),
])
def test_invalid_cards_are_rejected_with_clear_errors(mutate, expected):
    card = copy.deepcopy(CARD)
    mutate(card)
    errs = agentcard.validate(card)
    assert errs and any(expected in e for e in errs), errs


def test_card_agent_branches_on_observation():
    a = agentcard.build(CARD)
    small = a.make_task(0)       # find seeds hitting both branches
    tools_seen = set()
    for seed in range(40):
        task, hist = a.make_task(seed), []
        while (act := a.next_action(task, hist)) is not None:
            result = {"value": task["value"]} if act.tool in ("open_request", "inspect_request") else dict(act.args)
            hist.append({"step": act.step, "tool": act.tool, "result": result})
        tools_seen |= {h["tool"] for h in hist}
    assert {"issue_gift_card", "request_approval"} <= tools_seen
    assert a.effect_steps == (1, 3, 4, 5) and a.name == "gift_card_bot"


# ----------------------------------------------- card agent under the lab
@pytest.mark.parametrize("boundary", list("ABCD"))
def test_card_agent_durable_recovers_naive_does_not(conn, boundary):
    def trial(mode):
        ref = controller.run_reference(conn, 7, CARD_PATH)
        return controller.run_trial(conn, {"trial_id": f"c-{uuid.uuid4().hex[:6]}", "seed": 7, "mode": mode,
                                           "agent": CARD_PATH, "boundary": boundary, "step": 4}, ref)
    d = trial("durable")
    assert d["crash_reached"] and d["resume_success"] and d["duplicate_effects"] == 0
    n = trial("naive")
    # naive restarts from step 1, so steps 1 and 3 (already committed) repeat whatever the boundary
    assert n["crash_reached"] and n["duplicate_effects"] > 0 and not n["resume_success"]


# ------------------------------------------------------------------- UI
@pytest.fixture(scope="module")
def ui():
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)        # free port: never clashes with a running UI
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()


def _post(base, body, headers=None, raw=None):
    req = urllib.request.Request(base + "/api/run", data=raw if raw is not None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **(headers or {})}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def test_ui_meta_lists_agents_and_only_allowlisted_harnesses(ui):
    meta = json.load(urllib.request.urlopen(ui + "/api/meta"))
    assert {"support_case", "refund_bot", "card:gift_card_bot"} <= {a["id"] for a in meta["agents"]}
    assert {h["label"] for h in meta["harnesses"]} == {"naive", "durable", "checkpoint_only"}


def test_ui_rejects_bad_input_and_unsafe_requests(ui):
    ok = {"agent": "support_case", "seed": 7, "boundary": "B", "step": 4, "harnesses": ["durable"]}
    assert _post(ui, {**ok, "boundary": "Z"})[0] == 400
    assert _post(ui, {**ok, "step": 2})[0] == 400                          # step 2 is read-only
    assert _post(ui, {**ok, "harnesses": ["os.system:x"]})[0] == 400       # not in allowlist -> ignored -> none left
    assert _post(ui, {**ok, "agent": "../../etc/passwd"})[0] == 400
    assert _post(ui, {**ok, "agent": "custom", "card": {"name": "x"}})[0] == 400
    assert _post(ui, None, raw=b"not json")[0] == 400
    req = urllib.request.Request(ui + "/api/run", data=json.dumps(ok).encode(), method="POST",
                                 headers={"Content-Type": "text/plain"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 415
    req = urllib.request.Request(ui + "/api/meta", headers={"Host": "evil.example"})
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(req)
    assert e.value.code == 403


def test_ui_runs_a_pasted_custom_card_end_to_end(ui):
    card = copy.deepcopy(CARD)
    card["name"] = "pasted_agent"
    status, data = _post(ui, {"agent": "custom", "card": card, "seed": 7, "boundary": "B", "step": 4,
                              "harnesses": ["naive", "durable"], "delay": 0})
    assert status == 200
    verdicts = {}
    for _ in range(120):
        r = json.load(urllib.request.urlopen(f"{ui}/api/events?job={data['job']}&since=0"))
        verdicts = {e["mode"]: e for e in r["events"] if e["event"] == "harness_verdict"}
        if r["done"]:
            break
        time.sleep(0.5)
    assert verdicts["durable"]["resume_success"] is True
    assert verdicts["naive"]["resume_success"] is False and verdicts["naive"]["duplicate_effects"] > 0


# ---------------------------------------------------- harness card + tuner
def test_ui_meta_exposes_switches_and_requirements(ui):
    meta = json.load(urllib.request.urlopen(ui + "/api/meta"))
    assert {s["key"] for s in meta["switches"]} == {"journal", "receipts", "reconcile"}
    assert "same_final_state" in {r["key"] for r in meta["requirements"]}


def test_ui_rejects_bad_harness_config(ui):
    ok = {"agent": "support_case", "seed": 7, "boundary": "B", "step": 4, "harnesses": [], "delay": 0}
    assert _post(ui, {**ok, "harness_config": {"os_system": 1}})[0] == 400      # unknown switch
    assert _post(ui, {**ok, "harness_config": {"journal": 5}})[0] == 400        # bad value
    assert _post(ui, {**ok, "harness_config": None})[0] == 400                  # nothing selected


def test_ui_runs_a_switch_built_harness(ui):
    body = {"agent": "support_case", "seed": 7, "boundary": "B", "step": 4, "harnesses": [], "delay": 0,
            "harness_config": {"journal": 1, "receipts": 0}}
    status, data = _post(ui, body)
    assert status == 200
    for _ in range(120):
        r = json.load(urllib.request.urlopen(f"{ui}/api/events?job={data['job']}&since=0"))
        v = {e["mode"]: e for e in r["events"] if e["event"] == "harness_verdict"}
        if r["done"]:
            break
        time.sleep(0.5)
    # journal without receipts: the classic gap, duplicates after commit-before-checkpoint
    assert v["custom: journal"]["resume_success"] is False and v["custom: journal"]["duplicate_effects"] > 0


# -------------------------------------------- agent library + real runs
def _get(base, path):
    try:
        with urllib.request.urlopen(base + path) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def _post_path(base, path, body):
    req = urllib.request.Request(base + path, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, json.load(e)


def test_agent_library_save_get_overwrite_delete(ui):
    card = copy.deepcopy(CARD)
    card["name"] = "lib_test_agent"
    path = os.path.join(server.CARDS_DIR, "lib_test_agent.json")
    try:
        assert _post_path(ui, "/api/agents/save", {"card": card}) == (200, {"id": "card:lib_test_agent"})
        assert _post_path(ui, "/api/agents/save", {"card": card})[0] == 400                  # exists, no overwrite
        assert _post_path(ui, "/api/agents/save", {"card": card, "overwrite": True})[0] == 200
        assert _get(ui, "/api/agents/get?id=card:lib_test_agent")[1]["card"]["name"] == "lib_test_agent"
        assert "card:lib_test_agent" in {a["id"] for a in _get(ui, "/api/meta")[1]["agents"]}
        assert _post_path(ui, "/api/agents/delete", {"id": "card:lib_test_agent"})[0] == 200
        assert not os.path.exists(path)
    finally:
        if os.path.exists(path):
            os.remove(path)


def test_agent_library_rejects_unsafe_saves_and_deletes(ui):
    assert _post_path(ui, "/api/agents/save", {"card": {**CARD, "name": "support_case"}})[0] == 400   # built-in name
    assert _post_path(ui, "/api/agents/save", {"card": {**CARD, "name": "../evil"}})[0] == 400        # path traversal
    assert _post_path(ui, "/api/agents/save", {"card": "x"})[0] == 400
    assert _post_path(ui, "/api/agents/delete", {"id": "card:../../etc"})[0] == 400
    assert _post_path(ui, "/api/agents/delete", {"id": "support_case"})[0] == 400                      # built-ins are not deletable
    assert _get(ui, "/api/agents/get?id=card:nope_missing")[0] == 404
    big = urllib.request.Request(ui + "/api/agents/save", data=b"{" + b" " * 70000 + b"}",
                                 headers={"Content-Type": "application/json"}, method="POST")
    with pytest.raises(urllib.error.HTTPError) as e:
        urllib.request.urlopen(big)
    assert e.value.code == 413


@pytest.mark.parametrize("inputs", [{"nope": 1}, {"amount": "abc"}, {"amount": -5}, {"amount": 1e12},
                                    {"amount": True}, {"amount": float("nan")}, "x"])
def test_real_run_rejects_bad_inputs(ui, inputs):
    status, _ = _post_path(ui, "/api/runs", {"agent": "refund_bot", "harness": "durable", "inputs": inputs, "delay": 0})
    assert status == 400


def test_real_run_with_inputs_completes_and_is_in_history(ui):
    status, data = _post_path(ui, "/api/runs", {"agent": "refund_bot", "harness": "durable",
                                                "inputs": {"amount": 75}, "delay": 0})
    assert status == 200 and data["run_id"].startswith("run-")
    for _ in range(120):
        r = _get(ui, f"/api/events?job={data['job']}&since=0")[1]
        if r["done"]:
            break
        time.sleep(0.5)
    done = [e for e in r["events"] if e["event"] == "run_done"]
    assert done and done[0]["exit_code"] == 0
    snap = _get(ui, f"/api/snapshot?run_id={data['run_id']}")[1]
    assert any(e["action"] == "03_request_approval" for e in snap["effects"])       # 75 > 50 -> approval path
    mine = [h for h in _get(ui, "/api/history")[1]["runs"] if h["run_id"] == data["run_id"]]
    assert mine and mine[0]["status"] == "COMPLETED" and mine[0]["task"]["amount"] == 75


def test_validate_endpoint_reports_errors_without_saving(ui):
    status, data = _post_path(ui, "/api/agents/validate", {"card": CARD})
    assert status == 200 and data["errors"] == []
    bad = copy.deepcopy(CARD)
    bad["steps"][0]["store"] = "users"
    status, data = _post_path(ui, "/api/agents/validate", {"card": bad})
    assert status == 200 and any("store" in e for e in data["errors"])
    assert _post_path(ui, "/api/agents/validate", {"card": "nope"})[1]["errors"]
    assert not os.path.exists(os.path.join(server.CARDS_DIR, "gift_card_bot_bad.json"))
