"""Boundary-triggered crash hook.

The runner calls crash_point() at named boundaries. If the harness armed this
boundary/step via env vars, the runner announces it via a barrier file and blocks
until the harness SIGKILLs it. This makes crash timing deterministic.

Boundaries:
  E  after the agent decided what to do, before the decision is journaled or acted on
  A  before the effect transaction
  D  inside the effect transaction, effect written but NOT yet committed
  B  after the effect commit, before the runner checkpoint
  C  after the checkpoint
"""
import json
import os
import time


def crash_point(boundary: str, step: int, logical_action_id: str) -> None:
    if os.environ.get("CRASH_BOUNDARY") != boundary or os.environ.get("CRASH_STEP") != str(step):
        return
    barrier_dir = os.environ["BARRIER_DIR"]
    tmp = os.path.join(barrier_dir, "reached.tmp")
    with open(tmp, "w") as f:
        json.dump({"boundary": boundary, "step": step, "logical_action_id": logical_action_id}, f)
    os.replace(tmp, os.path.join(barrier_dir, "reached.json"))
    while True:          # wait to be killed; never exits gracefully
        time.sleep(1)
