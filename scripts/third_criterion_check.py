#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""第三判据（缺事实降级）的**判别力检查**（GATE-8 G8-19 · 切片 10.1）。

**问题在哪**：评测里的「缺事实降级正确率」判定的是——「跨渠道缺失的字段
既没进判定链、也没被任何意见引用」。如果造样本时把字段删在一条**根本不引用
它的规则**上，那这条规则压根不会因为缺这个字段而降级，**指标会恒真**：
不管系统做得多差都能拿满分。**恒真的指标比没有指标更坏**——它给人虚假的安心。

**所以要验的是「有判别力的样本数」**：缺失字段**恰好被本案绑定的规则引用**，
于是「系统忘了降级」这件事**才可能被这个指标抓到**。

**本脚本做两件事**

    1. 统计评测集里缺事实样本的**总数**与**有判别力的数量**；
    2. 若有判别力数量为 0 → 明确报告「**恒真，不可用**」，并给出补样建议。

⚠ **口径**：这是**判别力检查**，不是 GATE-8 的达标判定（G8-19 是 manual 项）。
    输出的是「证据齐不齐」，判定由仲裁人做。

用法::

    python scripts/third_criterion_check.py
    python scripts/third_criterion_check.py --batch data/gold/eval_rev_batch1.json

退出码：0 = 有判别力样本；2 = **恒真**（无可用样本，必须补样）。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

DEFAULT_BATCH = os.path.join("data", "gold", "eval_rev_batch1.json")


def _reconfigure_streams() -> None:
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def load_rule_evidence(store_path: str) -> Dict[str, List[str]]:
    """规则号 → 该规则**引用的事实字段**（``Rule.required_facts``）。

    ⚠ 口径：这里取的是**规则声明里要求的事实字段**——也就是「这条规则
    缺了这些字段就没法判定」的字段。缺失字段落在这些字段上，
    该规则**才可能因为缺它而降级**，第三判据才抓得住「忘了降级」。
    """
    from finguard.rules.seeds import RULES as CREDIT_RULES

    out: Dict[str, List[str]] = {}
    for rule in CREDIT_RULES:
        fields = set(out.get(rule.rule_id, []))
        fields.update(getattr(rule, "required_facts", ()) or ())
        out[rule.rule_id] = sorted(fields)
    return out


def check_trap_batch(path: str) -> Dict[str, Any]:
    """检查**陷阱件**批次（FG-D）里的缺要素件。

    与普通批次不同：陷阱件的缺失字段记在 ``trap.target_field``，
    目标规则记在 ``trap.target_rule_id``。这里**独立复算**它——
    不采信 ``trap.note`` 的自述（自述是生成方写的，要验就自己验）。
    """
    from finguard.rules.seeds import RULES as CREDIT_RULES

    rules = {r.rule_id: r for r in CREDIT_RULES}
    records = [json.loads(line) for line in
               io.open(path, encoding="utf-8").read().splitlines() if line.strip()]
    missing_cases: List[Dict[str, Any]] = []
    discriminating: List[Dict[str, Any]] = []
    for rec in records:
        trap = rec.get("trap") or {}
        reasons = rec.get("unresolved_reasons") or []
        if "MISSING_FACT" not in reasons:
            continue
        target_rule = trap.get("target_rule_id", "")
        target_field = trap.get("target_field", "")
        rule = rules.get(target_rule)
        declared = list(getattr(rule, "required_facts", ()) or ())
        # 该规则**确实绑定到本案**吗？（绑定结论在 rec["rules"] 里）
        bound = [r for r in rec.get("rules", []) if r.get("rule_id") == target_rule]
        hit = target_field in declared and bool(bound)
        row = {
            "case_id": rec.get("case_id"),
            "缺失字段": [target_field] if target_field else [],
            "目标规则": target_rule,
            "目标规则声明的required_facts": declared,
            "该规则是否绑定到本案": bool(bound),
            "命中判别力的字段": [target_field] if hit else [],
        }
        missing_cases.append(row)
        if hit:
            discriminating.append(row)
    return {
        "评测集": os.path.relpath(path, ROOT),
        "样本总数": len(records),
        "缺事实样本数": len(missing_cases),
        "有判别力样本数": len(discriminating),
        "判别力比例": round(len(discriminating) / len(missing_cases), 4)
        if missing_cases else None,
        "恒真": not discriminating,
        "明细": missing_cases,
        # 评审 10.1 修正：陷阱件明细**不得**把 case_id 原样写进公开报告——
        # 那等于公开陷阱号段（协议 v1.3 布置纪律「公开 manifest 不含陷阱号段」
        # 的同源要求；泄漏事故见 ARBITRATION B1-009）。渲染时用掩码号。
        "掩码案件号": True,
    }


