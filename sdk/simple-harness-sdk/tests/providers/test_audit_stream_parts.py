# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""从流式适配器检查预览、耐久字节与进程恢复的边界。"""

import asyncio
import hashlib
import json
import multiprocessing
import signal
import threading
from contextlib import asynccontextmanager, contextmanager
from unittest.mock import patch

import httpx
import pytest

from simple_harness.contracts import Message, RequestId, RunId
from simple_harness.execution.budget import BudgetPolicy
from simple_harness.execution.content_store import read_object
from simple_harness.execution.dispatch import (
    ProviderInvocationCoordinator,
    ProviderInvocationUnknownError,
)
from simple_harness.execution.sqlite import Database, SqliteExecutionUnitOfWork
from simple_harness.providers import (
    CancelToken,
    OpenAICompatibleProvider,
    ProviderProtocolError,
    ProviderRequest,
    Secret,
)


def event(value):
    return b"data: " + json.dumps(value, ensure_ascii=False).encode() + b"\n\n"


def delta(fields, finish=None):
    return event({"choices": [{"index": 0, "delta": fields, "finish_reason": finish}]})


DONE = b"data: [DONE]\n\n"
USAGE = {"prompt_tokens": 5, "completion_tokens": 4, "total_tokens": 9}


@contextmanager
def execution(path):
    with Database.open(path) as db:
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
            run_id="r", owner_id="owner", namespace="runtime.kernel", now=2, lease_ttl_seconds=30
        )
        yield db, uow, lease


class Bytes(httpx.AsyncByteStream):
    def __init__(self, chunks):
        self.chunks = chunks

    async def __aiter__(self):
        for chunk in self.chunks:
            if isinstance(chunk, Exception):
                raise chunk
            if callable(chunk):
                await chunk()
            else:
                yield chunk


@asynccontextmanager
async def adapter(chunks, preview=None):
    transport = httpx.MockTransport(
        lambda _: httpx.Response(
            200, headers={"content-type": "text/event-stream"}, stream=Bytes(chunks)
        )
    )
    async with httpx.AsyncClient(transport=transport) as client:
        provider = OpenAICompatibleProvider(
            client, "https://relay", "m", Secret("wire-key"), stream=True, thinking="enabled"
        )
        if preview is not None:
            provider.delta_sink = lambda request, text: preview.append(text)
        yield provider


async def invoke(uow, lease, chunks, *, preview=None, cancel=None, request_id="q"):
    async with adapter(chunks, preview) as provider:
        coord = ProviderInvocationCoordinator(
            uow=uow,
            provider=provider,
            budget_policy=BudgetPolicy(refuse_on_unknown=False),
            clock=lambda: 3.0,
        )
        return await coord.invoke(
            RunId("r"),
            ProviderRequest(RequestId(request_id), (Message("user", "hi"),)),
            cancel=cancel or CancelToken(),
            execution_lease=lease,
        )


def evidence(db):
    attempt = db.connection.execute("SELECT * FROM provider_attempts").fetchone()
    rows = list(db.connection.execute("SELECT * FROM audit_stream_parts ORDER BY seq"))
    assert [r["seq"] for r in rows] == list(range(len(rows)))
    offsets = {}
    for r in rows:
        assert r["attempt_id"] == attempt["attempt_id"]
        key = r["channel"], r["source_field"], r["block_index"]
        assert r["byte_offset"] == offsets.get(key, 0)
        assert r["sha256"] == hashlib.sha256(r["content"]).hexdigest()
        offsets[key] = r["byte_offset"] + len(r["content"])
        assert offsets[key] == r["confirmed_offset"]
    assert sum(offsets.values()) == attempt["confirmed_offset"]
    return attempt, rows


@pytest.fixture
def parts_before_seal(monkeypatch):
    rows = []
    finish = SqliteExecutionUnitOfWork.finish_provider_attempt

    def inspect(self, attempt_id, **kwargs):
        _, confirmed = evidence(self.database)
        rows.extend(confirmed)
        return finish(self, attempt_id, **kwargs)

    monkeypatch.setattr(SqliteExecutionUnitOfWork, "finish_provider_attempt", inspect)
    return rows


