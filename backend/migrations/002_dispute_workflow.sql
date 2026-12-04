-- Two-lens dispute resolution, paired reference evidence, calibration
-- block ledger and case closure for the wax-mold infrared inspection.

-- Versioned lens misjudgment calibration.  Version 0 is the original
-- holdout calibration produced by the run; every reference-photo backfill
-- commits a new version atomically.
CREATE TABLE calibration_states (
    run_id uuid PRIMARY KEY REFERENCES runs(id),
    version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
    rates jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Shift block budget: one unit is one lens calibration setup (at most three
-- dispute molds).  The first claim for a run registers the shift capacity.
CREATE TABLE block_budgets (
    run_id uuid PRIMARY KEY REFERENCES runs(id),
    capacity integer NOT NULL CHECK (capacity BETWEEN 0 AND 500),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- Batches of backfilled paired reference photos, keyed for idempotent replay.
CREATE TABLE reference_batches (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    idempotency_key text,
    actor_id uuid REFERENCES users(id),
    note text,
    response jsonb,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, idempotency_key)
);

-- Reference photos (the run's holdout coupons stay inside the run report and
-- dataset; rows here are补录 evidence) with their scored forecast.
CREATE TABLE reference_photos (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    batch_id uuid REFERENCES reference_batches(id),
    evidence_key text NOT NULL,
    source text NOT NULL DEFAULT 'backfill' CHECK (source IN ('holdout','backfill')),
    lens text NOT NULL CHECK (char_length(lens) BETWEEN 1 AND 32),
    shift_name text NOT NULL CHECK (char_length(shift_name) BETWEEN 1 AND 32),
    phase text NOT NULL CHECK (phase IN ('balanced','pocket_warm','lip_bias')),
    ref_key text NOT NULL,
    pair_id text,
    coupon_id text,
    readings jsonb NOT NULL,
    predicted text NOT NULL,
    peak double precision NOT NULL,
    margin double precision NOT NULL DEFAULT 0,
    correct boolean NOT NULL,
    rate_version integer NOT NULL,
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, evidence_key)
);

CREATE INDEX reference_photos_run_lens ON reference_photos (run_id, lens);
CREATE INDEX reference_photos_refkey ON reference_photos (run_id, ref_key);

-- One dispute case per mold within a run.  Initial judgments and the decision
-- basis are snapshots that later backfills must never rewrite for a case that
-- has already been claimed or closed.
CREATE TABLE dispute_cases (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    mold text NOT NULL CHECK (char_length(mold) BETWEEN 1 AND 32),
    status text NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','waiting_block','scheduled','closed','mismatch')),
    reason text CHECK (reason IS NULL OR reason IN
        ('accuracy_advantage','rate_tie','missing_reference_evidence')),
    winner_lens text,
    rate_version integer,
    initial jsonb NOT NULL,
    decision jsonb NOT NULL DEFAULT '{}'::jsonb,
    retest jsonb,
    accepted_lens text,
    accepted_phase text,
    accepted_reading jsonb,
    closed_at timestamptz,
    block_id uuid,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, mold)
);

CREATE INDEX dispute_cases_run_status ON dispute_cases (run_id, status);
CREATE INDEX dispute_cases_block ON dispute_cases (block_id);

-- Idempotent claim requests.  Replaying the same Idempotency-Key returns the
-- original blocks and never deducts budget again.
CREATE TABLE block_claims (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    idempotency_key text,
    actor_id uuid REFERENCES users(id),
    capacity integer NOT NULL CHECK (capacity BETWEEN 0 AND 500),
    rate_version integer NOT NULL,
    rates_snapshot jsonb NOT NULL,
    summary jsonb NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, idempotency_key)
);

CREATE INDEX block_claims_run ON block_claims (run_id, created_at, id);

-- Issued calibration blocks.  Each row consumes exactly one budget unit and
-- remains charged even when its cases later fail closure.
CREATE TABLE calibration_blocks (
    id uuid PRIMARY KEY,
    run_id uuid NOT NULL REFERENCES runs(id),
    claim_id uuid NOT NULL REFERENCES block_claims(id),
    block_no integer NOT NULL CHECK (block_no >= 1),
    lens text NOT NULL,
    rate_version integer NOT NULL,
    rates_snapshot jsonb NOT NULL,
    checks_snapshot jsonb NOT NULL,
    status text NOT NULL DEFAULT 'issued' CHECK (status IN ('issued','completed')),
    created_by uuid REFERENCES users(id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (run_id, block_no)
);

CREATE INDEX calibration_blocks_run ON calibration_blocks (run_id, block_no);
CREATE INDEX calibration_blocks_claim ON calibration_blocks (claim_id);

CREATE TABLE block_items (
    block_id uuid NOT NULL REFERENCES calibration_blocks(id) ON DELETE CASCADE,
    case_id uuid NOT NULL REFERENCES dispute_cases(id),
    position integer NOT NULL CHECK (position BETWEEN 1 AND 3),
    PRIMARY KEY (block_id, case_id),
    UNIQUE (block_id, position)
);

CREATE INDEX block_items_case ON block_items (case_id);

-- Retest submissions with per-case idempotency and full history.
CREATE TABLE dispute_retests (
    id uuid PRIMARY KEY,
    case_id uuid NOT NULL REFERENCES dispute_cases(id) ON DELETE CASCADE,
    run_id uuid NOT NULL REFERENCES runs(id),
    idempotency_key text,
    actor_id uuid REFERENCES users(id),
    lens text,
    readings jsonb NOT NULL,
    classification jsonb NOT NULL,
    consistent boolean NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (case_id, idempotency_key)
);

CREATE INDEX dispute_retests_case ON dispute_retests (case_id, created_at, id);
