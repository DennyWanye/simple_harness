# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import replace

import pytest

from simple_harness.contracts import CallId, RequestId, RunId, canonical_json
from simple_harness.contracts.json import thaw_json
from simple_harness.contracts.messages import ContentBlock, Message
from simple_harness.execution.budget import BudgetCharge, BudgetPolicy
from simple_harness.execution.content_store import RequestIntegrityError
from simple_harness.execution.dispatch import ProviderInvocationConflictError
from simple_harness.execution.provider_invocations import (
    ProviderInvocationRecord,
    provider_invocation_id,
    provider_request_fingerprint,
    provider_request_from_json,
    provider_request_json,
    provider_response_from_json,
    provider_response_json,
)
from simple_harness.execution.request_envelope import read_request_envelope, store_request_envelope
from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork
from simple_harness.providers import (
    ProviderRequest,
    ProviderResponse,
    ProviderTarget,
    ProviderToolCall,
    ProviderToolSpec,
)
from simple_harness.providers.base import PROVIDER_REASONING_KEY
from simple_harness.runtime.termination import TerminationState


def request_for(text):
    repeated = Message("user", text)
    return ProviderRequest(
        RequestId("turn-1"),
        (
            Message("system", "first"),
            repeated,
            Message("system", "second"),
            Message(
                "assistant",
                (ContentBlock("text", {"text": "", "extra": None}),),
                metadata={
                    PROVIDER_REASONING_KEY: "思考原文\n",
                    "provider_tool_calls": [
                        {
                            "id": "c",
                            "function": {"name": "lookup", "arguments": '{"key":"original"}'},
                        }
                    ],
                },
            ),
            Message("tool", "result", call_id=CallId("c")),
            repeated,
            repeated,
        ),
        tools=(ProviderToolSpec("lookup", "desc", {"type": "object"}),),
        max_output_tokens=123,
    )


def test_schema_and_old_database_rejection(tmp_path):
    path = tmp_path / "execution.db"
    with Database.open(path) as db:
        assert db.schema_version == 12
        assert {"request_objects", "request_envelopes"} <= db.table_names()
        assert "request_ref" in db.column_names("provider_invocations")
        assert "request_json" not in db.column_names("provider_invocations")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE sdk_schema_migrations SET version=10")
    before = path.read_bytes()
    with pytest.raises(RuntimeError, match="new data root"):
        Database.open(path, wal=True)
    assert path.read_bytes() == before


def test_restart_before_claim_and_shared_objects(tmp_path):
    path = tmp_path / "execution.db"
    request = request_for("重复" * 40000)
    expected = provider_request_json(request)
    fingerprint = hashlib.sha256(canonical_json(expected).encode()).hexdigest()
    with Database.open(path) as db:
        uow = SqliteExecutionUnitOfWork(db)
        ref = uow.store_provider_request(request)
        state = TerminationState(
            started_at=1,
            provider_request_id=request.request_id.value,
            provider_request_ref=ref,
            provider_request_fingerprint=fingerprint,
        )
        payload = state.to_json()
        assert payload["provider_request_ref"] == ref and "provider_request_snapshot" not in payload
        assert "重复" not in canonical_json(payload)
        assert db.connection.execute("SELECT count(*) FROM provider_invocations").fetchone()[0] == 0
    with Database.open(path) as db:
        uow = SqliteExecutionUnitOfWork(db)
        assert uow.read_provider_request(ref, fingerprint) == expected
        count = db.connection.execute("SELECT count(*) FROM request_objects").fetchone()[0]
        next_request = replace(
            request,
            request_id=RequestId("turn-2"),
            messages=(*request.messages, Message("user", "new")),
        )
        assert uow.store_provider_request(next_request) != ref
        assert (
            db.connection.execute("SELECT count(*) FROM request_objects").fetchone()[0] == count + 1
        )
        manifest = json.loads(
            db.connection.execute(
                "SELECT manifest_json FROM request_envelopes WHERE request_ref=?", (ref,)
            ).fetchone()[0]
        )
        entries = manifest["messages"]
        assert [m["position"] for m in entries] == list(range(len(request.messages)))
        assert [m["role"] for m in entries] == [m.role for m in request.messages]
        assert entries[1]["ref"] == entries[-2]["ref"] == entries[-1]["ref"]
        blobs = [p for p in (tmp_path / "content").rglob("*") if p.is_file()]
        assert len(blobs) == 1
        original = blobs[0].read_bytes()
        blobs[0].write_bytes(b"!" + original[1:])
        with pytest.raises(ValueError, match="integrity"):
            uow.read_provider_request(ref, fingerprint)
        blobs[0].unlink()
        with pytest.raises(ValueError, match="integrity"):
            uow.read_provider_request(ref, fingerprint)


