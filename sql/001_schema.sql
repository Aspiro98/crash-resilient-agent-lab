-- Journal (durable mode only) ------------------------------------------------
CREATE TABLE runs (
    run_id     text PRIMARY KEY,
    mode       text NOT NULL,            -- harness label (naive, durable, or a user-supplied harness)
    agent      text NOT NULL DEFAULT 'support_case',
    seed       integer NOT NULL,
    task       jsonb,                    -- inputs of a real (non-test) run
    status     text NOT NULL DEFAULT 'RUNNING' CHECK (status IN ('RUNNING', 'COMPLETED', 'FAILED')),
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE decisions (
    run_id            text NOT NULL REFERENCES runs(run_id),
    logical_action_id text NOT NULL,
    step              integer NOT NULL,
    tool              text NOT NULL,
    args              jsonb NOT NULL,
    observation       jsonb NOT NULL,   -- the persisted observation that produced this choice
    PRIMARY KEY (run_id, logical_action_id)
);

CREATE TABLE steps (
    run_id            text NOT NULL REFERENCES runs(run_id),
    logical_action_id text NOT NULL,
    state             text NOT NULL CHECK (state IN ('PLANNED', 'STARTED', 'COMPLETED', 'FAILED')),
    attempts          integer NOT NULL DEFAULT 0,
    result            jsonb,
    updated_at        timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, logical_action_id)
);

-- Atomic idempotency receipts: written in the SAME transaction as the effect.
CREATE TABLE tool_receipts (
    run_id            text NOT NULL,
    logical_action_id text NOT NULL,
    payload_hash      text NOT NULL,
    result            jsonb,
    PRIMARY KEY (run_id, logical_action_id)
);

-- Observable side-effect stores ------------------------------------------------
-- Deliberately NO uniqueness here: in naive mode duplicates must stay observable.
-- Durable mode gets its guarantee from tool_receipts, not from these tables.
CREATE TABLE cases (
    id                bigserial PRIMARY KEY,
    run_id            text NOT NULL,
    logical_action_id text NOT NULL,
    payload           jsonb NOT NULL
);
CREATE TABLE outbox (
    id                bigserial PRIMARY KEY,
    run_id            text NOT NULL,
    logical_action_id text NOT NULL,
    payload           jsonb NOT NULL
);
CREATE TABLE credit_ledger (
    id                bigserial PRIMARY KEY,
    run_id            text NOT NULL,
    logical_action_id text NOT NULL,
    payload           jsonb NOT NULL
);
CREATE INDEX ON cases (run_id);
CREATE INDEX ON outbox (run_id);
CREATE INDEX ON credit_ledger (run_id);

-- Every model call an LLM agent makes (the chosen action is journaled separately, in decisions/steps).
CREATE TABLE llm_calls (
    id                bigserial PRIMARY KEY,
    run_id            text NOT NULL,
    step              integer NOT NULL,
    model             text NOT NULL,
    response          jsonb NOT NULL,
    prompt_tokens     integer NOT NULL DEFAULT 0,
    completion_tokens integer NOT NULL DEFAULT 0,
    cost_usd          numeric(12,6) NOT NULL DEFAULT 0,
    created_at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON llm_calls (run_id, step);
