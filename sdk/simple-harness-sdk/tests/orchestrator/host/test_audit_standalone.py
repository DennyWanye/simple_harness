# SPDX-License-Identifier: Apache-2.0
"""独立任务和原生 SDK Run 从当前 Host 读取，覆盖实际角色出站及身份隔离。"""

import asyncio
import hashlib
import json

import pytest
from test_audit_reader import _db_hashes
from test_chat import _chat_script
from test_session import SPEC

from agent_orchestrator.host import AuditScope, HostSettings, OrchestrationHost, Principal
from agent_orchestrator.host.audit import verify_audit_jsonl
from agent_orchestrator.host.offline import FixtureWordCounter, ScriptedProvider
from agent_orchestrator.host.session_ledger import SessionError
from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork


def _host(root, *, principal="owner", tenant="local-host", provider=None):
    return OrchestrationHost(
        root,
        principal=Principal(principal),
        tenant_id=tenant,
        provider=provider or ScriptedProvider(),
        counter=FixtureWordCounter(),
        settings=HostSettings(tick_active_seconds=0.05, tick_idle_seconds=0.05),
        require_acceptance=False,
    )


def _paged_nodes(reader, scope, limit):
    page = reader.page(scope, limit=limit)
    assert page.manifest.session_id is None
    assert page.next_cursor is not None
    nodes = list(page.nodes)
    while page.next_cursor is not None:
        page = reader.page(scope, limit=limit, cursor=page.next_cursor)
        nodes.extend(page.nodes)
    assert len({n.node_id for n in nodes}) == len(nodes)
    trailer = verify_audit_jsonl(reader.jsonl(scope))
    assert trailer["node_count"] == len(nodes)
    assert trailer["coverage"] == page.manifest.coverage
    return nodes


def _create_mission(host):
    return host.create_mission(
        {
            "goal": "Write a report",
            "success_criteria": ["file:report.md"],
            "idempotency_key": "report",
        }
    )["mission_id"]


def _create_run(native, run_id, *, user_id="owner"):
    native.create_with_start_snapshot(
        execution_session_id=f"sdk-execution-session-{user_id}",
        run_id=run_id,
        request_id="start",
        user_id=user_id,
        profile_key="agent.general",
        driver_kind="react",
        snapshot={"schema_version": 1, "tenant_id": "local-host", "principal_id": "owner"},
        event_id=f"created-{run_id}",
        now=1,
    )
    native.tool_observer(run_id, "sdk-call", None)("full_result", {"station": "west"}, "complete")
    return AuditScope("run", run_id)


def test_completed_host_mission_exports_every_role_and_the_pinned_artifacts(
    tmp_path, recovery_owner_identity
):
    async def case():
        provider = ScriptedProvider()
        async with _host(tmp_path, provider=provider) as host:
            mission_id = _create_mission(host)
            final = await host.run_until_settled(mission_id, timeout=80)
            assert str(final["snapshot"]["mission"]["status"]) == "COMPLETED"
            expected_artifacts = {a["id"] for a in final["snapshot"]["artifacts"]}
            calls = len(provider.asked)
            before = _db_hashes(tmp_path)
            reader = host.audit()
            scope = AuditScope("mission", mission_id)
            nodes = _paged_nodes(reader, scope, 17)
            assert reader.page(scope).manifest.coverage == "complete"
            assert {"mission", "task", "attempt", "dispatch_intent", "tool_observation"} <= {
                n.kind for n in nodes
            }
            intents = {
                n.ids["intent_id"]: n.facts["role"] for n in nodes if n.kind == "dispatch_intent"
            }
            assert {"planner", "worker", "critic", "root_reviewer"} <= set(intents.values())
            for kind in ("invocation", "physical_attempt"):
                called = [n for n in nodes if n.kind == kind]
                assert len(called) == calls
                assert {n.ids["intent_id"] for n in called} == set(intents)
            artifacts = [n for n in nodes if n.kind == "artifact"]
            assert (
                expected_artifacts
                and {n.ids["artifact_id"] for n in artifacts} == expected_artifacts
            )
            for node in artifacts:
                [ref] = node.content
                body = reader.content(scope, ref.id)
                assert body and hashlib.sha256(body).hexdigest() == node.facts["content_hash"]
            assert _db_hashes(tmp_path) == before

    asyncio.run(case())


