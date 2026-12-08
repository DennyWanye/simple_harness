# SPDX-License-Identifier: Apache-2.0
"""执行审计白名单。读取公开内容时复用原信封的权限域、类型和字节摘要检查。"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from sqlite3 import Row
from typing import Any, cast

from simple_harness.contracts import canonical_json
from simple_harness.execution.content_store import RequestIntegrityError, read_object
from simple_harness.execution.request_envelope import read_request_envelope
from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork

from ._audit_source import Graph, Payload, Projection
from .audit import ContentFormat

_TOKENS = ("input_tokens", "output_tokens", "total_tokens", "cache_tokens", "reasoning_tokens")


def _database(g: Graph, ids: Mapping[str, str]) -> Database:
    store = ids["store_id"]
    return Database(g.root / store, g.db(store), content_root=g.root / "content")


def fields(r: Row, names: str) -> dict[str, Any]:
    result = {}
    for key in names.split():
        if key.endswith("_json"):
            result[key[:-5]] = json.loads(r[key]) if r[key] is not None else None
        else:
            result[key] = r[key]
    return result


def _payload(channel, value, *, rules=(), completeness="complete"):
    if isinstance(value, str):
        return Payload(channel, value.encode(), redaction_rules=rules, completeness=completeness)
    return Payload(
        channel,
        canonical_json(value).encode(),
        "application/json",
        "json",
        completeness=completeness,
        redaction_rules=rules,
    )


def _rules(value) -> tuple[str, ...]:
    if isinstance(value, dict):
        return tuple(sorted({v for seq in value.values() for v in _rules(seq)}))
    return tuple(value or ())


def _duration(row, start, end):
    return None if row[end] is None else round((row[end] - row[start]) * 1000)


def invocation(g, r, ids):
    db = _database(g, ids)
    uow = SqliteExecutionUnitOfWork(db)
    receipt = uow.read_provider_accounting_receipt(r["invocation_id"])
    usage = json.loads(r["usage_json"])
    facts = fields(
        r,
        "request_id request_fingerprint target_json target_digest estimator_digest "
        "handoff_attempt rehandoff_count error_code",
    )
    facts["settlement"] = {
        "store_id": ids["store_id"],
        "invocation_id": r["invocation_id"],
        "handoff_attempt": r["handoff_attempt"],
        "usage": (receipt or usage).get("usage"),
        "budget": (receipt or usage).get("budget"),
        "source": "accounting_receipt" if receipt else "invocation",
    }
    return Projection(r["state"], facts, duration_ms=_duration(r, "claimed_at", "settled_at"))


def physical_attempt(g, r, ids):
    db = _database(g, ids)
    receipt = SqliteExecutionUnitOfWork(db).read_provider_accounting_receipt(r["invocation_id"])
    if receipt and receipt["physical_attempt_id"] != r["attempt_id"]:
        receipt = None
    facts = fields(
        r,
        "visibility target_json requested_model reported_model provider_request_id "
        "physical_ordinal handoff_attempt retry_of fallback_from finish_reason "
        "confirmed_offset cost_json",
    )
    reported = json.loads(r["usage_json"]) if r["usage_json"] is not None else None
    effective = receipt["usage"] if receipt else reported
    facts["usage"] = {key: (effective or {}).get(key) for key in _TOKENS}
    facts["reported_usage"] = reported
    facts["usage_source"] = (
        "accounting_receipt"
        if receipt
        else (r["visibility"] if reported is not None else "not_reported")
    )
    if receipt:
        facts["cost"] = receipt["cost"]

    contents = []
    for protocol in ("wire", "sdk"):
        ref = r[f"{protocol}_request_ref"]
        if ref is None:
            continue
        head = db.connection.execute(
            "SELECT fingerprint FROM request_envelopes WHERE request_ref=? AND projection='audit'",
            (ref,),
        ).fetchone()
        if head is None:
            raise RequestIntegrityError()
        body = read_request_envelope(db, ref, head[0], protocol=protocol, projection="audit")
        rules = _rules(json.loads(r["redaction_rules_json"] or "{}"))
        contents.append(_payload(f"{protocol}_request", body, rules=rules))
    if r["content_ref"] is not None:
        body = read_object(db, "attempt_content", r["content_ref"])
        if not isinstance(body, dict) or set(body) != {"body", "redaction_rules"}:
            raise RequestIntegrityError()
        contents.append(_payload("body", body["body"], rules=_rules(body["redaction_rules"])))
    if r["reasoning_ref"] is not None:
        blocks = read_object(db, "attempt_reasoning", r["reasoning_ref"])
        if not isinstance(blocks, list):
            raise RequestIntegrityError()
        facts["reasoning_blocks"] = []
        for block in blocks:
            if not isinstance(block, dict):
                raise RequestIntegrityError()
            facts["reasoning_blocks"].append(
                {
                    k: block.get(k)
                    for k in (
                        "format",
                        "completeness",
                        "source_field",
                        "aliases",
                        "confirmed_offset",
                        "reason",
                        "redaction_rules",
                    )
                }
            )
            data = (block.get("content") or "").encode()
            if data and len(data) != block["confirmed_offset"]:
                raise RequestIntegrityError()
            contents.append(
                Payload(
                    "reasoning",
                    data,
                    format=block["format"],
                    completeness=block["completeness"],
                    observed_bytes=block["confirmed_offset"],
                    reason=block.get("reason"),
                    redaction_rules=_rules(block.get("redaction_rules")),
                )
            )
    if r["error_ref"] is not None:
        contents.append(_payload("error", read_object(db, "attempt_error", r["error_ref"])))
    return Projection(
        r["status"], facts, tuple(contents), _duration(r, "started_at", "finished_at")
    )


# writer 封口会去掉已合入回复的子片。定位信息只含类型、来源、边界及摘要。
STREAM_LOCATOR_KEYS = (
    "stream_seq",
    "channel",
    "source_field",
    "block_index",
    "segment_index",
    "part_index",
    "byte_offset",
    "confirmed_offset",
    "sha256",
    "redaction_rules_json",
)


def _part_projection(ids: Mapping[str, str], data: bytes) -> Projection:
    start, end = int(ids["byte_offset"]), int(ids["confirmed_offset"])
    if (
        end < start
        or start < 0
        or len(data) != end - start
        or hashlib.sha256(data).hexdigest() != ids["sha256"]
    ):
        raise RequestIntegrityError()
    channel = ids["channel"]
    # writer 可在 UTF-8 字符中间分批。这里读取的是已脱敏的原始确认字节。
    payload = Payload(
        channel,
        data,
        "application/octet-stream",
        cast(ContentFormat, channel)
        if channel in ("opaque", "opaque_ref", "unrecognized")
        else "text",
        redaction_rules=_rules(json.loads(ids["redaction_rules_json"])),
    )
    facts: dict[str, Any] = {
        name: int(ids[name])
        for name in (
            "block_index",
            "segment_index",
            "part_index",
            "byte_offset",
            "confirmed_offset",
        )
    }
    facts.update(
        seq=int(ids["stream_seq"]),
        channel=channel,
        source_field=ids["source_field"],
        sha256=ids["sha256"],
    )
    return Projection("confirmed", facts, (payload,))


def stream_part(g, r, ids):
    if str(r["attempt_id"]) != ids["physical_attempt_id"] or str(r["seq"]) != ids["stream_seq"]:
        raise RequestIntegrityError()
    return _part_projection(ids, r["content"])


def sealed_part(g: Graph, ids: Mapping[str, str]) -> Projection | None:
    """只接受同一物理尝试中有确切来源的切片，并逐字节核对原确认摘要。"""
    db = _database(g, ids)
    leaf = db.connection.execute(
        "SELECT content_ref, reasoning_ref FROM provider_attempts WHERE attempt_id=? "
        "AND invocation_id=? AND status='succeeded'",
        (ids["physical_attempt_id"], ids["invocation_id"]),
    ).fetchone()
    if leaf is None:
        return None
    source, channel, index = ids["source_field"], ids["channel"], int(ids["block_index"])
    if channel == "body" and source == "delta.content" and index == 0 and leaf["content_ref"]:
        obj = read_object(db, "attempt_content", leaf["content_ref"])
        text = obj.get("body") if isinstance(obj, dict) else None
    elif channel in ("reasoning", "opaque", "opaque_ref", "unrecognized") and leaf["reasoning_ref"]:
        blocks = read_object(db, "attempt_reasoning", leaf["reasoning_ref"])
        if not isinstance(blocks, list) or not 0 <= index < len(blocks):
            return None
        block = blocks[index]
        fmt = "text" if channel == "reasoning" else channel
        if (
            not isinstance(block, dict)
            or block.get("source_field") != source
            or block.get("format") != fmt
        ):
            return None
        text = block.get("content")
    else:
        return None
    if not isinstance(text, str):
        return None
    return _part_projection(
        ids, text.encode()[int(ids["byte_offset"]) : int(ids["confirmed_offset"])]
    )


def tool_observation(g, r, ids):
    db = _database(g, ids)
    value = read_object(db, "tool_observation", r["content_ref"])
    kind = r["observation_type"]
    if r["projection_meta_ref"]:
        meta = read_object(db, "tool_observation", r["projection_meta_ref"])
        if not isinstance(meta, dict):
            raise RequestIntegrityError()
        if kind == "reconciliation" and isinstance(meta.get("result"), dict):
            meta["result"]["value"] = value
        else:
            meta["value"] = value
        value = meta
    return Projection(
        kind,
        fields(r, "observation_type handoff_attempt completeness"),
        (
            _payload(
                kind,
                value,
                rules=_rules(json.loads(r["redaction_rules_json"])),
                completeness="unavailable" if r["completeness"] == "unknown" else r["completeness"],
            ),
        ),
    )


# 字段后缀 _json 在公开 facts 中去掉。效果的私有原参、私有结果始终不在字段清单。
_SIMPLE = {
    "engine_turn": ("phase", "seq input_id input_hash continuation_id"),
    "agent": ("lifecycle", "role config_hash config_json"),
    "run": ("state", "profile_key driver_kind root_run_id parent_run_id"),
    "effect": (
        "state",
        "tool_name request_hash handoff_attempt authorization_receipt_ref "
        "handoff_receipt_ref evidence_ref",
    ),
    "agent_delegation": ("state", "ordinal ticket_id child_agent_id child_run_id"),
    "context_selection": (
        None,
        "revision source_highwater selected_seqs_json dropped_ranges_json "
        "summary_id recall_ref required_over_budget message_tokens tool_tokens "
        "budget_tokens policy_hash tokenizer_fingerprint query_hash "
        "index_generation provider_request_id request_hash request_tokens",
    ),
    "summary": ("validity", "scope from_seq to_seq source_hash generated_by"),
    "arp_context": (
        None,
        "manifest_hash planned_request_hash catalog_epoch input_charge input_budget output_reserve",
    ),
    "recall": ("phase", "query_id original_request_key request_hash result_hash"),
    "admission": (
        "state",
        "gate reason input_upper prior_output_upper output_ceiling slot_limit "
        "profile_slot_limit dimension requested remaining handoff_ordinal",
    ),
    "reconciliation": ("outcome", "kind ledger_identity handoff_attempt outcome_hash evidence_ref"),
    "accounting": (None, "durable_seq"),
}


def simple(g, r, ids, *, kind: str):
    state, names = _SIMPLE[kind]
    facts = fields(r, names)
    contents: tuple[Payload, ...] = ()
    if kind == "summary":
        contents = (_payload("summary", json.loads(r["summary_json"])["text"]),)
    elif kind == "arp_context":
        manifest = json.loads(r["manifest_json"])
        facts.update(
            {
                name: manifest.get(name)
                for name in (
                    "recent_group_ids",
                    "selected_turn_ids",
                    "recalled_chunk_ids",
                    "retrieval_receipt_ref",
                    "tool_snapshot_ref",
                    "skill_refs",
                    "registry_epoch",
                    "journal_highwater",
                    "token_receipt",
                    "effective_context_policy_ref",
                    "index_generation_ref",
                )
            }
        )
    elif kind == "recall" and r["result_json"]:
        result = json.loads(r["result_json"])
        facts.update(
            {
                name: result.get(name)
                for name in (
                    "outcome",
                    "status",
                    "skip_code",
                    "coverage",
                    "page_refs",
                    "page_chain_hash",
                    "candidate_items",
                    "query_result_count",
                    "index_snapshot_ref",
                )
            }
        )
    elif kind == "accounting":
        receipt = SqliteExecutionUnitOfWork(_database(g, ids)).read_provider_accounting_receipt(
            ids["invocation_id"]
        )
        if receipt is None:
            raise RequestIntegrityError()
        facts.update(receipt)
    return Projection(r[state] if state else "recorded", facts, contents)
