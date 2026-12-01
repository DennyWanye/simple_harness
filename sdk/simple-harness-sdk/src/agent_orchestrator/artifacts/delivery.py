# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""任务交付：相对底的改动集，与按改动集写回底。

设计见 ``plans/2026-11-26-workspace-base/00-设计-任务工作区以底为基础.md`` §4.7。

* :func:`build_change_set`：任务判定时，用判定树同一份产物（验收通过的）对照底提交，得到改动集；
  将可交付的字节叠到底提交上。凭据条目只记录路径和拒写原因。
* :func:`delivery_diff`：两个提交之间一个文件的 unified diff。
* :func:`apply_change_set`：把改动集（全部或宿主点名的一部分）写回可写的底。逐文件三方比对由
  适配器做（现状 == 底 → 写，现状 == 新 → 已是目标，其他 → 冲突不写），写完按现状复核。
* :class:`DeliveryLedger`：写回账本。同一操作键再调只给原回执，不重放；同键不同参数拒绝；
  写到一半进程没了，重调时重新执行——三方比对认得出已经写过的文件，不会写两遍。

谁能写回由宿主决定（人点、或档位规则）；模型没有写回工具。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from .judgment_merge import MergeFacts
from .paths import ambiguous_paths, under_prefix
from .workspace_base import (
    BaseRepo,
    BaseUnavailable,
    DirectoryBase,
    WritableBase,
    _path_problem,
    _readable,
    credential_reason,
    git_blob_id,
)

logger = logging.getLogger(__name__)

#: 测试文件：按文件名，或放在测试目录里；改了能左右测试结果的配置也算
_TEST_NAME = re.compile(
    r"^(test_.+\.py|.+_test\.(py|go)|.+\.(test|spec)\.[cm]?[jt]sx?|.+Tests?\.(swift|kt|java))$"
)
_TEST_DIRS = frozenset({"tests", "test", "__tests__", "spec"})
#: 能左右测试结果的配置：新增或修改都单列（新写的测试文件本身不单列）
_TEST_CONFIG = frozenset(
    {"conftest.py", "pytest.ini", "tox.ini", ".coveragerc", "pyproject.toml", "setup.cfg"}
)
_OPERATION_KEY = re.compile(r"^[\x21-\x7e]{1,200}$")


