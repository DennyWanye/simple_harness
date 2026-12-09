# SPDX-License-Identifier: Apache-2.0
"""Session contracts exercised against the real chat runtime and durable ledgers."""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import nullcontext
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from test_chat import _chat_script, _device_tool

from agent_orchestrator.host import HostSettings, Principal, Session, SessionError, SessionPolicy
from agent_orchestrator.host.offline import FixtureWordCounter, ScriptedProvider
from simple_harness.providers import OpenAICompatibleProvider, Secret

SPEC = {
    "goal": "Write a report",
    "success_criteria": ["file:report.md"],
    "reason": "Multiple steps",
}


def _wire_options(client, *, stream=False, effort="high"):
    def provider(mode):
        return OpenAICompatibleProvider(
            client,
            "https://fixture.invalid/v1",
            "fixture",
            Secret("fixture-key"),
            thinking=mode,
            reasoning_effort=effort if mode == "enabled" else None,
            stream=stream,
        )

    return {
        "principal": Principal("u", "User"),
        "provider": provider("disabled"),
        "model_name": "fixture",
        "counter": FixtureWordCounter(),
        "thinking_provider": provider("enabled"),
        "thinking_counter": FixtureWordCounter(),
        "settings": HostSettings(tool_search=False),
        "require_acceptance": False,
    }


