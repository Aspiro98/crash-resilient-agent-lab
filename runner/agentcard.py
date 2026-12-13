"""Agent cards: describe an agent in plain JSON, no Python.

A card is data only (never code), so it is safe to load from untrusted input after validate().

{
  "name": "gift_card_bot",
  "description": "what it does",
  "task":  { "amount": [20, 35, 200, 500] },           # task inputs, chosen from these lists by seed
  "steps": [                                            # executed in order; step number = position
    { "tool": "open_ticket", "store": "cases",
      "payload": { "kind": "ticket", "amount": "$task.amount" } },
    { "tool": "inspect_ticket",                         # read-only: observes earlier state
      "read": { "store": "cases", "match": { "kind": "ticket" }, "fields": ["amount"] } },
    { "choose": { "when": { "step": 2, "field": "amount", "op": "<=", "value": 50 },   # branch on an observation
      "then": { "tool": "issue_refund", "store": "credit_ledger", "payload": { "amount": "$step2.amount" } },
      "else": { "tool": "request_approval", "store": "outbox", "payload": { "amount": "$step2.amount" } } } }
  ]
}

Payload values may be literals, "$task.<field>", "$stepN.<field>" or "$stepN.tool" (N = an earlier step).
Effects go to one of the shared stores: cases, outbox, credit_ledger.
Validate a card:  python -m runner.agentcard path/to/card.json
"""
import json
import operator
import random
import re
import sys

from runner import tools
from runner.agents import Agent
from runner.policy import Action

STORES = ("cases", "outbox", "credit_ledger")
OPS = {"<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge,
       "==": operator.eq, "!=": operator.ne}
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
FIELD_RE = re.compile(r"^[a-z][a-z0-9_]{0,40}$")
REF_RE = re.compile(r"^\$(task|step)(\d*)\.([a-z][a-z0-9_]*)$")
MAX_STEPS = 12


class CardError(Exception):
    def __init__(self, errors):
        self.errors = errors
        super().__init__("; ".join(errors))


def _scalar(v):
    return isinstance(v, (str, int, float, bool)) or v is None


def _effect_fields(spec):
    return set(spec.get("payload", {})) | {"tool"}


def validate(card) -> list:
    """Return a list of human-readable problems (empty list = valid)."""
    errs = []
    if not isinstance(card, dict):
        return ["card must be a JSON object"]
    if card.get("kind") == "llm":
        from runner import llmagent            # lazy: llmagent imports this module's siblings
        return llmagent.validate(card)
    if "kind" in card and card["kind"] != "scripted":
        return ["kind: must be 'llm' or omitted (scripted)"]
    if not NAME_RE.match(str(card.get("name", ""))):
        errs.append("name: required, lowercase letters/digits/underscore, 2-41 chars, starting with a letter")
    if not isinstance(card.get("description", ""), str):
        errs.append("description: must be text")
    task = card.get("task", {})
    if not isinstance(task, dict) or not all(
            FIELD_RE.match(str(k)) and isinstance(v, list) and v and all(_scalar(x) for x in v) for k, v in task.items()):
        errs.append("task: must map field names to non-empty lists of values, e.g. {\"amount\": [20, 200]}")
        task = {}
    steps = card.get("steps")
    if not isinstance(steps, list) or not 2 <= len(steps) <= MAX_STEPS:
        return errs + [f"steps: required list of 2-{MAX_STEPS} steps"]

    tools_seen, fields_by_step, effectful = set(), {}, 0

    def check_ref(value, where, n):
        m = REF_RE.match(value)
        if not m:
            errs.append(f"{where}: bad reference {value!r} (use $task.field, $stepN.field or $stepN.tool)")
        elif m.group(1) == "task":
            if m.group(3) not in task:
                errs.append(f"{where}: {value} is not a field declared in 'task'")
        else:
            ref = int(m.group(2) or 0)
            if not 1 <= ref < n:
                errs.append(f"{where}: {value} must refer to an EARLIER step (1..{n - 1})")
            elif m.group(3) not in fields_by_step.get(ref, set()):
                errs.append(f"{where}: step {ref} has no field '{m.group(3)}'")

    def check_effect(spec, where, n):
        nonlocal effectful
        if not isinstance(spec, dict):
            errs.append(f"{where}: must be an object")
            return set()
        tool = spec.get("tool")
        if not NAME_RE.match(str(tool)):
            errs.append(f"{where}: 'tool' must be a lowercase identifier")
        elif tool in tools_seen:
            errs.append(f"{where}: tool name '{tool}' is used twice; tool names must be unique")
        tools_seen.add(tool)
        if "read" in spec:
            r = spec["read"]
            if not (isinstance(r, dict) and r.get("store") in STORES and isinstance(r.get("match"), dict)
                    and isinstance(r.get("fields"), list) and r["fields"]
                    and all(FIELD_RE.match(str(f)) for f in r["fields"])):
                errs.append(f"{where}: 'read' needs store (one of {', '.join(STORES)}), match (object) and fields (list)")
                return {"tool"}
            return set(r["fields"]) | {"tool"}
        if spec.get("store") not in STORES:
            errs.append(f"{where}: 'store' must be one of {', '.join(STORES)}")
        payload = spec.get("payload")
        if not isinstance(payload, dict) or not all(FIELD_RE.match(str(k)) and _scalar(v) for k, v in payload.items()):
            errs.append(f"{where}: 'payload' must be an object of simple values")
            return {"tool"}
        for k, v in payload.items():
            if isinstance(v, str) and v.startswith("$"):
                check_ref(v, f"{where}.payload.{k}", n)
        effectful += 1
        return _effect_fields(spec)

    for i, s in enumerate(steps):
        n, where = i + 1, f"step {i + 1}"
        if not isinstance(s, dict):
            errs.append(f"{where}: must be an object")
            continue
        if "choose" in s:
            c = s["choose"]
            w = c.get("when") if isinstance(c, dict) else None
            if not (isinstance(w, dict) and w.get("op") in OPS and isinstance(w.get("step"), int)
                    and FIELD_RE.match(str(w.get("field", ""))) and _scalar(w.get("value"))
                    and isinstance(c.get("then"), dict) and isinstance(c.get("else"), dict)):
                errs.append(f"{where}: 'choose' needs when {{step, field, op, value}}, then, else")
                fields_by_step[n] = {"tool"}
                continue
            ref = w["step"]
            if not 1 <= ref < n:
                errs.append(f"{where}: 'when.step' must be an earlier step (1..{n - 1})")
            elif w["field"] not in fields_by_step.get(ref, set()):
                errs.append(f"{where}: step {ref} has no field '{w['field']}'")
            tf = check_effect(c["then"], f"{where} then", n)
            ef = check_effect(c["else"], f"{where} else", n)
            for branch in ("then", "else"):
                if "read" in c.get(branch, {}):
                    errs.append(f"{where} {branch}: branches must be effects, not reads")
            fields_by_step[n] = tf & ef
        else:
            fields_by_step[n] = check_effect(s, where, n)
    if effectful == 0:
        errs.append("steps: at least one step must have an effect (store + payload)")
    return errs


