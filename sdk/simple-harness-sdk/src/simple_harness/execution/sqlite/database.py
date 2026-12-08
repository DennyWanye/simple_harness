# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""Explicit SQLite lifecycle and single-connection transaction owner."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from pathlib import Path

from simple_harness.execution.audit import RunAuditUnavailable

from .audit_schema import ensure_audit_schema, validate_audit_schema
from .schema import ARP_SCHEMA_VERSION, SCHEMA_VERSION, accepted_descriptor_rows, fresh_descriptor
from .storage import ExecutionStorageError, prepare_execution_database


class ExecutionSchemaIncompatible(RuntimeError):
    code = "execution_schema_incompatible"


def require_migration_target(target_version: int) -> None:
    # 这些离线工具使用当前建库器，发布版本不匹配时不能给旧表盖上新描述符。
    if target_version != SCHEMA_VERSION:
        raise ExecutionSchemaIncompatible("migration target incompatible: use a new data root")


def _validate_descriptor(connection: sqlite3.Connection) -> None:
    try:
        rows = tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT version,name,checksum FROM sdk_schema_migrations ORDER BY version"
            )
        )
    except sqlite3.DatabaseError as error:
        raise ExecutionSchemaIncompatible(
            "execution schema unreadable: use a new data root"
        ) from error
    if rows not in accepted_descriptor_rows():
        raise ExecutionSchemaIncompatible(
            f"execution schema incompatible: use a new data root (schema v{SCHEMA_VERSION})"
        )


def _content_directory(path: Path, content_root: Path | None) -> Path:
    directory = path.parent / "content" if content_root is None else content_root.expanduser()
    root = directory.parent.resolve()
    directory = root / directory.name
    if (
        directory.name != "content"
        or directory.is_symlink()
        or not path.parent.resolve().is_relative_to(root)
    ):
        raise ExecutionStorageError("content directory must be inside the execution data root")
    return directory


