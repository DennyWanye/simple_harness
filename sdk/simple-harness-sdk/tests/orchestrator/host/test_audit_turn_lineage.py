# SPDX-License-Identifier: Apache-2.0
"""以提交时持久的执行身份核验回合归属。"""

import asyncio
import sqlite3

import pytest
from test_chat import _chat_script

from agent_orchestrator.host import Principal, Session
from agent_orchestrator.host.offline import FixtureWordCounter, ScriptedProvider


def test_turn_bindings_replay_nudge_and_recovery(tmp_path, monkeypatch):
    async def run():
        provider = ScriptedProvider(chat=_chat_script(["收到"]))
        options = dict(
            principal=Principal("u", "User"),
            provider=provider,
            counter=FixtureWordCounter(),
            require_acceptance=False,
        )
        session = await Session.open(tmp_path, **options)
        try:
            chat = session._chat
            original_turn = chat.turn

            async def require_tool(body, **kwargs):
                return await original_turn({**body, "require_tool": True}, **kwargs)

            monkeypatch.setattr(chat, "turn", require_tool)
            # 保留第一笔未结预留，重开后必须找回两个引擎回合各自的调用。
            monkeypatch.setattr(chat, "_settle", lambda *args: None)
            first = await session.send("先查", key="one")
            assert first["nudged"] and first["model_calls"] == 2
            assert await session.send("先查", key="one") == first
            monkeypatch.undo()
            provider.usage_tokens = 23
            second = await session.send("再说", key="two")
            assert second["model_calls"] == 1
            assert not session._store.rows("invocation_baselines")
            bindings = session._store.connection.execute(
                "SELECT session_turn_id,store_id,profile_id,agent_id,engine_input_id,"
                "engine_turn_id,subject_id FROM chat_turn_bindings ORDER BY seq"
            ).fetchall()
            assert [b[0] for b in bindings] == [first["turn_id"]] * 2 + [second["turn_id"]]
            assert len({b[1] for b in bindings}) == len({b[3] for b in bindings}) == 1
            for parent, store, profile, agent, engine_input, turn, _ in bindings:
                assert profile == chat.profile_id
                with sqlite3.connect((tmp_path / store).as_uri() + "?mode=ro", uri=True) as db:
                    [identity] = db.execute(
                        "SELECT b.agent_id,t.input_id,i.run_id=b.run_id FROM base_agent_turns_v1 t "
                        "JOIN base_agent_bindings_v1 b USING(agent_id) JOIN provider_invocations i "
                        "ON i.engine_turn_id=t.turn_id WHERE t.turn_id=?",
                        (turn,),
                    )
                    assert identity == (agent, engine_input, 1)
            subject = bindings[0][-1]
            assert bindings[1][-1] == subject != bindings[2][-1]
            with pytest.raises(sqlite3.IntegrityError):
                with session._store.transaction():
                    session._store.connection.execute("DELETE FROM chat_turn_bindings")
        finally:
            await session.close()
        session = await Session.open(tmp_path, **options)
        try:
            ledger = session._host.orchestrator.commit.ledger
            used = sum(first["usage"][k] for k in ("input_tokens", "output_tokens"))
            assert ledger.known_usage_for(subject) == used > 0
            assert ledger.reservation(subject)["settled_tokens"] == used
            # 两个执行库可以有相同 invocation_id；跨库核对必须选中结算时冻结的那个库。
            from agent_orchestrator.observability.business_replay import verify_execution_ledgers

            store = session._host.store
            assert (
                store.connection.execute(
                    "SELECT count(*) FROM imported_usage WHERE subject_id=? "
                    "AND store_id=? AND invocation_id IS NOT NULL",
                    (subject, bindings[0][1]),
                ).fetchone()[0]
                == 2
            )
            source = tmp_path / bindings[0][1]
            duplicate = tmp_path / "other-profile.db"
            with sqlite3.connect(source) as original, sqlite3.connect(duplicate) as replica:
                original.backup(replica)
            assert verify_execution_ledgers(store, [source, duplicate])["status"] == "CONSISTENT"
            wrong = verify_execution_ledgers(store, [duplicate])
            assert len(wrong["missing"]) == 3 and not wrong["foreign"]

            from agent_orchestrator.governance.budgets import UsageFact

            inv, inp, out = store.connection.execute(
                "SELECT invocation_id,input_tokens,output_tokens FROM imported_usage "
                "WHERE subject_id=? LIMIT 1",
                (subject,),
            ).fetchone()
            copy_fact = UsageFact(
                "chat-provider:other-profile.db:" + inv,
                inp,
                out,
                store_id=duplicate.name,
                invocation_id=inv,
            )
            with store.transaction():
                assert (
                    ledger.import_usage(subject_id="other", mission_id="chat", facts=[copy_fact])
                    == 1
                )
                assert (
                    ledger.import_usage(subject_id="other", mission_id="chat", facts=[copy_fact])
                    == 0
                )
            assert verify_execution_ledgers(store, [source, duplicate])["status"] == "CONSISTENT"
        finally:
            await session.close()

    asyncio.run(run())


