# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""原生执行池必须在新执行库上原子启用专用表，再开始恢复或受理请求。"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from importlib import resources

from simple_harness.execution.sqlite.database import Database, ExecutionSchemaIncompatible
from simple_harness.execution.sqlite.schema import (
    ARP_SCHEMA_VERSION,
    SCHEMA_VERSION,
    accepted_descriptor_rows,
    arp_descriptor,
    fresh_descriptor,
)

from .errors import ArpError
from .rules import sql_statements


@dataclass(frozen=True, slots=True)
class ExecutionArpUpgradeReceipt:
    from_version: int
    to_version: int
    prior_descriptor_hash: str
    new_descriptor_hash: str
    applied_now: bool


def assert_runtime_sqlite_pragmas(connection: sqlite3.Connection) -> None:
    """Set and read back the PRAGMAs every ARP writer connection needs (§11)."""

    if connection.in_transaction:
        raise ArpError("SQL_PRAGMA_UNSUPPORTED", "PRAGMAs must be set outside a transaction")
    connection.execute("PRAGMA foreign_keys = ON")
    connection.execute("PRAGMA recursive_triggers = ON")
    if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
        raise ArpError("SQL_PRAGMA_UNSUPPORTED", "foreign_keys")
    if connection.execute("PRAGMA recursive_triggers").fetchone()[0] != 1:
        raise ArpError("SQL_PRAGMA_UNSUPPORTED", "recursive_triggers")


def apply_ddl(connection: sqlite3.Connection, ddl: str) -> int:
    """Execute a DDL script statement by statement inside the caller's transaction."""

    if not connection.in_transaction:
        raise RuntimeError("apply_ddl requires the caller's open transaction")
    count = 0
    for statement in sql_statements(ddl):
        connection.execute(statement)
        count += 1
    return count


def partition_ddl() -> str:
    return resources.files(__package__).joinpath("sql/session_partition_v2.sql").read_text("utf-8")


def _descriptor_rows(connection: sqlite3.Connection) -> tuple[tuple[int, str, str], ...]:
    return tuple(
        (int(r[0]), str(r[1]), str(r[2]))
        for r in connection.execute(
            "SELECT version,name,checksum FROM sdk_schema_migrations ORDER BY version"
        )
    )


def enable_arp_schema(database: Database) -> ExecutionArpUpgradeReceipt:
    """复用已经校验新根的连接，专用表和版本描述符必须一起提交。"""

    descriptor = arp_descriptor()
    with database.transaction() as writer:
        try:
            rows = _descriptor_rows(writer)
        except sqlite3.DatabaseError as error:
            raise ExecutionSchemaIncompatible("execution_arp_upgrade_source_unavailable") from error
        if rows not in accepted_descriptor_rows():
            raise ExecutionSchemaIncompatible("execution schema requires a new data root")
        if rows[-1][0] == ARP_SCHEMA_VERSION:
            if rows[-1] != (descriptor.version, descriptor.name, descriptor.checksum):
                raise ExecutionSchemaIncompatible("execution_arp_upgrade_checksum_differs")
            return ExecutionArpUpgradeReceipt(
                SCHEMA_VERSION, ARP_SCHEMA_VERSION, rows[-2][2], descriptor.checksum, False
            )
        if rows[-1][0] != SCHEMA_VERSION or rows[-1][2] != fresh_descriptor().checksum:
            raise ExecutionSchemaIncompatible("execution schema requires a new data root")
        tables = {
            str(r[0]) for r in writer.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        }
        if any(name.startswith("arp_") for name in tables):
            raise ExecutionSchemaIncompatible("execution_arp_upgrade_partial_library")
        apply_ddl(writer, descriptor.sql)
        writer.execute(
            "INSERT INTO sdk_schema_migrations(version,name,checksum) VALUES (?,?,?)",
            (descriptor.version, descriptor.name, descriptor.checksum),
        )
        if [tuple(r) for r in writer.execute("PRAGMA integrity_check")] != [("ok",)] or list(
            writer.execute("PRAGMA foreign_key_check")
        ):
            raise ExecutionSchemaIncompatible("execution_arp_upgrade_integrity_failed")
        return ExecutionArpUpgradeReceipt(
            SCHEMA_VERSION, ARP_SCHEMA_VERSION, rows[-1][2], descriptor.checksum, True
        )


__all__ = (
    "ExecutionArpUpgradeReceipt",
    "apply_ddl",
    "assert_runtime_sqlite_pragmas",
    "enable_arp_schema",
    "partition_ddl",
)
