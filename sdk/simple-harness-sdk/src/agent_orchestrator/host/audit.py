# SPDX-License-Identifier: Apache-2.0
"""绑定宿主身份的运行审计公开契约。"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from typing import Literal, Protocol

from simple_harness.contracts import JsonValue

from ._audit_jsonl import verify_audit_jsonl

Coverage = Literal["complete", "in_progress", "incomplete"]
ContentFormat = Literal["text", "json", "opaque", "opaque_ref", "unrecognized"]
Completeness = Literal["complete", "partial", "truncated", "not_returned", "unavailable"]


@dataclass(frozen=True)
class AuditScope:
    kind: Literal["turn", "mission", "run"]
    id: str

    def __post_init__(self) -> None:
        if (
            self.kind not in ("turn", "mission", "run")
            or not isinstance(self.id, str)
            or not self.id
        ):
            raise ValueError("invalid audit scope")


@dataclass(frozen=True)
class AuditManifest:
    schema_version: int
    sdk_version: str
    data_root_generation: str
    owner_generation: int
    scope: AuditScope
    session_id: str | None
    opened_at_utc: str
    source_highwaters: Mapping[str, Mapping[str, int]]
    redaction_version: str
    coverage: Coverage
    gaps: tuple[Mapping[str, JsonValue], ...]


@dataclass(frozen=True)
class ContentRef:
    id: str
    channel: str
    media_type: str
    format: ContentFormat
    completeness: Completeness
    confirmed_bytes: int
    observed_bytes: int | None
    sha256: str | None
    redaction_rules: tuple[str, ...]
    reason: str | None


@dataclass(frozen=True)
class AuditNode:
    node_id: str
    parent_node_id: str | None
    links: tuple[tuple[str, str], ...]
    kind: str
    state: str
    observed_at_utc: str
    duration_ms: int | None
    ids: Mapping[str, str]
    facts: Mapping[str, JsonValue]
    content: tuple[ContentRef, ...]


@dataclass(frozen=True)
class AuditPage:
    manifest: AuditManifest
    nodes: tuple[AuditNode, ...]
    next_cursor: str | None


class AuditReader(Protocol):
    def page(
        self, scope: AuditScope, *, limit: int = 100, cursor: str | None = None
    ) -> AuditPage: ...
    def content(
        self, scope: AuditScope, ref_id: str, *, offset: int = 0, size: int = 65536
    ) -> bytes: ...
    def jsonl(self, scope: AuditScope) -> Iterator[bytes]: ...


__all__ = (
    "AuditScope",
    "AuditManifest",
    "ContentRef",
    "AuditNode",
    "AuditPage",
    "AuditReader",
    "verify_audit_jsonl",
)
