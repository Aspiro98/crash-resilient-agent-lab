"""LLM client interface, stub models, and call logging.

A client answers one question: "given the task and what has happened so far, what should the agent do
next?" It returns a decision, either a tool call {"tool": ..., "args": {...}} or {"final": "message"}.

Only stub models exist in this version (no API key, no cost). The stub can be told to behave like a
model whose answers VARY between calls, which is exactly what makes a journal necessary:
  stub_pick = "first"   always the first alternative (deterministic)
              "rotate"  alternative number (previous calls for this step) % n, so re-asking after a
                        restart deterministically gives a different answer
              "random"  a genuinely random alternative

Every call is recorded in llm_calls (the decision itself is journaled by the harness before it is acted on).
"""
import json
import os
import random
from dataclasses import dataclass, field


class LLMDecisionError(Exception):
    """The model asked for something the agent is not allowed to do (unknown tool, bad arguments...)."""


@dataclass
class LLMResponse:
    decision: dict
    prompt_tokens: int = 0
    completion_tokens: int = 0
    cost_usd: float = 0.0
    already_recorded: bool = False      # the caller need not log it (a recording wrapper already did)


# --- per-process run context: a runner process executes exactly one run -------------------------
_ctx = {"conn": None, "run_id": None}


def configure(conn, run_id) -> None:
    _ctx.update(conn=conn, run_id=run_id)


def calls_so_far(step: int) -> int:
    conn, run_id = _ctx["conn"], _ctx["run_id"]
    if conn is None:
        return 0
    return conn.execute("SELECT count(*) FROM llm_calls WHERE run_id=%s AND step=%s", (run_id, step)).fetchone()[0]


def record_call(model: str, step: int, resp: LLMResponse) -> None:
    conn, run_id = _ctx["conn"], _ctx["run_id"]
    if conn is None:
        return
    conn.execute(
        "INSERT INTO llm_calls (run_id, step, model, response, prompt_tokens, completion_tokens, cost_usd) "
        "VALUES (%s,%s,%s,%s::jsonb,%s,%s,%s)",
        (run_id, step, model, json.dumps(resp.decision), resp.prompt_tokens, resp.completion_tokens, resp.cost_usd))


# --- clients -----------------------------------------------------------------------------------
@dataclass
class StubPlanClient:
    """Follows a scripted plan; each plan position lists the alternatives the 'model' might choose."""
    model: str
    plan: list
    pick: str = "first"
    _rng: random.Random = field(default_factory=random.SystemRandom, repr=False)

    def decide(self, system: str, task: dict, history: list, tools: list, step: int) -> LLMResponse:
        alts = self.plan[step - 1] if step - 1 < len(self.plan) else [{"final": "Done."}]
        if self.pick == "rotate":
            i = calls_so_far(step) % len(alts)
        elif self.pick == "random":
            i = self._rng.randrange(len(alts))
        else:
            i = 0
        decision = alts[i]
        prompt = (len(system) + len(json.dumps(task)) + len(json.dumps(history))) // 4
        return LLMResponse(decision, prompt, max(1, len(json.dumps(decision)) // 4), 0.0)


def make_client(card: dict):
    model = card.get("model", "")
    if model == "stub:plan":
        client = StubPlanClient(model, card["stub_plan"], card.get("stub_pick", "first"))
    elif model.startswith("replay:"):
        from runner import cassette                      # lazy: cassette imports this module
        client = cassette.ReplayClient(model[len("replay:"):], card.get("replay_pick", "rotate"))
    else:
        raise ValueError(f"model {model!r} is not available in this version ('stub:plan' or 'replay:<cassette>')")
    path = os.environ.get("LAB_CASSETTE_RECORD")         # set by experiments.record_cassette only
    if path:
        from runner import cassette
        client = cassette.RecordingClient(client, path, int(os.environ.get("LAB_CASSETTE_SAMPLES", "3")))
    return client