class Database:
    """One explicitly opened SQLite execution database.

    The instance owns one connection. Command UoWs use ``transaction()`` so a
    logical command cannot accidentally commit through another repository.
    """

    __slots__ = ("path", "content_root", "_connection", "_transaction_active")

    def __init__(
        self, path: Path, connection: sqlite3.Connection, *, content_root: Path | None = None
    ) -> None:
        self.path = path.parent.resolve() / path.name
        self.content_root = _content_directory(self.path, content_root)
        self._connection: sqlite3.Connection | None = connection
        self._transaction_active = False

    @classmethod
    def open(
        cls,
        path: str | Path,
        *,
        content_root: Path | None = None,
        wal: bool = False,
        timeout: float = 5.0,
    ) -> Database:
        # 拒绝旧库时连文件权限和日志模式也应保持原样。
        candidate = Path(path).expanduser()
        content_root = _content_directory(candidate, content_root)
        if not candidate.is_symlink() and candidate.is_file() and candidate.stat().st_size:
            with closing(
                sqlite3.connect(
                    candidate.resolve().as_uri() + "?mode=ro", uri=True, timeout=timeout
                )
            ) as reader:
                _validate_descriptor(reader)
        resolved = prepare_execution_database(path)
        connection = sqlite3.connect(
            resolved,
            timeout=timeout,
            isolation_level=None,
            check_same_thread=False,
        )
        connection.row_factory = sqlite3.Row
        try:
            database = cls(resolved, connection, content_root=content_root)
            connection.execute("PRAGMA foreign_keys = ON")
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise RuntimeError("SQLite foreign key enforcement is unavailable")
            # ARP-EXEC-1.1.1 §11: every writer/recovery connection sets and reads back
            # recursive_triggers before any transaction (SQL_PRAGMA_UNSUPPORTED otherwise).
            connection.execute("PRAGMA recursive_triggers = ON")
            if connection.execute("PRAGMA recursive_triggers").fetchone()[0] != 1:
                raise RuntimeError("SQL_PRAGMA_UNSUPPORTED: recursive_triggers")
            existing = database._has_schema_descriptor()
            if existing:
                # Validate before any persistent PRAGMA.  In particular, opening a v4
                # file as v5 must be a byte-for-byte, side-effect-free rejection.
                database._initialize_or_validate()

                ensure_audit_schema(database)
            connection.execute(f"PRAGMA journal_mode = {'WAL' if wal else 'DELETE'}")
            connection.execute("PRAGMA synchronous = FULL")
            if not existing:
                database._initialize_or_validate()

                ensure_audit_schema(database)
        except BaseException:
            connection.close()
            raise
        return database

    @property
    def connection(self) -> sqlite3.Connection:
        if self._connection is None:
            raise RuntimeError("database is closed")
        return self._connection

    @property
    def is_open(self) -> bool:
        return self._connection is not None

    @property
    def schema_version(self) -> int:
        row = self.connection.execute(
            "SELECT version FROM sdk_schema_migrations ORDER BY version DESC LIMIT 1"
        ).fetchone()
        if row is None:
            raise RuntimeError("SDK schema version is missing")
        return int(row[0])

    @property
    def foreign_keys_enabled(self) -> bool:
        return bool(self.connection.execute("PRAGMA foreign_keys").fetchone()[0])

    @property
    def audit_schema_version(self) -> int:

        validate_audit_schema(self.connection)
        return int(self.connection.execute("SELECT version FROM sdk_audit_schema").fetchone()[0])

    @property
    def journal_mode(self) -> str:
        return str(self.connection.execute("PRAGMA journal_mode").fetchone()[0])

    def table_names(self) -> set[str]:
        return {
            str(row[0])
            for row in self.connection.execute(
                "SELECT name FROM sqlite_schema WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
            )
        }

    def column_names(self, table: str) -> set[str]:
        if table not in self.table_names():
            raise KeyError(table)
        return {
            str(row[1])
            for row in self.connection.execute(
                f'PRAGMA table_info("{table.replace(chr(34), chr(34) * 2)}")'
            )
        }

    @contextmanager
    def audit_reader(self):
        """Own a thread-local read-only connection, without initialization or PRAGMAs."""

        if not self.is_open:
            raise RunAuditUnavailable("audit_store_unavailable")
        try:
            connection = sqlite3.connect(
                self.path.as_uri() + "?mode=ro", uri=True, isolation_level=None, timeout=5.0
            )
        except sqlite3.DatabaseError:
            raise RunAuditUnavailable("audit_store_unavailable") from None
        connection.row_factory = sqlite3.Row
        reader = Database(self.path, connection, content_root=self.content_root)
        try:
            if reader.schema_version not in (SCHEMA_VERSION, ARP_SCHEMA_VERSION):
                raise RunAuditUnavailable("audit_source_schema_unavailable")

            validate_audit_schema(connection)
            yield reader
        except sqlite3.DatabaseError:
            raise RunAuditUnavailable("audit_store_unavailable") from None
        finally:
            # Database.close checkpoints WAL; a read-only worker must not do that.
            connection.close()
            reader._connection = None

    @contextmanager
    def transaction(self, *, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        if self._transaction_active:
            raise RuntimeError("nested transaction is forbidden")
        connection = self.connection
        connection.execute("BEGIN" if read_only else "BEGIN IMMEDIATE")
        self._transaction_active = True
        try:
            yield connection
        except BaseException:
            connection.rollback()
            raise
        else:
            connection.commit()
        finally:
            self._transaction_active = False

    def integrity_check(self) -> tuple[str, ...]:
        return tuple(str(row[0]) for row in self.connection.execute("PRAGMA integrity_check"))

    def foreign_key_violations(self) -> tuple[tuple[object, ...], ...]:
        return tuple(tuple(row) for row in self.connection.execute("PRAGMA foreign_key_check"))

    def close(self) -> None:
        connection = self._connection
        if connection is None:
            return
        if self._transaction_active:
            connection.rollback()
            self._transaction_active = False
        if self.journal_mode == "wal":
            connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        connection.close()
        self._connection = None

    def __enter__(self) -> Database:
        if not self.is_open:
            raise RuntimeError("database is closed")
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def _initialize_or_validate(self) -> None:
        connection = self.connection
        tables = {
            str(row[0])
            for row in connection.execute("SELECT name FROM sqlite_schema WHERE type = 'table'")
        }
        if "sdk_schema_migrations" not in tables:
            non_internal = {name for name in tables if not name.startswith("sqlite_")}
            if non_internal:
                raise RuntimeError("database is not an empty Simple Harness SDK database")
            migration = fresh_descriptor()
            script = (
                "BEGIN IMMEDIATE;\n"
                "CREATE TABLE sdk_schema_migrations ("
                "version INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE, "
                "checksum TEXT NOT NULL CHECK(length(checksum) = 64), "
                "applied_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP"
                ") STRICT;\n"
                + migration.sql
                + "\nINSERT INTO sdk_schema_migrations(version, name, checksum) VALUES ("
                + f"{migration.version}, '{migration.name}', '{migration.checksum}'"
                + ");\nCOMMIT;"
            )
            try:
                connection.executescript(script)
            except BaseException:
                if connection.in_transaction:
                    connection.rollback()
                raise
        _validate_descriptor(connection)
        if self.integrity_check() != ("ok",) or self.foreign_key_violations():
            raise RuntimeError("SDK execution database failed integrity validation")

    def _has_schema_descriptor(self) -> bool:
        return (
            self.connection.execute(
                "SELECT 1 FROM sqlite_schema WHERE type='table' AND name='sdk_schema_migrations'"
            ).fetchone()
            is not None
        )


__all__ = ("Database", "ExecutionSchemaIncompatible")
