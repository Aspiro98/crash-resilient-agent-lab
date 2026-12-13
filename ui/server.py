"""Local demo UI: python -m ui.server  ->  http://127.0.0.1:8765

Standard library only. Binds to loopback and runs trials through the same harness as the experiment.

Security model: the browser may only choose from SERVER-SIDE allowlists (built-in agents, cards in
agent_cards/, and the HARNESSES table below). It can never name a harness module or file path, because
a harness is code. Pasted agent cards are pure data and are validated before anything runs.
Requests must come from the loopback Host and POSTs must be JSON (blocks cross-site form posts / DNS rebinding).
"""
import glob
import json
import math
import os
import re
import shutil
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from examples.checkpoint_only_harness import CheckpointOnlyHarness
from harness import controller, tuner
from runner import agentcard, agents
from runner.db import connect, ensure_schema
from runner.harness import BUILTIN, SWITCHES, config_label, config_spec, parse_config

HERE = os.path.dirname(__file__)
CARDS_DIR = os.path.join(HERE, "..", "agent_cards")
HOST, PORT = "127.0.0.1", 8765
BOUNDARIES = set("ABCDE")
# label -> (spec passed to the runner, description). Allowlist: the client picks labels only.
HARNESSES = {
    "naive": (None, BUILTIN["naive"].description),
    "durable": (None, BUILTIN["durable"].description),
    "checkpoint_only": ("examples.checkpoint_only_harness:CheckpointOnlyHarness",
                        CheckpointOnlyHarness.description + " (example of a user-supplied harness)"),
}
JOBS: dict[str, dict] = {}
MAX_BODY = 64 * 1024


def card_path(agent_id: str):
    m = re.fullmatch(r"card:([a-z0-9_]+)", agent_id or "")
    return os.path.join(CARDS_DIR, f"{m.group(1)}.json") if m else None


