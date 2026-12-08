# SPDX-License-Identifier: Apache-2.0
"""按实际请求和存储编号核对上下文、检索及准入事实。"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from simple_harness.agents import AgentConfig, AgentTurnState, build_agent_runtime
from simple_harness.agents.config import config_hash
from simple_harness.agents.context import ContextPolicy, UpperBoundTokenizer
from simple_harness.agents.ports import AgentRuntimePorts, AllowAllAuthorization
from tests.agents.provider_fixture import MODEL, ScriptedProvider

_AGENT_FIXTURES = Path(__file__).resolve().parents[2] / "agents"


def test_journal_request_names_its_config_summary_and_has_no_recall(tmp_path):
    async def case():
        provider = ScriptedProvider(["ok"] * 4)
        config = AgentConfig(name="worker", instructions="answer", model_profile_ref="chat")
        ports = AgentRuntimePorts(
            database_path=str(tmp_path / "agent.db"),
            provider=provider,
            owner_id="audit",
            model=MODEL,
            authorization=AllowAllAuthorization(),
            tokenizer=UpperBoundTokenizer(),
            context_policy=ContextPolicy(max_input_tokens=350),
        )
        async with build_agent_runtime(ports) as runtime:
            agent = await runtime.create(config, creation_key="worker")
            for n in range(4):
                result = await agent.ask("word " * 45 + str(n), input_id=str(n), timeout=5)
                assert result.state is AgentTurnState.COMMITTED
            conn = runtime.uow.database.connection
            for request in provider.requests:
                row = conn.execute(
                    "SELECT s.summary_id,s.recall_ref,m.summary_json,b.config_json,b.config_hash "
                    "FROM provider_invocations i JOIN base_agent_context_selections_v1 s "
                    "ON s.provider_request_id=i.request_id AND s.turn_id=i.engine_turn_id "
                    "JOIN base_agent_bindings_v1 b ON b.agent_id=s.agent_id AND b.run_id=i.run_id "
                    "LEFT JOIN base_agent_session_summaries_v1 m ON m.summary_id=s.summary_id "
                    "WHERE i.request_id=?",
                    (request.request_id.value,),
                ).fetchone()
                assert row is not None
                assert json.loads(row[3]) == config.to_json() and row[4] == config_hash(config)
                assert row[1] is None
                summary = [m.content for m in request.messages if m.metadata.get("derived")]
                if summary:
                    assert row[0] and [json.loads(row[2])["text"]] == summary
                else:
                    assert row[0] is None
            assert any(m.metadata.get("derived") for m in provider.requests[-1].messages)

    asyncio.run(case())


def test_native_recall_traverses_exact_request_to_skips_ranked_hits_and_sent_chunks(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(_AGENT_FIXTURES))
    from tests.agents.arp.arp_fixture import build, trusted_caller

    async def case():
        prompts = (
            ["   "] + [f"blue whale code phrase number {n}" for n in range(8)] + ["blue whale?"]
        )
        provider = ScriptedProvider(["ok"] * len(prompts))
        runtime = build(
            tmp_path,
            provider,
            input_limit=72,
            max_output=16,
            policy_overrides=dict(
                max_context_tokens=72,
                output_reserve_tokens=16,
                safety_reserve_tokens=2,
                tool_headroom_tokens=2,
                recent_min_tokens=12,
                recall_max_tokens=24,
                fixed_soft_max_tokens=32,
            ),
        )
        async with runtime:
            agent = await runtime.create(
                AgentConfig(name="w", instructions="answer", model_profile_ref="p"),
                creation_key="native",
                caller=trusted_caller(),
            )
            for index, prompt in enumerate(prompts):
                receipt = await agent.submit(prompt, input_id=str(index))
                result = await agent.wait_turn(receipt.turn_id, timeout=10)
                assert result.state is AgentTurnState.COMMITTED
            conn = runtime.uow.database.connection
            for request in (provider.requests[0], provider.requests[-1]):
                row = conn.execute(
                    "SELECT c.manifest_json, r.result_json FROM provider_invocations i "
                    "JOIN arp_context_requests c ON c.original_request_key=i.request_id "
                    "AND c.turn_id=i.engine_turn_id JOIN arp_context_recalls r ON "
                    "r.recall_key=json_extract(c.manifest_json,'$.retrieval_receipt_ref.id') "
                    "WHERE i.request_id=?",
                    (request.request_id.value,),
                ).fetchone()
                assert row is not None
                manifest, recall = map(json.loads, row)
                hits = recall["candidate_items"]
                selected = set(manifest["recalled_chunk_ids"])
                if request is provider.requests[0]:
                    assert recall["skip_code"] == "EMPTY_QUERY" and not hits and not selected
                else:
                    assert selected and selected < {item["chunk_id"] for item in hits}
                    assert all(item["rank_ordinal"] > 0 for item in hits)
                    wire = "\n".join(str(m.content) for m in request.messages)
                    for item in hits:
                        assert (f'chunk="{item["chunk_id"]}"' in wire) == (
                            item["chunk_id"] in selected
                        )

    asyncio.run(case())


def _budget_audit_world(tmp_path):
    from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork

    db = Database.open(tmp_path / "execution.db")
    uow = SqliteExecutionUnitOfWork(db)
    uow.create_with_start_snapshot(
        execution_session_id="s",
        run_id="r",
        request_id="root",
        profile_key="agent.general",
        driver_kind="react",
        snapshot={"schema_version": 1},
        event_id="created",
        now=1,
    )
    _, lease = uow.claim_runtime_activation(
        run_id="r", owner_id="owner", namespace="runtime.kernel", now=2, lease_ttl_seconds=99
    )
    return db, uow, lease


def test_physical_charge_uses_frozen_actual_model_and_reported_usage(tmp_path):
    import asyncio
    import json

    from simple_harness.contracts import Message, RequestId, RunId
    from simple_harness.execution.budget import BudgetPolicy, FrozenPriceEstimator
    from simple_harness.execution.dispatch import ProviderInvocationCoordinator
    from simple_harness.providers import (
        CancelToken,
        ProviderRequest,
        ProviderResponse,
        ProviderTarget,
        ProviderUsage,
    )

    class Relay:
        target = ProviderTarget("fixture", "main", "sku", "local", "fixture")

        async def invoke(self, request, *, cancel):
            number = int(request.request_id.value)
            return ProviderResponse(
                request.request_id,
                Message("assistant", "ok"),
                model="backup" if number in (2, 4) else "main",
                usage=ProviderUsage(3, 5, 8) if number <= 2 else None,
            )

    db, uow, lease = _budget_audit_world(tmp_path)
    with db:
        coordinator = ProviderInvocationCoordinator(
            uow=uow,
            provider=Relay(),
            budget_policy=BudgetPolicy(refuse_on_unknown=False),
            estimator=FrozenPriceEstimator("sheet", "sku", 500001, 300001),
            clock=lambda: 3,
        )
        for number in range(1, 5):
            request = ProviderRequest(
                RequestId(str(number)), (Message("user", "hi"),), max_output_tokens=11
            )
            asyncio.run(
                coordinator.invoke(RunId("r"), request, cancel=CancelToken(), execution_lease=lease)
            )
        rows = db.connection.execute(
            "SELECT a.cost_json, i.estimator_digest, i.invocation_id, a.attempt_id "
            "FROM provider_attempts a "
            "JOIN provider_invocations i USING(invocation_id) ORDER BY attempt_id"
        ).fetchall()
        # 该调用由独立 Run 直接发起；四个物理尝试均可从 Run 根定位。
        assert (
            db.connection.execute(
                "SELECT count(*) FROM provider_invocations i "
                "JOIN provider_attempts a USING(invocation_id) "
                "WHERE i.run_id=? AND i.engine_turn_id IS NULL",
                ("r",),
            ).fetchone()[0]
            == 4
        )
        known, other_model, missing_usage, _ = [json.loads(row[0]) for row in rows]
        assert known["amount_micros"] == 4
        assert known["pricing_key"] == "sku" and known["snapshot_id"] == "sheet"
        assert known["snapshot_digest"] == rows[0][1]
        assert known["source"] == "sdk_frozen_price"
        assert other_model["amount_micros"] is None and other_model["reason"] == "model_mismatch"
        assert missing_usage["amount_micros"] is None and missing_usage["reason"] == "usage_unknown"
        # 迟到回执补上 token，费用仍由同一物理模型与冻结价的身份决定。
        from simple_harness.providers import (
            ProviderAccountingIdentity,
            ProviderAccountingObservation,
            ProviderAccountingState,
        )

        for row, amount in zip(rows[2:], (4, None), strict=True):
            original = uow.read_provider_invocation(row[2])
            receipt = uow.record_provider_accounting(
                original,
                observation=ProviderAccountingObservation(
                    ProviderAccountingState.KNOWN,
                    ProviderAccountingIdentity.from_record(original),
                    "late",
                    ProviderUsage(3, 5, 8),
                ),
                now=4,
            )
            assert receipt["physical_attempt_id"] == row[3]
            assert receipt["cost"]["amount_micros"] == amount
            effective = uow.read_effective_provider_invocation(row[2])
            assert effective.budget_charge.amount_micros == amount


def test_local_admission_records_one_transition_per_wait_and_pre_handoff_denial(
    tmp_path, monkeypatch
):
    import asyncio
    from contextlib import nullcontext
    from types import SimpleNamespace

    import pytest

    from simple_harness.contracts import Message, RequestId, RunId
    from simple_harness.execution.budget import BudgetCharge, BudgetPolicy
    from simple_harness.execution.provider_admission import (
        LocalProviderAdmission,
        ProviderAdmissionDenied,
    )
    from simple_harness.execution.provider_invocations import (
        ProviderInvocationRecord,
        provider_invocation_id,
        provider_request_fingerprint,
    )
    from simple_harness.providers import CancelToken, ProviderRequest, ProviderTarget

    db, uow, lease = _budget_audit_world(tmp_path)
    with db:
        gate = LocalProviderAdmission(1, lambda *_: nullcontext())
        target = ProviderTarget("fixture", "model", "sku", "local", "fixture")
        # 除 Agent 权属外走原准入、数据库与 semaphore，精确控制排队顺序。
        monkeypatch.setattr(
            type(uow), "read_agent_binding_for_run", lambda *_: SimpleNamespace(agent_id="agent")
        )
        monkeypatch.setattr(
            type(uow),
            "read_open_agent_turn",
            lambda *_: SimpleNamespace(agent_id="agent", turn_id="turn"),
        )
        monkeypatch.setattr(type(uow), "read_agent_turn_cancel", lambda *_: None)

        async def acquire(number, cancel):
            request = ProviderRequest(
                RequestId(str(number)), (Message("user", "hi"),), max_output_tokens=13
            )
            record = ProviderInvocationRecord.claimed(
                invocation_id=provider_invocation_id(RunId("r"), request.request_id),
                run_id=RunId("r"),
                request_id=request.request_id,
                request_fingerprint=provider_request_fingerprint(request),
                target=target,
                estimator_snapshot=None,
                estimator_digest=None,
                reservation=BudgetCharge.unknown(),
                claimed_at=3,
                request_ref=uow.store_provider_request(request),
            )
            uow.claim_provider_invocation(
                record, budget_policy=BudgetPolicy(refuse_on_unknown=False), execution_lease=lease
            )
            return await gate.acquire(
                request=request, record=record, cancel=cancel, uow=uow, execution_lease=lease
            )

        async def run():
            cancel = CancelToken()
            first = await acquire(1, cancel)
            second = asyncio.create_task(acquire(2, cancel))
            await asyncio.sleep(0)
            assert gate.waiting_for_slot(agent_id="agent", turn_id="turn")
            gate.observe(first, record=None)
            gate.observe(await second, record=None)
            cancel.cancel()
            with pytest.raises(ProviderAdmissionDenied):
                await acquire(3, cancel)

        asyncio.run(run())
        rows = db.connection.execute(
            "SELECT i.request_id, d.state, reason, output_ceiling "
            "FROM provider_admission_decisions d JOIN provider_invocations i USING(invocation_id) "
            "WHERE gate='local' ORDER BY seq"
        ).fetchall()
        assert [tuple(row) for row in rows] == [
            ("1", "granted", "slot_available", 13),
            ("2", "wait_started", "slot_busy", 13),
            ("2", "granted", "slot_available", 13),
            ("3", "denied", "cancelled", 13),
        ]


def test_reservation_refusal_survives_outer_rollback(tmp_path):
    import pytest

    from agent_orchestrator.contracts import Budget
    from agent_orchestrator.governance.budgets import BudgetExhausted, BudgetLedger
    from agent_orchestrator.storage.store import Store

    store = Store.open(tmp_path / "task.db")
    try:
        ledger = BudgetLedger(store)
        with pytest.raises(BudgetExhausted), store.transaction():
            ledger.open_account(
                account_id="global",
                scope="global",
                parent_id=None,
                mission_id="global",
                limits=Budget(max_tokens=7),
            )
            with store.transaction():
                ledger.reserve(
                    account_id="global",
                    mission_id="mission",
                    subject_id="step",
                    tokens=8,
                    counts_attempt=False,
                )
        assert ledger.reservation("step") is None
        (row,) = store.connection.execute(
            "SELECT mission_id,subject_id,dimension,requested,remaining "
            "FROM budget_reservation_denials"
        )
        assert tuple(row) == ("mission", "step", "tokens", 8, 7)
    finally:
        store.close()


def test_sdk_hard_cap_denial_points_to_run_before_an_invocation_exists(tmp_path):
    import asyncio

    from simple_harness.contracts import Message, RequestId, RunId
    from simple_harness.execution.budget import (
        BudgetExceededError,
        BudgetPolicy,
        FrozenPriceEstimator,
    )
    from simple_harness.execution.dispatch import ProviderInvocationCoordinator
    from simple_harness.providers import CancelToken, ProviderRequest, ProviderTarget

    class Relay:
        target = ProviderTarget("fixture", "main", "sku", "local", "fixture")

        async def invoke(self, request, *, cancel):
            raise AssertionError("unapproved handoff")

    db, uow, lease = _budget_audit_world(tmp_path)
    with db:
        coordinator = ProviderInvocationCoordinator(
            uow=uow,
            provider=Relay(),
            budget_policy=BudgetPolicy(hard_cap_micros=7),
            estimator=FrozenPriceEstimator("sheet", "sku", 0, 1_000_000),
            clock=lambda: 3,
        )
        request = ProviderRequest(RequestId("one"), (Message("user", "hi"),), max_output_tokens=8)
        with pytest.raises(BudgetExceededError):
            asyncio.run(
                coordinator.invoke(RunId("r"), request, cancel=CancelToken(), execution_lease=lease)
            )
        assert not db.connection.execute("SELECT 1 FROM provider_invocations").fetchall()
        (row,) = db.connection.execute(
            "SELECT run_id, state, reason, requested, remaining FROM provider_admission_decisions"
        )
        assert tuple(row) == ("r", "denied", "provider_budget_exceeded", 8, 7)


def test_capacity_expiry_keeps_the_wait_boundary_without_handoff(tmp_path):
    import os

    from simple_harness.contracts import Message, RequestId, RunId
    from simple_harness.execution.budget import BudgetPolicy
    from simple_harness.execution.deployment_capacity import CapacityProvider, DeploymentCapacity
    from simple_harness.execution.dispatch import ProviderInvocationCoordinator
    from simple_harness.execution.provider_admission import ProviderAdmissionDenied
    from simple_harness.execution.shared_capacity import CapacityLedger
    from simple_harness.providers import CancelToken, ProviderRequest
    from tests.integration.provider_ledger_fakes import RecordingProvider

    db, uow, lease = _budget_audit_world(tmp_path)
    with db:
        capacity = DeploymentCapacity(
            CapacityLedger(tmp_path / "capacity.db", pool_id="p", max_slots=1, max_tokens=30),
            estimate=lambda _: 14,
            wait_seconds=0.08,
        )
        held = capacity.ledger.enqueue("other", weight=20, owner="test", pid=os.getpid())
        assert capacity.ledger.try_acquire(held)
        physical = RecordingProvider()
        coordinator = ProviderInvocationCoordinator(
            uow=uow,
            provider=CapacityProvider(physical, capacity),
            budget_policy=BudgetPolicy(refuse_on_unknown=False),
            clock=lambda: 3,
        )
        request = ProviderRequest(
            RequestId("queued"), (Message("user", "hi"),), max_output_tokens=11
        )
        try:
            with pytest.raises(ProviderAdmissionDenied):
                asyncio.run(
                    coordinator.invoke(
                        RunId("r"), request, cancel=CancelToken(), execution_lease=lease
                    )
                )
        finally:
            capacity.ledger.finish(held, known_terminal=True)
        assert physical.calls == 0
        rows = db.connection.execute(
            "SELECT d.state,d.reason,d.requested,d.output_ceiling,i.handoff_attempt "
            "FROM provider_invocations i JOIN provider_admission_decisions d USING(invocation_id) "
            "WHERE d.gate='deployment_capacity' ORDER BY seq"
        )
        assert [tuple(r) for r in rows] == [
            ("wait_started", "slot_busy", 14, 11, 0),
            ("expired", "capacity_wait_timeout", 14, 11, 0),
        ]

        capacity.estimate = lambda _: 31
        second = ProviderRequest(RequestId("oversized"), request.messages, max_output_tokens=11)
        with pytest.raises(ProviderAdmissionDenied):
            asyncio.run(
                coordinator.invoke(RunId("r"), second, cancel=CancelToken(), execution_lease=lease)
            )
        last = db.connection.execute(
            "SELECT state,reason,requested,remaining FROM provider_admission_decisions "
            "WHERE gate='deployment_capacity' ORDER BY seq DESC LIMIT 1"
        ).fetchone()
        assert tuple(last) == ("denied", "capacity_tokens_exceeded", 31, 30)


@pytest.mark.parametrize("reported", [None, "relay-other", "main"])
@pytest.mark.parametrize("invalid", [False, True])
def test_logical_amount_requires_the_same_wire_price_evidence(tmp_path, reported, invalid):
    import httpx

    from simple_harness.contracts import Message, RequestId, RunId
    from simple_harness.execution.budget import BudgetPolicy, FrozenPriceEstimator
    from simple_harness.execution.dispatch import ProviderInvocationCoordinator
    from simple_harness.providers import (
        CancelToken,
        OpenAICompatibleProvider,
        ProviderProtocolError,
        ProviderRequest,
        Secret,
    )

    async def run():
        # 真实解析器把缺失和登记过的别名归一到主名称；错误载荷仍带真实 usage。
        reply = {
            "choices": [] if invalid else [{"message": {"content": "ok"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 5, "total_tokens": 8},
        }
        if reported is not None:
            reply["model"] = reported
        db, uow, lease = _budget_audit_world(tmp_path)
        with db:
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(lambda _: httpx.Response(200, json=reply))
            ) as client:
                provider = OpenAICompatibleProvider(
                    client,
                    "https://example.test/v1",
                    "main",
                    Secret("fixture"),
                    pricing_key="sku",
                    response_model_aliases=("relay-other",),
                )
                coordinator = ProviderInvocationCoordinator(
                    uow=uow,
                    provider=provider,
                    budget_policy=BudgetPolicy(refuse_on_unknown=False),
                    estimator=FrozenPriceEstimator("sheet", "sku", 500001, 300001),
                    clock=lambda: 3,
                )
                request = ProviderRequest(
                    RequestId("one"), (Message("user", "hi"),), max_output_tokens=11
                )
                call = coordinator.invoke(
                    RunId("r"), request, cancel=CancelToken(), execution_lease=lease
                )
                if invalid:
                    with pytest.raises(ProviderProtocolError):
                        await call
                else:
                    await call
            (row,) = db.connection.execute(
                "SELECT i.state, json_extract(i.usage_json,'$.budget.amount_micros'), "
                "json_extract(a.cost_json,'$.amount_micros') "
                "FROM provider_invocations i JOIN provider_attempts a USING(invocation_id)"
            )
            expected = 4 if reported == "main" else None
            assert tuple(row) == ("failed" if invalid else "succeeded", expected, expected)

    asyncio.run(run())
