"""Cassettes: record a model's answers once, replay them later (repeatable, free).

Why: a live model answers differently each time, so a crash test cannot compare against a "reference" or be
repeated, and every trial would cost money. A cassette fixes that. The recorder runs the agent once and, at each
step, asks the model several times; every answer is saved. Replay then serves those saved answers, and a
journal-less harness that re-asks after a crash gets a *different recorded answer*, exactly as a real model might.

Entries are keyed by (step, hash of what happened so far). If a replay wanders onto a path that was never
recorded, it falls back to the recorded answers for that step; if the step itself was never recorded it fails
visibly rather than inventing an answer.

Cassettes hold the task text and the model's outputs. Treat them like any recorded data: do not commit them
if that content is sensitive.
"""
import hashlib
import json
import os
import random
import re
import tempfile

from runner import llm

DIR = os.path.join(os.path.dirname(__file__), "..", "cassettes")
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,40}$")


def path_for(name: str) -> str:
    return os.path.join(DIR, f"{name}.json")


def history_key(history: list) -> str:
    """Stable fingerprint of 'what has happened so far' (tools and their results, in order)."""
    canon = json.dumps([[h["tool"], h["result"]] for h in history], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canon.encode()).hexdigest()[:16]


def _decision_ok(d) -> bool:
    return isinstance(d, dict) and (
        (set(d) == {"final"} and isinstance(d["final"], str)) or (set(d) == {"tool", "args"} and isinstance(d["tool"], str) and isinstance(d["args"], dict)))


def validate(data) -> list:
    if not isinstance(data, dict) or data.get("version") != 1:
        return ["not a version-1 cassette"]
    entries = data.get("entries")
    if not isinstance(entries, list) or not entries:
        return ["cassette has no entries"]
    errs = []
    for i, e in enumerate(entries):
        if not (isinstance(e, dict) and isinstance(e.get("step"), int) and e["step"] >= 1
                and isinstance(e.get("history_key"), str) and isinstance(e.get("samples"), list) and e["samples"]
                and all(_decision_ok(s) for s in e["samples"])):
            errs.append(f"entry {i + 1} is malformed")
    return errs[:5]


def load(name: str) -> dict:
    if not NAME_RE.match(name or ""):
        raise ValueError(f"bad cassette name {name!r}")
    path = path_for(name)
    if not os.path.isfile(path):
        raise ValueError(f"cassette '{name}' not found (record one with: python -m experiments.record_cassette)")
    try:
        data = json.load(open(path, encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ValueError(f"cassette '{name}' is unreadable: {e}")
    errs = validate(data)
    if errs:
        raise ValueError(f"cassette '{name}' is invalid: " + "; ".join(errs))
    return data


def steps_first_samples(data: dict) -> list:
    """For each recorded step (ascending), the alternatives of its first entry: the main recorded path."""
    by_step = {}
    for e in data["entries"]:
        by_step.setdefault(e["step"], e["samples"])
    return [by_step[k] for k in sorted(by_step)]


class RecordingClient:
    """Wraps a real/stub client: asks it `samples` times per step, saves every answer, follows the first."""

    def __init__(self, inner, path: str, samples: int = 3):
        self.inner, self.path, self.samples, self.model = inner, path, max(1, min(int(samples), 10)), inner.model
        self.data = {"version": 1, "source_model": inner.model, "samples_per_step": self.samples, "task": None, "entries": []}

    def decide(self, system, task, history, tools, step):
        self.data["task"] = self.data["task"] or task
        first, decisions = None, []
        for _ in range(self.samples):
            r = self.inner.decide(system, task, history, tools, step)
            llm.record_call(self.model, step, r)           # every sample is a real call: log tokens and cost
            decisions.append(r.decision)
            first = first or r
        self.data["entries"].append({"step": step, "history_key": history_key(history), "samples": decisions})
        self._save()
        return llm.LLMResponse(first.decision, first.prompt_tokens, first.completion_tokens, first.cost_usd,
                               already_recorded=True)

    def _save(self) -> None:
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(self.path), suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(self.data, f, indent=1)
        os.replace(tmp, self.path)


class ReplayClient:
    def __init__(self, name: str, pick: str = "rotate"):
        self.model, self.pick = f"replay:{name}", pick
        self.entries = load(name)["entries"]
        self._rng = random.SystemRandom()

    def decide(self, system, task, history, tools, step):
        key = history_key(history)
        entry = next((e for e in self.entries if e["step"] == step and e["history_key"] == key), None) \
            or next((e for e in self.entries if e["step"] == step), None)
        if entry is None:
            raise llm.LLMDecisionError(f"the cassette has no recording for step {step}")
        n = len(entry["samples"])
        i = llm.calls_so_far(step) % n if self.pick == "rotate" else (self._rng.randrange(n) if self.pick == "random" else 0)
        return llm.LLMResponse(entry["samples"][i])
