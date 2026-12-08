# SPDX-License-Identifier: Apache-2.0
"""逐行编码与离线核验。校验器仅保留引用元数据和当前对象的摘要状态。"""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Iterable, Iterator
from dataclasses import asdict
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ._audit_reader import Reader
    from .audit import AuditScope


def _line(kind: str, obj: dict[str, Any]) -> bytes:
    return (
        json.dumps(
            {"type": kind, **obj}, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        )
        + "\n"
    ).encode()


def encode(reader: Reader, scope: AuditScope) -> Iterator[bytes]:
    digest = hashlib.sha256()
    seen: set[str] = set()
    nodes = chunks = size = 0
    snapshot = reader.snapshot(scope)
    manifest = reader.manifest(snapshot)
    raw = _line("manifest", asdict(manifest))
    digest.update(raw)
    yield raw
    for member in snapshot.members:
        # 每个节点读完即释放事务，慢消费者停在 yield 时不会阻塞 WAL 回收。
        previous = len(snapshot.gaps)
        node, bodies = reader.render_member(snapshot, member)
        nodes += 1
        record = asdict(node)
        if len(snapshot.gaps) != previous:
            record["gaps"] = [reader.redactor.value(gap) for gap in snapshot.gaps[previous:]]
        raw = _line("node", record)
        digest.update(raw)
        yield raw
        for ref, body in zip(node.content, bodies, strict=True):
            if ref.id in seen:
                continue
            seen.add(ref.id)
            raw = _line("content", asdict(ref))
            digest.update(raw)
            yield raw
            for offset in range(0, len(body), 65536):
                part = body[offset : offset + 65536]
                chunks += 1
                size += len(part)
                raw = _line(
                    "chunk",
                    {
                        "id": ref.id,
                        "offset": offset,
                        "data": base64.b64encode(part).decode("ascii"),
                    },
                )
                digest.update(raw)
                yield raw
    manifest = reader.manifest(snapshot)
    yield _line(
        "trailer",
        {
            "node_count": nodes,
            "content_count": len(seen),
            "chunk_count": chunks,
            "byte_count": size,
            "coverage": manifest.coverage,
            "gaps": manifest.gaps,
            "sha256": digest.hexdigest(),
        },
    )


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(obj) != len(pairs):
        raise ValueError("duplicate JSON key")
    return obj


def verify_audit_jsonl(lines: Iterable[bytes]) -> dict[str, Any]:
    """按 UTF-8 原行核验引用、分段顺序、内容与整流摘要。失败抛 ValueError。"""
    try:
        return _verify(lines)
    except (KeyError, TypeError, AttributeError, UnicodeError, RecursionError) as exc:
        raise ValueError("invalid audit JSONL") from exc


def _verify(lines: Iterable[bytes]) -> dict[str, Any]:
    digest = hashlib.sha256()
    expected: dict[str, dict[str, Any]] = {}
    completed: set[str] = set()
    nodes: set[str] = set()
    current: dict[str, Any] | None = None
    current_hash = hashlib.sha256()
    offset = chunks = size = 0
    trailer = None
    gaps = []
    coverage = None
    for index, raw in enumerate(lines):
        if (
            not isinstance(raw, bytes)
            or not raw.endswith(b"\n")
            or b"\n" in raw[:-1]
            or trailer is not None
        ):
            raise ValueError("invalid audit framing")
        row = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
        kind = row.pop("type")
        if (kind == "manifest") != (index == 0):
            raise ValueError("expected one initial manifest")
        if kind != "trailer":
            digest.update(raw)
        if kind != "chunk" and current is not None:
            if (
                offset != current["confirmed_bytes"]
                or current_hash.hexdigest() != current["sha256"]
            ):
                raise ValueError("invalid object length or digest")
            completed.add(current["id"])
            current = None
        if kind == "manifest":
            if row["schema_version"] != 1 or not all(
                k in row
                for k in (
                    "sdk_version",
                    "data_root_generation",
                    "owner_generation",
                    "scope",
                    "session_id",
                    "opened_at_utc",
                    "source_highwaters",
                    "redaction_version",
                    "coverage",
                    "gaps",
                )
            ):
                raise ValueError("invalid audit manifest")
            gaps = row["gaps"]
            coverage = row["coverage"]
            if (
                not isinstance(gaps, list)
                or coverage not in ("incomplete", "complete", "in_progress")
                or bool(gaps) != (coverage == "incomplete")
            ):
                raise ValueError("invalid manifest coverage")
        elif kind == "node":
            if new_gaps := row.get("gaps"):
                if not isinstance(new_gaps, list):
                    raise ValueError("invalid node gaps")
                gaps.extend(new_gaps)
                coverage = "incomplete"
            ident = row["node_id"]
            if ident in nodes:
                raise ValueError("duplicate audit node")
            nodes.add(ident)
            for ref in row["content"]:
                if expected.setdefault(ref["id"], ref) != ref:
                    raise ValueError("conflicting content reference")
        elif kind == "content":
            if row["id"] in completed or row != expected.get(row["id"]):
                raise ValueError("unreferenced or duplicate content")
            current = row
            current_hash = hashlib.sha256()
            offset = 0
        elif kind == "chunk":
            if (
                current is None
                or row["id"] != current["id"]
                or type(row["offset"]) is not int
                or row["offset"] != offset
            ):
                raise ValueError("unexpected audit chunk")
            part = base64.b64decode(row["data"], validate=True)
            if not part or len(part) > 65536:
                raise ValueError("invalid chunk size")
            current_hash.update(part)
            offset += len(part)
            size += len(part)
            chunks += 1
        elif kind == "trailer":
            counts = {
                "node_count": len(nodes),
                "chunk_count": chunks,
                "byte_count": size,
                "content_count": len(completed),
            }
            if completed != expected.keys() or any(
                type(row[k]) is not int or row[k] != n for k, n in counts.items()
            ):
                raise ValueError("incomplete content or incorrect counts")
            if (
                row["sha256"] != digest.hexdigest()
                or row["coverage"] != coverage
                or row["gaps"] != gaps
            ):
                raise ValueError("invalid audit trailer")
            trailer = row
        else:
            raise ValueError("unknown audit record")
    if trailer is None:
        raise ValueError("missing audit trailer")
    return trailer
