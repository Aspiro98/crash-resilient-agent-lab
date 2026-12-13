"""Auto-tuner: find the SIMPLEST harness (fewest safety switches) that passes every crash test.

Candidates are tried from simplest to most complex; each is crash-tested at every boundary (A-D) x every
effectful step x one seed per distinct execution path of the agent (so both sides of a branch are hit).
A candidate is rejected at its first failing trial, so failures are cheap and the report says exactly why.
Everything is judged by the verifier reading the effect tables, not by the harness's own claims.
"""
import itertools
import uuid

from harness import controller
from runner import agents
from runner.harness import SWITCHES, config_label, config_spec

# name -> (description, check(row), path_independent). Path-independent checks hold even when a model answers
# differently on a re-ask; the others compare with the no-crash run and cannot apply at boundary E.
REQUIREMENTS = {
    "no_duplicate_effects": ("No action is ever repeated (no duplicate effects).",
                             lambda r: r["duplicate_effects"] == 0, True),
    "no_conflicting_effects": ("A re-asked model never leaves two different actions for the same step.",
                               lambda r: r["step_conflicts"] == 0, True),
    "no_lost_work": ("Every action in the no-crash run still happens, and the run finishes.",
                     lambda r: r["missing_effects"] == 0 and r["run_status"] == "COMPLETED", False),
    "same_final_state": ("The final state exactly matches a run with no crash.",
                         lambda r: r["matches_reference"] and r["run_status"] == "COMPLETED", False),
}
BOUNDARIES = "BADC"          # B (the ambiguous window) first, so unsafe candidates fail fast
MODEL_BOUNDARIES = "BAEDC"   # model agents also get E: the model answered, the decision is not journaled yet
BOUNDARY_TEXT = {"A": "before the effect", "B": "after the effect committed but before it was recorded",
                 "C": "after the step was recorded", "D": "in the middle of the effect transaction",
                 "E": "after the model answered but before the decision was journaled"}


def candidates():
    """All switch combinations that make sense, simplest first. (reconcile only matters with a journal.)"""
    combos = []
    for bits in itertools.product([False, True], repeat=len(SWITCHES)):
        o = dict(zip(SWITCHES, bits))
        if o["reconcile"] and not o["journal"]:
            continue
        combos.append(o)
    return sorted(combos, key=lambda o: (sum(o.values()), not o["receipts"], not o["journal"]))


def execution_path(conn, ref_run_id: str) -> tuple:
    rows = conn.execute("SELECT tool FROM decisions WHERE run_id=%s ORDER BY step", (ref_run_id,)).fetchall()
    return tuple(r[0] for r in rows)


def pick_seeds(conn, agent_spec: str, max_tries: int = 16, max_paths: int = 4) -> list:
    """One seed per distinct path the agent can take (so branches are covered)."""
    seen, seeds = set(), []
    for seed in range(1, max_tries + 1):
        path = execution_path(conn, controller.run_reference(conn, seed, agent_spec))
        if path not in seen:
            seen.add(path)
            seeds.append(seed)
        if len(seeds) >= max_paths:
            break
    return seeds