def _wire_response(*, tool):
    message = {
        "role": "assistant",
        "content": None if tool else "The light is empty.",
        "reasoning_content": "fixture thought before lookup"
        if tool
        else "fixture thought after lookup",
    }
    if tool:
        message["tool_calls"] = [
            {
                "id": "call-device",
                "type": "function",
                "function": {"name": "device_status", "arguments": "{}"},
            }
        ]
    return httpx.Response(
        200,
        json={
            "model": "fixture",
            "choices": [{"message": message, "finish_reason": "tool_calls" if tool else "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
        },
    )


def test_disabled_session_preserves_wire_bytes(tmp_path):
    wire = []

    def transport(request):
        wire.append(request.content)
        return _wire_response(tool=False)

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            session = await Session.open(tmp_path, **_wire_options(client))
            try:
                receipt = await session.send("Which device?", key="fixed")
                assert receipt["state"] == "committed", receipt
                [request] = wire
                # 在策略扩展前用同一输入捕获原始 HTTP 请求体，包含线上字段的顺序与编码。
                assert (
                    hashlib.sha256(request).hexdigest()
                    == "44a0850cdead124485ad8eb4ff3d8527d7f9792f2429cd57b0d5ac5fe4129b02"
                )
                assert receipt["thinking"] == "disabled"
            finally:
                await session.close()

    asyncio.run(case())


def _wire_stream(body, *, tool=False, preview_seen=None):
    from test_audit_session_end_to_end import _event

    def piece(delta, finish=None):
        return _event(
            {
                "model": body["model"],
                "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
            }
        )

    message = _wire_response(tool=tool).json()["choices"][0]["message"]
    parts = [
        piece({"reasoning_content": word + " "})
        for word in ('"before"' if tool else "after", "lookup")
    ]
    if tool:
        parts.extend(
            piece({"reasoning_content": part})
            for part in (
                "Bea",
                "rer abcdefgh ",
                "The wifi key is hunter2value-xyz. ",
                'I will send {"pass',
                'word":"hunter2value-xyz"} now. ',
                'Then "arguments": {"q": 1} done. ',
            )
        )
        parts.append(
            piece(
                {"reasoning_details": [{"type": "reasoning.encrypted", "data": "opaque-fixture"}]}
            )
        )
        calls = [dict(call, index=i) for i, call in enumerate(message["tool_calls"])]
        parts.append(piece({"tool_calls": calls}, "tool_calls"))
    else:
        parts.append(piece({"reasoning_content": '{"token": 5} still thinking. '}))
        parts.append(piece({"content": message["content"]}, "stop"))
    parts.append(
        _event(
            {
                "choices": [],
                "usage": {"prompt_tokens": 12, "completion_tokens": 6, "total_tokens": 18},
            }
        )
    )

    class Stream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for index, frame in enumerate(parts):
                yield frame
                # 服务端在正文开始前等前端预览，防止将剩余思考拖到正文之后。
                if index == 2 and not tool and preview_seen is not None:
                    await asyncio.wait_for(preview_seen.wait(), 3)
            yield b"data: [DONE]\n\n"

    return httpx.Response(200, headers={"content-type": "text/event-stream"}, stream=Stream())


def test_deepseek_session_levels_wire_profile_and_freeze(tmp_path):
    from test_audit_session_end_to_end import _export
    from test_provider import DEEPSEEK, _tokenizer

    from agent_orchestrator.host import OrchestrationHost

    tokenizer = _tokenizer()
    if tokenizer is None:
        pytest.skip("pinned DeepSeek tokenizer not installed")
    wire = []

    def transport(request):
        body = json.loads(request.content)
        wire.append(body)
        return _wire_stream(body)

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            host = await OrchestrationHost.open(
                tmp_path,
                principal=Principal("u", "User"),
                model=DEEPSEEK,
                http_client=client,
                tokenizer_path=tokenizer,
                require_acceptance=False,
            )
            try:
                levels = ["low", "high", "max"]
                capabilities = {
                    "available": True,
                    "reason": None,
                    "levels": levels,
                    "default": "high",
                }
                assert host.status()["chat"]["thinking"] == capabilities
                for invalid in ("enabled", "xhigh", "medium", "auto"):
                    with pytest.raises(
                        (SessionError, ValueError), match="disabled.*low.*high.*max"
                    ):
                        await host.open_session("invalid", policy=SessionPolicy(thinking=invalid))
                assert not wire
                profiles, counters = set(), set()
                for mode in ["disabled", *levels]:
                    session = await host.open_session(mode, policy=SessionPolicy(thinking=mode))
                    try:
                        assert session.capabilities()["chat_thinking"] == {
                            "mode": mode,
                            **capabilities,
                        }
                        profiles.add(session._chat.profile_id)
                        counters.add(session._chat._pool().profile.tokenizer.fingerprint)
                        if mode == "disabled":
                            continue
                        receipt = await session.send("Which device?", key="lookup")
                        assert receipt["state"] == "committed", receipt
                        assert (
                            receipt["thinking"]
                            == session._store.get("chat_receipts", receipt["turn_id"])["thinking"]
                            == mode
                        )
                        assert wire[-1]["thinking"] == {"type": "enabled"}
                        assert wire[-1]["reasoning_effort"] == mode
                        assert wire[-1]["max_tokens"] == 32768
                        nodes, _, _ = _export(session.audit, receipt["turn_id"])
                        [attempt] = [n for n in nodes if n["kind"] == "physical_attempt"]
                        assert attempt["facts"]["target"]["adapter_key"].endswith(
                            f".thinking-enabled-v1.effort-{mode}"
                        )
                    finally:
                        await session.close()
                assert len(wire) == 3 and len(profiles) == len(counters) == 4
                with pytest.raises(SessionError, match="session_config_frozen"):
                    await host.open_session("low", policy=SessionPolicy(thinking="max"))
            finally:
                await host.close()

    asyncio.run(case())


def test_injected_single_level_rejects_other_levels_before_dispatch(tmp_path):
    wire = []

    async def case():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(lambda req: wire.append(req))
        ) as client:
            for mode in ("enabled", "xhigh", "low"):
                with pytest.raises((ValueError, SessionError), match="high"):
                    await Session.open(
                        tmp_path, policy=SessionPolicy(thinking=mode), **_wire_options(client)
                    )
            assert not wire

    asyncio.run(case())


@pytest.mark.parametrize("effort", [None, "xhigh"])
def test_fixed_provider_advertises_only_its_actual_effort(tmp_path, effort):
    wire = []

    def transport(req):
        wire.append(json.loads(req.content))
        return _wire_response(tool=False)

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            session = await Session.open(tmp_path, **_wire_options(client, effort=effort))
            try:
                status = session.capabilities()["chat_thinking"]
                assert status["levels"] == ([] if effort is None else [effort])
                assert status["default"] == effort
                if effort is None:
                    with pytest.raises(SessionError, match="thinking_provider_effort_undeclared"):
                        await session._host.open_session(
                            "fixed", policy=SessionPolicy(thinking="high")
                        )
                    assert not wire
                else:
                    fixed = await session._host.open_session(
                        "fixed", policy=SessionPolicy(thinking=effort)
                    )
                    try:
                        reply = await fixed.send("Which device?", key="fixed")
                        assert reply["state"] == "committed"
                        assert reply["thinking"] == wire[0]["reasoning_effort"] == effort
                    finally:
                        await fixed.close()
            finally:
                await session.close()

    asyncio.run(case())


@pytest.mark.parametrize("mode", ["high", "disabled"])
def test_live_reasoning_events_follow_model_generation_and_audit(tmp_path, mode):
    from test_audit_session_end_to_end import _export

    seen = []
    preview_seen = asyncio.Event()

    def transport(request):
        seen.append(request)
        first = len(seen) == 1
        return _wire_stream(
            json.loads(request.content),
            tool=first,
            preview_seen=preview_seen if mode == "high" else None,
        )

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            session = await Session.open(
                tmp_path,
                policy=SessionPolicy(thinking=mode),
                tools=[_device_tool([])],
                **_wire_options(client, stream=True),
            )
            events, host_events = [], []
            unsubscribe = session._host.output_stream.subscribe(host_events.append)

            async def collect():
                async for event in session.events():
                    events.append(event)
                    if event["kind"] == "reasoning_delta" and "still thinking." in event["text"]:
                        preview_seen.set()
                    if event["kind"] == "turn_committed":
                        break

            subscriber = asyncio.create_task(collect())
            try:
                receipt = await session.send("Which device?", key="lookup")
                assert receipt["state"] == "committed", receipt
                await asyncio.wait_for(subscriber, 5)
                assert all(e["kind"] in {"piece", "end", "error"} for e in host_events)
                deltas = [e for e in events if e["kind"] in {"text_delta", "reasoning_delta"}]
                assert [e["seq"] for e in deltas] == sorted({e["seq"] for e in deltas})
                assert all(e["turn_id"] == receipt["turn_id"] for e in deltas)
                assert not any(e["kind"].endswith("_delta") for e in session._store.events(0))
                assert (
                    "".join(e["text"] for e in deltas if e["kind"] == "text_delta")
                    == receipt["text"]
                )
                groups = {}
                for e in deltas:
                    if e["kind"] == "reasoning_delta":
                        groups[e["generation"]] = groups.get(e["generation"], "") + e["text"]
                if mode == "disabled":
                    assert not groups
                    return
                assert (
                    session._chat._pool().profile.provider.audit_redactor
                    is session._host.thinking_provider.audit_redactor
                )
                assert list(groups.values()) == [
                    '"before" lookup <redacted:bearer_token> The wifi key is hunter2value-xyz. '
                    'I will send {"password":"hunter2value-xyz"} now. '
                    'Then "arguments": {"q": 1} done. ',
                    'after lookup {"token": 5} still thinking. ',
                ]
                assert "abcdefgh" not in json.dumps(deltas)
                assert "opaque-fixture" not in json.dumps(deltas)
                assert (
                    deltas[-1]["kind"] == "text_delta"
                    and deltas[-1]["generation"] == list(groups)[1]
                )
                nodes, objects, _ = _export(session.audit, receipt["turn_id"])
                assert any(
                    r["format"] == "opaque" and bytes(objects[r["id"]]) == b"opaque-fixture"
                    for n in nodes
                    if n["kind"] == "physical_attempt"
                    for r in n["content"]
                    if r["channel"] == "reasoning"
                )
                audited = [
                    bytes(objects[r["id"]]).decode()
                    for n in nodes
                    if n["kind"] == "physical_attempt"
                    for r in n["content"]
                    if r["channel"] == "reasoning" and r["format"] == "text"
                ]
                assert len(audited) == 2
                wifi = next(text for text in audited if "wifi" in text)
                assert "hunter2value-xyz" not in wifi
                assert '"password":"[REDACTED]"' in wifi
                assert 'Then "arguments": {"q": 1} done. ' in wifi
                assert 'after lookup {"token": "[REDACTED]"} still thinking. ' in audited
            finally:
                unsubscribe()
                subscriber.cancel()
                await asyncio.gather(subscriber, return_exceptions=True)
                await session.close()

    asyncio.run(case())


def test_high_session_thinking_tool_replay_audit_and_freeze(tmp_path):
    from test_audit_session_end_to_end import _export

    wire, tools = [], []

    def transport(request):
        wire.append(json.loads(request.content))
        return _wire_response(tool=len(wire) == 1)

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            options = _wire_options(client)
            session = await Session.open(
                tmp_path,
                policy=SessionPolicy(thinking="high"),
                tools=[_device_tool(tools)],
                **options,
            )
            try:
                profile = session._chat.profile_id
                assert session._chat._pool().profile.tokenizer is options["thinking_counter"]
                accepted = await session.send("Which device?", key="lookup", wait=False)
                assert accepted["status"] == "accepted" and accepted["thinking"] == "high"
                receipt = await session.send("Which device?", key="lookup")
                assert accepted["turn_id"] == receipt["turn_id"]
                assert receipt["state"] == "committed", receipt
                assert len(tools) == 1
                first, second = wire
                for body in (first, second):
                    assert body["thinking"] == {"type": "enabled"} and body["max_tokens"] == 32768
                [replayed] = [msg for msg in second["messages"] if msg["role"] == "assistant"]
                assert replayed["reasoning_content"] == "fixture thought before lookup"
                assert receipt["thinking"] == "high"
                assert session._store.get("chat_receipts", receipt["turn_id"])["thinking"] == "high"
                assert session._store.get("turns", "lookup")["receipt"] == receipt
                availability = {
                    "available": True,
                    "reason": None,
                    "levels": ["high"],
                    "default": "high",
                }
                assert session._host.status()["chat"]["thinking"] == availability
                assert session.capabilities()["chat_thinking"] == {
                    "mode": "high",
                    **availability,
                }
                nodes, objects, _ = _export(session.audit, receipt["turn_id"])
                attempts = [n for n in nodes if n["kind"] == "physical_attempt"]
                assert len(attempts) == 2
                thoughts = []
                for attempt in attempts:
                    assert attempt["state"] == "succeeded"
                    [block] = attempt["facts"]["reasoning_blocks"]
                    assert (block["format"], block["completeness"]) == ("text", "complete")
                    [ref] = [r for r in attempt["content"] if r["channel"] == "reasoning"]
                    thoughts.append(bytes(objects[ref["id"]]))
                assert sorted(thoughts) == [
                    b"fixture thought after lookup",
                    b"fixture thought before lookup",
                ]
            finally:
                await session.close()
            with pytest.raises(SessionError, match="session_config_frozen"):
                await Session.open(tmp_path, policy=SessionPolicy(), **options)
            other = await Session.open(
                tmp_path, session_id="next", policy=SessionPolicy(), **options
            )
            try:
                assert other._chat.profile_id != profile
                assert other._chat._pool().profile.tokenizer is options["counter"]
            finally:
                await other.close()

    asyncio.run(case())


@pytest.mark.parametrize("missing", ["thinking_provider", "thinking_counter"])
def test_high_session_missing_pair_refuses_before_dispatch(tmp_path, missing):
    wire = []

    def transport(request):
        wire.append(request.content)
        return _wire_response(tool=False)

    async def case():
        async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
            options = _wire_options(client)
            options[missing] = None
            with pytest.raises(SessionError, match="chat_thinking_unavailable") as failure:
                await Session.open(tmp_path, policy=SessionPolicy(thinking="high"), **options)
            assert failure.value.code == "chat_unavailable"
            plain = await Session.open(tmp_path, session_id="plain", **options)
            try:
                unavailable = {
                    "available": False,
                    "reason": "chat_thinking_unavailable",
                    "levels": [],
                    "default": None,
                }
                assert plain._host.status()["chat"]["thinking"] == unavailable
                assert plain.capabilities()["chat_thinking"] == {"mode": "disabled", **unavailable}
                with pytest.raises(SessionError, match="chat_thinking_unavailable"):
                    await plain._host.open_session(
                        "borrowed", policy=SessionPolicy(thinking="high")
                    )
                assert "borrowed" not in plain._host._session_handles
                assert "borrowed" not in plain._host._sessions
                assert not wire
            finally:
                await plain.close()

    asyncio.run(case())


@pytest.mark.parametrize("mode", ["", True, None])
def test_session_thinking_mode_rejects_invalid_values(mode):
    with pytest.raises(ValueError, match="nonempty string"):
        SessionPolicy(thinking=mode)


def test_timed_out_session_preserves_confirmed_thinking(tmp_path):
    from test_audit_session_end_to_end import _event, _export

    class Paused(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield _event({"choices": [{"index": 0, "delta": {"reasoning_content": "waiting"}}]})
            await asyncio.Event().wait()

    async def case():
        response = httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Paused()
        )
        async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: response)) as client:
            session = await Session.open(
                tmp_path,
                policy=SessionPolicy(thinking="high", turn_seconds=2),
                **_wire_options(client, stream=True),
            )
            try:
                receipt = await asyncio.wait_for(session.send("Wait", key="wait"), timeout=15)
                assert receipt["state"] == "failed" and receipt["thinking"] == "high", receipt
                assert receipt["error"]["error_code"] == "react_wall_clock_exceeded"
                nodes, objects, _ = _export(session.audit, receipt["turn_id"])
                [attempt] = [n for n in nodes if n["kind"] == "physical_attempt"]
                assert attempt["state"] == "partial"
                assert (
                    b"".join(
                        objects[r["id"]]
                        for n in nodes
                        if n["kind"] == "stream_part"
                        for r in n["content"]
                        if r["channel"] == "reasoning"
                    )
                    == b"waiting"
                )
            finally:
                await session.close()

    asyncio.run(case())


