# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""A second turn can be claimed while its long-lived Run still says WAITING."""

import asyncio
import sqlite3
from contextlib import closing
from dataclasses import replace

from provider_fixture import MODEL, ScriptedProvider

from simple_harness.agents import AgentConfig, AgentTurnState, build_agent_runtime
from simple_harness.agents.ports import AgentRuntimePorts, AllowAllAuthorization
from simple_harness.execution.uow import RunState


def test_waiting_agent_reclaims_crashed_input_when_old_lease_expires(tmp_path, monkeypatch):
    async def case():
        now = 10.0
        ports = AgentRuntimePorts(
            provider=ScriptedProvider(["first"]),
            authorization=AllowAllAuthorization(),
            model=MODEL,
            database_path=str(tmp_path / "original.db"),
            lease_ttl_seconds=5,
            clock=lambda: now,
        )
        backup = tmp_path / "restarted.db"
        async with build_agent_runtime(ports) as first:
            agent = await first.create(
                AgentConfig(name="a", instructions="Answer.", model_profile_ref="default"),
                creation_key="claimed",
            )
            initial = await agent.submit("first", input_id="one")
            await asyncio.wait_for(agent.wait_turn(initial.turn_id, timeout=2), 3)
            await first.kernel._live.wait(agent.run_id)
            assert first.uow.read_run(agent.run_id).state is RunState.WAITING
            entered = asyncio.Event()

            async def paused(_run_id):
                entered.set()
                await asyncio.Event().wait()

            monkeypatch.setattr(first.kernel._ports.context, "prepare", paused)
            second = await agent.submit("second", input_id="two")
            await asyncio.wait_for(entered.wait(), 3)
            turn = first.uow.read_agent_turn(second.turn_id)
            assert first.uow.read_continuation(turn.continuation_id).state.value == "claimed"
            assert first.uow.read_run(agent.run_id).state is RunState.WAITING
            with closing(sqlite3.connect(backup)) as copy:
                first.uow.database.connection.backup(copy)

        provider = ScriptedProvider(["second"])
        async with build_agent_runtime(
            replace(ports, provider=provider, database_path=str(backup))
        ) as restarted:
            await asyncio.sleep(0.15)
            assert provider.calls == 0
            now = 16.0
            async with asyncio.timeout(3):
                while restarted.uow.read_agent_turn_result(second.turn_id) is None:
                    await asyncio.sleep(0.01)
            restored = await restarted.open(agent.agent_id)
            result = await restored.wait_turn(second.turn_id, timeout=2)
            assert result.state is AgentTurnState.COMMITTED
            assert provider.calls == 1
            assert restarted.uow.read_continuation(turn.continuation_id).state.value == "acked"
            assert agent.run_id not in restarted.kernel._foreign_wakes

    asyncio.run(case())
