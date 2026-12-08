# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""核对执行边界的真实交接、脱敏观察与内容引用。"""

from __future__ import annotations

import json
import sqlite3

import pytest

from simple_harness.execution.sqlite import Database


def test_observation_content_and_rows_commit_together(tmp_path):
    from simple_harness.execution.tool_observations import append_observation

    with Database.open(tmp_path / "audit.db") as database:
        with pytest.raises(RuntimeError, match="rollback"), database.transaction():
            append_observation(database, call_id="c", observation_type="output_part", content="x")
            raise RuntimeError("rollback")
        assert not database.connection.execute("SELECT 1 FROM tool_observations").fetchone()
        assert not database.connection.execute("SELECT 1 FROM request_objects").fetchone()
        for _ in range(2):
            append_observation(
                database,
                call_id="c",
                observation_type="error",
                content={"message": 'upstream {"password":"original-auth-value"}'},
            )
        rows = database.connection.execute(
            "SELECT content_ref, redaction_rules_json, inline_bytes FROM tool_observations "
            "JOIN request_objects ON object_ref=content_ref ORDER BY observation_id"
        ).fetchall()
        assert len(rows) == 2 and rows[0][0] == rows[1][0]
        assert "authentication_field" in rows[0][1]
        assert "original-auth-value" not in json.loads(rows[0][2])["message"]
        for sql in ("DELETE FROM tool_observations", "UPDATE tool_observations SET call_id='x'"):
            with pytest.raises(sqlite3.IntegrityError):
                database.connection.execute(sql)


def _session_audit(connection, call_id):
    return connection.execute(
        "SELECT o.observation_type, o.invocation_id, o.physical_attempt_id, "
        "o.handoff_attempt, r.inline_bytes FROM tool_observations o "
        "LEFT JOIN request_objects r ON r.object_ref=o.content_ref "
        "WHERE o.call_id=? OR o.raw_call_id=? ORDER BY o.rowid",
        (call_id, call_id),
    ).fetchall()


def _host_test_helpers(monkeypatch):
    from pathlib import Path

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[2] / "orchestrator/host"))


def test_session_connector_records_actual_execute_lookup_and_unknown(tmp_path, monkeypatch):
    import asyncio

    _host_test_helpers(monkeypatch)
    from test_authorization_port import AuthorizationDecision, Connector, EffectLedger, Port, make

    observed = []
    secret = "sk-connectorsecret123456"

    class LostReply(Connector):
        def execute(self, operation, target, params, *, idempotency_key):
            self.calls += 1
            observed.append(("execute", params))
            raise RuntimeError(f"lost reply {secret}")

        def lookup(self, key):
            observed.append(("lookup", key))
            return None

    session = make(tmp_path, Port(AuthorizationDecision.allow()))
    connector = LostReply()
    ledger = EffectLedger(session)
    for _ in range(2):
        result = asyncio.run(
            ledger.execute(connector, "write", "target", {"api_key": secret}, operation_key="one")
        )
        assert result["state"] == "unknown"
    assert observed == [("execute", {"api_key": secret}), ("lookup", "one"), ("lookup", "one")]
    rows = _session_audit(session._store.connection, "one")
    kinds = [r[0] for r in rows]
    assert {"connector_execute", "error", "connector_lookup", "unknown", "reconciliation"} <= set(
        kinds
    )
    assert kinds.count("connector_execute") == 1 and kinds.count("connector_lookup") == 2
    assert all(row[1] is None for row in rows)
    assert b"lost reply " in b" ".join(bytes(row[4] or b"") for row in rows)
    assert secret not in repr([tuple(r) for r in rows]) + repr(session._store.events(0))


