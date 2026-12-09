# SPDX-License-Identifier: Apache-2.0
"""从经过身份核验的任务、执行或 Session 账定位原始行，关系只由提交时保留的编号决定。"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from functools import partial
from typing import Any

from simple_harness.agents.arp.strict import digest
from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork

from ._audit_execution import (
    add_observations,
    add_session_observation,
    execution_run,
    execution_turn,
)
from ._audit_mission import budget, execution_store, mission, observed
from ._audit_source import AuditSourceError, Graph, Payload, Projection, node_id
from .session_ledger import SessionError


def _store_id(sid: str) -> str:
    if not isinstance(sid, str) or re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sid) is None:
        raise SessionError("not_found_or_forbidden")
    return f"sessions/{sid}/session.sqlite3"


def _record(db: sqlite3.Connection, namespace: str, key: str) -> sqlite3.Row | None:
    return db.execute(
        "SELECT rowid AS seq_id,* FROM records WHERE namespace=? AND key=?", (namespace, key)
    ).fetchone()


def _body(row: sqlite3.Row | None) -> dict[str, Any]:
    return json.loads(row["body"]) if row is not None else {}


def _session(g: Graph, sid: str) -> sqlite3.Connection:
    try:
        db = g.db(_store_id(sid))
        identity = _body(_record(db, "meta", "identity"))
    except (AuditSourceError, sqlite3.DatabaseError):
        raise SessionError("not_found_or_forbidden") from None
    if identity != {"tenant_id": g.host.tenant_id, "principal_id": g.host.principal.principal_id}:
        raise SessionError("not_found_or_forbidden")
    return db


def _match(db: sqlite3.Connection, namespace: str, field: str, value: str) -> list[sqlite3.Row]:
    return db.execute(
        "SELECT rowid AS seq_id,* FROM records WHERE namespace=? "
        "AND json_extract(body,?)=? ORDER BY rowid",
        (namespace, "$." + field, value),
    ).fetchall()


def _record_projection(g: Graph, row: sqlite3.Row, ids: Mapping[str, str]) -> Projection:
    data = _body(row)
    receipt = data.get("receipt") or {}
    state = data.get("state") or receipt.get("state") or receipt.get("status") or "recorded"
    if row["namespace"] == "delegations":
        state = data.get("terminal_status") or (
            "bound" if data.get("mission_id") else "pending_binding"
        )
    fields = (
        "source",
        "kind",
        "reason",
        "slot",
        "spec_hash",
        "spec_drift",
        "intent_binding",
        "command_id",
        "origin_session_id",
        "origin_turn_id",
        "child_key",
        "child_session_id",
        "event_id",
        "source_event_seq",
        "status",
        "version",
        "cancel_requested",
        "name",
        "connector",
        "operation",
        "params_hash",
        "binding_hash",
        "receipt_ref",
        "mission_id",
    )
    facts = {k: data[k] for k in fields if k in data}
    return Projection(str(state), facts)


def _settlements(g: Graph, sid: str, turn: str) -> tuple[tuple[str, str, str], ...]:
    source = _session(g, sid)
    keys = set()
    for binding in source.execute(
        "SELECT * FROM chat_turn_bindings WHERE session_id=? AND session_turn_id=?", (sid, turn)
    ):
        if not execution_store(g, binding, f"sessions/{sid}/chat"):
            continue
        try:
            db = g.db(g.task_store)
            edb = g.db(binding["store_id"])
            for r in edb.execute(
                "SELECT invocation_id FROM provider_invocations WHERE engine_turn_id=?",
                (binding["engine_turn_id"],),
            ):
                if db.execute(
                    "SELECT 1 FROM imported_usage WHERE store_id=? AND invocation_id=? "
                    "AND subject_id=?",
                    (binding["store_id"], r[0], binding["subject_id"]),
                ).fetchone():
                    keys.add((binding["store_id"], r[0], binding["subject_id"]))
        except (AuditSourceError, sqlite3.DatabaseError):
            g.gap(g.task_store, "missing_settlement_source")
    return tuple(sorted(keys))


def _turn_projection(
    g: Graph,
    row: sqlite3.Row,
    ids: Mapping[str, str],
    *,
    settlements: tuple[tuple[str, str, str], ...],
) -> Projection:
    data = _body(row)
    receipt = data.get("receipt") or {}
    state = receipt.get("state") or data.get("state") or "in_progress"
    facts: dict[str, Any] = {
        "source": data.get("source"),
        "input_id": data.get("source_input_id") or data.get("input_id"),
    }
    # 固定已导入的结算身份，再取该身份当前的权威用量及费用；预算预留不计作价格。
    inputs: list[int | None] = []
    outputs: list[int | None] = []
    prices: list[int | None] = []
    for store, invocation_id, subject in settlements:
        db = Database(g.root / store, g.db(store), content_root=g.root / "content")
        ledger = SqliteExecutionUnitOfWork(db)
        imported = (
            g.db(g.task_store)
            .execute(
                "SELECT unknown,input_tokens,output_tokens "
                "FROM imported_usage WHERE store_id=? AND invocation_id=? AND subject_id=?",
                (store, invocation_id, subject),
            )
            .fetchone()
        )
        if imported is None:
            raise AuditSourceError("missing_imported_usage")
        reconciliation = ledger.read_provider_accounting_receipt(invocation_id)
        if reconciliation:
            usage = reconciliation["usage"]
            inputs.append(usage.get("input_tokens"))
            outputs.append(usage.get("output_tokens"))
            prices.append(reconciliation["cost"].get("amount_micros"))
        else:
            inputs.append(None if imported["unknown"] else imported["input_tokens"])
            outputs.append(None if imported["unknown"] else imported["output_tokens"])
            handoff = db.connection.execute(
                "SELECT handoff_attempt FROM provider_invocations WHERE invocation_id=?",
                (invocation_id,),
            ).fetchone()
            if handoff is None:
                raise AuditSourceError("missing_invocation")
            prices.append(ledger.latest_attempt_charge(invocation_id, handoff[0]).amount_micros)

    def total(values: list[int | None]) -> int | None:
        return sum(x for x in values if x is not None) if values and None not in values else None

    facts["settled_usage"] = {
        "settlements": len(settlements),
        "input_tokens": total(inputs),
        "output_tokens": total(outputs),
        "cost_micros": total(prices),
        "source": "imported_usage",
    }
    text = data.get("input", data.get("text", ""))
    return Projection(str(state), facts, (Payload("user_input", text.encode()),) if text else ())


def _binding_projection(g: Graph, row: sqlite3.Row, ids: Mapping[str, str]) -> Projection:
    return Projection(
        "registered",
        {
            k: row[k]
            for k in ("profile_id", "store_id", "subject_id", "engine_input_id", "may_nudge")
        },
    )


def _edge_projection(g: Graph, row: sqlite3.Row, ids: Mapping[str, str]) -> Projection:
    return Projection(
        "recorded",
        {
            k: row[k]
            for k in (
                "relation",
                "source_session_id",
                "source_id",
                "target_session_id",
                "target_id",
            )
        },
    )


def _child(g: Graph, sid: str, child_id: str) -> sqlite3.Connection | None:
    try:
        src = _session(g, sid)
        child = _session(g, child_id)
        parent = _body(_record(child, "meta", "parent"))
        registered = _body(_record(src, "children", parent.get("child_key", "")))
        if (
            parent.get("parent_session_id") == sid
            and registered.get("child_session_id") == child_id
        ):
            return child
    except SessionError:
        pass
    g.gap(_store_id(sid), "unavailable_child_binding")
    return None


def _attach_record(
    g: Graph,
    sid: str,
    row: sqlite3.Row,
    kind: str,
    key: str,
    parent: str,
    ids: dict[str, str],
    *,
    links: tuple[tuple[str, str], ...] = (),
) -> str:
    return g.add(
        _store_id(sid),
        "records",
        row["seq_id"],
        kind,
        key,
        parent=parent,
        ids=ids,
        observed=observed(_body(row).get("created_at")),
        project=_record_projection,
        links=links,
    )


def _delegations(g: Graph, sid: str, origin_sid: str, turn: str, parent: str) -> None:
    db = _session(g, sid)
    ids = {"session_id": sid, "turn_id": turn}
    calls: dict[str, list[str]] = {}
    # Session 原生命令保存的 attempt_id 正是传入委派工具的 Run 号。
    # 在已授权源回合内核对 Run 和调用号，直达委派则保留原回合作为父节点。
    effects: dict[tuple[str, str], list[str]] = {}
    for member in g.members.values():
        if (
            member.key[2] == "effect"
            and member.ids.get("session_id") == origin_sid
            and member.ids.get("turn_id") == turn
        ):
            identity = member.ids["run_id"], member.ids["call_id"]
            effects.setdefault(identity, []).append(member.key[-1])
    for row in _match(db, "delegation_calls", "turn_id", turn):
        data = _body(row)
        did = data.get("delegation_id")
        if did:
            run, call = data["attempt_id"], data["call_id"]
            owners = effects.get((run, call), [])
            keys = {**ids, "call_id": call, "delegation_id": did}
            if len(owners) == 1:
                keys["run_id"] = run
            elif len(owners) > 1:
                g.gap(_store_id(sid), "ambiguous_delegation_source")
            attached = _attach_record(
                g,
                sid,
                row,
                "delegation_call",
                row["key"],
                owners[0] if len(owners) == 1 else parent,
                keys,
            )
            calls.setdefault(did, []).append(attached)
    for row in _match(db, "delegations", "origin_turn_id", turn):
        data = _body(row)
        if (
            data.get("origin_session_id") != origin_sid
            or data.get("principal_id") != g.host.principal.principal_id
        ):
            continue
        did = data["delegation_id"]
        keys = {**ids, "delegation_id": did}
        if data.get("call_id"):
            keys["call_id"] = data["call_id"]
        sources = calls.pop(did, [])
        node = _attach_record(
            g,
            sid,
            row,
            "delegation",
            did,
            sources[0] if sources else parent,
            keys,
            links=tuple(("delegation_call", source) for source in sources[1:]),
        )
        if data.get("mission_id"):
            try:
                mission(g, data["mission_id"], node, keys)
            except (AuditSourceError, sqlite3.DatabaseError):
                g.gap(g.task_store, "unavailable_mission_store")
        elif not data.get("error"):
            g.gap(_store_id(sid), "pending_binding")
    if calls:
        g.gap(_store_id(sid), "unbound_delegation_call")


def _edges(g: Graph, sid: str, turn: str, input_ids: set[str], parent: str) -> None:
    own = _session(g, sid)
    root_id = _body(_record(own, "meta", "parent")).get("parent_session_id", sid)
    for ledger_sid in {root_id, sid}:
        db = _session(g, ledger_sid)
        store = _store_id(ledger_sid)
        for source in input_ids | {turn}:
            for row in db.execute(
                "SELECT * FROM session_audit_edges WHERE source_session_id=? AND source_id=?",
                (sid, source),
            ):
                relation = row["relation"]
                target_sid = row["target_session_id"]
                target = row["target_id"]
                try:
                    target_db = _session(g, target_sid)
                except SessionError:
                    g.gap(store, "unavailable_edge_target")
                    continue
                namespace = "inbox" if relation == "consumes" else "authorization_requests"
                target_row = _record(target_db, namespace, target)
                target_node = node_id(_store_id(target_sid), namespace, target)
                ids = {"session_id": sid, "turn_id": turn}
                edge = g.add(
                    store,
                    "session_audit_edges",
                    row["seq"],
                    relation,
                    str(row["seq"]),
                    parent=parent,
                    ids=ids,
                    observed=observed(row["observed_at"]),
                    links=((relation, target_node),),
                    project=_edge_projection,
                )
                if target_row is None:
                    g.gap(store, "missing_edge_target")
                    continue
                result = _attach_record(
                    g,
                    target_sid,
                    target_row,
                    namespace,
                    target,
                    edge,
                    {**ids, "session_id": target_sid},
                )
                data = _body(target_row)
                if relation == "authorized_by":
                    add_observations(g, _store_id(target_sid), target, result, ids)
                elif data.get("source_event_seq") and data.get("mission_id"):
                    # 只给出被消费的那条结果，不沿目标回合回溯其全部内容。
                    event = (
                        g.db(g.task_store)
                        .execute(
                            "SELECT seq,type,created_at FROM events WHERE mission_id=? AND seq=?",
                            (data["mission_id"], data["source_event_seq"]),
                        )
                        .fetchone()
                    )
                    if event is None:
                        g.gap(g.task_store, "missing_consumed_event")
                    else:
                        g.add(
                            g.task_store,
                            "events",
                            event["seq"],
                            "mission_event",
                            str(event["seq"]),
                            parent=result,
                            observed=observed(event["created_at"]),
                            ids={**ids, "mission_id": data["mission_id"]},
                            project=_event_projection,
                        )


def _event_projection(g: Graph, row: sqlite3.Row, ids: Mapping[str, str]) -> Projection:
    return Projection("recorded", {"seq": row["seq"], "type": row["type"]})


def _turn(g: Graph, sid: str, turn: str, parent: str | None = None) -> None:
    db = _session(g, sid)
    store = _store_id(sid)
    rows = _match(db, "turns", "turn_id", turn) or _match(db, "queued_inputs", "turn_id", turn)
    if not rows:
        if parent is None:
            raise SessionError("not_found_or_forbidden")
        g.gap(store, "missing_child_turn")
        return
    if node_id(store, "turn", turn) in g.members:
        return
    row = rows[0]
    data = _body(row)
    ids = {"session_id": sid, "turn_id": turn}
    if not data.get("receipt") and data.get("state") not in {"done", "failed", "cancelled"}:
        g.in_progress = True
    clock = data.get("created_at")
    if clock is None:
        clock = db.execute(
            "SELECT min(observed_at) FROM tool_observations WHERE call_id=? "
            "AND observation_type='human_input'",
            (turn,),
        ).fetchone()[0]
    root = g.add(
        store,
        "records",
        row["seq_id"],
        "turn",
        turn,
        parent=parent,
        ids=ids,
        observed=observed(clock),
        project=partial(_turn_projection, settlements=_settlements(g, sid, turn)),
    )
    add_observations(g, store, turn, root, ids)
    for b in db.execute(
        "SELECT * FROM chat_turn_bindings WHERE session_id=? AND session_turn_id=?", (sid, turn)
    ):
        keys = {
            **ids,
            **{k: b[k] for k in ("agent_id", "engine_turn_id", "profile_id", "subject_id")},
        }
        binding = g.add(
            store,
            "chat_turn_bindings",
            b["seq"],
            "turn_binding",
            str(b["seq"]),
            parent=root,
            ids=keys,
            observed=observed(b["observed_at"]),
            project=_binding_projection,
        )
        try:
            budget(g, "subject_id", b["subject_id"], binding, keys)
        except (AuditSourceError, sqlite3.DatabaseError):
            g.gap(g.task_store, "unavailable_budget_store")
        if not execution_store(g, b, f"sessions/{sid}/chat"):
            g.gap(store, "invalid_execution_binding")
            continue
        try:
            execution_turn(
                g,
                b["store_id"],
                b["engine_turn_id"],
                b["agent_id"],
                binding,
                keys,
                engine_input_id=b["engine_input_id"],
            )
        except (AuditSourceError, sqlite3.DatabaseError):
            g.gap(b["store_id"], "unavailable_execution_store")
    for voice in _match(db, "voice_calls", "input_key", data.get("idempotency_key", "")):
        call = _body(voice)
        keys = {**ids, "call_id": voice["key"], "raw_call_id": call["call_id"]}
        attached = _attach_record(g, sid, voice, "voice_call", voice["key"], root, keys)
        add_observations(g, store, voice["key"], attached, keys)
    for action in _match(db, "action_intents", "turn_id", turn):
        intent = _body(action)
        operation = intent["operation_key"]
        keys = {**ids, "effect_id": operation}
        attached = _attach_record(g, sid, action, "action_intent", operation, root, keys)
        effect = _record(db, "effects", operation)
        if effect:
            attached = _attach_record(g, sid, effect, "session_effect", operation, attached, keys)
        call = (intent.get("tool_origin") or {}).get("call_id", operation)
        # 一个 raw call id 可能跨轮重复；Session 效果只沿完整原生来源或 operation_key。
        for obs in db.execute(
            "SELECT observation_id FROM tool_observations WHERE effect_id=? "
            "OR (call_id=? AND (call_id=? OR (run_id IS ? AND invocation_id IS ?)))",
            (
                operation,
                call,
                operation,
                (intent.get("tool_origin") or {}).get("run_id"),
                (intent.get("tool_origin") or {}).get("invocation_id"),
            ),
        ):
            add_session_observation(g, store, obs["observation_id"], attached, keys)
    _delegations(g, sid, sid, turn, root)
    for route in _match(db, "delegation_routes", "turn_id", turn):
        dest = _body(route)["destination_session_id"]
        if dest != sid and _child(g, sid, dest) is not None:
            _delegations(g, dest, sid, turn, root)
    for command in _match(db, "command_routes", "turn_id", turn):
        cmd = _body(command)
        cmd_id = cmd["command_id"]
        keys = {**ids, "command_id": cmd_id, "call_id": cmd["call_id"]}
        route_node = _attach_record(g, sid, command, "command_route", command["key"], root, keys)
        receipt = _record(db, "commands", cmd_id)
        if receipt:
            _attach_record(g, sid, receipt, "command", cmd_id, route_node, keys)
        add_observations(g, store, cmd_id, route_node, keys)
        children = _match(db, "children", "command_id", cmd_id)
        if cmd["kind"] == "child_send":
            # 实际回执同时带命令号、子键和输入号。只从这个回合和调用的公开结果定位目标。
            for member in tuple(g.members.values()):
                if (
                    member.table != "tool_observations"
                    or member.ids.get("turn_id") != turn
                    or member.ids.get("run_id") != cmd["attempt_id"]
                    or member.ids.get("call_id") != cmd["call_id"]
                ):
                    continue
                result = g.project(member)
                if result.state not in {"full_result", "model_projection"}:
                    continue
                for payload in result.content:
                    if payload.format != "json":
                        continue
                    value = json.loads(payload.data)
                    if isinstance(value, dict) and "outcome" in value:
                        value = value.get("value")
                    if (
                        isinstance(value, dict)
                        and value.get("command_id") == cmd_id
                        and isinstance(value.get("child_key"), str)
                    ):
                        child = _record(db, "children", value["child_key"])
                        if child is not None:
                            children.append(child)
        for child in children:
            child_sid = _body(child)["child_session_id"]
            child_db = _child(g, sid, child_sid)
            if child_db is None:
                continue
            child_node = _attach_record(
                g,
                sid,
                child,
                "child_session",
                child_sid,
                route_node,
                {**ids, "child_session_id": child_sid},
            )
            if cmd["kind"] == "child_send":
                receipt = _record(child_db, "commands", cmd_id)
                if receipt is not None:
                    _attach_record(g, child_sid, receipt, "command", cmd_id, child_node, keys)
                    add_observations(g, _store_id(child_sid), cmd_id, child_node, keys)
                for accepted in _match(child_db, "queued_inputs", "command_id", cmd_id):
                    queued = _body(accepted)
                    if (
                        queued.get("source_session_id") == sid
                        and queued.get("origin_turn_id") == turn
                    ):
                        _turn(g, child_sid, queued["turn_id"], child_node)
    inputs = {r["key"] for r in _match(db, "queued_inputs", "turn_id", turn)}
    if data.get("source_input_id"):
        inputs.add(data["source_input_id"])
    _edges(g, sid, turn, inputs, root)


def _missions(g: Graph, sid: str) -> set[str]:
    db = _session(g, sid)
    authorized = {
        row[0]
        for row in db.execute(
            "SELECT json_extract(body,'$.mission_id') FROM records WHERE namespace='delegations' "
            "AND json_extract(body,'$.principal_id')=? "
            "AND json_extract(body,'$.mission_id') IS NOT NULL",
            (g.host.principal.principal_id,),
        )
    }
    for route in db.execute(
        "SELECT DISTINCT json_extract(body,'$.destination_session_id') AS sid,"
        "json_extract(body,'$.turn_id') AS turn FROM records WHERE namespace='delegation_routes'"
    ):
        if route["sid"] == sid:
            continue
        child = _child(g, sid, route["sid"])
        if child is not None:
            authorized.update(
                d["mission_id"]
                for row in _match(child, "delegations", "origin_turn_id", route["turn"])
                if (d := _body(row)).get("mission_id")
                and d.get("origin_session_id") == sid
                and d.get("principal_id") == g.host.principal.principal_id
            )
    return authorized


def _standalone_bindings(g: Graph, sid: str, *, turn: str | None = None) -> list[sqlite3.Row]:
    db = g.db(g.task_store)
    sql = "SELECT * FROM chat_turn_bindings WHERE session_id=?"
    args = [sid]
    if turn is not None:
        sql += (
            " AND session_turn_id IN (SELECT session_turn_id FROM chat_turn_bindings "
            "WHERE session_id=? AND (session_turn_id=? OR engine_turn_id=?))"
        )
        args.extend([sid, turn, turn])
    result = []
    for row in db.execute(sql, args):
        if not execution_store(g, row, "chat"):
            continue
        edb = g.db(row["store_id"])
        intent = edb.execute(
            "SELECT creation_key,original_receipt_ref_json FROM arp_creation_intents "
            "WHERE proposed_agent_id=? AND state='BOUND'",
            (row["agent_id"],),
        ).fetchone()
        if intent is None:
            continue
        # 原生产创建回执的摘要覆盖登录 tenant、principal 与完整创建命令。复用原签发函数。
        if g.host.native is None:
            continue
        caller = g.host.native.control_caller(
            {"command_id": f"chat-create:{intent['creation_key']}"}
        )
        if json.loads(intent["original_receipt_ref_json"]) == caller.command_receipt_ref.to_json():
            result.append(row)
    return result


def _standalone_turn(g: Graph, sid: str, rows: list[sqlite3.Row]) -> None:
    parents = {r["session_turn_id"] for r in rows}
    if len(parents) != 1:
        raise SessionError("not_found_or_forbidden")
    parent = parents.pop()
    for row in rows:
        ids = {
            "session_id": sid,
            "turn_id": parent,
            "engine_turn_id": row["engine_turn_id"],
            "agent_id": row["agent_id"],
            "subject_id": row["subject_id"],
        }
        binding = g.add(
            g.task_store,
            "chat_turn_bindings",
            row["seq"],
            "turn_binding",
            str(row["seq"]),
            ids=ids,
            observed=observed(row["observed_at"]),
            project=_binding_projection,
        )
        budget(g, "subject_id", row["subject_id"], binding, ids)
        execution_turn(
            g,
            row["store_id"],
            row["engine_turn_id"],
            row["agent_id"],
            binding,
            ids,
            engine_input_id=row["engine_input_id"],
        )


def _profile_owner(db: sqlite3.Connection, profile: str, tenant: str) -> bool:
    rows = db.execute(
        "SELECT profile_id,body_json,body_hash,activation_receipt_json FROM arp_profiles"
    ).fetchall()
    for row in rows:
        body = json.loads(row["body_json"])
        receipt = json.loads(row["activation_receipt_json"])
        if (
            row["profile_id"] != profile
            or body["profile_id"] != profile
            or row["body_hash"] != digest(body)
            or receipt.get("kind") != "deployment_activation"
            or receipt.get("tenant_id") != tenant
            or receipt.get("profile_id") != profile
            or body["activation_receipt_ref"]["content_hash"] != digest(receipt)
        ):
            return False
    return bool(rows)


def _run(g: Graph, sid: str | None, run: str, db: sqlite3.Connection | None) -> None:
    targets: dict[str, set[tuple[str, str, str]]] = {}
    candidates = (
        [
            (b, f"sessions/{sid}/chat")
            for b in db.execute(
                "SELECT agent_id,store_id,profile_id,engine_turn_id,engine_input_id "
                "FROM chat_turn_bindings WHERE session_id=?",
                (sid,),
            )
        ]
        if db is not None
        else []
    )
    if sid is not None:
        candidates.extend((r, "chat") for r in _standalone_bindings(g, sid))
    for mid in _missions(g, sid) if db is not None and sid is not None else ():
        candidates.extend(
            (row, "")
            for row in g.db(g.task_store).execute(
                "SELECT agent_id,store_id,profile_id,expected_turn_id AS engine_turn_id,"
                "input_id AS engine_input_id FROM dispatch_intents JOIN missions USING(mission_id) "
                "WHERE mission_id=? AND tenant_id=? AND agent_id IS NOT NULL",
                (mid, g.host.tenant_id),
            )
        )
    for b, directory in candidates:
        if not execution_store(g, b, directory):
            continue
        try:
            edb = g.db(b["store_id"])
            if edb.execute(
                "SELECT 1 FROM base_agent_bindings_v1 WHERE agent_id=? AND run_id=?",
                (b["agent_id"], run),
            ).fetchone():
                targets.setdefault(b["store_id"], set()).add(
                    (b["engine_turn_id"], b["agent_id"], b["engine_input_id"])
                )
        except (AuditSourceError, sqlite3.DatabaseError):
            g.gap(b["store_id"], "unavailable_execution_store")
    # 原生池每个 profile 独占一个物理执行库。部署激活回执证明租户，执行会话证明用户。
    # 原始 Run 输入、业务快照的扩展字段和后来创建的同名 Session 均不授予权限。
    assembled = getattr(g.host.orchestrator, "_assembled", None)
    for profile, pool in assembled.pools.items() if assembled else ():
        source = pool.execution_db.absolute().relative_to(g.root).as_posix()
        try:
            edb = g.db(source)
            independent = edb.execute(
                "SELECT 1 FROM runs r JOIN execution_sessions s "
                "ON s.session_id=r.execution_session_id "
                "WHERE r.run_id=? AND (? IS NULL OR s.session_id=?) AND s.user_id=? "
                "AND NOT EXISTS(SELECT 1 FROM base_agent_bindings_v1 b WHERE b.run_id=r.run_id)",
                (run, sid, sid, g.host.principal.principal_id),
            ).fetchone()
            if independent is not None and _profile_owner(edb, profile, g.host.tenant_id):
                targets.setdefault(source, set())
        except (AuditSourceError, sqlite3.DatabaseError):
            g.gap(source, "unavailable_execution_store")
    if len(targets) != 1:
        raise SessionError("not_found_or_forbidden")
    store, turns = targets.popitem()
    ids = {"session_id": sid} if sid is not None else {}
    execution_run(g, store, run, None, ids, authorized_turns=sorted(turns))


def _session_graph(g: Graph, sid: str) -> None:
    scope = g.scope
    exists = (g.root / _store_id(sid)).is_file()
    session_db = _session(g, sid) if exists else None
    if scope.kind == "turn":
        native = (
            session_db is not None
            and session_db.execute(
                "SELECT 1 FROM records WHERE namespace IN ('turns','queued_inputs') "
                "AND json_extract(body,'$.turn_id')=? LIMIT 1",
                (scope.id,),
            ).fetchone()
            is not None
        )
        try:
            independent = _standalone_bindings(g, sid, turn=scope.id)
        except (AuditSourceError, sqlite3.DatabaseError):
            if not native:
                raise SessionError("not_found_or_forbidden") from None
            g.gap(g.task_store, "unavailable_binding_source")
            independent = []
        if native and independent:
            raise SessionError("not_found_or_forbidden")
        if native:
            _turn(g, sid, scope.id)
        else:
            _standalone_turn(g, sid, independent)
    elif scope.kind == "mission" and session_db is not None and scope.id in _missions(g, sid):
        mission(g, scope.id, None, {"session_id": sid})
    elif scope.kind == "run":
        _run(g, sid, scope.id, session_db)
    else:
        raise SessionError("not_found_or_forbidden")


def build_graph(g: Graph) -> None:
    sid, scope = g.session_id, g.scope
    if sid is not None:
        _session_graph(g, sid)
    elif scope.kind == "mission":
        # 创建事务冻结 revision 1 的授权主体；后续改要求或同租户查询均不改变创建归属。
        owned = (
            g.db(g.task_store)
            .execute(
                "SELECT 1 FROM missions m JOIN requirements_revisions r USING(mission_id) "
                "WHERE m.mission_id=? AND m.tenant_id=? AND r.revision=1 AND r.authority_subject=?",
                (scope.id, g.host.tenant_id, g.host.principal.principal_id),
            )
            .fetchone()
        )
        if owned is None:
            raise SessionError("not_found_or_forbidden")
        mission(g, scope.id, None, {})
    elif scope.kind == "run":
        _run(g, None, scope.id, None)
    else:
        raise SessionError("not_found_or_forbidden")
    visible = {member.key[1] for member in g.members.values()}
    if sid is not None:
        visible.add(_store_id(sid))
    g.highwaters = {store: marks for store, marks in g.highwaters.items() if store in visible}