def test_claim_host_projection_and_replay_drift(tmp_path):
    with Database.open(tmp_path / "execution.db") as db:
        uow = SqliteExecutionUnitOfWork(db)
        run = RunId("r")
        uow.create_with_start_snapshot(
            execution_session_id="s",
            run_id=run.value,
            request_id="root",
            profile_key="agent.general",
            driver_kind="react",
            snapshot={"schema_version": 1},
            event_id="created",
            now=1,
        )
        _, lease = uow.claim_runtime_activation(
            run_id=run.value, owner_id="o", namespace="runtime.kernel", now=2, lease_ttl_seconds=100
        )

        def claim(request, engine_turn_id="engine-turn"):
            record = ProviderInvocationRecord.claimed(
                invocation_id=provider_invocation_id(run, request.request_id),
                run_id=run,
                request_id=request.request_id,
                request_ref=uow.store_provider_request(request),
                request_fingerprint=provider_request_fingerprint(request),
                target=ProviderTarget("p", "m", "p:m", "local", "p"),
                estimator_snapshot=None,
                estimator_digest=None,
                reservation=BudgetCharge.unknown(),
                claimed_at=3,
                engine_turn_id=engine_turn_id,
            )
            return uow.claim_provider_invocation(
                record, execution_lease=lease, budget_policy=BudgetPolicy(refuse_on_unknown=False)
            )

        request = request_for("original")
        record = claim(request)
        assert record.request_ref != record.request_fingerprint
        assert record.request_max_output_tokens == 123
        assert record.request_json is not None
        decoded = provider_request_from_json(record.request_id, thaw_json(record.request_json))
        assert (
            provider_request_fingerprint(decoded)
            == record.request_fingerprint
            == provider_request_fingerprint(request)
        )
        assert provider_request_json(decoded) == provider_request_json(request)
        with pytest.raises(TypeError):
            record.request_json["messages"] = []
        handed = uow.hand_off_provider_invocation(
            record.invocation_id,
            expected_version=record.version,
            handed_off_at=4,
            execution_lease=lease,
        )
        response = ProviderResponse(
            request.request_id,
            Message("assistant", ""),
            tool_calls=(ProviderToolCall(CallId("c"), "lookup", {"key": "original"}),),
        )
        uow.settle_provider_invocation(
            handed.settle_succeeded(
                response_json=provider_response_json(response),
                usage_json={"usage": None, "budget": BudgetCharge.unknown().to_json()},
                at=5,
                expected_version=handed.version,
            ),
            expected_version=handed.version,
        )
        parent = uow.read_provider_invocation(record.invocation_id)
        assert parent.engine_turn_id == "engine-turn"
        assert parent.state.value == "succeeded" and parent.version == 3
        assert parent.response_json is not None and parent.request_json is not None
        call = provider_response_from_json(thaw_json(parent.response_json)).tool_calls[0]
        assert call.call_id.value == "c" and thaw_json(call.arguments) == {"key": "original"}
        reconstructed = provider_request_from_json(
            parent.request_id, thaw_json(parent.request_json)
        )
        assert provider_request_fingerprint(reconstructed) == parent.request_fingerprint
        assert claim(request).invocation_id == record.invocation_id
        with pytest.raises(ProviderInvocationConflictError):
            claim(request, engine_turn_id="other-turn")
        with pytest.raises(ProviderInvocationConflictError):
            claim(request_for("changed"))
        # 主键和指纹仍然匹配时，重放也必须检查已提交的正文。
        db.connection.execute("DELETE FROM request_objects WHERE kind='tool_schema'")
        assert record.request_max_output_tokens == 123
        with pytest.raises(RequestIntegrityError):
            uow.store_provider_request(request)
        with pytest.raises(RequestIntegrityError):
            uow.claim_provider_invocation(
                record, execution_lease=lease, budget_policy=BudgetPolicy(refuse_on_unknown=False)
            )


