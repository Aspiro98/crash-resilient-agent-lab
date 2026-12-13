"""Spawns the runner, SIGKILLs it at an armed boundary, restarts it, verifies the outcome."""
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time

from harness import verify

CRASH_WAIT_S = 30      # time budget for the runner to reach the armed boundary
RECOVERY_TIMEOUT_S = 60
MAX_RESTARTS = 3


_SCHEMA_READY = False


def _ensure_schema_once() -> None:
    """Upgrade an older database before any runner starts (avoids concurrent CREATE races between runners)."""
    global _SCHEMA_READY
    if not _SCHEMA_READY:
        from runner.db import connect, ensure_schema
        c = connect()
        try:
            ensure_schema(c)
        finally:
            c.close()
        _SCHEMA_READY = True


def _spawn(run_id, mode, seed, extra_env=None, on_event=None, agent="support_case", harness=None, task=None):
    """Start the runner. With on_event, its structured stderr logs are streamed to the callback."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CRASH_", "BARRIER_", "LAB_STEP"))}
    env.update(extra_env or {})
    stderr = subprocess.PIPE if on_event else (None if os.environ.get("LAB_TRACE") else subprocess.DEVNULL)
    proc = subprocess.Popen(
        [sys.executable, "-m", "runner.main", "--run-id", run_id, "--mode", mode, "--seed", str(seed),
         "--agent", agent, *(["--harness", harness] if harness else []),
         *(["--task", json.dumps(task)] if task else [])],
        env=env, stderr=stderr, text=bool(on_event))
    proc.pump = None
    if on_event:
        def pump():
            for line in proc.stderr:
                try:
                    on_event(json.loads(line))
                except ValueError:
                    pass
        proc.pump = threading.Thread(target=pump, daemon=True)
        proc.pump.start()
    return proc


def _finish(proc, timeout=None):
    code = proc.wait(timeout=timeout)
    if proc.pump:
        proc.pump.join(2)           # flush remaining log events before reporting anything else
    return code


def agent_key(agent: str) -> str:
    """Filesystem/DB-safe key for an agent; card agents include a content hash so edits get a new reference."""
    if agent.endswith(".json") and os.path.isfile(agent):
        digest = hashlib.sha256(open(agent, "rb").read()).hexdigest()[:8]
        return re.sub(r"[^A-Za-z0-9_]", "_", os.path.basename(agent)[:-5]) + "_" + digest
    return re.sub(r"[^A-Za-z0-9_]", "_", agent)


def run_reference(conn, seed: int, agent: str = "support_case") -> str:
    """No-crash durable run; returns its run_id, the reference for this task input."""
    _ensure_schema_once()
    run_id = f"ref-{agent_key(agent)}-{seed}"
    if conn.execute("SELECT 1 FROM runs WHERE run_id=%s", (run_id,)).fetchone() is None:
        code = _finish(_spawn(run_id, "durable", seed, agent=agent), RECOVERY_TIMEOUT_S)
        assert code == 0, f"reference run failed (exit {code})"
    return run_id


def run_plain(trial: dict, on_event=None, step_delay: float = 0) -> int:
    """A real run: no crash injected. trial: {run_id, seed, mode, agent, harness, task}. Returns the exit code."""
    _ensure_schema_once()
    def emit(event, **kw):
        if on_event:
            on_event({"event": event, "run_id": trial["run_id"], **kw})
    emit("harness_spawn", boundary="-", step=0)
    env = {"LAB_STEP_DELAY": str(step_delay)} if step_delay else {}
    proc = _spawn(trial["run_id"], trial["mode"], trial["seed"], env, on_event,
                  trial.get("agent", "support_case"), trial.get("harness"), trial.get("task"))
    try:
        code = _finish(proc, RECOVERY_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        proc.kill()
        code = _finish(proc)
    emit("run_done", exit_code=code)
    return code


def reference_effect_steps(conn, ref_run_id: str) -> list:
    """Steps that actually had an effect in the no-crash reference run (valid crash targets for THIS task).

    Needed for agents whose steps are not known in advance (a model chooses them), and harmless for fixed ones.
    """
    aids = []
    for t in verify.STORES:
        aids += [r[0] for r in conn.execute(f"SELECT DISTINCT logical_action_id FROM {t} WHERE run_id=%s", (ref_run_id,))]
    return sorted({int(a.split("_", 1)[0]) for a in aids})


def run_trial(conn, trial: dict, ref_run_id: str, on_event=None, step_delay: float = 0) -> dict:
    """trial: {trial_id, seed, mode, boundary, step}. Fresh run_id per trial = isolation."""
    _ensure_schema_once()
    run_id = re.sub(r"[^A-Za-z0-9_]", "_", str(trial["mode"])) + f"-{trial['trial_id']}"
    row = {**trial, "run_id": run_id, "crash_reached": False, "logical_action_id": None,
           "exit_code": None, "recovery_attempts": 0, "recovery_seconds": None}
    agent, harness = trial.get("agent", "support_case"), trial.get("harness")
    row["agent"] = agent
    base_env = {"LAB_STEP_DELAY": str(step_delay)} if step_delay else {}

    def emit(event, **kw):
        if on_event:
            on_event({"event": event, "run_id": run_id, **kw})

    with tempfile.TemporaryDirectory() as barrier_dir:
        emit("harness_spawn", boundary=trial["boundary"], step=trial["step"])
        proc = _spawn(run_id, trial["mode"], trial["seed"], {
            **base_env, "CRASH_BOUNDARY": trial["boundary"], "CRASH_STEP": str(trial["step"]),
            "BARRIER_DIR": barrier_dir}, on_event, agent, harness)
        barrier = os.path.join(barrier_dir, "reached.json")
        deadline = time.monotonic() + CRASH_WAIT_S
        while time.monotonic() < deadline and proc.poll() is None and not os.path.exists(barrier):
            time.sleep(0.02)
        if os.path.exists(barrier):
            row["crash_reached"] = True
            row["logical_action_id"] = json.load(open(barrier))["logical_action_id"]
            emit("harness_crash_reached", action=row["logical_action_id"])
            proc.kill()                                   # hard kill, no graceful shutdown
        elif proc.poll() is None:
            proc.kill()
        row["exit_code"] = _finish(proc)
        emit("harness_killed", exit_code=row["exit_code"], crash_reached=row["crash_reached"])

    if row["crash_reached"]:
        t0 = time.monotonic()
        for _ in range(MAX_RESTARTS):
            row["recovery_attempts"] += 1
            emit("harness_restart", attempt=row["recovery_attempts"])
            try:
                code = _finish(_spawn(run_id, trial["mode"], trial["seed"], base_env, on_event, agent, harness),
                               RECOVERY_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                continue
            if code == 0:
                row["recovery_seconds"] = round(time.monotonic() - t0, 3)
                break

    row.update(verify.verify(conn, run_id, ref_run_id))
    # An unreached crash point means the trial didn't test anything: never count it as success.
    if not row["crash_reached"]:
        row["resume_success"] = False
    emit("harness_verdict", **{k: row[k] for k in (
        "resume_success", "matches_reference", "duplicate_effects", "missing_effects",
        "incomplete", "run_status", "recovery_seconds")})
    return row
