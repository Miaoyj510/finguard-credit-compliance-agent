# -*- coding: utf-8 -*-
"""熔断与降级（PRD 12.2.4 C-07 · 11.5 降级策略）。

**降级不是「失败就算了」**，而是三级明确的退守：

    L1  模型增强   —— 主模型可用，理由由模型撰写
    L2  模板理由   —— 主模型不可用/熔断，改用确定性模板写理由
                     （**不出域、零调用成本**，结论仍由规则引擎给）
    L3  人工主导   —— L1/L2 都不可用时，只出「须人工判定」，
                     **人工闸门照常签核**（C-07：降级期间人工监督保留 = 100%）

关键约束：**降级只影响「理由怎么写」，不影响「判定怎么下」**。
规则引擎出的三态、严重度、引用三件套在降级前后**完全一致**——
这是把降级放在 Agent 层而不是判定层的原因。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

from .provider import (
    LLMProvider,
    LLMRequest,
    LLMResponse,
    ProviderError,
    ProviderUnavailable,
)

__all__ = ["CircuitBreaker", "CircuitState", "FallbackRunner", "DegradationLevel"]


class DegradationLevel:
    """降级层级（与 PRD 11.5 一致）。"""

    L1_MODEL = "L1-模型增强"
    L2_TEMPLATE = "L2-模板理由"
    L3_HUMAN = "L3-人工主导"


class CircuitState:
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreaker:
    """熔断器：连续失败达阈值 → 打开；冷却期满 → 半开试探。

    参数刻意保守（默认 3 次 / 30 秒）：宁可多失败几次，
    也不要因为一次网络抖动就把整条链路降级。
    """

    failure_threshold: int = 3
    cooldown_seconds: float = 30.0
    clock: Callable[[], float] = time.monotonic
    state: str = CircuitState.CLOSED
    consecutive_failures: int = 0
    opened_at: float = 0.0
    #: 审计用：状态变更留痕
    transitions: List[Dict[str, Any]] = field(default_factory=list)

    def _transition(self, new_state: str, reason: str) -> None:
        if new_state == self.state:
            return
        self.transitions.append({
            "from": self.state, "to": new_state, "reason": reason,
            "at": self.clock(),
        })
        self.state = new_state

    def allow(self) -> bool:
        """是否允许发起调用。熔断打开且冷却未满 → 不允许。"""
        if self.state == CircuitState.OPEN:
            if self.clock() - self.opened_at >= self.cooldown_seconds:
                self._transition(CircuitState.HALF_OPEN, "冷却期满，转半开试探")
                return True
            return False
        return True

    def record_success(self) -> None:
        self.consecutive_failures = 0
        self._transition(CircuitState.CLOSED, "调用成功")

    def record_failure(self) -> None:
        self.consecutive_failures += 1
        if self.state == CircuitState.HALF_OPEN:
            self.opened_at = self.clock()
            self._transition(CircuitState.OPEN, "半开试探失败，重新熔断")
        elif self.consecutive_failures >= self.failure_threshold:
            self.opened_at = self.clock()
            self._transition(CircuitState.OPEN, "连续失败 %d 次，熔断打开"
                             % self.consecutive_failures)

    def snapshot(self) -> Dict[str, Any]:
        return {
            "state": self.state,
            "consecutive_failures": self.consecutive_failures,
            "transitions": list(self.transitions),
        }


@dataclass
class FallbackRunner:
    """主模型 → 备模型 → 模板理由 的降级链。"""

    primary: LLMProvider
    fallback: Optional[LLMProvider] = None
    breaker: CircuitBreaker = field(default_factory=CircuitBreaker)
    #: 最终退守：模板理由（本地生成，不出域）
    template: Optional[Callable[[LLMRequest], LLMResponse]] = None
    #: 审计：每次降级留痕
    degradations: List[Dict[str, Any]] = field(default_factory=list)

    def run(self, request: LLMRequest) -> LLMResponse:
        """按 L1 → L2 → L3 依次尝试，返回**一定可用**的响应。

        失败不会向上抛：降级链的终点是模板理由；连模板都没有时，
        抛 ProviderUnavailable（由上层决定怎么处理）。
        """
        # ---- 层级口径（与本文件与 PRD 11.5 的定义一致，评审修正）----
        #   主模型失败、备模型接管 → 产出仍是**模型理由**，记 L1_MODEL；
        #   模型全挂、模板接管     → 产出是**模板理由**，记 L2_TEMPLATE；
        #   连模板都没有（链耗尽） → 只能转**人工主导**，记 L3_HUMAN 后上抛。
        # 留痕的 level 必须描述**实际产出属于哪级**，否则「这一件是几级
        # 降级出来的」从记录里读出来是错的。
        # --- L1 主模型 ---
        if self.breaker.allow():
            try:
                response = self.primary.chat(request)
                self.breaker.record_success()
                return response
            except ProviderError as exc:
                self.breaker.record_failure()
                self._record(DegradationLevel.L1_MODEL, self.primary.name,
                             "主模型失败：%s" % exc)
        else:
            self._record(DegradationLevel.L1_MODEL, self.primary.name, "熔断打开，未发起调用")

        # --- 备模型接管（仍是模型产出，层级记 L1）---
        if self.fallback is not None:
            try:
                response = self.fallback.chat(request)
                response = LLMResponse(
                    text=response.text, model=response.model,
                    prompt_tokens=response.prompt_tokens,
                    completion_tokens=response.completion_tokens,
                    latency_ms=response.latency_ms,
                    request_id=response.request_id,
                    degraded=True, degraded_from=self.primary.name,
                )
                self._record(DegradationLevel.L1_MODEL, self.fallback.name, "备模型接管")
                return response
            except ProviderError as exc:
                self._record(DegradationLevel.L2_TEMPLATE, self.fallback.name, str(exc))

        # --- L2 模板理由 ---
        if self.template is not None:
            self._record(DegradationLevel.L2_TEMPLATE, "template", "模板理由接管")
            response = self.template(request)
            return LLMResponse(
                text=response.text, model="template",
                prompt_tokens=0, completion_tokens=0,
                latency_ms=response.latency_ms, request_id=response.request_id,
                degraded=True, degraded_from=self.primary.name,
            )
        # --- L3 人工主导：机器侧已无退守，只出「须人工判定」 ---
        self._record(DegradationLevel.L3_HUMAN, "exhausted", "降级链耗尽，转人工主导")
        raise ProviderUnavailable("降级链已耗尽且无模板退守")

    def _record(self, level: str, provider_name: str, reason: str) -> None:
        self.degradations.append({
            "level": level,
            "provider": provider_name,
            "reason": reason,
            "breaker": self.breaker.snapshot()["state"],
        })