def sealed_attempt(db):
    attempt = db.connection.execute("SELECT * FROM provider_attempts").fetchone()
    assert attempt["status"] == "succeeded"
    assert (
        db.connection.execute(
            "SELECT count(*) FROM audit_stream_parts WHERE attempt_id=? AND channel!='error'",
            (attempt["attempt_id"],),
        ).fetchone()[0]
        == 0
    )
    return attempt


def channel(rows, name):
    return b"".join(r["content"] for r in rows if r["channel"] == name).decode()


@pytest.mark.parametrize(
    ("bound_id", "callback_fails"), [("q", False), ("q", True), ("other", False)]
)
def test_reasoning_preview_receives_only_clean_text_and_cannot_abort_call(
    tmp_path, parts_before_seal, caplog, bound_id, callback_fails
):
    from simple_harness.providers.openai_compatible import reasoning_preview

    previews = []

    def observe(text):
        previews.append(text)
        if callback_fails:
            raise RuntimeError("preview unavailable")

    chunks = [
        delta({"reasoning_content": "before Bea"}),
        delta({"reasoning_content": "rer abcdefgh after "}),
        delta({"reasoning_details": [{"type": "reasoning.encrypted", "data": "sealed"}]}),
        delta({"reasoning_details": [{"type": "opaque_ref", "ref": "reference"}]}),
        delta({"reasoning_details": [{"type": "vendor.unknown", "value": "unknown"}]}),
        delta({"content": "answer"}, "stop"),
        event({"choices": [], "usage": USAGE}),
        DONE,
    ]
    with execution(tmp_path / "e.db") as (db, uow, lease):
        token = reasoning_preview.set((bound_id, observe))
        try:
            result = asyncio.run(invoke(uow, lease, chunks))
        finally:
            reasoning_preview.reset(token)
        sealed_attempt(db)
    assert result.message.content == "answer"
    rows = parts_before_seal
    assert {"opaque", "opaque_ref", "unrecognized"} <= {r["channel"] for r in rows}
    assert channel(rows, "reasoning") == "before <redacted:bearer_token> after "
    expected = [r["content"].decode() for r in rows if r["channel"] == "reasoning"]
    assert previews == (expected if bound_id == "q" else [])
    assert ("reasoning preview failed" in caplog.text) == callback_fails


def test_success_projects_ui_and_audit_but_executes_original_arguments(tmp_path, parts_before_seal):
    ui = []
    args = '{"password":"private value","number":42}'
    cipher = "sk-ciphertext-unchanged"
    chunks = [
        delta({"content": "前文 sk-", "reasoning": "思考 Bea", "reasoning_content": "思考 Bea"}),
        delta(
            {
                "content": "123456789 后文",
                "reasoning": "rer abcdefgh",
                "reasoning_content": "rer abcdefgh",
            }
        ),
        delta({"reasoning_details": [{"type": "reasoning.encrypted", "data": cipher}]}),
        delta(
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "type": "function",
                        "id": "call",
                        "function": {"name": "lookup", "arguments": args[:8]},
                    }
                ]
            }
        ),
        delta({"tool_calls": [{"index": 0, "function": {"arguments": args[8:]}}]}, "tool_calls"),
        event({"choices": [], "usage": USAGE}),
        DONE,
    ]
    with execution(tmp_path / "e.db") as (db, uow, lease):
        # UTF-8 多字节和行尾都可跨传输片。
        raw = b"".join(chunks)
        result = asyncio.run(
            invoke(uow, lease, [raw[i : i + 5] for i in range(0, len(raw), 5)], preview=ui)
        )
        attempt = sealed_attempt(db)
        rows = parts_before_seal
        assert (
            attempt["status"] == "succeeded"
            and json.loads(attempt["usage_json"])["total_tokens"] == 9
        )
        assert (
            channel(rows, "body")
            == "".join(ui)
            == result.message.content
            == "前文 <redacted:api_key_sk> 后文"
        )
        assert channel(rows, "reasoning") == "思考 <redacted:bearer_token>"
        assert result.reasoning_content == channel(rows, "reasoning")
        assert result.private_reasoning_content == "思考 Bearer abcdefgh"
        assert channel(rows, "opaque") == cipher
        assert json.loads(channel(rows, "tool_arguments")) == {
            "password": "[REDACTED]",
            "number": 42,
        }
        assert dict(result.tool_calls[0].arguments) == json.loads(args)
        assert [r["channel"] for r in rows if r["channel"] in {"finish", "usage", "done"}] == [
            "finish",
            "usage",
            "done",
        ]
        logical = json.loads(
            db.connection.execute("SELECT response_json FROM provider_invocations").fetchone()[0]
        )
        assert logical["tool_calls"][0]["arguments"] == json.loads(args)
        assert (logical["content_ref"], logical["reasoning_ref"]) == (
            attempt["content_ref"],
            attempt["reasoning_ref"],
        )


