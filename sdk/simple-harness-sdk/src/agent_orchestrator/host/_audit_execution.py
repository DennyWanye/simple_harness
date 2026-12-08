# SPDX-License-Identifier: Apache-2.0
"""沿已授权的执行库绑定发现成员，只把源行键和已提交的关联交给分页器。"""

from __future__ import annotations

from datetime import UTC, datetime
from functools import partial

from simple_harness.agents.tools.delegate import CHILD_INPUT_ID
from simple_harness.execution.provider_accounting import ACCOUNTING_KIND

from . import _audit_execution_projection as projection
from ._audit_source import node_id


def _utc(seconds):
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def _rows(g, store, table, columns, where, *params):
    # 标识符和谓词只来自下列固定查询。所有数据值均用参数绑定。
    return g.db(store).execute(
        f"SELECT rowid AS source_row,{columns} FROM {table} WHERE {where} ORDER BY rowid", params
    )


def _add(g, store, table, row, kind, key, observed, parent, ids, *, links=()):
    projector = getattr(projection, kind, None) or partial(projection.simple, kind=kind)
    return g.add(
        store,
        table,
        row["source_row"],
        kind,
        str(key),
        parent=parent,
        observed=_utc(observed),
        ids={**ids, "store_id": store},
        links=links,
        project=projector,
    )


def _ids(ids, row, *names):
    return {**ids, **{key: str(row[key]) for key in names if row[key] is not None}}


def execution_turn(g, store_id, turn_id, agent_id, parent, ids, *, engine_input_id=None):
    _turn(g, store_id, turn_id, agent_id, parent, ids, engine_input_id, set())


def _turn(g, store, turn_id, agent_id, parent, ids, input_id, visited):
    if turn_id in visited:
        g.gap(store, "delegation_cycle")
        return
    visited = visited | {turn_id}
    row = _rows(
        g,
        store,
        "base_agent_turns_v1",
        "turn_id,input_id,created_at,phase",
        "turn_id=? AND agent_id=?",
        turn_id,
        agent_id,
    ).fetchone()
    if row is None or input_id is not None and input_id != row["input_id"]:
        g.gap(store, "engine_turn_binding_missing")
        return
    ids = {**ids, "engine_turn_id": turn_id, "agent_id": agent_id}
    binding = _rows(
        g, store, "base_agent_bindings_v1", "agent_id,run_id,created_at", "agent_id=?", agent_id
    ).fetchone()
    if binding is None:
        g.gap(store, "agent_binding_missing")
        return
    ids = _ids(ids, binding, "run_id")
    engine = _add(
        g, store, "base_agent_turns_v1", row, "engine_turn", turn_id, row["created_at"], parent, ids
    )
    if row["phase"] in ("queued", "running", "result_pending"):
        g.in_progress = True
    agent = _add(
        g,
        store,
        "base_agent_bindings_v1",
        binding,
        "agent",
        agent_id,
        binding["created_at"],
        engine,
        ids,
    )
    _run_node(g, store, binding["run_id"], agent, ids)
    _calls(g, store, engine, ids, turn_id)
    for child in _rows(
        g,
        store,
        "base_agent_delegations_v1",
        "delegation_id,child_agent_id,child_run_id,created_at,state",
        "parent_turn_id=? AND parent_agent_id=?",
        turn_id,
        agent_id,
    ):
        delegation = _add(
            g,
            store,
            "base_agent_delegations_v1",
            child,
            "agent_delegation",
            child["delegation_id"],
            child["created_at"],
            engine,
            _ids(ids, child, "delegation_id", "child_agent_id", "child_run_id"),
        )
        # 原生委派只把独立子 Agent 的 objective 输入交给该父回合。
        sub = (
            g.db(store)
            .execute(
                "SELECT t.turn_id FROM base_agent_bindings_v1 b JOIN base_agent_turns_v1 t "
                "ON t.agent_id=b.agent_id WHERE b.agent_id=? AND b.run_id=? AND t.input_id=?",
                (child["child_agent_id"], child["child_run_id"], CHILD_INPUT_ID),
            )
            .fetchone()
        )
        if sub:
            _turn(
                g, store, sub[0], child["child_agent_id"], delegation, ids, CHILD_INPUT_ID, visited
            )
        elif child["state"] != "failed":
            g.gap(store, "child_agent_binding_missing")


def _run_node(g, store, run_id, parent, ids):
    row = _rows(g, store, "runs", "created_at,state", "run_id=?", run_id).fetchone()
    if row is None:
        g.gap(store, "run_binding_missing")
        return None
    if (
        g.scope.kind == "run"
        and parent is None
        and row["state"] not in {"completed", "failed", "cancelled"}
    ):
        g.in_progress = True
    return _add(g, store, "runs", row, "run", run_id, row["created_at"], parent, ids)


