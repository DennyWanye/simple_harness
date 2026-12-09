# SPDX-License-Identifier: Apache-2.0
"""短只读事务和冻结成员定位。成员只保留原表的主键和关系。"""

from __future__ import annotations

import hashlib
import json
import sqlite3
import stat
from collections.abc import Callable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from simple_harness.contracts import JsonValue
from simple_harness.execution.content_store import observe_blob_reads
from simple_harness.execution.uow import UnitOfWorkConflict

from .audit import AuditScope, Completeness, ContentFormat

if TYPE_CHECKING:
    from .host import OrchestrationHost


class AuditSourceError(ValueError):
    pass


FileStamp = tuple[int, ...] | None


def _file_stamp(path: Path) -> FileStamp:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    identity = (info.st_dev, info.st_ino, info.st_mode)
    if stat.S_ISDIR(info.st_mode):
        # 其他会话创建文件不改变本路径；换目录或引入符号链接会改变目录身份。
        return identity
    return (*identity, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


@dataclass(frozen=True)
class FileDependencies:
    entries: tuple[tuple[Path, FileStamp], ...]

    def unchanged(self) -> bool:
        """复核读到的库、日志、对象及其父目录；路径缺席也是一次观察。"""
        try:
            return all(_file_stamp(path) == baseline for path, baseline in self.entries)
        except OSError:
            return False


@dataclass(frozen=True)
class Payload:
    channel: str
    data: bytes
    media_type: str = "text/plain"
    format: ContentFormat = "text"
    completeness: Completeness = "complete"
    observed_bytes: int | None = None
    reason: str | None = None
    redaction_rules: tuple[str, ...] = ()


@dataclass(frozen=True)
class Projection:
    state: str
    facts: dict[str, Any] = field(default_factory=dict)
    content: tuple[Payload, ...] = ()
    duration_ms: int | None = None


Projector = Callable[["Graph", sqlite3.Row, Mapping[str, str]], Projection]
Key = tuple[str, str, str, int, str]


@dataclass(frozen=True)
class Member:
    key: Key
    table: str
    primary: tuple[tuple[str, Any], ...]
    parent: str | None
    ids: dict[str, str]
    links: tuple[tuple[str, str], ...]
    project: Projector


def node_id(store_id: str, kind: str, local_id: str) -> str:
    return kind + "-" + hashlib.sha256(json.dumps([store_id, kind, local_id]).encode()).hexdigest()


class Graph(ExitStack):
    def __init__(
        self,
        host: OrchestrationHost,
        session_id: str | None,
        scope: AuditScope,
        *,
        capture: bool = True,
    ):
        super().__init__()
        self.host = host
        self.root = Path(host.root).resolve()
        task_db = (
            host.config.orchestrator_db
            if host.config is not None
            else self.root / "orchestrator.db"
        )
        self.task_store = Path(task_db).absolute().relative_to(self.root).as_posix()
        self.session_id = session_id
        self.scope = scope
        self.capture = capture
        self.store_files: dict[str, tuple[int, int]] = {}
        self.expected_files: Mapping[str, tuple[int, int]] | None = None
        self.members: dict[str, Member] = {}
        self.gaps: list[dict[str, JsonValue]] = []
        self.in_progress = False
        self.highwaters: dict[str, dict[str, int]] = {}
        self._connections: dict[str, sqlite3.Connection] = {}
        self._primary: dict[tuple[str, str], tuple[str, ...]] = {}

        # 一个 Graph 的多个成员可共用同一 SQLite 快照。每个源的戳始终来自首次观察。
        self._baselines: dict[Path, FileStamp] = {}
        self._used: set[Path] = set()
        self._used_stores: set[str] = set()
        self._uncertain: set[Path] = set()

    def __enter__(self) -> Graph:
        super().__enter__()
        # 独立聊天和 Session 可重名。新建此前缺席的 Session 账后要重做权限遍历。
        if self.session_id is not None:
            self.observe_file(self.root / "sessions" / self.session_id / "session.sqlite3")
        self.enter_context(observe_blob_reads(self.observe_file))
        return self

    def reset_dependencies(self) -> None:
        """开始记录下一个投影；复用连接时继续以原读事务的戳为准。"""
        self._used.clear()
        self._used_stores.clear()

    def observe_file(self, path: Path) -> None:
        if not path.is_relative_to(self.root) or ".." in path.parts:
            raise AuditSourceError("invalid_store")
        current = path
        while current not in self._used:
            self._used.add(current)
            if current not in self._baselines and current not in self._uncertain:
                try:
                    self._baselines[current] = _file_stamp(current)
                except OSError:
                    self._uncertain.add(current)
            if current == self.root:
                break
            current = current.parent

    def dependencies(self) -> FileDependencies | None:
        if self._uncertain & self._used:
            return None
        result = FileDependencies(tuple((p, self._baselines[p]) for p in self._used))
        # 首次观察与短事务结束之间若发生变更，当前结果仍属该事务，禁用缓存复用。
        return result if result.unchanged() else None

    def gap(self, source: str, reason: str) -> None:
        gap: dict[str, JsonValue] = {"source": source, "reason": reason}
        if gap not in self.gaps:
            self.gaps.append(gap)

    def db(self, store_id: str) -> sqlite3.Connection:
        if store_id not in self._used_stores:
            path = self.root / store_id
            if Path(store_id).is_absolute() or ".." in Path(store_id).parts:
                raise AuditSourceError("invalid_store")
            for observed in (
                path,
                path.with_name(path.name + "-wal"),
                path.with_name(path.name + "-journal"),
            ):
                self.observe_file(observed)
            self._used_stores.add(store_id)
        if store_id in self._connections:
            return self._connections[store_id]
        path = self.root / store_id
        if (
            path.resolve() != path
            or Path(store_id).is_absolute()
            or not path.is_relative_to(self.root)
        ):
            raise AuditSourceError("invalid_store")
        try:
            stat = path.stat()
            identity = stat.st_dev, stat.st_ino
            if self.expected_files is not None and self.expected_files.get(store_id) != identity:
                raise AuditSourceError("source_replaced")
            conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
            self.callback(conn.close)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
            conn.execute("BEGIN")
            # 在此连接的第一次查询即固定可见提交；空表也有明确的高水位。
            marks = {}
            for item in conn.execute("PRAGMA table_list") if self.capture else ():
                name = item["name"]
                if (
                    item["type"] == "table"
                    and not item["wr"]
                    and not name.startswith("sqlite_")
                    and name.isidentifier()
                ):
                    marks[name] = int(
                        conn.execute(f'SELECT coalesce(max(rowid),0) FROM "{name}"').fetchone()[0]
                    )
            after = path.stat()
            if (after.st_dev, after.st_ino) != identity:
                raise AuditSourceError("source_replaced")
            self.store_files[store_id] = identity
            self.highwaters[store_id] = marks
        except (sqlite3.Error, OSError) as exc:
            raise AuditSourceError("source_unavailable") from exc
        self._connections[store_id] = conn
        return conn

    def add(
        self,
        store_id: str,
        table: str,
        rowid: int,
        kind: str,
        local_id: str,
        *,
        parent: str | None = None,
        observed: str = "",
        ids: Mapping[str, str] | None = None,
        links: tuple[tuple[str, str], ...] = (),
        project: Projector,
    ) -> str:
        ident = node_id(store_id, kind, local_id)
        if existing := self.members.get(ident):
            parents = (
                (("parent", parent),)
                if parent and existing.parent and parent != existing.parent
                else ()
            )
            self.members[ident] = replace(
                existing, links=tuple(dict.fromkeys((*existing.links, *links, *parents)))
            )
            return ident
        conn = self.db(store_id)
        if not table.isidentifier():
            raise AuditSourceError("invalid_table")
        source = store_id, table
        if source not in self._primary:
            self._primary[source] = tuple(
                col["name"] for col in conn.execute(f'PRAGMA table_info("{table}")') if col["pk"]
            )
        columns = self._primary[source]
        primary: tuple[tuple[str, Any], ...] = ()
        if columns:
            names = ", ".join('"' + name.replace('"', '""') + '"' for name in columns)
            values = conn.execute(
                f'SELECT {names} FROM "{table}" WHERE rowid=?', (rowid,)
            ).fetchone()
            if values is None:
                raise AuditSourceError("source_row_missing")
            primary = tuple(zip(columns, values, strict=True))
        key = (observed, store_id, kind, rowid, ident)
        self.members[ident] = Member(key, table, primary, parent, dict(ids or {}), links, project)
        return ident

    def project(self, member: Member) -> Projection:
        _, store_id, _, seq, ident = member.key
        try:
            # 封存时的 rowid 用于排序。具有业务主键的表在 VACUUM 后仍由原身份查找。
            keys = member.primary or (("rowid", seq),)
            predicate = " AND ".join('"' + col.replace('"', '""') + '" IS ?' for col, _ in keys)
            row = (
                self.db(store_id)
                .execute(
                    f'SELECT rowid AS _audit_seq,* FROM "{member.table}" WHERE {predicate}',
                    tuple(value for _, value in keys),
                )
                .fetchone()
            )
            if row is None and member.key[2] == "stream_part":
                from ._audit_execution_projection import sealed_part

                recovered = sealed_part(self, member.ids)
                if recovered is not None:
                    return recovered
            if row is None:
                raise AuditSourceError("source_row_missing")
            return member.project(self, row, member.ids)
        except (ValueError, KeyError, TypeError, UnitOfWorkConflict, OSError, sqlite3.Error):
            self.gap(ident, "source_integrity_or_availability")
            return Projection("unavailable")
