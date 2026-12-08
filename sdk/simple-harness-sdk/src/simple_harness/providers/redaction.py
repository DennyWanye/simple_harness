# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""模型出口、审计投影与宿主凭据检查共享的脱敏规则。"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from .base import Secret

REDACTED = "[REDACTED]"
_deployment_values: ContextVar[tuple[str, ...]] = ContextVar(
    "provider_deployment_secrets", default=()
)
SECRET_ENV_NAMES = ("SH_APIKEY", "APIKEY", "DEEPSEEK_APIKEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
SECRET_PATTERNS = (
    ("api_key_sk", re.compile(r"\bsk-[A-Za-z0-9_-]{8,}")),
    ("bearer_token", re.compile(r"\bbearer\s+[a-z0-9._~+/=-]{8,}", re.I)),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    (
        "private_key_block",
        re.compile(r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----.*?(?:-----END \1-----|\Z)", re.S),
    ),
)
_AUTH_FIELDS = frozenset(
    {
        "authorization",
        "proxyauthorization",
        "apikey",
        "xapikey",
        "apisecret",
        "apitoken",
        "credential",
        "credentials",
        "bearertoken",
        "xauthtoken",
        "awssecretaccesskey",
        "awsaccesskeyid",
        "awssessiontoken",
        "password",
        "passwd",
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "token",
        "authtoken",
        "clientsecret",
        "secret",
        "secretaccesskey",
        "privatekey",
        "cookie",
        "setcookie",
    }
)
_OPAQUE_FIELDS = frozenset(
    {"signature", "encrypted_content", "encrypted_data", "ciphertext", "encrypted"}
)
OPAQUE_TYPES = frozenset(
    {
        "redacted_thinking",
        "encrypted",
        "encrypted_reasoning",
        "reasoning.encrypted",
        "signature",
        "opaque",
        "opaque_ref",
    }
)
_JSON_KEY = re.compile(r'"(?:[^"\\]|\\.)*"\s*:\s*')


def is_opaque_field(kind: object, key: str) -> bool:
    return key in _OPAQUE_FIELDS or (
        isinstance(kind, str)
        and kind in OPAQUE_TYPES
        and key in {"data", "content", "text", "value"}
    )


def _field_mode(kind: object, key: str) -> str:
    if _auth_field(key):
        return "authentication_field"
    if (
        is_opaque_field(kind, key)
        or key == "opaque_ref"
        or kind == "opaque_ref"
        and key in {"id", "ref"}
    ):
        return "opaque"
    if key in {"arguments", "provider_replay_fields"}:
        return "json_string"
    return "ordinary"


def _child_path(path: str, key: str) -> str:
    return path + "/" + key.replace("~", "~0").replace("/", "~1")


def environment_secrets(names: Iterable[str] = SECRET_ENV_NAMES) -> tuple[str, ...]:
    return tuple(v for n in names if len(v := os.environ.get(n, "")) >= 12)


def _auth_field(key: str) -> bool:
    return key.lower().replace("-", "").replace("_", "") in _AUTH_FIELDS


def find_secrets(text: str, *, extra: Iterable[str] = ()) -> list[str]:
    found = [name for name, pattern in SECRET_PATTERNS if pattern.search(text)]
    if any(value and value in text for value in extra):
        found.append("env_value")
    return found


@dataclass(frozen=True, slots=True, repr=False)
class SecretRedactor:
    """凭据只随提供方实例持有，避免跨宿主串用部署密钥。"""

    _values: tuple[str, ...] = ()

    @classmethod
    def from_secrets(cls, *secrets: Secret, extra: Iterable[str] = ()) -> SecretRedactor:
        return cls(tuple(set((*extra, *(item.reveal() for item in secrets))) - {""}))

    @contextmanager
    def deployment_scope(self) -> Iterator[None]:
        # 同一个应用适配器可借给不同宿主；调用上下文同时覆盖异步 HTTP 子任务。
        token = _deployment_values.set(self._values)
        try:
            yield
        finally:
            _deployment_values.reset(token)

    def _spans(self, value: str) -> list[tuple[int, int, str]]:
        spans: list[tuple[int, int, str]] = []
        for name, pattern in SECRET_PATTERNS:
            spans.extend((m.start(), m.end(), name) for m in pattern.finditer(value))
        for label, values in (
            ("env_value", environment_secrets()),
            ("injected_secret", set(self._values + _deployment_values.get())),
        ):
            for secret in values:
                if not secret:
                    continue
                start = value.find(secret)
                while start >= 0:
                    spans.append((start, start + len(secret), label))
                    start = value.find(secret, start + len(secret))
        return spans

    def text_parts_with_rules(self, parts: Sequence[str]) -> list[tuple[str, tuple[str, ...]]]:
        """一次投影整个可读通道；跨块凭据的每个受影响块都带掩码和规则。"""
        spans = self._spans("".join(parts))
        if len(parts) > 1:
            # 各块也可独立展示，因此块首、块尾的词边界同样有效。
            offset = 0
            for part in parts:
                spans.extend((a + offset, b + offset, rule) for a, b, rule in self._spans(part))
                offset += len(part)
        if not spans:
            return [(part, ()) for part in parts]
        # 合并相交区间，防止短规则先替换后泄漏长部署密钥的尾部。
        groups: list[tuple[int, int, list[str]]] = []
        for start, end, rule in sorted(spans):
            if groups and start < groups[-1][1]:
                left, right, rules = groups[-1]
                if rule not in rules:
                    rules.append(rule)
                groups[-1] = left, max(right, end), rules
            else:
                groups.append((start, end, [rule]))
        result: list[tuple[str, tuple[str, ...]]] = []
        position = 0
        index = 0
        for part in parts:
            if not part:
                result.append(("", ()))
                continue
            limit = position + len(part)
            cursor = position
            clean: list[str] = []
            found: list[str] = []
            while index < len(groups) and groups[index][0] < limit:
                start, end, rules = groups[index]
                clean.append(part[cursor - position : max(cursor, start) - position])
                clean.append(_marker(rules[0]))
                found.extend(rules)
                cursor = min(end, limit)
                if end > limit:
                    break
                index += 1
            clean.append(part[cursor - position :])
            result.append(("".join(clean), tuple(dict.fromkeys(found))))
            position = limit
        return result

    def text_with_rules(self, value: str) -> tuple[str, tuple[str, ...]]:
        return self.text_parts_with_rules((value,))[0]

    def text(self, value: object) -> str:
        return self.text_with_rules(str(value))[0]

    def value_with_rules(self, value: Any) -> tuple[Any, dict[str, list[str]]]:
        findings: dict[str, list[str]] = {}

        def scan(item: Any, path: str) -> Any:
            if isinstance(item, str):
                text, rules = self.text_with_rules(item)
                if rules:
                    findings[path] = list(rules)
                return text
            if isinstance(item, Mapping):
                result: dict[str, Any] = {}
                for key, field in item.items():
                    safe_key, rules = self.text_with_rules(str(key))
                    child = _child_path(path, safe_key)
                    mode = _field_mode(item.get("type"), str(key))
                    if rules:
                        findings[child + "/@key"] = list(rules)
                    if mode == "authentication_field":
                        result[safe_key] = REDACTED
                        findings[child] = ["authentication_field"]
                    elif mode == "opaque" and isinstance(field, str):
                        result[safe_key] = field
                    elif mode == "json_string" and isinstance(field, str):
                        # 工具参数与执行私有重放材料都可能嵌套 JSON 字符串。
                        result[safe_key], inner = self.error_body(field)
                        findings.update(
                            {child + subpath: names for subpath, names in inner.items()}
                        )
                    else:
                        result[safe_key] = scan(field, child)
                return result
            if isinstance(item, Sequence) and not isinstance(item, (str, bytes, bytearray)):
                return [scan(element, f"{path}/{i}") for i, element in enumerate(item)]
            return item

        return scan(value, ""), findings

    def error_body(self, text: str) -> tuple[str, dict[str, list[str]]]:
        try:
            parsed = json.loads(text)
            return self._json_text(text, parsed)
        except (ValueError, RecursionError):
            # 截断或语法错误仍可能含认证字段。只在值可解码时继续保留后文。
            decoder = json.JSONDecoder()
            parts: list[str] = []
            end = 0
            found: dict[str, list[str]] = {}
            for match in _JSON_KEY.finditer(text):
                if match.start() < end:
                    continue
                try:
                    key = json.loads(match.group().rsplit(":", 1)[0])
                except ValueError:
                    continue
                if not _auth_field(key):
                    continue
                parts.extend((text[end : match.end()], json.dumps(REDACTED)))
                try:
                    _, end = decoder.raw_decode(text, match.end())
                except (ValueError, RecursionError):
                    end = len(text)
                found["/" + key] = ["authentication_field"]
            cleaned, rules = self.text_with_rules("".join((*parts, text[end:])))
            if rules:
                found[""] = list(rules)
            return cleaned, found

    def _json_text(self, text: str, parsed: Any) -> tuple[str, dict[str, list[str]]]:
        # 保留原文中的缩进、转义、重复键及数字表示，仅替换命中的词元。
        decoder = json.JSONDecoder()
        replacements: list[tuple[int, int, str]] = []
        findings: dict[str, list[str]] = {}

        def skip_space(index: int) -> int:
            while index < len(text) and text[index] in " \t\r\n":
                index += 1
            return index

        def visit(index: int, hint: Any, path: str, mode: str) -> int:
            index = skip_space(index)
            char = text[index]
            if mode == "authentication_field":
                _, end = decoder.raw_decode(text, index)
                replacements.append((index, end, json.dumps(REDACTED)))
                findings[path] = ["authentication_field"]
                return end
            if char == '"':
                raw, end = decoder.raw_decode(text, index)
                if mode == "opaque":
                    return end
                if mode == "json_string":
                    clean, inner = self.error_body(raw)
                    findings.update({path + subpath: names for subpath, names in inner.items()})
                else:
                    clean, rules = self.text_with_rules(raw)
                    if rules:
                        findings[path] = list(rules)
                if clean != raw:
                    replacements.append((index, end, json.dumps(clean, ensure_ascii=True)))
                return end
            if char not in "{[":
                _, end = decoder.raw_decode(text, index)
                return end
            index = skip_space(index + 1)
            i = 0
            while text[index] not in "]}":
                if char == "{":
                    key, end = decoder.raw_decode(text, index)
                    safe_key, rules = self.text_with_rules(key)
                    child = _child_path(path, safe_key)
                    if rules:
                        findings[child + "/@key"] = list(rules)
                        replacements.append((index, end, json.dumps(safe_key)))
                    fields = hint if isinstance(hint, dict) else {}
                    index = visit(
                        skip_space(end) + 1,
                        fields.get(key),
                        child,
                        _field_mode(fields.get("type"), key),
                    )
                else:
                    item = hint[i] if isinstance(hint, list) and i < len(hint) else None
                    index = visit(index, item, f"{path}/{i}", "ordinary")
                    i += 1
                index = skip_space(index)
                if text[index] == ",":
                    index = skip_space(index + 1)
            return index + 1

        visit(0, parsed, "", "ordinary")
        if not replacements:
            return text, findings
        parts: list[str] = []
        start = 0
        for begin, end, replacement in replacements:
            parts.extend((text[start:begin], replacement))
            start = end
        parts.append(text[start:])
        return "".join(parts), findings

    def value(self, value: Any) -> Any:
        return self.value_with_rules(value)[0]

    def exception(self, exc: BaseException) -> RuntimeError:
        return RuntimeError(self.text(exc))

    def __repr__(self) -> str:
        return "SecretRedactor([REDACTED])"


def _marker(rule: str) -> str:
    return REDACTED if rule == "injected_secret" else f"<redacted:{rule}>"