def execution_run(g, store_id, run_id, parent, ids, *, authorized_turns=()):
    ids = {**ids, "run_id": run_id}
    run = _run_node(g, store_id, run_id, parent, ids)
    if run is not None:
        for turn, agent, input_id in authorized_turns:
            execution_turn(g, store_id, turn, agent, run, ids, engine_input_id=input_id)
        # 有引擎的 Run 只含上层核验的回合，其他无绑定的请求不能归入该权限域。
        if authorized_turns:
            return
        _calls(g, store_id, run, ids, None)
        # 独立 Run 可以有无模型来源的工具和准入拒绝。
        for row in _observations(g, store_id, "run_id=? AND invocation_id IS NULL", run_id):
            _observation(g, store_id, row, run, ids, execution=True)


def _calls(g, store, parent, ids, turn_id):
    run_id = ids["run_id"]
    db = g.db(store)
    # turn_id 为 None 表示独立 Run；此入口不跨入复用同一 Run 的其他引擎回合。
    where = "run_id=? AND engine_turn_id IS ?"
    calls = {}
    for row in _rows(
        g,
        store,
        "provider_invocations",
        "invocation_id,request_id,claimed_at,state,handoff_attempt",
        where,
        run_id,
        turn_id,
    ):
        invocation_id = row["invocation_id"]
        call_ids = _ids(ids, row, "invocation_id", "request_id")
        call = _add(
            g,
            store,
            "provider_invocations",
            row,
            "invocation",
            invocation_id,
            row["claimed_at"],
            parent,
            call_ids,
            links=(("run", node_id(store, "run", run_id)),),
        )
        calls[invocation_id] = call
        if row["state"] in ("claimed", "handed_off"):
            g.in_progress = True
        attempts = {}
        for leaf in _rows(
            g,
            store,
            "provider_attempts",
            "attempt_id,started_at,status,retry_of,fallback_from",
            "invocation_id=?",
            invocation_id,
        ):
            attempt_id = leaf["attempt_id"]
            phys_ids = {**call_ids, "physical_attempt_id": str(attempt_id)}
            links = tuple(
                (k, node_id(store, "physical_attempt", str(leaf[k])))
                for k in ("retry_of", "fallback_from")
                if leaf[k] is not None
            )
            phys = _add(
                g,
                store,
                "provider_attempts",
                leaf,
                "physical_attempt",
                attempt_id,
                leaf["started_at"],
                call,
                phys_ids,
                links=links,
            )
            attempts[attempt_id] = phys
            if leaf["status"] == "started":
                g.in_progress = True
            if leaf["status"] == "partial":
                g.gap(phys, "partial_stream")
            _parts(g, store, phys, phys_ids, leaf)
        for obs in _observations(g, store, "run_id=? AND invocation_id=?", run_id, invocation_id):
            phys_id = obs["physical_attempt_id"]
            if phys_id is not None and phys_id not in attempts:
                g.gap(call, "tool_attempt_missing")
                continue
            _observation(g, store, obs, attempts.get(phys_id, call), call_ids, execution=True)
        _resolutions(g, store, "provider", invocation_id, call, call_ids)
        for receipt in _rows(
            g,
            store,
            "run_events",
            "event_id,created_at,json_extract(payload_json,'$.physical_attempt_id') AS physical_id",
            "kind=? AND run_id=? AND json_extract(payload_json,'$.identity.invocation_id')=?",
            ACCOUNTING_KIND,
            run_id,
            invocation_id,
        ):
            physical = attempts.get(receipt["physical_id"])
            _add(
                g,
                store,
                "run_events",
                receipt,
                "accounting",
                receipt["event_id"],
                receipt["created_at"],
                call,
                call_ids,
                links=(("reconciles", physical or call),),
            )
        if turn_id is not None:
            _context(g, store, row["request_id"], call, call_ids)
    for row in _rows(
        g,
        store,
        "provider_admission_decisions",
        "seq,invocation_id,intent_id,mission_id,subject_id,observed_at",
        where,
        run_id,
        turn_id,
    ):
        _add(
            g,
            store,
            "provider_admission_decisions",
            row,
            "admission",
            row["seq"],
            row["observed_at"],
            calls.get(row["invocation_id"], parent),
            _ids(ids, row, "invocation_id", "subject_id", "mission_id", "intent_id"),
        )
    # 较早的门在建立 claim 前采集，部分门从 invocation 才能得到回合号。
    if turn_id is not None:
        for row in db.execute(
            "SELECT d.rowid source_row,d.seq,d.invocation_id,d.intent_id,d.mission_id,d.subject_id,"
            "d.observed_at FROM provider_admission_decisions d JOIN provider_invocations i "
            "ON i.invocation_id=d.invocation_id AND i.run_id=d.run_id "
            "WHERE i.run_id=? AND i.engine_turn_id=? AND d.engine_turn_id IS NULL",
            (run_id, turn_id),
        ):
            _add(
                g,
                store,
                "provider_admission_decisions",
                row,
                "admission",
                row["seq"],
                row["observed_at"],
                calls[row["invocation_id"]],
                _ids(ids, row, "invocation_id", "subject_id", "mission_id", "intent_id"),
            )


