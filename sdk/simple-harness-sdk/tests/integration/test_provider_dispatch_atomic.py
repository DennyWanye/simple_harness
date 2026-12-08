# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio

import pytest

from simple_harness.contracts import RequestId, RunId
from simple_harness.contracts.messages import Message, MessageRole
from simple_harness.execution.budget import BudgetPolicy, FrozenPriceEstimator
from simple_harness.execution.dispatch import ProviderInvocationCoordinator
from simple_harness.execution.provider_invocations import ProviderInvocationState
from simple_harness.execution.uow import ExecutionLease
from simple_harness.providers import (
    CancelToken,
    ProviderRequest,
    ProviderResponse,
)

from .provider_ledger_fakes import FakeProviderInvocationUnitOfWork, RecordingProvider

LEASE = ExecutionLease("run-1", "runtime.kernel", "test-owner", 1, 100.0)


def _request(request_id: str = "request-1") -> ProviderRequest:
    return ProviderRequest(
        request_id=RequestId(request_id),
        messages=(Message(role=MessageRole.USER, content="hello"),),
        max_output_tokens=100,
    )


def _coordinator(uow, provider, *, output_rate: int = 2_000_000):
    provider.uow = uow
    return ProviderInvocationCoordinator(
        uow=uow,
        provider=provider,
        budget_policy=BudgetPolicy(hard_cap_micros=50_000, refuse_on_unknown=True),
        estimator=FrozenPriceEstimator(
            snapshot_id="prices-1",
            pricing_key="model-1",
            input_micros_per_million_tokens=1_000_000,
            output_micros_per_million_tokens=output_rate,
            fixed_request_overhead_tokens=10,
            per_message_overhead_tokens=4,
            per_tool_overhead_tokens=8,
        ),
        clock=lambda: 10.0,
    )


def test_claim_and_handoff_are_durable_before_exactly_one_provider_call() -> None:
    uow = FakeProviderInvocationUnitOfWork()
    provider = RecordingProvider()

    async def exercise() -> ProviderResponse:
        return await _coordinator(uow, provider).invoke(
            RunId("run-1"), _request(), cancel=CancelToken(), execution_lease=LEASE
        )

    result = asyncio.run(exercise())
    assert result.message.content == "ok"
    assert provider.calls == 1
    assert uow.operations[:3] == ["claim", "hand_off", "provider_call"]
    assert next(iter(uow.records.values())).state is ProviderInvocationState.SUCCEEDED


def test_concurrent_same_invocation_only_one_cas_winner_calls_provider() -> None:
    uow = FakeProviderInvocationUnitOfWork()
    release = asyncio.Event()
    provider = RecordingProvider(release=release)

    async def exercise() -> None:
        first = asyncio.create_task(
            _coordinator(uow, provider).invoke(
                RunId("run-1"), _request(), cancel=CancelToken(), execution_lease=LEASE
            )
        )
        await provider.entered.wait()
        with pytest.raises(Exception, match="already handed off"):
            await _coordinator(uow, provider).invoke(
                RunId("run-1"), _request(), cancel=CancelToken(), execution_lease=LEASE
            )
        release.set()
        await first

    asyncio.run(exercise())
    assert provider.calls == 1


def test_completed_same_invocation_returns_durable_result_without_replay() -> None:
    uow = FakeProviderInvocationUnitOfWork()
    provider = RecordingProvider()

    async def exercise() -> tuple[ProviderResponse, ProviderResponse]:
        coordinator = _coordinator(uow, provider)
        first = await coordinator.invoke(
            RunId("run-1"), _request(), cancel=CancelToken(), execution_lease=LEASE
        )
        second = await coordinator.invoke(
            RunId("run-1"), _request(), cancel=CancelToken(), execution_lease=LEASE
        )
        return first, second

    first, second = asyncio.run(exercise())
    assert first == second
    assert provider.calls == 1


def test_same_logical_call_with_different_target_has_one_row_and_zero_second_transport() -> None:
    uow = FakeProviderInvocationUnitOfWork()
    release = asyncio.Event()
    first_provider = RecordingProvider(release=release)
    second_provider = RecordingProvider(
        endpoint_identity="https://different.invalid/v1/chat/completions"
    )

    async def exercise() -> None:
        first = asyncio.create_task(
            _coordinator(uow, first_provider).invoke(
                RunId("run-1"), _request(), cancel=CancelToken(), execution_lease=LEASE
            )
        )
        await first_provider.entered.wait()
        with pytest.raises(Exception, match="identity conflict"):
            await _coordinator(uow, second_provider).invoke(
                RunId("run-1"), _request(), cancel=CancelToken(), execution_lease=LEASE
            )
        release.set()
        await first

    asyncio.run(exercise())
    assert len(uow.records) == 1
    assert first_provider.calls == 1
    assert second_provider.calls == 0


