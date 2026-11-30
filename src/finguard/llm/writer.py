# -*- coding: utf-8 -*-
"""把模型接进审查 Agent 的**理由生成**环节（不改判定）。

**这个类唯一能做的事**：把 ``rule + facts`` 变成一段人话理由。

它**不能**做的事（产品不变量 TR-1 / FR-AUDIT-02~03）：

    · 定判定三态 —— 那是规则引擎的事；
    · 定严重度   —— 只能来自规则库；
    · 定引用三件套 —— rule_id / version / fact_refs 全部由代码给出；
    · 写结论     —— 写了也会被 FB-01 拦截（见 agents/auditor.py）。

即：**模型输出的是「理由」这一个字段，其余全是代码给的**。
"""
from __future__ import annotations

import itertools
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from ..domain.enums import Severity
from ..domain.opinion import OpinionDraft, OpinionOrigin
from ..domain.rule import Rule
from ..rules.engine import Evaluation
from .cost import CostMeter
from .egress import EgressGuard, EgressPayload
from .fallback import FallbackRunner
from .prompts import PROMPT_VERSION, SYSTEM_PROMPT, build_user_prompt
from .provider import LLMRequest

__all__ = ["ModelRationaleWriter", "build_rule_text"]


def build_rule_text(rule: Rule, evaluation: Evaluation) -> str:
    """给模型看的规则片段。

    含规则编号、版本、条件（DSL）与命中标签——**都是内部制度信息**，
    不是客户数据，因此允许出域（PRD 11.2「候选规则片段」）。
    事实取值**不在**这里，走出域网关单独管。
    """
    parts = ["规则 %s@%s" % (rule.rule_id, rule.version)]
    if rule.description:
        parts.append("说明：%s" % rule.description)
    # 注意括号：`"%s" % a or b` 会先格式化再 or——空理由时规则条件会静默丢失
    # （评审与「9.2 续二」各自独立发现同一陷阱，此处取并集：容忍 evaluation=None）
    reason = evaluation.reason if evaluation is not None else ""
    parts.append("条件：%s" % (reason or rule.dsl))
    hit_label = getattr(evaluation, "hit_label", None) if evaluation is not None else None
    if hit_label:
        parts.append("命中标签：%s" % hit_label)
    parts.append("严重度档位：%s（由规则库定义，不可改动）" % rule.severity.value)
    return "；".join(parts)


class ModelRationaleWriter:
    """模型理由生成器（实现审计模块的 RationaleWriter 协议）。"""

    def __init__(
        self,
        runner: FallbackRunner,
        egress: EgressGuard,
        *,
        cost_meter: Optional[CostMeter] = None,
        request_prefix: str = "REQ",
        prompt_version: str = PROMPT_VERSION,
    ) -> None:
        self.runner = runner
        self.egress = egress
        self.cost_meter = cost_meter
        self.request_prefix = request_prefix
        self.prompt_version = prompt_version
        self._counter = itertools.count(1)
        self.case_id = ""
        #: 审计：每次调用的摘要（**不含业务正文**）
        self.calls: list = []
        #: 出域记录汇总
        self.egress_payloads: list = []

    def bind_case(self, case_id: str) -> None:
        """绑定当前案件号（成本按件归集用）。"""
        self.case_id = case_id

    # ---------------------------------------------------------------- 主流程
    def __call__(self, rule: Rule, evaluation: Evaluation, facts: Mapping[str, Any]) -> OpinionDraft:
        request_id = "%s-%s-%03d" % (self.request_prefix, self.case_id or "NA", next(self._counter))

        # 1) 最小出域：只发这条规则**实际用到**的事实字段
        used = {name: facts[name] for name in evaluation.fact_refs if name in facts}
        payload: EgressPayload = self.egress.build_payload(used, request_id=request_id)
        self.egress_payloads.append(payload)

        # 2) 拼提示词并做**第二道闸**自检
        user_prompt = build_user_prompt(
            build_rule_text(rule, evaluation),
            payload.fields,
            payload.quotes,
        )
        # 第二道闸要扫**原值**：掩码字段（客户标识）无论长短一律禁止，
        # 拦截字段只扫长度 ≥6 的值——短数字（"3"）出现在制度文本里属正常，
        # 不设门槛会把闸门自己误杀。
        blocked_names = [r.field for r in payload.blocked]
        banned_values = [str(used[n]) for n in (r.field for r in payload.masked)
                         if n in used]
        banned_values += [str(used[n]) for n in blocked_names
                          if n in used and len(str(used[n])) >= 6]
        self.egress.assert_clean(user_prompt, blocked_names, banned_values)

        # 3) 调模型（可能降级）
        request = LLMRequest(
            messages=(
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ),
            timeout=self.runner.primary.timeout,
            request_id=request_id,
            egress_records=payload.records,
        )
        response = self.runner.run(request)

        # 4) 成本归集
        if self.cost_meter is not None:
            self.cost_meter.record(self.case_id or request_id, response, response.model)

        self.calls.append({
            "request_id": request_id,
            "case_id": self.case_id,
            "prompt_version": self.prompt_version,
            "model": response.model,
            "degraded": response.degraded,
            "degraded_from": response.degraded_from,
            "latency_ms": response.latency_ms,
            "total_tokens": response.total_tokens,
            "payload_digest": request.payload_digest(),
            "egress_counts": {
                "allow": len(payload.allowed),
                "mask": len(payload.masked),
                "block": len(payload.blocked),
            },
        })

        # 5) **结论三件套来自代码**，模型只贡献 rationale
        return OpinionDraft(
            rule_id=evaluation.rule_id,
            rule_version=evaluation.rule_version,
            severity=evaluation.severity,
            fact_refs=tuple(evaluation.fact_refs),
            rationale=response.text,
            quotes=payload.quotes,
            origin=OpinionOrigin.MODEL,
        )
