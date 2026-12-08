# SPDX-License-Identifier: Apache-2.0
"""沿任务账的外键与创建回绑读取任务、角色、准入以及不可变交付物。"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

from ..artifacts.store import ArtifactStore, ArtifactStoreError
from ..runtime.assembly import execution_db_for
from ._audit_execution import execution_turn
from ._audit_source import AuditSourceError, Graph, Payload, Projection
from .delegation import TERMINAL


def observed(value: Any) -> str:
    # 无原生创建时间的记录靠源序号稳定排序，不伪造 Unix 纪元为观察时刻。
    return "" if value is None else datetime.fromtimestamp(float(value), UTC).isoformat()


def execution_store(g: Graph, row: sqlite3.Row, directory: str = "") -> bool:
    profile, source = row["profile_id"], row["store_id"]
    if not profile or "/" in profile or "\\" in profile or not source:
        return False
    config = (
        replace(g.host.config, evidence_root=g.root / directory) if directory else g.host.config
    )
    expected = execution_db_for(config, profile)
    return expected.absolute().relative_to(g.root).as_posix() == source


def _pick(data: Mapping[str, Any], *fields: str) -> dict[str, Any]:
    return {key: data[key] for key in fields if key in data}


def _business_projection(g: Graph, row: sqlite3.Row, ids: Mapping[str, str]) -> Projection:
    cols = dict(row)
    body = json.loads(cols.get("json", "{}"))
    facts = _pick(
        cols, "version", "ordinal", "role", "profile_id", "kind", "input_hash", "spec_hash"
    )
    facts.update(
        _pick(
            body,
            "goal",
            "success_criteria",
            "stop_reason",
            "role",
            "model",
            "prompt_version",
            "context_version",
            "retry_of",
            "budget",
            "context",
            "task_version",
            "parent_task_ids",
            "dependency_ids",
            "accepted_artifacts",
        )
    )
    config = json.loads(cols.get("config_json", "{}"))
    facts.update(
        _pick(
            config,
            "context_version",
            "prompt_version",
            "retrieval_status",
            "retrieval_version",
            "knowledge",
            "task_version",
            "context_builder_version",
            "allowed_tools",
            "policy_version_id",
            "knowledge_retrieval",
        )
    )
    if "agent_id" in cols and "expected_turn_id" in cols:
        facts["binding_state"] = (
            "bound" if cols["agent_id"] and cols["store_id"] else "pending_binding"
        )
    return Projection(str(cols.get("state") or cols.get("status") or "recorded"), facts)


def _artifact_projection(g: Graph, row: sqlite3.Row, ids: Mapping[str, str]) -> Projection:
    body = json.loads(row["json"])
    facts = {
        "content_hash": row["content_hash"],
        "version": row["version"],
        "path": row["path"],
        **_pick(body, "size_bytes", "type", "verification_status", "produced_by"),
    }
    store = ArtifactStore((g.root / g.task_store).parent / "artifacts")
    try:
        path = store.path_for(row["content_hash"])
        if not body.get("storage_uri") or path.is_symlink() or path.parent.resolve() != path.parent:
            raise ArtifactStoreError("unavailable")
        g.observe_file(path)
        raw = store.read(row["content_hash"])
    except ArtifactStoreError as error:
        g.gap(g.task_store, "artifact_" + error.reason)
        return Projection("unavailable", facts)
    try:
        raw.decode("utf-8")
    except UnicodeDecodeError:
        content = Payload("artifact", raw, media_type="application/octet-stream", format="opaque")
    else:
        content = Payload("artifact", raw)
    return Projection(str(body.get("verification_status", "recorded")), facts, (content,))


def _budget_projection(g: Graph, row: sqlite3.Row, ids: Mapping[str, str]) -> Projection:
    cols = dict(row)
    facts = _pick(
        cols,
        "account_id",
        "subject_id",
        "reason",
        "dimension",
        "requested",
        "remaining",
        "reserved_tokens",
        "reserved_cost_micros",
        "settled_tokens",
        "settled_cost_micros",
        "unpriced",
        "unknown",
        "input_tokens",
        "output_tokens",
        "cost_micros",
        "store_id",
        "invocation_id",
        "handoff_ordinal",
        "public_input_upper",
        "input_upper",
        "prior_output_upper",
        "output_ceiling",
        "total_upper",
        "actual_tokens",
        "actual_output_tokens",
        "gate",
        "slot_limit",
        "profile_slot_limit",
        "usage_ref",
    )
    return Projection(str(cols.get("state", "settled")), facts)


def budget(g: Graph, column: str, value: str, parent: str, ids: dict[str, str]) -> None:
    # 列来自这两个内部调用点；不会接收外部 SQL 标识符。
    db = g.db(g.task_store)
    for table, kind, clock in (
        ("budget_reservations", "reservation", "created_at"),
        ("budget_reservation_denials", "budget_denial", "observed_at"),
        ("imported_usage", "settlement", "imported_at"),
        ("provider_token_grants", "token_grant", "created_at"),
        ("provider_admission_decisions", "admission_decision", "observed_at"),
    ):
        for row in db.execute(f"SELECT rowid AS seq_id,* FROM {table} WHERE {column}=?", (value,)):
            seq = row["seq_id"]
            keys = dict(ids)
            for name in ("subject_id", "intent_id", "invocation_id", "run_id", "engine_turn_id"):
                if name in row.keys() and row[name] is not None:
                    keys[name] = str(row[name])
            g.add(
                g.task_store,
                table,
                seq,
                kind,
                str(seq),
                parent=parent,
                ids=keys,
                observed=observed(row[clock]),
                project=_budget_projection,
            )


def _override_projection(g: Graph, row: sqlite3.Row, ids: Mapping[str, str]) -> Projection:
    record = json.loads(row["json"])
    # override 含执行者的原始输入。这里只取决定身份与状态，人工正文取公开事件。
    facts = _pick(
        record,
        "action",
        "subject",
        "scope",
        "expected_version",
        "task_version",
        "disposition",
        "blocker",
        "next_step",
        "ruling",
        "receipt_hash",
    )
    return Projection(str(record.get("action", "recorded")), facts)


def _control_projection(g: Graph, row: sqlite3.Row, ids: Mapping[str, str]) -> Projection:
    data = json.loads(row["payload_json"])
    facts = {
        "seq": row["seq"],
        "type": row["type"],
        "actor_type": row["actor_type"],
        "actor_id": row["actor_id"],
        **_pick(
            data,
            "target_id",
            "subject",
            "action",
            "verdict",
            "ruling",
            "decision",
            "stop_reason",
            "receipt_hash",
        ),
    }
    content = _pick(data, "basis", "note", "text", "reason")
    parts: tuple[Payload, ...] = ()
    if content:
        parts = (
            Payload(
                "human_input",
                json.dumps(content, ensure_ascii=False).encode(),
                media_type="application/json",
                format="json",
            ),
        )
    return Projection(row["type"], facts, parts)


def _human_controls(
    g: Graph, mission_id: str, root: str, ids: dict[str, str], tasks: dict[str, str]
) -> None:
    db = g.db(g.task_store)
    overrides = {}
    for row in db.execute(
        "SELECT rowid AS seq_id,* FROM human_overrides WHERE mission_id=?", (mission_id,)
    ):
        original = json.loads(row["json"])
        oid = row["override_id"]
        keys = {**ids, "override_id": oid}
        if original.get("command_id"):
            keys["command_id"] = original["command_id"]
        task = original.get("subject")
        if task in tasks:
            keys["task_id"] = task
        overrides[oid] = g.add(
            g.task_store,
            "human_overrides",
            row["seq_id"],
            "human_override",
            oid,
            parent=tasks.get(task, root),
            ids=keys,
            observed=observed(row["created_at"]),
            project=_override_projection,
        )
    # 保留这些真实控制事件自己的序号与 actor。失败事件中的整份内部报告不可跨导出边界。
    rows = db.execute(
        """
        SELECT seq,event_id,type,task_id,attempt_id,created_at,
               json_extract(payload_json,'$.request_id') AS request_id,
               json_extract(payload_json,'$.command_id') AS command_id,
               coalesce(json_extract(payload_json,'$.override_id'),json_extract(payload_json,'$.via'),
                        json_extract(payload_json,'$.detail.override_id'),
                        json_extract(payload_json,'$.final_report.detail.override_id'))
                   AS override_id
          FROM events WHERE mission_id=? AND (type IN
              ('HumanOverride','HumanCommentAdded','MissionCancelled','TaskCancelled',
               'TaskVerificationAbandoned','ApprovalGranted','ApprovalRejected') OR
              (type='TaskFailed' AND
               json_extract(payload_json,'$.detail.override_id') IS NOT NULL) OR
              (type='MissionFailed' AND
               json_extract(payload_json,'$.final_report.detail.override_id') IS NOT NULL))
        """,
        (mission_id,),
    )
    witnessed = set()
    for row in rows:
        keys = {**ids, "event_id": row["event_id"]}
        for field in ("task_id", "attempt_id", "request_id", "command_id", "override_id"):
            if row[field] is not None:
                keys[field] = str(row[field])
        links: tuple[tuple[str, str], ...] = ()
        oid = row["override_id"]
        if oid in overrides:
            links = (("override", overrides[oid]),)
            if row["type"] == "HumanOverride":
                witnessed.add(oid)
        elif oid is not None or row["type"] == "HumanOverride":
            g.gap(g.task_store, "missing_control_override")
        g.add(
            g.task_store,
            "events",
            row["seq"],
            "human_control",
            row["event_id"],
            parent=tasks.get(row["task_id"], root),
            ids=keys,
            links=links,
            observed=observed(row["created_at"]),
            project=_control_projection,
        )
    for oid in overrides.keys() - witnessed:
        g.gap(overrides[oid], "missing_public_override_event")


def mission(g: Graph, mission_id: str, parent: str | None, ids: dict[str, str]) -> None:
    db = g.db(g.task_store)
    row = db.execute(
        "SELECT rowid AS seq_id,* FROM missions WHERE mission_id=? AND tenant_id=?",
        (mission_id, g.host.tenant_id),
    ).fetchone()
    if row is None:
        g.gap(g.task_store, "missing_mission")
        return
    ids = {**ids, "mission_id": mission_id}
    root = g.add(
        g.task_store,
        "missions",
        row["seq_id"],
        "mission",
        mission_id,
        parent=parent,
        ids=ids,
        observed=observed(row["created_at"]),
        project=_business_projection,
    )
    if row["status"] not in TERMINAL:
        g.in_progress = True
    task_nodes: dict[str, str] = {}
    attempts: dict[str, str] = {}
    for table, kind, key in (
        ("tasks", "task", "task_id"),
        ("attempts", "attempt", "attempt_id"),
        ("dispatch_intents", "dispatch_intent", "intent_id"),
        ("artifacts", "artifact", "artifact_id"),
    ):
        for item in db.execute(
            f"SELECT rowid AS seq_id,* FROM {table} WHERE mission_id=?", (mission_id,)
        ):
            cols = dict(item)
            keys = {
                **ids,
                **{
                    k: str(cols[k])
                    for k in (
                        "task_id",
                        "attempt_id",
                        "intent_id",
                        "subject_id",
                        "artifact_id",
                        "profile_id",
                        "agent_id",
                    )
                    if cols.get(k)
                },
            }
            if kind == "dispatch_intent":
                owner = attempts.get(item["subject_id"], root)
            elif kind == "artifact":
                owner = attempts.get(item["attempt_id"], task_nodes.get(item["task_id"], root))
            else:
                owner = task_nodes.get(cols.get("task_id", ""), root)
            created = cols.get("created_at")
            if created is None:
                created = json.loads(cols["json"]).get("created_at")
            node = g.add(
                g.task_store,
                table,
                item["seq_id"],
                kind,
                item[key],
                parent=owner,
                ids=keys,
                observed=observed(created),
                project=_artifact_projection if kind == "artifact" else _business_projection,
            )
            if kind == "task":
                task_nodes[item[key]] = node
            elif kind == "attempt":
                attempts[item[key]] = node
            elif kind == "dispatch_intent":
                if not cols.get("agent_id"):
                    if cols["state"] in {"CLAIMED", "AGENT_CREATED", "SUBMITTED"}:
                        g.gap(g.task_store, "pending_binding")
                    continue
                if not execution_store(g, item) or not cols.get("expected_turn_id"):
                    g.gap(g.task_store, "invalid_dispatch_binding")
                    continue
                try:
                    execution_turn(
                        g,
                        item["store_id"],
                        item["expected_turn_id"],
                        item["agent_id"],
                        node,
                        keys,
                        engine_input_id=item["input_id"],
                    )
                except (AuditSourceError, sqlite3.DatabaseError):
                    g.gap(item["store_id"], "unavailable_execution_store")
    _human_controls(g, mission_id, root, ids, task_nodes)
    budget(g, "mission_id", mission_id, root, ids)