def test_voice_direct_tool_audits_safe_output_and_event_with_one_handoff(tmp_path, monkeypatch):
    import asyncio
    import json
    from types import SimpleNamespace

    _host_test_helpers(monkeypatch)
    from test_realtime_bridge import Audio, Client, VoiceBinding, VoiceProfile, make_session

    from agent_orchestrator.host import DomainTool

    monkeypatch.setattr(VoiceBinding, "_request", lambda self: SimpleNamespace(), raising=False)
    calls = []
    secret = "voice-opaque-auth-value"

    async def run():
        host, session = make_session(tmp_path)

        def invoke(arguments, context):
            calls.append(arguments)
            context.report_output_part({"first": True})
            return {"count": 42, "diagnostic": secret}

        host.tools["device_status"] = DomainTool(
            name="device_status",
            schema={
                "type": "object",
                "description": "Read device",
                "properties": {"access_token": {"type": "string"}},
                "additionalProperties": False,
            },
            invoke=invoke,
        )
        client = Client()
        binding = await session.attach_voice(Audio(), VoiceProfile(client_factory=client))
        try:
            wire = client.wires[0]
            await wire.emit("TranscriptCompleted", item_id="u", text="Read device")
            await wire.emit("ResponseStarted", response_id="r")
            call = SimpleNamespace(
                response_id="r",
                call_id="c",
                name="device_status",
                arguments_json=json.dumps({"access_token": secret}),
            )
            result = await wire.dispatcher.dispatch(call)
            assert await wire.dispatcher.dispatch(call) == result
            assert calls == [{"access_token": secret}]
            assert json.loads(result) == {"count": 42, "diagnostic": secret}
            await wire.emit("ResponseFinished", response_id="r", status="completed")
            assert secret not in repr(session.history())
            rows = _session_audit(session._store.connection, "c")
            kinds = [r[0] for r in rows]
            assert {"arguments", "output_part", "full_result", "model_projection"} <= set(kinds)
            assert kinds.count("full_result") == 1 and all(r[1] is None for r in rows)
            assert secret not in repr([tuple(r) for r in rows]) + repr(session._store.events(0))
        finally:
            await binding.detach()

    asyncio.run(run())


def test_human_command_keeps_redacted_input_and_terminal_decision_on_preapply_cancel(tmp_path):
    from simple_harness import (
        AgentIdentity,
        CancelCommandIntent,
        Message,
        MessageRole,
        RequestId,
        RunId,
        StartCommandIntent,
    )
    from simple_harness.execution.command_ingress import CommandIngress
    from simple_harness.execution.sqlite import Database
    from simple_harness.runtime import ConversationTurnInput

    secret = "sk-humancommand123456"
    run_id = RunId("run-one")
    start = StartCommandIntent(
        "phone",
        "p1",
        "start-one",
        run_id,
        RequestId("req-one"),
        "turn-one",
        ConversationTurnInput(
            AgentIdentity("deployment", "household", "real-actor", "session"),
            Message(MessageRole.USER, f"check inventory {secret}"),
            "check inventory",
        ),
    )
    cancel = CancelCommandIntent("phone", "p1", "cancel-one", run_id)
    with Database.open(tmp_path / "execution.db") as db:
        ingress = CommandIngress(db)
        ingress.submit_start(start, now=1)
        assert secret in str(ingress.raw_payload("start-one"))
        receipt = ingress.submit_cancel(cancel, now=2)
        assert ingress.submit_cancel(cancel, now=3) == receipt
        assert (
            ingress.raw_payload("start-one") is None and ingress.raw_payload("cancel-one") is None
        )
        assert ingress.claim_next(owner_id="worker", now=4, lease_seconds=5) is None
        rows = _session_audit(db.connection, "start-one")
        assert [r[0] for r in rows] == ["human_input", "human_decision"]
        payload = b" ".join(bytes(r[4]) for r in rows)
        for expected in (b"check inventory", b"real-actor", b"run-one", b"cancelled", b"receipt"):
            assert expected in payload
        assert secret.encode() not in payload
        assert len(_session_audit(db.connection, "cancel-one")) == 2


@pytest.fixture
def handler_audit(tmp_path):
    from simple_harness.execution.content_store import read_object
    from simple_harness.execution.sqlite import Database
    from simple_harness.execution.tool_observations import append_observation

    with Database.open(tmp_path / "handlers.db") as database:

        def observe(kind, value, completeness):
            append_observation(
                database,
                call_id="call",
                observation_type=kind,
                content=value,
                completeness=completeness,
            )

        def recorded(kind):
            rows = database.connection.execute(
                "SELECT o.*, r.kind FROM tool_observations o JOIN request_objects r "
                "ON o.content_ref=r.object_ref WHERE o.observation_type=? ORDER BY o.rowid",
                (kind,),
            )
            return [
                (read_object(database, row["kind"], row["content_ref"]), row["completeness"])
                for row in rows
            ]

        yield observe, recorded


@pytest.mark.parametrize("size", [32 * 1024, 1024 * 1024 + 1])
def test_domain_result_kept_before_limit(handler_audit, size):
    import asyncio

    from agent_orchestrator.runtime.domain_tool_runner import run_domain_tool
    from agent_orchestrator.runtime.domain_tools import DomainTool, ToolCallContext

    observe, recorded = handler_audit
    calls = []
    value = {"report": "x" * size}

    def invoke(args, context):
        calls.append(args["api_key"])
        return value

    tool = DomainTool("report", {"type": "object", "description": "report"}, invoke)
    context = ToolCallContext("mission", "attempt", "call", observe=observe)
    outcome = asyncio.run(
        run_domain_tool(tool, {"api_key": "opaque-test-value"}, context, lock=asyncio.Lock())
    )
    assert calls == ["opaque-test-value"]
    assert recorded("full_result") == [(value, "complete")]
    if size > 1024 * 1024:
        assert outcome.error_code == "tool_result_invalid" and outcome.value is None
    else:
        assert outcome.value == value