def test_nested_provider_rejection_is_json_safe_and_replayed_after_reopen(tmp_path):
    from simple_harness.providers.errors import ProviderRequestRejectedError

    calls = []

    def reject(request):
        calls.append(request)
        error = ProviderRequestRejectedError(status_code=403)
        error.detail = {
            "http_status": 403,
            "failure_stage": "http_status",
            "message_class": "quota_precharge_rejected",
            "correlation_id": "req_session_safe",
        }
        raise error

    async def run():
        options = {
            "principal": Principal("u", "User"),
            "provider": ScriptedProvider(chat=reject),
            "counter": FixtureWordCounter(),
            "require_acceptance": False,
        }
        session = await Session.open(tmp_path, **options)
        try:
            receipt = await session.send("A request", key="denied")
            assert receipt["state"] == "failed"
            assert receipt["error"]["source_kind"] == "provider_request"
            assert receipt["error"]["http_status"] == 403
            assert receipt["error"]["detail"]["message_class"] == "quota_precharge_rejected"
            assert json.loads(json.dumps(receipt)) == receipt
        finally:
            await session.close()
        reopened = await Session.open(tmp_path, **options)
        try:
            assert await reopened.send("A request", key="denied") == receipt
            assert len(calls) == 1
        finally:
            await reopened.close()

    asyncio.run(run())