def save_card(card, overwrite: bool) -> str:
    errs = agentcard.validate(card)
    if errs:
        raise ValueError("invalid agent card:\n- " + "\n- ".join(errs))
    name = card["name"]
    if name in agents.AGENTS:
        raise ValueError(f"'{name}' is the name of a built-in agent; choose another name")
    path = os.path.join(CARDS_DIR, f"{name}.json")
    if os.path.exists(path) and not overwrite:
        raise ValueError(f"an agent named '{name}' already exists; tick Overwrite to replace it")
    os.makedirs(CARDS_DIR, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(card, f, indent=2)
    return f"card:{name}"


def validate_inputs(agent, inputs) -> dict:
    """Task inputs for a real run: only fields the agent declares, with safe values."""
    if inputs is None:
        return {}
    if not isinstance(inputs, dict):
        raise ValueError("inputs must be an object")
    fields, out = agent.task_fields or {}, {}
    for k, v in inputs.items():
        if k not in fields:
            raise ValueError(f"unknown input '{k}'; this agent takes: {', '.join(fields) or 'no inputs'}")
        if v in ("", None):
            continue                                              # blank = use the default
        spec = fields[k]
        if spec["kind"] == "text":
            if not isinstance(v, str) or len(v) > 2000 or any(ord(c) < 32 and c not in "\n\t" for c in v):
                raise ValueError(f"input '{k}' must be text (up to 2000 characters)")
        elif spec["kind"] == "choice":
            if v not in spec["options"]:
                raise ValueError(f"input '{k}' must be one of {spec['options']}")
        else:
            try:
                x = float(v)
            except (TypeError, ValueError):
                raise ValueError(f"input '{k}' must be a number")
            if isinstance(v, bool) or not math.isfinite(x) or not 0 <= x <= 1e9:
                raise ValueError(f"input '{k}' must be a number between 0 and 1,000,000,000")
            v = int(x) if x == int(x) else x
        out[k] = v
    return out


# ----------------------------------------------------------------- agents
def _agent_entry(agent_id: str, a, source: str) -> dict:
    labels = a.step_labels
    return {"id": agent_id, "name": a.name, "description": a.description, "source": source, "kind": a.kind,
            "steps": [{"n": n, "label": labels[n - 1] if labels else f"step {n}"} for n in a.effect_steps],
            "task_fields": a.task_fields or {}}


def meta() -> dict:
    out = [_agent_entry(name, a, "built-in") for name, a in agents.AGENTS.items()]
    for path in sorted(glob.glob(os.path.join(CARDS_DIR, "*.json"))):
        stem = os.path.basename(path)[:-5]
        if not re.fullmatch(r"[a-z0-9_]+", stem):
            continue
        try:
            out.append(_agent_entry(f"card:{stem}", agentcard.load(path), "agent card"))
        except SystemExit:
            continue                                         # invalid card on disk: don't offer it
    example = ""
    p = os.path.join(CARDS_DIR, "gift_card_bot.json")
    if os.path.isfile(p):
        example = open(p, encoding="utf-8").read()
    return {"agents": out, "example_card": example,
            "harnesses": [{"label": k, "description": v[1]} for k, v in HARNESSES.items()],
            "switches": [{"key": k, "description": d} for k, d in SWITCHES.items()],
            "requirements": [{"key": k, "description": v[0]} for k, v in tuner.REQUIREMENTS.items()]}


def resolve_agent(agent_id: str, card, tmpdir: str):
    """Return (spec string for the runner, Agent) or raise ValueError with a user-facing message."""
    if agent_id in agents.AGENTS:
        return agent_id, agents.AGENTS[agent_id]
    if agent_id == "custom":
        if not isinstance(card, dict):
            raise ValueError("paste an agent card (JSON object)")
        errs = agentcard.validate(card)
        if errs:
            raise ValueError("invalid agent card:\n- " + "\n- ".join(errs))
        path = os.path.join(tmpdir, "custom_card.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(card, f)
        return path, agentcard.build(card)
    m = re.fullmatch(r"card:([a-z0-9_]+)", agent_id or "")
    path = os.path.join(CARDS_DIR, f"{m.group(1)}.json") if m else None
    if path and os.path.isfile(path):
        try:
            return path, agentcard.load(path)
        except SystemExit as e:
            raise ValueError(str(e))
    raise ValueError("unknown agent")


# -------------------------------------------------------------------- jobs
def start_job(seed, boundary, step, agent_spec, targets, delay, tmpdir) -> str:
    job_id = uuid.uuid4().hex[:8]
    job = {"events": [], "lock": threading.Lock(), "running": len(targets), "error": None}
    JOBS[job_id] = job

    def add(label, ev):
        with job["lock"]:
            job["events"].append({"i": len(job["events"]), "mode": label, "t": round(time.time(), 3), **ev})

    def finished():
        with job["lock"]:
            job["running"] -= 1
            last = job["running"] <= 0
        if last:
            shutil.rmtree(tmpdir, ignore_errors=True)

    def run_label(label, spec, ref):
        conn = connect()
        try:
            trial = {"trial_id": f"ui-{job_id}", "seed": seed, "mode": label, "boundary": boundary, "step": step,
                     "agent": agent_spec, "harness": spec}
            controller.run_trial(conn, trial, ref, on_event=lambda ev: add(label, ev), step_delay=delay)
        except Exception as e:                       # surface failures in the UI, never hide them
            add(label, {"event": "error", "error": repr(e)})
        finally:
            conn.close()
            finished()

    def orchestrate():
        try:
            conn = connect()
            ref = controller.run_reference(conn, seed, agent_spec)   # once, before the harnesses start
            conn.close()
        except Exception as e:
            job["error"] = repr(e)
            job["running"] = 0
            shutil.rmtree(tmpdir, ignore_errors=True)
            return
        for label, spec in targets:
            threading.Thread(target=run_label, args=(label, spec, ref), daemon=True).start()

    threading.Thread(target=orchestrate, daemon=True).start()
    return job_id


def start_run_job(spec, agent, label, harness_spec, inputs, delay, tmpdir) -> tuple:
    """A real run (no crash injected) of an agent under one harness, with the user's inputs."""
    job_id, run_id = uuid.uuid4().hex[:8], "run-" + uuid.uuid4().hex[:8]
    job = {"events": [], "lock": threading.Lock(), "running": 1, "error": None}
    JOBS[job_id] = job
    task = {k: v for k, v in {**agent.make_task(1), **inputs}.items() if k != "seed"}

    def add(ev):
        with job["lock"]:
            job["events"].append({"i": len(job["events"]), "mode": "run", "t": round(time.time(), 3), **ev})

    def work():
        try:
            controller.run_plain({"run_id": run_id, "seed": 1, "mode": re.sub(r"[^A-Za-z0-9_]", "_", label),
                                  "agent": spec, "harness": harness_spec, "task": task}, add, delay)
        except Exception as e:
            add({"event": "error", "error": repr(e)})
        finally:
            with job["lock"]:
                job["running"] = 0
            shutil.rmtree(tmpdir, ignore_errors=True)

    threading.Thread(target=work, daemon=True).start()
    return job_id, run_id


def history(limit: int = 25) -> list:
    conn = connect()
    try:
        rows = conn.execute("SELECT run_id, mode, agent, status, created_at, task FROM runs "
                            "WHERE run_id LIKE 'run-%%' ORDER BY created_at DESC LIMIT %s", (limit,)).fetchall()
        return [{"run_id": r[0], "harness": r[1], "agent": r[2], "status": r[3],
                 "created_at": r[4].isoformat(timespec="seconds"), "task": r[5]} for r in rows]
    finally:
        conn.close()


def start_tune_job(agent_spec, requirements, tmpdir) -> str:
    job_id = uuid.uuid4().hex[:8]
    job = {"events": [], "lock": threading.Lock(), "running": 1, "error": None}
    JOBS[job_id] = job

    def add(ev):
        with job["lock"]:
            job["events"].append({"i": len(job["events"]), "mode": "tune", "t": round(time.time(), 3), **ev})

    def work():
        conn = connect()
        try:
            tuner.tune(conn, agent_spec, requirements, on_event=add)
        except Exception as e:
            add({"event": "error", "error": repr(e)})
        finally:
            conn.close()
            with job["lock"]:
                job["running"] = 0
            shutil.rmtree(tmpdir, ignore_errors=True)

    threading.Thread(target=work, daemon=True).start()
    return job_id


def snapshot(run_id: str) -> dict:
    conn = connect()
    try:
        out = {"effects": [], "steps": []}
        for t in ("cases", "outbox", "credit_ledger"):
            for rid, aid, payload in conn.execute(
                    f"SELECT id, logical_action_id, payload FROM {t} WHERE run_id=%s ORDER BY id", (run_id,)):
                out["effects"].append({"table": t, "id": rid, "action": aid, "payload": payload})
        for aid, state, attempts in conn.execute(
                "SELECT logical_action_id, state, attempts FROM steps WHERE run_id=%s ORDER BY logical_action_id",
                (run_id,)):
            out["steps"].append({"action": aid, "state": state, "attempts": attempts})
        return out
    finally:
        conn.close()


# ----------------------------------------------------------------- http
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):          # keep the console quiet
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _guard(self) -> bool:
        port = self.server.server_address[1]
        if self.headers.get("Host", "") not in {f"127.0.0.1:{port}", f"localhost:{port}"}:
            self._json({"error": "forbidden host"}, 403)
            return False
        return True

    def do_GET(self):
        if not self._guard():
            return
        u = urlparse(self.path)
        q = parse_qs(u.query)
        if u.path == "/":
            body = open(os.path.join(HERE, "index.html"), "rb").read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")      # always serve the current page
            self.end_headers()
            self.wfile.write(body)
        elif u.path == "/api/meta":
            self._json(meta())
        elif u.path == "/api/history":
            self._json({"runs": history()})
        elif u.path == "/api/agents/get":
            path = card_path(q.get("id", [""])[0])
            if not path or not os.path.isfile(path):
                return self._json({"error": "unknown agent card"}, 404)
            self._json({"card": json.load(open(path, encoding="utf-8"))})
        elif u.path == "/api/events":
            job = JOBS.get(q.get("job", [""])[0])
            if not job:
                return self._json({"error": "unknown job"}, 404)
            since = int(q.get("since", ["0"])[0])
            with job["lock"]:
                self._json({"events": job["events"][since:], "done": job["running"] <= 0, "error": job["error"]})
        elif u.path == "/api/snapshot":
            run_id = q.get("run_id", [""])[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]+", run_id):
                return self._json({"error": "bad run_id"}, 400)
            self._json(snapshot(run_id))
        else:
            self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._guard():
            return
        path = urlparse(self.path).path
        if path not in ("/api/run", "/api/tune", "/api/runs", "/api/agents/save", "/api/agents/delete",
                        "/api/agents/validate"):
            return self._json({"error": "not found"}, 404)
        if not self.headers.get("Content-Type", "").startswith("application/json"):
            return self._json({"error": "JSON required"}, 415)
        length = int(self.headers.get("Content-Length", 0))
        if length > MAX_BODY:
            return self._json({"error": "request too large"}, 413)
        tmpdir = tempfile.mkdtemp(prefix="lab_ui_")
        try:
            req = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(req, dict):
                raise ValueError("request must be a JSON object")
            if path == "/api/agents/validate":                 # no side effects: lets the builder show live errors
                shutil.rmtree(tmpdir, ignore_errors=True)
                return self._json({"errors": agentcard.validate(req.get("card"))})
            if path == "/api/agents/save":
                shutil.rmtree(tmpdir, ignore_errors=True)
                return self._json({"id": save_card(req.get("card"), bool(req.get("overwrite")))})
            if path == "/api/agents/delete":
                shutil.rmtree(tmpdir, ignore_errors=True)
                target = card_path(str(req.get("id", "")))
                if not target or not os.path.isfile(target):
                    raise ValueError("unknown agent card")
                os.remove(target)
                return self._json({"deleted": req["id"]})
            spec, agent = resolve_agent(str(req.get("agent", "")), req.get("card"), tmpdir)
            if path == "/api/tune":
                reqs = [r for r in req.get("requirements", []) if r in tuner.REQUIREMENTS] or ["same_final_state"]
                return self._json({"job": start_tune_job(spec, reqs, tmpdir)})
            if path == "/api/runs":
                ensure_schema(connect())
                if req.get("harness_config") is not None:
                    options = parse_config(req["harness_config"] if isinstance(req["harness_config"], dict) else {})
                    label, hspec = "custom: " + config_label(options), config_spec(options)
                elif req.get("harness") in HARNESSES:
                    label, hspec = req["harness"], HARNESSES[req["harness"]][0]
                else:
                    raise ValueError("choose a harness")
                inputs = validate_inputs(agent, req.get("inputs"))
                delay = min(max(float(req.get("delay", 0.4)), 0.0), 3.0)
                job, run_id = start_run_job(spec, agent, label, hspec, inputs, delay, tmpdir)
                return self._json({"job": job, "run_id": run_id})
            seed, boundary, step = int(req["seed"]), str(req["boundary"]), int(req["step"])
            targets = [(h, HARNESSES[h][0]) for h in req.get("harnesses", []) if h in HARNESSES]
            if req.get("harness_config") is not None:                 # a harness built from switches (data only)
                options = parse_config(req["harness_config"] if isinstance(req["harness_config"], dict) else {})
                targets.append(("custom: " + config_label(options), config_spec(options)))
            delay = min(max(float(req.get("delay", 0.4)), 0.0), 3.0)
            if boundary not in BOUNDARIES or not targets or not 0 <= seed < 10**9:
                raise ValueError("invalid parameters")
            if step not in agent.effect_steps:
                raise ValueError(f"step {step} is not a crash target for this agent: choose from {list(agent.effect_steps)}")
        except (KeyError, TypeError) as e:
            shutil.rmtree(tmpdir, ignore_errors=True)
            return self._json({"error": f"invalid parameters ({e!r})"}, 400)
        except ValueError as e:                       # includes JSON decode errors
            shutil.rmtree(tmpdir, ignore_errors=True)
            return self._json({"error": str(e)}, 400)
        self._json({"job": start_job(seed, boundary, step, spec, targets, delay, tmpdir)})


def main() -> None:
    print(f"Crash lab UI: http://{HOST}:{PORT}  (Ctrl+C to stop)")
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()


if __name__ == "__main__":
    main()