def test_delegated_mission_roles_resolve_to_the_actual_execution_store(
    tmp_path, recovery_owner_identity
):
    import asyncio
    import sqlite3
    from contextlib import closing
    from pathlib import Path

    from test_chat import _chat_script
    from test_session import SPEC

    from agent_orchestrator.host import HostSettings, Principal, Session
    from agent_orchestrator.host.offline import FixtureWordCounter, ScriptedProvider

    async def case():
        session = await Session.open(
            tmp_path,
            principal=Principal("u", "User"),
            provider=ScriptedProvider(chat=_chat_script([("delegate_task", SPEC), "Accepted."])),
            counter=FixtureWordCounter(),
            settings=HostSettings(tick_active_seconds=0.01, tick_idle_seconds=0.01),
            require_acceptance=False,
        )
        try:
            receipt = await session.send("Write a report", key="delegate")
            assert receipt["state"] == "committed", receipt
            [tool] = receipt["tool_calls"]
            assert tool.get("mission_id") or session._store.rows("delegations")[0]["mission_id"], (
                tool
            )
            async with asyncio.timeout(80):
                while not session.inbox():
                    await asyncio.sleep(0.05)
            [delegation] = session._store.rows("delegations")
            assert delegation["origin_turn_id"] == receipt["turn_id"]
            rows = session._host.store.connection.execute(
                "SELECT intent_id,subject_id,kind,role,store_id,profile_id,"
                "agent_id,expected_turn_id "
                "FROM dispatch_intents WHERE mission_id=? AND agent_id IS NOT NULL",
                (delegation["mission_id"],),
            ).fetchall()
            assert {"planner", "worker", "critic", "root_reviewer"} <= {r["role"] for r in rows}
            for row in rows:
                assert row["subject_id"] and row["intent_id"]
                assert row["profile_id"] != session._chat.profile_id
                path = Path(row["store_id"])
                assert not path.is_absolute() and (tmp_path / path).is_file()
                with closing(sqlite3.connect(f"file:{tmp_path / path}?mode=ro", uri=True)) as db:
                    match = db.execute(
                        "SELECT b.run_id FROM base_agent_turns_v1 t JOIN base_agent_bindings_v1 b "
                        "USING(agent_id) WHERE t.turn_id=? AND b.agent_id=?",
                        (row["expected_turn_id"], row["agent_id"]),
                    ).fetchall()
                    assert len(match) == 1
            with pytest.raises(sqlite3.IntegrityError, match="immutable"):
                with session._host.store.transaction() as db:
                    db.execute(
                        "INSERT OR REPLACE INTO dispatch_intents SELECT * FROM dispatch_intents "
                        "WHERE intent_id=?",
                        (rows[0]["intent_id"],),
                    )
            # 第二个已受理的任务在派发前取消；任务与回合仍可到达，执行树为空。
            empty_turn = session._commit_input("Cancel before dispatch", "empty")["turn_id"]
            empty = await session._delegations.delegate(empty_turn, "cancel-before-dispatch", SPEC)
            session.cancel_task(empty["delegation_id"])
            empty_row = session._delegations.find(empty["delegation_id"])
            assert (empty_row["origin_turn_id"], empty_row["mission_id"]) == (
                empty_turn,
                empty["mission_id"],
            )
            assert (
                session._host.store.connection.execute(
                    "SELECT agent_id FROM dispatch_intents WHERE mission_id=? "
                    "AND agent_id IS NOT NULL",
                    (empty_row["mission_id"],),
                ).fetchall()
                == []
            )
        finally:
            await session.close()

    asyncio.run(case())


