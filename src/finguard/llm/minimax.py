# -*- coding: utf-8 -*-
"""MiniMax 云 API 客户端（PRD 7.6.7 选型轴① · 默认选型 A）。

**三条硬约束**：

1. **没有密钥就不发请求**——缺 ``MINIMAX_API_KEY`` 直接抛
   ``ProviderUnavailable``，**不静默、不重试、不联网**。
2. **只用标准库**——``urllib.request``；本机没有 GPU，也不需要 GPU。
3. **失败可归因**——超时 / 限流 / 不可用 / 响应非法，各有各的错误类型，
   便于熔断统计与成本归集。

真实端点与模型名以**配置**为准（config/model_profiles.json），
本文件不硬编码任何端点默认值以外的业务口径。
"""
from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from .provider import (
    LLMProvider,
    LLMRequest,
    LLMResponse,
    ProviderError,
    ProviderInvalidResponse,
    ProviderRateLimited,
    ProviderTimeout,
    ProviderUnavailable,
)

__all__ = ["MiniMaxProvider", "DEFAULT_BASE_URL", "API_KEY_ENV"]

DEFAULT_BASE_URL = "https://api.minimax.chat/v1"
API_KEY_ENV = "MINIMAX_API_KEY"


class MiniMaxProvider(LLMProvider):
    """MiniMax chat/completions 兼容客户端。"""

    name = "minimax"

    def __init__(
        self,
        model: str = "",
        *,
        api_key: Optional[str] = None,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = 30.0,
        max_retries: int = 1,
        transport: Optional[Callable[[bytes, Mapping[str, str], float], Mapping[str, Any]]] = None,
        sleep_fn: Callable[[float], None] = time.sleep,
    ) -> None:
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.max_retries = max(0, int(max_retries))
        self._api_key = api_key
        self._transport = transport
        self._sleep = sleep_fn
        #: 累计调用次数（成本归集与审计用）
        self.call_count = 0

    # ---------------------------------------------------------------- 密钥
    def resolve_api_key(self) -> str:
        """取密钥：显式传入 > 环境变量 > **没有就报错**。"""
        key = self._api_key or os.environ.get(API_KEY_ENV, "")
        if not key:
            raise ProviderUnavailable(
                "未配置 %s：不发起任何请求，改走模板理由（L-3 降级）" % API_KEY_ENV)
        return key

    # ---------------------------------------------------------------- 请求
    def build_body(self, request: LLMRequest) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": self.model,
            "messages": [dict(m) for m in request.messages],
            "max_tokens": request.max_tokens,
            "temperature": request.temperature,
            "stream": False,
        }
        if request.schema_hint:
            body["response_format"] = {"type": "json_object"}
        return body

    def chat(self, request: LLMRequest) -> LLMResponse:
        key = self.resolve_api_key()          # ← 无密钥时**先**失败，不发请求
        payload = json.dumps(self.build_body(request), ensure_ascii=False).encode("utf-8")
        headers = {
            "Content-Type": "application/json",
            "Authorization": "Bearer %s" % key,
        }
        last_error: Optional[ProviderError] = None
        for attempt in range(self.max_retries + 1):
            try:
                self.call_count += 1
                started = time.monotonic()
                if self._transport is not None:
                    data = self._transport(payload, headers, request.timeout or self.timeout)
                else:
                    data = self._http_post(payload, headers, request.timeout or self.timeout)
                latency = int((time.monotonic() - started) * 1000)
                return self.parse_response(data, request, latency)
            except ProviderError as exc:
                last_error = exc
                if attempt >= self.max_retries:
                    break
                self._sleep(min(2.0 ** attempt, 8.0))
        raise last_error or ProviderUnavailable("模型调用失败且无明确原因")

    # ---------------------------------------------------------------- 传输
    def _http_post(
        self,
        payload: bytes,
        headers: Mapping[str, str],
        timeout: float,
    ) -> Mapping[str, Any]:
        url = self.base_url + "/text/chatcompletion_v2"
        req = urllib.request.Request(url, data=payload, headers=dict(headers), method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except socket.timeout as exc:
            raise ProviderTimeout("模型调用超时（%.1fs）：%s" % (timeout, exc))
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise ProviderRateLimited("模型被限流（HTTP 429）")
            if exc.code >= 500:
                raise ProviderUnavailable("模型服务不可用（HTTP %d）" % exc.code)
            raise ProviderError("模型调用失败（HTTP %d）" % exc.code)
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, socket.timeout):
                raise ProviderTimeout("模型调用超时：%s" % reason)
            raise ProviderUnavailable("模型端点不可达：%s" % reason)
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise ProviderInvalidResponse("模型响应不是合法 JSON：%s" % exc)

    # ---------------------------------------------------------------- 解析
    def parse_response(
        self,
        data: Mapping[str, Any],
        request: LLMRequest,
        latency_ms: int,
    ) -> LLMResponse:
        """解析响应。**缺字段即报非法响应**，不返回半截内容。"""
        if not isinstance(data, Mapping):
            raise ProviderInvalidResponse("模型响应不是对象")

        # 错误结构有两种（实测）：
        #   · MiniMax 原生端点：{"base_resp": {"status_code": 2069, "status_msg": "..."}}
        #   · OpenAI 兼容端点：{"type": "error", "error": {"message": "...", "http_code": "404"}}
        base = data.get("base_resp")
        if isinstance(base, Mapping):
            code = base.get("status_code", base.get("code", 0))
            msg = base.get("status_msg", base.get("msg", ""))
            if code not in (0, None):
                raise ProviderUnavailable("模型返回错误码 %s：%s" % (code, msg))
        error = data.get("error")
        if isinstance(error, Mapping):
            raise ProviderUnavailable(
                "模型返回错误 %s：%s"
                % (error.get("type", ""), error.get("message", "")))

        choices = data.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ProviderInvalidResponse("模型响应缺少 choices")
        first = choices[0]
        message = first.get("message") if isinstance(first, Mapping) else None
        content = (message or {}).get("content") if isinstance(message, Mapping) else None
        if not isinstance(content, str) or not content.strip():
            # 推理型模型（M2.5 等）会先出 reasoning_content；若 max_tokens 太小，
            # 推理就把预算吃光，正文为空——这**不是**接口坏了，是预算不够。
            reasoning = ""
            if isinstance(message, Mapping):
                reasoning = str(message.get("reasoning_content") or "")
            if reasoning:
                raise ProviderInvalidResponse(
                    "模型只返回了推理过程、没有正文（reasoning 占满了 max_tokens）——"
                    "调大 max_tokens 再试")
            raise ProviderInvalidResponse("模型响应缺少正文")
        usage = data.get("usage") or {}
        return LLMResponse(
            text=content.strip(),
            model=str(data.get("model") or self.model),
            prompt_tokens=int(usage.get("prompt_tokens", 0) or 0),
            completion_tokens=int(usage.get("completion_tokens", 0) or 0),
            latency_ms=latency_ms,
            request_id=request.request_id,
        )