def test_same_logical_call_with_different_estimator_has_zero_second_transport() -> None:
    uow = FakeProviderInvocationUnitOfWork()
    release = asyncio.Event()
    provider = RecordingProvider(release=release)

    async def exercise() -> None:
        first = asyncio.create_task(
            _coordinator(uow, provider).invoke(
                RunId("run-1"), _request(), cancel=CancelToken(), execution_lease=LEASE
            )
        )
        await provider.entered.wait()
        with pytest.raises(Exception, match="identity conflict"):
            await _coordinator(uow, provider, output_rate=9_000_000).invoke(
                RunId("run-1"), _request(), cancel=CancelToken(), execution_lease=LEASE
            )
        release.set()
        await first

    asyncio.run(exercise())
    assert len(uow.records) == 1
    assert provider.calls == 1


def _sqlite_handoff(uow):
    uow.create_with_start_snapshot(
        execution_session_id="s",
        run_id="run-1",
        request_id="root",
        profile_key="agent.general",
        driver_kind="react",
        snapshot={"schema_version": 1},
        event_id="created",
        now=1.0,
    )
    _, lease = uow.claim_runtime_activation(
        run_id="run-1",
        owner_id="owner",
        namespace="runtime.kernel",
        now=2.0,
        lease_ttl_seconds=100.0,
    )
    record = asyncio.run(
        _coordinator(uow, RecordingProvider()).prepare_claim(
            RunId("run-1"), _request(), execution_lease=lease, engine_turn_id="turn"
        )
    )
    return uow.hand_off_provider_invocation(
        record.invocation_id,
        expected_version=record.version,
        handed_off_at=10.0,
        execution_lease=lease,
    )