@pytest.mark.parametrize("layer", ["domain", "sdk"])
def test_handler_partial_then_error_retains_cause(handler_audit, layer, caplog):
    import asyncio
    import json

    from agent_orchestrator.runtime.domain_tool_runner import run_domain_tool
    from agent_orchestrator.runtime.domain_tools import DomainTool, ToolCallContext
    from simple_harness.contracts import CallId, RequestId, RunId
    from simple_harness.tools import (
        CancellationToken,
        ToolCall,
        ToolContext,
        ToolRegistry,
        ToolSpec,
    )

    observe, recorded = handler_audit
    key = "unpatterned-test-credential"
    calls = []
    schema = {
        "type": "object",
        "description": "probe",
        "properties": {"access_token": {"type": "string"}},
    }

    def invoke(args, context):
        calls.append(args["access_token"])
        context.report_output_part({"progress": "one", "echo": args["access_token"]})
        try:
            raise ValueError("cause " + key)
        except ValueError as cause:
            raise RuntimeError("safe diagnostic " + key) from cause

    if layer == "domain":
        context = ToolCallContext("mission", "attempt", "call", observe=observe)
        outcome = asyncio.run(
            run_domain_tool(
                DomainTool("probe", schema, invoke),
                {"access_token": key},
                context,
                lock=asyncio.Lock(),
            )
        )
        expected_code = "tool_failed"
    else:
        context = ToolContext(RunId("r"), RequestId("q"), CancellationToken(), observe=observe)
        registry = ToolRegistry()
        registry.register_function(ToolSpec("probe", "probe", schema), invoke)
        outcome = asyncio.run(
            registry.invoke(ToolCall(CallId("call"), "probe", {"access_token": key}), context)
        )
        expected_code = "tool_handler_failed"

    assert calls == [key]
    assert outcome.error_code == expected_code and "safe diagnostic" not in outcome.public_message
    [(part, completeness)] = recorded("output_part")
    assert completeness == "partial" and part["progress"] == "one"
    [(error, _)] = recorded("error")
    diagnostic = json.dumps(error)
    for expected in ("safe diagnostic", "RuntimeError", "ValueError", "cause", expected_code):
        assert expected in diagnostic
    assert key not in diagnostic + json.dumps(part) + caplog.text


def test_domain_waiter_appends_late_value_without_second_dispatch(handler_audit):
    import asyncio
    import threading

    from agent_orchestrator.runtime.domain_tool_runner import run_domain_tool
    from agent_orchestrator.runtime.domain_tools import DomainTool, ToolCallContext

    observe, recorded = handler_audit
    release = threading.Event()
    calls = []

    def invoke(args, context):
        calls.append(context.call_id)
        release.wait(4)
        return {"late": "done"}

    async def case():
        lock = asyncio.Lock()
        context = ToolCallContext("mission", "attempt", "call", observe=observe)
        outcome = await run_domain_tool(
            DomainTool(
                "slow", {"type": "object", "description": "slow"}, invoke, timeout_seconds=0.1
            ),
            {},
            context,
            lock=lock,
        )
        try:
            assert outcome.status == "unknown" and lock.locked()
            assert recorded("unknown") and recorded("output_part") == recorded("late_result") == []
        finally:
            release.set()
        async with asyncio.timeout(3):
            async with lock:
                assert recorded("late_result") == [({"late": "done"}, "complete")]
        assert calls == ["call"] and len(recorded("unknown")) == 1

    asyncio.run(case())


