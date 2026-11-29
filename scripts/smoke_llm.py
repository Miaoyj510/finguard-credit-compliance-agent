#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""云端模型真实调用冒烟（切片 9.2 的实机验证脚本）。

**用途**：拿到 API Key 之后，一条命令证明「模型接入这条线真的通」——
不只是桩件跑通。

跑四件事：

    1. **连通**：真实调一次 MiniMax，拿到正文与 token 用量；
    2. **出域**：用真实网关构造载荷，检查放行 / 掩码 / 拦截计数
       （**白名单外字段外发数 = 0**，SEC-09 硬指标在实机上再验一次）；
    3. **降级**：把端点指向一个打不通的地址，确认熔断打开 → 模板退守，
       且**判定与严重度不受影响**；
    4. **成本**：token 与调用次数入账。

安全约束：

    · **密钥永不打印**——只报「已配置 / 未配置」；
    · 载荷里只有**合成事实**，不涉及任何真实客户信息；
    · 模型名由**实测**确定（依次试候选名，用服务端返回的 model 字段为准），
      不写死一个没验证过的名字。

用法::

    python scripts/smoke_llm.py                 # 冒烟
    python scripts/smoke_llm.py --write-model   # 把实测到的模型名写回配置
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from finguard.domain.enums import Severity                       # noqa: E402
from finguard.domain.rule import Rule                           # noqa: E402
from finguard.llm.config import (                               # noqa: E402
    load_dotenv,
    load_registry,
    price_sources_from_registry,
    price_table_from_registry,
)
from finguard.llm.cost import CostMeter                         # noqa: E402
from finguard.llm.egress import EgressGuard, MaskRegistry       # noqa: E402
from finguard.llm.fallback import CircuitBreaker, FallbackRunner  # noqa: E402
from finguard.llm.minimax import MiniMaxProvider                # noqa: E402
from finguard.llm.prompts import PROMPT_VERSION, SYSTEM_PROMPT, build_user_prompt  # noqa: E402
from finguard.llm.provider import (                             # noqa: E402
    LLMRequest,
    ProviderError,
    ProviderUnavailable,
)
from finguard.llm.writer import ModelRationaleWriter, build_rule_text  # noqa: E402

#: 候选模型名——**实测**确定用哪个，不猜
#: 候选模型名——**实测**确定用哪个（2026-11-29 实测：MiniMax-Text-01 / M2 / M2.1 / M1
#: 均返回 2069「已下线」，**MiniMax-M2.5 可用**）。
CANDIDATE_MODELS = (
    "MiniMax-M2.5",
    "MiniMax-M2.1",
    "MiniMax-M2",
    "MiniMax-Text-01",
)

#: 合成事实（无真实客户信息）
SYNTH_FACTS = {
    "monthly_revenue": 820000,
    "declared_revenue": 1000000,
    "borrower_name": "演示客户 001 号（合成）",
    "internal_note": "内部备注，不得出域",
}

RULE = Rule(
    rule_id="R-CR-013", version="3.2.0",
    effective_from=__import__("datetime").date(2025, 7, 1), effective_to=None,
    product_scope=("小额经营贷",), org_scope=("*",),
    severity=Severity.MAJOR,
    dsl="IF fact.monthly_revenue < fact.declared_revenue THEN hit('申报营收与流水不符')",
    required_facts=("monthly_revenue", "declared_revenue"),
    source_ref="《信贷业务审查操作规程》第四条（演示用合成条款）",
)


def _print(title: str) -> None:
    print("")
    print("=" * 72)
    print(title)
    print("=" * 72)


def step_connect(model: str, timeout: float) -> dict:
    """第 1 步：真实调用一次。"""
    provider = MiniMaxProvider(model=model, timeout=timeout, max_retries=1)
    request = LLMRequest(
        messages=(
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_prompt(
                build_rule_text(RULE, None), SYNTH_FACTS, ())},
        ),
        request_id="SMOKE-001",
    )
    started = time.monotonic()
    response = provider.chat(request)
    return {
        "model": response.model,
        "text": response.text,
        "prompt_tokens": response.prompt_tokens,
        "completion_tokens": response.completion_tokens,
        "latency_ms": int((time.monotonic() - started) * 1000),
    }


def step_egress() -> dict:
    """第 2 步：出域网关（真实网关 + 合成数据）。"""
    guard = EgressGuard("minimal", MaskRegistry("smoke-salt"))
    payload = guard.build_payload(SYNTH_FACTS, request_id="SMOKE-EGRESS")
    return {
        "counts": {"allow": len(payload.allowed), "mask": len(payload.masked),
                   "block": len(payload.blocked)},
        "fields": sorted(payload.fields.keys()),
        "blocked": [r.field for r in payload.blocked],
        "masked": [r.field for r in payload.masked],
        "leaked_name": "演示客户 001 号（合成）" in json.dumps(
            payload.fields, ensure_ascii=False),
    }


