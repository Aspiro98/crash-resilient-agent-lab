# Crash-Resilient Agent Execution Lab

**What happens when a tool-using agent crashes after an effect commits but before it records success?**

A reproducible fault-injection experiment: kill a tool-using agent process at named boundaries, restart it, and measure whether durable decision state, checkpoints and atomic idempotency prevent lost work and duplicate observable effects. It is a controlled reliability experiment, not an agent framework, and the "agent" is a deterministic policy, **not an LLM benchmark**.

## Results

50 seeded crash scenarios, each applied once to each mode (100 runs), stratified across four crash boundaries. Raw per-trial data: `experiments/results.csv` / `results.jsonl`.

| Mode | Resume success | Duplicate effects (total) | Trials with duplicates | Incomplete runs |
|---|---|---|---|---|
| Naive | 11 / 50 (22%) | 90 | 39 | 0 |
| Durable | 50 / 50 (100%) | 0 | 0 | 0 |
| No-crash reference | (defines the expected final state) | 0 | 0 | 0 |

Resume success by crash boundary:

| Boundary | What is killed | Naive | Durable |
|---|---|---|---|
| A | before the effect transaction | 5/13 | 13/13 |
| B | after effect commit, before checkpoint | 0/13 | 13/13 |
| C | after checkpoint | 0/12 | 12/12 |
| D | inside the effect transaction (uncommitted) | 6/12 | 12/12 |

Notes on reading this:
- Naive "incomplete" is 0 because the naive runner always re-runs to the end; its failures are **duplicate effects**, not lost work. Naive only succeeds when nothing had committed yet (A or D at step 1).
- Durable recovery time (diagnostic): median 0.39 s, max 0.53 s from restart to completion. This is dominated by Python process start-up.
- The full experiment was run twice from a freshly reset database: **0 of 100 trials differed** (state hash, duplicates, outcome).

### The naive baseline is deliberately weak
Naive keeps all progress in memory and restarts the task from the beginning, with fake tools that accept repeated calls (no hidden dedup). That makes duplicates observable by design. The comparison shows what the recovery mechanism buys on identical scenarios. It does not show that naive is a realistic production design.

## Architecture

```mermaid
flowchart LR
    H[Harness controller] -- spawn + arm crash --> R[Runner process]
    R -- barrier file at boundary --> H
    H -- SIGKILL / hard terminate --> R
    H -- restart --> R
    R <--> J[(Journal: runs, decisions, steps)]
    R -- one transaction --> T[(tool_receipts + cases / outbox / credit_ledger)]
    V[Verifier] -- reads effect tables --> T
    V -- compares to --> REF[No-crash reference run]
```

Task (deterministic, frozen): `create_case → inspect_case → (escalate | write_summary) → queue_notification → reserve_credit`. The branch is chosen from the persisted `inspect_case` observation, so recovery must restore a *decision*, not just advance a fixed list.

Step states: `PLANNED → STARTED → COMPLETED` (or `FAILED`). **Critical invariant:** a fake tool commits its idempotency receipt and its side effect in one PostgreSQL transaction (`INSERT ... ON CONFLICT`). The runner checkpoint is a separate commit, so on restart a `STARTED` step is reconciled against the committed receipt.

## The ambiguous commit window (real trace)

Replay of trial 1 (boundary B: after effect commit, before checkpoint), durable mode:

```
runner_start  run=durable-1
step_state    01_create_case  STARTED
effect_committed 01_create_case          <- effect + receipt durable
   ... SIGKILL here: runner never records COMPLETED ...
runner_start  run=durable-1              <- restart
reconciled    01_create_case  receipt_found_mark_completed
step_state    01_create_case  COMPLETED  <- not repeated
step_state    02_inspect_case STARTED ... (continues to completion)
runner_done
```

## Run it

Requirements: Python 3.11+, PostgreSQL 16 (Docker Compose provided).

```bash
docker compose up -d --build            # postgres (schema auto-applied) + lab container
docker compose exec lab python -m experiments.run_trials          # full 50 x 2 experiment
docker compose exec lab python -m experiments.run_trials --replay 7 --mode durable   # replay one trial
```

Local without Docker: start any PostgreSQL 16, apply `sql/001_schema.sql`, set `DATABASE_URL` (default `postgresql://lab:lab@localhost:54329/lab`), then `pip install -r requirements.txt`, `python -m pytest`, `python -m experiments.run_trials`. `python -m experiments.reset_db` wipes and re-applies the schema.

A trial is identified by `trial_id` + seed + boundary + step + mode; scenarios are generated from `--master-seed` and written to `experiments/scenarios.json`. Set `LAB_TRACE=1` to see the runner's structured logs (logs are never used to count results; the verifier reads the effect tables).