@pytest.mark.parametrize("routing", ["fallback", "multiple_successes", "matched_upstream"])
def test_model_proposal_binding_before_rejected_handoff(tmp_path, routing):
    import asyncio

    from agent_orchestrator.runtime.model_fallback import FallbackProvider
    from simple_harness.contracts import (
        CallId,
        ExecutionSessionId,
        Message,
        MessageRole,
        RequestId,
        RunId,
    )
    from simple_harness.execution.sqlite import Database
    from simple_harness.providers import ProviderRateLimitError, ProviderResponse, ProviderToolCall
    from simple_harness.providers.attempts import invoke_provider
    from simple_harness.runtime import RunStart
    from simple_harness.tools import AuthorizationDecision, AuthorizationResult
    from tests.integration.runtime.test_react_sqlite_runtime import (
        AuthorizationScenario,
        PhysicalToolCounter,
        Provider,
        authorization_runtime,
    )

    class Deny(AuthorizationScenario):
        async def prepare(self, prepared):
            return AuthorizationResult(AuthorizationDecision.DENY, reason_code="user_denied")

    class Primary(Provider):
        async def invoke(self, request, *, cancel):
            self.requests.append(request)
            if routing == "fallback":
                raise ProviderRateLimitError()
            return ProviderResponse(
                request.request_id,
                Message(MessageRole.ASSISTANT, "primary"),
                model="model",
                provider_request_id="first" if routing == "matched_upstream" else None,
            )

    class Backup(Provider):
        async def invoke(self, request, *, cancel):
            self.requests.append(request)
            return ProviderResponse(
                request.request_id,
                Message(MessageRole.ASSISTANT, "ok"),
                model="backup",
                provider_request_id="second" if routing == "matched_upstream" else None,
                tool_calls=(ProviderToolCall(CallId("raw-fault"), "write_note", {}),)
                if len(self.requests) == 1
                else (),
            )

    async def run():
        physical = PhysicalToolCounter()
        primary, backup = Primary(), Backup()

        class Multi:
            manages_provider_attempts = True
            target = primary.target

            async def invoke(self, request, *, cancel):
                if not primary.requests:
                    await invoke_provider(primary, request, cancel=cancel)
                from dataclasses import replace

                return replace(await invoke_provider(backup, request, cancel=cancel), model="model")

        runtime, _, database = authorization_runtime(
            tmp_path / "proposal.db",
            authorization=Deny(),
            provider=FallbackProvider(
                primary, backup, primary_model="model", fallback_model="backup"
            )
            if routing == "fallback"
            else Multi(),
            physical=physical,
            owner_id="test",
            clock=lambda: 10.0,
        )
        try:
            await runtime.start()
            await runtime.client.start(
                RunStart(
                    ExecutionSessionId("session"),
                    RunId("run-fault"),
                    RequestId("request"),
                    "turn",
                    {
                        "messages": [{"role": "user", "content": "write"}],
                        "capability_snapshot": {"tools": ["write_note"]},
                        "max_output_tokens": 100,
                    },
                    1,
                )
            )
            await runtime.wait_idle(RunId("run-fault"))
            assert physical.calls == 0
            assert len(primary.requests) == 1 and len(backup.requests) == 2
            assert primary.requests[0].request_id == backup.requests[0].request_id
            db = database.connection
            attempts = db.execute(
                "SELECT attempt_id,status FROM provider_attempts ORDER BY attempt_id"
            ).fetchall()
            assert [row[1] for row in attempts] == [
                "failed" if routing == "fallback" else "succeeded",
                "succeeded",
                "succeeded",
            ]
            expected_attempt = None if routing == "multiple_successes" else attempts[1][0]
            assert db.execute("SELECT count(*) FROM execution_effects").fetchone()[0] == 0
            rows = db.execute(
                "SELECT observation_type, o.invocation_id, physical_attempt_id, call_id, "
                "raw_call_id, effect_id, o.handoff_attempt, a.invocation_id AS actual "
                "FROM tool_observations o LEFT JOIN provider_attempts a "
                "ON a.attempt_id=o.physical_attempt_id ORDER BY o.rowid"
            ).fetchall()
            assert [r["observation_type"] for r in rows].count("proposal") == 1
            assert any(r["observation_type"] == "rejected" for r in rows)
            assert all(
                r["invocation_id"]
                and (expected_attempt is None or r["actual"] == r["invocation_id"])
                and r["physical_attempt_id"] == expected_attempt
                and r["raw_call_id"] == "raw-fault"
                and r["call_id"] != r["raw_call_id"]
                and r["effect_id"] is None
                and r["handoff_attempt"] == 0
                for r in rows
            )
        finally:
            await runtime.close()
            database.close()
        with Database.open(tmp_path / "proposal.db") as reopened, reopened.audit_reader() as reader:
            persisted = reader.connection.execute(
                "SELECT DISTINCT physical_attempt_id FROM tool_observations"
            ).fetchall()
            assert [row[0] for row in persisted] == [expected_attempt]
            assert reader.connection.total_changes == 0

    asyncio.run(run())