def test_v1_instruction_bytes_and_pool_id_remain_frozen():
    from agent_orchestrator.deployment.native_pools import native_profile_id
    from agent_orchestrator.host.chat import CHAT_INSTRUCTIONS

    assert hashlib.sha256(CHAT_INSTRUCTIONS.encode()).hexdigest() == (
        "b601024f668a94c6dba9249a43ff1b38d154be06d6c9bd2afa3fccddd4ab0022"
    )
    assert native_profile_id(614400, chat=True) == "deepseek-native-600k-chat-v1"


@pytest.fixture(autouse=True)
def local_process_identity(monkeypatch):
    # The sandbox denies ps; only the process-identity port is replaced in these tests.
    monkeypatch.setattr(
        "agent_orchestrator.orchestrator.recovery_coordinator.process_identity",
        lambda pid: {"process_started_at": "session-test-process"} if pid == os.getpid() else None,
    )


class Crash(BaseException):
    pass


class FakeMissionStore:
    """把替身里直接改动的状态同步成单调事件尾，提供真实宿主已有的执行库约定。"""

    def __init__(self, host):
        self.host = host
        self.connection = self
        self.signatures = {}

    def read_view(self):
        return nullcontext()

    def transaction(self):
        return nullcontext()

    def list_actions(self, mission_id):
        return []

    def execute(self, sql, params):
        assert "MAX(seq)" in sql
        mid = params[0]
        mission = next(r for r in self.host.made.values() if r["mission_id"] == mid)
        signature = json.dumps([mission["status"], self.host.requests], sort_keys=True)
        events = self.host.event_rows[mid]
        if self.signatures.get(mid) != signature:
            self.signatures[mid] = signature
            events.append(
                {
                    "seq": max((e["seq"] for e in events), default=0) + 1,
                    "type": "FakeMissionStateChanged",
                    "payload": {},
                }
            )
        tail = max((e["seq"] for e in events), default=0)
        return SimpleNamespace(fetchone=lambda: (tail,))


class FakeHost:
    def __init__(self, root):
        self.root = root
        self.principal = Principal("u", "User")
        self.tenant_id = "local"
        self.tools = {}
        self.made = {}
        self.event_rows = {}
        self.cancelled = []
        self.requests = []
        self.decisions = []
        self.store = FakeMissionStore(self)
        self.orchestrator = SimpleNamespace(store=SimpleNamespace(find_mission=self.find_mission))

    def find_mission(self, tenant_id, key):
        if tenant_id != self.tenant_id or key not in self.made:
            return None
        return SimpleNamespace(id=self.made[key]["mission_id"]), {}

    def door(self, body):
        return deepcopy(body)

    def create_mission(self, body):
        key = body["idempotency_key"]
        created = key not in self.made
        if created:
            mid = f"mission-{len(self.made) + 1}"
            self.made[key] = {"mission_id": mid, "status": "ACTIVE", "body": deepcopy(body)}
            self.event_rows[mid] = []
        return {"mission_id": self.made[key]["mission_id"], "created": created, "spec_hash": key}

    def snapshot(self, mid):
        row = next(r for r in self.made.values() if r["mission_id"] == mid)
        return {
            "through_seq": len(self.event_rows[mid]),
            "state_version": 1,
            "snapshot": {
                "mission": {"id": mid, "status": row["status"]},
                "planning_questions": self.requests,
                "artifacts": [],
            },
        }

    def events(self, mid, *, after_seq=0, limit=100):
        rows = [e for e in self.event_rows[mid] if e["seq"] > after_seq][:limit]
        return {
            "events": rows,
            "has_more": False,
            "through_seq": rows[-1]["seq"] if rows else after_seq,
        }

    def approvals(self, mid=None):
        return []

    def cancel(self, mid):
        self.cancelled.append(mid)
        row = next(r for r in self.made.values() if r["mission_id"] == mid)
        row["status"] = "CANCELLED"
        return {"mission_id": mid, "status": "CANCELLED"}

    def answer_planning_question(self, body):
        self.decisions.append(body)
        return {"answered": True}

    def finish(self, mid):
        next(r for r in self.made.values() if r["mission_id"] == mid)["status"] = "COMPLETED"
        self.event_rows[mid].append(
            {
                "seq": max((e["seq"] for e in self.event_rows[mid]), default=0) + 1,
                "id": "final-1",
                "type": "MissionCompleted",
                "payload": {"private": "must not escape"},
            }
        )


def make_session(tmp_path):
    host = FakeHost(tmp_path)
    return host, Session(host, session_id="s")


def test_committed_turn_pages_include_voice_and_resume_after_reopen(tmp_path):
    from test_chat import _open

    from agent_orchestrator.host.realtime_bridge import VoiceBinding, VoiceProfile

    async def case():
        host = await _open(tmp_path, chat=_chat_script(["first reply"]))
        try:
            session = await host.open_session("pages")
            first = await session.send("first input", key="first")
            assert first["state"] == "committed"
            expected = [
                {"turn_id": first["turn_id"], "input": "first input", "text": first["text"]}
            ]
            delayed = session._commit_input("earlier input", "delayed")
            for index in range(123):
                key = f"key-{index}"
                row = session._commit_input(f"input {index}", key)
                state = "failed" if index == 71 else "committed"
                reply = {"state": state, "text": f"reply {index}"}
                with session._store.transaction():
                    session._store.put("turns", key, {**row, "receipt": reply})
                    session._store.event(
                        "error" if state == "failed" else "turn_committed",
                        key=f"reply:{row['turn_id']}",
                        turn_id=row["turn_id"],
                        payload=reply,
                    )
                if state == "committed":
                    expected.append(
                        {"turn_id": row["turn_id"], "input": row["input"], "text": reply["text"]}
                    )
            page = session.turns()
            assert page["turns"] == expected[:100] and page["next"]
            continuation = session.turns(after=page["next"], limit=17)
            assert continuation["turns"] == expected[100:117]

            voice = VoiceBinding(
                session, SimpleNamespace(played_audio_ms=lambda: 0), VoiceProfile(lambda _: None)
            )
            voice_key = voice._commit_transcript("item-1", "voice input")
            voice._response_turns["response-1"] = voice_key
            voice._texts["response-1"] = {"part": "voice reply"}
            voice._commit_reply("response-1", "completed")
            voice_id = session.history(limit=1)[0]["turn_id"]
            expected.append(
                {
                    "turn_id": voice_id,
                    "input": "voice input",
                    "text": "voice reply",
                    "tool_calls": [],
                }
            )
            assert session.history(limit=1000) == expected[-50:]
            reply = {"state": "committed", "text": "later reply"}
            with session._store.transaction():
                session._store.put("turns", "delayed", {**delayed, "receipt": reply})
                session._store.event(
                    "turn_committed",
                    key=f"reply:{delayed['turn_id']}",
                    turn_id=delayed["turn_id"],
                    payload=reply,
                )
            expected.append(
                {"turn_id": delayed["turn_id"], "input": delayed["input"], "text": reply["text"]}
            )
            await session.close()
            assert host.session_turns("pages", after=page["next"], limit=17) == continuation
            session = await host.open_session("pages")
            assert session.turns() == page
            last = session.turns(after=continuation["next"], limit=17)
            assert last["next"] is None
            assert page["turns"] + continuation["turns"] + last["turns"] == expected
        finally:
            await host.close()

    asyncio.run(case())


