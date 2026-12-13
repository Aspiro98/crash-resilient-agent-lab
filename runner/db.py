import json
import os
import sys
import time

import psycopg

DEFAULT_URL = "postgresql://lab:lab@localhost:54329/lab"


def database_url() -> str:
    return os.environ.get("DATABASE_URL", DEFAULT_URL)


def connect(url: str | None = None) -> psycopg.Connection:
    """Autocommit connection; explicit transactions use `with conn.transaction():`."""
    return psycopg.connect(url or database_url(), autocommit=True)


def ensure_schema(conn) -> None:
    """Idempotent upgrades for databases created before a column existed."""
    conn.execute("ALTER TABLE runs ADD COLUMN IF NOT EXISTS task jsonb")
    conn.execute("CREATE TABLE IF NOT EXISTS llm_calls ("
                 "id bigserial PRIMARY KEY, run_id text NOT NULL, step integer NOT NULL, model text NOT NULL, "
                 "response jsonb NOT NULL, prompt_tokens integer NOT NULL DEFAULT 0, "
                 "completion_tokens integer NOT NULL DEFAULT 0, cost_usd numeric(12,6) NOT NULL DEFAULT 0, "
                 "created_at timestamptz NOT NULL DEFAULT now())")
    conn.execute("CREATE INDEX IF NOT EXISTS llm_calls_run ON llm_calls (run_id, step)")


def log(event: str, **fields) -> None:
    """Structured JSON log to stderr. Never used as a source of truth for results."""
    print(json.dumps({"ts": time.time(), "event": event, **fields}), file=sys.stderr, flush=True)