def test_unknown_then_lookup_appends_without_resending(tmp_path):
    import asyncio

    from simple_harness.contracts import CallId, EffectId, RequestId, RunId
    from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork
    from simple_harness.tools import (
        CancellationToken,
        EffectExecutor,
        FunctionTool,
        ReconciliationObservation,
        ReconciliationState,
        ToolCall,
        ToolContext,
        ToolRegistry,
        ToolResult,
        ToolSpec,
    )
    from tests.integration.runtime.test_handoff_runtime_lease import Allow, _seed_current_only

    async def run():
        database = Database.open(tmp_path / "unknown.db")
        try:
            uow = SqliteExecutionUnitOfWork(database)
            _, lease = _seed_current_only(uow, owner_id="test", now=2.0)
            fence = await uow.acquire(RunId("run-1"), lease, now=2.0)
            calls = []
            lookups = []

            def handler(args, context):
                calls.append(args)
                return ToolResult.unknown(context.call_id, "external acceptance unclear")

            recovered = {"password": "[REDACTED]", "report": "R" * (70 * 1024)}

            class Lookup:
                async def observe(self, record):
                    lookups.append(record.effect_id)
                    if len(lookups) == 1:
                        return ReconciliationObservation(
                            ReconciliationState.STILL_UNKNOWN, "probe:1"
                        )
                    return ReconciliationObservation(
                        ReconciliationState.COMPLETED,
                        "external-receipt",
                        ToolResult.succeeded(record.call_id, recovered),
                    )

            executor = EffectExecutor(
                uow=uow,
                registry=ToolRegistry(
                    [FunctionTool(ToolSpec("read", "Read", {"type": "object"}), handler)]
                ),
                authorization=Allow(),
                reconciliation=Lookup(),
                clock=lambda: 3.0,
            )
            params = dict(
                effect_id=EffectId("effect"),
                call=ToolCall(CallId("call"), "read", {}),
                context=ToolContext(RunId("run-1"), RequestId("request"), CancellationToken()),
                execution_lease=lease,
                run_fence=fence,
            )
            first = await executor.execute(**params)
            assert first.result.outcome.value == "unknown"
            db = database.connection
            before = list(
                map(
                    tuple,
                    db.execute(
                        "SELECT * FROM tool_observations WHERE call_id='call' ORDER BY rowid"
                    ),
                )
            )
            again = await executor.execute(**params)
            assert again.result.outcome.value == "unknown"
            assert len(calls) == 1 and len(lookups) == 1
            assert tuple(
                db.execute(
                    "SELECT state,result_json,handoff_attempt FROM execution_effects"
                ).fetchone()
            ) == ("unknown", None, 1)
            after = list(
                map(
                    tuple,
                    db.execute(
                        "SELECT * FROM tool_observations WHERE call_id='call' ORDER BY rowid"
                    ),
                )
            )
            assert before and after[: len(before)] == before
            kinds = [
                r[0]
                for r in db.execute(
                    "SELECT observation_type FROM tool_observations WHERE effect_id='effect' "
                    "AND handoff_attempt=1 ORDER BY rowid"
                )
            ]
            assert "unknown" in kinds and kinds.index("unknown") < kinds.index("reconciliation")
            final = await executor.execute(**params)
            replay = await executor.execute(**params)
            assert final.result.value == replay.result.value == recovered
            assert len(calls) == 1 and len(lookups) == 2
            assert before == list(
                map(
                    tuple,
                    db.execute(
                        "SELECT * FROM tool_observations WHERE call_id='call' "
                        "ORDER BY rowid LIMIT ?",
                        (len(before),),
                    ),
                )
            )
            ref = db.execute(
                "SELECT content_ref FROM tool_observations WHERE observation_type='reconciliation' "
                "ORDER BY observation_id DESC LIMIT 1"
            ).fetchone()[0]
            stored = json.loads(
                db.execute("SELECT result_json FROM execution_effects").fetchone()[0]
            )
            assert stored["value_ref"] == ref and stored["value_kind"] == "tool_observation"
            only_large = list(
                db.execute("SELECT object_ref FROM request_objects WHERE byte_length > 65536")
            )
            assert [row[0] for row in only_large] == [ref]
            with Database.open(database.path) as reopened:
                resolution = SqliteExecutionUnitOfWork(reopened).read_reconciliation_resolution(
                    kind="tool", ledger_identity="effect", handoff_attempt=1
                )
                assert resolution.payload["result"]["value"] == recovered
        finally:
            database.close()

    asyncio.run(run())