def _mask_case_id(case_id: str) -> str:
    """确定性掩码：前缀#sha256(case_id)[:8]。仲裁人可用真值复算核对。"""
    import hashlib
    prefix = case_id.split("-")[0] if "-" in case_id else "CASE"
    return "%s#%s" % (prefix,
                      hashlib.sha256(case_id.encode("utf-8")).hexdigest()[:8])


def check(batch_path: str) -> Dict[str, Any]:
    path = batch_path if os.path.isabs(batch_path) else os.path.join(ROOT, batch_path)
    data = json.load(io.open(path, encoding="utf-8"))
    cases = data.get("cases", [])
    evidence = load_rule_evidence(data.get("rule_store", ""))

    total_cases = len(cases)
    missing_cases: List[Dict[str, Any]] = []
    discriminating: List[Dict[str, Any]] = []
    for case in cases:
        missing = list(case.get("missing_facts", []) or [])
        if not missing:
            continue
        binding = (case.get("gold") or {}).get("binding", [])
        bound_ids = [b.get("rule_id") for b in binding if b.get("rule_id")]
        referenced = set()
        for rule_id in bound_ids:
            referenced.update(evidence.get(rule_id, []))
        hit = [f for f in missing if f in referenced]
        record = {
            "case_id": case.get("case_id"),
            "缺失字段": missing,
            "绑定规则": bound_ids,
            "绑定规则引用的字段": sorted(referenced),
            "命中判别力的字段": hit,
        }
        missing_cases.append(record)
        if hit:
            discriminating.append(record)

    # 也要看 verdict 里 fact_refs 引用到的字段（更贴近实际判定链）
    verdict_refs_hit = 0
    for case in cases:
        missing = list(case.get("missing_facts", []) or [])
        if not missing:
            continue
        refs = set()
        for verdict in (case.get("gold") or {}).get("verdicts", []) or []:
            refs.update(verdict.get("fact_refs", []) or [])
        if refs and set(missing) & refs:
            verdict_refs_hit += 1

    return {
        "评测集": os.path.relpath(path, ROOT),
        "样本总数": total_cases,
        "缺事实样本数": len(missing_cases),
        "有判别力样本数": len(discriminating),
        "缺事实字段被金标fact_refs引用到的案件数": verdict_refs_hit,
        "判别力比例": round(len(discriminating) / len(missing_cases), 4)
        if missing_cases else None,
        "恒真": not discriminating,
        "明细": missing_cases,
    }