def _parts(g, store, parent, ids, leaf):
    columns = ",".join(("seq AS stream_seq", *projection.STREAM_LOCATOR_KEYS[1:]))
    for part in _rows(g, store, "audit_stream_parts", columns, "attempt_id=?", leaf["attempt_id"]):
        # 子片没有单独的观察时钟；它继承所属尝试的固定观察时刻并以源序号排序。
        _add(
            g,
            store,
            "audit_stream_parts",
            part,
            "stream_part",
            f"{leaf['attempt_id']}/{part['stream_seq']}",
            leaf["started_at"],
            parent,
            _ids(ids, part, *projection.STREAM_LOCATOR_KEYS),
        )


def _observations(g, store, where, *params):
    return _rows(
        g,
        store,
        "tool_observations",
        "observation_id,observed_at,call_id,raw_call_id,"
        "effect_id,physical_attempt_id,invocation_id",
        where,
        *params,
    )


def add_session_observation(g, store_id, observation_id, parent, ids):
    for row in _observations(g, store_id, "observation_id=?", observation_id):
        _observation(g, store_id, row, parent, ids, execution=False)


def add_observations(g, store_id, call_id, parent, ids):
    # Session 账内的直接工具和人工命令允许没有模型调用/Run。
    for row in _observations(g, store_id, "call_id=?", call_id):
        _observation(g, store_id, row, parent, ids, execution=False)


def _observation(g, store, row, parent, ids, *, execution):
    ids = _ids(
        ids, row, "call_id", "raw_call_id", "effect_id", "physical_attempt_id", "invocation_id"
    )
    obs = _add(
        g,
        store,
        "tool_observations",
        row,
        "tool_observation",
        row["observation_id"],
        row["observed_at"],
        parent,
        ids,
    )
    if execution and row["effect_id"] is not None:
        effect = _rows(
            g,
            store,
            "execution_effects",
            "effect_id,prepared_at",
            "effect_id=? AND run_id=? AND call_id=?",
            row["effect_id"],
            ids["run_id"],
            row["call_id"],
        ).fetchone()
        if effect is None:
            g.gap(obs, "effect_binding_missing")
            return
        target = _add(
            g,
            store,
            "execution_effects",
            effect,
            "effect",
            effect["effect_id"],
            effect["prepared_at"],
            obs,
            ids,
        )
        _resolutions(g, store, "tool", effect["effect_id"], target, ids)


def _resolutions(g, store, kind, identity, parent, ids):
    for row in _rows(
        g,
        store,
        "reconciliation_resolutions",
        "resolution_id,created_at",
        "kind=? AND ledger_identity=?",
        kind,
        identity,
    ):
        _add(
            g,
            store,
            "reconciliation_resolutions",
            row,
            "reconciliation",
            row["resolution_id"],
            row["created_at"],
            parent,
            ids,
            links=(("reconciles", parent),),
        )


def _context(g, store, request_id, parent, ids):
    db = g.db(store)
    params = ids["agent_id"], ids["engine_turn_id"], request_id
    for row in _rows(
        g,
        store,
        "base_agent_context_selections_v1",
        "selection_id,created_at,summary_id,recall_ref",
        "agent_id=? AND turn_id=? AND provider_request_id=?",
        *params,
    ):
        selection = _add(
            g,
            store,
            "base_agent_context_selections_v1",
            row,
            "context_selection",
            row["selection_id"],
            row["created_at"],
            parent,
            ids,
        )
        if row["summary_id"]:
            summary = _rows(
                g,
                store,
                "base_agent_session_summaries_v1",
                "summary_id,created_at",
                "agent_id=? AND summary_id=?",
                ids["agent_id"],
                row["summary_id"],
            ).fetchone()
            if summary:
                _add(
                    g,
                    store,
                    "base_agent_session_summaries_v1",
                    summary,
                    "summary",
                    summary["summary_id"],
                    summary["created_at"],
                    selection,
                    ids,
                )
            else:
                g.gap(selection, "summary_missing")
    if not db.execute("SELECT 1 FROM sqlite_schema WHERE name='arp_context_requests'").fetchone():
        return
    for row in _rows(
        g,
        store,
        "arp_context_requests",
        "context_id,created_at_ms,"
        "json_extract(manifest_json,'$.retrieval_receipt_ref.id') AS recall_key",
        "agent_id=? AND turn_id=? AND original_request_key=?",
        *params,
    ):
        context = _add(
            g,
            store,
            "arp_context_requests",
            row,
            "arp_context",
            row["context_id"],
            row["created_at_ms"] / 1000,
            parent,
            ids,
        )
        recall = _rows(
            g,
            store,
            "arp_context_recalls",
            "recall_key",
            "agent_id=? AND turn_id=? AND original_request_key=? AND recall_key=?",
            *params,
            row["recall_key"],
        ).fetchone()
        if recall:
            _add(
                g,
                store,
                "arp_context_recalls",
                recall,
                "recall",
                recall["recall_key"],
                row["created_at_ms"] / 1000,
                context,
                ids,
            )
        else:
            g.gap(context, "recall_missing")
