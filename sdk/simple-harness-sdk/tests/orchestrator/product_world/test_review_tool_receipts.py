# SPDX-License-Identifier: Apache-2.0
"""真实执行只读工具，由两个独立审阅阶段引用运行时清单。"""

import asyncio
import json
from dataclasses import replace

import pytest

from agent_orchestrator.governance.policies import DeploymentPolicy
from agent_orchestrator.runtime.domain_tools import DomainTool
from agent_orchestrator.testing.product_world import DEFAULT_TOOLS, product_world
from agent_orchestrator.testing.scripted_replies import (
    LayeredScriptedProvider,
    review_input,
    review_reply,
    worker_reply,
)
from simple_harness.providers.openai_compatible import openai_chat_request_payload


@pytest.mark.parametrize("check", ["wire", "receipt", "repair"])
def test_runtime_receipt_and_review_wire(tmp_path, check, monkeypatch):
    from agent_orchestrator.assurance.codec import MAX_BYTES, AssuranceError
    from agent_orchestrator.orchestrator import assurance_review_transport as transport
    from agent_orchestrator.runtime.review_receipts import _attempt_rows

    calls, seen, requests = [], {}, []
    repaired = []
    if check == "repair":
        # 放大反馈，走真实第二次派发；初次材料和原有输入预算不变。
        monkeypatch.setitem(transport._FORMAT_FEEDBACK, "JSON_INVALID", "x" * MAX_BYTES)

    def status(args, ctx):
        calls.append(ctx)
        return {"battery": 71, "request_id": "probe-9642", "token": "value"}

    def worker(request):
        count = sum(m.role.value == "tool" for m in request.messages)
        if not count:
            return "device_get_status", {"section": "battery"}
        if count == 1:
            return "workspace_write_file", {"path": "BATTERY.md", "content": "71% probe-9642"}
        return worker_reply(request)

    def reviewer(request):
        package = review_input(request)
        purpose = package["package"]["purpose"]
        reply = json.loads(review_reply(package))
        receipts = []
        for item in package["evidence"]:
            if item["ref"]["kind"] == "input_manifest":
                doc = json.loads(item["content"])
                if doc.get("schema") == "review-tool-receipts-v1":
                    receipts.append((item["label"], doc))
        if check == "repair" and purpose == "MISSION_FINAL":
            repaired.append((receipts, package["format_feedback"]))
            if len(repaired) == 1:
                return "{"
        seen[purpose] = (package["review_key"], receipts)
        if receipts:
            for row in reply["assessments"]:
                row["evidence_ids"] = [receipts[0][0]]
        return json.dumps(reply)

    class Capture(LayeredScriptedProvider):
        async def invoke(self, request, *, cancel):
            body = openai_chat_request_payload(request, model="deepseek-flash")
            requests.append((review_input(request) is not None, body.get("response_format")))
            return await super().invoke(request, cancel=cancel)

    async def case():
        tools = (*DEFAULT_TOOLS, "device_get_status")
        policy = DeploymentPolicy(
            allowed_tools=tools, domain_tools=tools[-1:], domain_read_only_tools=tools[-1:]
        )
        tool = DomainTool(
            "device_get_status",
            {
                "type": "object",
                "description": "读取手机电量",
                "properties": {"section": {"type": "string"}},
                "required": ["section"],
                "additionalProperties": False,
            },
            status,
        )
        provider = Capture(worker=worker, reviewer=reviewer)
        async with product_world(
            tmp_path / "root",
            provider,
            allowed_tools=tools,
            deployment_policy=policy,
            domain_tools={tool.name: tool},
        ) as world:
            mid = world.create(
                {
                    "goal": "查电量写 BATTERY.md",
                    "success_criteria": ["file:BATTERY.md", "电量数值来自这次手机工具调用。"],
                    "idempotency_key": "receipt",
                }
            )["mission_id"]
            mission = await world.run_until_settled(mid, rounds=5, timeout=6)
            assert mission.status.value == "COMPLETED", (mission.status, provider.asked, seen)
            assert len(calls) == 1
            if check == "repair":
                assert len(repaired) == 2
                assert repaired[0][0] == repaired[1][0]
                assert repaired[1][1] == "JSON_INVALID"
                assert all(fmt == {"type": "json_object"} for review, fmt in requests if review)
            if check == "wire":
                assert {review for review, _ in requests} == {True, False}
                assert all(
                    fmt == ({"type": "json_object"} if review else None) for review, fmt in requests
                ), requests
                return
            for purpose in ("TASK_CONTENT", "MISSION_FINAL"):
                key, receipts = seen[purpose]
                assert receipts, purpose
                ((label, doc),) = receipts
                (row,) = doc["receipts"]
                assert doc["mission_id"] == mid and row["attempt_id"] == calls[0].attempt_id
                assert row["tool_name"] == tool.name and row["arguments"] == {"section": "battery"}
                assert row["state"] == "succeeded" and 0 < row["handed_off_at"] <= row["settled_at"]
                assert row["redacted"] and row["value"]["token"] != "value"
                assert "probe-9642" in str(row["value"]) and "71" in str(row["value"])
                attempt = world.store.get_attempt(row["attempt_id"])
                with pytest.raises(AssuranceError, match="REVIEW_RUNTIME_SOURCE_MISMATCH"):
                    _attempt_rows(world.loop, replace(attempt, agent_id="alien"), {tool.name})
                assert _attempt_rows(world.loop, attempt, {"other"}) == []
                (manifest,) = world.store.connection.execute(
                    "SELECT m.manifest_json FROM assurance_review_record_bindings b "
                    "JOIN input_manifests m ON b.evidence_manifest_hash=m.manifest_hash "
                    "WHERE review_key=?",
                    (key,),
                ).fetchone()
                assert all(r["evidence_ids"] == [label] for r in json.loads(manifest)["criteria"])

    asyncio.run(case())