def test_approved_followup_and_consumed_notice_are_immutable_edges(tmp_path):
    import asyncio
    import sqlite3

    import pytest
    from test_action_tools import Photos, fake, invoke
    from test_session_replay import ReplayChat

    async def case():
        connector = Photos(approval=True)
        session = fake(tmp_path, connector)
        try:
            pending = await invoke(session, connector)
            [request] = session._store.rows("authorization_requests")
            for _ in range(2):
                session.respond(pending["request_id"], "approve", request["version"])
            [followup] = session.queued_inputs()
            await session._run_inputs()
            [notice] = session.inbox()
            session._chat = ReplayChat(session)
            result = await session.send("Read the result", key="read")
            assert await session.send("Read the result", key="read") == result
            db = session._store.connection
            assert {
                tuple(row)
                for row in db.execute(
                    "SELECT relation,source_id,target_id FROM session_audit_edges"
                )
            } == {
                ("authorized_by", followup["input_id"], request["request_id"]),
                ("consumes", result["turn_id"], notice["event_id"]),
            }
            for statement in (
                "DELETE FROM session_audit_edges",
                "UPDATE session_audit_edges SET target_id='other'",
            ):
                with pytest.raises(sqlite3.IntegrityError):
                    with session._store.transaction():
                        db.execute(statement)
        finally:
            session._store.connection.close()

    asyncio.run(case())


def test_cross_store_crash_and_model_free_delegation_keep_original_ids(tmp_path):
    import asyncio

    import pytest
    from test_session import SPEC, Crash, make_session

    from agent_orchestrator.host import Session

    host, session = make_session(tmp_path)
    turn = session._commit_input("Write a report", "one")["turn_id"]

    def crash(point):
        if point == "mission_created":
            raise Crash(point)

    session._checkpoint = crash
    with pytest.raises(Crash):
        asyncio.run(session._delegations.delegate(turn, "call", SPEC))
    [call] = session._store.rows("delegation_calls")
    [pending] = session._store.rows("delegations")
    assert call["delegation_id"] == pending["delegation_id"]
    assert pending["dispatch_state"] == "claimed" and pending["mission_id"] is None
    assert pending["origin_session_id"] == session.session_id and pending["origin_turn_id"] == turn
    session._store.connection.close()
    reopened = Session(host, session_id=session.session_id)
    try:
        receipt = asyncio.run(reopened._delegations.delegate(turn, "call", SPEC))
        [bound] = reopened._store.rows("delegations")
        assert bound["mission_id"] == receipt["mission_id"]
        assert bound["delegation_id"] == call["delegation_id"]
        assert len(host.made) == 1
        assert not reopened._store.rows("run_inputs")
        host.finish(bound["mission_id"])
        reopened._inbox.catch_up()
        [notice] = reopened.inbox()
        [completed] = [
            e for e in host.event_rows[bound["mission_id"]] if e["type"] == "MissionCompleted"
        ]
        assert notice["source_event_seq"] == completed["seq"]
    finally:
        reopened._store.connection.close()


