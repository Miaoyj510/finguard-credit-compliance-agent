# -*- coding: utf-8 -*-
"""模型网关（PRD 7.6.7 选型轴①）。

分层：

    provider.py  抽象接口 + 档位注册表（换实现只加一个类）
    minimax.py   云 API 客户端（默认选型 A；本机无 GPU 的唯一可行解）
    egress.py    出域脱敏网关（白名单 / 掩码 / 逐条留痕）—— SEC-09
    fallback.py  熔断与三级降级（L1 模型 → L2 模板 → L3 人工主导）—— C-07
    cost.py      成本与 token 计量（C-02 / C-06）
    prompts.py   Prompt 资产与版本（PRD 14.5）
    writer.py    把模型接进「理由生成」环节（不改判定）—— TR-1
"""
from __future__ import annotations

from .cost import CaseCost, CostMeter
from .egress import (
    CUSTOMER_IDENTIFIER_FIELDS,
    EGRESS_PROFILES,
    EgressGuard,
    EgressPayload,
    EgressRecord,
    MaskRegistry,
)
from .fallback import CircuitBreaker, CircuitState, DegradationLevel, FallbackRunner
from .minimax import MiniMaxProvider
from .prompts import PROMPT_VERSION, SYSTEM_PROMPT, build_user_prompt
from .provider import (
    LLMProvider,
    LLMRequest,
    LLMResponse,
    ModelProfile,
    ModelRegistry,
    ProviderError,
    ProviderInvalidResponse,
    ProviderRateLimited,
    ProviderSpec,
    ProviderTimeout,
    ProviderUnavailable,
)
from .writer import ModelRationaleWriter, build_rule_text

__all__ = [
    "CaseCost", "CostMeter",
    "CUSTOMER_IDENTIFIER_FIELDS", "EGRESS_PROFILES", "EgressGuard", "EgressPayload",
    "EgressRecord", "MaskRegistry",
    "CircuitBreaker", "CircuitState", "DegradationLevel", "FallbackRunner",
    "MiniMaxProvider",
    "PROMPT_VERSION", "SYSTEM_PROMPT", "build_user_prompt",
    "LLMProvider", "LLMRequest", "LLMResponse", "ModelProfile", "ModelRegistry",
    "ProviderError", "ProviderInvalidResponse", "ProviderRateLimited",
    "ProviderSpec", "ProviderTimeout", "ProviderUnavailable",
    "ModelRationaleWriter", "build_rule_text",
]