class DeliveryRefused(ValueError):
    """写回请求本身不成立（不是某个文件写不了）：``code`` 给宿主映射成错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True)
class Produced:
    """判定树里的一个产物：路径、字节、哪个产物、哪个步骤。"""

    path: str
    data: bytes
    artifact_id: str | None
    task_id: str | None
    merge: MergeFacts = MergeFacts()


def is_test_config(path: str) -> bool:
    # 不区分大小写的磁盘上 PYTEST.INI、Conftest.py 照样会被 pytest 读到
    return PurePosixPath(path).name.casefold() in _TEST_CONFIG


def is_test_path(path: str) -> bool:
    posix = PurePosixPath(path)
    if is_test_config(path):
        return True
    return bool(_TEST_NAME.fullmatch(posix.name)) or any(
        part in _TEST_DIRS for part in posix.parts[:-1]
    )


def delivery_secret_reason(path: str, refused: str | None) -> str | None:
    """交付时只保留路径的原因，读已保存的改动集也用同一规则。"""

    if refused in {
        "secret_name",
        "secret_content",
        "withheld:secret_name",
        "withheld:secret_content",
    }:
        return refused
    return credential_reason(path)


def build_change_set(
    bases: BaseRepo,
    base: Mapping[str, Any],
    produced: Sequence[Produced],
    *,
    reserved: Sequence[str],
    superseded: Mapping[str, Sequence[str]] | None = None,
    is_secret: Callable[[str], bool] | None = None,
    snapshot_refused: Mapping[str, str] | None = None,
    verification_only: Mapping[str, bool | None] | None = None,
) -> dict[str, Any]:
    """改动集：``produced`` 里和底提交不同的文件（SDK 自己的保留路径不算交付）。

    ``base`` 是任务行里的底记录（``final_report["workspace_base"]``）；``superseded`` 是判定树
    里被覆盖掉的版本（路径 → 那些步骤），照实写进改动集；``is_secret`` 判内容像不像密钥。改动
    排除凭据、非法路径及拼写歧义后叠成交付提交。种子与资料用于判定。"""

    source = dict(base.get("source") or {})
    base_commit = str(base["commit"])
    manifest = bases.manifest(base_commit)
    withheld = {str(k): str(v) for k, v in dict(base.get("withheld") or {}).items()}
    # 判定树已有最终字节时，按这些字节重新检查；步骤的扣留记录仍保存在原结果中。
    selected = {item.path for item in produced}
    skipped = {p: reason for p, reason in (snapshot_refused or {}).items() if p not in selected}
    spellings = ambiguous_paths((*manifest, *withheld, *skipped, *selected))
    folded_reserved = tuple(prefix.casefold() for prefix in reserved)
    overridden = {path: list(steps) for path, steps in dict(superseded or {}).items()}
    files: list[dict[str, Any]] = []
    unchanged_facts: list[dict[str, Any]] = []
    changed: dict[str, bytes] = {}
    purposes = verification_only or {}
    added = tests = 0
    detect_secret = is_secret if is_secret is not None else bases.is_secret
    for path, reason in skipped.items():
        if not under_prefix(path.casefold(), folded_reserved):
            files.append({"path": path, "refused": reason, "verification_only": purposes.get(path)})
            added += path not in manifest
            tests += (path in manifest and is_test_path(path)) or is_test_config(path)
    for item in sorted(produced, key=lambda produced_item: produced_item.path):
        if under_prefix(item.path.casefold(), folded_reserved):
            continue
        entry = manifest.get(item.path)
        merge = item.merge
        if item.path in spellings and merge.merge_skipped != "path_spelling":
            proposals = (
                ((item.task_id, item.artifact_id),) if item.task_id and item.artifact_id else ()
            )
            merge = MergeFacts(merge_skipped="path_spelling", refused_proposals=proposals)
        blob = git_blob_id(item.data)
        if merge.merge_skipped != "path_spelling" and entry is not None and entry.blob == blob:
            # 覆盖规则可能恰好选回底字节。事实写进报告，避免制造一个可写回的假改动。
            if facts := item.merge.to_json():
                unchanged_facts.append(
                    {"path": item.path, "overridden_steps": overridden.get(item.path, []), **facts}
                )
            continue
        is_test = (entry is not None and is_test_path(item.path)) or is_test_config(item.path)
        added += entry is None
        tests += is_test
        withheld_reason = f"withheld:{withheld[item.path]}" if item.path in withheld else None
        secret = delivery_secret_reason(item.path, withheld_reason)
        if secret is None:
            secret = credential_reason(item.path, item.data, is_secret=detect_secret)
        # 拼写歧义没有胜出字节，凭据也保持扣留。
        only_verify = purposes.get(item.path)
        if only_verify is True and merge.merge_skipped == "path_spelling":
            only_verify = None
        if secret is not None:
            files.append({"path": item.path, "refused": secret, "verification_only": only_verify})
            continue
        row = {
            "path": item.path,
            "op": "add" if entry is None else "modify",
            "verification_only": only_verify,
            "test": is_test,
            "base_blob": entry.blob if entry else None,
            "executable": entry is not None and entry.executable,
            "overridden_steps": overridden.get(item.path, []),
            **merge.to_json(),
        }
        if merge.merge_skipped == "path_spelling":
            # 判定副本保留底中的精确条目；新增提议没有交付 blob。来源单列，以便追查。
            files.append(
                {
                    **row,
                    "blob": row["base_blob"],
                    "sha256": entry.sha256 if entry else None,
                    "size": entry.size if entry else None,
                    "readable": entry is not None and entry.readable,
                    "artifact_id": None,
                    "task_id": None,
                }
            )
            continue
        refused = _path_problem(item.path) or withheld_reason
        if refused not in {"invalid_path", "ignored"}:
            # 路径不合法的（带换行、引号开头……）进不了提交，也不会写回，只列出来
            changed[item.path] = item.data
        files.append(
            {
                **row,
                "blob": blob,
                "sha256": hashlib.sha256(item.data).hexdigest(),
                "size": len(item.data),
                "readable": _readable(item.data),
                "artifact_id": item.artifact_id,
                "task_id": item.task_id,
                "refused": refused,
            }
        )
    commit = bases.commit_on(
        base_commit,
        changed,
        executable=[item["path"] for item in files if item.get("executable")],
    )
    return {
        "base_commit": base_commit,
        **({"unchanged_merge_facts": unchanged_facts} if unchanged_facts else {}),
        "commit": commit,
        # 这个底的身份：写回时核对，不写进别的项目
        "location": source.get("location"),
        **({"root_id": source["root_id"]} if "root_id" in source else {}),
        "files": sorted(files, key=lambda row: row["path"]),
        "counts": {
            "files": len(files),
            "added": added,
            "modified": len(files) - added,
            "tests": tests,
            "refused": sum(item["refused"] is not None for item in files),
        },
    }


def delivery_diff(bases: BaseRepo, change_set: Mapping[str, Any], path: str) -> str:
    """改动集里一个文件相对底的 unified diff；不在改动集里的路径抛 ``KeyError``。"""

    entry = next((item for item in change_set.get("files", ()) if item["path"] == path), None)
    if (
        entry is None
        or delivery_secret_reason(path, entry.get("refused")) is not None
        or entry["refused"] in {"invalid_path", "ignored", "path_spelling"}
    ):
        raise KeyError(path)
    return bases.diff(str(change_set["base_commit"]), str(change_set["commit"]), path)


def same_location(change: Mapping[str, Any], target: WritableBase) -> bool:
    """磁盘底须核对拍底时的设备与 inode；相同目录允许以另一种路径写法打开。"""
    recorded = change.get("location")
    current = target.location()
    if isinstance(target, DirectoryBase):
        try:
            if target.root_id() != change.get("root_id"):
                return False
        except (BaseUnavailable, OSError):
            return False
    elif "root_id" in change:
        return False
    if not isinstance(recorded, str) or not recorded:
        return False
    if recorded == current:
        return True
    if not os.path.isabs(recorded):
        return False
    try:
        # 记下的是当时的真实路径：路径上任何一级现在是软链，就不再是当时那个目录
        parts = Path(recorded).parts
        through_link = any(
            os.path.islink(os.path.join(*parts[: depth + 1])) for depth in range(1, len(parts))
        )
        return not through_link and os.path.isdir(recorded) and os.path.samefile(recorded, current)
    except OSError:
        return False


def apply_change_set(
    target: WritableBase,
    bases: BaseRepo,
    change_set: Mapping[str, Any],
    *,
    paths: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """把改动集写回 ``target``：``paths`` 为 None 写全部，否则只写点名的（必须都在改动集里）。

    每个文件一条回执：``status`` 见 :class:`~.workspace_base.FileWrite`；写了的再按现状复核，
    核不上记 ``failed``（``verify_mismatch``）——不把没落地的说成写了。"""

    location = change_set.get("location")
    if not same_location(change_set, target):
        raise DeliveryRefused(
            "delivery_target_mismatch",
            f"无法核对拍底目录身份：交付位置 {location!r}，当前底 {target.location()!r}",
        )
    entries = {str(item["path"]): item for item in change_set.get("files", ())}
    if paths is None:
        chosen = sorted(entries)
    else:
        unknown = sorted(set(paths) - set(entries))
        if unknown:
            raise DeliveryRefused("invalid_request", f"这些路径不在改动集里：{unknown[:5]}")
        chosen = sorted(set(paths))
    writable = [path for path in chosen if entries[path]["refused"] is None]
    blobs = bases.blobs(sorted({str(entries[path]["blob"]) for path in writable}))
    root = (
        target.at_captured_root(change_set["root_id"])
        if isinstance(target, DirectoryBase)
        else nullcontext()
    )
    with root:
        return _write_files(target, change_set, entries, chosen, blobs)


def _write_files(
    target: WritableBase,
    change_set: Mapping[str, Any],
    entries: Mapping[str, Any],
    chosen: Sequence[str],
    blobs: Mapping[str, bytes],
) -> list[dict[str, Any]]:
    receipt: list[dict[str, Any]] = []
    for path in chosen:
        entry = entries[path]
        row: dict[str, Any] = {
            "path": path,
            "base_blob": entry.get("base_blob"),
            "blob": entry.get("blob"),
        }
        if entry["refused"] is not None:
            receipt.append(
                {**row, "status": "refused", "reason": entry["refused"], "current_blob": None}
            )
            continue
        try:
            outcome = target.write_file(
                path,
                blobs[str(entry["blob"])],
                expected=entry["base_blob"],
                executable=bool(entry["executable"]),
            )
        except Exception as error:  # noqa: BLE001 - 宿主的适配器出什么错都记成这个文件写失败
            receipt.append(
                {
                    **row,
                    "status": "failed",
                    "reason": f"adapter_error: {type(error).__name__}",
                    "current_blob": None,
                }
            )
            continue
        if outcome.cleanup_error:
            row["cleanup_error"] = outcome.cleanup_error
        receipt.append(
            {
                **row,
                "status": outcome.status,
                "reason": outcome.reason,
                "current_blob": outcome.current,
            }
        )
    for row in receipt:
        if row["status"] != "applied":
            continue
        path = row["path"]
        try:
            actual = target.current_hashes([path]).get(path)
        except Exception:  # noqa: BLE001 - 适配器读取失败只影响正在核对的这个文件
            logger.debug("delivery_verify_failed", exc_info=True)
            row.update(status="failed", reason="verify_failed")
            continue
        if actual != row["blob"] or not same_location(change_set, target):
            row.update(status="failed", reason="verify_mismatch")
    return receipt


class DeliveryLedger:
    """写回账本：``<目录>/<操作键的 sha256>.json``，先记「已占」再写，写完记「完成」与回执。"""

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root)
        self._lock = threading.Lock()

    def _file(self, operation_key: str) -> Path:
        return self.root / f"{hashlib.sha256(operation_key.encode()).hexdigest()}.json"

    def _save(self, path: Path, body: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", dir=path.parent, delete=False, encoding="utf-8", suffix=".tmp"
        ) as out:
            json.dump(body, out, ensure_ascii=False, sort_keys=True)
            out.flush()
            os.fsync(out.fileno())
        os.replace(out.name, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)

    def receipts(self, mission_id: str) -> list[dict[str, Any]]:
        """这个任务做完的写回回执，按时间先后。"""

        found = []
        for path in sorted(self.root.glob("*.json")) if self.root.is_dir() else ():
            try:
                record = json.loads(path.read_text(encoding="utf-8"))
                done = record.get("state") == "done"
                mine = done and record["params"]["mission_id"] == mission_id
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                logger.warning("delivery_ledger_record_unreadable: %s", path.name)
                continue
            if mine:
                found.append(dict(record["receipt"]))
        return sorted(found, key=lambda receipt: (receipt["at_ms"], receipt["operation_key"]))

    def get(self, operation_key: str) -> dict[str, Any] | None:
        path = self._file(operation_key)
        if not path.is_file():
            return None
        try:
            return dict(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError) as error:
            raise DeliveryRefused(
                "delivery_ledger_unreadable",
                f"这个操作键的写回记录读不了（{type(error).__name__}）：先查明再写，不盲目重做",
            ) from error

    def apply(
        self,
        operation_key: str,
        *,
        mission_id: str,
        paths: Sequence[str] | None,
        run: Callable[[], list[dict[str, Any]]],
    ) -> dict[str, Any]:
        if not isinstance(operation_key, str) or not _OPERATION_KEY.fullmatch(operation_key):
            raise DeliveryRefused(
                "invalid_request", "operation_key 是 1 到 200 个可见 ASCII 字符（不含空格）"
            )
        params = {"mission_id": mission_id, "paths": None if paths is None else sorted(set(paths))}
        with self._lock:
            path = self._file(operation_key)
            record = self.get(operation_key)
            resumed = False
            if record is not None:
                if record.get("params") != params:
                    raise DeliveryRefused(
                        "idempotency_conflict", "这个操作键已经用在另一次写回上（任务或文件不同）"
                    )
                if record.get("state") == "done":
                    return {**record["receipt"], "repeat": True}
                resumed = True  # 上次占了键却没写完：重新执行，三方比对认得出写过的文件
            self._save(path, {"operation_key": operation_key, "params": params, "state": "claimed"})
            files = run()
            receipt = {
                "operation_key": operation_key,
                **params,
                "files": files,
                "counts": {
                    status: sum(row["status"] == status for row in files)
                    for status in ("applied", "already", "conflict", "refused", "failed")
                },
                "repeat": False,
                "resumed": resumed,
                "at_ms": time.time_ns() // 1_000_000,
            }
            self._save(
                path,
                {
                    "operation_key": operation_key,
                    "params": params,
                    "state": "done",
                    "receipt": receipt,
                },
            )
            return receipt


__all__ = (
    "DeliveryLedger",
    "DeliveryRefused",
    "Produced",
    "apply_change_set",
    "build_change_set",
    "delivery_diff",
    "git_blob_id",
    "is_test_config",
    "is_test_path",
    "same_location",
)
