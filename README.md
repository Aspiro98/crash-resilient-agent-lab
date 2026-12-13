# Crash-Resilient Agent Execution Lab

An agent issues a refund, then crashes before recording that it did. On restart, does it refund twice?

This lab kills a tool-using agent process at chosen points, restarts it, and checks the database for lost or duplicated actions.

## How it works

1. **Journal:** each decision and step is saved before the agent moves on.
2. **Receipt:** an action and its proof are committed in one PostgreSQL transaction.
3. **Reconcile:** on restart, a step with a receipt is marked done instead of repeated.

## Results

50 seeded crash scenarios per mode, across four crash points.

| Mode | Resumed correctly | Duplicate actions |
|---|---|---|
| Naive (restarts from the beginning) | 11 / 50 (22%) | 90 |
| Durable (journal and receipts) | 50 / 50 (100%) | 0 |

Raw data: `experiments/results.csv`.

## Run it

Needs Docker.

```bash
docker compose up -d --build
docker compose exec lab python -m experiments.run_trials
docker compose exec lab python -m pytest
```

## Limits

- The main agent follows fixed rules. It is not an LLM benchmark. The LLM-style agents use stub models.
- The naive baseline is deliberately weak.
- One runner at a time: no concurrency or locking.
- Guarantees apply to local PostgreSQL writes, not to external APIs.
- 50 scenarios is a small sample. The saved results come from Windows with a hard process kill.

Built with Claude Code. Full notes, including the demo UI and custom agents, are in [docs/DETAILS.md](docs/DETAILS.md).
