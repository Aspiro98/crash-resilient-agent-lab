"""Find the simplest harness that makes an agent crash-safe.

  python -m experiments.tune --agent refund_bot
  python -m experiments.tune --agent agent_cards/gift_card_bot.json --require no_duplicate_effects,no_lost_work
"""
import argparse

from harness import tuner
from runner.db import connect


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--agent", default="support_case")
    ap.add_argument("--require", default="same_final_state",
                    help=f"comma-separated from: {', '.join(tuner.REQUIREMENTS)}")
    a = ap.parse_args()

    def progress(ev):
        if ev["event"] == "tune_start":
            print(f"testing {ev['trials_per_candidate']} crash scenarios per candidate (seeds {ev['seeds']})")
        elif ev["event"] == "tune_candidate_done":
            print(f"  {'PASS' if ev['passed'] else 'fail'}  {ev['label']:<22} after {ev['trials_run']} trial(s)", flush=True)

    result = tuner.tune(connect(), a.agent, [r for r in a.require.split(",") if r], progress)
    print("\n" + result["explanation"])


if __name__ == "__main__":
    main()