@pytest.mark.parametrize(
    "fault",
    [
        "timeout",
        "disconnect",
        "cancel",
        "bad_json",
        "sse_error",
        "missing_done",
        "half_line",
        "half_utf8",
    ],
)
def test_interruptions_seal_only_confirmed_data(tmp_path, fault):
    token = CancelToken()

    async def cancel():
        token.cancel()
        await asyncio.Event().wait()

    tail = {
        "timeout": httpx.ReadTimeout("idle"),
        "disconnect": httpx.ReadError("reset"),
        "cancel": cancel,
        "bad_json": b'data: broken {"password":"private"}\n\n',
        "sse_error": event({"error": {"message": "relay failed", "token": "private"}}),
        "missing_done": b"",
        "half_line": b'data: {"tail":"saved',
        "half_utf8": b'data: {"tail":"saved\xe4\xb8',
    }[fault]
    with execution(tmp_path / "e.db") as (db, uow, lease):
        with pytest.raises((ProviderInvocationUnknownError, ProviderProtocolError)):
            asyncio.run(
                invoke(
                    uow,
                    lease,
                    [delta({"content": "prefix", "reasoning": "memo"}), tail],
                    cancel=token,
                )
            )
        attempt, rows = evidence(db)
        assert attempt["status"] == "partial"
        assert channel(rows, "body") == "prefix" and channel(rows, "reasoning") == "memo"
        block = read_object(db, "attempt_reasoning", attempt["reasoning_ref"])[0]
        assert attempt["content_ref"] is None and block["content"] is None
        assert block["completeness"] == "partial" and block["confirmed_offset"] == 4
        if fault in ("sse_error", "bad_json", "half_line", "half_utf8"):
            assert {
                "sse_error": "relay failed",
                "bad_json": "broken",
                "half_line": "saved",
                "half_utf8": "saved",
            }[fault] in channel(rows, "error")
            assert "private" not in channel(rows, "error")


@pytest.mark.parametrize(
    ("field", "size"), [("reasoning", 4 * 1024 * 1024 + 1), ("content", 16 * 1024 * 1024 + 1)]
)
def test_protocol_limit_keeps_sqlite_prefix_without_spooling(tmp_path, field, size):
    chunk_size = 256 * 1024
    chunks = [delta({field: "x" * min(chunk_size, size - i)}) for i in range(0, size, chunk_size)]
    with execution(tmp_path / "e.db") as (db, uow, lease):
        with pytest.raises(ProviderProtocolError):
            asyncio.run(invoke(uow, lease, [*chunks, delta({}, "stop"), DONE]))
        attempt, rows = evidence(db)
        assert attempt["status"] == "partial"
        data = channel(rows, "reasoning" if field == "reasoning" else "body")
        assert len(data) >= size - 1 and set(data) == {"x"}
        assert max(r["segment_index"] for r in rows) > 1
        assert all(len(r["content"]) <= 32768 for r in rows)
        assert not any(p.is_file() for p in (tmp_path / "content").rglob("*"))


