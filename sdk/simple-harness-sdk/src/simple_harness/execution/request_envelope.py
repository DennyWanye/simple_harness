# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""有序请求信封与执行请求唯一的内容重建路径。"""

from __future__ import annotations

import hashlib
import json
from typing import TYPE_CHECKING, Any, Literal, cast

from simple_harness.contracts import JsonValue, canonical_json
from simple_harness.contracts.json import fingerprint_json

from .content_store import (
    OBJECT_DDL,
    RequestIntegrityError,
    permission_domain,
    put_object,
    read_object,
)

if TYPE_CHECKING:
    from .sqlite.database import Database

DDL = (
    OBJECT_DDL
    + """
CREATE TABLE request_envelopes (
    request_ref TEXT PRIMARY KEY CHECK(length(request_ref) = 64),
    manifest_json TEXT NOT NULL CHECK(json_valid(manifest_json)),
    protocol TEXT GENERATED ALWAYS AS (json_extract(manifest_json, '$.protocol')) VIRTUAL,
    projection TEXT GENERATED ALWAYS AS (json_extract(manifest_json, '$.projection')) VIRTUAL,
    fingerprint TEXT GENERATED ALWAYS AS (json_extract(manifest_json, '$.fingerprint')) VIRTUAL,
    UNIQUE(protocol, projection, fingerprint)
) STRICT;
"""
)


def store_request_envelope(
    database: Database,
    body: dict[str, JsonValue],
    *,
    protocol: Literal["sdk", "wire"],
    projection: Literal["execution", "audit"],
) -> str:
    # wire 的调用方只传应用层 body。投影身份属于信封，使相同权限域内相同字节可共用。
    fingerprint = fingerprint_json(body)
    remaining = body.copy()
    manifest: dict[str, JsonValue] = {
        "version": 1,
        "protocol": protocol,
        "projection": projection,
        "domain": permission_domain(database),
        "fingerprint": fingerprint,
        "scalars": {
            key: remaining.pop(key)
            for key in ("model", "temperature", "max_output_tokens")
            if key in remaining
        },
    }
    with database.transaction():
        existing = database.connection.execute(
            "SELECT request_ref FROM request_envelopes WHERE protocol=? AND projection=? "
            "AND fingerprint=?",
            (protocol, projection, fingerprint),
        ).fetchone()
        if existing is not None:
            # 重试不能用来参补写丢失对象，否则会掩盖已提交信封的损坏。
            read_request_envelope(
                database, existing[0], fingerprint, protocol=protocol, projection=projection
            )
            return str(existing[0])
        messages = remaining.pop("messages")
        if not isinstance(messages, list):
            raise ValueError("request messages must be a list")
        ordered: list[JsonValue] = []
        for position, message in enumerate(messages):
            if not isinstance(message, dict) or not isinstance(message.get("role"), str):
                raise ValueError("request message requires a role")
            role = message["role"]
            kind = "system_message" if role == "system" else "message"
            ordered.append(
                {
                    "role": role,
                    "position": position,
                    "ref": put_object(database, kind, message),
                }
            )
        manifest["messages"] = ordered
        if isinstance(remaining.get("tools"), list):
            tools = cast(list[JsonValue], remaining.pop("tools"))
            manifest["tools"] = [put_object(database, "tool_schema", tool) for tool in tools]
        for key in ("metadata", "system"):
            if key in remaining:
                manifest[key] = put_object(database, key, remaining.pop(key))
        manifest["parameters"] = put_object(database, "parameters", remaining)
        encoded = canonical_json(manifest)
        ref = hashlib.sha256(encoded.encode()).hexdigest()
        database.connection.execute(
            "INSERT INTO request_envelopes(request_ref, manifest_json) VALUES (?,?)",
            (ref, encoded),
        )
    return ref


def _manifest(
    database: Database,
    ref: str,
    fingerprint: str,
    protocol: str,
    projection: str,
) -> dict[str, Any]:
    row = database.connection.execute(
        "SELECT manifest_json FROM request_envelopes WHERE request_ref=?", (ref,)
    ).fetchone()
    if row is None or hashlib.sha256(row[0].encode()).hexdigest() != ref:
        raise RequestIntegrityError()
    value = json.loads(row[0])
    if (
        value["version"] != 1
        or value["protocol"] != protocol
        or value["projection"] != projection
        or value["domain"] != permission_domain(database)
        or value["fingerprint"] != fingerprint
    ):
        raise RequestIntegrityError()
    return value


def read_request_max_output_tokens(database: Database, ref: str, fingerprint: str) -> int | None:
    value = _manifest(database, ref, fingerprint, "sdk", "execution")
    return value["scalars"].get("max_output_tokens")


def read_request_envelope(
    database: Database,
    ref: str,
    fingerprint: str,
    *,
    protocol: Literal["sdk", "wire"],
    projection: Literal["execution", "audit"],
) -> dict[str, JsonValue]:
    manifest = _manifest(database, ref, fingerprint, protocol, projection)
    result = read_object(database, "parameters", manifest["parameters"])
    if not isinstance(result, dict):
        raise RequestIntegrityError()
    result.update(manifest["scalars"])
    messages: list[JsonValue] = []
    for position, entry in enumerate(manifest["messages"]):
        role = entry["role"]
        kind = "system_message" if role == "system" else "message"
        message = read_object(database, kind, entry["ref"])
        if (
            entry["position"] != position
            or not isinstance(message, dict)
            or message.get("role") != role
        ):
            raise RequestIntegrityError()
        messages.append(message)
    result["messages"] = messages
    if "tools" in manifest:
        result["tools"] = [read_object(database, "tool_schema", tool) for tool in manifest["tools"]]
    for key in ("metadata", "system"):
        if key in manifest:
            result[key] = read_object(database, key, manifest[key])
    if fingerprint_json(result) != fingerprint:
        raise RequestIntegrityError()
    return result