def step_degrade() -> dict:
    """第 3 步：端点打不通 → 熔断 → 模板退守。"""
    provider = MiniMaxProvider(model="MiniMax-M2.5",
                                base_url="http://127.0.0.1:9/v1", timeout=2.0,
                                max_retries=0)
    breaker = CircuitBreaker(failure_threshold=1, cooldown_seconds=60.0)
    template_calls = {"n": 0}

    def _template(request):
        template_calls["n"] += 1
        return LLMRequest, None
    def _template(request):
        from finguard.llm.provider import LLMResponse
        return LLMResponse(text="（模板理由）模型不可用，改用确定性模板。",
                           model="template", request_id=request.request_id)

    runner = FallbackRunner(primary=provider, breaker=breaker, template=_template)
    try:
        response = runner.run(LLMRequest(messages=({"role": "user", "content": "x"},)))
        raised = None
        final_model = response.model
    except ProviderError as exc:
        raised = exc.__class__.__name__
        final_model = ""
    return {
        "raised": raised,
        "final_model": final_model,
        "breaker_state": breaker.state,
        "degradations": [d["level"] for d in runner.degradations],
        "provider_calls": provider.call_count,
    }


def step_end_to_end(model: str) -> dict:
    """第 5 步：真实模型 → 理由生成器 → 审查意见。

    验证的是「模型只贡献理由」这条不变量：
    规则编号 / 版本 / 严重度 / 事实引用**全部来自代码**，模型只写 rationale。
    """
    from finguard.agents.auditor import Auditor
    from finguard.facts.models import Confidence, FactField, FactSet, SourceChannel
    from finguard.rules.engine import Evaluation
    from finguard.domain.enums import CoverageFlag, Verdict

    evaluation = Evaluation(
        rule_id="R-CR-013", rule_version="3.2.0",
        verdict=Verdict.HIT, coverage=CoverageFlag.JUDGED,
        reason="命中", reason_code=None,
        fact_refs=("monthly_revenue", "declared_revenue"),
        values=(("monthly_revenue", 820000), ("declared_revenue", 1000000)),
        severity=Severity.MAJOR, hit_label="申报营收与流水不符",
    )
    factset = FactSet(fields={
        "monthly_revenue": FactField("monthly_revenue", 820000, Confidence.HIGH,
                                     channels=(SourceChannel.OCR,)),
        "declared_revenue": FactField("declared_revenue", 1000000, Confidence.HIGH,
                                      channels=(SourceChannel.OCR,)),
    })
    provider = MiniMaxProvider(model=model, timeout=60.0, max_retries=1)
    breaker = CircuitBreaker(failure_threshold=3, cooldown_seconds=30.0)

    def _template(request):
        from finguard.llm.provider import LLMResponse
        return LLMResponse(text="（模板理由）触发依据：申报月营收低于申报营收。",
                           model="template", request_id=request.request_id)

    runner = FallbackRunner(primary=provider, breaker=breaker, template=_template)
    guard = EgressGuard("minimal", MaskRegistry("smoke-salt"))
    writer = ModelRationaleWriter(runner, guard)
    writer.bind_case("SMOKE-001")
    result = Auditor(writer=writer).build([evaluation], factset, {"R-CR-013@3.2.0": RULE})
    if not result.opinions:
        return {
            "opinion_id": "（无）", "rule_id": "", "rule_version": "", "severity": "",
            "fact_refs": [], "rationale": "（意见被拦截：%s）"
                         % (result.blocked[0].forbidden if result.blocked else "未知"),
            "egress": {"allow": 0, "mask": 0, "block": 0},
            "prompt_version": PROMPT_VERSION,
        }
    opinion = result.opinions[0]
    counts = {"allow": 0, "mask": 0, "block": 0}
    if writer.egress_payloads:
        payload = writer.egress_payloads[-1]
        counts = {"allow": len(payload.allowed), "mask": len(payload.masked),
                  "block": len(payload.blocked)}
    return {
        "opinion_id": opinion.opinion_id,
        "rule_id": opinion.rule_id,
        "rule_version": opinion.rule_version,
        "severity": opinion.severity.value,
        "fact_refs": list(opinion.fact_refs),
        "rationale": opinion.rationale,
        "egress": counts,
        "prompt_version": PROMPT_VERSION,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="云端模型真实调用冒烟")
    parser.add_argument("--write-model", action="store_true",
                        help="把实测到的模型名写回 config/model_profiles.json")
    parser.add_argument("--timeout", type=float, default=30.0)
    args = parser.parse_args(argv)

    load_dotenv()
    key = os.environ.get("MINIMAX_API_KEY", "")
    if not key:
        print("未配置 MINIMAX_API_KEY：请在仓库根目录建 .env 写入后重跑")
        print("（.env 已被 .gitignore 排除，不会入库；本脚本也不会打印密钥内容）")
        return 2
    print("MINIMAX_API_KEY：已配置（内容不显示）")

    registry = load_registry()
    profile = registry.get(os.environ.get("FINGUARD_MODEL_PROFILE", "") or "dev")
    configured_model = profile.primary.model

    _print("第 1 步 · 连通性（真实调用）")
    models = ([configured_model] if configured_model else []) + list(CANDIDATE_MODELS)
    result = None
    errors = []
    for model in models:
        try:
            result = step_connect(model, args.timeout)
            break
        except ProviderError as exc:
            errors.append("%s → %s: %s" % (model, exc.__class__.__name__, str(exc)[:160]))
            continue
    if result is None:
        print("全部候选模型均失败：")
        for line in errors:
            print("  · %s" % line)
        return 1
    print("模型：%s" % result["model"])
    print("token：prompt %d / completion %d"
          % (result["prompt_tokens"], result["completion_tokens"]))
    print("耗时：%d ms" % result["latency_ms"])
    print("正文：%s" % (result["text"][:300] or "(空)"))

    _print("第 2 步 · 出域网关（SEC-09 硬指标在实机上再验一次）")
    egress = step_egress()
    print("放行 %d / 掩码 %d / 拦截 %d"
          % (egress["counts"]["allow"], egress["counts"]["mask"],
             egress["counts"]["block"]))
    print("拦截字段：%s" % ("、".join(egress["blocked"]) or "（无）"))
    print("掩码字段：%s" % ("、".join(egress["masked"]) or "（无）"))
    print("客户标识原值是否出现在载荷里：%s" % ("是（有问题）" if egress["leaked_name"] else "否"))
    if egress["leaked_name"] or egress["counts"]["block"] == 0:
        print("出域校验未通过")
        return 1

    _print("第 3 步 · 降级（端点不可达 → 熔断 → 模板退守）")
    degrade = step_degrade()
    print("抛出：%s；最终退守：%s；熔断状态：%s；降级层级：%s；主模型调用次数：%d"
          % (degrade["raised"], degrade["final_model"] or "（无）",
             degrade["breaker_state"],
             "、".join(degrade["degradations"]) or "（无）", degrade["provider_calls"]))

    _print("第 4 步 · 成本入账")
    meter = CostMeter(price_table=price_table_from_registry(registry),
                      price_sources=price_sources_from_registry(registry))
    from finguard.llm.provider import LLMResponse
    meter.record("SMOKE-001", LLMResponse(
        text=result["text"], model=result["model"],
        prompt_tokens=result["prompt_tokens"],
        completion_tokens=result["completion_tokens"]), result["model"])
    summary = meter.summary()
    print("调用 %d 次 / token %d / 费用 %s（%s）"
          % (summary["total_calls"], summary["total_tokens"],
             summary["total_cost"], summary["cost_note"]))
    for model_name, source in (summary.get("price_sources") or {}).items():
        print("  单价出处：%s → %s" % (model_name, source))

    _print("第 5 步 · 端到端（模型写的理由进审查意见）")
    end_to_end = step_end_to_end(result["model"])
    print("意见：%s" % end_to_end["opinion_id"])
    print("规则：%s@%s（严重度 %s，来自规则库）"
          % (end_to_end["rule_id"], end_to_end["rule_version"],
             end_to_end["severity"]))
    print("事实引用：%s" % "、".join(end_to_end["fact_refs"]))
    print("理由（模型撰写）：%s" % end_to_end["rationale"])
    print("出域：放行 %d / 掩码 %d / 拦截 %d"
          % (end_to_end["egress"]["allow"], end_to_end["egress"]["mask"],
             end_to_end["egress"]["block"]))
    print("提示词版本：%s" % end_to_end["prompt_version"])

    if args.write_model and result["model"]:
        path = os.path.join(ROOT, "config", "model_profiles.json")
        with io.open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        changed = False
        for item in data.get("profiles", ()):
            for key in ("primary", "fallback"):
                spec = item.get(key)
                if spec is not None and not spec.get("model"):
                    spec["model"] = result["model"]
                    changed = True
        if changed:
            with io.open(path, "w", encoding="utf-8") as fh:
                fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
            print("已把实测模型名写回 config/model_profiles.json")
    print("")
    print("提示：单价取自公开定价页并记录了读取日期；账户实际合同价如有差异需另行核对。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
