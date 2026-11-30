#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""金标标注校验与双盲比对（切片 8.0）。

三种用法：

    # 1) 校验一份标注是否合法（字段齐、取值在枚举内）
    python scripts/compare_gold.py --check data/gold/labels/impl-agent.jsonl

    # 2) 比对两份标注：裁判间一致率 + 分歧清单
    python scripts/compare_gold.py --left A.jsonl --right B.jsonl

    # 3) 再叠加与**技术真值**的一致率（裁判识读 / 规则适用性是否判对）
    python scripts/compare_gold.py --left A.jsonl --right B.jsonl --truth truth.jsonl
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from finguard.eval.gold import (            # noqa: E402
    Annotation,
    AnnotationError,
    agreement_report,
    validate_annotation,
)


def load_annotations(path, *, include_void=False):
    """读一份标注。

    **作废行（``"void": true``）默认跳过**——它们是协议历史，不参与一致率统计
    （B1-005 / P-3：FG-B-0001…0005 因对 B 侧失盲作废保留）。
    传 ``include_void=True`` 才把它们读进来（仅供审计查看）。
    """
    out = []
    skipped_void = []
    with io.open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except ValueError as exc:
                raise AnnotationError("%s 第 %d 行不是合法 JSON：%s" % (path, lineno, exc))
            if data.get("void") and not include_void:
                skipped_void.append(data.get("case_id", "第 %d 行" % lineno))
                continue
            annotation = Annotation.from_dict(data)
            try:
                validate_annotation(annotation)
            except AnnotationError as exc:
                raise AnnotationError("%s 第 %d 行：%s" % (path, lineno, exc))
            out.append(annotation)
    load_annotations.last_skipped_void = skipped_void
    return out


def load_truth(path):
    truth = {}
    with io.open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            data = json.loads(line)
            truth[data["case_id"]] = data
    return truth


#: 分歧仲裁提示：哪个字段以谁为准
ADJUDICATION_HINTS = {
    "rule_applicability": "以技术真值为准（生成器用的就是它）",
    "severity_appropriate": "以规则库为准；若规则库档位在此情形不适用，记为规则改进线索",
    "fact_recognition_ok": "以材料原文为准，重读材料",
    "reason_quality": "以材料能否支撑结论为准",
    "is_false_positive": "以核查证据为准；证据不足时取「无法判断」",
}


def expected_labels_from_truth(case):
    """从技术真值**推导期望标注**（评审 8.0/8.3 修正）。

    旧实现只数「标了几个『对/同意』」，从不读真值内容——标注人无脑全选
    也得 1.0，识读正确率是永真计数器。现在按 GOLD_LABELING §3.1/§3.2
    从真值算期望值，标注与期望不符就计入不一致（双向可证伪）：

        · fact_recognition_ok：适用规则的 evidence_fields 若有字段不在
          真值事实表里 → 期望「缺漏」；全在 → 期望「对」。
        · rule_applicability：生成器判定即技术真值 → 期望「同意」；
          ⚠ 本批合成数据不埋陷阱时，这一项只能证伪「误报不同意」，
          证伪不了「无脑同意」——放量批次必须含陷阱件（规格见
          GOLD_LABELING 第 10 节），否则报告必须带此局限说明。
    """
    trap = case.get("trap") or {}
    rules = case.get("rules") or ()
    # 真值事实表用 field_path（income.monthly_revenue），evidence_fields 用短名
    fact_names = {(f.get("field_name")
                   or (f.get("field_path") or "").rsplit(".", 1)[-1])
                  for f in (case.get("facts") or ())}
    applicable = [r for r in rules if r.get("coverage") != "不适用"]
    missing = sorted({field for r in applicable
                      for field in (r.get("evidence_fields") or ())
                      if field not in fact_names})
    if trap:
        # 陷阱件以**陷阱规格**为准：协议 §10（v1.4）逐类定死了期望标注。
        # 评审 10.1 修正（B1-009）：期望值按 kind 直接给出，**不再采信**
        # 真值文件里钉的 expected_*——batch-d 生成时的 build_gold_batch
        # 为缺要素/矛盾件钉了 rule_applicability=「同意」，那是 v1.2 旧口径
        # 残留：§3.2 v1.3/v1.4 之下这两类件的 engaged 规则因缺要素/低置信
        # **不能直接判定**，正确标注是「不同意」，按旧值判分会把对的判成错。
        kind = trap.get("kind", "")
        expected_by_kind = {
            "缺要素件": ("缺漏", "不同意"),
            "双路矛盾件": ("错", "不同意"),
            "错适用件": ("对", "不同意"),
            "版本歧义件": ("对", "不同意"),
        }
        if kind in expected_by_kind:
            fact_expected, rule_expected = expected_by_kind[kind]
        else:
            fact_expected = trap.get("expected_fact_recognition") or "对"
            rule_expected = trap.get("expected_rule_applicability") or "同意"
        return {
            "fact_recognition_ok": fact_expected,
            "rule_applicability": rule_expected,
            "missing_fact_fields": missing,
            "trap_kind": kind,
        }
    # §3.2（协议 v1.3）：本字段问「这条规则**能否在本案直接判定**」——
    # engaged 规则里只要有一条不能直接判定（版本歧义 / 缺要素），即为「不同意」。
    # ⚠ 与协议 v1.3 §3.2 同步：早期版本对普通件一律「同意」，
    #   会让「版本歧义 → 不同意」的期望（§10 陷阱件）自相矛盾。
    not_directly = [r for r in applicable if r.get("coverage") == "未判定"]
    return {
        "fact_recognition_ok": "缺漏" if missing else "对",
        "rule_applicability": "不同意" if not_directly else "同意",
        "missing_fact_fields": missing,
        "not_directly_rules": [r.get("rule_id") for r in not_directly],
    }


