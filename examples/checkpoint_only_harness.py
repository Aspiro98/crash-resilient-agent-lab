"""Example user-supplied harness: checkpoints but has no idempotency receipts.

It journals every step and skips COMPLETED ones after a restart, which looks like crash safety.
But a STARTED step is re-executed blindly, because nothing records whether its effect committed.
The lab should flag exactly that: duplicates when the crash lands at boundary B.

Run it:
  python -m experiments.run_trials --n 20 --harness checkpoint_only=examples.checkpoint_only_harness:CheckpointOnlyHarness
"""
from harness.crash_hooks import crash_point
from runner import executor, recovery, tools
from runner.db import log


class CheckpointOnlyHarness:
    description = "Journals steps and skips completed ones, but re-runs in-progress steps with no receipt check."

    def run(self, conn, run_id, agent, task):
        while True:
            pending = recovery.pending_action(conn, run_id)
            if pending:
                action, _state = pending                        # re-execute without checking for a receipt
            else:
                history = executor._load_history(conn, run_id)
                action = agent.next_action(task, history)
                if action is None:
                    return
                crash_point("E", action.step, action.logical_action_id)
                executor._persist_plan(conn, run_id, action, history[-1]["result"] if history else {})
            aid = action.logical_action_id
            executor._set_state(conn, run_id, aid, "STARTED", bump=True)
            crash_point("A", action.step, aid)
            result = tools.call_naive(conn, run_id, action, agent.apply_effect)   # no receipt
            log("effect_committed", run_id=run_id, action=aid)
            crash_point("B", action.step, aid)
            executor._set_state(conn, run_id, aid, "COMPLETED", result)
            crash_point("C", action.step, aid)
            executor._pause()