## Harness card and auto-tuner

A harness can also be assembled from three safety **switches**, with no code (so it is safe to offer in the UI): `journal` (save decisions and step state), `receipts` (idempotency receipt in the same transaction as every effect) and `reconcile` (check receipts for in-progress steps on restart). Spec form: `config:journal=1,receipts=1,reconcile=0`.

The **tuner** tries switch combinations from simplest to most complex and keeps the first that passes every crash test (every boundary x every effectful step x one seed per distinct path the agent can take, so branches are covered), judged by the verifier reading the effect tables:

```bash
python -m experiments.tune --agent refund_bot
python -m experiments.tune --agent agent_cards/gift_card_bot.json --require no_duplicate_effects,no_lost_work
```

For the bundled scripted agents it finds that **receipts alone** are enough, and says why: their decisions are deterministic, so replaying from the start re-derives the same actions and receipts stop them being repeated. A journal matters when decisions can vary between runs (an LLM agent), which scripted agents cannot demonstrate, so the tuner's report says to keep it on in that case. Journal without receipts is correctly rejected (duplicates after "effect committed, not yet recorded").

## Version 2 (in progress): LLM-driven agents

An agent card with `"kind": "llm"` describes an agent whose next action is chosen by a model: instructions, a list of allowed tools with typed parameters, a step limit and a model name (see `runner/llmagent.py`). The model can only call the listed tools plus a built-in `finish`; its output is untrusted (unknown tools and bad arguments are refused, not run); and every choice is a step like any other, so the harness journals it before acting.

**Phase 1 status: stub models only (no API key, no cost).** The stub follows a scripted plan and, in `rotate` mode, gives a different answer every time the same step is asked again, which is exactly how a real model can change its mind after a restart. `agent_cards/refund_assistant.json` is the example. Every model call is recorded in `llm_calls` (model, tokens, cost).

The result this was built to show (`python -m experiments.tune --agent agent_cards/refund_assistant.json`):

| Harness | Outcome |
|---|---|
| no protection | duplicates after a crash |
| receipts only | **fails**: the restart re-asks the model, which now chooses a different action |
| journal only | **fails**: the decision is reused but the effect, already committed, is repeated (no receipt) |
| journal + receipts | passes every crash test; each decision is asked once and then reused |

**Phase 2 additions.**
- **Cassettes** (`runner/cassette.py`): `python -m experiments.record_cassette --agent <llm card> --name x --samples 3` runs the agent once and saves several model answers per step; a card with `"model": "replay:x"` then serves those recorded answers, so crash tests of a model are repeatable and free. On replay, a harness that re-asks a step after a crash gets a *different recorded answer*, as a real model might. `agent_cards/refund_assistant_replay.json` replays `cassettes/refund_assistant_run1.json` and gives the same crash-lab results as the stub. If a replay reaches a step that was never recorded it fails visibly; cassettes contain the task text and model outputs, so don't commit them if that is sensitive.
- **Crash steps come from the reference run** (`controller.reference_effect_steps`), so the lab no longer needs a model's steps to be known in advance.
- **Boundary E** (the agent decided, nothing is journaled yet) plus a `step_conflicts` measure (a step that ended with two different actions). At E a different answer on re-ask is legitimate, so the lab checks consistency (finishes, no duplicates, no conflicts), not equality with the no-crash run. Result: E is harmless for harnesses that journal; harnesses without a journal fail at later steps because the restart replays steps that already committed and the model answers differently.

So for model-driven agents the tuner now requires the journal, unlike the scripted agents where receipts alone suffice. Not yet built: live models (Phase 3, needs your API key), the chat Run tab, and form-builder support for LLM agents (edit them as JSON for now). Caveat: the stub simulates nondeterminism, it does not measure any real model.

## Demo UI (optional)

A small local web page to watch a crash scenario play out, naive and durable side by side: kill, restart, reconcile, and the effect tables with duplicates highlighted. Standard library only, bound to `127.0.0.1`.

```bash
python -m ui.server        # then open http://127.0.0.1:8765
```

The UI has three tabs: **Crash test** (compare harnesses under an injected crash, build a harness from switches, or let the tuner find one), **Run** (run an agent for real with your own inputs under a chosen harness; every run is recorded in a history you can inspect) and **Agents** (save, edit and delete agent cards; saved agents appear in every tab and are stored in `agent_cards/`).

The **Agents** tab has a form-based **agent builder** (no JSON needed): name the agent, declare its inputs, then add steps with buttons: *Do something* (an effect in cases/outbox/credit ledger), *Look something up* (read-only) and *Branch* (pick between two actions based on an earlier result). Dropdowns insert references to inputs and earlier results, the card JSON updates live beside the form, and the server's validator reports problems as you type (the same check that guards saves). The JSON stays editable as an advanced option and can be applied back to the form.