def test_sqlite_attempt_concurrent_start_and_atomic_finish(tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    from simple_harness.execution.content_store import read_object
    from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork
    from simple_harness.execution.uow import UnitOfWorkConflict

    path = tmp_path / "execution.db"
    with Database.open(path, wal=True) as db:
        uow = SqliteExecutionUnitOfWork(db)
        handed = _sqlite_handoff(uow)

        def start_from_another_connection(_):
            with Database.open(path, wal=True) as writer:
                return SqliteExecutionUnitOfWork(writer).start_provider_attempt(
                    handed.invocation_id,
                    handed.handoff_attempt,
                    requested_model="m",
                    target={"model": "m"},
                    visibility="sdk_boundary",
                    sdk_body={"messages": [{"role": "user", "content": "hi"}]},
                )

        with ThreadPoolExecutor(max_workers=2) as pool:
            ids = list(pool.map(start_from_another_connection, range(2)))
        assert ids[0] != ids[1]
        rows = db.connection.execute(
            "SELECT physical_ordinal,status,usage_json FROM provider_attempts ORDER BY 1"
        ).fetchall()
        assert [tuple(row) for row in rows] == [(1, "started", None), (2, "started", None)]
        uow.finish_provider_attempt(ids[0], content={"body": "ok", "redaction_rules": []})
        with pytest.raises(UnitOfWorkConflict):
            uow.finish_provider_attempt(
                ids[0], content={"body": "replaced", "redaction_rules": []}, error="fail"
            )
        row = db.connection.execute(
            "SELECT status,content_ref,error_ref FROM provider_attempts WHERE attempt_id=?",
            (ids[0],),
        ).fetchone()
        assert row["status"] == "succeeded" and row["error_ref"] is None
        assert read_object(db, "attempt_content", row["content_ref"]) == {
            "body": "ok",
            "redaction_rules": [],
        }
        assert (
            db.connection.execute(
                "SELECT count(*) FROM request_objects "
                "WHERE kind IN ('attempt_content','attempt_error')"
            ).fetchone()[0]
            == 1
        )


@pytest.mark.parametrize("reconcile", [False, True], ids=["settlement", "reconciliation"])
def test_sqlite_response_object_failure_cannot_publish_a_partial_response(tmp_path, reconcile):
    import json
    import sqlite3

    from simple_harness.contracts import thaw_json
    from simple_harness.execution.budget import BudgetCharge
    from simple_harness.execution.provider_invocations import provider_response_json
    from simple_harness.execution.recovery import ResolutionOutcome
    from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork

    with Database.open(tmp_path / "execution.db") as db:
        uow = SqliteExecutionUnitOfWork(db)
        record = _sqlite_handoff(uow)
        expanded = provider_response_json(
            ProviderResponse(
                record.request_id,
                Message(MessageRole.ASSISTANT, "body-canary"),
                reasoning_content="reasoning-canary",
            )
        )
        if reconcile:
            record = uow.settle_provider_invocation(
                record.settle_unknown(error_code="timeout", at=12, expected_version=record.version),
                expected_version=record.version,
            )

        def persist(snapshot):
            if reconcile:
                return uow.record_provider_reconciliation(
                    record,
                    outcome=ResolutionOutcome.COMPLETED,
                    response_json=snapshot,
                    usage_json={},
                    budget_charge=BudgetCharge.unknown(),
                    evidence_ref="confirmed",
                    now=15,
                )
            return uow.settle_provider_invocation(
                record.settle_succeeded(
                    response_json=snapshot,
                    usage_json={"budget": BudgetCharge.unknown().to_json()},
                    at=15,
                    expected_version=record.version,
                ),
                expected_version=record.version,
            )

        db.connection.execute(
            "CREATE TEMP TRIGGER fail_reasoning BEFORE INSERT ON request_objects "
            "WHEN NEW.kind='attempt_reasoning' BEGIN SELECT RAISE(ABORT,'CAS fault'); END"
        )
        with pytest.raises(sqlite3.IntegrityError, match="CAS fault"):
            persist(expanded)
        assert uow.read_provider_invocation(record.invocation_id) == record
        assert (
            db.connection.execute("SELECT count(*) FROM reconciliation_resolutions").fetchone()[0]
            == 0
        )
        assert (
            db.connection.execute(
                "SELECT count(*) FROM request_objects "
                "WHERE kind IN ('attempt_reasoning','attempt_content')"
            ).fetchone()[0]
            == 0
        )
        db.connection.execute("DROP TRIGGER fail_reasoning")
        saved = persist(expanded)
        stored = thaw_json(saved.response_snapshot)
        assert "body-canary" not in json.dumps(stored)
        assert "reasoning-canary" not in json.dumps(stored)
        assert uow.read_provider_response_snapshot(stored) == expanded
        assert uow.store_provider_response_snapshot(expanded) == stored
        with pytest.raises(ValueError):
            uow.store_provider_response_snapshot({**stored, "reasoning_ref": "0" * 64})
        with pytest.raises(sqlite3.IntegrityError):
            db.connection.execute(
                "UPDATE provider_invocations SET response_json=json_set(response_json,"
                "'$.reasoning_ref',?) WHERE invocation_id=?",
                ("0" * 64, record.invocation_id),
            )
        if reconcile:
            assert persist(expanded) == saved
            payload = json.loads(
                db.connection.execute(
                    "SELECT payload_json FROM reconciliation_resolutions"
                ).fetchone()[0]
            )
            assert payload["response"] == stored


def test_host_can_decode_and_verify_frozen_response_without_private_replay(tmp_path, monkeypatch):
    from simple_harness.contracts import CallId, thaw_json
    from simple_harness.execution import response_objects
    from simple_harness.execution.audit import audit_hash
    from simple_harness.execution.budget import BudgetCharge
    from simple_harness.execution.provider_invocations import (
        provider_response_from_json,
        provider_response_json,
    )
    from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork
    from simple_harness.providers import ProviderToolCall
    from simple_harness.providers.base import (
        ProviderContinuationCapability,
        ProviderContinuationMode,
    )

    with Database.open(tmp_path / "execution.db") as db:
        uow = SqliteExecutionUnitOfWork(db)
        handed = _sqlite_handoff(uow)
        expanded = provider_response_json(
            ProviderResponse(
                handed.request_id,
                Message("assistant", "reply"),
                tool_calls=(ProviderToolCall(CallId("call"), "lookup", {"q": "A"}),),
                reasoning_content="Bearer raw-secret-token",
            ),
            capability=ProviderContinuationCapability(ProviderContinuationMode.REASONING_REPLAY),
        )
        assert expanded["continuation"]["reasoning_content"] == "Bearer raw-secret-token"
        uow.settle_provider_invocation(
            handed.settle_succeeded(
                response_json=expanded,
                usage_json={"budget": BudgetCharge.unknown().to_json()},
                at=12,
                expected_version=handed.version,
            ),
            expected_version=handed.version,
        )
        reads = []
        read_object = response_objects.read_object

        def public_read(database, kind, ref):
            reads.append(kind)
            assert not kind.startswith("private_")
            return read_object(database, kind, ref)

        monkeypatch.setattr(response_objects, "read_object", public_read)
        [head] = [
            item
            for item in uow.read_run_operation_audit(handed.run_id).operations
            if item.kind == "provider" and item.record_type == "head"
        ]
        record = uow.read_provider_invocation(handed.invocation_id)
        assert reads == []
        raw = thaw_json(record.response_json)
        decoded = provider_response_from_json(raw)
        assert audit_hash(raw) == head.result_hash
        assert decoded.message.content == "reply" and decoded.private_reasoning_content is None
        assert decoded.tool_calls[0].call_id.value == "call"
        assert thaw_json(decoded.tool_calls[0].arguments) == {"q": "A"}
        assert "raw-secret-token" not in decoded.reasoning_content
        assert record.response_json is record.response_json
        assert reads == ["attempt_content", "attempt_reasoning"]
