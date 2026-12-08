CREATE TABLE budget_reservation_denials (
    seq INTEGER PRIMARY KEY,
    mission_id TEXT NOT NULL,
    subject_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'denied' CHECK (state='denied'),
    reason TEXT NOT NULL DEFAULT 'budget_exhausted' CHECK (reason='budget_exhausted'),
    dimension TEXT NOT NULL,
    requested INTEGER NOT NULL,
    remaining INTEGER NOT NULL,
    observed_at REAL NOT NULL
) STRICT;
CREATE INDEX budget_denials_subject ON budget_reservation_denials(mission_id, subject_id);
CREATE TRIGGER budget_reservation_denials_immutable_update BEFORE UPDATE ON budget_reservation_denials
BEGIN SELECT RAISE(ABORT, 'budget refusal is immutable'); END;
CREATE TRIGGER budget_reservation_denials_immutable_delete BEFORE DELETE ON budget_reservation_denials
BEGIN SELECT RAISE(ABORT, 'budget refusal is immutable'); END;
CREATE TABLE provider_admission_decisions (
    seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL, engine_turn_id TEXT,
    invocation_id TEXT NOT NULL, handoff_ordinal INTEGER NOT NULL CHECK(handoff_ordinal >= 1),
    gate TEXT NOT NULL, state TEXT NOT NULL CHECK(state IN ('wait_started','granted','denied','expired')),
    reason TEXT NOT NULL, mission_id TEXT, intent_id TEXT, subject_id TEXT,
    input_upper INTEGER, prior_output_upper INTEGER, output_ceiling INTEGER, slot_limit INTEGER,
    profile_slot_limit INTEGER, dimension TEXT, requested INTEGER, remaining INTEGER,
    observed_at REAL NOT NULL
) STRICT;
CREATE INDEX admission_by_invocation ON provider_admission_decisions(invocation_id,handoff_ordinal);
CREATE INDEX admission_by_turn ON provider_admission_decisions(run_id,engine_turn_id);
CREATE TRIGGER provider_admission_decisions_immutable_update BEFORE UPDATE ON provider_admission_decisions
BEGIN SELECT RAISE(ABORT,'admission decision is immutable'); END;
CREATE TRIGGER provider_admission_decisions_immutable_delete BEFORE DELETE ON provider_admission_decisions
BEGIN SELECT RAISE(ABORT,'admission decision is immutable'); END;

ALTER TABLE imported_usage ADD COLUMN store_id TEXT;
ALTER TABLE imported_usage ADD COLUMN invocation_id TEXT
    CHECK ((store_id IS NULL) = (invocation_id IS NULL));
CREATE UNIQUE INDEX imported_usage_execution ON imported_usage(store_id,invocation_id)
    WHERE invocation_id IS NOT NULL;
