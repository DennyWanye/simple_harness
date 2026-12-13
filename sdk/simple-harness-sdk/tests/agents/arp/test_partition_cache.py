# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""会话多于索引缓存容量时，释放空闲连接并可重开原分区。"""

import asyncio
import sqlite3

import pytest
from arp_fixture import build, trusted_caller

from simple_harness.agents import AgentConfig
from simple_harness.agents.arp import store


def test_partition_pressure_closes_idle_connections_and_reopens_search(tmp_path):
    async def case():
        runtime = build(tmp_path)
        async with runtime:
            arp = runtime.arp
            config = AgentConfig(name="w", instructions="你是助手。", model_profile_ref="p")
            sessions = []
            for n in range(19):
                agent = await runtime.create(
                    config, creation_key=str(n), caller=trusted_caller(str(n))
                )
                sessions.append(
                    store.read_live_session(runtime.uow.database.connection, agent.agent_id)
                )
            for session in sessions[:16]:
                arp.search_for(session)
            held, busy, cold, hot = [arp.index.state_for(s) for s in sessions[:4]]
            for session in sessions[4:16]:
                arp.index.state_for(session)
            arp.index.state_for(sessions[3])
            with held.guard.held(), busy.partition.transaction():
                arp.search_for(sessions[16])
                with pytest.raises(sqlite3.ProgrammingError):
                    cold.partition.connection.execute("SELECT 1")
                assert held.partition.connection.execute("SELECT 1").fetchone()
                assert busy.partition.connection.in_transaction
                assert hot.partition.connection.execute("SELECT 1").fetchone()

            for session in sessions[17:]:
                arp.search_for(session)
            assert len(arp.index._states) <= 16
            service, _, generation = arp.search_for(sessions[2])
            assert generation == cold.generation
            assert service.pages_for_query("missing") == ()
            assert arp.index.state_for(sessions[2]).partition.path == cold.partition.path

    asyncio.run(case())