def tune(conn, agent_spec: str, requirements=None, on_event=None) -> dict:
    requirements = list(requirements or ["same_final_state"])
    unknown = [r for r in requirements if r not in REQUIREMENTS]
    if unknown:
        raise ValueError(f"unknown requirement(s): {unknown}; choose from {list(REQUIREMENTS)}")
    agent = agents.get(agent_spec)
    emit = on_event or (lambda ev: None)
    seeds = pick_seeds(conn, agent_spec, max_tries=3 if agent.kind == "llm" else 16)
    steps_by_seed = {seed: controller.reference_effect_steps(conn, controller.run_reference(conn, seed, agent_spec))
                     for seed in seeds}
    boundaries = MODEL_BOUNDARIES if agent.kind == "llm" else BOUNDARIES
    grid = [(b, s, seed) for b in boundaries for seed in seeds for s in steps_by_seed[seed]]
    uid = uuid.uuid4().hex[:6]
    emit({"event": "tune_start", "seeds": seeds, "trials_per_candidate": len(grid), "requirements": requirements})
    tried, chosen = [], None
    for opts in candidates():
        label, spec = config_label(opts), config_spec(opts)
        emit({"event": "tune_candidate_start", "label": label, "options": opts})
        failure, ran = None, 0
        for k, (boundary, step, seed) in enumerate(grid):
            ref = controller.run_reference(conn, seed, agent_spec)
            row = controller.run_trial(conn, {
                "trial_id": f"tune-{uid}-{label}-{k}", "seed": seed, "mode": label, "agent": agent_spec,
                "harness": spec, "boundary": boundary, "step": step}, ref)
            ran += 1
            if boundary == "E":        # only claims that survive a different answer on re-ask are checkable here
                checks = [r for r in requirements if REQUIREMENTS[r][2]] or ["no_duplicate_effects"]
                broke = [r for r in checks if not REQUIREMENTS[r][1](row)]
                if row["run_status"] != "COMPLETED":
                    broke.append("run_incomplete")
            else:
                broke = [r for r in requirements if not REQUIREMENTS[r][1](row)]
            if not row["crash_reached"]:
                broke = ["crash_not_reached"]
            if broke:
                failure = {"boundary": boundary, "step": step, "seed": seed, "broke": broke,
                           "duplicate_effects": row["duplicate_effects"], "missing_effects": row["missing_effects"],
                           "step_conflicts": row["step_conflicts"],
                           "action": row["logical_action_id"]}
                break
            emit({"event": "tune_trial", "label": label, "done": ran, "of": len(grid)})
        entry = {"label": label, "options": opts, "passed": failure is None, "trials_run": ran, "failure": failure}
        tried.append(entry)
        emit({"event": "tune_candidate_done", **entry})
        if failure is None:
            chosen = entry
            break
    result = {"chosen": chosen, "tried": tried, "seeds": seeds, "trials_per_candidate": len(grid),
              "requirements": requirements, "explanation": explain(tried, chosen, requirements, agent.kind)}
    emit({"event": "tune_done", "chosen": chosen, "explanation": result["explanation"]})
    return result


def _why(f: dict) -> str:
    what = []
    if f["duplicate_effects"]:
        what.append(f"{f['duplicate_effects']} duplicate effect(s)")
    if f["missing_effects"]:
        what.append(f"{f['missing_effects']} missing effect(s)")
    if f.get("step_conflicts"):
        what.append(f"{f['step_conflicts']} step(s) ended with two different actions (the model was re-asked and chose differently)")
    if "run_incomplete" in f["broke"]:
        what.append("the run did not finish")
    if "crash_not_reached" in f["broke"]:
        what = ["the crash point was never reached (test setup problem)"]
    return (f"crash {BOUNDARY_TEXT[f['boundary']]} (boundary {f['boundary']}, step {f['step']}) -> "
            + (", ".join(what) or "final state differed from the no-crash run"))


def explain(tried, chosen, requirements, kind: str = "scripted") -> str:
    lines = ["Requirements: " + "; ".join(REQUIREMENTS[r][0] for r in requirements), ""]
    for t in tried:
        if t["passed"]:
            continue
        lines.append(f"x {t['label']}: {_why(t['failure'])}")
        f = t["failure"]
        if kind == "llm" and not t["options"]["journal"] and f.get("step_conflicts"):
            lines.append("    (this agent's decisions come from a model, which can answer differently when asked again; "
                         "without a journal the restart re-asked it and took a different path)")
        elif kind == "llm" and not t["options"]["journal"] and not f["duplicate_effects"] and not f["missing_effects"]:
            lines.append("    (this agent's decisions come from a model; without a journal a restart re-asks it)")
    if not chosen:
        lines += ["", "No combination of the available switches satisfies these requirements. "
                  "This agent needs protection the harness card cannot provide (for example an external "
                  "service with no idempotency support)."]
        return "\n".join(lines)
    on = [k for k, v in chosen["options"].items() if v]
    lines += ["", f"Simplest safe harness: {chosen['label']}  (switches on: {', '.join(on) or 'none'}).",
              "Passed every crash test, so it is safe for the agent paths tested."]
    for k in on:
        lines.append(f"  - {k}: {SWITCHES[k]}")
    if not chosen["options"]["journal"]:
        lines += ["", "Note: this works because the agent's decisions are deterministic (replaying from the start "
                  "re-derives the same actions, and receipts stop them being repeated). If your agent's decisions "
                  "can vary between runs, as with an LLM, keep the journal on so decisions are recorded before "
                  "they are acted on; scripted test agents cannot show that need."]
    return "\n".join(lines)