def test_host_rejects_unmarked_or_wrong_generation_before_lock(tmp_path):
    import asyncio

    from agent_orchestrator.host.host import HostUnavailable, OrchestrationHost

    for root, name, value in (
        (tmp_path / "old", "orchestrator.db", b"old root"),
        (tmp_path / "wrong", ".simple-harness-root.json", b'{"version":0}'),
    ):
        root.mkdir()
        (root / name).write_bytes(value)
        with pytest.raises(HostUnavailable, match="new data root"):
            asyncio.run(OrchestrationHost.open(root, principal="local"))
        assert list(root.iterdir()) == [root / name]
        assert (root / name).read_bytes() == value


def test_projection_identity_and_wire_field_presence(tmp_path):
    body = {
        "model": "m",
        "messages": [{"role": "system", "content": None}, {"role": "assistant", "tool_calls": []}],
        "tools": None,
        "stream_options": {"include_usage": True},
        "thinking": {"type": "enabled"},
    }
    fingerprint = hashlib.sha256(canonical_json(body).encode()).hexdigest()
    with Database.open(tmp_path / "execution.db") as db:
        private = store_request_envelope(db, body, protocol="wire", projection="execution")
        count = db.connection.execute("SELECT count(*) FROM request_objects").fetchone()[0]
        audit = store_request_envelope(db, body, protocol="wire", projection="audit")
        assert private != audit
        assert db.connection.execute("SELECT count(*) FROM request_objects").fetchone()[0] == count
        assert (
            read_request_envelope(db, audit, fingerprint, protocol="wire", projection="audit")
            == body
        )
        with pytest.raises(RequestIntegrityError):
            read_request_envelope(db, private, fingerprint, protocol="wire", projection="audit")
        redacted = dict(
            body, messages=[body["messages"][0], {"role": "assistant", "content": "***"}]
        )
        masked = store_request_envelope(db, redacted, protocol="wire", projection="audit")
        assert masked != audit
        assert (
            db.connection.execute("SELECT count(*) FROM request_objects").fetchone()[0] == count + 1
        )


def test_content_threshold_and_failed_file_publish(tmp_path, monkeypatch):
    from simple_harness.execution import content_store

    with Database.open(tmp_path / "execution.db") as db:
        # 字符串规范 JSON 的一对引号占两个字节。
        with db.transaction():
            ref = content_store.put_object(db, "metadata", "x" * (65536 - 2))
        assert (
            db.connection.execute(
                "SELECT length(inline_bytes) FROM request_objects WHERE object_ref=?", (ref,)
            ).fetchone()[0]
            == 65536
        )

        def fail_replace(*args):
            raise OSError("failed publish")

        with monkeypatch.context() as patch:
            patch.setattr(content_store.os, "replace", fail_replace)
            with pytest.raises(OSError, match="failed publish"):
                SqliteExecutionUnitOfWork(db).store_provider_request(request_for("x" * 65536))
        assert db.connection.execute("SELECT count(*) FROM request_envelopes").fetchone()[0] == 0
        assert db.connection.execute("SELECT count(*) FROM request_objects").fetchone()[0] == 1
        assert not any(p.is_file() for p in db.content_root.rglob("*"))
        with db.transaction():
            large = content_store.put_object(db, "metadata", "x" * (65536 - 1))
        assert (
            db.connection.execute(
                "SELECT inline_bytes FROM request_objects WHERE object_ref=?", (large,)
            ).fetchone()[0]
            is None
        )
        assert content_store.read_object(db, "metadata", large) == "x" * (65536 - 1)


