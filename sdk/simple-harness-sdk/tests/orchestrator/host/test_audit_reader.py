# SPDX-License-Identifier: Apache-2.0
"""冻结成员、历史只读与身份隔离都从公开 reader 入口验证。"""

import asyncio
import hashlib

import pytest
from test_chat import _chat_script

from agent_orchestrator.host import AuditScope, OrchestrationHost, Principal
from agent_orchestrator.host.offline import FixtureWordCounter, ScriptedProvider
from agent_orchestrator.host.session_ledger import SessionError


def _host(root, principal="u"):
    return OrchestrationHost.open(
        root,
        principal=Principal(principal),
        provider=ScriptedProvider(chat=_chat_script(["public reply"])),
        counter=FixtureWordCounter(),
        require_acceptance=False,
    )


def _pages(reader, scope, page):
    nodes = list(page.nodes)
    while page.next_cursor is not None:
        page = reader.page(scope, limit=1, cursor=page.next_cursor)
        nodes.extend(page.nodes)
    return nodes


def _db_hashes(root):
    return {
        path.relative_to(root): hashlib.sha256(path.read_bytes()).digest()
        for path in root.rglob("*")
        if path.is_file() and path.name.endswith((".sqlite3", ".sqlite", ".db", "-wal"))
    }


def test_historical_paging_releases_transactions_and_writes_nothing(tmp_path, monkeypatch):
    async def case():
        host = await _host(tmp_path)
        try:
            session = await host.open_session()
            first = await session.send("alpha contents", key="one")
            second = await session.send("beta contents", key="two")
            scope = AuditScope("turn", first["turn_id"])
            assert type(session.audit) is type(host.audit(session_id="default"))
            await session.close()

            def unexpected(*args, **kwargs):
                pytest.fail("historical read started recovery")

            monkeypatch.setattr(host, "open_session", unexpected)
            before = _db_hashes(tmp_path)
            reader = host.audit(session_id="default")
            reference = reader.page(scope, limit=500)
            small = _pages(reader, scope, reader.page(scope, limit=1))
            assert len(small) > 2
            assert [n.node_id for n in small] == [n.node_id for n in reference.nodes]
            assert len({n.node_id for n in small}) == len(small)
            [run] = [n for n in small if n.kind == "run"]
            run_nodes = reader.page(AuditScope("run", run.ids["run_id"]), limit=500).nodes
            assert {n.ids["engine_turn_id"] for n in run_nodes if n.kind == "engine_turn"} == {
                first["engine_turn_id"],
                second["engine_turn_id"],
            }
            assert sum(n.kind == "physical_attempt" for n in run_nodes) == 2
            assert len(reference.manifest.source_highwaters) >= 3
            contents = {
                c.id: reader.content(scope, c.id)
                for n in small
                for c in n.content
                if c.confirmed_bytes
            }
            alpha = next(ref for ref, body in contents.items() if b"alpha contents" in body)
            assert not any(b"beta contents" in body for body in contents.values())
            # 原消息即使作为第二轮模型上下文合法复用，第一轮的引用也不能跨 scope 使用。
            for foreign_scope, ref in [
                (AuditScope("turn", second["turn_id"]), alpha),
                (scope, "private_continuation:guessed"),
            ]:
                with pytest.raises(SessionError):
                    reader.content(foreign_scope, ref)
            assert list(reader.jsonl(scope))
            assert before == _db_hashes(tmp_path)
            assert not host._sessions
        finally:
            await host.close()

    asyncio.run(case())