def test_child_registration_and_delegation_keep_explicit_parent_call_ids(tmp_path):
    from test_session import SPEC, make_session

    async def case():
        _, parent = make_session(tmp_path)
        turn = parent._commit_input("Delegate", "k")["turn_id"]
        command = parent._model_command_id("create_child", turn, "agent", "create")
        await parent.create_child("topic", command_id=command)
        child = parent.child("topic")
        try:
            [route] = parent._store.rows("command_routes")
            [registration] = parent._store.rows("children")
            assert route["turn_id"] == turn
            assert route["command_id"] == registration["command_id"] == command
            invoked = await parent._delegations.delegate(
                turn, "delegate", {**SPEC, "child_key": "topic"}, attempt_id="agent"
            )
            [routed] = parent._store.rows("delegation_routes")
            assert routed["destination_session_id"] == registration["child_session_id"]
            [call] = child._store.rows("delegation_calls")
            [delegation] = child._store.rows("delegations")
            assert (routed["call_id"], routed["turn_id"]) == (call["call_id"], call["turn_id"])
            assert call["delegation_id"] == invoked["delegation_id"] == delegation["delegation_id"]
            assert (delegation["origin_session_id"], delegation["origin_turn_id"]) == (
                parent.session_id,
                turn,
            )
        finally:
            child._store.connection.close()
            parent._store.connection.close()

    asyncio.run(case())


def test_sdk_role_routing_uses_each_pool_in_a_nested_evidence_root(
    tmp_path, monkeypatch, recovery_owner_identity
):
    from importlib import import_module

    from agent_orchestrator.governance.policies import DeploymentPolicy
    from agent_orchestrator.host.offline import ScriptedProvider
    from agent_orchestrator.runtime.model_router import RoutingRules

    world_module = import_module("agent_orchestrator.testing.product_world")
    defaults = world_module.pool_options

    def routing(*args, **kwargs):
        options = defaults(*args, **kwargs)
        profiles = sorted(options["profiles"])
        options["routing"] = RoutingRules(default=profiles[0], by_role={"planner": profiles[-1]})
        return options

    monkeypatch.setattr(world_module, "pool_options", routing)

    async def run():
        evidence = tmp_path / "evidence"
        async with world_module.product_world(
            evidence,
            ScriptedProvider(),
            data_root=tmp_path,
            deployment_policy=DeploymentPolicy(
                local_code_execution=False, allowed_tools=world_module.DEFAULT_TOOLS
            ),
        ) as world:
            mission = world.create(
                {
                    "goal": "Write report.md",
                    "success_criteria": ["file:report.md"],
                    "idempotency_key": "multi-role",
                }
            )
            result = await world.run_until_settled(mission["mission_id"], timeout=6, rounds=3)
            assert str(result.status) == "COMPLETED", world.loop._rounds.progress_log[-5:]
            rows = world.store.connection.execute(
                "SELECT role,store_id,profile_id,agent_id FROM dispatch_intents WHERE mission_id=?",
                (mission["mission_id"],),
            ).fetchall()
            refs = {row["role"]: row["store_id"] for row in rows if row["agent_id"]}
            assert refs["planner"] != refs["worker"]
            for row in rows:
                if row["agent_id"]:
                    pool = world.loop.assembled.pool(row["profile_id"])
                    assert tmp_path / row["store_id"] == pool.execution_db
                    assert pool.runtime.binding(row["agent_id"]).agent_id == row["agent_id"]

    asyncio.run(run())


