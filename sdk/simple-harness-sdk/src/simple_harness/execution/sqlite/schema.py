# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""新建执行库固定一次建齐请求存储，原生执行池再启用专用表。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from importlib.resources import files

SCHEMA_VERSION = 12
ARP_SCHEMA_VERSION = 13

_V6_CATALOG_COLUMNS = """
ALTER TABLE tool_catalog_snapshots ADD COLUMN provider_specs_fingerprint TEXT
    CHECK(provider_specs_fingerprint IS NULL OR length(provider_specs_fingerprint) = 64);
ALTER TABLE tool_catalog_snapshots ADD COLUMN catalog_envelope_json TEXT;
ALTER TABLE tool_catalog_snapshots ADD COLUMN catalog_envelope_digest_v6 TEXT
    CHECK(catalog_envelope_digest_v6 IS NULL OR length(catalog_envelope_digest_v6) = 64);
CREATE UNIQUE INDEX tool_catalog_envelope_digest_v6_idx
    ON tool_catalog_snapshots(catalog_envelope_digest_v6)
    WHERE catalog_envelope_digest_v6 IS NOT NULL;
"""

_V7_MEMORY_AUTHORITY_COLUMNS = """
ALTER TABLE execution_effects ADD COLUMN task_execution_envelope_json TEXT;
ALTER TABLE execution_effects ADD COLUMN task_execution_envelope_hash TEXT
    CHECK(task_execution_envelope_hash IS NULL OR length(task_execution_envelope_hash) = 64);
"""


@dataclass(frozen=True, slots=True)
class Migration:
    version: int
    name: str
    sql: str
    checksum: str


def legacy_v7_descriptor() -> Migration:
    resources = files("simple_harness.execution.sqlite.migrations")
    sql = (
        resources.joinpath("0005_fresh.sql").read_text(encoding="utf-8")
        + _V6_CATALOG_COLUMNS
        + _V7_MEMORY_AUTHORITY_COLUMNS
    )
    return Migration(
        7,
        "0007_fresh",
        sql,
        hashlib.sha256(sql.encode()).hexdigest(),
    )


def legacy_v8_descriptor() -> Migration:
    from .context_use import DDL

    sql = legacy_v7_descriptor().sql + DDL
    return Migration(8, "0008_fresh", sql, hashlib.sha256(sql.encode()).hexdigest())


def legacy_v9_descriptor() -> Migration:
    """Frozen v9 descriptor; byte-identical to the pre-v10 ``fresh_descriptor``."""

    from .short_context_schema import DDL

    sql = legacy_v8_descriptor().sql + DDL
    return Migration(9, "0009_fresh", sql, hashlib.sha256(sql.encode()).hexdigest())