def test_frozen_members_read_current_state_and_missing_binding(tmp_path):
    async def case():
        host = await _host(tmp_path)
        try:
            session = await host.open_session()
            receipt = await session.send("alpha contents", key="one")
            scope = AuditScope("turn", receipt["turn_id"])
            store = session._store
            # 两笔不同的稳定 slot 允许修改首屏以外的那笔当前状态。
            for slot in range(2):
                with store.transaction():
                    row = {
                        "delegation_id": f"pending-{slot}",
                        "session_id": "default",
                        "origin_session_id": "default",
                        "origin_turn_id": scope.id,
                        "turn_id": scope.id,
                        "principal_id": "u",
                        "slot": slot,
                        "mission_id": None,
                    }
                    store.put("delegations", str(slot), row)
                    store.put(
                        "delegation_calls",
                        str(slot),
                        {
                            "turn_id": scope.id,
                            "attempt_id": "call-attempt",
                            "call_id": f"call-{slot}",
                            "slot": slot,
                            "delegation_id": row["delegation_id"],
                        },
                    )
            reader = session.audit
            all_nodes = reader.page(scope, limit=500)
            first = reader.page(scope, limit=1)
            changed = next(
                n
                for n in all_nodes.nodes
                if n.kind == "delegation" and n.node_id != first.nodes[0].node_id
            )
            slot = changed.ids["delegation_id"].split("-")[-1]
            with store.transaction():
                row = store.get("delegations", slot)
                row["mission_id"] = "missing-mission"
                store.put("delegations", slot, row)
                store.observe(scope.id, "human_input", {"input": "late member"})
            after = _pages(reader, scope, first)
            assert {n.node_id for n in after} == {n.node_id for n in all_nodes.nodes}
            assert next(n for n in after if n.node_id == changed.node_id).state != changed.state
            fresh = reader.page(scope, limit=500)
            assert len(fresh.nodes) == len(all_nodes.nodes) + 1
            assert fresh.manifest.coverage == "incomplete"
            assert fresh.manifest.gaps
            # 游标持有期间 writer 能完成 checkpoint，reader 没有钉住 WAL。
            assert store.connection.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0] == 0
        finally:
            await host.close()

    asyncio.run(case())


