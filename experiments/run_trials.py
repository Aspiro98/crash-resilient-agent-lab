"""Generate seeded scenarios, crash-test an agent under one or more harnesses, write results + a report.

  python -m experiments.run_trials                              # support_case agent, naive vs durable, 50 trials
  python -m experiments.run_trials --n 8                        # pilot
  python -m experiments.run_trials --agent refund_bot           # a different registered agent
  python -m experiments.run_trials --replay 7 --mode durable    # replay one trial
  python -m experiments.run_trials --harness mine=pkg.mod:Cls   # also test your own harness (see runner/harness.py)
"""
import argparse
import csv
import json
import os
import random
from collections import defaultdict

from harness import controller
from runner import agents
from runner.db import connect

BOUNDARIES = "ABCD"
HERE = os.path.dirname(__file__)
BOUNDARY_TEXT = {"A": "before the effect", "B": "after the effect committed, before the checkpoint",
                 "C": "after the checkpoint", "D": "inside the effect transaction"}


def make_scenarios(n: int, master_seed: int, steps=(1, 3, 4, 5)) -> list[dict]:
    rng = random.Random(master_seed)
    return [{"trial_id": i, "seed": rng.randrange(10**6), "boundary": BOUNDARIES[i % 4],
             "step": rng.choice(steps)} for i in range(n)]            # stratified across A-D


def modes_in(rows):
    return list(dict.fromkeys(r["mode"] for r in rows))


def summarize(rows: list[dict]) -> str:
    out = [f"{'harness':<18} trials  resume_success  dup_effects  affected  incomplete"]
    for mode in modes_in(rows):
        r = [x for x in rows if x["mode"] == mode]
        ok = sum(x["resume_success"] for x in r)
        dups = sum(x["duplicate_effects"] for x in r)
        aff = sum(x["duplicate_effects"] > 0 for x in r)
        inc = sum(x["incomplete"] for x in r)
        out.append(f"{mode:<18} {len(r):>6}  {ok:>3}/{len(r):<3} {100*ok/len(r):>5.1f}%  "
                   f"{dups:>11}  {aff:>8}  {inc:>10}")
    out.append("\nresume success by crash boundary:")
    by = defaultdict(lambda: [0, 0])
    for x in rows:
        by[(x["mode"], x["boundary"])][0] += x["resume_success"]
        by[(x["mode"], x["boundary"])][1] += 1
    for (mode, b), (ok, n) in sorted(by.items()):
        out.append(f"  {mode:<18} {b}: {ok}/{n}")
    return "\n".join(out)


def explain(rows: list[dict], agent: str) -> str:
    """Plain-language findings for each harness."""
    out = [f"Crash-test report for agent '{agent}'", "=" * 40]
    for mode in modes_in(rows):
        r = [x for x in rows if x["mode"] == mode]
        bad = [x for x in r if not x["resume_success"]]
        if not bad:
            out.append(f"\n[PASS] {mode}: recovered correctly from all {len(r)} crashes, no duplicate effects.")
            continue
        dups = sum(x["duplicate_effects"] for x in bad)
        out.append(f"\n[FAIL] {mode}: {len(bad)} of {len(r)} crashes ended in a wrong final state "
                   f"({dups} duplicate effects, {sum(x['missing_effects'] for x in bad)} missing).")
        for b in BOUNDARIES:
            nb = [x for x in bad if x["boundary"] == b]
            if nb:
                out.append(f"  - crash {BOUNDARY_TEXT[b]} (boundary {b}): failed {len(nb)} of "
                           f"{sum(x['boundary'] == b for x in r)}")
        failed_at = {x["boundary"] for x in bad}
        if "B" in failed_at:
            out.append("  Why: the effect had already committed, but the harness had no durable proof of it, so it "
                       "repeated the action after restart.\n  Fix: record an idempotency receipt in the same "
                       "transaction as the effect, and check it when resuming (see the 'durable' harness).")
        if "A" in failed_at or "C" in failed_at:
            out.append("  Why: progress was lost or repeated even without an ambiguous commit; the harness is not "
                       "saving its place.\n  Fix: persist decisions and step state before acting.")
        if failed_at == {"D"}:
            out.append("  Why: a transaction aborted by the crash was not retried correctly.")
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=50)
    ap.add_argument("--master-seed", type=int, default=20260101)
    ap.add_argument("--agent", default="support_case", help=f"one of: {', '.join(agents.AGENTS)}")
    ap.add_argument("--replay", type=int, help="trial_id to replay")
    ap.add_argument("--mode", help="restrict to one harness label")
    ap.add_argument("--harness", action="append", default=[], metavar="LABEL=module:Class",
                    help="also test a custom harness (repeatable)")
    ap.add_argument("--only-custom", action="store_true", help="skip the built-in naive/durable harnesses")
    ap.add_argument("--run-tag", default="", help="suffix to keep run_ids unique across invocations")
    a = ap.parse_args()

    agent = agents.get(a.agent)
    harnesses = {} if a.only_custom else {"naive": None, "durable": None}      # label -> spec (None = builtin)
    for item in a.harness:
        label, _, spec = item.partition("=")
        if not spec:
            raise SystemExit("--harness must look like LABEL=module:Class")
        harnesses[label] = spec
    if a.mode:
        harnesses = {k: v for k, v in harnesses.items() if k == a.mode}

    scenarios = make_scenarios(a.n, a.master_seed, agent.effect_steps)
    if a.replay is not None:
        scenarios = [s for s in scenarios if s["trial_id"] == a.replay]
    with open(os.path.join(HERE, "scenarios.json"), "w") as f:
        json.dump(scenarios, f, indent=1)

    conn = connect()
    tag = a.run_tag or str(int(__import__("time").time()))
    rows = []
    for s in scenarios:
        ref = controller.run_reference(conn, s["seed"], a.agent)
        for label, spec in harnesses.items():
            trial = {**s, "trial_id": f"{s['trial_id']}-{tag}", "mode": label, "agent": a.agent, "harness": spec}
            row = controller.run_trial(conn, trial, ref)
            rows.append(row)
            print(f"trial {row['trial_id']:<12} {label:<18} {s['boundary']} step{s['step']} "
                  f"success={row['resume_success']} dups={row['duplicate_effects']}", flush=True)

    with open(os.path.join(HERE, "results.jsonl"), "w") as f:
        f.writelines(json.dumps(r) + "\n" for r in rows)
    with open(os.path.join(HERE, "results.csv"), "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    print("\n" + summarize(rows))
    print("\n" + explain(rows, agent.name))


if __name__ == "__main__":
    main()