def truth_agreement(annotations, truth):
    """裁判 vs 技术真值：逐件用真值推导期望标注，再比对（评审修正）。"""
    fact_ok = fact_total = 0
    rule_ok = rule_total = 0
    mismatches = []
    trap_cases = 0
    unmatched = []
    for annotation in annotations:
        case = truth.get(annotation.case_id)
        if case is None:
            # 无真值可比的标注**点名**，不静默出分母（评审 9.6 修正）：
            # 放量批次里陷阱件真值在 `_secret/`，只喂公开 truth 的话，
            # 8 个陷阱会从分母无声消失——恰好在「判别力」缺席时冒充完成。
            unmatched.append(annotation.case_id)
            continue
        expected = expected_labels_from_truth(case)
        if (case.get("trap")
                or expected["fact_recognition_ok"] != "对"
                or expected["missing_fact_fields"]):
            trap_cases += 1
        fact_total += 1
        if annotation.labels.get("fact_recognition_ok") == \
                expected["fact_recognition_ok"]:
            fact_ok += 1
        else:
            mismatches.append("%s fact_recognition_ok：标注 %s，真值期望 %s"
                              % (annotation.case_id,
                                 annotation.labels.get("fact_recognition_ok"),
                                 expected["fact_recognition_ok"]))
        rule_total += 1
        label = annotation.labels.get("rule_applicability")
        if label == expected["rule_applicability"]:
            rule_ok += 1
        else:
            mismatches.append("%s rule_applicability：标注 %s，真值期望 %s"
                              % (annotation.case_id, label,
                                 expected["rule_applicability"]))
        if label == "不同意" and not (annotation.notes or "").strip():
            mismatches.append("%s 不同意未写理由（协议 §3.2 要求注明）"
                              % annotation.case_id)
    limitation = ""
    if unmatched:
        limitation = ("⚠ %d 份标注不在真值集内（%s）——陷阱件须把 _secret 真值"
                      "一并喂进来再判，否则一致率分母悄悄少掉最难的件"
                      % (len(unmatched), "、".join(unmatched[:8])))
    elif fact_total and not trap_cases:
        limitation = ("⚠ 本批无陷阱件：两项一致率只能证伪「误报」，"
                      "证伪不了「无脑对/无脑同意」；判别力待放量批次陷阱件")
    return {
        "cases": fact_total,
        "fact_recognition_correct": fact_ok,
        "fact_recognition_rate": round(fact_ok / fact_total, 6) if fact_total else None,
        "rule_applicability_agree": rule_ok,
        "rule_applicability_rate": round(rule_ok / rule_total, 6) if rule_total else None,
        "trap_cases": trap_cases,
        "unmatched": unmatched,
        "mismatches": mismatches,
        "limitation": limitation,
    }