def test_overflow_masks_suspect_until_boundary_and_records_rule(tmp_path, parts_before_seal):
    chunks = [
        delta({"content": "safe Bearer " + "A" * 4090}),
        delta({"content": "A" * 30 + "B" * 9000}),
        delta({"content": "! recovered"}, "stop"),
        DONE,
    ]
    ui = []
    with execution(tmp_path / "e.db") as (db, uow, lease):
        result = asyncio.run(invoke(uow, lease, chunks, preview=ui))
        rows = parts_before_seal
        public = channel(rows, "body")
        assert public == "".join(ui) == result.message.content
        assert public.startswith("safe ") and public.endswith("! recovered")
        assert "AAAA" not in public and "BBBB" not in public
        assert any(
            "sensitive_prefix_overflow" in json.loads(r["redaction_rules_json"]) for r in rows
        )


def test_blocked_sqlite_commit_cannot_delay_preview_or_queue_new_input(tmp_path, monkeypatch):
    ui = []
    started, release = threading.Event(), threading.Event()
    original = SqliteExecutionUnitOfWork.append_stream_parts
    reads = []

    def commit(self, *args):
        started.set()
        assert release.wait(5)
        original(self, *args)

    monkeypatch.setattr(SqliteExecutionUnitOfWork, "append_stream_parts", commit)

    async def next_read():
        reads.append(True)

    async def run(uow, lease):
        task = asyncio.create_task(
            invoke(
                uow,
                lease,
                [
                    delta({"content": "x" * 32768}),
                    next_read,
                    delta({"content": "tail"}, "stop"),
                    DONE,
                ],
                preview=ui,
            )
        )
        try:
            assert await asyncio.to_thread(started.wait, 3)
            assert "".join(ui) == "x" * 32768 and not reads
        finally:
            release.set()
        await task
        assert reads

    with execution(tmp_path / "e.db") as (db, uow, lease):
        asyncio.run(run(uow, lease))
        attempt = sealed_attempt(db)
        assert read_object(db, "attempt_content", attempt["content_ref"])["body"] == "".join(ui)


def test_timer_fires_without_input_and_close_commits_short_tail():
    from simple_harness.providers.stream_parts import StreamPartsWriter

    batches = []
    timers = []

    class Timer:
        def cancel(self):
            pass

    def schedule(delay, callback):
        assert delay == 0.25
        timers.append(callback)
        return Timer()

    async def run():
        writer = StreamPartsWriter(batches.append, call_later=schedule)
        await writer.append("body", "content", 0, "one")
        assert not batches and len(timers) == 1
        timers.pop()()
        await writer.ready()
        assert len(batches) == 1
        await writer.append("body", "content", 0, "two")
        await writer.close()
        assert len(batches) == 2

    asyncio.run(run())


def block_before_second_commit(path, blocked):
    original = SqliteExecutionUnitOfWork.append_stream_parts

    def commit(self, attempt_id, parts):
        if parts[0].seq:
            blocked.set()
            threading.Event().wait()
        original(self, attempt_id, parts)

    with (
        execution(path) as (_, uow, lease),
        patch.object(SqliteExecutionUnitOfWork, "append_stream_parts", commit),
    ):
        asyncio.run(
            invoke(uow, lease, [delta({"content": "x" * 32768}), delta({"content": "y" * 32768})])
        )


def test_process_death_recovers_open_attempt_at_last_ack(tmp_path):
    path = tmp_path / "killed.db"
    context = multiprocessing.get_context("spawn")
    blocked = context.Event()
    proc = context.Process(target=block_before_second_commit, args=(path, blocked))
    proc.start()
    try:
        assert blocked.wait(15)
        proc.kill()
        proc.join(10)
        assert proc.exitcode == -signal.SIGKILL
    finally:
        if proc.is_alive():
            proc.kill()
            proc.join()
        proc.close()

    async def recover(db):
        async with adapter([]) as provider:
            coord = ProviderInvocationCoordinator(
                uow=SqliteExecutionUnitOfWork(db),
                provider=provider,
                budget_policy=BudgetPolicy(refuse_on_unknown=False),
                clock=lambda: 99.0,
            )
            await coord.reconcile_incomplete()

    with Database.open(path) as db:
        attempt, rows = evidence(db)
        assert attempt["status"] == "started" and channel(rows, "body") == "x" * 32768
        asyncio.run(recover(db))
        after, kept = evidence(db)
        assert after["status"] == "partial" and after["confirmed_offset"] == 32768
        assert rows == kept
        assert (
            read_object(db, "attempt_reasoning", after["reasoning_ref"])[0]["completeness"]
            == "unavailable"
        )


