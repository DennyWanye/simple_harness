# SPDX-FileCopyrightText: 2026 DennyWanye
# SPDX-License-Identifier: Apache-2.0
"""对限流和服务端失败切换一次备用模型，同一运行可直接沿用备用。"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from simple_harness.providers import ProviderRequest
from simple_harness.providers.attempts import attempt_run_key, invoke_provider, last_attempt_id
from simple_harness.providers.errors import (
    ProviderCancelledError,
    ProviderRateLimitError,
    ProviderServerError,
)


def run_of(request: ProviderRequest) -> str:
    """请求号 ``<运行号>:provider-turn:<n>`` 里的运行号；没有这个形状就用整个请求号。"""

    raw = str(request.request_id.value)
    return raw.split(":provider-turn:", 1)[0]


class FallbackProvider:
    """保留内核绑定的模型名，审计在规范化前记录实际叶子回复。"""

    manages_provider_attempts = True

    def __init__(
        self,
        primary: Any,
        fallback: Any,
        *,
        primary_model: str,
        fallback_model: str,
        sticky: bool = True,
    ) -> None:
        if not primary_model or not fallback_model or primary_model == fallback_model:
            raise ValueError("fallback needs two different model names")
        self._primary = primary
        self._fallback = fallback
        self.primary_model = primary_model
        self.fallback_model = fallback_model
        self._sticky = sticky
        self._fallen: dict[tuple[object, str], int | None] = {}  # 运行号 → 触发黏性回退的实际尝试

    @property
    def target(self) -> Any:
        return self._primary.target

    def __getattr__(self, name: str) -> Any:
        return getattr(self._primary, name)

    @staticmethod
    def should_fall_back(error: BaseException) -> bool:
        """只换确定没计费的失败：限流与服务端错误。超时、断连交给内核记"结果不明"。"""

        if isinstance(error, ProviderCancelledError):
            return False
        return isinstance(error, (ProviderRateLimitError, ProviderServerError))

    def _normalised(self, response: Any) -> Any:
        model = getattr(response, "model", None)
        if model is None or model == self.primary_model:
            return response
        return replace(response, model=self.primary_model)

    async def invoke(self, request: ProviderRequest, *, cancel: Any) -> Any:
        run = attempt_run_key(run_of(request))
        fallback_from = self._fallen.get(run)
        if run not in self._fallen:
            try:
                return await invoke_provider(
                    self._primary, request, cancel=cancel, requested_model=self.primary_model
                )
            except Exception as error:
                if not self.should_fall_back(error):
                    raise
                fallback_from = last_attempt_id()
                if self._sticky:
                    self._fallen[run] = fallback_from
                    if len(self._fallen) > 1000:
                        self._fallen.pop(next(iter(self._fallen)))
        response = await invoke_provider(
            self._fallback,
            request,
            cancel=cancel,
            requested_model=self.fallback_model,
            fallback_from=fallback_from,
        )
        return self._normalised(response)


__all__ = ("FallbackProvider", "run_of")
