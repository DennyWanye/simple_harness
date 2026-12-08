# SPDX-License-Identifier: Apache-2.0
"""在 HTTP 服务端记录 Session 的真实出站请求，并独立核对导出。"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import socket
import threading
from collections import Counter, defaultdict
from http.server import BaseHTTPRequestHandler

import anyio
import httpx
from anyio.abc import UNIXSocketStream

from agent_orchestrator.host import DomainTool, HostSettings, ModelConfig, Principal, Session
from agent_orchestrator.host.audit import AuditScope, verify_audit_jsonl

PRIMARY = "gpt-6.1-sol"
BACKUP = "gpt-5.6-luna"
SECOND = "second-user-only-1457"
INTERRUPTED = "interrupted-public-reasoning-7301"
READING = {"station": "west", "temperature": 17}


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def _event(value):
    return b"data: " + json.dumps(value, ensure_ascii=False).encode() + b"\n\n"


def _model_reply(body, ordinal, interrupt):
    if ordinal == 1 and not interrupt:
        return 503, b'{"error":{"message":"temporarily unavailable"}}'
    model = body["model"]

    def piece(delta, finish=None):
        return _event(
            {"model": model, "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
        )

    if interrupt:
        # 完整的思考分段后直接 EOF，端点未发 finish 或 [DONE]。
        return 200, piece({"role": "assistant", "reasoning_content": INTERRUPTED})
    args = {"goal": "Write a weather report", "success_criteria": ["file:report.md"]}
    calls = {2: ("read_weather", {"station": "west"}), 3: ("delegate_task", args)}
    response = piece({"role": "assistant", "reasoning_content": f"public-thought-{ordinal}"})
    if ordinal in calls:
        name, arguments = calls[ordinal]
        delta = {
            "tool_calls": [
                {
                    "index": 0,
                    "id": f"call-{ordinal}",
                    "type": "function",
                    "function": {"name": name, "arguments": json.dumps(arguments)},
                }
            ]
        }
        response += piece(delta, "tool_calls")
    else:
        response += piece({"content": f"completed-{ordinal}"}, "stop")
    usage = {"prompt_tokens": 20 + ordinal, "completion_tokens": 3, "total_tokens": 23 + ordinal}
    if ordinal == 2:
        usage["prompt_tokens_details"] = {"cached_tokens": 0}
        usage["completion_tokens_details"] = {"reasoning_tokens": 1}
    return 200, response + _event({"choices": [], "usage": usage}) + b"data: [DONE]\n\n"


class Endpoints:
    def __init__(self, monkeypatch, *, interrupt=False):
        self.models = []
        self.tools = []
        endpoint = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if self.path == "/v1/chat/completions":
                    endpoint.models.append(body)
                    ordinal = len(endpoint.models)
                    status, payload = _model_reply(body, ordinal, interrupt)
                    media = "text/event-stream" if status == 200 else "application/json"
                elif self.path == "/tools/weather":
                    endpoint.tools.append(body)
                    ordinal = len(endpoint.tools)
                    status, payload, media = 200, json.dumps(READING).encode(), "application/json"
                else:
                    self.send_error(404)
                    return
                self.send_response(status)
                self.send_header("X-Request-Id", f"endpoint-{ordinal}")
                self.send_header("Content-Type", media)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        def serve(sock):
            with sock:
                Handler(sock, ("local", 0), None)

        async def connect(*, remote_host, remote_port, **kwargs):
            assert remote_host == "localhost" and remote_port == 80
            client, server = socket.socketpair()
            threading.Thread(target=serve, args=(server,), daemon=True).start()
            return await UNIXSocketStream.from_socket(client)

        # 使用已连接的本机套接字。httpcore 与标准库端点交换真实的 HTTP/1.1 报文。
        monkeypatch.setattr(anyio, "connect_tcp", connect)


async def _open(root, client):
    async def read_weather(arguments, context):
        response = await client.post("http://localhost/tools/weather", json=dict(arguments))
        response.raise_for_status()
        return response.json()

    tool = DomainTool(
        name="read_weather",
        schema={
            "type": "object",
            "description": "Read a weather station",
            "properties": {"station": {"type": "string"}},
            "required": ["station"],
            "additionalProperties": False,
        },
        invoke=read_weather,
    )
    return await Session.open(
        root,
        principal=Principal("phone-user", "Phone user"),
        model=ModelConfig(
            "http://localhost/v1",
            PRIMARY,
            "local-test-key",
            fallback_model=BACKUP,
            thinking="disabled",
        ),
        http_client=client,
        tools=[tool],
        settings=HostSettings(tool_search=False),
        auto_mode=False,
        require_acceptance=False,
    )


def _export(reader, turn_id):
    lines = list(reader.jsonl(AuditScope("turn", turn_id)))
    trailer = verify_audit_jsonl(lines)
    contents = defaultdict(bytearray)
    nodes = []
    for line in lines:
        row = json.loads(line)
        if row["type"] == "node":
            nodes.append(row)
        if row["type"] == "chunk":
            target = contents[row["id"]]
            assert row["offset"] == len(target)
            target.extend(base64.b64decode(row["data"], validate=True))
    assert len(nodes) == trailer["node_count"]
    return nodes, contents, trailer


def _record_counts(record_property, trailer, endpoints):
    for key in ("node_count", "content_count", "chunk_count", "byte_count", "coverage"):
        record_property(key, trailer[key])
    record_property("model_requests", len(endpoints.models))
    record_property("tool_requests", len(endpoints.tools))


def test_one_session_request_matches_http_endpoints_and_excludes_next_turn(
    tmp_path, monkeypatch, recovery_owner_identity, record_property
):
    endpoints = Endpoints(monkeypatch)

    async def case():
        async with httpx.AsyncClient(trust_env=False) as client:
            session = await _open(tmp_path, client)
            try:
                first = await session.send(
                    "Read the west station, then delegate a report.", key="one"
                )
                assert first["state"] == "committed", first
                [mission] = session.tasks()
                assert [b["model"] for b in endpoints.models] == [PRIMARY, BACKUP, BACKUP, BACKUP]
                assert endpoints.tools == [{"station": "west"}]
                first_wire = list(endpoints.models)
                second = await session.send(SECOND, key="two")
                assert second["state"] == "committed" and second["agent_id"] == first["agent_id"]
                assert len(endpoints.models) == 5
                nodes, contents, trailer = _export(session.audit, first["turn_id"])
                assert SECOND.encode() not in b"".join(contents.values())
                assert SECOND not in json.dumps(nodes)
                assert any(
                    node["kind"] == "mission" and node["ids"]["mission_id"] == mission["mission_id"]
                    for node in nodes
                )
                [delegation] = [n for n in nodes if n["kind"] == "delegation_call"]
                source = next(n for n in nodes if n["node_id"] == delegation["parent_node_id"])
                assert source["kind"] in {"effect", "tool_observation"}
                assert source["ids"]["run_id"] == delegation["ids"]["run_id"]
                assert source["ids"]["call_id"] == delegation["ids"]["call_id"]
                attempts = [node for node in nodes if node["kind"] == "physical_attempt"]
                assert len(attempts) == len(first_wire)
                assert sum(n["kind"] == "invocation" for n in nodes) == 3
                [totals] = [n["facts"]["settled_usage"] for n in nodes if n["kind"] == "turn"]
                assert (totals["settlements"], totals["input_tokens"], totals["output_tokens"]) == (
                    3,
                    69,
                    9,
                )
                exported = []
                for attempt in attempts:
                    [ref] = [r for r in attempt["content"] if r["channel"] == "wire_request"]
                    wire = json.loads(contents[ref["id"]])
                    ordinal = int(attempt["facts"]["provider_request_id"].removeprefix("endpoint-"))
                    assert _digest(wire) == _digest(first_wire[ordinal - 1])
                    exported.append((attempt["facts"]["requested_model"], _digest(wire)))
                    if ordinal == 1:
                        assert attempt["state"] == "failed"
                        assert all(v is None for v in attempt["facts"]["usage"].values())
                        continue
                    assert attempt["state"] == "succeeded"
                    assert attempt["facts"]["usage"] == {
                        "input_tokens": 20 + ordinal,
                        "output_tokens": 3,
                        "total_tokens": 23 + ordinal,
                        "cache_tokens": 0 if ordinal == 2 else None,
                        "reasoning_tokens": 1 if ordinal == 2 else None,
                    }
                    assert attempt["facts"]["cost"]["amount_micros"] is None
                    assert attempt["facts"]["usage_source"] == "wire"
                    [reason] = [r for r in attempt["content"] if r["channel"] == "reasoning"]
                    assert f"public-thought-{ordinal}".encode() in contents[reason["id"]]
                assert Counter(exported) == Counter((b["model"], _digest(b)) for b in first_wire)
                weather = {
                    ref["channel"]: json.loads(contents[ref["id"]])
                    for node in nodes
                    if node["kind"] == "tool_observation"
                    and node["ids"].get("raw_call_id") == "call-2"
                    for ref in node["content"]
                }
                assert _digest(weather["proposal"]["arguments"]) == _digest(endpoints.tools[0])
                assert _digest(weather["full_result"]) == _digest(READING)
                assert _digest(weather["model_projection"]["value"]) == _digest(READING)
                assert any(n["facts"].get("fallback_from") is not None for n in attempts)
                _record_counts(record_property, trailer, endpoints)
                record_property("first_turn_http_requests", len(first_wire))
                record_property("matched_wire_digests", len(exported))
                record_property("matched_tool_digests", 3)
            finally:
                await session.close()

    asyncio.run(asyncio.wait_for(case(), 90))


def test_interrupted_reasoning_exports_only_confirmed_bytes(
    tmp_path, monkeypatch, recovery_owner_identity, record_property
):
    endpoints = Endpoints(monkeypatch, interrupt=True)

    async def case():
        async with httpx.AsyncClient(trust_env=False) as client:
            session = await _open(tmp_path, client)
            try:
                turn = await session.send(
                    "Think until the server cuts the stream.", key="interrupt"
                )
                nodes, contents, trailer = _export(session.audit, turn["turn_id"])
                assert trailer["coverage"] == "incomplete" and trailer["gaps"]
                attempts = [n for n in nodes if n["kind"] == "physical_attempt"]
                assert len(attempts) == len(endpoints.models) == 1
                assert attempts[0]["state"] == "partial"
                parts = [
                    r
                    for n in nodes
                    if n["kind"] == "stream_part"
                    for r in n["content"]
                    if r["channel"] == "reasoning"
                ]
                assert b"".join(contents[r["id"]] for r in parts) == INTERRUPTED.encode()
                assert sum(r["confirmed_bytes"] for r in parts) == len(INTERRUPTED.encode())
                scope = AuditScope("turn", turn["turn_id"])
                for ref in parts:
                    ref_id = ref["id"]
                    confirmed = ref["confirmed_bytes"]
                    assert session.audit.content(scope, ref_id, offset=confirmed, size=65536) == b""
                    assert session.audit.content(scope, ref_id, offset=1, size=2) == bytes(
                        contents[ref_id][1:3]
                    )
                _record_counts(record_property, trailer, endpoints)
                record_property("confirmed_reasoning_bytes", len(INTERRUPTED.encode()))
            finally:
                await session.close()

    asyncio.run(asyncio.wait_for(case(), 90))


def test_tool_and_model_code_preserve_public_tail_after_credentials(
    tmp_path, monkeypatch, recovery_owner_identity
):
    import sys

    source = (
        'import os\nCFG = {"api_key": os.environ["OPENAI_KEY"], "label": "west"}\n'
        'SECRET = {"password":"unregistered-key-canary"}\n'
        'def main():\n    return "sk-code-canary-12345"\n'
        "# last-public-line\n"
    )
    previous_reply = _model_reply

    def reply(request, ordinal, interrupted):
        if ordinal == 1:
            return previous_reply(request, 2, False)
        piece = {
            "model": request["model"],
            "choices": [
                {
                    "index": 0,
                    "delta": {
                        "role": "assistant",
                        "content": source,
                        "reasoning_content": source,
                    },
                    "finish_reason": "stop",
                }
            ],
        }
        return 200, _event(piece) + b"data: [DONE]\n\n"

    module = sys.modules[__name__]
    monkeypatch.setattr(module, "_model_reply", reply)
    monkeypatch.setattr(module, "READING", {"station": "west", "source": source})
    endpoints = Endpoints(monkeypatch)

    async def case():
        async with httpx.AsyncClient(trust_env=False) as client:
            session = await _open(tmp_path, client)
            try:
                turn = await session.send("Read the station and return its source code", key="code")
                assert turn["state"] == "committed" and endpoints.tools == [{"station": "west"}]
                session._store.observe(
                    turn["turn_id"],
                    "human_input",
                    {"note": 'cached {"token": unbalanced("never-expose"\nprivate suffix'},
                )
                nodes, objects, _ = _export(session.audit, turn["turn_id"])
                seen = set()
                for node in nodes:
                    for ref in node["content"]:
                        body = objects[ref["id"]]
                        if ref["channel"] == "human_input" and b"cached" in body:
                            assert ref["completeness"] == "truncated" and ref["reason"]
                            assert node["facts"]["completeness"] == "truncated"
                            assert b"never-expose" not in body and b"private suffix" not in body
                            seen.add("truncated")
                            continue
                        if ref["channel"] == "full_result":
                            value = json.loads(body)
                            if not isinstance(value, dict) or "source" not in value:
                                continue
                            body = value["source"].encode()
                        elif (
                            ref["channel"] not in ("body", "reasoning") or b"import os" not in body
                        ):
                            continue
                        assert ref["completeness"] == "complete"
                        assert b"def main():" in body and b"# last-public-line" in body
                        assert b"OPENAI_KEY" not in body
                        assert b"sk-code-canary-12345" not in body
                        assert b"unregistered-key-canary" not in body
                        seen.add(ref["channel"])
                assert seen == {"full_result", "body", "reasoning", "truncated"}
                all_content = b"".join(objects.values())
                assert b"sk-code-canary-12345" not in all_content
                assert not [
                    (n["kind"], ref["channel"])
                    for n in nodes
                    for ref in n["content"]
                    if b"unregistered-key-canary" in objects[ref["id"]]
                ]
            finally:
                await session.close()

    asyncio.run(case())