@pytest.mark.parametrize("finished", [False, True])
def test_idle_input_and_finish_each_publish_before_another_byte(tmp_path, finished):
    ui = []

    async def run(db, uow, lease):
        polled = asyncio.Event()
        resume = asyncio.Event()

        async def pause():
            polled.set()
            await resume.wait()

        events = [delta({"content": "short"}, "stop" if finished else None), pause]
        if not finished:
            events.append(delta({}, "stop"))
        task = asyncio.create_task(invoke(uow, lease, [*events, DONE], preview=ui))
        try:
            await asyncio.wait_for(polled.wait(), 3)
            assert ui == ["short"]
            # finish 帧必须在请求更多字节前提交；未封口则允许空闲计时器触发。
            async with asyncio.timeout(3):
                while not db.connection.execute("SELECT 1 FROM audit_stream_parts").fetchone():
                    assert not finished
                    await asyncio.sleep(0.01)
            assert channel(evidence(db)[1], "body") == "short"
        finally:
            resume.set()
            await task

    with execution(tmp_path / "e.db") as (db, uow, lease):
        asyncio.run(run(db, uow, lease))


def test_cancel_in_middle_of_large_decoded_delta_drains_received_event(tmp_path, monkeypatch):
    token = CancelToken()
    started, release = threading.Event(), threading.Event()
    original = SqliteExecutionUnitOfWork.append_stream_parts

    def blocked(self, *args):
        started.set()
        assert release.wait(5)
        original(self, *args)

    monkeypatch.setattr(SqliteExecutionUnitOfWork, "append_stream_parts", blocked)
    body = "x" * (3 * 32768 + 5)

    async def run(uow, lease):
        task = asyncio.create_task(
            invoke(uow, lease, [delta({"content": body, "reasoning": "memo"})], cancel=token)
        )
        try:
            assert await asyncio.to_thread(started.wait, 2)
            token.cancel()
            await asyncio.sleep(0.01)
        finally:
            release.set()
        with pytest.raises(ProviderInvocationUnknownError):
            await task

    with execution(tmp_path / "e.db") as (db, uow, lease):
        asyncio.run(run(uow, lease))
        attempt, rows = evidence(db)
        assert attempt["status"] == "partial"
        assert channel(rows, "body") == body and channel(rows, "reasoning") == "memo"


def test_failed_second_transaction_retains_only_first_ack(tmp_path, monkeypatch):
    original = SqliteExecutionUnitOfWork.append_stream_parts

    def fail_second(self, attempt_id, parts):
        if parts[0].seq:
            raise OSError("test volume full")
        original(self, attempt_id, parts)

    monkeypatch.setattr(SqliteExecutionUnitOfWork, "append_stream_parts", fail_second)
    with execution(tmp_path / "e.db") as (db, uow, lease):
        with pytest.raises(ProviderInvocationUnknownError):
            asyncio.run(
                invoke(
                    uow,
                    lease,
                    [delta({"reasoning": "x" * 32768}), delta({"reasoning": "y"}, "stop"), DONE],
                )
            )
        attempt, rows = evidence(db)
        assert attempt["status"] == "partial" and attempt["confirmed_offset"] == 32768
        block = read_object(db, "attempt_reasoning", attempt["reasoning_ref"])[0]
        assert block["reason"] == "disk_failure" and block["confirmed_offset"] == 32768
        assert channel(rows, "reasoning") == "x" * 32768


def test_error_event_type_and_late_usage_before_broken_terminator(tmp_path):
    with execution(tmp_path / "e.db") as (db, uow, lease):
        with pytest.raises(ProviderProtocolError):
            asyncio.run(
                invoke(
                    uow,
                    lease,
                    [
                        delta({"content": "ok"}, "stop"),
                        event({"choices": [], "usage": USAGE}),
                        b"event: error\n" + event({"choices": [], "message": "relay issue"}),
                        DONE,
                    ],
                )
            )
        attempt, rows = evidence(db)
        assert attempt["status"] == "partial" and "relay issue" in channel(rows, "error")
        assert json.loads(attempt["usage_json"])["total_tokens"] == 9


