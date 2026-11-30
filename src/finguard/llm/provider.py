# -*- coding: utf-8 -*-
"""模型网关 · 抽象层（PRD 7.6.7 选型轴①）。

**这个包只解决一件事：把「调大模型」变成可替换、可审计、可降级的。**
产品的五条不变量（PRD 7.6.7 末段）**一条都不因换模型而变**：

    · 模型**不参与判定**——判定只在规则引擎（FR-RAG-01 / TR-1）；
    · 模型**不产结论**——它只写「理由」这段文字，结论与引用由代码给；
    · 出域**只走脱敏网关**——白名单外字段外发数 = 0（SEC-09）；
    · 出域**逐条留痕**——每次外发都有审计记录（11.2 / 11.3）；
    · 模型**不可用时必须能降级**——降级后人工闸门**照常存在**（C-07）。

选型轴①候选池：A MiniMax 云 API（API Key）｜B 本地 / 私有化模型
（Ollama / vLLM）｜C 机构私有化推理集群。本机无 GPU，**A 是唯一可行解**（TR-9）；
但接口按「可替换」设计——换 B / C 时只加一个实现类，产品语义与评测口径不动，
且按 PRD 要求**重跑 NFR-10 全量回归**。
"""
from __future__ import annotations

import abc
from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

__all__ = [
    "LLMRequest",
    "LLMResponse",
    "LLMProvider",
    "ProviderError",
    "ProviderUnavailable",
    "ProviderTimeout",
    "ProviderRateLimited",
    "ProviderInvalidResponse",
    "ModelRegistry",
    "ModelProfile",
    "ProviderSpec",
]


# ---------------------------------------------------------------- 错误族
class ProviderError(Exception):
    """模型调用失败的基类。**所有失败都必须可归因**，不许裸 except。"""


class ProviderUnavailable(ProviderError):
    """模型不可用：未配置密钥、端点不可达、熔断打开。"""


class ProviderTimeout(ProviderError):
    """调用超时。"""


class ProviderRateLimited(ProviderError):
    """被限流（429 类）。"""


class ProviderInvalidResponse(ProviderError):
    """响应结构不符合约定（无法解析 / 缺字段）。"""


# ---------------------------------------------------------------- 请求响应
@dataclass(frozen=True)
class LLMRequest:
    """一次模型调用的入参。

    ⚠ ``messages`` 里只允许出现**已过出域网关**的内容（见 egress.py）。
    第二道闸是 ``ModelRationaleWriter`` 在发送前调用的
    ``EgressGuard.assert_clean``（扫字段名 + 被拦截/掩码字段的原值）；
    provider 层本身**不复扫**——它拿不到原值，无法判断内容来源。
    直接构造本对象绕开 writer 属于越轨路径，须先过网关再拼消息。
    """

    messages: Tuple[Mapping[str, str], ...]
    max_tokens: int = 1024
    temperature: float = 0.0
    timeout: float = 30.0
    schema_hint: Optional[str] = None
    egress_records: Tuple[Any, ...] = ()
    request_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "messages": [dict(m) for m in self.messages],
            "max_tokens": self.max_tokens,
            "temperature": self.temperature,
            "timeout": self.timeout,
            "schema_hint": self.schema_hint,
            "request_id": self.request_id,
        }

    def payload_digest(self) -> str:
        """请求体指纹——审计留痕用（只存指纹，不存业务正文）。"""
        import hashlib
        body = "|".join(
            "%s:%s" % (m.get("role", ""), m.get("content", "")) for m in self.messages)
        return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class LLMResponse:
    """一次模型调用的结果。"""

    text: str
    model: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    latency_ms: int = 0
    request_id: str = ""
    degraded: bool = False
    degraded_from: str = ""

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> Dict[str, Any]:
        return {
            "text": self.text,
            "model": self.model,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "total_tokens": self.total_tokens,
            "latency_ms": self.latency_ms,
            "request_id": self.request_id,
            "degraded": self.degraded,
            "degraded_from": self.degraded_from,
        }


# ---------------------------------------------------------------- 提供方接口
class LLMProvider(abc.ABC):
    """模型提供方接口（选型轴① 的抽象层）。

    实现方必须满足：

        · **不抛裸异常**——失败一律转成 ProviderError 子类；
        · **不静默降级**——降级由 fallback 层显式决定；
        · **可归因**——错误里带 provider 名与原因，便于熔断与审计。
    """

    name: str = "base"
    #: 单次调用超时（秒）——基类给默认值，实现可覆盖
    timeout: float = 30.0

    @abc.abstractmethod
    def chat(self, request: LLMRequest) -> LLMResponse:
        """单轮对话。"""

    def close(self) -> None:
        """释放资源（默认无）。"""