@pytest.mark.parametrize(
    ("result_bytes", "sensitive"), [(32 * 1024, False), (32 * 1024, True), (1024 * 1024 + 1, False)]
)
def test_react_handler_receives_credential_public_surfaces_are_clean(
    tmp_path, caplog, result_bytes, sensitive
):
    import asyncio
    import logging

    from simple_harness.contracts import (
        CallId,
        ExecutionSessionId,
        Message,
        MessageRole,
        RequestId,
        RunId,
    )
    from simple_harness.observability import ObservabilityRuntime, RecordingSink
    from simple_harness.providers import ProviderResponse, ProviderToolCall
    from simple_harness.runtime import RunStart
    from simple_harness.tools import FunctionTool, ToolRegistry, ToolResult, ToolSpec
    from tests.integration.runtime.test_handoff_runtime_lease import Allow
    from tests.integration.runtime.test_react_sqlite_runtime import (
        PhysicalToolCounter,
        Provider,
        authorization_runtime,
    )

    key = "credential-usable-only-by-tool"
    result_secret = "sk-credential-echo-result"
    output = "x" * result_bytes + (f" {result_secret} {key}" if sensitive else "")
    calls = []

    class Source(Provider):
        async def invoke(self, request, *, cancel):
            self.requests.append(request)
            return ProviderResponse(
                request.request_id,
                Message(MessageRole.ASSISTANT, "ok"),
                (ProviderToolCall(CallId("raw-check"), "check", {"access_token": key}),)
                if len(self.requests) == 1
                else (),
                model="model",
            )

    def check(args, context):
        calls.append(args["access_token"])
        return ToolResult.partial(context.call_id, output, public_message="source note")

    async def run():
        caplog.set_level(logging.INFO)
        sink = RecordingSink()
        diagnostics = ObservabilityRuntime(sink)
        registry = ToolRegistry(
            [
                FunctionTool(
                    ToolSpec(
                        "check",
                        "Check",
                        {"type": "object", "properties": {"access_token": {"type": "string"}}},
                    ),
                    check,
                )
            ]
        )
        source = Source()
        other = PhysicalToolCounter()
        runtime, uow, database = authorization_runtime(
            tmp_path / "canary.db",
            registry=registry,
            provider=source,
            authorization=Allow(),
            physical=other,
            owner_id="test",
            clock=lambda: 10.0,
            observability=diagnostics,
        )
        try:
            await runtime.start()
            rid = RunId("run-fault")
            await runtime.client.start(
                RunStart(
                    ExecutionSessionId("session"),
                    rid,
                    RequestId("request"),
                    "turn",
                    {
                        "messages": [{"role": "user", "content": "check"}],
                        "capability_snapshot": {"tools": ["check"]},
                        "max_output_tokens": 100,
                    },
                    1,
                )
            )
            await runtime.wait_idle(rid)
            assert calls == [key] and other.calls == 0 and len(source.requests) == 2
            model_input = str(source.requests[1].messages[-1].content)
            over_limit = result_bytes > 1024 * 1024
            if over_limit:
                assert "tool_result_invalid" in model_input
                assert output not in model_input
            else:
                assert output in model_input
            db = database.connection
            proposal = db.execute(
                "SELECT invocation_id, physical_attempt_id, redaction_rules_json, inline_bytes "
                "FROM tool_observations JOIN request_objects ON object_ref=content_ref "
                "WHERE observation_type='proposal'"
            ).fetchone()
            assert proposal["physical_attempt_id"] is not None
            assert "authentication_field" in proposal["redaction_rules_json"]
            assert key.encode() not in proposal["inline_bytes"]
            provider = uow.read_provider_invocation(proposal["invocation_id"])
            assert key not in repr(provider.response_json)
            from simple_harness.execution.request_envelope import read_request_envelope

            attempts = db.execute(
                "SELECT e.request_ref,e.fingerprint FROM provider_attempts a "
                "JOIN request_envelopes e ON e.request_ref=a.sdk_request_ref ORDER BY a.attempt_id"
            ).fetchall()
            assert len(attempts) == 2
            for ref, fingerprint in attempts:
                safe_request = read_request_envelope(
                    database, ref, fingerprint, protocol="sdk", projection="audit"
                )
                assert key not in repr(safe_request)
                assert (
                    safe_request["tools"][0]["parameters"]["properties"]["access_token"]["type"]
                    == "string"
                )
            assert key not in repr(await runtime.client.read_run_operation_audit(rid))
            events = db.execute("SELECT payload_json FROM run_events").fetchall()
            assert events and all(key not in row[0] for row in events)
            diagnostics.flush(timeout=1.0)
            assert sink.events() and key not in repr(sink.events())
            assert caplog.records and key not in repr(
                [record.__dict__ for record in caplog.records]
            )
            refs = db.execute(
                "SELECT content_ref FROM tool_observations WHERE observation_type "
                "IN ('full_result','model_projection') ORDER BY rowid"
            ).fetchall()
            from simple_harness.execution.content_store import read_object

            meta = db.execute(
                "SELECT projection_meta_ref FROM tool_observations "
                "WHERE observation_type='full_result'"
            ).fetchone()[0]
            source_meta = read_object(database, "tool_observation", meta)
            assert (
                source_meta["outcome"] == "partial"
                and source_meta["public_message"] == "source note"
            )
            assert source_meta["error_code"] is None and source_meta["retryable"] is False
            assert source_meta["call_id"] == uow.list_effects_for_run(rid.value)[0].call_id.value
            assert len(refs) == 2
            safe_value = read_object(database, "tool_observation", refs[0][0])
            assert safe_value == (
                output.replace(result_secret, "<redacted:api_key_sk>").replace(key, "[REDACTED]")
                if sensitive
                else output
            )
            assert read_object(database, "tool_observation", refs[1][0]) == (
                None if over_limit else safe_value
            )
            assert (refs[0][0] == refs[1][0]) == (not over_limit)
            settled = db.execute("SELECT result_json FROM execution_effects").fetchone()[0]
            assert output not in settled
            storage = json.loads(settled)
            if sensitive:
                assert storage["value_kind"] == "private_effect_value"
                assert storage["value_ref"] != refs[0][0]
            assert json.loads(model_input)["value"] == (None if over_limit else output)
            assert uow.list_effects_for_run(rid.value)[0].result.value == (
                None if over_limit else output
            )
        finally:
            await runtime.close()
            database.close()
            diagnostics.close()

    asyncio.run(run())