@pytest.mark.parametrize(
    "chunks,forbidden",
    [
        (
            [
                "pre -----BEGIN RSA PRIVATE KEY-----\n",
                "a" * 5000,
                "\n-----END RSA PRIVATE KEY----- post",
            ],
            "aaaa",
        ),
        (
            [
                "pre -----BEGIN " + "A" * 4500,
                " PRIVATE KEY-----\nprivate material\n-----END RSA PRIVATE KEY-----",
            ],
            "private material",
        ),
        (["pre " + "BeArEr", "\t", "123456789 tail"], "123456789"),
    ],
)
def test_streamed_text_cannot_publish_secret_at_any_boundary(
    tmp_path, parts_before_seal, chunks, forbidden
):
    ui = []
    with execution(tmp_path / "e.db") as (db, uow, lease):
        reply = asyncio.run(
            invoke(
                uow,
                lease,
                [*[delta({"content": piece}) for piece in chunks], delta({}, "stop"), DONE],
                preview=ui,
            )
        )
        rows = parts_before_seal
        assert channel(rows, "body") == reply.message.content == "".join(ui)
        assert forbidden not in reply.message.content
        if any(len(piece.encode()) > 4096 for piece in chunks):
            assert any(
                "sensitive_prefix_overflow" in json.loads(r["redaction_rules_json"]) for r in rows
            )


def test_signed_blocks_and_cross_source_redaction_remain_separate(tmp_path, parts_before_seal):
    signature = "sk-protocol-signature-keep"
    options = [
        {"reasoning_details": [{"index": 0, "type": "thinking", "thinking": "first sk-"}]},
        {
            "reasoning_details": [
                {"index": 1, "type": "thinking", "thinking": "123456789", "signature": signature}
            ]
        },
    ]
    with execution(tmp_path / "e.db") as (db, uow, lease):
        reply = asyncio.run(
            invoke(
                uow, lease, [*(delta(o) for o in options), delta({"content": "ok"}, "length"), DONE]
            )
        )
        rows = parts_before_seal
        assert (
            channel(rows, "reasoning") == reply.reasoning_content == "first <redacted:api_key_sk>"
        )
        assert channel(rows, "opaque") == signature
        assert all(
            b.completeness == "truncated" and b.reason == "provider_length"
            for b in reply.reasoning_blocks
        )


def test_partial_arguments_redact_escaped_keys_and_invalid_token(tmp_path):
    args = ['{"pass', r'\u0077ord":"private value","field":', "Bearer ", "123456789"]

    def call(part):
        return delta({"tool_calls": [{"index": 0, "function": {"arguments": part}}]})

    with execution(tmp_path / "e.db") as (db, uow, lease):
        with pytest.raises(ProviderProtocolError):
            asyncio.run(
                invoke(
                    uow,
                    lease,
                    [*(call(p) for p in args), b'data: {"arguments":"{\\"token\\":\\"private tail'],
                )
            )
        _, rows = evidence(db)
        projected = channel(rows, "tool_arguments")
        assert "private value" not in projected and "123456789" not in projected
        assert "private tail" not in channel(rows, "error")
        assert "field" in projected and "[REDACTED]" in projected


def test_pending_prefix_is_held_from_preview_and_masked_on_disconnect(tmp_path):
    ui = []

    async def inspect_prefix():
        assert ui == ["safe "]

    with execution(tmp_path / "e.db") as (db, uow, lease):
        with pytest.raises(ProviderInvocationUnknownError):
            asyncio.run(
                invoke(
                    uow,
                    lease,
                    [delta({"content": "safe wire-ke"}), inspect_prefix, httpx.ReadError("reset")],
                    preview=ui,
                )
            )
        _, rows = evidence(db)
        assert channel(rows, "body") == "".join(ui) == "safe [REDACTED]"