def test_input_replay_conflict_and_principal_binding(tmp_path):
    host, session = make_session(tmp_path)
    one = session._commit_input("hello", "k")
    assert session._commit_input("hello", "k") == one
    with pytest.raises(Exception, match="idempotency_conflict"):
        session._commit_input("different", "k")
    host.principal = Principal("other", "Other")
    with pytest.raises(Exception, match="permission_denied"):
        Session(host, session_id="s")


def test_turn_pages_recheck_persisted_identity_and_do_not_create_sessions(tmp_path):
    from test_chat import _open

    from agent_orchestrator.host.session_ledger import SessionError

    async def case():
        host = await _open(tmp_path, chat=_chat_script(["reply"]))
        try:
            session = await host.open_session("mine")
            assert session.turns() == {"turns": [], "next": None}
            for sid in ("missing", "../outside"):
                with pytest.raises(SessionError, match="not_found_or_forbidden"):
                    host.session_turns(sid)
            assert not (host.root / "sessions" / "missing").exists()
            principal = host.principal
            host.principal = Principal("someone-else")
            try:
                with pytest.raises(SessionError, match="not_found_or_forbidden"):
                    host.session_turns("mine")
                with pytest.raises(SessionError, match="not_found_or_forbidden"):
                    session.turns()
            finally:
                host.principal = principal
        finally:
            await host.close()

    asyncio.run(case())


def test_missing_key_cannot_replay_the_literal_none_key(tmp_path):
    _, session = make_session(tmp_path)
    row = session._commit_input("hello", "None")
    with session._store.transaction():
        row["receipt"] = {"state": "committed", "text": "hello"}
        session._store.put("turns", "None", row)
    with pytest.raises(Exception, match="invalid_request"):
        asyncio.run(session.send("hello"))


def test_delegation_idempotency_matrix_and_busy(tmp_path):
    host, session = make_session(tmp_path)
    turn = session._commit_input("do it", "k")["turn_id"]
    first = asyncio.run(session._delegations.delegate(turn, "c1", SPEC))
    replay = asyncio.run(session._delegations.delegate(turn, "c1", SPEC))
    assert replay["mission_id"] == first["mission_id"] and replay["intent_binding"] == "replayed"
    with pytest.raises(Exception, match="busy"):
        asyncio.run(session._delegations.delegate(turn, "c2", SPEC))
    drift = asyncio.run(
        session._delegations.delegate(turn, "c1", {**SPEC, "success_criteria": ["different"]})
    )
    assert drift["mission_id"] == first["mission_id"] and drift["spec_drift"]
    second_turn = session._commit_input("again", "k2")["turn_id"]
    with pytest.raises(Exception, match="busy"):
        asyncio.run(session._delegations.delegate(second_turn, "c4", SPEC))
    host.finish(first["mission_id"])
    second = asyncio.run(session._delegations.delegate(second_turn, "c4", SPEC))
    assert second["mission_id"] != first["mission_id"] and len(host.made) == 2


@pytest.mark.parametrize(
    "point", ["input_committed", "delegation_recorded", "mission_created", "inbox_written"]
)
def test_crash_recovery_at_each_durable_boundary(tmp_path, point):
    host, session = make_session(tmp_path)

    def fail(name):
        if name == point:
            raise Crash(name)

    session._checkpoint = fail
    if point == "input_committed":
        with pytest.raises(Crash):
            session._commit_input("do it", "k")
        session = Session(host, session_id="s")
    turn = session._commit_input("do it", "k")["turn_id"]
    if point in {"delegation_recorded", "mission_created"}:
        with pytest.raises(Crash):
            asyncio.run(session._delegations.delegate(turn, "c1", SPEC))
        session = Session(host, session_id="s")
        asyncio.run(session._delegations.recover())
    receipt = asyncio.run(session._delegations.delegate(turn, "c1", SPEC))
    assert len(host.made) == 1
    host.finish(receipt["mission_id"])
    if point == "inbox_written":
        with pytest.raises(Crash):
            session._inbox.catch_up()
        session = Session(host, session_id="s")
    session._inbox.catch_up()
    session._inbox.catch_up()
    assert len(session.inbox()) == 1
    events = session._store.events(0)
    assert sum(e["kind"] == "result_ready" for e in events) == 1
    assert "must not escape" not in str(events)
    first = session._commit_input("read result", "result")
    replay = session._commit_input("read result", "result")
    assert first == replay and first["inbox_ids"]
    # Freezing an input is not evidence that its result reached committed history.
    assert session._commit_input("next", "next")["inbox_ids"] == first["inbox_ids"]
    assert all(n["applied_turn_id"] is None for n in session.inbox())


def test_cancel_creation_then_recover_and_completed_is_immutable(tmp_path):
    host, session = make_session(tmp_path)
    turn = session._commit_input("do it", "k")["turn_id"]

    def fail(point):
        if point == "delegation_recorded":
            raise Crash()

    session._checkpoint = fail
    with pytest.raises(Crash):
        asyncio.run(session._delegations.delegate(turn, "c", SPEC))
    [pending] = session.tasks()
    session.cancel_task(pending["delegation_id"])
    session = Session(host, session_id="s")
    asyncio.run(session._delegations.recover())
    [task] = session.tasks()
    assert task["status"] == "CANCELLED" and task["mission_id"] is None
    assert host.made == {} and host.cancelled == []
    completed = asyncio.run(session._delegations.delegate("completed-turn", "completed", SPEC))
    host.finish(completed["mission_id"])
    assert session.cancel_task(completed["mission_id"])["status"] == "COMPLETED"
    assert host.cancelled == []
    with pytest.raises(Exception, match="permission_denied"):
        session.task("foreign")


