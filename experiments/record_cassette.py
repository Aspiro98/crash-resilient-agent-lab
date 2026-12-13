"""Record a model's answers into a cassette that crash tests can replay (repeatable, no further cost).

  python -m experiments.record_cassette --agent agent_cards/refund_assistant.json --name refund_run1 --samples 3

The agent runs once to completion with the durable harness. At each step the model is asked --samples times and
every answer is saved, so replay can serve a *different* recorded answer when a harness re-asks after a crash.
With a live model every sample is a paid call; the total is printed (and logged in llm_calls).
"""
import argparse
import json
import os
import subprocess
import sys
import uuid

from runner import agents, cassette
from runner.db import connect, ensure_schema


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", required=True, help="path to an LLM agent card")
    ap.add_argument("--name", required=True, help="cassette name (lowercase, underscores)")
    ap.add_argument("--samples", type=int, default=3, help="model answers recorded per step (1-10)")
    ap.add_argument("--seed", type=int, default=1, help="task seed (picks the example request)")
    ap.add_argument("--force", action="store_true", help="overwrite an existing cassette")
    a = ap.parse_args()

    if not cassette.NAME_RE.match(a.name):
        raise SystemExit("--name must be lowercase letters/digits/underscore, starting with a letter")
    agent = agents.get(a.agent)
    if agent.kind != "llm":
        raise SystemExit("only LLM agent cards can be recorded")
    if json.load(open(a.agent, encoding="utf-8")).get("model", "").startswith("replay:"):
        raise SystemExit("this agent already replays a cassette; record from the original model card")
    path = cassette.path_for(a.name)
    if os.path.exists(path) and not a.force:
        raise SystemExit(f"{path} exists; use --force to overwrite")

    conn = connect()
    ensure_schema(conn)
    run_id = "rec-" + uuid.uuid4().hex[:8]
    env = {**os.environ, "LAB_CASSETTE_RECORD": path, "LAB_CASSETTE_SAMPLES": str(a.samples)}
    proc = subprocess.run([sys.executable, "-m", "runner.main", "--run-id", run_id, "--mode", "durable",
                           "--seed", str(a.seed), "--agent", a.agent], env=env, capture_output=True, text=True)
    if proc.returncode != 0:
        if os.path.exists(path):
            os.remove(path)
        raise SystemExit(f"recording run failed (exit {proc.returncode}); no cassette written: " + proc.stderr[-800:] + "")
    data = cassette.load(a.name)
    calls, ptok, ctok, cost = conn.execute(
        "SELECT count(*), COALESCE(sum(prompt_tokens),0), COALESCE(sum(completion_tokens),0), COALESCE(sum(cost_usd),0) "
        "FROM llm_calls WHERE run_id=%s", (run_id,)).fetchone()
    print(f"recorded {len(data['entries'])} steps x up to {a.samples} samples -> {path}")
    print(f"model calls: {calls}, tokens: {ptok} in / {ctok} out, cost: ${float(cost):.4f}")


if __name__ == "__main__":
    main()