def test_source_path_of_a_delayed_safe_prefix_is_preserved(tmp_path, parts_before_seal):
    parts = [
        {"type": "thinking", "thinking": "analysis"},
        {"type": "thinking", "thinking": " outward"},
    ]
    with execution(tmp_path / "e.db") as (db, uow, lease):
        reply = asyncio.run(
            invoke(
                uow,
                lease,
                [delta({"reasoning_details": parts}), delta({"content": "ok"}, "stop"), DONE],
            )
        )
        rows = parts_before_seal
        assert [b.content for b in reply.reasoning_blocks] == ["analysis", " outward"]
        assert (
            channel([r for r in rows if r["source_field"].endswith("[0].thinking")], "reasoning")
            == "analysis"
        )


def test_mixed_text_and_signed_content_keeps_private_replay_order(tmp_path, parts_before_seal):
    from simple_harness.providers.reasoning import REPLAY_FIELDS_KEY, REPLAY_TARGET_KEY

    blocks = [
        {"type": "text", "text": "analysis"},
        {"type": "signed_thinking", "thinking": "memo wire-key", "signature": "sk-signature-keep"},
        {"type": "text", "text": " ok"},
    ]

    async def run(uow, lease):
        ui = []
        reply = await invoke(uow, lease, [delta({"content": blocks}, "stop"), DONE], preview=ui)
        assert "".join(ui) == "analysis ok"
        assert reply.reasoning_content == "memo [REDACTED]"
        async with adapter([]) as provider:
            replay = Message(
                "assistant",
                reply.message.content,
                metadata={
                    REPLAY_FIELDS_KEY: reply.private_replay_fields,
                    REPLAY_TARGET_KEY: reply.private_replay_target,
                },
            )
            next_body = provider._request_payload(ProviderRequest(RequestId("next"), (replay,)))
        assert next_body["messages"][0]["content"] == blocks

    with execution(tmp_path / "e.db") as (db, uow, lease):
        asyncio.run(run(uow, lease))
        rows = parts_before_seal
        assert channel(rows, "body") == "analysis ok"
        assert channel(rows, "opaque") == "sk-signature-keep"


def test_runtime_source_digest_uses_durable_invocation_fields(tmp_path):
    from dataclasses import replace

    from agent_orchestrator.orchestrator.taskgraph_execution_sources import _document

    with execution(tmp_path / "e.db") as (db, uow, lease):
        asyncio.run(invoke(uow, lease, [delta({"content": "ok"}, "stop"), DONE]))
        invocation_id = db.connection.execute(
            "SELECT invocation_id FROM provider_invocations"
        ).fetchone()[0]
        record = uow.read_provider_invocation(invocation_id)
        snapshot = _document(record)
        assert snapshot["response_snapshot"]["content_ref"]
        assert record.response_json["message"]["content"] == "ok"
        assert snapshot == _document(record) == _document(replace(record, _request_reader=None))
        assert snapshot != _document(replace(record, engine_turn_id="other"))


def test_large_success_keeps_only_shared_response_objects(tmp_path):
    body = "字" * 24001
    thought = "long-reasoning " * 5000
    with execution(tmp_path / "e.db") as (db, uow, lease):
        ui = []
        reply = asyncio.run(
            invoke(
                uow,
                lease,
                [delta({"reasoning_content": thought, "content": body}, "stop"), DONE],
                preview=ui,
            )
        )
        attempt = sealed_attempt(db)
        assert db.connection.execute("SELECT count(*) FROM audit_stream_parts").fetchone()[0] == 0
        assert "".join(ui) == reply.message.content == body
        assert reply.reasoning_content == thought
        logical = json.loads(
            db.connection.execute("SELECT response_json FROM provider_invocations").fetchone()[0]
        )
        assert (logical["content_ref"], logical["reasoning_ref"]) == (
            attempt["content_ref"],
            attempt["reasoning_ref"],
        )
        expected_files = {
            logical["content_ref"],
            logical["reasoning_ref"],
            logical["private_continuation_ref"],
        }
        assert {p.name for p in db.content_root.rglob("*") if p.is_file()} == expected_files
        assert {
            r[0]
            for r in db.connection.execute(
                "SELECT object_ref FROM request_objects WHERE inline_bytes IS NULL"
            )
        } == expected_files
        assert read_object(db, "attempt_content", logical["content_ref"])["body"] == body
        assert (
            read_object(db, "attempt_reasoning", logical["reasoning_ref"])[0]["content"] == thought
        )
        assert body not in json.dumps(logical, ensure_ascii=False) and thought not in json.dumps(
            logical
        )