def test_respond_version_scope_and_human_only_ack(tmp_path):
    host, session = make_session(tmp_path)
    turn = session._commit_input("do it", "k")["turn_id"]
    mid = asyncio.run(session._delegations.delegate(turn, "c", SPEC))["mission_id"]
    host.requests = [{"question_id": "q", "mission_id": mid, "state": "PENDING", "version": 2}]
    with pytest.raises(Exception, match="stale_request"):
        session.respond("q", "answer", version=1, answer="yes")
    with pytest.raises(Exception, match="permission_denied"):
        session.respond("foreign", "approve", version=2)
    assert session.respond("q", "answer", version=2, answer="yes")["answered"]
    assert host.decisions[0]["expected_version"] == 2
    session._inbox.catch_up()
    host.requests[0]["state"] = "ANSWERED"
    with pytest.raises(Exception, match="stale_request"):
        session.respond("q", "answer", version=2, answer="yes")
    host.finish(mid)
    session._inbox.catch_up()
    [notice] = session.inbox()
    assert session.ack(notice["event_id"])["acked"]
    assert session.ack(notice["event_id"])["acked"]


def test_real_v2_pool_tools_history_budget_and_restore(tmp_path):
    async def case():
        seen = []
        script = _chat_script([("device_status", {}), "The light has no battery.", "I remember."])
        options = dict(
            principal=Principal("u", "User"),
            provider=ScriptedProvider(chat=script),
            counter=FixtureWordCounter(),
            tools=[_device_tool(seen)],
            require_acceptance=False,
        )
        session = await Session.open(tmp_path / "host", **options)
        try:
            reply = await session.send("Which device?", idempotency_key="k")
            assert reply["state"] == "committed" and seen
            assert session.tasks() == []
            assert "-chat-v3-" in session._chat.profile_id
            assert session._host.chat_service.profile_id.endswith("-chat-v1")
            assert await session.send("Which device?", idempotency_key="k") == reply
            budget = session.budget()
            assert budget["accounting"] == "references_only"
            assert session._host.global_budget_status()["reserved_tokens"] == 0
        finally:
            await session.close()
        session = await Session.open(tmp_path / "host", **options)
        try:
            restored = await session.send("Remember?", idempotency_key="k2")
            assert restored["agent_id"] == reply["agent_id"]
            assert any("Which device?" in str(m.content) for m in script.asked[-1].messages)
            stream = session.events(after=0)
            event = await asyncio.wait_for(anext(stream), 5)
            assert event["session_id"] == "default" and event["schema_version"] == 1
            await stream.aclose()
        finally:
            await session.close()

    asyncio.run(case())


def test_real_control_command_creates_one_mission_without_domain_tool(tmp_path):
    async def case():
        script = _chat_script([("delegate_task", SPEC), ("delegate_task", SPEC), "Accepted."])
        session = await Session.open(
            tmp_path / "host",
            principal=Principal("u", "User"),
            provider=ScriptedProvider(chat=script),
            counter=FixtureWordCounter(),
            require_acceptance=False,
        )
        try:
            reply = await session.send("Write a report", idempotency_key="k")
            assert reply["state"] == "committed", reply
            assert len(session.tasks()) == 1, (reply, session._chat._assembled.gateway.calls)
            assert "delegate_task" not in session._host.tools
            assert [c["outcome"] for c in reply["tool_calls"]] == [
                "succeeded",
                "rejected:rejected",
            ], (
                [
                    (c.get("error_code"), c.get("stage"))
                    for c in session._chat._assembled.gateway.calls
                ],
                str(session._host.orchestrator._recovery.report),
            )
            assert len(session._host.missions()) == 1
            assert await session.send("Write a report", idempotency_key="k") == reply
        finally:
            await session.close()

    asyncio.run(case())


def test_live_text_pieces_are_ordered_and_never_replayed(tmp_path):
    async def case():
        _, session = make_session(tmp_path)
        row = session._commit_input("hello", "k")
        session._current_input = row
        stream = session.events()
        assert (await anext(stream))["kind"] == "input_committed"
        waiting = asyncio.create_task(anext(stream))
        await asyncio.sleep(0)
        session._piece({"text": "one", "generation": 1})
        session._piece({"text": "two", "generation": 1})
        with session._store.transaction():
            session._store.event("turn_committed", key="done", turn_id=row["turn_id"])
        one = await asyncio.wait_for(waiting, 2)
        two = await asyncio.wait_for(anext(stream), 2)
        done = await asyncio.wait_for(anext(stream), 2)
        assert [one["kind"], two["kind"], done["kind"]] == [
            "text_delta",
            "text_delta",
            "turn_committed",
        ]
        assert one["seq"] < two["seq"] < done["seq"]
        assert all(e["kind"] != "text_delta" for e in session._store.events(0))
        await stream.aclose()

    asyncio.run(case())


def test_approval_binding_version_expiration_and_identity_fields(tmp_path):
    host, session = make_session(tmp_path)
    turn = session._commit_input("do it", "k")["turn_id"]
    mid = asyncio.run(session._delegations.delegate(turn, "c", SPEC))["mission_id"]
    approval = {
        "request_id": "a",
        "mission_id": mid,
        "state": "PENDING",
        "binding": {"revision": 1},
        "expires_at": 9999999999,
    }
    host.approvals = lambda mission_id: [approval]
    host.decide = lambda rid, decision, **fields: (
        host.decisions.append((rid, decision, fields)) or {"ok": True}
    )
    session._inbox.catch_up()
    event = next(e for e in session._store.events(0) if e["kind"] == "needs_response")
    version = event["payload"]["version"]
    with pytest.raises(Exception, match="invalid_request"):
        session.respond("a", "approve", version=version, mission_id="foreign")
    session.respond("a", "approve", version=version)
    assert "expected_version" not in host.decisions[0][2]
    approval["binding"] = {"revision": 2}
    with pytest.raises(Exception, match="stale_request"):
        session.respond("a", "approve", version=version)
    approval["expires_at"] = 1
    session._inbox.catch_up()
    current = [e for e in session._store.events(0) if e["kind"] == "needs_response"][-1]["payload"][
        "version"
    ]
    with pytest.raises(Exception, match="stale_request"):
        session.respond("a", "approve", version=current)
    host.approvals = lambda mission_id: []
    with pytest.raises(Exception, match="stale_request"):
        session.respond("a", "approve", version=current)