Optional browser-less UI checks (they load the real page in jsdom against a live server and click through the tabs, the builder, a real run and a crash test): `cd tests/ui_smoke && npm install`, then `pytest tests/test_ui_smoke.py` (skipped automatically without Node). They do not check visual layout.

In the Crash test tab, pick an agent (built-in, a card from `agent_cards/`, or paste your own card), a seed, crash boundary and step, choose which harnesses to compare, then press Run. The browser can only choose harnesses from a server-side allowlist (naive, durable, the bundled checkpoint-only example); it can never load code, and requests are limited to the loopback host with JSON bodies. It uses the same harness as the experiment (a fresh run id per click); it is a viewer for single scenarios, not a replacement for the 50-trial results above.

## Bring your own agent and harness

The lab separates three things: the **agent** (what to do), the **harness** (how it is executed and recovered) and the **tests** (crash it, check the result).

- **Agents** live in `runner/agents.py` (`support_case`, `refund_bot`). Pick one with `--agent`.
- **Harnesses** follow a small contract documented in `runner/harness.py`: a class with `run(conn, run_id, agent, task)` that is safe to call again after a crash and calls the crash hooks. Built in: `naive`, `durable`.
- **Your own harness**: write the class, then crash-test it next to the built-ins:

```bash
python -m experiments.run_trials --agent refund_bot --n 40   --harness mine=examples.checkpoint_only_harness:CheckpointOnlyHarness
```

It prints the usual table plus a plain-language report per harness (what failed, at which crash point, and the usual fix). The bundled example, a harness that journals steps but has no idempotency receipts, is correctly flagged: it recovers at boundaries A, C and D and fails every time at B (duplicates after "effect committed, not yet recorded").

### Agent cards: describe an agent without writing Python

An agent can be a plain JSON file (data only, never code). Steps are executed in order; steps with a `store` + `payload` have side effects (crash targets), a `read` step observes earlier state, and a `choose` step branches on an observation. See `agent_cards/gift_card_bot.json` and the format notes at the top of `runner/agentcard.py`.

```bash
python -m runner.agentcard agent_cards/gift_card_bot.json        # validate; prints clear errors if wrong
python -m experiments.run_trials --agent agent_cards/gift_card_bot.json --n 40
```

Limits: custom harness code runs unsandboxed on your machine (local use only), and agent effects must go through the three shared stores so the verifier can read them.

## What is and isn't demonstrated

- **Demonstrated:** no duplicate observable *local* effects when all writes go through transactional PostgreSQL tools with idempotency receipts, across the four tested crash boundaries, for this task.
- **Not demonstrated:** exactly-once process execution, exactly-once LLM inference, safety against arbitrary third-party APIs, or distributed transactions across independent systems. An external service needs its own idempotency key or a reconciliation API, otherwise an ambiguous request cannot always be resolved safely.

## Limitations and honest caveats

- Single runner per trial. No concurrency, leases or row locking (a racing second worker is the natural next experiment).
- Boundary D kills mid-transaction, so Postgres always rolls back; a kill landing *exactly* at COMMIT is covered by boundary B, not separately.
- Only the four effectful steps are crash targets (`inspect_case` is read-only).
- Fresh `run_id` per trial isolates trials; the same fake stores are shared across them.
- Results here come from PostgreSQL 16.4 running natively on Windows, with the runner stopped via `Popen.kill()` (TerminateProcess, a hard kill with no cleanup, equivalent for this purpose to SIGKILL). The Docker Compose path (Linux SIGKILL) has not been run yet.
- 50 scenarios per mode is a small sample; treat percentages as illustrative of the mechanism, not as statistics.

## Layout

```
docker-compose.yml  Dockerfile  requirements.txt
sql/001_schema.sql
runner/{policy,agents,agentcard,llm,llmagent,cassette,harness,executor,recovery,tools,db,main}.py
examples/checkpoint_only_harness.py
harness/{controller,crash_hooks,verify}.py
agent_cards/gift_card_bot.json
ui/{server.py,index.html}
experiments/{run_trials,tune,record_cassette,reset_db}.py
cassettes/
harness/tuner.py  scenarios.json  results.{csv,jsonl}
tests/{test_idempotency,test_recovery,test_platform,test_tuner,test_cards_ui,test_llm_agent,test_cassette,test_ui_smoke}.py + ui_smoke/
```

## Tests

`python -m pytest`: policy determinism; same key + same payload → one effect; same key + different payload rejected; durable recovery at every boundary × every effectful step; replaying a scenario under fresh run ids gives equivalent results (naive and durable).
