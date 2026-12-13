"""The base agent's index pump backs off while there is nothing to index or recall."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from simple_harness.agents.runtime import AgentRuntime


class _Health:
    def __init__(self) -> None:
        self.errors: list[str] = []

    def ok(self, stage: str) -> None:
        del stage

    def fail(self, stage: str, error: BaseException) -> None:
        self.errors.append(f"{stage}: {error}")


class _IdleArp:
    def __init__(self) -> None:
        self.ticks = 0
        self.health = _Health()

    async def tick_async(self) -> dict[str, int]:
        self.ticks += 1
        return {"jobs": 0, "recalls": 0}


def test_idle_index_pump_backs_off_instead_of_polling() -> None:
    # 2026-12-14: an idle phone runtime ticked its ARP plane (index jobs, draining, the
    # tool health probe, pending recalls: several queries) every 250 ms for ever.
    async def case() -> int:
        arp = _IdleArp()
        owner = SimpleNamespace(arp=arp, _background_health=_Health())
        task = asyncio.create_task(AgentRuntime._index_pump(owner))  # type: ignore[arg-type]
        await asyncio.sleep(2.5)
        assert not task.done()
        assert not arp.health.errors and not owner._background_health.errors
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return arp.ticks

    ticks = asyncio.run(case())
    # every 250 ms is ~10 ticks here; backing off to 1 s is a handful
    assert 3 <= ticks <= 5, ticks


def test_index_pump_keeps_going_fast_while_there_is_work() -> None:
    async def case() -> int:
        arp = _IdleArp()

        async def busy() -> dict[str, int]:
            arp.ticks += 1
            return {"jobs": 1, "recalls": 0}

        arp.tick_async = busy  # type: ignore[method-assign]
        owner = SimpleNamespace(arp=arp, _background_health=_Health())
        task = asyncio.create_task(AgentRuntime._index_pump(owner))  # type: ignore[arg-type]
        await asyncio.sleep(0.5)
        assert not task.done()
        assert not arp.health.errors and not owner._background_health.errors
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        return arp.ticks

    # 50 ms apart while jobs come: ~10 in 0.5 s
    assert asyncio.run(case()) >= 6