@pytest.mark.parametrize(
    "decision,fields",
    [
        ("approve", {"nonce": "auto-approve"}),
        ("review_pass", {"nonce": "auto-review", "note": "Auto mode confirmation"}),
        (
            "arbitrate",
            {"ruling": "pass", "basis": "Auto mode confirmation", "nonce": "auto-arbitrate"},
        ),
    ],
)
def test_session_respond_forwards_bound_approval_decision_fields(tmp_path, decision, fields):
    host, session = make_session(tmp_path)
    turn = session._commit_input("do it", "k")["turn_id"]
    mid = asyncio.run(session._delegations.delegate(turn, "c", SPEC))["mission_id"]
    request = {"request_id": "auto-request", "mission_id": mid, "state": "PENDING"}
    host.approvals = lambda mission_id: [request]
    host.decide = lambda rid, command, **values: (
        host.decisions.append((rid, command, values)) or {"ok": True}
    )
    session._inbox.catch_up()
    event = next(e for e in session._store.events(0) if e["kind"] == "needs_response")
    assert session.respond(
        "auto-request", decision, version=event["payload"]["version"], **fields
    ) == {"ok": True}
    assert host.decisions == [("auto-request", decision, fields)]
    with pytest.raises(Exception, match="invalid_request"):
        session.respond(
            "auto-request",
            decision,
            version=event["payload"]["version"],
            actor_id="other",
            **fields,
        )
    request["state"] = "DECIDED"
    with pytest.raises(Exception, match="stale_request"):
        session.respond("auto-request", decision, version=event["payload"]["version"], **fields)


def test_real_mission_result_inbox_next_turn_and_cold_events(tmp_path):
    async def case():
        script = _chat_script([("delegate_task", SPEC), "Accepted.", "The report is ready."])
        options = dict(
            principal=Principal("u", "User"),
            provider=ScriptedProvider(chat=script),
            counter=FixtureWordCounter(),
            require_acceptance=False,
            settings=HostSettings(tick_active_seconds=0.01, tick_idle_seconds=0.01),
        )
        root = tmp_path / "host"
        session = await Session.open(root, **options)
        try:
            await session.send("Write a report", key="k")
            stream = session.events()
            result = None
            async with asyncio.timeout(60):
                async for event in stream:
                    if event["kind"] == "result_ready":
                        result = event
                        break
            await stream.aclose()
            assert result["payload"]["status"] == "COMPLETED"
            [task] = session.tasks()
            artifacts = task["snapshot"]["snapshot"]["artifacts"]
            assert session._host.artifact_read(artifacts[0]["id"])["content"]
            used_before = session._host.global_budget_status()["used_tokens"]
            from agent_orchestrator.orchestrator.budget_accounts import global_account_id

            store = session._host.store
            ledger = session._host.orchestrator.commit.ledger
            available = session._host.global_budget_status()["remaining_tokens"]
            with store.transaction():
                ledger.reserve(
                    account_id=global_account_id(store.now),
                    subject_id="test-budget-pressure",
                    tokens=available,
                    counts_attempt=False,
                    mission_id="chat",
                )
            assert session._host.global_budget_status()["remaining_tokens"] == 0
            assert session.task(task["mission_id"])["status"] == "COMPLETED"
            reply = await session.send("What happened?", key="k2")
            assert reply["state"] == "committed"
            assert any("task_result" in str(m.content) for m in script.asked[-1].messages)
            assert session._host.global_budget_status()["used_tokens"] - used_before == (
                reply["usage"]["input_tokens"] + reply["usage"]["output_tokens"]
            )
            assert len(session.inbox()) == 1
            with store.transaction():
                ledger.settle(subject_id="test-budget-pressure")
            assert session._host.global_budget_status()["reserved_tokens"] == 0
        finally:
            await session.close()
        session = await Session.open(root, **options)
        try:
            stream = session.events(after=result["seq"] - 1)
            restored = await asyncio.wait_for(anext(stream), 2)
            assert restored == result
            assert len(session.inbox()) == 1 and len(session.tasks()) == 1
            await stream.aclose()
        finally:
            await session.close()

    asyncio.run(case())


def test_sources_validation_and_untrusted_model_identity(tmp_path):
    _, session = make_session(tmp_path)
    turn = session._commit_input("do it", "k")["turn_id"]
    for spec in (
        {**SPEC, "principal_id": "other"},
        {**SPEC, "success_criteria": ["x"] * 13},
        {**SPEC, "sources": [{"path": "../escape", "content": "x"}]},
        {**SPEC, "sources": [{"path": str(i), "content": "x"} for i in range(9)]},
    ):
        with pytest.raises(Exception, match="invalid_arguments"):
            asyncio.run(session._delegations.delegate(turn, "call", spec))
    assert session.tasks() == []


def test_result_reserve_covers_the_frozen_agent_limit(tmp_path):
    async def case():
        session = await Session.open(
            tmp_path / "host",
            principal=Principal("u", "User"),
            provider=ScriptedProvider(chat=_chat_script([("delegate_task", SPEC), "Accepted."])),
            counter=FixtureWordCounter(),
            require_acceptance=False,
        )
        try:
            await session.send("Write a report", key="k")
            [task] = session.tasks()
            subject = session._result_subject(task["delegation_id"])
            store = session._host.store
            reservation = store.connection.execute(
                "SELECT reserved_tokens FROM budget_reservations WHERE subject_id=?", (subject,)
            ).fetchone()
            window = session._host.settings.context_input_tokens + 131072
            assert reservation[0] == session.policy.max_model_calls * window
        finally:
            await session.close()

    asyncio.run(case())


def test_budget_refusal_does_not_leave_a_recovery_loop(tmp_path, monkeypatch):
    host, session = make_session(tmp_path)
    turn = session._commit_input("do it", "k")["turn_id"]
    from agent_orchestrator.host import SessionError

    def exhausted(row):
        raise SessionError("budget_exhausted")

    monkeypatch.setattr(session, "_reserve_result", exhausted)
    with pytest.raises(Exception, match="budget_exhausted"):
        asyncio.run(session._delegations.delegate(turn, "c", SPEC))
    assert len(host.made) == 0
    asyncio.run(session._delegations.recover())
    assert all(task["status"] == "REJECTED" for task in session.tasks())


