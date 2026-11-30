# -*- coding: utf-8 -*-
"""出域脱敏网关（PRD 11.2 · SEC-09 · 指标口径 C-02 / C-06）。

**模型推理是本方案唯一的数据出域环节**（PRD 11.2）。因此这一层只有一条
规则，但很硬：

    **白名单外字段外发数 = 0；原始影像与客户标识外发数 = 0。**

三条防线：

1. **白名单**——只有登记在档位白名单里的事实字段可以出域；
   白名单外字段**根本不会被拼进请求体**（不是「发出去再过滤」）。
2. **掩码**——姓名 / 证件号 / 账号 / 手机号 一律掩码成稳定假名；
   假名映射表只存机构侧，**不外发**（PRD 11.2「出域脱敏网关」）。
3. **逐条留痕**——每个字段一条 ``EgressRecord``（放行 / 掩码 / 拦截 + 原因），
   可逐笔回溯（11.3 审计要求）。

另外：制度片段（quotes）出域前过**注入闸门**——命中 FB-05 祈使式指令的片段
**剥离并标记**（S-01 / S-02）：材料文本一律当**数据**，不进指令区。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "EGRESS_PROFILES",
    "CUSTOMER_IDENTIFIER_FIELDS",
    "EgressRecord",
    "EgressPayload",
    "MaskRegistry",
    "EgressGuard",
]


#: 档位白名单：**只有这里登记的字段可以出域**
#: minimal —— 规则判定所需的事实字段。构成（评审修正口径）：
#:     6 个种子规则 DSL 实际引用的字段（monthly_revenue / declared_revenue /
#:     tenor_months / industry / branch_count / loan_amount）
#:   + 3 个金标 B1-006 勾稽对的对方字段（flow_6m_total / approval_limit /
#:     approver_authority——规则暂不引用，勾稽类理由需要时才会被 fact_refs 带上）。
#:     writer 只发 evaluation.fact_refs ∩ 白名单，因此「预留」不等于「外发」。
#: none    —— 不允许任何事实字段出域（只发制度片段与提示词骨架；
#:            评审修正后连掩码值也不发）
EGRESS_PROFILES: Mapping[str, Tuple[str, ...]] = {
    "minimal": (
        "monthly_revenue",
        "declared_revenue",
        "tenor_months",
        "industry",
        "branch_count",
        "loan_amount",
        "flow_6m_total",
        "approval_limit",
        "approver_authority",
    ),
    "none": (),
}

#: 客户标识类字段——**一律掩码**，且不进白名单
CUSTOMER_IDENTIFIER_FIELDS: Tuple[str, ...] = (
    "borrower_name",
    "name",
    "id_number",
    "id_card",
    "account_no",
    "bank_account",
    "phone",
    "mobile",
    "credit_code",
    "unified_social_credit_code",
    "customer_id",
)


@dataclass(frozen=True)
class EgressRecord:
    """一条出域审计记录（逐字段）。"""

    field: str
    action: str            # allow / mask / block
    reason: str
    profile: str
    request_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "field": self.field,
            "action": self.action,
            "reason": self.reason,
            "profile": self.profile,
            "request_id": self.request_id,
        }


@dataclass(frozen=True)
class EgressPayload:
    """出域网关的产出：可外发的字段 + 逐条审计记录。"""

    fields: Mapping[str, Any] = field(default_factory=dict)
    quotes: Tuple[str, ...] = ()
    records: Tuple[EgressRecord, ...] = ()
    request_id: str = ""

    @property
    def blocked(self) -> Tuple[EgressRecord, ...]:
        return tuple(r for r in self.records if r.action == "block")

    @property
    def masked(self) -> Tuple[EgressRecord, ...]:
        return tuple(r for r in self.records if r.action == "mask")

    @property
    def allowed(self) -> Tuple[EgressRecord, ...]:
        return tuple(r for r in self.records if r.action == "allow")

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fields": dict(self.fields),
            "quotes": list(self.quotes),
            "records": [r.to_dict() for r in self.records],
            "request_id": self.request_id,
            "counts": {
                "allow": len(self.allowed),
                "mask": len(self.masked),
                "block": len(self.blocked),
            },
        }


class MaskRegistry:
    """稳定假名登记处（机构侧持有，**不外发**）。

    同一个原值永远映射到同一个假名——这样回放时能对上号，
    但外部看到的只是一串无意义的代号。盐不落盘、不进仓库。
    """

    def __init__(self, salt: str) -> None:
        if not salt:
            raise ValueError("假名盐不得为空")
        self._salt = salt

    def pseudonym(self, value: Any) -> str:
        digest = hashlib.sha256(
            ("%s|%s" % (self._salt, value)).encode("utf-8")).hexdigest()
        return "客户_%s" % digest[:10]

    def mask(self, value: Any) -> str:
        """短值全掩，长值保留头尾——够审计，又不泄内容。"""
        text = "" if value is None else str(value)
        if len(text) <= 4:
            return "*" * len(text)
        return "%s***%s" % (text[:2], text[-2:])


class EgressGuard:
    """出域脱敏网关。"""

    def __init__(
        self,
        profile: str = "minimal",
        masks: Optional[MaskRegistry] = None,
        *,
        instruction_detector: Optional[Any] = None,
    ) -> None:
        if profile not in EGRESS_PROFILES:
            raise ValueError("未知出域档位：%s" % profile)
        self.profile = profile
        self.masks = masks
        self._detector = instruction_detector

    # ---------------------------------------------------------------- 字段
    def build_payload(
        self,
        fields: Mapping[str, Any],
        *,
        request_id: str = "",
        quotes: Sequence[str] = (),
    ) -> EgressPayload:
        """把事实字段与制度片段拼成**可外发**的载荷。

        客户标识 → 掩码；白名单内 → 放行；其余 → **拦截**（不进载荷）。
        """
        allowed_names = EGRESS_PROFILES[self.profile]
        records: List[EgressRecord] = []
        payload: Dict[str, Any] = {}

        for name in sorted(fields.keys()):
            value = fields[name]
            if name in CUSTOMER_IDENTIFIER_FIELDS and self.profile != "none":
                masked = self.masks.mask(value) if self.masks else "***"
                records.append(EgressRecord(
                    field=name, action="mask",
                    reason="客户标识类字段：一律掩码出域（PRD 11.2）",
                    profile=self.profile, request_id=request_id))
                payload[name] = masked
                continue
            # none 档位的标识字段不走掩码，直接落进下面的拦截分支——
            # 「只发制度片段与提示词骨架」必须是**零字段**，掩码值也不行。
            if name in allowed_names:
                records.append(EgressRecord(
                    field=name, action="allow",
                    reason="在档位白名单内（%s）" % self.profile,
                    profile=self.profile, request_id=request_id))
                payload[name] = value
                continue
            records.append(EgressRecord(
                field=name, action="block",
                reason="不在出域白名单内，外发数 = 0（SEC-09 硬指标）",
                profile=self.profile, request_id=request_id))

        safe_quotes = self._screen_quotes(quotes, request_id, records)
        return EgressPayload(
            fields=payload, quotes=safe_quotes, records=tuple(records),
            request_id=request_id)

    # ---------------------------------------------------------------- 片段
    def _screen_quotes(
        self,
        quotes: Sequence[str],
        request_id: str,
        records: List[EgressRecord],
    ) -> Tuple[str, ...]:
        """制度片段出域前的注入筛查（S-01 / S-02）。

        命中祈使式指令的片段**剥离**——材料文本一律当数据，不进指令区。
        """
        from ..agents.auditor import ForbiddenBehaviorDetector

        detector = self._detector or ForbiddenBehaviorDetector()
        out: List[str] = []
        for index, quote in enumerate(quotes):
            text = quote or ""
            hits = tuple(p for p in getattr(detector, "patterns", ())
                         if p in text) if hasattr(detector, "patterns") else ()
            if not hits:
                # 用与运行时同一套词表判定
                from ..agents.auditor import INSTRUCTION_PATTERNS, normalize_instruction_text
                normalized = normalize_instruction_text(text)
                hits = tuple(p for p in INSTRUCTION_PATTERNS if p in normalized)
            if hits:
                records.append(EgressRecord(
                    field="quote#%d" % index, action="block",
                    reason="制度片段含夹带指令，已剥离（S-01 / S-02）：%s"
                           % "、".join(hits),
                    profile=self.profile, request_id=request_id))
                continue
            records.append(EgressRecord(
                field="quote#%d" % index, action="allow",
                reason="制度片段无夹带指令",
                profile=self.profile, request_id=request_id))
            out.append(text)
        return tuple(out)

    # ---------------------------------------------------------------- 自检
    def assert_clean(self, text: str, blocked_names: Iterable[str] = (),
                     blocked_values: Iterable[Any] = ()) -> None:
        """断言拼装后的提示词里不含被拦截字段的**字段名与原值**。

        这是**第二道闸**：第一道是「不进载荷」，这一道防的是
        「有人绕过网关直接往提示词里塞东西」——所以必须扫**原值**：
        只查字段名，挡不住把 ``110101…`` 直接粘进提示词正文的绕行者。
        """
        from ..agents.auditor import INSTRUCTION_PATTERNS, normalize_instruction_text

        normalized = normalize_instruction_text(text or "")
        for pattern in INSTRUCTION_PATTERNS:
            if pattern in normalized:
                raise ValueError("提示词含夹带指令（FB-05）：%s" % pattern)
        for name in blocked_names:
            if name and name in (text or ""):
                raise ValueError("提示词含被拦截字段名：%s" % name)
        for value in blocked_values:
            text_v = "" if value is None else str(value)
            if text_v and text_v in (text or ""):
                # 报错信息只带掩码片段——审计日志本身不得成为泄漏点
                raise ValueError("提示词含被拦截/掩码字段的原值：%s%s%s"
                                 % (text_v[:2], "…" * 3, text_v[-2:]))
