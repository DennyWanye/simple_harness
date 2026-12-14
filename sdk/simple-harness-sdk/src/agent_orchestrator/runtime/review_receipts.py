# SPDX-License-Identifier: Apache-2.0
"""把执行库已结算的只读领域工具调用冻结为审阅材料。"""

from __future__ import annotations

import hashlib
from typing import Any

from simple_harness.contracts import EffectId, canonical_json, thaw_json
from simple_harness.execution.effects import effect_request_hash
from simple_harness.providers.redaction import SecretRedactor

from ..assurance.codec import AssuranceError, canonical
from ..assurance.refs import AssuranceRef, Pin
from ..contracts.models import sha256_hex
from ..storage.htn_store import HtnStore

_MAX_WIRE_BYTES = 32 * 1024


def _excerpt(value: Any, limit: int) -> Any:
    raw = canonical_json(value).encode()
    if len(raw) <= limit:
        try:
            canonical({"receipts": [{"value": value}]})
            return value
        except AssuranceError:
            pass  # 大整数等不能作为保证协议的结构化字段，保留原序列化文字。
    return {
        "excerpt": raw[:limit].decode("utf-8", "ignore"),
        "truncated": len(raw) > limit,
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def _attempt_rows(orch: Any, attempt: Any, names: set[str]) -> list[dict[str, Any]]:
    intent = orch.store.get_intent_for_subject(attempt.id)
    if not attempt.agent_id or not attempt.turn_id or intent is None:
        return []
    if (
        intent.kind != "attempt"
        or intent.subject_id != attempt.id
        or intent.mission_id != attempt.mission_id
        or intent.config["attempt_id"] != attempt.id
        or intent.agent_id != attempt.agent_id
        or intent.expected_turn_id != attempt.turn_id
        or intent.creation_key != attempt.creation_key
        or intent.profile_id != attempt.runtime_profile_id
        or intent.input_id != attempt.input_id
        or intent.input_hash != attempt.input_hash
        or sha256_hex(intent.config["message"]) != intent.input_hash
    ):
        raise AssuranceError("REVIEW_RUNTIME_SOURCE_MISMATCH")
    uow = orch.bridge_for(intent).runtime.uow
    rows = []
    with uow.database.transaction() as db:
        agent = uow.read_agent_binding(intent.agent_id)
        turn = uow.read_agent_turn(intent.expected_turn_id)
        expected = {"message": dict(intent.config["message"])}
        if agent is None or turn is None:
            return []
        if (
            agent.agent_id != intent.agent_id
            or agent.creation_key != intent.creation_key
            or thaw_json(agent.config_json) != dict(intent.config["agent_config"])
            or turn.agent_id != agent.agent_id
            or turn.turn_id != intent.expected_turn_id
            or turn.input_id != intent.input_id
            or thaw_json(turn.input_json) != expected
            or turn.input_hash != sha256_hex(expected)
        ):
            raise AssuranceError("REVIEW_RUNTIME_SOURCE_MISMATCH")
        for item in db.execute(
            "SELECT effect_id,tool_name,handed_off_at,settled_at FROM execution_effects "
            "WHERE run_id=? AND handed_off_at IS NOT NULL AND settled_at IS NOT NULL "
            "AND turn_ordinal>? AND turn_ordinal<=?",
            (agent.run_id, turn.provider_turn_ordinal_from, turn.provider_turn_ordinal_to),
        ):
            if item["tool_name"] not in names:
                continue
            effect = uow.read_effect(EffectId(item["effect_id"]))
            if (
                effect is None
                or effect.evidence_ref != f"tool-handler-result:{agent.run_id}:{item['effect_id']}"
            ):
                continue
            args = thaw_json(effect.arguments)
            result = effect.result
            if (
                effect.run_id.value != agent.run_id
                or result is None
                or result.call_id != effect.call_id
                or effect.state.value != result.outcome.value
                or effect.request_hash
                != effect_request_hash(tool_name=effect.tool_name, arguments=args)
            ):
                raise AssuranceError("REVIEW_RUNTIME_SOURCE_MISMATCH")
            # 共享脱敏字面量，位置由列表固定，不能让敏感字面量改写外层键。
            data = [args, thaw_json(result.value)]
            safe, rules = SecretRedactor.from_inputs(data).value_with_rules(data, audit_text=True)
            rows.append(
                {
                    "task_id": attempt.task_id,
                    "attempt_id": attempt.id,
                    "agent_id": agent.agent_id,
                    "turn_id": turn.turn_id,
                    "run_id": agent.run_id,
                    "call_id": effect.call_id.value,
                    "effect_id": effect.effect_id.value,
                    "tool_name": effect.tool_name,
                    "handed_off_at": item["handed_off_at"],
                    "settled_at": item["settled_at"],
                    "state": effect.state.value,
                    "evidence_ref": effect.evidence_ref,
                    "redacted": bool(rules),
                    "arguments": _excerpt(safe[0], 1024),
                    "value": _excerpt(safe[1], 8192),
                }
            )
    return rows


def _bounded_manifest(mission_id: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    selected: list[dict[str, Any]] = []
    doc = {
        "schema": "review-tool-receipts-v1",
        "mission_id": mission_id,
        "receipts": selected,
        "omitted": len(rows),
    }
    for row in sorted(rows, key=lambda r: (r["settled_at"], r["effect_id"]), reverse=True):
        selected.append(row)
        # 正文嵌入证据项，再作为用户消息嵌入请求。
        if len(canonical(canonical(canonical(doc))).encode()) > _MAX_WIRE_BYTES:
            selected.pop()
        else:
            doc["omitted"] -= 1
    return doc


def freeze_tool_receipts(
    orch: Any, mission_id: str, owner: str, *, final: bool
) -> frozenset[AssuranceRef]:
    names = {name for name, tool in orch._config.domain_tools.items() if tool.read_only}
    if not names:
        return frozenset()
    tasks = [task.id for task in orch.store.list_tasks(mission_id)] if final else [owner]
    rows = []
    for task_id in tasks:
        for attempt in orch.store.list_attempts(task_id):
            if attempt.mission_id != mission_id or attempt.task_id != task_id:
                raise AssuranceError("REVIEW_RUNTIME_SOURCE_MISMATCH")
            rows.extend(_attempt_rows(orch, attempt, names))
    if not rows:
        return frozenset()
    doc = _bounded_manifest(mission_id, rows)
    digest = HtnStore(orch.store).insert_input_manifest(mission_id, owner, doc)
    return frozenset({AssuranceRef("input_manifest", Pin(digest, 0, digest))})
