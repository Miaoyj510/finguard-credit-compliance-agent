# -*- coding: utf-8 -*-
"""成本与调用计量（PRD 12.2.4 C-02 / C-06）。

**单价未确认就留 None**——不得编造价格。计量口径：

    · C-02 单笔机器处理成本：按件累计 token 与调用次数；
    · C-06 单件模型调用量与 token 用量：逐件可查；
    · 降级调用**单独计数**——降级不是「免费」，它影响成本与质量两条线。

价格表来自配置（config/model_profiles.json 的 ``price_per_million``）；
表里没有的模型，费用记 ``None`` 并标注「单价未配置」，**不猜**。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Mapping, Optional, Tuple

from .provider import LLMResponse

__all__ = ["CostMeter", "CaseCost"]


@dataclass
class CaseCost:
    """单件业务件的模型开销。"""

    case_id: str
    calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    degraded_calls: int = 0
    models: Tuple[str, ...] = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "calls": self.calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.prompt_tokens + self.completion_tokens,
            "degraded_calls": self.degraded_calls,
            "models": list(self.models),
        }


@dataclass
class CostMeter:
    """成本计量器。"""

    #: model → {"prompt": 每百万 token 价, "completion": 每百万 token 价}
    price_table: Mapping[str, Mapping[str, float]] = field(default_factory=dict)
    #: 单价出处（公开定价页 / 合同 / 账户后台）+ 读取日期——**价格必须可溯源**
    price_sources: Dict[str, str] = field(default_factory=dict)
    cases: Dict[str, CaseCost] = field(default_factory=dict)
    total_calls: int = 0
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    total_degraded_calls: int = 0

    def record(
        self,
        case_id: str,
        response: LLMResponse,
        model: str = "",
    ) -> CaseCost:
        entry = self.cases.get(case_id)
        if entry is None:
            entry = CaseCost(case_id=case_id)
            self.cases[case_id] = entry
        used_model = model or response.model or "unknown"
        entry.calls += 1
        entry.prompt_tokens += response.prompt_tokens
        entry.completion_tokens += response.completion_tokens
        if response.degraded:
            entry.degraded_calls += 1
        if used_model not in entry.models:
            entry.models = entry.models + (used_model,)
        self.total_calls += 1
        self.total_prompt_tokens += response.prompt_tokens
        self.total_completion_tokens += response.completion_tokens
        if response.degraded:
            self.total_degraded_calls += 1
        return entry

    # ---------------------------------------------------------------- 费用
    def cost_of(self, model: str) -> Optional[float]:
        """按配置单价算费用；**单价未配置返回 None**（不猜、不折算）。"""
        price = self.price_table.get(model)
        if not price:
            return None
        prompt = self.total_prompt_tokens
        completion = self.total_completion_tokens
        total = 0.0
        if "prompt" in price:
            total += prompt / 1_000_000.0 * float(price["prompt"])
        if "completion" in price:
            total += completion / 1_000_000.0 * float(price["completion"])
        return total

    def summary(self) -> Dict[str, Any]:
        models = sorted({m for c in self.cases.values() for m in c.models})
        costs = {m: self.cost_of(m) for m in models}
        priced = [v for v in costs.values() if v is not None]
        return {
            "total_calls": self.total_calls,
            "total_prompt_tokens": self.total_prompt_tokens,
            "total_completion_tokens": self.total_completion_tokens,
            "total_tokens": self.total_prompt_tokens + self.total_completion_tokens,
            "total_degraded_calls": self.total_degraded_calls,
            "cases": len(self.cases),
            "models": models,
            "cost_by_model": costs,
            "price_sources": dict(self.price_sources),
            "total_cost": (sum(priced) if priced else None),
            "cost_note": (
                "尚无调用" if not models else
                ("全部模型单价未配置，费用不可估" if not priced else
                 ("部分模型单价未配置，总费用仅覆盖已配置部分"
                  if len(priced) < len(models) else "单价齐备，费用可算"))),
            "per_case": {cid: c.to_dict() for cid, c in sorted(self.cases.items())},
        }
