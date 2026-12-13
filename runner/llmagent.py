"""LLM agent cards (kind: "llm"): instructions + allowed tools + a model that chooses what to do next.

{
  "kind": "llm", "name": "refund_assistant", "description": "...",
  "instructions": "You help with refunds. Use the tools; call finish when done.",
  "model": "stub:plan", "stub_pick": "rotate",              # stub models only in this version
  "stub_plan": [ [ {"tool": "open_ticket", "args": {"amount": 20}} ],                  # one list per step,
                 [ {"tool": "issue_refund", "args": {"amount": 20}},                   # each holding the
                   {"tool": "request_approval", "args": {"amount": 20}} ],            # alternatives the
                 [ {"final": "All done."} ] ],                                         # 'model' might pick
  "max_steps": 8,
  "task": { "request": ["Refund order 1001 ($20) for Ada"] },
  "tools": [
    { "tool": "open_ticket", "description": "Open a ticket", "store": "cases",
      "params": { "amount": "number" }, "fixed": { "kind": "ticket" } },
    { "tool": "lookup_ticket", "description": "Read a ticket", "read": { "store": "cases", "fields": ["amount"] },
      "params": { "kind": "string" } }
  ]
}

The model can only call the listed tools (plus the built-in `finish`), arguments are validated before
anything runs, and effects go to the shared local stores. A model decision is a step like any other:
the harness journals it before acting, so after a crash a journaling harness reuses it instead of asking again.
"""
import json
import math
import random
import re

from runner import llm, tools
from runner.agents import Agent
from runner.policy import Action

STORES = ("cases", "outbox", "credit_ledger")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
PARAM_TYPES = ("string", "number")
FINISH = "finish"
DEFAULT_REQUEST = "Handle the request."


def _scalar_ok(value, ptype) -> bool:
    if ptype == "string":
        return isinstance(value, str) and len(value) <= 500
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and abs(value) <= 1e9


def _check_args(args, params, where, errs):
    if not isinstance(args, dict) or set(args) != set(params):
        errs.append(f"{where}: arguments must be exactly {sorted(params)}")
        return
    for k, t in params.items():
        if not _scalar_ok(args[k], t):
            errs.append(f"{where}: '{k}' must be a {t}")


def validate(card: dict) -> list:
    errs = []
    if not NAME_RE.match(str(card.get("name", ""))):
        errs.append("name: required, lowercase letters/digits/underscore, 2-41 chars, starting with a letter")
    if not isinstance(card.get("description", ""), str):
        errs.append("description: must be text")
    ins = card.get("instructions")
    if not isinstance(ins, str) or not ins.strip() or len(ins) > 4000:
        errs.append("instructions: required text (up to 4000 characters)")
    model = card.get("model")
    is_stub = model == "stub:plan"
    is_replay = isinstance(model, str) and model.startswith("replay:")
    if not (is_stub or is_replay):
        errs.append("model: must be 'stub:plan' or 'replay:<cassette name>' in this version (live models come later)")
    ms = card.get("max_steps", 8)
    if not isinstance(ms, int) or isinstance(ms, bool) or not 2 <= ms <= 20:
        errs.append("max_steps: whole number from 2 to 20")
    task = card.get("task", {})
    if not (isinstance(task, dict) and set(task) <= {"request"}
            and all(isinstance(v, list) and v and all(isinstance(x, str) and x.strip() for x in v) for v in task.values())):
        errs.append("task: optional, only 'request': a non-empty list of example request texts")

    specs, tool_list = {}, card.get("tools")
    if not isinstance(tool_list, list) or not 1 <= len(tool_list) <= 10:
        return errs + ["tools: required list of 1-10 tools"]
    effectful = 0
    for i, t in enumerate(tool_list):
        w = f"tools[{i + 1}]"
        if not isinstance(t, dict):
            errs.append(f"{w}: must be an object")
            continue
        name = t.get("tool")
        if not NAME_RE.match(str(name)) or name == FINISH:
            errs.append(f"{w}: 'tool' must be a lowercase identifier (and not '{FINISH}', which is built in)")
        elif name in specs:
            errs.append(f"{w}: tool name '{name}' is used twice")
        params = t.get("params", {})
        if not (isinstance(params, dict) and all(FIELD_RE.match(str(k)) and v in PARAM_TYPES for k, v in params.items())):
            errs.append(f"{w}: 'params' must map field names to 'string' or 'number'")
            params = {}
        if not isinstance(t.get("description", ""), str):
            errs.append(f"{w}: description must be text")
        if "read" in t:
            r = t["read"]
            if not (isinstance(r, dict) and r.get("store") in STORES and isinstance(r.get("fields"), list)
                    and r["fields"] and all(FIELD_RE.match(str(f)) for f in r["fields"])):
                errs.append(f"{w}: 'read' needs store (one of {', '.join(STORES)}) and a list of fields")
        else:
            if t.get("store") not in STORES:
                errs.append(f"{w}: 'store' must be one of {', '.join(STORES)} (or use 'read' for a lookup)")
            fixed = t.get("fixed", {})
            if not (isinstance(fixed, dict) and all(FIELD_RE.match(str(k)) and isinstance(v, (str, int, float, bool))
                                                    for k, v in fixed.items())) or set(fixed) & set(params):
                errs.append(f"{w}: 'fixed' must be simple values whose names differ from the params")
            effectful += 1
        specs[name] = {"params": params, "effect": "read" not in t}
    if tool_list and not effectful:
        errs.append("tools: at least one tool must have an effect (a store)")

    plan = card.get("stub_plan") if is_stub else None
    if is_replay:
        from runner import cassette
        try:
            data = cassette.load(model[len("replay:"):])
        except ValueError as e:
            errs.append(f"model: {e}")
        else:
            plan = None
            for alts in cassette.steps_first_samples(data):
                for a in alts:
                    if "final" in a:
                        continue
                    if a["tool"] not in specs:
                        errs.append(f"cassette answer uses a tool this card does not define: '{a['tool']}'")
                    else:
                        _check_args(a["args"], specs[a["tool"]]["params"], f"cassette answer for {a['tool']}", errs)
        if card.get("replay_pick", "rotate") not in ("first", "rotate", "random"):
            errs.append("replay_pick: 'first', 'rotate' or 'random'")
    if is_stub and (not isinstance(plan, list) or not plan):
        errs.append("stub_plan: required list (one list of alternatives per step)")
    elif plan:
        for i, alts in enumerate(plan):
            w = f"stub_plan[{i + 1}]"
            if not isinstance(alts, list) or not alts:
                errs.append(f"{w}: must be a non-empty list of alternatives")
                continue
            for j, a in enumerate(alts):
                if isinstance(a, dict) and set(a) == {"final"} and isinstance(a["final"], str):
                    continue
                if not (isinstance(a, dict) and set(a) == {"tool", "args"} and a["tool"] in specs):
                    errs.append(f"{w}[{j + 1}]: must be {{\"final\": text}} or {{\"tool\": <one of your tools>, \"args\": {{...}}}}")
                    continue
                _check_args(a["args"], specs[a["tool"]]["params"], f"{w}[{j + 1}] {a['tool']}", errs)
    if card.get("stub_pick", "first") not in ("first", "rotate", "random"):
        errs.append("stub_pick: 'first', 'rotate' or 'random'")
    return errs


