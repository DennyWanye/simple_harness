# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""在启动实例锁和各账本之前绑定数据根；一次创建的代次在重启后保持不变。"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from uuid import UUID, uuid4

DATA_ROOT_VERSION = 2
_MARKER = ".simple-harness-root.json"
_TEMP_PREFIX = _MARKER + ".tmp-"


class DataRootIncompatible(RuntimeError):
    code = "data_root_incompatible"

    def __init__(self) -> None:
        super().__init__(f"{self.code}: use a new data root (format v{DATA_ROOT_VERSION})")


def _read(marker: Path) -> str:
    try:
        data = json.loads(marker.read_bytes())
        if (
            not isinstance(data, dict)
            or type(data.get("version")) is not int
            or data["version"] != DATA_ROOT_VERSION
            or not isinstance(data.get("generation"), str)
            or UUID(data["generation"]).hex != data["generation"]
        ):
            raise DataRootIncompatible()
        return str(data["generation"])
    except (ValueError, IsADirectoryError) as error:
        raise DataRootIncompatible() from error


def read_data_root_generation(root: Path) -> str:
    return _read(root / _MARKER)


def open_data_root(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    marker = root / _MARKER
    try:
        return _read(marker)
    except FileNotFoundError:
        pass
    # 区分全新目录与旧账本；另一个进程正在发布同一个标记时，双方读取赢得创建的代次。
    if any(entry for entry in root.iterdir() if not entry.name.startswith(_TEMP_PREFIX)):
        try:
            return _read(marker)
        except FileNotFoundError:
            raise DataRootIncompatible() from None
    generation = uuid4().hex
    descriptor, temporary = tempfile.mkstemp(dir=root, prefix=_TEMP_PREFIX)
    try:
        with os.fdopen(descriptor, "w", encoding="ascii") as stream:
            json.dump({"version": DATA_ROOT_VERSION, "generation": generation}, stream)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temporary, marker)
        except FileExistsError:
            return _read(marker)
        if os.name == "posix":
            fd = os.open(root, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return generation
    finally:
        os.unlink(temporary)
