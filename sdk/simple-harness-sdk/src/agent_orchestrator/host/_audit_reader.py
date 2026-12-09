# SPDX-License-Identifier: Apache-2.0
"""以宿主身份持有短期分页成员；内容引用签名绑定权限域、可达节点及确认前缀。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from bisect import bisect_right
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import astuple, dataclass, field, replace
from datetime import UTC, datetime
from threading import RLock
from typing import TYPE_CHECKING, Any

from simple_harness.contracts import JsonValue, canonical_json
from simple_harness.providers.redaction import SecretRedactor
from simple_harness.version import __version__

from ..storage.data_root import read_data_root_generation
from ._audit_graph import build_graph
from ._audit_jsonl import encode
from ._audit_source import FileDependencies, Graph, Member, Payload
from .audit import AuditManifest, AuditNode, AuditPage, AuditScope, ContentRef
from .session_ledger import SessionError

if TYPE_CHECKING:
    from .host import OrchestrationHost

_SECRET = secrets.token_bytes(32)
_TTL = 300
_MAX_OPEN = 128
_MAX_MEMBERS = 100_000
_MAX_BODY_BYTES = 16 * 1024 * 1024
_MAX_BODIES = 128
_LOCK = RLock()


@dataclass
class Snapshot:
    scope: AuditScope
    binding: tuple[Any, ...]
    opened: str
    members: tuple[Member, ...]
    files: dict[str, tuple[int, int]]
    highwaters: dict[str, dict[str, int]]
    gaps: list[dict[str, JsonValue]]
    in_progress: bool
    by_id: dict[str, Member]
    dependencies: FileDependencies | None
    sid: str = field(default_factory=lambda: secrets.token_hex(16))
    origins: dict[bytes, str] = field(default_factory=dict)


_snapshots: OrderedDict[str, tuple[float, Snapshot]] = OrderedDict()


def _remember(snap: Snapshot) -> None:
    with _LOCK:
        now = time.monotonic()
        if len(snap.members) > _MAX_MEMBERS:
            return
        _snapshots[snap.sid] = (now + _TTL, snap)
        _snapshots.move_to_end(snap.sid)
        total = sum(len(item.members) for _, item in _snapshots.values())
        while _snapshots and (
            len(_snapshots) > _MAX_OPEN
            or total > _MAX_MEMBERS
            or next(iter(_snapshots.values()))[0] <= now
        ):
            _, (_, discarded) = _snapshots.popitem(last=False)
            total -= len(discarded.members)


def _pack(kind: str, data: list[Any] | tuple[Any, ...]) -> str:
    payload = json.dumps(data, separators=(",", ":"), ensure_ascii=True).encode()
    sig = hmac.digest(_SECRET, kind.encode() + payload, "sha256")
    return base64.urlsafe_b64encode(sig + payload).decode()


def _domain(binding: tuple[Any, ...]) -> str:
    return hashlib.sha256(json.dumps(binding).encode()).hexdigest()


def _unpack(kind: str, token: str, code: str) -> list[Any]:
    try:
        decoded = base64.b64decode(token, altchars=b"-_", validate=True)
        sig, payload = decoded[:32], decoded[32:]
        if hmac.compare_digest(sig, hmac.digest(_SECRET, kind.encode() + payload, "sha256")):
            return json.loads(payload)
    except (ValueError, TypeError):
        pass
    raise SessionError(code)


class Reader:
    def __init__(self, host: OrchestrationHost, session_id: str | None):
        if session_id is not None and (
            not isinstance(session_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session_id)
        ):
            raise SessionError("invalid_argument")
        self.host = host
        self.session_id = session_id
        self._bodies: OrderedDict[str, tuple[bytes, FileDependencies, bytes]] = OrderedDict()
        self._body_bytes = 0
        self._identity = (host.tenant_id, host.principal.principal_id, host.principal.kind)

    @property
    def redactor(self) -> SecretRedactor:
        return SecretRedactor.from_secrets(extra=self.host.secret_values())

    def _binding(self, scope: AuditScope) -> tuple[Any, ...]:
        host = self.host
        try:
            generation = read_data_root_generation(host.root)
            if (
                host.data_root_generation != generation
                or not host.lock.held
                or host.owner_generation != host.lock.observed_generation()
            ):
                raise SessionError("audit_cursor_expired")
        except (OSError, ValueError, RuntimeError) as exc:
            raise SessionError("audit_cursor_expired") from exc
        if (host.tenant_id, host.principal.principal_id, host.principal.kind) != self._identity:
            raise SessionError("not_found_or_forbidden")
        if self.session_id is None:
            if scope.kind == "turn":
                raise SessionError("not_found_or_forbidden")
            if not host.assurance_root_diagnostic()["execution_allowed"]:
                raise SessionError("not_found_or_forbidden")
        return (
            os.getpid(),
            generation,
            host.owner_generation,
            str(host.root.resolve()),
            *self._identity,
            self.session_id,
            scope.kind,
            scope.id,
        )

    def snapshot(self, scope: AuditScope) -> Snapshot:
        binding = self._binding(scope)
        with Graph(self.host, self.session_id, scope) as graph:
            try:
                build_graph(graph)
            except (ValueError, KeyError, TypeError, OSError, OverflowError, sqlite3.Error):
                if self.session_id is None and not graph.members:
                    raise SessionError("not_found_or_forbidden") from None
                visible = {member.key[1] for member in graph.members.values()}
                graph.highwaters = {k: v for k, v in graph.highwaters.items() if k in visible}
                graph.gap(self.session_id or scope.id, "source_unavailable")
            members = tuple(sorted(graph.members.values(), key=lambda m: m.key))
            snap = Snapshot(
                scope,
                binding,
                datetime.now(UTC).isoformat(),
                members,
                graph.store_files,
                graph.highwaters,
                graph.gaps,
                graph.in_progress,
                graph.members,
                graph.dependencies(),
            )
        _remember(snap)
        return snap

    def manifest(self, snap: Snapshot) -> AuditManifest:
        if self._binding(snap.scope) != snap.binding:
            raise SessionError("audit_cursor_expired")
        return AuditManifest(
            1,
            __version__,
            snap.binding[1],
            snap.binding[2],
            snap.scope,
            self.session_id,
            snap.opened,
            {k: dict(v) for k, v in snap.highwaters.items()},
            "1",
            "incomplete" if snap.gaps else "in_progress" if snap.in_progress else "complete",
            tuple(self.redactor.value(gap) for gap in snap.gaps),
        )

    def _clean(self, part: Payload) -> Payload:
        if part.format in ("opaque", "opaque_ref"):
            return part
        raw = part.data.decode("utf-8")
        if part.format == "json":
            value = json.loads(raw)
            envelope = part.channel in ("wire_request", "sdk_request")
            # 线路信封已用实际部署凭据做过投影；工具 schema 的认证字段描述不属于凭据。
            with SecretRedactor.from_inputs(None if envelope else value).deployment_scope():
                safe, findings = self.redactor.value_with_rules(
                    value, audit_text=True, preserve_opaque=envelope, tool_schemas=envelope
                )
            clean = raw if safe == value else canonical_json(safe)
            rules = tuple(rule for names in findings.values() for rule in names)
        elif part.channel == "error":
            clean, findings = self.redactor.error_body(raw, preserve_opaque=False)
            rules = tuple(rule for names in findings.values() for rule in names)
        else:
            # 公开正文及思考可以是源码或任意散文，引号不会把它们变成错误信封。
            clean, rules = self.redactor.text_with_rules(raw, credential_fields=True)
        labels = tuple(dict.fromkeys((*part.redaction_rules, *rules)))
        if "ambiguous_sensitive_tail" in labels:
            part = replace(part, completeness="truncated", reason="ambiguous_sensitive_tail")
        return replace(part, data=clean.encode(), redaction_rules=labels)

    def _remember_body(
        self, ref_id: str, data: bytes, deps: FileDependencies, context: bytes
    ) -> None:
        if len(data) > _MAX_BODY_BYTES:
            return
        with _LOCK:
            old = self._bodies.pop(ref_id, None)
            if old is not None:
                self._body_bytes -= len(old[0])
            self._bodies[ref_id] = (data, deps, context)
            self._body_bytes += len(data)
            while self._body_bytes > _MAX_BODY_BYTES or len(self._bodies) > _MAX_BODIES:
                _, (discarded, _, _) = self._bodies.popitem(last=False)
                self._body_bytes -= len(discarded)

    def _render(
        self, graph: Graph, snap: Snapshot, member: Member
    ) -> tuple[AuditNode, tuple[bytes, ...]]:
        context = self.redactor.cache_fingerprint()
        graph.reset_dependencies()
        value = graph.project(member)
        dependencies = graph.dependencies() if value.content else None
        when, _, kind, _, ident = member.key
        refs = []
        bodies = []
        locator: tuple[str, dict[str, str]] | None = None
        if kind == "stream_part" and member.parent:
            from ._audit_execution_projection import STREAM_LOCATOR_KEYS

            locator = (
                member.parent,
                {k: self.redactor.text(member.ids[k]) for k in STREAM_LOCATOR_KEYS},
            )
        for part in value.content:
            try:
                # 分段已经过跨片脱敏并校验摘要；UTF-8 字符可横跨两个已确认片。
                if kind != "stream_part":
                    part = self._clean(part)
            except (UnicodeError, ValueError):
                graph.gap(ident, "invalid_public_content")
                part = replace(
                    part, data=b"", completeness="unavailable", reason="invalid_public_content"
                )
            length = len(part.data)
            digest = hashlib.sha256(part.data).hexdigest()
            ref = ContentRef(
                "",
                self.redactor.text(part.channel),
                part.media_type,
                part.format,
                part.completeness,
                length,
                part.observed_bytes,
                digest,
                tuple(self.redactor.text(rule) for rule in part.redaction_rules),
                None if part.reason is None else self.redactor.text(part.reason),
            )
            # 同一权限域内，展示语义与确认字节相同的引用可在不同节点复用。
            descriptor = [_domain(snap.binding), *astuple(ref)[1:], locator]
            signature = hashlib.sha256(json.dumps(descriptor).encode()).digest()
            with _LOCK:
                origin = snap.origins.setdefault(signature, ident)
            identity = _pack("content", [*descriptor, origin])
            refs.append(replace(ref, id=identity))
            if dependencies is not None and origin == ident:
                self._remember_body(identity, part.data, dependencies, context)
            bodies.append(part.data)
        with SecretRedactor.from_inputs(value.facts).deployment_scope():
            facts = self.redactor.value_with_rules(
                {**value.facts, "schema_version": 1}, audit_text=True
            )[0]
        node = AuditNode(
            ident,
            member.parent,
            member.links,
            kind,
            self.redactor.text(value.state),
            when,
            value.duration_ms,
            self.redactor.value(
                {k: v for k, v in member.ids.items() if locator is None or k not in locator[1]}
            ),
            facts,
            tuple(refs),
        )
        return node, tuple(bodies)

    @staticmethod
    def _merge(snap: Snapshot, graph: Graph) -> None:
        for gap in graph.gaps:
            if gap not in snap.gaps:
                snap.gaps.append(gap)
        snap.in_progress |= graph.in_progress

    def render_member(self, snap: Snapshot, member: Member) -> tuple[AuditNode, tuple[bytes, ...]]:
        self._binding(snap.scope)
        with Graph(self.host, self.session_id, snap.scope, capture=False) as graph:
            graph.expected_files = snap.files
            result = self._render(graph, snap, member)
            self._merge(snap, graph)
            return result

    def page(self, scope: AuditScope, *, limit: int = 100, cursor: str | None = None) -> AuditPage:
        if type(limit) is not int or limit < 1:
            raise SessionError("invalid_argument")
        now = time.monotonic()
        if cursor is None:
            snap = self.snapshot(scope)
            start = 0
        else:
            sid, last = _unpack("cursor", cursor, "audit_cursor_expired")
            with _LOCK:
                cached = _snapshots.get(sid)
            if cached is None or cached[0] <= now or cached[1].binding != self._binding(scope):
                raise SessionError("audit_cursor_expired")
            snap = cached[1]
            start = bisect_right(snap.members, tuple(last), key=lambda m: m.key)
        if len(snap.members) > _MAX_MEMBERS and len(snap.members) > limit:
            raise SessionError("audit_snapshot_too_large")
        members = snap.members[start : start + limit]
        with Graph(self.host, self.session_id, scope, capture=False) as graph:
            graph.expected_files = snap.files
            nodes = tuple(self._render(graph, snap, member)[0] for member in members)
            self._merge(snap, graph)
        next_cursor = None
        if start + len(nodes) < len(snap.members):
            _remember(snap)
            next_cursor = _pack("cursor", [snap.sid, members[-1].key])
        return AuditPage(self.manifest(snap), nodes, next_cursor)

    def content(
        self, scope: AuditScope, ref_id: str, *, offset: int = 0, size: int = 65536
    ) -> bytes:
        if type(offset) is not int or type(size) is not int or offset < 0 or size < 0:
            raise SessionError("invalid_argument")
        domain, *fields, locator, origin = _unpack("content", ref_id, "not_found_or_forbidden")
        requested = ContentRef(ref_id, *fields)
        requested = replace(requested, redaction_rules=tuple(requested.redaction_rules))
        length = requested.confirmed_bytes
        binding = self._binding(scope)
        if domain != _domain(binding):
            raise SessionError("not_found_or_forbidden")
        with _LOCK:
            now = time.monotonic()
            snap = next(
                (
                    s
                    for expiry, s in reversed(_snapshots.values())
                    if expiry > now and s.binding == binding
                ),
                None,
            )
        if snap is None or snap.dependencies is None or not snap.dependencies.unchanged():
            snap = self.snapshot(scope)
        member = snap.by_id.get(origin)
        parent = snap.by_id.get(locator[0]) if locator is not None else None
        if member is None and (parent is None or parent.key[2] != "physical_attempt"):
            raise SessionError("not_found_or_forbidden")
        context = self.redactor.cache_fingerprint()
        with _LOCK:
            cached = self._bodies.get(ref_id)
            if cached is not None:
                self._bodies.move_to_end(ref_id)
        if cached is not None and cached[2] == context and cached[1].unchanged():
            return cached[0][offset : offset + size]
        with Graph(self.host, self.session_id, scope, capture=False) as graph:
            graph.expected_files = snap.files
            if member is None:
                from ._audit_execution_projection import sealed_part

                assert parent is not None
                try:
                    sealed = sealed_part(graph, {**parent.ids, **locator[1]})
                except (ValueError, KeyError, OSError, sqlite3.Error):
                    sealed = None
                candidates = (part.data for part in sealed.content) if sealed else iter(())
            else:
                node, bodies = self._render(graph, snap, member)
                candidates = (
                    body
                    for ref, body in zip(node.content, bodies, strict=True)
                    if replace(ref, id=ref_id) == requested
                    or (
                        requested.completeness == "partial"
                        and (ref.channel, ref.media_type, ref.format)
                        == (requested.channel, requested.media_type, requested.format)
                    )
                )
            for body in candidates:
                prefix = body[:length]
                if len(prefix) == length and hashlib.sha256(prefix).hexdigest() == requested.sha256:
                    deps = graph.dependencies()
                    if deps is not None:
                        self._remember_body(ref_id, prefix, deps, context)
                    return prefix[offset : offset + size]
        raise SessionError("audit_content_unavailable")

    def jsonl(self, scope: AuditScope) -> Iterator[bytes]:
        return encode(self, scope)