def test_audited_request_keeps_tool_reply_execution_bytes_private(tmp_path):
    from simple_harness.providers.redaction import SecretRedactor

    # 工具消息以 JSON 字符串进入下一次请求，私有签名仍属于提供方回放通道。
    raw = {
        "messages": [
            {
                "role": "tool",
                "content": '{"outcome":"succeeded","value":{"password":"private-pass"}}',
            }
        ],
        "signature": "sk-signedbytes",
    }
    raw["messages"].append({"role": "tool", "content": '{"signature":"sk-from-result-1234"}'})
    clean, rules = SecretRedactor().value_with_rules(raw, audit_text=True, preserve_opaque=True)
    assert "private-pass" in raw["messages"][0]["content"]
    assert "private-pass" not in clean["messages"][0]["content"]
    assert rules["/messages/0/content/value/password"] == ["authentication_field"]
    assert clean["signature"] == raw["signature"]
    assert "sk-from-result-1234" not in clean["messages"][1]["content"]
    embedded, _ = SecretRedactor().value_with_rules(
        '{"signature":"sk-secret-123456789"}',
        audit_text=True,
    )
    assert "sk-secret" not in embedded


def test_session_error_causes_survive_reopen_before_public_code(tmp_path, monkeypatch):
    import asyncio
    import json
    import sqlite3

    _host_test_helpers(monkeypatch)
    from test_session import make_session

    _, session = make_session(tmp_path)
    calls = []
    secret = "sk-sessioncause123456"

    class FailingChat:
        async def turn(self, body, **kwargs):
            calls.append(body["text"])
            try:
                raise OSError("transport reset " + secret)
            except OSError as cause:
                raise ValueError("upstream busy " + secret) from cause

    session._chat = FailingChat()
    with pytest.raises(ValueError, match="upstream busy"):
        asyncio.run(session.send("hello", key="one"))
    assert calls == ["hello"]
    [turn] = session._store.rows("turns")
    [event] = [e for e in session._store.events(0) if e["kind"] == "error"]
    assert event["payload"] == {"code": "turn_failed"}
    with sqlite3.connect(session._store.path) as connection:
        [row] = [r for r in _session_audit(connection, turn["turn_id"]) if r[0] == "error"]
        error = json.loads(row[4])
    assert error["stage"] == "session_send" and error["code"] == "turn_failed"
    assert error["exception_type"] == "ValueError" and "upstream busy " in error["message"]
    assert error["cause"]["exception_type"] == "OSError"
    assert "transport reset " in error["cause"]["message"]
    assert secret not in repr(error) + repr(event)


def test_journal_projection_matches_next_model_request(tmp_path):
    import asyncio
    import json

    from simple_harness.agents import AgentConfig, AgentTurnState, build_agent_runtime
    from simple_harness.agents.context import ContextPolicy
    from simple_harness.agents.ports import AgentRuntimePorts, AllowAllAuthorization
    from simple_harness.execution.content_store import read_object
    from simple_harness.tools import ToolResult
    from tests.agents.provider_fixture import ScriptedProvider

    source = ScriptedProvider([("echo", {}), "收到"])
    calls = []
    value = {"report": "长记录" * 4000}

    class Echo:
        async def execute(self, call, context):
            calls.append(call.call_id)
            return ToolResult.succeeded(call.call_id, value)

    async def run():
        ports = AgentRuntimePorts(
            provider=source,
            authorization=AllowAllAuthorization(),
            database_path=str(tmp_path / "agent.db"),
            tool_names=("echo",),
            tool_schemas={"echo": {"type": "object", "properties": {}}},
            tool_executor=Echo(),
            context_policy=ContextPolicy(max_input_tokens=16_384, max_tool_result_tokens=256),
        )
        async with build_agent_runtime(ports) as runtime:
            agent = await runtime.create(
                AgentConfig(
                    name="w", instructions="测试", model_profile_ref="p", tool_names=("echo",)
                ),
                creation_key="preview",
            )
            result = await agent.ask("读取", input_id="turn", timeout=10)
            assert result.state is AgentTurnState.COMMITTED
            assert len(calls) == 1 and source.calls == 2
            (sent,) = [m for m in source.requests[-1].messages if m.role.value == "tool"]
            projected = json.loads(sent.content)
            assert projected["truncated"] and "journal_read_back" in projected
            db = runtime.uow.database
            rows = db.connection.execute(
                "SELECT observation_type,content_ref FROM tool_observations "
                "WHERE observation_type IN ('model_projection','full_result') ORDER BY rowid"
            ).fetchall()
            assert [(r[0], read_object(db, "tool_observation", r[1])) for r in rows] == [
                ("full_result", value),
                ("model_projection", projected),
            ]

    asyncio.run(run())