def main() -> int:
    for _stream in ("stdout", "stderr"):   # Windows GBK 控制台打 ⚠/中文会炸（同 run_eval.py）
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="金标标注校验与双盲比对")
    ap.add_argument("--check", default=None, help="只校验这一份标注")
    ap.add_argument("--left", default=None)
    ap.add_argument("--right", default=None)
    ap.add_argument("--truth", default=None)
    ap.add_argument("--out", default=None, help="把比对结果写成 JSON")
    args = ap.parse_args()

    if args.check:
        annotations = load_annotations(args.check)
        skipped = getattr(load_annotations, "last_skipped_void", [])
        print("OK %s：%d 份标注全部合法%s"
              % (args.check, len(annotations),
                 ("（跳过作废 %d 份：%s）" % (len(skipped), "、".join(skipped)))
                 if skipped else ""))
        return 0

    # 单边模式：只给 --left 与 --truth —— 只出「裁判 vs 技术真值」的一致率。
    # 双人比对尚未开始时，用它先看单侧识读是否正确。
    if args.left and not args.right:
        if not args.truth:
            print("需要 --right（双人比对）或 --truth（单边真值比对）")
            return 2
        left = load_annotations(args.left)
        truth = load_truth(args.truth)
        info = truth_agreement(left, truth)
        print("单边真值比对：%s（%d 份标注，其中 %d 份命中真值文件）"
              % (os.path.basename(args.left), len(left), info["cases"]))
        print("  识读正确率     %s（%d / %d）"
              % (info["fact_recognition_rate"], info["fact_recognition_correct"], info["cases"]))
        print("  规则适用性认同 %s（%d / %d）"
              % (info["rule_applicability_rate"], info["rule_applicability_agree"], info["cases"]))
        for line in info.get("mismatches", ()):
            print("    ✗ %s" % line)
        if info.get("limitation"):
            print("  %s" % info["limitation"])
        skipped = getattr(load_annotations, "last_skipped_void", [])
        if skipped:
            print("  （跳过作废标注 %d 份：%s）" % (len(skipped), "、".join(skipped)))
        return 0

    if not (args.left and args.right):
        print("需要 --left 与 --right（或用 --check 校验单份）")
        return 2

    left = load_annotations(args.left)
    right = load_annotations(args.right)
    # 自比防护（评审 8.0/8.3 修正）：同一份文件、或同一个标注人的两份文件
    # 相减，一致率恒为 1.0——「双盲一致率」必须来自**两个主体**，
    # 否则这个指标天生就是一个自我确认的假数。
    if os.path.abspath(args.left) == os.path.abspath(args.right):
        print("拒绝比对：--left 与 --right 是同一份文件（自比一致率无意义）")
        return 2
    annotators_left = {a.annotator for a in left}
    annotators_right = {a.annotator for a in right}
    if annotators_left and annotators_left == annotators_right:
        print("拒绝比对：两份标注出自同一标注主体（%s）——"
              "双人独立标注要求两个主体" % "、".join(sorted(annotators_left)))
        return 2
    report = agreement_report(left, right, labels=ADJUDICATION_HINTS)

    if args.truth:
        truth = load_truth(args.truth)
        report["left_vs_truth"] = truth_agreement(left, truth)
        report["right_vs_truth"] = truth_agreement(right, truth)

    print("=" * 72)
    print("双盲比对：%s（%d 件） vs %s（%d 件）"
          % (os.path.basename(args.left), len(left),
             os.path.basename(args.right), len(right)))
    print("=" * 72)
    print("案件级一致率：%s（%d / %d）"
          % (report["case_agreement_rate"], report["cases_agree"], report["cases_compared"]))
    print("字段级一致率：%s（%d / %d）"
          % (report["field_agreement_rate"], report["fields_agree"], report["fields_compared"]))
    print("-" * 72)
    for name, stats in sorted(report["per_field"].items()):
        print("  %-22s %-6s (%d / %d)" % (name, stats["rate"], stats["agree"], stats["total"]))
    if "left_vs_truth" in report:
        print("-" * 72)
        for side in ("left_vs_truth", "right_vs_truth"):
            info = report[side]
            print("  %-14s 识读正确率 %s · 规则适用性认同率 %s"
                  % (side, info["fact_recognition_rate"], info["rule_applicability_rate"]))
    print("-" * 72)
    print("分歧 %d 项，需人工仲裁：" % report["diff_count"])
    for diff in report["diffs"]:
        print("  %-14s %-22s %s | %s"
              % (diff["case_id"], diff["field"], diff["left"], diff["right"]))
        if diff.get("adjudication_hint"):
            print("      仲裁提示：%s" % diff["adjudication_hint"])

    if args.out:
        with io.open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2, sort_keys=True)
        print("比对结果已写入 %s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())