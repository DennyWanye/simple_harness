# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""工具上下文的同步观察回调。内容随当前调用写回原事件循环的账本。"""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Callable
from contextvars import ContextVar, copy_context

from simple_harness.contracts import validate_json_value

MAX_RESULT_BYTES = 1024 * 1024
ToolObserver = Callable[[str, object, str], None]
current_tool_origin: ContextVar[dict[str, str | int | None] | None] = ContextVar(
    "current_tool_origin", default=None
)
current_tool_observer: ContextVar[ToolObserver | None] = ContextVar(
    "current_tool_observer", default=None
)


class ToolOutputReporter:
    __slots__ = ()

    observe: ToolObserver | None

    def report_output_part(self, part: object) -> None:
        """确认一个独立 JSON 输出片段；调用工具无需拼接或重复上报最终结果。"""
        if self.observe is not None:
            self.observe("output_part", part, "partial")


def on_tool_loop(observer: ToolObserver | None) -> ToolObserver | None:
    if observer is None:
        return None
    loop = asyncio.get_running_loop()
    thread_id = threading.get_ident()
    owner = copy_context()

    def append(kind: str, value: object, completeness: str) -> None:
        if threading.get_ident() == thread_id:
            owner.copy().run(observer, kind, value, completeness)
            return

        async def write() -> None:
            owner.copy().run(observer, kind, value, completeness)

        asyncio.run_coroutine_threadsafe(write(), loop).result()

    return append


def observe_return(observer: ToolObserver | None, kind: str, value: object) -> None:
    if observer is None:
        return
    # 非 JSON 结果的校验和错误契约仍归工具入口。不得以 repr 冒充可还原的原文。
    try:
        validate_json_value(value)
    except (TypeError, ValueError, RecursionError):
        observer(kind, {"value_type": type(value).__name__}, "unavailable")
        return
    observer(kind, value, "complete")


def observe_error(
    observer: ToolObserver | None, error: BaseException, stage: str, code: str
) -> None:
    if observer is not None:
        from simple_harness.execution.tool_observations import error_detail

        observer("error", error_detail(error, stage=stage, code=code), "complete")
