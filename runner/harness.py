"""The harness contract.

A *harness* decides how an agent is executed and recovered: the loop, where state lives, and what
happens after a crash. The lab treats it as pluggable. To bring your own harness, write a class with a
`run(conn, run_id, agent, task)` method and point the lab at it with `module:ClassName`.

Contract (what the lab needs from a harness)
  - run(conn, run_id, agent, task): execute the task to completion; it will be called AGAIN with the
    same run_id after a crash, so it must be safe to resume (or fail visibly).
  - Get the next action from `agent.next_action(task, history)`; perform effects through
    `agent.apply_effect` (see runner.tools.call_naive / call_durable).
  - Call `harness.crash_hooks.crash_point(boundary, step, logical_action_id)` at boundaries A (before the
    effect), B (after effect commit, before checkpoint) and C (after checkpoint) so the lab can crash it.
    Boundary D lives inside runner.tools. A harness that skips the hooks cannot be crash-tested.

See examples/checkpoint_only_harness.py for a complete example.
"""
import importlib

from runner import executor


class NaiveHarness:
    description = "Progress in memory only; restarts from step 1 after a crash; tools accept repeats."

    def run(self, conn, run_id, agent, task):
        executor.run_naive(conn, run_id, task, agent)


class DurableHarness:
    description = "Journals decisions and steps; atomic idempotency receipts; reconciles STARTED steps on restart."

    def run(self, conn, run_id, agent, task):
        executor.run_durable(conn, run_id, task, agent)


BUILTIN = {"naive": NaiveHarness, "durable": DurableHarness}

# ---- harness card: a harness assembled from safe switches (data only, no user code) ----
SWITCHES = {
    "journal": "Save decisions and step state in the database, so a restart resumes where it stopped.",
    "receipts": "Record an idempotency receipt in the same transaction as every effect, so an action is never repeated.",
    "reconcile": "On restart, check each in-progress step against its receipt before re-running it.",
}


def config_label(options: dict) -> str:
    on = [k for k in SWITCHES if options.get(k)]
    return "+".join(on) if on else "no-protection"


def config_spec(options: dict) -> str:
    return "config:" + ",".join(f"{k}={int(bool(options.get(k)))}" for k in SWITCHES)


def parse_config(spec) -> dict:
    """'config:journal=1,receipts=0' (or a dict) -> {'journal': bool, ...}. Strict: unknown keys are errors."""
    if isinstance(spec, dict):
        pairs = spec.items()
    else:
        body = spec[len("config:"):] if spec.startswith("config:") else spec
        pairs = [p.split("=", 1) if "=" in p else (p, "") for p in body.split(",") if p]
    options = {k: False for k in SWITCHES}
    for k, v in pairs:
        if k not in SWITCHES:
            raise ValueError(f"unknown switch {k!r}; valid switches: {', '.join(SWITCHES)}")
        if v not in (0, 1, True, False, "0", "1"):
            raise ValueError(f"switch {k} must be 0 or 1")
        options[k] = v in (1, True, "1")
    return options


class ConfigurableHarness:
    def __init__(self, journal=False, receipts=False, reconcile=False):
        self.options = {"journal": journal, "receipts": receipts, "reconcile": reconcile}
        self.description = "Switches on: " + (config_label(self.options).replace("+", ", ")
                                              if any(self.options.values()) else "none")

    def run(self, conn, run_id, agent, task):
        o = self.options
        if o["journal"]:
            executor.run_journaled(conn, run_id, task, agent, receipts=o["receipts"], reconcile=o["reconcile"])
        else:
            executor.run_naive(conn, run_id, task, agent, receipts=o["receipts"])


def load_harness(spec: str):
    """Resolve 'naive' | 'durable' | 'package.module:ClassName' to a harness instance."""
    if spec in BUILTIN:
        return BUILTIN[spec]()
    if spec.startswith("config:"):
        try:
            return ConfigurableHarness(**parse_config(spec))
        except ValueError as e:
            raise SystemExit(f"bad harness config: {e}")
    if ":" not in spec:
        raise SystemExit(f"unknown harness {spec!r}: use naive, durable, or module:ClassName")
    module, cls = spec.split(":", 1)
    try:
        harness = getattr(importlib.import_module(module), cls)()    # runs user code: local use only
    except (ImportError, AttributeError) as e:
        raise SystemExit(f"cannot load harness {spec!r}: {e}")
    if not callable(getattr(harness, "run", None)):
        raise SystemExit(f"{spec} does not implement run(conn, run_id, agent, task)")
    return harness