def test_owner_change_root_change_and_foreign_principal(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_orchestrator.host import _audit_reader

    async def case():
        root = tmp_path / "original"
        host = await _host(root)
        try:
            session = await host.open_session()
            receipt = await session.send("identical", key="one")
            scope = AuditScope("turn", receipt["turn_id"])
            reader = session.audit
            cursor = reader.page(scope, limit=1).next_cursor
            assert cursor
            after_expiry = _audit_reader.time.monotonic() + 301
            with monkeypatch.context() as patch:
                patch.setattr(
                    _audit_reader, "time", SimpleNamespace(monotonic=lambda: after_expiry)
                )
                with pytest.raises(SessionError, match="audit_cursor_expired"):
                    reader.page(scope, cursor=cursor)
            cursor = reader.page(scope, limit=1).next_cursor
            ref = next(
                c.id for n in reader.page(scope).nodes for c in n.content if c.confirmed_bytes
            )
        finally:
            await host.close()
        reopened = await _host(root)
        try:
            with pytest.raises(SessionError, match="audit_cursor_expired"):
                reopened.audit(session_id="default").page(scope, cursor=cursor)
        finally:
            await reopened.close()
        other = await _host(tmp_path / "other")
        try:
            session = await other.open_session()
            await session.send("identical", key="one")
            with pytest.raises(SessionError):
                session.audit.content(scope, ref)
        finally:
            await other.close()
        foreign = await _host(root, principal="foreign")
        try:
            with pytest.raises(SessionError):
                foreign.audit(session_id="default").page(scope)
        finally:
            await foreign.close()

    asyncio.run(case())


def test_damaged_blob_is_never_returned(tmp_path):
    async def case():
        host = await _host(tmp_path)
        try:
            session = await host.open_session()
            receipt = await session.send("check durable content", key="one")
            scope = AuditScope("turn", receipt["turn_id"])
            session._store.observe(scope.id, "human_input", {"input": "blob-check" * 9000})
            reader = session.audit
            ref = next(
                c
                for n in reader.page(scope, limit=500).nodes
                for c in n.content
                if c.confirmed_bytes > 65536 and b"blob-check" in reader.content(scope, c.id)
            )
            blob = next(
                path
                for path in (tmp_path / "content").rglob("*")
                if path.is_file() and b"blob-check" in path.read_bytes()
            )
            blob.write_bytes(b"!" * blob.stat().st_size)
            with pytest.raises(SessionError):
                reader.content(scope, ref.id)
            broken = reader.page(scope, limit=500)
            assert broken.manifest.coverage == "incomplete" and broken.manifest.gaps
        finally:
            await host.close()

    asyncio.run(case())


def test_standalone_chat_and_run_require_original_principal(tmp_path, recovery_owner_identity):
    from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork

    async def case():
        host = await _host(tmp_path)
        try:
            sent = await host.chat(
                {"session_id": "solo", "text": "独立输入", "idempotency_key": "a"}
            )
            scope = AuditScope("turn", sent["turn_id"])
            reader = host.audit(session_id="solo")
            nodes = reader.page(scope).nodes
            assert sum(n.kind == "physical_attempt" for n in nodes) == 1
            [chat_run] = [n for n in nodes if n.kind == "run"]
            run_scope = AuditScope("run", chat_run.ids["run_id"])
            assert sum(n.kind == "physical_attempt" for n in reader.page(run_scope).nodes) == 1
            await host.open_session("kernel")
            same_name = await host.open_session("solo")
            native_turn = await same_name.send("Session input", key="same-name")
            assert any(n.kind == "physical_attempt" for n in reader.page(scope).nodes)
            native_scope = AuditScope("turn", native_turn["turn_id"])
            [native_node] = [n for n in reader.page(native_scope).nodes if n.kind == "turn"]
            [native_ref] = [ref for ref in native_node.content if ref.channel == "user_input"]
            assert reader.content(native_scope, native_ref.id) == b"Session input"
            await host.chat(
                {"session_id": "solo", "text": "ambiguous", "idempotency_key": native_scope.id}
            )
            # 直接再次使用已经读过的引用，不能靠刷新首页使旧引用失效。
            with pytest.raises(SessionError):
                reader.content(native_scope, native_ref.id)
            with pytest.raises(SessionError):
                reader.page(native_scope)
            pool = host.native_pool(None)
            native = pool.runtime.uow
            args = dict(
                execution_session_id="kernel",
                run_id="independent",
                request_id="first",
                user_id="u",
                profile_key="agent.general",
                driver_kind="react",
                snapshot={"schema_version": 1},
                event_id="created",
                now=1,
            )
            native.create_with_start_snapshot(**args)
            independent = AuditScope("run", "independent")
            assert host.audit(session_id="kernel").page(independent).nodes[0].kind == "run"
            with Database.open(tmp_path / "execution.db") as db:
                # 裸库里自报的租户，甚至同名 SDK Session，均不能证明这个 Run 的归属。
                SqliteExecutionUnitOfWork(db).create_with_start_snapshot(
                    **{**args, "run_id": "forged", "snapshot": {"tenant_id": host.tenant_id}}
                )
            with pytest.raises(SessionError):
                host.audit(session_id="kernel").page(AuditScope("run", "forged"))
            with pytest.raises(SessionError):
                reader.page(independent)
        finally:
            await host.close()
        foreign = await _host(tmp_path, principal="foreign")
        try:
            for sid, target in [("solo", scope), ("solo", run_scope), ("kernel", independent)]:
                with pytest.raises(SessionError):
                    foreign.audit(session_id=sid).page(target)
        finally:
            await foreign.close()

    asyncio.run(case())


def test_confirmed_reasoning_slices_survive_successful_seal(
    tmp_path, monkeypatch, recovery_owner_identity
):
    import httpx
    import test_audit_session_end_to_end as http_fixture

    from simple_harness.execution.sqlite import SqliteExecutionUnitOfWork

    thought = "思" * 24000
    body = "answer"
    captured = {}
    cursors = []

    def reply(request, ordinal, interrupted):
        piece = {
            "model": request["model"],
            "choices": [
                {
                    "index": 0,
                    "delta": {"role": "assistant", "content": body, "reasoning_content": thought},
                    "finish_reason": "stop",
                }
            ],
        }
        return 200, http_fixture._event(piece) + b"data: [DONE]\n\n"

    monkeypatch.setattr(http_fixture, "_model_reply", reply)
    http_fixture.Endpoints(monkeypatch)
    seal = SqliteExecutionUnitOfWork.finish_provider_attempt

    async def case():
        async with httpx.AsyncClient(trust_env=False) as client:
            session = await http_fixture._open(tmp_path, client)
            try:
                reader = session.audit

                def inspect(uow, attempt_id, **kwargs):
                    turn = session._store.get("turns", "seal")
                    scope = AuditScope("turn", turn["turn_id"])
                    page = reader.page(scope, limit=1)
                    assert page.next_cursor
                    cursors.append((scope, page))
                    for node in reader.page(scope, limit=500).nodes:
                        if node.kind == "stream_part" and node.facts["channel"] in (
                            "body",
                            "reasoning",
                        ):
                            ref = node.content[0]
                            captured[node.node_id] = (ref, reader.content(scope, ref.id))
                    assert len(captured) >= 4
                    return seal(uow, attempt_id, **kwargs)

                monkeypatch.setattr(SqliteExecutionUnitOfWork, "finish_provider_attempt", inspect)
                receipt = await session.send("Reply to this message", key="seal")
                assert receipt["state"] == "committed"
                scope, first = cursors[0]
                assert not any(n.kind == "stream_part" for n in reader.page(scope).nodes)
                frozen = {n.node_id: n for n in _pages(reader, scope, first)}
                for ident, (ref, original) in captured.items():
                    assert frozen[ident].content == (ref,)
                    assert reader.content(scope, ref.id, offset=1, size=65536) == original[1:]
                    assert reader.content(scope, ref.id, offset=ref.confirmed_bytes) == b""
                assert sum(
                    len(v) for ref, v in captured.values() if ref.channel == "reasoning"
                ) == len(thought.encode())
            finally:
                await session.close()

    asyncio.run(case())


def test_only_target_child_and_owned_mission_are_reachable(tmp_path, recovery_owner_identity):
    from test_host_sessions import running_host
    from test_session import SPEC

    async def case():
        host = await running_host(
            tmp_path,
            [
                ("child_send", {"child_key": "target", "text": "new directive"}),
                ("delegate_task", {**SPEC, "child_key": "target"}),
                "done",
            ],
        )
        try:
            session = await host.open_session("main")
            await session.create_child("target", command_id="target")
            other = await session.create_child("unrelated", command_id="unrelated")
            receipt = await session.send("use target child", key="one")
            scope = AuditScope("turn", receipt["turn_id"])
            page = session.audit.page(scope, limit=500)
            child = session.child("target")
            assert any(
                n.kind == "child_session" and n.ids["child_session_id"] == child.session_id
                for n in page.nodes
            )
            assert any(
                n.kind == "turn" and n.ids["session_id"] == child.session_id for n in page.nodes
            )
            assert not any(
                other["child_session_id"] in store for store in page.manifest.source_highwaters
            )
            [mid] = [n.ids["mission_id"] for n in page.nodes if n.kind == "mission"]
            owned = AuditScope("mission", mid)
            assert any(n.kind == "mission" for n in session.audit.page(owned).nodes)
            with pytest.raises(SessionError):
                session.child("unrelated").audit.page(owned)
        finally:
            await host.close()

    asyncio.run(case())


@pytest.mark.parametrize("nested_evidence", [False, True])
def test_completed_mission_roles_and_pinned_artifact_bytes(
    tmp_path, recovery_owner_identity, monkeypatch, nested_evidence
):
    from test_session import SPEC

    from agent_orchestrator.host import HostSettings, Session

    if nested_evidence:
        from agent_orchestrator.host import host as host_module

        config = host_module.OrchestratorConfig

        def nested(**options):
            return config(**{**options, "evidence_root": tmp_path / "nested"})

        monkeypatch.setattr(host_module, "OrchestratorConfig", nested)

    async def case():
        session = await Session.open(
            tmp_path,
            principal=Principal("u"),
            provider=ScriptedProvider(chat=_chat_script([("delegate_task", SPEC), "Accepted."])),
            settings=HostSettings(tick_active_seconds=0.01, tick_idle_seconds=0.01),
            counter=FixtureWordCounter(),
            require_acceptance=False,
        )
        try:
            turn = await session.send("Write a report", key="audit-report")
            assert turn["state"] == "committed"
            async with asyncio.timeout(80):
                while not session.inbox():
                    await asyncio.sleep(0.05)
            [notice] = session.inbox()
            assert notice["status"] == "COMPLETED"
            scope = AuditScope("mission", notice["mission_id"])
            page = session.audit.page(scope, limit=2000)
            assert page.next_cursor is None and page.manifest.coverage == "complete", (
                page.manifest.gaps
            )
            assert {
                "mission",
                "task",
                "attempt",
                "dispatch_intent",
                "artifact",
                "engine_turn",
                "invocation",
                "physical_attempt",
                "token_grant",
            } <= {n.kind for n in page.nodes}
            intents = [n for n in page.nodes if n.kind == "dispatch_intent"]
            assert {"worker", "critic", "planner", "root_reviewer"} <= {
                n.facts["role"] for n in intents
            }
            roles = {n.node_id: n for n in intents}
            engine_intents = {n.parent_node_id for n in page.nodes if n.kind == "engine_turn"}
            assert roles.keys() <= engine_intents
            for artifact in (n for n in page.nodes if n.kind == "artifact"):
                [ref] = artifact.content
                data = session.audit.content(scope, ref.id)
                assert hashlib.sha256(data).hexdigest() == artifact.facts["content_hash"]
                assert artifact.ids["task_id"] and artifact.ids["attempt_id"]
            # 消费生成的新回合只引用这条结果以及来源任务事件。
            after = await session.send("Summarize that result", key="consume")
            nodes = session.audit.page(AuditScope("turn", after["turn_id"]), limit=1000).nodes
            assert {"consumes", "inbox", "mission_event"} <= {n.kind for n in nodes}
            assert not any(n.kind == "artifact" for n in nodes)
        finally:
            await session.close()

    asyncio.run(case())


def test_chunked_tool_content_reuses_scope_and_projection(
    tmp_path, monkeypatch, recovery_owner_identity, record_property
):
    import json
    from collections import Counter

    from agent_orchestrator.host import DomainTool, HostSettings, _audit_reader

    # 真实工具会先提交 full_result；超过 1 MiB 时给模型的错误另有公开投影。
    report = "readable report. " * 65537
    tool = DomainTool(
        "large_report",
        {
            "type": "object",
            "description": "Read a report",
            "properties": {},
            "additionalProperties": False,
        },
        lambda args, ctx: {"report": report},
    )

    async def case():
        host = await OrchestrationHost.open(
            tmp_path,
            principal=Principal("u"),
            provider=ScriptedProvider(chat=_chat_script([("large_report", {}), "Done."])),
            counter=FixtureWordCounter(),
            settings=HostSettings(tool_search=False),
            tools=[tool],
            require_acceptance=False,
        )
        try:
            session = await host.open_session()
            receipt = await session.send("Read the report", key="large")
            assert receipt["state"] == "committed"
            scope = AuditScope("turn", receipt["turn_id"])
            builds = 0
            projects = Counter()
            renders = Counter()
            build_graph = _audit_reader.build_graph
            project = _audit_reader.Graph.project
            render = _audit_reader.Reader._render

            def count_build(graph):
                nonlocal builds
                builds += 1
                return build_graph(graph)

            def count_project(graph, member):
                projects[member.key[-1]] += 1
                return project(graph, member)

            def count_render(reader, graph, snap, member):
                renders[member.key[-1]] += 1
                return render(reader, graph, snap, member)

            monkeypatch.setattr(_audit_reader, "build_graph", count_build)
            monkeypatch.setattr(_audit_reader.Graph, "project", count_project)
            monkeypatch.setattr(_audit_reader.Reader, "_render", count_render)
            page = session.audit.page(scope, limit=500)
            [(target, ref)] = [
                (node, item)
                for node in page.nodes
                for item in node.content
                if item.channel == "full_result" and item.confirmed_bytes > 1024 * 1024
            ]
            result = bytearray()
            chunk_size = 64 * 1024
            for offset in range(0, ref.confirmed_bytes, chunk_size):
                chunk = host.audit(session_id=session.session_id).content(
                    scope, ref.id, offset=offset, size=chunk_size
                )
                assert len(chunk) == min(chunk_size, ref.confirmed_bytes - offset)
                result.extend(chunk)
            assert json.loads(result)["report"] == report
            assert hashlib.sha256(result).hexdigest() == ref.sha256
            actual = (builds, projects[target.node_id], renders[target.node_id])
            for name, value in zip(
                ("graph_builds", "target_projects", "target_renders"), actual, strict=True
            ):
                record_property(name, value)
            record_property("confirmed_bytes", len(result))
            assert actual[0] == 1 and max(actual[1:]) <= 1, actual
        finally:
            await host.close()

    asyncio.run(case())


def test_audit_reader_identity_is_shared_by_session_and_host(tmp_path):
    async def case():
        host = await _host(tmp_path)
        try:
            session = await host.open_session()
            assert session.audit is host.audit(session_id=session.session_id)
            assert session.audit is not host.audit(session_id="other-session")
        finally:
            await host.close()

    asyncio.run(case())


def test_oversized_content_reads_in_chunks_without_retaining_body(tmp_path, monkeypatch):
    from agent_orchestrator.host import _audit_reader

    async def case():
        host = await _host(tmp_path)
        try:
            session = await host.open_session()
            text = "审计正文" * 20
            turn = await session.send(text, key="oversized")
            scope = AuditScope("turn", turn["turn_id"])
            ref = next(
                ref
                for node in session.audit.page(scope).nodes
                for ref in node.content
                if ref.channel == "user_input"
            )
            # 用空缓存开始，单独计量目标正文，排除同一页其他节点的缓存。
            reader = _audit_reader.Reader(host, session.session_id)
            monkeypatch.setattr(_audit_reader, "_MAX_BODY_BYTES", ref.confirmed_bytes - 1)
            chunks = []
            for offset in range(0, ref.confirmed_bytes, 31):
                chunks.append(reader.content(scope, ref.id, offset=offset, size=31))
                assert reader._body_bytes == 0
            assert b"".join(chunks) == text.encode()
        finally:
            await host.close()

    asyncio.run(case())


def test_member_budget_evicts_oldest_cursor_across_scopes(tmp_path, monkeypatch):
    from agent_orchestrator.host import _audit_reader

    async def case():
        host = await _host(tmp_path)
        try:
            session = await host.open_session()
            first = await session.send("alpha", key="first")
            second = await session.send("beta", key="second")
            reader = session.audit
            left = AuditScope("turn", first["turn_id"])
            right = AuditScope("turn", second["turn_id"])
            sizes = [len(reader.page(scope, limit=500).nodes) for scope in (left, right)]
            assert min(sizes) > 2
            monkeypatch.setattr(_audit_reader, "_MAX_MEMBERS", max(sizes), raising=False)
            old = reader.page(left, limit=1).next_cursor
            assert old and reader.page(left, cursor=old, limit=1).nodes
            new = reader.page(right, limit=1).next_cursor
            assert new and reader.page(right, cursor=new, limit=1).nodes
            with pytest.raises(SessionError, match="audit_cursor_expired"):
                reader.page(left, cursor=old, limit=1)
        finally:
            await host.close()

    asyncio.run(case())


@pytest.mark.parametrize("source", ["environment", "deployment"])
def test_cached_content_honors_new_redaction_context(tmp_path, monkeypatch, source):
    from contextlib import nullcontext

    from simple_harness.providers.redaction import SecretRedactor

    async def case():
        host = await _host(tmp_path)
        marker = "temporary-credential-example"
        try:
            session = await host.open_session()
            turn = await session.send(marker, key="rotate")
            scope = AuditScope("turn", turn["turn_id"])
            reader = session.audit
            ref = next(
                ref
                for node in reader.page(scope).nodes
                for ref in node.content
                if ref.channel == "user_input"
            )
            assert marker.encode() in reader.content(scope, ref.id)
            if source == "environment":
                monkeypatch.setenv("SH_APIKEY", marker)
                context = nullcontext()
            else:
                context = SecretRedactor.from_secrets(extra=[marker]).deployment_scope()
            with context, pytest.raises(SessionError, match="audit_content_unavailable"):
                reader.content(scope, ref.id)
        finally:
            await host.close()

    asyncio.run(case())