def build(card: dict) -> Agent:
    client = llm.make_client(card)
    max_steps = card.get("max_steps", 8)
    specs = {t["tool"]: t for t in card["tools"]}
    requests = card.get("task", {}).get("request") or [DEFAULT_REQUEST]
    tool_summaries = [{"tool": t["tool"], "description": t.get("description", ""), "params": t.get("params", {}),
                       "kind": "lookup" if "read" in t else "action"} for t in card["tools"]]
    system = card["instructions"].strip()

    def make_task(seed):
        return {"seed": seed, "request": random.Random(seed).choice(requests)}

    def next_action(task, history):
        n = len(history)
        if history and history[-1]["tool"] == FINISH:
            return None
        step = n + 1
        if step >= max_steps:                                   # budget: force a clean finish
            return Action(step, FINISH, {"message": "Stopped: the step limit was reached."})
        resp = client.decide(system, task, history, tool_summaries, step)
        if not resp.already_recorded:
            llm.record_call(card["model"], step, resp)
        d = resp.decision
        if "final" in d:
            return Action(step, FINISH, {"message": str(d["final"])[:2000]})
        spec = specs.get(d.get("tool"))
        if spec is None:
            raise llm.LLMDecisionError(f"model asked for unknown tool {d.get('tool')!r}")
        errs = []
        _check_args(d.get("args"), spec.get("params", {}), f"tool {d['tool']}", errs)
        if errs:
            raise llm.LLMDecisionError("; ".join(errs))
        return Action(step, d["tool"], dict(d["args"]))

    def apply_effect(cur, run_id, action):
        if action.tool == FINISH:
            return {"message": action.args["message"]}
        spec = specs[action.tool]
        if "read" in spec:
            r = spec["read"]
            cur.execute(f"SELECT payload FROM {r['store']} WHERE run_id=%s AND payload @> %s::jsonb "
                        "ORDER BY id LIMIT 1", (run_id, json.dumps(action.args)))
            row = cur.fetchone()
            if row is None:
                return {"found": False}
            return {"found": True, **{f: row[0].get(f) for f in r["fields"]}}
        payload = {**spec.get("fixed", {}), **action.args}
        tools._insert(cur, spec["store"], run_id, action.logical_action_id, payload)
        return dict(payload)

    # crash targets: plan positions where every alternative is an effect tool
    if card["model"].startswith("replay:"):
        from runner import cassette
        planned = cassette.steps_first_samples(cassette.load(card["model"][len("replay:"):]))
    else:
        planned = card["stub_plan"]
    effect_steps = tuple(i + 1 for i, alts in enumerate(planned)
                         if all(a.get("tool") in specs and "read" not in specs[a["tool"]] for a in alts))
    labels = tuple(("finish" if "final" in alts[0] else str(alts[0].get("tool"))) for alts in planned)
    return Agent(card["name"], card.get("description", ""), make_task, next_action, apply_effect, effect_steps, labels,
                 {"request": {"kind": "text", "suggestions": requests}}, kind="llm")