def test_receipt_size_and_escaping():
    from agent_orchestrator.assurance.codec import canonical
    from agent_orchestrator.runtime.review_receipts import _bounded_manifest, _excerpt

    value = _excerpt({"数据": '电"量\\' * 6000}, 8192)
    assert value["truncated"] and value["excerpt"] in canonical({"数据": '电"量\\' * 6000})
    rows = [{"settled_at": i, "effect_id": str(i), "value": value} for i in range(100)]
    doc = _bounded_manifest("mission", rows)
    assert doc["receipts"][0]["effect_id"] == "99"
    assert 0 < doc["omitted"] == len(rows) - len(doc["receipts"])
    assert len(canonical(canonical(canonical(doc))).encode()) <= 32768


def test_oversized_request_rebuilds_before_dispatch(monkeypatch):
    from agent_orchestrator.assurance.codec import AssuranceError
    from agent_orchestrator.orchestrator import assurance_review_runtime as runtime

    refs = frozenset({"large"})
    monkeypatch.setattr(runtime, "freeze_tool_receipts", lambda *a, **kw: refs)
    seen = []

    def prepare(materials):
        seen.append(materials)
        if materials:
            raise AssuranceError("JSON_BYTES_LIMIT")
        return "ok"

    assert runtime._with_receipts(None, "m", "t", prepare, final=True) == "ok"
    assert seen == [refs, frozenset()]


def test_frozen_v1_still_dispatches_and_imports(tmp_path, monkeypatch):
    from agent_orchestrator.assurance.codec import canonical
    from agent_orchestrator.assurance.review_input import render_review_input
    from agent_orchestrator.orchestrator import assurance_content_review, assurance_purpose_reviews
    from agent_orchestrator.runtime.agent_worker import user_message_json

    def old_writer(*args, **kwargs):
        doc = json.loads(render_review_input(*args, **kwargs)["content"])
        doc.pop("tool_receipt_instructions", None)
        doc["schema"] = "assurance-review-request-v1"
        return user_message_json(canonical(doc))

    for module in (assurance_content_review, assurance_purpose_reviews):
        monkeypatch.setattr(module, "render_review_input", old_writer)

    async def case():
        async with product_world(tmp_path / "root", LayeredScriptedProvider()) as world:
            mid = world.create(
                {
                    "goal": "写 NOTES.md",
                    "success_criteria": ["file:NOTES.md"],
                    "idempotency_key": "frozen",
                }
            )["mission_id"]
            mission = await world.run_until_settled(mid, rounds=4, timeout=5)
            assert mission.status.value == "COMPLETED"
            assert (
                world.store.connection.execute(
                    "SELECT count(*) FROM assurance_review_record_bindings WHERE mission_id=?",
                    (mid,),
                ).fetchone()[0]
                >= 3
            )

    asyncio.run(case())