def _resolve(value, task, history):
    if not (isinstance(value, str) and value.startswith("$")):
        return value
    m = REF_RE.match(value)
    if m.group(1) == "task":
        return task[m.group(3)]
    item = history[int(m.group(2)) - 1]
    return item["tool"] if m.group(3) == "tool" else item["result"][m.group(3)]


def _condition(when, history) -> bool:
    left, right = history[when["step"] - 1]["result"][when["field"]], when["value"]
    try:
        if when["op"] in ("<", "<=", ">", ">="):
            left, right = float(left), float(right)
        return OPS[when["op"]](left, right)
    except (TypeError, ValueError):
        raise RuntimeError(f"cannot compare {left!r} {when['op']} {right!r}")


def build(card: dict) -> Agent:
    errs = validate(card)
    if errs:
        raise CardError(errs)
    if card.get("kind") == "llm":
        from runner import llmagent
        return llmagent.build(card)
    steps, task_spec = card["steps"], card.get("task", {})
    specs = {}
    for s in steps:
        for spec in ([s["choose"]["then"], s["choose"]["else"]] if "choose" in s else [s]):
            specs[spec["tool"]] = spec

    def make_task(seed):
        rng = random.Random(seed)
        return {"seed": seed, **{k: rng.choice(task_spec[k]) for k in sorted(task_spec)}}

    def next_action(task, history):
        n = len(history)
        if n >= len(steps):
            return None
        s = steps[n]
        spec = (s["choose"]["then"] if _condition(s["choose"]["when"], history) else s["choose"]["else"]) \
            if "choose" in s else s
        args = {} if "read" in spec else {k: _resolve(v, task, history) for k, v in spec["payload"].items()}
        return Action(n + 1, spec["tool"], args)

    def apply_effect(cur, run_id, action):
        spec = specs[action.tool]
        if "read" in spec:                                  # read-only observation
            r = spec["read"]
            cur.execute(f"SELECT payload FROM {r['store']} WHERE run_id=%s AND payload @> %s::jsonb "
                        "ORDER BY id LIMIT 1", (run_id, json.dumps(r["match"])))
            row = cur.fetchone()
            if row is None:
                raise RuntimeError(f"{action.tool}: no record matching {r['match']} in {r['store']}")
            return {f: row[0].get(f) for f in r["fields"]}
        tools._insert(cur, spec["store"], run_id, action.logical_action_id, action.args)
        return dict(action.args)

    labels = tuple(f"{s['choose']['then']['tool']} / {s['choose']['else']['tool']}" if "choose" in s
                   else s["tool"] for s in steps)
    effect_steps = tuple(i + 1 for i, s in enumerate(steps) if "read" not in s)
    task_fields = {}
    for k, vals in task_spec.items():
        numeric = all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals)
        task_fields[k] = {"kind": "number", "suggestions": vals} if numeric else {"kind": "choice", "options": vals}
    return Agent(card["name"], card.get("description", ""), make_task, next_action, apply_effect,
                 effect_steps, labels, task_fields)


def load(path: str) -> Agent:
    try:
        with open(path, encoding="utf-8") as f:
            card = json.load(f)
    except (OSError, ValueError) as e:
        raise SystemExit(f"cannot read agent card {path!r}: {e}")
    try:
        return build(card)
    except CardError as e:
        raise SystemExit(f"invalid agent card {path!r}:\n  - " + "\n  - ".join(e.errors))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("usage: python -m runner.agentcard path/to/card.json")
    a = load(sys.argv[1])
    print(f"OK: agent '{a.name}' with {len(a.step_labels)} steps")
    for i, lbl in enumerate(a.step_labels, 1):
        print(f"  {i}. {lbl}" + ("" if i in a.effect_steps else "  (read-only)"))
    print("crash targets (steps with effects):", list(a.effect_steps))