@pytest.mark.parametrize("interrupted_call", [1, 2])
def test_presubmit_binding_survives_restart_and_settles_once(
    tmp_path, monkeypatch, interrupted_call
):
    from test_session import Crash

    async def run():
        provider = ScriptedProvider(chat=_chat_script(["ok"]))
        options = dict(
            principal=Principal("u", "User"),
            provider=provider,
            counter=FixtureWordCounter(),
            require_acceptance=False,
        )
        session = await Session.open(tmp_path, **options)

        def require_tool(chat):
            original = chat.turn

            async def turn(body, **kwargs):
                return await original({**body, "require_tool": True}, **kwargs)

            monkeypatch.setattr(chat, "turn", turn)

        try:
            chat = session._chat
            require_tool(chat)
            complete = chat._complete
            calls = 0

            async def interrupt(sid, agent, text, input_id):
                nonlocal calls
                calls += 1
                turn = agent.turn_id_for(input_id)
                [(registered,)] = session._store.connection.execute(
                    "SELECT engine_turn_id FROM chat_turn_bindings WHERE engine_input_id=?",
                    (input_id,),
                )
                assert registered == turn
                if calls == interrupted_call:
                    assert chat._pool().runtime.uow.read_agent_turn(turn) is None
                    raise Crash("before_submit")
                return await complete(sid, agent, text, input_id)

            monkeypatch.setattr(chat, "_complete", interrupt)
            with pytest.raises(Crash):
                await session.send("查一下", key="original")
            [(subject,)] = session._store.connection.execute(
                "SELECT DISTINCT subject_id FROM chat_turn_bindings"
            )
        finally:
            await session.close()
        session = await Session.open(tmp_path, **options)
        try:
            require_tool(session._chat)
            ledger = session._host.orchestrator.commit.ledger
            assert ledger.reservation(subject)["state"] == "RESERVED"
            reply = await session.send("查一下", key="original")
            assert reply["state"] == "committed" and reply["model_calls"] == 2
            assert await session.send("查一下", key="original") == reply
            assert (
                session._store.connection.execute(
                    "SELECT COUNT(*) FROM chat_turn_bindings"
                ).fetchone()[0]
                == 2
            )
            assert (
                ledger.known_usage_for(subject) == ledger.reservation(subject)["settled_tokens"] > 0
            )
        finally:
            await session.close()

    asyncio.run(run())


def test_chat_recovery_reads_the_store_of_the_original_profile(tmp_path, monkeypatch):
    from agent_orchestrator.host import OrchestrationHost

    async def run():
        options = dict(
            principal=Principal("u", "User"),
            provider=ScriptedProvider(chat=_chat_script(["ok"])),
            require_acceptance=False,
        )
        first = await OrchestrationHost.open(tmp_path, counter=FixtureWordCounter(), **options)
        try:
            service = first.chat_service
            monkeypatch.setattr(service, "_settle", lambda *args: None)
            reply = await first.chat({"session_id": "s", "text": "first", "idempotency_key": "k"})
            [(subject, original_store)] = first.store.connection.execute(
                "SELECT subject_id,store_id FROM chat_turn_bindings"
            )
        finally:
            await first.close()
        counter = FixtureWordCounter()
        counter.profile_slug = "other-meter"
        reopened = await OrchestrationHost.open(tmp_path, counter=counter, **options)
        try:
            assert reopened.chat_service._store_id() != original_store
            ledger = reopened.orchestrator.commit.ledger
            expected = reply["usage"]["input_tokens"] + reply["usage"]["output_tokens"]
            assert (
                ledger.known_usage_for(subject)
                == ledger.reservation(subject)["settled_tokens"]
                == expected
                > 0
            )
        finally:
            await reopened.close()

    asyncio.run(run())


def test_ordinary_user_key_cannot_occupy_another_turns_nudge(tmp_path):
    from test_chat import _open

    async def run():
        host = await _open(tmp_path, chat=_chat_script(["ok"]))
        try:
            await host.chat({"session_id": "s", "text": "first", "idempotency_key": "x:nudge"})
            result = await host.chat(
                {"session_id": "s", "text": "second", "idempotency_key": "x", "require_tool": True}
            )
            assert result["model_calls"] == 2 and result["nudged"]
            assert (
                host.store.connection.execute(
                    "SELECT COUNT(DISTINCT engine_turn_id) FROM chat_turn_bindings"
                ).fetchone()[0]
                == 3
            )
        finally:
            await host.close()

    asyncio.run(run())