def fresh_descriptor() -> Migration:
    from ..request_envelope import DDL as request_ddl
    from ..tool_observations import OBSERVATION_DDL
    from .base_agent.schema import DDL as agent_ddl

    sql = (
        legacy_v9_descriptor().sql
        + agent_ddl
        + request_ddl
        + """
ALTER TABLE provider_invocations DROP COLUMN request_json;
ALTER TABLE provider_invocations ADD COLUMN request_ref TEXT NOT NULL
    REFERENCES request_envelopes(request_ref);
ALTER TABLE provider_invocations ADD COLUMN content_ref TEXT
    GENERATED ALWAYS AS (json_extract(response_json, '$.content_ref')) VIRTUAL
    REFERENCES request_objects(object_ref)
    CHECK(response_json IS NULL OR content_ref IS NOT NULL);
ALTER TABLE provider_invocations ADD COLUMN reasoning_ref TEXT
    GENERATED ALWAYS AS (json_extract(response_json, '$.reasoning_ref')) VIRTUAL
    REFERENCES request_objects(object_ref)
    CHECK(response_json IS NULL OR reasoning_ref IS NOT NULL);
ALTER TABLE provider_invocations ADD COLUMN private_continuation_ref TEXT
    GENERATED ALWAYS AS (json_extract(response_json, '$.private_continuation_ref')) VIRTUAL
    REFERENCES request_objects(object_ref)
    CHECK((private_continuation_ref IS NOT NULL) =
          (json_extract(response_json, '$.continuation.schema_version') IS 2));
ALTER TABLE provider_invocations ADD COLUMN public_response_hash TEXT
    GENERATED ALWAYS AS (json_extract(response_json, '$.public_response_hash')) VIRTUAL
    CHECK(response_json IS NULL OR (public_response_hash IS NOT NULL
                                    AND length(public_response_hash) = 64));
ALTER TABLE provider_invocations ADD COLUMN engine_turn_id TEXT;
CREATE INDEX provider_invocations_engine_turn_idx ON provider_invocations(engine_turn_id)
    WHERE engine_turn_id IS NOT NULL;
CREATE TABLE provider_admission_decisions (
    seq INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(run_id), engine_turn_id TEXT,
    invocation_id TEXT NOT NULL, handoff_ordinal INTEGER NOT NULL CHECK(handoff_ordinal >= 1),
    gate TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('wait_started','granted','denied','expired')),
    reason TEXT NOT NULL, mission_id TEXT, intent_id TEXT, subject_id TEXT,
    input_upper INTEGER, prior_output_upper INTEGER, output_ceiling INTEGER, slot_limit INTEGER,
    profile_slot_limit INTEGER, dimension TEXT, requested INTEGER, remaining INTEGER,
    observed_at REAL NOT NULL
) STRICT;
CREATE INDEX admission_by_invocation ON provider_admission_decisions(invocation_id,handoff_ordinal);
CREATE INDEX admission_by_turn ON provider_admission_decisions(run_id,engine_turn_id);
CREATE TRIGGER provider_admission_decisions_no_update BEFORE UPDATE ON provider_admission_decisions
BEGIN SELECT RAISE(ABORT,'admission decision is immutable'); END;
CREATE TRIGGER provider_admission_decisions_no_delete BEFORE DELETE ON provider_admission_decisions
BEGIN SELECT RAISE(ABORT,'admission decision is immutable'); END;
CREATE TABLE provider_attempts (
    attempt_id INTEGER PRIMARY KEY,
    invocation_id TEXT NOT NULL REFERENCES provider_invocations(invocation_id) ON DELETE CASCADE,
    handoff_attempt INTEGER NOT NULL CHECK(handoff_attempt >= 1),
    physical_ordinal INTEGER NOT NULL CHECK(physical_ordinal >= 1),
    visibility TEXT NOT NULL CHECK(visibility IN ('wire', 'sdk_boundary')),
    target_json TEXT NOT NULL CHECK(json_valid(target_json)),
    requested_model TEXT,
    reported_model TEXT,
    provider_request_id TEXT,
    started_at REAL NOT NULL,
    finished_at REAL,
    status TEXT NOT NULL CHECK(status IN ('started', 'succeeded', 'failed', 'partial')),
    confirmed_offset INTEGER NOT NULL DEFAULT 0 CHECK(confirmed_offset >= 0),
    retry_of INTEGER REFERENCES provider_attempts(attempt_id) ON DELETE SET NULL,
    fallback_from INTEGER REFERENCES provider_attempts(attempt_id) ON DELETE SET NULL,
    wire_request_ref TEXT REFERENCES request_envelopes(request_ref),
    sdk_request_ref TEXT REFERENCES request_envelopes(request_ref),
    redaction_rules_json TEXT
        CHECK(redaction_rules_json IS NULL OR json_valid(redaction_rules_json)),
    usage_json TEXT CHECK(usage_json IS NULL OR json_valid(usage_json)),
    cost_json TEXT NOT NULL
        DEFAULT '{"amount_micros":null,"source":"unknown","reason":"usage_unknown"}'
        CHECK(json_valid(cost_json)),
    finish_reason TEXT,
    content_ref TEXT REFERENCES request_objects(object_ref),
    reasoning_ref TEXT REFERENCES request_objects(object_ref),
    error_ref TEXT REFERENCES request_objects(object_ref),
    UNIQUE(invocation_id, handoff_attempt, physical_ordinal),
    CHECK((status = 'started') = (finished_at IS NULL)),
    CHECK(status NOT IN ('failed','partial') OR error_ref IS NOT NULL),
    CHECK(status != 'started' OR error_ref IS NULL),
    CHECK((visibility = 'wire') = (wire_request_ref IS NOT NULL))
) STRICT;
CREATE TABLE audit_stream_parts (
    attempt_id INTEGER NOT NULL REFERENCES provider_attempts(attempt_id) ON DELETE CASCADE,
    seq INTEGER NOT NULL CHECK(seq >= 0),
    channel TEXT NOT NULL,
    source_field TEXT NOT NULL,
    block_index INTEGER NOT NULL,
    segment_index INTEGER NOT NULL CHECK(segment_index >= 0),
    part_index INTEGER NOT NULL CHECK(part_index >= 0),
    byte_offset INTEGER NOT NULL CHECK(byte_offset >= 0),
    content BLOB NOT NULL CHECK(length(content) BETWEEN 1 AND 32768),
    confirmed_offset INTEGER GENERATED ALWAYS AS (byte_offset + length(content)) VIRTUAL,
    sha256 TEXT NOT NULL CHECK(length(sha256) = 64),
    redaction_rules_json TEXT NOT NULL CHECK(json_valid(redaction_rules_json)),
    PRIMARY KEY(attempt_id, seq),
    UNIQUE(attempt_id, channel, source_field, block_index, segment_index, part_index),
    CHECK(segment_index = byte_offset / 65536 AND confirmed_offset <= (segment_index + 1) * 65536)
) STRICT;
"""
        + OBSERVATION_DDL
    )
    return Migration(SCHEMA_VERSION, "0012_fresh", sql, hashlib.sha256(sql.encode()).hexdigest())


def arp_descriptor() -> Migration:
    sql = (
        files("simple_harness.agents.arp")
        .joinpath("sql/execution_additive_v1_1_1.sql")
        .read_text(encoding="utf-8")
    )
    return Migration(
        ARP_SCHEMA_VERSION, "0013_arp_v1_1_1", sql, hashlib.sha256(sql.encode()).hexdigest()
    )


def accepted_descriptor_rows() -> tuple[tuple[tuple[int, str, str], ...], ...]:
    base, arp = (
        (descriptor.version, descriptor.name, descriptor.checksum)
        for descriptor in (fresh_descriptor(), arp_descriptor())
    )
    return ((base,), (base, arp))


def migrations() -> tuple[Migration, ...]:
    """Return only the accepted fresh descriptor, never legacy migrations."""

    return (fresh_descriptor(),)


def initial_migration() -> Migration:
    return fresh_descriptor()


__all__ = (
    "ARP_SCHEMA_VERSION",
    "SCHEMA_VERSION",
    "arp_descriptor",
    "Migration",
    "accepted_descriptor_rows",
    "fresh_descriptor",
    "initial_migration",
    "legacy_v7_descriptor",
    "legacy_v8_descriptor",
    "legacy_v9_descriptor",
    "migrations",
)