def test_control_reconciliation_uses_durable_turn_binding(tmp_path):
    from simple_harness.contracts import CallId, RunId, freeze_json

    async def case():
        options = dict(
            principal=Principal("u", "User"),
            counter=FixtureWordCounter(),
            provider=ScriptedProvider(chat=_chat_script([("delegate_task", SPEC), "Accepted."])),
            require_acceptance=False,
        )
        session = await Session.open(tmp_path / "host", **options)
        try:
            reply = await session.send("Write a report", key="k")
            [call] = reply["tool_calls"]
            effect = SimpleNamespace(
                tool_name="delegate_task",
                arguments=freeze_json(SPEC),
                run_id=RunId(reply["agent_id"]),
                call_id=CallId(call["call_id"]),
            )
            before = session.tasks()[0]["mission_id"]
        finally:
            await session.close()
        session = await Session.open(tmp_path / "host", **options)
        try:
            observation = await session._chat._assembled.gateway.observe(effect)
            assert str(observation.state) == "completed"
            assert len(session.tasks()) == 1 and session.tasks()[0]["mission_id"] == before
        finally:
            await session.close()

    asyncio.run(case())


def test_polling_unchanged_mission_does_not_reproject_or_write(tmp_path):
    host, session = make_session(tmp_path)
    turn = session._commit_input("do it", "k")["turn_id"]
    mid = asyncio.run(session._delegations.delegate(turn, "c", SPEC))["mission_id"]
    host.finish(mid)
    connection = sqlite3.connect(":memory:")
    connection.execute("CREATE TABLE events(mission_id TEXT, seq INTEGER)")
    connection.execute("INSERT INTO events VALUES(?,1)", (mid,))
    host.store = SimpleNamespace(
        connection=connection, read_view=nullcontext, list_actions=lambda mid: []
    )
    reads = []
    original = host.events

    def events(*args, **kwargs):
        reads.append(mid)
        return original(*args, **kwargs)

    host.events = events
    session._inbox.catch_up()
    changes = session._store.connection.total_changes
    session._inbox.catch_up()
    assert reads == [mid]
    assert session._store.connection.total_changes == changes
    connection.close()


def test_combined_inbox_releases_every_result_allowance(tmp_path):
    async def case():
        session = await Session.open(
            tmp_path / "host",
            principal=Principal("u", "User"),
            provider=ScriptedProvider(chat=lambda request: "Both tasks stopped."),
            counter=FixtureWordCounter(),
            require_acceptance=False,
        )
        try:
            # Seed two completed input turns before the pump gets CPU time.
            for index in range(2):
                row = session._commit_input(f"request {index}", f"k{index}")
                receipt = await session._delegations.delegate(row["turn_id"], f"c{index}", SPEC)
                session.cancel_task(receipt["mission_id"])
                with session._store.transaction():
                    row["receipt"] = {"state": "committed", "text": "Accepted."}
                    session._store.put("turns", row["idempotency_key"], row)
            reply = await session.send("Report both results", key="results")
            assert reply["state"] == "committed"
            assert len(session.inbox()) == 2
            assert session._host.global_budget_status()["reserved_tokens"] == 0
        finally:
            await session.close()

    asyncio.run(case())


@pytest.mark.parametrize(
    "point", ["input_committed", "delegation_recorded", "mission_created", "inbox_written"]
)
def test_process_exit_and_real_mission_recovery(tmp_path, point):
    command = [sys.executable, str(Path(__file__).resolve()), str(tmp_path), point]
    first = subprocess.run(command, capture_output=True, text=True, timeout=90)
    assert first.returncode == 77, first.stderr[-3000:]
    recovered = subprocess.run([*command, "resume"], capture_output=True, text=True, timeout=90)
    assert recovered.returncode == 0, recovered.stderr[-3000:]


async def process_worker(root, point, resume):
    import agent_orchestrator.orchestrator.recovery_coordinator as recovery

    # Process identity is the only OS port unavailable in the offline sandbox.
    recovery.process_identity = lambda pid: (
        {"process_started_at": "session-test-process"} if pid == os.getpid() else None
    )

    def answer(request):
        last = request.messages[-1]
        if str(last.role) == "tool":
            return "Accepted."
        if "task_result" in str(last.content):
            return "The report is ready."
        return "delegate_task", SPEC

    session = await Session.open(
        root,
        principal=Principal("u", "User"),
        provider=ScriptedProvider(chat=answer),
        counter=FixtureWordCounter(),
        require_acceptance=False,
        settings=HostSettings(tick_active_seconds=0.01, tick_idle_seconds=0.01),
    )

    def crash(name):
        if not resume and name == point:
            os._exit(77)

    session._checkpoint = crash
    try:
        await session.send("Write a report", key="original")
        stream = session.events()
        async with asyncio.timeout(75):
            async for event in stream:
                if event["kind"] == "result_ready":
                    break
        await stream.aclose()
        if resume:
            assert len(session._host.missions()) == 1
            assert len(session.inbox()) == 1
            reply = await session.send("What happened?", key="result")
            assert reply["state"] == "committed"
            assert len(session._host.missions()) == 1
            assert len([e for e in session._store.events(0) if e["kind"] == "result_ready"]) == 1
    finally:
        await session.close()


if __name__ == "__main__":
    asyncio.run(process_worker(Path(sys.argv[1]), sys.argv[2], len(sys.argv) > 3))


def test_inbox_cursor_covers_hidden_internal_events_and_stops_polling(tmp_path):
    """任务库里有对外不展示的内部事件（RowsWritten 之类）：游标必须追到原始事件尾，
    否则每一拍都重读任务快照，三个子会话空闲时 CPU 常年 30%。"""

    class Tail:
        def __init__(self, host):
            self.host = host

        def fetchone(self):
            mid = self.mid
            return (len(self.host.event_rows[mid]) + 1,)  # 多一条隐藏的内部事件

    class Connection:
        def __init__(self, host):
            self.host = host

        def execute(self, _sql, params):
            tail = Tail(self.host)
            tail.mid = params[0]
            return tail

    class MissionStore:
        def __init__(self, host):
            self.connection = Connection(host)

        def read_view(self):
            from contextlib import nullcontext

            return nullcontext()

        def list_actions(self, mission_id):
            return []

    host, session = make_session(tmp_path)
    host.store = MissionStore(host)
    snapshots = []
    original = host.snapshot
    host.snapshot = lambda mid: (snapshots.append(mid), original(mid))[1]
    asyncio.run(session._delegations.delegate("turn-1", "call-1", SPEC))
    host.finish("mission-1")
    session._inbox.catch_up()
    assert [n["status"] for n in session.inbox()] == ["COMPLETED"]
    assert session._store.get("cursors", "mission-1") == 2
    before = len(snapshots)
    for _ in range(5):
        session._inbox.catch_up()
    assert len(snapshots) == before