def test_independent_sdk_run_reads_its_direct_tool_result_without_writes(
    tmp_path, recovery_owner_identity
):
    async def case():
        async with _host(tmp_path) as host:
            native = host.native_pool(None).runtime.uow
            scope = _create_run(native, "owned-run")
            foreign = _create_run(native, "foreign-run", user_id="another-execution-user")
            # 同一数据根下的通用执行库有真的 Run，但没有部署 profile 的租户激活回执。
            with Database.open(tmp_path / "execution.db") as db:
                unowned = _create_run(SqliteExecutionUnitOfWork(db), "unowned-run")
            before = _db_hashes(tmp_path)
            reader = host.audit()
            for denied in (foreign, unowned):
                with pytest.raises(SessionError, match="not_found_or_forbidden"):
                    reader.page(denied)
            nodes = _paged_nodes(reader, scope, 1)
            [root] = [n for n in nodes if n.kind == "run"]
            [tool] = [n for n in nodes if n.kind == "tool_observation"]
            assert root.parent_node_id is None and root.ids["run_id"] == scope.id
            assert tool.parent_node_id == root.node_id and tool.ids["call_id"] == "sdk-call"
            [ref] = tool.content
            assert json.loads(reader.content(scope, ref.id)) == {"station": "west"}
            assert _db_hashes(tmp_path) == before

    asyncio.run(case())


def test_host_scope_authorizes_creator_and_execution_owner_in_its_own_root(
    tmp_path, recovery_owner_identity
):
    async def case():
        root = tmp_path / "owner-root"
        async with _host(root) as host:
            mid = _create_mission(host)
            host.cancel(mid)
            mission = AuditScope("mission", mid)
            run = _create_run(host.native_pool(None).runtime.uow, "owned-run")
            reader = host.audit()
            assert reader.page(mission).nodes
            page = reader.page(run)
            ref = next(ref.id for node in page.nodes for ref in node.content)
            for scope in (AuditScope("mission", "missing"), AuditScope("run", "missing")):
                with pytest.raises(SessionError, match="not_found_or_forbidden"):
                    reader.page(scope)
        for path, principal, tenant in (
            (root, "foreign", "local-host"),
            (root, "owner", "foreign-tenant"),
            (tmp_path / "other-root", "owner", "local-host"),
        ):
            async with _host(path, principal=principal, tenant=tenant) as host:
                reader = host.audit()
                for scope in (mission, run):
                    with pytest.raises(SessionError, match="not_found_or_forbidden"):
                        reader.page(scope)
                with pytest.raises(SessionError):
                    reader.content(run, ref)

    asyncio.run(case())


def test_mission_creator_is_checked_even_in_a_live_tenant_root(
    tmp_path, monkeypatch, recovery_owner_identity
):
    async def case():
        async with _host(tmp_path) as host:
            mid = _create_mission(host)
            host.cancel(mid)
            # 同根同租户保留原来的部署装配；第一次创建 reader 时绑定当前登录主体。
            monkeypatch.setattr(host, "principal", Principal("another-user"))
            assert host.events(mid)["events"]
            with pytest.raises(SessionError, match="not_found_or_forbidden"):
                host.audit().page(AuditScope("mission", mid))

    asyncio.run(case())


def test_host_can_audit_its_delegated_mission_while_turn_requires_session(
    tmp_path, recovery_owner_identity
):
    async def case():
        chat = _chat_script([("delegate_task", SPEC), "Accepted."])
        async with _host(tmp_path, provider=ScriptedProvider(chat=chat)) as host:
            session = await host.open_session("conversation")
            sent = await session.send("Write a report", key="delegate")
            [delegation] = sent["delegations"]
            scope = AuditScope("mission", delegation["mission_id"])
            assert host.events(scope.id)["events"]
            assert session.audit.page(scope).manifest.session_id == session.session_id
            reader = host.audit()
            page = reader.page(scope)
            assert page.manifest.session_id is None
            assert any(n.kind == "mission" and n.ids["mission_id"] == scope.id for n in page.nodes)
            turn = AuditScope("turn", sent["turn_id"])
            run = next(
                n
                for n in session.audit.page(turn, limit=2000).nodes
                if n.kind == "run" and not n.ids.get("mission_id")
            )
            for only_session in (turn, AuditScope("run", run.ids["run_id"])):
                with pytest.raises(SessionError, match="not_found_or_forbidden"):
                    reader.page(only_session)

    asyncio.run(case())