def test_concurrent_runs_with_reused_raw_call_id_scope_echoed_credentials(tmp_path):
    import asyncio

    from simple_harness.contracts import (
        CallId,
        ExecutionSessionId,
        Message,
        MessageRole,
        RequestId,
        RunId,
    )
    from simple_harness.execution.request_envelope import read_request_envelope
    from simple_harness.providers import ProviderResponse, ProviderToolCall
    from simple_harness.runtime import RunStart
    from simple_harness.tools import FunctionTool, ToolRegistry, ToolResult, ToolSpec
    from tests.integration.runtime.test_handoff_runtime_lease import Allow
    from tests.integration.runtime.test_react_sqlite_runtime import (
        PhysicalToolCounter,
        Provider,
        authorization_runtime,
    )

    keys = {"one": "first-opaque-value", "two": "second-opaque-value"}
    text = " ".join(keys.values())
    calls = []

    async def run():
        overlap = asyncio.Barrier(2)

        class Source(Provider):
            async def invoke(self, request, *, cancel):
                label = request.messages[0].content
                if request.messages[-1].role == MessageRole.TOOL:
                    await asyncio.wait_for(overlap.wait(), 5)
                    self.requests.append(request)
                    proposals = ()
                else:
                    proposals = (
                        ProviderToolCall(CallId("shared"), "check", {"access_token": keys[label]}),
                    )
                return ProviderResponse(
                    request.request_id,
                    Message(MessageRole.ASSISTANT, "ok"),
                    proposals,
                    model="model",
                )

        def check(args, context):
            calls.append((context.run_id.value, args["access_token"]))
            return ToolResult.succeeded(context.call_id, text)

        registry = ToolRegistry(
            [
                FunctionTool(
                    ToolSpec(
                        "check",
                        "Check",
                        {"type": "object", "properties": {"access_token": {"type": "string"}}},
                    ),
                    check,
                )
            ]
        )
        source = Source()
        physical = PhysicalToolCounter()
        runtime, _, database = authorization_runtime(
            tmp_path / "isolation.db",
            authorization=Allow(),
            physical=physical,
            registry=registry,
            provider=source,
            owner_id="test",
            clock=lambda: 10,
        )
        try:
            await runtime.start()
            await asyncio.gather(
                *(
                    runtime.client.start(
                        RunStart(
                            ExecutionSessionId(label),
                            RunId(label),
                            RequestId(label),
                            label,
                            {
                                "messages": [{"role": "user", "content": label}],
                                "capability_snapshot": {"tools": ["check"]},
                                "max_output_tokens": 100,
                            },
                            1,
                        )
                    )
                    for label in keys
                )
            )
            await asyncio.gather(*(runtime.wait_idle(RunId(label)) for label in keys))
            assert sorted(calls) == sorted(keys.items()) and physical.calls == 0
            assert len(source.requests) == 2
            for label, other in (("one", "two"), ("two", "one")):
                rows = database.connection.execute(
                    "SELECT e.request_ref,e.fingerprint FROM provider_attempts a "
                    "JOIN request_envelopes e ON e.request_ref=a.sdk_request_ref "
                    "JOIN provider_invocations i ON i.invocation_id=a.invocation_id "
                    "WHERE i.run_id=? ORDER BY a.attempt_id",
                    (label,),
                ).fetchall()
                assert len(rows) == 2
                request = read_request_envelope(
                    database, *rows[-1], protocol="sdk", projection="audit"
                )
                tool_message = request["messages"][-1]["content"]
                assert keys[label] not in tool_message and keys[other] in tool_message
        finally:
            await runtime.close()
            database.close()

    asyncio.run(run())