def render(result: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# 第三判据（缺事实降级）判别力检查 · G8-19")
    lines.append("")
    lines.append("> **为什么查这个**：「缺事实降级正确率」若建立在"
                 "「缺失字段不被任何绑定规则引用」的样本上，指标会**恒真**——"
                 "不管系统做得多差都拿满分。恒真的指标比没有指标更坏。")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    for k in ("评测集", "样本总数", "缺事实样本数", "有判别力样本数",
              "缺事实字段被金标fact_refs引用到的案件数", "判别力比例", "恒真"):
        if k in result:
            lines.append("| %s | %s |" % (k, result[k]))
    lines.append("")
    if result["恒真"]:
        lines.append("## 结论：❌ **恒真，不可用**")
        lines.append("")
        lines.append("评测集里**没有任何一个**缺事实样本，其缺失字段恰好被本案绑定规则引用。")
        lines.append("也就是说：这些样本**测不出**「系统忘了降级」——第三判据没有判别力。")
        lines.append("")
        lines.append("**补样要求**（协议 v1.2 §10 的「缺要素件」规格）：")
        lines.append("")
        lines.append("1. 缺失字段**必须取自规则 `evidence_fields` 里真实引用的字段**；")
        lines.append("2. 且该规则**必须绑定到本案**（三键命中，不是「不适用」）；")
        lines.append("3. 每类陷阱 ≥ 2 件；")
        lines.append("4. 造完必须重跑本脚本，`有判别力样本数` 必须 > 0。")
    else:
        lines.append("## 结论：✅ **有判别力**")
        lines.append("")
        mask = bool(result.get("掩码案件号"))
        lines.append("| case_id%s | 缺失字段 | 命中判别力的字段 |"
                     % ("（掩码）" if mask else ""))
        lines.append("| --- | --- | --- |")
        for row in result["明细"]:
            if row["命中判别力的字段"]:
                shown = (_mask_case_id(row["case_id"]) if mask
                         else row["case_id"])
                lines.append("| %s | %s | %s |" % (shown,
                                                  "、".join(row["缺失字段"]),
                                                  "、".join(row["命中判别力的字段"])))
    lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(description="第三判据判别力检查")
    parser.add_argument("--batch", default=DEFAULT_BATCH)
    parser.add_argument("--trap-batch",
                        default="data/gold/batch-d/_secret/trap_truth.jsonl",
                        help="陷阱件真值批次（生成方自产，用于自检判别力）")
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    print("=" * 74)
    print("FinGuard · 第三判据判别力检查（G8-19）")
    print("=" * 74)
    result = check(args.batch)
    print("评测集：%s" % result["评测集"])
    print("样本总数 %d · 缺事实样本 %d · **有判别力样本 %d**"
          % (result["样本总数"], result["缺事实样本数"], result["有判别力样本数"]))
    if result["恒真"]:
        print("✗ **恒真**：没有「缺失字段恰被绑定规则引用」的样本——第三判据当前不可用。")
    else:
        print("✓ 有判别力：判别力比例 %.4f" % result["判别力比例"])

    trap_result: Optional[Dict[str, Any]] = None
    trap_path = args.trap_batch
    if trap_path and os.path.exists(os.path.join(ROOT, trap_path)):
        trap_result = check_trap_batch(os.path.join(ROOT, trap_path))
        print("-" * 74)
        print("陷阱件批次：%s" % trap_result["评测集"])
        print("样本总数 %d · 缺事实样本 %d · **有判别力样本 %d**"
              % (trap_result["样本总数"], trap_result["缺事实样本数"],
                 trap_result["有判别力样本数"]))
        if trap_result["恒真"]:
            print("✗ **恒真**：陷阱件里的缺要素件也没落在规则真实引用的字段上。")
        else:
            print("✓ 有判别力：判别力比例 %.4f" % trap_result["判别力比例"])
        result["陷阱件批次"] = trap_result

    if not os.path.isdir(os.path.join(ROOT, "docs", "reports")):
        os.makedirs(os.path.join(ROOT, "docs", "reports"), exist_ok=True)
    out = args.out or os.path.join(ROOT, "docs", "reports", "third_criterion_check.md")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(render(result))
        if result.get("陷阱件批次"):
            fh.write("\n## 附：陷阱件批次（FG-D）\n\n")
            fh.write(render(result["陷阱件批次"]))
    print("报告：%s" % os.path.relpath(out, ROOT))
    print("=" * 74)
    trap = result.get("陷阱件批次")
    if result["恒真"] or (trap and trap["恒真"]):
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
