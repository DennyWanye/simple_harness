# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""原生执行池独有的表必须原子启用，重开后仍可核验完整性。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from simple_harness.agents.arp.errors import ArpError
from simple_harness.agents.arp.migration import (
    apply_ddl,
    assert_runtime_sqlite_pragmas,
    enable_arp_schema,
    partition_ddl,
)
from simple_harness.execution.sqlite import schema
from simple_harness.execution.sqlite.database import Database, ExecutionSchemaIncompatible


def _rows(path: Path) -> list[tuple[int, str, str]]:
    connection = sqlite3.connect(path)
    try:
        return [
            (int(r[0]), str(r[1]), str(r[2]))
            for r in connection.execute(
                "SELECT version,name,checksum FROM sdk_schema_migrations ORDER BY version"
            )
        ]
    finally:
        connection.close()


def _tables(path: Path) -> set[str]:
    connection = sqlite3.connect(path)
    try:
        return {
            str(r[0])
            for r in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")
        }
    finally:
        connection.close()


def test_fresh_database_enables_arp_once(tmp_path: Path) -> None:
    path = tmp_path / "execution.sqlite3"
    with Database.open(path) as database:
        assert database.schema_version == schema.SCHEMA_VERSION
        first = enable_arp_schema(database)
        assert (first.from_version, first.to_version, first.applied_now) == (12, 13, True)
        assert first.prior_descriptor_hash == schema.fresh_descriptor().checksum
        assert first.new_descriptor_hash == schema.arp_descriptor().checksum
    assert [r[0] for r in _rows(path)] == [12, 13]
    assert {"arp_profiles", "arp_agent_sessions", "arp_context_recalls", "arp_jobs"} <= _tables(
        path
    )
    with Database.open(path) as database:
        second = enable_arp_schema(database)
        assert (
            second.applied_now is False and second.new_descriptor_hash == first.new_descriptor_hash
        )
        assert database.schema_version == schema.ARP_SCHEMA_VERSION
        assert database.connection.execute("PRAGMA recursive_triggers").fetchone()[0] == 1


def test_only_native_profile_creates_arp_tables() -> None:
    fresh = schema.fresh_descriptor()
    assert (fresh.version, fresh.name) == (12, "0012_fresh")
    arp = schema.arp_descriptor()
    assert arp.version == 13
    assert "CREATE TABLE arp_profiles" in arp.sql and "arp_" not in fresh.sql
    assert "BEGIN" not in arp.sql.upper().split("TRIGGER")[0]


def test_enable_rolls_back_and_refuses_partial_schema(tmp_path: Path, monkeypatch) -> None:
    from simple_harness.agents.arp import migration

    path = tmp_path / "execution.sqlite3"
    with Database.open(path) as database:

        def interrupt(connection, ddl):
            connection.execute("CREATE TABLE arp_profiles(x)")
            raise OSError("interrupted after first table")

        with monkeypatch.context() as patch:
            patch.setattr(migration, "apply_ddl", interrupt)
            with pytest.raises(OSError, match="interrupted"):
                enable_arp_schema(database)
        assert database.schema_version == 12 and "arp_profiles" not in database.table_names()

        database.connection.execute("CREATE TABLE arp_profiles(x)")
        with pytest.raises(ExecutionSchemaIncompatible, match="partial"):
            enable_arp_schema(database)
    assert [r[0] for r in _rows(path)] == [12]
    assert "arp_agent_sessions" not in _tables(path)


def test_tampered_arp_checksum_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "execution.sqlite3"
    with Database.open(path) as database:
        enable_arp_schema(database)
        database.connection.execute(
            "UPDATE sdk_schema_migrations SET checksum=? WHERE version=?",
            ("f" * 64, schema.ARP_SCHEMA_VERSION),
        )
        with pytest.raises(ExecutionSchemaIncompatible):
            enable_arp_schema(database)
    with pytest.raises(ExecutionSchemaIncompatible):
        Database.open(path)


def test_triggers_enforce_initial_states_and_no_replace(tmp_path: Path) -> None:
    path = tmp_path / "execution.sqlite3"
    with Database.open(path) as database:
        enable_arp_schema(database)
    connection = sqlite3.connect(path, isolation_level=None)
    assert_runtime_sqlite_pragmas(connection)
    connection.execute("BEGIN")
    connection.execute("INSERT INTO arp_profiles VALUES('p',1,?,'{}','{}')", ("1" * 64,))
    with pytest.raises(sqlite3.IntegrityError, match="identity already exists"):
        connection.execute("INSERT INTO arp_profiles VALUES('p',1,?,'{}','{}')", ("2" * 64,))
    with pytest.raises(sqlite3.IntegrityError, match="immutable arp_profiles"):
        connection.execute("UPDATE arp_profiles SET body_json='{\"a\":1}'")
    with pytest.raises(sqlite3.IntegrityError, match="retention permit required"):
        connection.execute("DELETE FROM arp_profiles")
    with pytest.raises(sqlite3.IntegrityError, match="creation intent must start prepared"):
        connection.execute(
            "INSERT INTO arp_creation_intents VALUES('i','o','k',?,'a','r','{}','BOUND',1,'{}')",
            ("3" * 64,),
        )
    connection.execute("ROLLBACK")
    connection.close()


def test_partition_ddl_applies_on_a_fresh_file(tmp_path: Path) -> None:
    connection = sqlite3.connect(tmp_path / "index.sqlite3", isolation_level=None)
    assert_runtime_sqlite_pragmas(connection)
    connection.execute("BEGIN")
    count = apply_ddl(connection, partition_ddl())
    connection.execute("COMMIT")
    assert count > 20
    names = {
        str(r[0]) for r in connection.execute("SELECT name FROM sqlite_schema WHERE type='table'")
    }
    assert {"session_partition", "index_generations", "session_chunks", "session_vectors"} <= names
    assert "session_words" in names and "session_trigrams" in names  # FTS5 virtual tables
    connection.close()


def test_pragmas_must_be_set_outside_a_transaction() -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute("BEGIN")
    with pytest.raises(ArpError) as info:
        assert_runtime_sqlite_pragmas(connection)
    assert info.value.code == "SQL_PRAGMA_UNSUPPORTED"
    connection.execute("ROLLBACK")
    with pytest.raises(RuntimeError):
        apply_ddl(connection, "CREATE TABLE t(x);")
