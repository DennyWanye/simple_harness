# SPDX-License-Identifier: Apache-2.0
"""仅为没有 ps 执行权限的宿主恢复测试读取真实的进程启动时间。"""

import os

from agent_orchestrator.orchestrator import recovery_coordinator
from agent_orchestrator.runtime import sandbox


def install_recovery_identity(monkeypatch):
    try:
        recovery_coordinator.process_identity(os.getpid())
    except sandbox.SandboxUnavailable as error:
        if not isinstance(error.__cause__, PermissionError):
            raise
        import psutil  # type: ignore[import-untyped]

        def identity(pid):
            try:
                process = psutil.Process(pid)
                with process.oneshot():
                    return {
                        "process_started_at": str(process.create_time()),
                        "command": " ".join(process.cmdline()),
                        "process_group": os.getpgid(pid),
                        "session_id": os.getsid(pid),
                    }
            except (psutil.NoSuchProcess, ProcessLookupError):
                return None
            except (psutil.AccessDenied, PermissionError) as denied:
                raise sandbox.SandboxUnavailable("process identity query unavailable") from denied

        monkeypatch.setattr(recovery_coordinator, "process_identity", identity)
        monkeypatch.setattr(sandbox, "process_identity", identity)
