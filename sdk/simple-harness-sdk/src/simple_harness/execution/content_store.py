# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""执行库按类型寻址的内容，较大的规范字节与数据库同根保存。"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Protocol

from simple_harness.contracts import JsonValue, canonical_json

_blob_observer: ContextVar[Callable[[Path], None] | None] = ContextVar(
    "audit_blob_observer", default=None
)


@contextmanager
def observe_blob_reads(observer: Callable[[Path], None]) -> Iterator[None]:
    """让只读投影记住实际读取的外置对象，包括请求信封内间接引用的对象。"""
    token = _blob_observer.set(observer)
    try:
        yield
    finally:
        _blob_observer.reset(token)


class ContentDatabase(Protocol):
    @property
    def path(self) -> Path: ...
    @property
    def content_root(self) -> Path: ...
    @property
    def connection(self) -> sqlite3.Connection: ...


INLINE_LIMIT = 64 * 1024
ENCODING_VERSION = 1

OBJECT_DDL = """
CREATE TABLE IF NOT EXISTS request_objects (
    object_ref TEXT PRIMARY KEY CHECK(length(object_ref) = 64),
    kind TEXT NOT NULL,
    encoding_version INTEGER NOT NULL CHECK(encoding_version = 1),
    byte_length INTEGER NOT NULL CHECK(byte_length >= 0),
    inline_bytes BLOB,
    CHECK ((byte_length <= 65536 AND inline_bytes IS NOT NULL
            AND length(inline_bytes) = byte_length)
           OR (byte_length > 65536 AND inline_bytes IS NULL))
) STRICT;
"""


class RequestIntegrityError(ValueError):
    def __init__(self) -> None:
        super().__init__("request content integrity check failed")


def _digest(kind: str, data: bytes) -> str:
    digest = hashlib.sha256(f"request-object:{ENCODING_VERSION}:{kind}\0".encode())
    digest.update(data)
    return digest.hexdigest()


def permission_domain(database: ContentDatabase) -> str:
    # 会话和执行池各有自己的库。用根内身份使搬动整个根后原引用仍可用。
    relative = database.path.relative_to(database.content_root.parent)
    return hashlib.sha256(relative.as_posix().encode()).hexdigest()


def _blob_path(database: ContentDatabase, ref: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{64}", ref):
        raise RequestIntegrityError()
    root = database.content_root
    domain = root / permission_domain(database)
    shard = domain / ref[:2]
    path = shard / ref
    if any(part.is_symlink() for part in (root, domain, shard, path)):
        raise RequestIntegrityError()
    return path


def _sync_directory(path: Path) -> None:
    if os.name == "posix":
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def _sync_blob_directories(shard: Path, root: Path) -> None:
    # 重试可能接手上次同步失败后留下的目录或文件，须确认整条新目录链。
    directory = shard
    while directory != root.parent:
        _sync_directory(directory)
        directory = directory.parent
    _sync_directory(root.parent)


def _read_blob(path: Path, size: int) -> bytes:
    try:
        descriptor = os.open(
            path,
            os.O_RDONLY
            | getattr(os, "O_NOFOLLOW", 0)
            | getattr(os, "O_NONBLOCK", 0)
            | getattr(os, "O_BINARY", 0),
        )
    except OSError as error:
        if error.errno in (errno.ENOENT, errno.ELOOP, errno.ENOTDIR):
            raise RequestIntegrityError() from error
        raise
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size != size:
            raise RequestIntegrityError()
        return stream.read(size)


def _publish_blob(path: Path, data: bytes, kind: str, root: Path) -> None:
    for directory in (root, path.parent.parent, path.parent):
        directory.mkdir(mode=0o700, exist_ok=True)
    if path.exists():
        if _digest(kind, _read_blob(path, len(data))) != path.name:
            raise RequestIntegrityError()
        _sync_blob_directories(path.parent, root)
        return
    # 临时文件与终点同目录。先确认写入的字节，再允许事务提交指向它的引用。
    descriptor, temporary = tempfile.mkstemp(dir=path.parent)
    pending = Path(temporary)
    try:
        with os.fdopen(descriptor, "w+b") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.seek(0)
            if _digest(kind, stream.read()) != path.name:
                raise RequestIntegrityError()
        os.replace(pending, path)
        _sync_blob_directories(path.parent, root)
    finally:
        pending.unlink(missing_ok=True)


def _object_bytes(database: ContentDatabase, row: sqlite3.Row, kind: str, ref: str) -> bytes:
    if row["kind"] != kind or row["encoding_version"] != ENCODING_VERSION:
        raise RequestIntegrityError()
    size = row["byte_length"]
    data = row["inline_bytes"]
    if data is None:
        path = _blob_path(database, ref)
        observer = _blob_observer.get()
        if observer is not None:
            observer(path)
        data = _read_blob(path, size)
    if len(data) != size or _digest(kind, data) != ref:
        raise RequestIntegrityError()
    return data


def put_object(database: ContentDatabase, kind: str, value: JsonValue) -> str:
    data = canonical_json(value).encode()
    ref = _digest(kind, data)
    connection = database.connection
    existing = connection.execute(
        "SELECT kind, encoding_version, byte_length FROM request_objects WHERE object_ref=?", (ref,)
    ).fetchone()
    if existing is not None:
        if tuple(existing) != (kind, ENCODING_VERSION, len(data)):
            raise RequestIntegrityError()
        return ref
    inline: bytes | None = data
    if len(data) > INLINE_LIMIT:
        _publish_blob(_blob_path(database, ref), data, kind, database.content_root)
        inline = None
    connection.execute(
        "INSERT INTO request_objects(object_ref,kind,encoding_version,byte_length,inline_bytes)"
        " VALUES (?,?,?,?,?)",
        (ref, kind, ENCODING_VERSION, len(data), inline),
    )
    return ref


def read_object(database: ContentDatabase, kind: str, ref: str) -> JsonValue:
    row = database.connection.execute(
        "SELECT * FROM request_objects WHERE object_ref=?", (ref,)
    ).fetchone()
    if row is None:
        raise RequestIntegrityError()
    return json.loads(_object_bytes(database, row, kind, ref))