def test_new_root_generation_is_stable_and_store_uses_host_content(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from agent_orchestrator.storage.data_root import open_data_root

    root = tmp_path / "host"
    with ThreadPoolExecutor(max_workers=4) as pool:
        generations = set(pool.map(open_data_root, (root,) * 8))
    assert generations == {open_data_root(root)}
    assert open_data_root(tmp_path / "another") not in generations
    chat = root / "sessions" / "s" / "chat"
    chat.mkdir(parents=True)
    with Database.open(chat / "execution.db", content_root=root / "content") as database:
        with database.audit_reader() as reader:
            assert reader.content_root == root / "content"


def test_old_offline_migrations_cannot_stamp_a_new_descriptor(tmp_path):
    from simple_harness.execution.sqlite.base_agent.migration import migrate_execution_to_v10
    from simple_harness.execution.sqlite.database import ExecutionSchemaIncompatible
    from simple_harness.execution.sqlite.migrations.execution_v3_to_v4 import (
        LegacyIdentityBinding,
        LegacyIdentityMap,
        migrate_execution_v3_to_v4,
    )
    from simple_harness.execution.sqlite.migrations.execution_v5_to_v6 import (
        migrate_execution_v5_to_v6,
    )
    from simple_harness.runtime.agent_memory import AgentIdentity

    identities = LegacyIdentityMap(
        (LegacyIdentityBinding("local", "s", AgentIdentity("deployment", "home", "local", "s")),)
    )
    source, backup = tmp_path / "old.db", tmp_path / "backup.db"
    source.write_bytes(b"old snapshot")
    for migrate, options in (
        (migrate_execution_v3_to_v4, {"identity_map": identities}),
        (migrate_execution_v5_to_v6, {}),
        (migrate_execution_to_v10, {}),
    ):
        with pytest.raises(ExecutionSchemaIncompatible, match="new data root"):
            migrate(source, backup_path=backup, **options)
        assert source.read_bytes() == b"old snapshot"
        assert list(tmp_path.iterdir()) == [source]


def test_database_rejects_redirected_content_and_unrelated_root_before_creation(tmp_path):
    from simple_harness.execution.sqlite.storage import ExecutionStorageError

    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "content").symlink_to(outside)
    for content in (root / "content", outside / "content"):
        with pytest.raises(ExecutionStorageError):
            Database.open(root / "execution.db", content_root=content)
        assert not (root / "execution.db").exists()
        assert not list(outside.iterdir())


def test_retry_after_rename_confirms_directories_and_rejects_redirected_content(
    tmp_path, monkeypatch
):
    from simple_harness.execution import content_store

    with Database.open(tmp_path / "execution.db") as db:
        request = request_for("x" * 65536)
        uow = SqliteExecutionUnitOfWork(db)
        with monkeypatch.context() as patch:

            def fail_sync(*args):
                raise OSError("directory sync failed")

            patch.setattr(content_store, "_sync_directory", fail_sync)
            with pytest.raises(OSError, match="directory sync"):
                uow.store_provider_request(request)
        assert db.connection.execute("SELECT count(*) FROM request_objects").fetchone()[0] == 0
        blobs = [path for path in db.content_root.rglob("*") if path.is_file()]
        assert len(blobs) == 1
        synced = []
        real_sync = content_store._sync_directory

        def sync(directory):
            real_sync(directory)
            synced.append(directory)

        monkeypatch.setattr(content_store, "_sync_directory", sync)
        ref = uow.store_provider_request(request)
        assert blobs[0].parent in synced
        outside = tmp_path / "moved-content"
        blobs[0].parent.rename(outside)
        blobs[0].parent.symlink_to(outside, target_is_directory=True)
        with pytest.raises(RequestIntegrityError):
            uow.read_provider_request(ref, provider_request_fingerprint(request))


def test_host_task_and_session_pools_bind_content_to_the_same_new_root(tmp_path):
    import asyncio

    from agent_orchestrator.host import ModelConfig, OrchestrationHost, Principal

    async def case():
        root = tmp_path / "host"
        host = await OrchestrationHost.open(
            root,
            principal=Principal("owner", "owner"),
            model=ModelConfig(
                base_url="https://provider.invalid/v1",
                model="model",
                api_key="fixture",
                thinking="disabled",
            ),
            require_acceptance=False,
        )
        try:
            session = await host.open_session("audit")
            uows = [pool.runtime.uow for pool in host.orchestrator.assembled.pools.values()]
            uows.append(session._chat._pool().runtime.uow)
            request = request_for("池" * 65536)
            refs = []
            for uow in uows:
                assert uow.database.content_root == root / "content"
                refs.append(uow.store_provider_request(request))
            assert len(set(refs)) == len(uows) >= 2
            assert len(list((root / "content").iterdir())) == len(uows)
            with pytest.raises(RequestIntegrityError):
                uows[-1].read_provider_request(refs[0], provider_request_fingerprint(request))
        finally:
            await host.close()

    asyncio.run(case())


def test_existing_large_object_write_never_reads_blob(tmp_path, monkeypatch):
    from simple_harness.execution import content_store

    value = "历史消息" * 65536
    with Database.open(tmp_path / "execution.db") as db:
        with db.transaction():
            expected = content_store.put_object(db, "message", value)

        def unexpected_read(*args):
            pytest.fail("复用大对象时重新读取了文件")

        with db.transaction():
            monkeypatch.setattr(content_store, "_read_blob", unexpected_read)
            assert content_store.put_object(db, "message", value) == expected
