"""Runner entry point: python -m runner.main --run-id X --mode naive|durable --seed N"""
import argparse
import json
import sys

from runner import agents, harness as harness_mod, llm
from runner.db import connect, log


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run-id", required=True)
    ap.add_argument("--mode", required=True, help="harness label stored with the run")
    ap.add_argument("--harness", help="naive | durable | module:Class (default: --mode)")
    ap.add_argument("--agent", default="support_case")
    ap.add_argument("--seed", type=int, required=True)
    ap.add_argument("--task", help="JSON object of task inputs overriding the seed-derived defaults")
    args = ap.parse_args()

    agent = agents.get(args.agent)
    conn = connect()
    overrides = json.loads(args.task) if args.task else {}
    if overrides:           # real runs record their inputs (needs the runs.task column; see runner.db.ensure_schema)
        conn.execute(
            "INSERT INTO runs (run_id, mode, agent, seed, task) VALUES (%s,%s,%s,%s,%s::jsonb) ON CONFLICT DO NOTHING",
            (args.run_id, args.mode, agent.name, args.seed, json.dumps(overrides)))
    else:
        conn.execute(
            "INSERT INTO runs (run_id, mode, agent, seed) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
            (args.run_id, args.mode, agent.name, args.seed))
    llm.configure(conn, args.run_id)          # model calls are logged against this run
    task = {**agent.make_task(args.seed), **overrides}
    harness = harness_mod.load_harness(args.harness or args.mode)
    log("runner_start", run_id=args.run_id, mode=args.mode)
    try:
        harness.run(conn, args.run_id, agent, task)
    except Exception as e:  # explicit terminal error, never silent success
        conn.execute("UPDATE runs SET status='FAILED' WHERE run_id=%s", (args.run_id,))
        log("runner_failed", run_id=args.run_id, error=repr(e))
        return 2
    conn.execute("UPDATE runs SET status='COMPLETED' WHERE run_id=%s", (args.run_id,))
    log("runner_done", run_id=args.run_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
