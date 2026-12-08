# SPDX-License-Identifier: Apache-2.0
"""导出文件按实际行字节和公开引用核验，截断或重算外层摘要不能掩盖内容损坏。"""

import asyncio
import base64
import hashlib
import json

import pytest

from agent_orchestrator.host import AuditScope, Principal, Session, verify_audit_jsonl
from agent_orchestrator.host.offline import FixtureWordCounter, ScriptedProvider


def line(record):
    return (json.dumps(record, ensure_ascii=False) + "\n").encode()


@pytest.fixture
def export(tmp_path, recovery_owner_identity):
    async def run():
        session = await Session.open(
            tmp_path,
            principal=Principal("u", "User"),
            provider=ScriptedProvider(chat=lambda _: "公开答复"),
            counter=FixtureWordCounter(),
            require_acceptance=False,
        )
        try:
            turn = await session.send("导出这一轮 sk-1234567890", key="jsonl")
            scope = AuditScope("turn", turn["turn_id"])
            for _ in range(2):
                session._store.observe(scope.id, "human_input", {"input": "shared observation"})
            reader = session.audit
            page = reader.page(scope)
            rows = list(reader.jsonl(scope))
            assert {n.node_id for n in page.nodes} == {
                obj["node_id"] for raw in rows if (obj := json.loads(raw))["type"] == "node"
            }
            return rows
        finally:
            await session.close()

    return asyncio.run(run())


def test_export_roundtrip(export):
    trailer = verify_audit_jsonl(iter(export))
    assert trailer["sha256"] == hashlib.sha256(b"".join(export[:-1])).hexdigest()
    assert trailer["node_count"] > 0 and trailer["content_count"] > 0
    usage = [
        ref["id"]
        for raw in export
        if (row := json.loads(raw))["type"] == "node"
        for ref in row["content"]
    ]
    assert len(usage) > len(set(usage)) == trailer["content_count"]
    data = b"".join(
        base64.b64decode(row["data"])
        for raw in export
        if (row := json.loads(raw))["type"] == "chunk"
    )
    assert "公开答复".encode() in data
    assert b"sk-1234567890" not in data
    assert b"sk-1234567890" not in b"".join(export)
    assert trailer["byte_count"] == len(data)


@pytest.mark.parametrize(
    "damage", ["no_trailer", "extra_line", "bytes", "duplicate", "missing", "coverage"]
)
def test_verify_rejects_corruption_even_with_new_line_digest(export, damage):
    rows = export.copy()
    if damage == "no_trailer":
        rows.pop()
    elif damage == "coverage":
        trailer = json.loads(rows[-1])
        trailer["gaps"] = [{"reason": "tampered"}]
        rows[-1] = line(trailer)
    elif damage == "extra_line":
        rows.append(rows[-1])
    else:
        index = next(i for i, raw in enumerate(rows) if json.loads(raw)["type"] == "chunk")
        if damage == "duplicate":
            rows.insert(index, rows[index])
        elif damage == "missing":
            rows.pop(index)
        else:
            obj = json.loads(rows[index])
            data = base64.b64decode(obj["data"])
            obj["data"] = base64.b64encode(bytes([data[0] ^ 1]) + data[1:]).decode()
            rows[index] = line(obj)
        trailer = json.loads(rows[-1])
        trailer["sha256"] = hashlib.sha256(b"".join(rows[:-1])).hexdigest()
        rows[-1] = line(trailer)
    with pytest.raises(ValueError):
        verify_audit_jsonl(rows)


def test_mission_human_redirect_and_cancellation_follow_persisted_ids(
    tmp_path, recovery_owner_identity
):
    from test_chat import _chat_script
    from test_session import SPEC

    from agent_orchestrator.host import HostSettings

    async def run():
        provider = ScriptedProvider(chat=_chat_script([("delegate_task", SPEC), "Accepted."]))
        provider.held.add("worker")
        session = await Session.open(
            tmp_path,
            principal=Principal("owner"),
            provider=provider,
            counter=FixtureWordCounter(),
            settings=HostSettings(tick_active_seconds=0.01, tick_idle_seconds=0.01),
            require_acceptance=False,
        )
        try:
            first = await session.send("Write the report", key="audit-control")
            [delegation] = first["delegations"]
            mid = delegation["mission_id"]
            await asyncio.wait_for(provider.entered.wait(), 45)
            [leaf] = [
                step
                for step in session._host.plan(mid)["steps"]
                if step["form"] == "primitive" and step["status"] == "ACTIVE"
            ]
            changed = session._host.takeover(
                leaf["task_id"],
                "retry_with_note",
                basis="report scope changed",
                note="Use the revised weather table",
                command_id="redirect-1",
            )
            session.cancel_task(mid)
            scope = AuditScope("mission", mid)
            reader = session.audit
            nodes = reader.page(scope, limit=2000).nodes
            [override] = [n for n in nodes if n.kind == "human_override"]
            assert override.ids["override_id"] == changed["override_id"]
            assert override.ids["command_id"] == "redirect-1"
            assert override.ids["task_id"] == leaf["task_id"]
            assert override.facts["action"] == "takeover_retry_with_note"
            controls = {n.state: n for n in nodes if n.kind == "human_control"}
            assert {"HumanOverride", "HumanCommentAdded", "MissionCancelled"} <= controls.keys()
            for kind in ("HumanOverride", "HumanCommentAdded"):
                event = controls[kind]
                assert event.facts["actor_id"] == "owner"
                assert ("override", override.node_id) in event.links
                assert b"revised weather table" in reader.content(scope, event.content[0].id)
            assert controls["MissionCancelled"].ids["mission_id"] == mid
            assert verify_audit_jsonl(reader.jsonl(scope))["node_count"] == len(nodes)
        finally:
            provider.release.set()
            await session.close()

    asyncio.run(run())