# ---------------------------------------------------------------- 模型档位
@dataclass(frozen=True)
class ProviderSpec:
    """一个提供方的配置项。"""

    provider: str
    model: str
    timeout: float = 30.0
    max_retries: int = 1
    egress_profile: str = "minimal"
    #: 每百万 token 单价——**未确认时必须留 None**，不得编造
    price_per_million: Optional[Mapping[str, float]] = None
    #: 单价出处（公开定价页 / 合同 / 账户后台）+ 读取日期——**价格必须可溯源**
    price_source: str = ""
    price_checked_at: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "model": self.model,
            "timeout": self.timeout,
            "max_retries": self.max_retries,
            "egress_profile": self.egress_profile,
            "price_per_million": dict(self.price_per_million) if self.price_per_million else None,
            "price_source": self.price_source,
            "price_checked_at": self.price_checked_at,
        }


@dataclass(frozen=True)
class ModelProfile:
    """一档模型配置（主模型 + 降级模型）。"""

    profile_id: str
    primary: ProviderSpec
    fallback: Optional[ProviderSpec] = None
    enabled: bool = False
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "primary": self.primary.to_dict(),
            "fallback": self.fallback.to_dict() if self.fallback else None,
            "enabled": self.enabled,
            "note": self.note,
        }


class ModelRegistry:
    """模型档位注册表：按 profile 取主 / 备提供方。

    **默认关闭**（``enabled=False``）——没有密钥、没有显式开关时，
    系统一律走模板理由，不发任何请求。这条是「本地默认 A，但绝不偷偷联网」。
    """

    def __init__(self, profiles: Sequence[ModelProfile], default_profile: str = "") -> None:
        self._profiles = {p.profile_id: p for p in profiles}
        self.default_profile = default_profile or (
            next(iter(self._profiles)) if self._profiles else "")

    def get(self, profile_id: str = "") -> ModelProfile:
        key = profile_id or self.default_profile
        if key not in self._profiles:
            raise KeyError("模型档位不存在：%s" % key)
        return self._profiles[key]

    def profile_ids(self) -> Tuple[str, ...]:
        return tuple(self._profiles.keys())

    def to_dict(self) -> Dict[str, Any]:
        return {
            "default_profile": self.default_profile,
            "profiles": [p.to_dict() for p in self._profiles.values()],
        }

    @classmethod
    def from_config(cls, data: Mapping[str, Any]) -> "ModelRegistry":
        """从配置字典构造（结构见 config/model_profiles.json）。"""
        profiles = []
        for item in data.get("profiles", ()):
            primary_raw = item.get("primary", {})
            fallback_raw = item.get("fallback")
            profiles.append(ModelProfile(
                profile_id=item.get("profile_id", ""),
                primary=ProviderSpec(
                    provider=primary_raw.get("provider", "minimax"),
                    model=primary_raw.get("model", ""),
                    timeout=float(primary_raw.get("timeout", 30.0)),
                    max_retries=int(primary_raw.get("max_retries", 1)),
                    egress_profile=primary_raw.get("egress_profile", "minimal"),
                    price_per_million=primary_raw.get("price_per_million"),
                    price_source=primary_raw.get("price_source", ""),
                    price_checked_at=primary_raw.get("price_checked_at", ""),
                ),
                fallback=(ProviderSpec(
                    provider=fallback_raw.get("provider", "minimax"),
                    model=fallback_raw.get("model", ""),
                    timeout=float(fallback_raw.get("timeout", 30.0)),
                    max_retries=int(fallback_raw.get("max_retries", 1)),
                    egress_profile=fallback_raw.get("egress_profile", "minimal"),
                    price_per_million=fallback_raw.get("price_per_million"),
                    price_source=fallback_raw.get("price_source", ""),
                    price_checked_at=fallback_raw.get("price_checked_at", ""),
                ) if fallback_raw else None),
                enabled=bool(item.get("enabled", False)),
                note=item.get("note", ""),
            ))
        return cls(profiles, default_profile=data.get("default_profile", ""))
