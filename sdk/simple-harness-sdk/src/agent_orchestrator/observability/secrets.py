# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0

"""宿主凭据检查与诊断文字投影。"""

from __future__ import annotations

from simple_harness.providers.redaction import (
    SECRET_ENV_NAMES,
    SECRET_PATTERNS,
    SecretRedactor,
    environment_secrets,
    find_secrets,
)


class SecretLeak(ValueError):
    """宿主拒绝写入带凭据的证据。"""


def redact_text(text: str) -> tuple[str, list[str]]:
    cleaned, rules = SecretRedactor().text_with_rules(text)
    return cleaned, list(rules)


def guard_text(text: str, *, where: str) -> None:
    found = find_secrets(text, extra=environment_secrets())
    if found:
        raise SecretLeak(f"{where} would carry a credential ({', '.join(found)}); not written")


__all__ = (
    "SECRET_ENV_NAMES",
    "SECRET_PATTERNS",
    "SecretLeak",
    "environment_secrets",
    "find_secrets",
    "guard_text",
    "redact_text",
)
