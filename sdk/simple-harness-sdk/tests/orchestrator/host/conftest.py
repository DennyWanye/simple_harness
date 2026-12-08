# SPDX-License-Identifier: Apache-2.0
"""提供授权与语音预算测试所需的宿主恢复租约。"""

import os

import pytest

from agent_orchestrator.orchestrator import recovery_coordinator
from agent_orchestrator.runtime.sandbox import SandboxUnavailable


@pytest.fixture
def recovery_owner_identity(monkeypatch):
    # 只在测试进程无法执行 ps 时替换自己的启动标识，仍让宿主执行完整的恢复协议。
    pid = os.getpid()
    query = recovery_coordinator.process_identity
    try:
        query(pid)
    except SandboxUnavailable as error:
        if not isinstance(error.__cause__, PermissionError):
            raise
        monkeypatch.setattr(
            recovery_coordinator,
            "process_identity",
            lambda requested: (
                {"process_started_at": "session-test-process"}
                if requested == pid
                else query(requested)
            ),
        )