def test_success_cleanup_preserves_error_rows_and_other_attempts(tmp_path, monkeypatch):
    from simple_harness.providers.stream_parts import StreamPart

    with execution(tmp_path / "e.db") as (db, uow, lease):
        with pytest.raises(ProviderProtocolError):
            asyncio.run(invoke(uow, lease, [delta({"content": "interrupted"})]))
        partial, original_rows = evidence(db)
        finish = SqliteExecutionUnitOfWork.finish_provider_attempt

        def add_diagnostic(self, attempt_id, **kwargs):
            seq = db.connection.execute(
                "SELECT MAX(seq)+1 FROM audit_stream_parts WHERE attempt_id=?", (attempt_id,)
            ).fetchone()[0]
            self.append_stream_parts(
                attempt_id,
                [StreamPart(seq, "error", "data", 0, 0, 0, 0, (), bytearray(b"diagnostic"))],
            )
            return finish(self, attempt_id, **kwargs)

        monkeypatch.setattr(SqliteExecutionUnitOfWork, "finish_provider_attempt", add_diagnostic)
        asyncio.run(invoke(uow, lease, [delta({"content": "ok"}, "stop"), DONE], request_id="q2"))
        success = db.connection.execute(
            "SELECT * FROM provider_attempts WHERE status='succeeded'"
        ).fetchone()
        kept = db.connection.execute(
            "SELECT channel,content FROM audit_stream_parts WHERE attempt_id=?",
            (success["attempt_id"],),
        ).fetchall()
        assert [tuple(row) for row in kept] == [("error", b"diagnostic")]
        assert (
            db.connection.execute(
                "SELECT * FROM audit_stream_parts WHERE attempt_id=? ORDER BY seq",
                (partial["attempt_id"],),
            ).fetchall()
            == original_rows
        )


def test_failure_to_store_success_objects_keeps_confirmed_stream(tmp_path, monkeypatch):
    def full(*args):
        raise OSError("test content volume full")

    monkeypatch.setattr("simple_harness.execution.content_store._publish_blob", full)
    with execution(tmp_path / "e.db") as (db, uow, lease):
        thought = "z" * 70000
        with pytest.raises(ProviderInvocationUnknownError):
            asyncio.run(
                invoke(uow, lease, [delta({"content": "ok", "reasoning": thought}, "stop"), DONE])
            )
        attempt, rows = evidence(db)
        assert attempt["status"] == "partial" and attempt["content_ref"] is None
        assert channel(rows, "body") == "ok" and channel(rows, "reasoning") == thought
        block = read_object(db, "attempt_reasoning", attempt["reasoning_ref"])[0]
        assert block["content"] is None and block["confirmed_offset"] == len(thought)


def test_cleanup_and_success_objects_roll_back_together(tmp_path):
    with execution(tmp_path / "e.db") as (db, uow, lease):
        # 在同一连接上中断删除，检查其他连接依然只能读到封口前的事实。
        db.connection.execute(
            "CREATE TEMP TRIGGER reject_cleanup AFTER DELETE ON audit_stream_parts "
            "BEGIN SELECT RAISE(ABORT, 'interrupted seal'); END"
        )
        with pytest.raises(ProviderInvocationUnknownError):
            asyncio.run(invoke(uow, lease, [delta({"content": "answer"}, "stop"), DONE]))
        with Database.open(db.path) as reopened:
            attempt, rows = evidence(reopened)
            assert attempt["status"] == "started"
            assert attempt["content_ref"] is None and attempt["reasoning_ref"] is None
            assert channel(rows, "body") == "answer"
            assert (
                reopened.connection.execute(
                    "SELECT count(*) FROM request_objects "
                    "WHERE kind IN ('attempt_content','attempt_reasoning')"
                ).fetchone()[0]
                == 0
            )
