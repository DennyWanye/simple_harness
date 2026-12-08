# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""模型出口、审计投影与宿主凭据检查共享的脱敏规则。"""

from __future__ import annotations

import hashlib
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
_CACHE_KEY = os.urandom(16)
_deployment_values: ContextVar[tuple[str, ...]] = ContextVar(
    "provider_deployment_secrets", default=()
)
SECRET_ENV_NAMES = ("SH_APIKEY", "APIKEY", "DEEPSEEK_APIKEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
_SK_CHARS = r"[A-Za-z0-9_-]"
_BEARER_CHARS = r"[a-z0-9._~+/=-]"
SECRET_PATTERNS = (
    ("api_key_sk", re.compile(rf"\bsk-{_SK_CHARS}{{8,}}")),
    ("bearer_token", re.compile(rf"\bbearer\s+{_BEARER_CHARS}{{8,}}", re.I)),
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


def _unparsed_value_end(text: str, start: int) -> tuple[int, bool]:
    """找非 JSON 表达式的外层边界。引号、索引和调用内的逗号可能仍是凭据的一部分。"""
    depth = 0
    quote = ""
    escaped = False
    for index in range(start, len(text)):
        char = text[index]
        if quote:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == quote:
                quote = ""
        elif char in ("'", '"'):
            quote = char
        elif char in "([{":
            depth += 1
        elif char in ")]}":
            if depth == 0:
                return index, False
            depth -= 1
        elif depth == 0 and char in ",\r\n":
            return index, False
    # 直到 EOF 都没有找到结束边界。公开投影必须表明疑似值吞掉了余文。
    return len(text), True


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

    def cache_fingerprint(self) -> bytes:
        """给进程内缓存比较当前规则环境，缓存无需保留或暴露凭据。"""
        values = (*self._values, *_deployment_values.get(), *environment_secrets())
        return hashlib.blake2b(json.dumps(values).encode(), key=_CACHE_KEY, digest_size=32).digest()

    @classmethod
    def from_secrets(cls, *secrets: Secret, extra: Iterable[str] = ()) -> SecretRedactor:
        return cls(tuple(set((*extra, *(item.reveal() for item in secrets))) - {""}))

    @classmethod
    def from_inputs(cls, value: object) -> SecretRedactor:
        """把认证字段里的实际字面量绑定到本次调用，供结果和异常回显脱敏。"""
        literals: set[str] = set()

        def visit(item: object, *, authentication: bool = False) -> None:
            if isinstance(item, Mapping):
                for key, child in item.items():
                    mode = _field_mode(item.get("type"), str(key))
                    if mode == "json_string" and isinstance(child, str):
                        try:
                            child = json.loads(child)
                        except (ValueError, RecursionError):
                            pass
                    visit(child, authentication=authentication or mode == "authentication_field")
            elif isinstance(item, (list, tuple)):
                for child in item:
                    visit(child, authentication=authentication)
            elif authentication and isinstance(item, str) and item:
                literals.add(item)

        visit(value)
        return cls(tuple(literals))

    @contextmanager
    def deployment_scope(self) -> Iterator[None]:
        # 同一个应用适配器可借给不同宿主；调用上下文同时覆盖异步 HTTP 子任务。
        token = _deployment_values.set(
            tuple(dict.fromkeys((*_deployment_values.get(), *self._values)))
        )
        try:
            yield
        finally:
            _deployment_values.reset(token)

    def _spans(
        self, value: str, *, left_word: bool = False, right_word: bool = False
    ) -> list[tuple[int, int, str]]:
        spans: list[tuple[int, int, str]] = []
        # 上一个已经发布的字母仍决定本片首字母有没有词边界。哨兵只参加模式匹配。
        contextual = "x" + value if left_word else value
        if right_word:
            contextual += "字"  # 单词字符但不在凭据字符集中，只供末尾词边界断言。
        for name, pattern in SECRET_PATTERNS:
            spans.extend(
                (m.start() - left_word, min(len(value), m.end() - left_word), name)
                for m in pattern.finditer(contextual)
            )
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

    def text_parts_with_rules(
        self,
        parts: Sequence[str],
        *,
        prefix_limit: int | None = None,
        left_word: bool = False,
        right_word: bool = False,
    ) -> list[tuple[str, tuple[str, ...]]]:
        """一次投影整个可读通道；跨块凭据的每个受影响块都带掩码和规则。"""
        whole = "".join(parts)
        spans = self._spans(whole, left_word=left_word, right_word=right_word)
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
        if prefix_limit is not None:
            for left, right, names in groups:
                if len(whole[left:right].encode("utf-8", "surrogatepass")) > prefix_limit:
                    names.insert(0, _OVERFLOW)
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

    def text_with_rules(
        self, value: str, *, credential_fields: bool = False
    ) -> tuple[str, tuple[str, ...]]:
        if credential_fields and '"' in value and ":" in value:
            clean, paths = self._mask_fields(value, mask_arguments=False)
            return clean, tuple(dict.fromkeys(name for names in paths.values() for name in names))
        return self.text_parts_with_rules((value,))[0]

    def text(self, value: object) -> str:
        return self.text_with_rules(str(value))[0]

    def value_with_rules(
        self,
        value: Any,
        *,
        audit_text: bool = False,
        preserve_opaque: bool | None = None,
        tool_schemas: bool = False,
    ) -> tuple[Any, dict[str, list[str]]]:
        findings: dict[str, list[str]] = {}

        # 工具内容中的 signature 等字段也由应用控制。只有提供方回放材料享有原字节语义。
        keep_opaque = not audit_text if preserve_opaque is None else preserve_opaque

        def scan(item: Any, path: str, *, credential_schema: bool = False) -> Any:
            if isinstance(item, str):
                if audit_text and '"' in item:
                    text, paths = self.error_body(item, preserve_opaque=keep_opaque)
                    findings.update({path + subpath: names for subpath, names in paths.items()})
                    return text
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
                    # 工具声明中的认证字段名说明真实入参形状，schema 的默认/枚举才是值。
                    if (
                        tool_schemas
                        and mode == "authentication_field"
                        and isinstance(field, Mapping)
                        and path.startswith("/tools/")
                        and path.endswith("/properties")
                        and "/parameters/" in path
                    ):
                        result[safe_key] = scan(field, child, credential_schema=True)
                    elif mode == "authentication_field" or (
                        credential_schema and key in {"const", "default", "enum", "examples"}
                    ):
                        result[safe_key] = REDACTED
                        findings[child] = ["authentication_field"]
                    elif (
                        audit_text
                        and keep_opaque
                        and (
                            key == "arguments"
                            or key == "content"
                            and (item.get("role") == "tool" or item.get("type") == "tool_result")
                            or key == "input"
                            and item.get("type") == "tool_use"
                        )
                    ):
                        # 提供方信封里的工具载荷仍属于工具，里面名为 signature 的字段也要检查。
                        result[safe_key], inner = self.value_with_rules(
                            field, audit_text=True, preserve_opaque=False
                        )
                        findings.update(
                            {child + subpath: names for subpath, names in inner.items()}
                        )
                    elif mode == "opaque" and isinstance(field, str) and keep_opaque:
                        result[safe_key] = field
                    elif mode == "json_string" and isinstance(field, str):
                        # 工具参数与执行私有重放材料都可能嵌套 JSON 字符串。
                        result[safe_key], inner = self.error_body(
                            field, preserve_opaque=keep_opaque
                        )
                        findings.update(
                            {child + subpath: names for subpath, names in inner.items()}
                        )
                    else:
                        result[safe_key] = scan(field, child, credential_schema=credential_schema)
                return result
            if isinstance(item, Sequence) and not isinstance(item, (str, bytes, bytearray)):
                return [
                    scan(element, f"{path}/{i}", credential_schema=credential_schema)
                    for i, element in enumerate(item)
                ]
            return item

        return scan(value, ""), findings

    def error_body(
        self, text: str, *, preserve_opaque: bool = True
    ) -> tuple[str, dict[str, list[str]]]:
        try:
            parsed = json.loads(text)
            return self._json_text(text, parsed, preserve_opaque=preserve_opaque)
        except (ValueError, RecursionError):
            return self._mask_fields(text, mask_arguments=True)

    def _mask_fields(self, text: str, *, mask_arguments: bool) -> tuple[str, dict[str, list[str]]]:
        # 只在已识别的字段值上找边界，其他文本保留原先的逐段凭据匹配。
        decoder = json.JSONDecoder()
        parts: list[str] = []
        literals: set[str] = set()
        end = 0
        found: dict[str, list[str]] = {}
        for match in _JSON_KEY.finditer(text):
            if match.start() < end:
                continue
            try:
                key = json.loads(match.group().rsplit(":", 1)[0])
            except ValueError:
                continue
            mode = _field_mode(None, key)
            if mode != "authentication_field" and not (mask_arguments and mode == "json_string"):
                continue
            parts.extend((text[end : match.end()], json.dumps(REDACTED)))
            start = match.end()
            truncated = False
            try:
                literal, end = decoder.raw_decode(text, start)
                # 有效的 JSON 前缀也可能是代码表达式的一部分，例如 "prefix" + variable。
                following = end
                while following < len(text) and text[following] in " \t":
                    following += 1
                if following < len(text) and text[following] not in ",)}]\r\n":
                    end, truncated = _unparsed_value_end(text, start)
                elif (
                    mode == "authentication_field"
                    and isinstance(literal, str)
                    and literal != REDACTED
                ):
                    literals.add(literal)
            except (ValueError, RecursionError):
                end, truncated = _unparsed_value_end(text, start)
            names = [
                "authentication_field" if mode == "authentication_field" else "incomplete_json"
            ]
            if truncated:
                names.append("ambiguous_sensitive_tail")
            found["/" + key] = names
        parts.append(text[end:])
        # 关联字段里识别到的凭据也可能出现在后文。跳过刚插入的掩码，保证重复投影幂等。
        rules: list[str] = []
        with SecretRedactor.from_secrets(extra=literals).deployment_scope():
            for index in range(0, len(parts), 2):
                parts[index], applied = self.text_with_rules(parts[index])
                rules.extend(applied)
        if rules:
            found[""] = list(dict.fromkeys(rules))
        return "".join(parts), found

    def _json_text(
        self, text: str, parsed: Any, *, preserve_opaque: bool
    ) -> tuple[str, dict[str, list[str]]]:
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
                if mode == "opaque" and preserve_opaque:
                    return end
                if mode == "json_string":
                    clean, inner = self.error_body(raw, preserve_opaque=preserve_opaque)
                    findings.update({path + subpath: names for subpath, names in inner.items()})
                else:
                    clean, rules = self.text_with_rules(raw, credential_fields=True)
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


# 这里只识别仍可能延长的末尾。替换区间、规则名称及掩码均来自完整文本的规则。
_PREFIX_LIMIT = 4096
_OVERFLOW = "sensitive_prefix_overflow"
_TOKEN_TAIL = re.compile(
    rf"\b(?:sk-{_SK_CHARS}*|(?i:bearer\s+{_BEARER_CHARS}*)|AKIA[0-9A-Z]{{0,16}})\Z"
)
_PEM_HEADER = re.compile(r"-----BEGIN [A-Z ]*-{0,4}\Z")
_BEARER_REST = re.compile(rf"(?i:{_BEARER_CHARS}*)")
_SK_REST = re.compile(rf"{_SK_CHARS}*")


def _prefix_size(text: str, literal: str) -> int:
    """找结尾仍是字面量真前缀的最长后缀。"""
    start = text.find(literal[0], max(0, len(text) - len(literal) + 1))
    while start >= 0:
        if literal.startswith(text[start:]):
            return len(text) - start
        start = text.find(literal[0], start + 1)
    return 0


def _word(char: str) -> bool:
    return char == "_" or char.isalnum()


class _TextStream:
    def __init__(self, redactor: SecretRedactor) -> None:
        self.redactor = redactor
        self.literals = tuple(
            filter(None, (*redactor._values, *_deployment_values.get(), *environment_secrets()))
        )
        self.pending = ""
        self.left_word = False
        self.skip_token: re.Pattern[str] | None = None
        self.skip_space = False
        self.skip_marker = ""
        self.skip_unbounded_pem = False
        self.skip_exact = 0

    def _cut(self, text: str) -> int:
        cut = len(text)
        for literal in self.literals:
            cut = min(cut, len(text) - _prefix_size(text, literal))
        for size in (
            _prefix_size(text, "sk-"),
            _prefix_size(text, "AKIA"),
            _prefix_size(text[-6:].lower(), "bearer "),
        ):
            if size:
                start = len(text) - size
                before_word = self.left_word if not start else _word(text[start - 1])
                if not before_word:
                    cut = min(cut, start)
        contextual = "x" + text if self.left_word else text
        if m := _TOKEN_TAIL.search(contextual):
            cut = min(cut, m.start() - self.left_word)
        if m := _PEM_HEADER.search(text):
            cut = min(cut, m.start())
        pem_prefix = _prefix_size(text, "-----BEGIN ")
        if "-----BEGIN " in text:
            for m in SECRET_PATTERNS[-1][1].finditer(text):
                if not m.group().endswith(f"-----END {m[1]}-----"):
                    cut = min(cut, m.start())
                elif m.end() == len(text):
                    pem_prefix = 0  # 整个 END 已匹配，末尾横线属于结束标记。
        cut = min(cut, len(text) - pem_prefix)
        # 一个已命中的凭据可能与另一个未决凭据相交。两者都安全后才能发布。
        if cut < len(text):
            for start, end, _ in sorted(
                self.redactor._spans(text, left_word=self.left_word), reverse=True
            ):
                if start < cut < end:
                    cut = start
        return cut

    def _overflow(self, tail: str) -> None:
        # 超长注入值可能含空格、引号或换行，不能按常规 token 边界提前放行。
        self.skip_exact = max(
            (len(s) - _prefix_size(tail, s) for s in self.literals if _prefix_size(tail, s)),
            default=0,
        )
        if "-----BEGIN " in tail:
            # 只有完整且有界的标签才能验证对应 END。异常长且尚未识别的标签保守遮盖到流尾。
            header = re.search(r"-----BEGIN ([A-Z ]*PRIVATE KEY)-----", tail)
            if header is None or len(header[1]) + 14 > _PREFIX_LIMIT:
                self.skip_unbounded_pem = True
            else:
                self.skip_marker = f"-----END {header[1]}-----"
                size = _prefix_size(tail, self.skip_marker)
                self.pending = tail[-size:] if size else ""
        elif token := _TOKEN_TAIL.search(tail):
            if token.group().lower().startswith("bearer"):
                self.skip_space = token.group()[6:].isspace()
                self.skip_token = _BEARER_REST
            elif token.group().startswith("sk-"):
                self.skip_token = _SK_REST

    def feed(self, part: str) -> tuple[str, tuple[str, ...]]:
        if self.skip_unbounded_pem:
            return "", ()
        if self.skip_exact:
            consumed = min(len(part), self.skip_exact)
            part = part[consumed:]
            self.skip_exact -= consumed
        if self.skip_marker:
            joined = self.pending + part
            self.pending = ""
            index = joined.find(self.skip_marker)
            if index < 0:
                size = _prefix_size(joined, self.skip_marker)
                self.pending = joined[-size:] if size else ""
                return "", ()
            part = joined[index + len(self.skip_marker) :]
            self.skip_marker = ""
        if self.skip_token:
            if self.skip_space:
                part = part.lstrip()
                self.skip_space = not part
            end = self.skip_token.match(part)
            assert end is not None
            part = part[end.end() :]
            if not part:
                return "", ()
            self.skip_token = None
        if not part:
            return "", ()
        text = self.pending + part
        cut = self._cut(text)
        public, rules = self.redactor.text_parts_with_rules(
            (text[:cut],),
            prefix_limit=_PREFIX_LIMIT,
            left_word=self.left_word,
            right_word=cut < len(text) and _word(text[cut]),
        )[0]
        if cut:
            self.left_word = _word(text[cut - 1])
        tail = text[cut:]
        if len(tail.encode("utf-8", errors="surrogatepass")) <= _PREFIX_LIMIT:
            self.pending = tail
            return public, rules
        self.pending = ""
        self._overflow(tail)
        return public + _marker(_OVERFLOW), (*rules, _OVERFLOW)

    def finish(self, *, interrupted: bool = False) -> tuple[str, tuple[str, ...]]:
        tail, self.pending = self.pending, ""
        if not tail or self.skip_marker:
            return "", ()
        public, names = self.redactor.text_parts_with_rules(
            (tail,), prefix_limit=_PREFIX_LIMIT, left_word=self.left_word
        )[0]
        if interrupted and public == tail:
            return REDACTED, ("sensitive_prefix_incomplete",)
        return public, names


# 转义与连续文本整段解码；结构符号只用于识别认证字段值的边界。
_JSON_LEXEME = re.compile(
    r"\\u[dD][89aAbB][0-9A-Fa-f]{2}(?:\\u[dD][c-fC-F][0-9A-Fa-f]{2})?"
    r'|\\u[0-9A-Fa-f]{0,4}|\\.?|["{}\[\]:,]|\s+|[^"\\{}\[\]:,\s]+'
)


class _ArgumentStream:
    """工具执行保留原字节；审计按解码后的 JSON 词元应用同一组凭据与字段规则。"""

    def __init__(self, redactor: SecretRedactor) -> None:
        self.text = _TextStream(redactor)
        self.escape = ""
        self.quoted = False
        self.key = ""
        self.field_mode = self.value_mode = "ordinary"
        self.embedded: str | None = None
        self.hidden_depth = 0
        self.hidden_string = False
        self.hidden_atom = False

    def feed(self, data: str) -> tuple[str, tuple[str, ...]]:
        data, self.escape = self.escape + data, ""
        output: list[str] = []
        rules: list[str] = []

        def emit(part: tuple[str, tuple[str, ...]]) -> None:
            value, names = part
            output.append(json.dumps(value)[1:-1] if self.quoted else value)
            rules.extend(names)

        for piece in _JSON_LEXEME.finditer(data):
            token = piece.group()
            if self.quoted and token != '"':
                if self.hidden_string:
                    # 即使隐藏值的末尾只到反斜线，也要记住下一片首个引号可能被转义。
                    if token == "\\" and piece.end() == len(data):
                        self.escape = token
                    continue
                value = token
                if token.startswith("\\"):
                    if len(data) - piece.start() < 12 and re.fullmatch(
                        r"(?:\\u[dD][89aAbB][0-9A-Fa-f]{2})?(?:\\(?:u[0-9A-Fa-f]{0,3})?)?"
                        r"|\\u[dD][89aAbB][0-9A-Fa-f]{2}",
                        data[piece.start() :],
                    ):
                        self.escape = data[piece.start() :]
                        break
                    try:
                        value = json.loads('"' + token + '"')
                    except ValueError:
                        value = REDACTED
                if self.embedded is not None:
                    if (
                        len(value.encode("utf-8", "surrogatepass"))
                        + len(self.embedded.encode("utf-8", "surrogatepass"))
                        > _PREFIX_LIMIT
                    ):
                        self.embedded = None
                        self.hidden_string = True
                        output.append(_marker(_OVERFLOW) + '"')
                        rules.append(_OVERFLOW)
                    else:
                        self.embedded += value
                    continue
                if len(self.key) <= 32:
                    self.key += value.lower().replace("-", "").replace("_", "")[:33]
                emit(self.text.feed(value))
                continue
            if self.hidden_atom:
                if not token.isspace() and token not in {",", "}", "]"}:
                    continue
                self.hidden_atom = False
            if self.hidden_depth and not self.quoted and token != '"':
                self.hidden_depth += int(token in ("{", "[")) - int(token in ("}", "]"))
                continue
            if self.value_mode == "json_string" and not token.isspace():
                if token == '"':
                    self.embedded = ""
                self.value_mode = "ordinary"
            if self.value_mode == "authentication_field" and not token.isspace():
                self.value_mode = "ordinary"
                emit(self.text.finish())
                output.append(json.dumps(REDACTED))
                rules.append("authentication_field")
                if token == '"':
                    self.quoted = self.hidden_string = True
                elif token in ("{", "["):
                    self.hidden_depth = 1
                else:
                    self.hidden_atom = True
                continue
            if token == '"':
                if self.quoted:
                    if not self.hidden_string:
                        emit(self._finish_value())
                        output.append(token)
                        self.field_mode = _field_mode(
                            None,
                            "provider_replay_fields"
                            if self.key == "providerreplayfields"
                            else self.key,
                        )
                    self.quoted = self.hidden_string = False
                else:
                    self.hidden_string = bool(self.hidden_depth)
                    if not self.hidden_string:
                        emit(self.text.finish())
                        output.append(token)
                    self.quoted = True
                    self.key = ""
                    self.field_mode = "ordinary"
                self.text = _TextStream(self.text.redactor)
                continue
            if token == ":":
                self.value_mode, self.field_mode = self.field_mode, "ordinary"
            elif not token.isspace():
                self.field_mode = "ordinary"
            emit(self.text.feed(token))
        return "".join(output), tuple(dict.fromkeys(rules))

    def _finish_value(self, *, interrupted: bool = False) -> tuple[str, tuple[str, ...]]:
        if self.embedded is not None:
            value, self.embedded = self.embedded, None
            clean, paths = self.text.redactor.error_body(value)
            return clean, tuple(dict.fromkeys(name for names in paths.values() for name in names))
        clean, names = self.text.finish(interrupted=interrupted)
        return clean, names

    def finish(self, *, interrupted: bool = False) -> tuple[str, tuple[str, ...]]:
        clean, names = self._finish_value(interrupted=interrupted)
        return (json.dumps(clean)[1:-1] if self.quoted else clean), names


class StreamRedactor:
    """每个流通道独享一份有界前缀，结束时发布剩余的安全文本。"""

    def __init__(self, redactor: SecretRedactor, *, structured: bool = False) -> None:
        self._stream = _ArgumentStream(redactor) if structured else _TextStream(redactor)

    @property
    def pending_text(self) -> str:
        return self._stream.pending if isinstance(self._stream, _TextStream) else ""

    def feed(self, text: str) -> tuple[str, tuple[str, ...]]:
        return self._stream.feed(text)

    def finish(self, *, interrupted: bool = False) -> tuple[str, tuple[str, ...]]:
        return self._stream.finish(interrupted=interrupted)
