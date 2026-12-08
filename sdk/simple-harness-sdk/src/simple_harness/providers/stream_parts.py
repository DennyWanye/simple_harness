# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""把已投影的流片段按字节数或时限交接给唯一的后台写盘批次。"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, field

_BATCH_BYTES = 32 * 1024
_SEGMENT_BYTES = 64 * 1024


@dataclass
class StreamPart:
    seq: int
    channel: str
    source_field: str
    block_index: int
    segment_index: int
    part_index: int
    byte_offset: int
    rules: tuple[str, ...]
    content: bytearray = field(default_factory=bytearray, repr=False)


class StreamPartsWriter:
    def __init__(
        self,
        commit: Callable[[list[StreamPart]], None] | None,
        *,
        call_later: Callable[[float, Callable[[], None]], asyncio.TimerHandle] | None = None,
    ) -> None:
        self._loop = asyncio.get_running_loop()
        self._call_later = call_later or self._loop.call_later
        self._commit = commit
        self._timer: asyncio.TimerHandle | None = None
        self._deadline = 0.0
        self._writing: asyncio.Future[None] | None = None
        self._batch: list[StreamPart] = []
        self._size = 0
        self._seq = 0
        self._positions: dict[tuple[str, str, int], tuple[int, int]] = {}

    def flush(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        if self._batch:
            assert self._commit is not None and self._writing is None
            self._writing = self._loop.run_in_executor(None, self._commit, self._batch)
            self._batch = []
            self._size = 0

    async def ready(self) -> None:
        # 取消读协程不能取消后台事务；封口时还要等待同一份确认。
        if self._writing is not None:
            await asyncio.shield(self._writing)
            self._writing = None

    async def append(
        self,
        channel: str,
        source_field: str,
        block_index: int,
        content: str,
        rules: tuple[str, ...] = (),
    ) -> None:
        if self._commit is None or not content:
            return
        data = memoryview(content.encode("utf-8"))
        key = channel, source_field, block_index
        offset, part_index = self._positions.get(key, (0, 0))
        while data:
            await self.ready()
            segment_index, within = divmod(offset, _SEGMENT_BYTES)
            count = min(len(data), _BATCH_BYTES - self._size, _SEGMENT_BYTES - within)
            last = self._batch[-1] if self._batch else None
            if (
                last is None
                or (last.channel, last.source_field, last.block_index) != key
                or last.segment_index != segment_index
                or channel in ("usage", "finish", "done", "error")
                or last.rules != rules
            ):
                last = StreamPart(self._seq, *key, segment_index, part_index, offset, rules)
                self._seq += 1
                part_index += 1
                self._batch.append(last)
            last.content.extend(data[:count])
            data = data[count:]
            self._size += count
            offset += count
            if offset % _SEGMENT_BYTES == 0:
                part_index = 0
            self._positions[key] = offset, part_index
            if self._timer is None:
                self._deadline = self._loop.time() + 0.25
                self._timer = self._call_later(0.25, self.flush)
            if self._size == _BATCH_BYTES or self._loop.time() >= self._deadline:
                self.flush()

    async def close(self) -> None:
        self.flush()
        try:
            await self.ready()
        except asyncio.CancelledError:
            await self.ready()
            raise
