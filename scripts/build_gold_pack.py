#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""生成金标标注任务包（切片 8.0）。

产出**三个文件**，刻意把"给裁判的"与"给系统比对的"分开：

    materials.jsonl  每行一件案件的**任务包**：只有材料 + 待标字段 + 取值枚举
                     **不含任何真值**——裁判看不到答案
    truth.jsonl      每行一件案件的**技术性真值**：事实取值、规则应命中状态、
                     适用版本、覆盖度三类计数、未判定原因码（供系统比对）
    manifest.json    seed、生成时间、规则集指纹、件数、案件号清单

规则集指纹很重要：两个 Agent 必须在**同一版规则**上标注，
否则分歧可能只是"规则变了"，而不是"看法不同"。
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from finguard.eval.synth import generate_cases, rules_view  # noqa: E402
from finguard.rules.seeds import RULES as CREDIT_RULES  # noqa: E402


def rules_fingerprint(rules) -> str:
    body = "|".join("%s@%s:%s" % (r.rule_id, r.version, r.dsl) for r in rules)
    return "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()


def _registry_guard(batch_seed, batch_count, head_seed=0, head_count=0,
                    registry_path=None):
    """批次与头段区间都不得与**已登记批次**重叠（评审 9.6 修正）。"""
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from build_gold_batch import check_seed_free, load_registry
    registry = load_registry(registry_path) if registry_path else load_registry()
    check_seed_free(batch_seed, batch_count, registry)
    if head_count:
        check_seed_free(head_seed, head_count, registry)


def _registry_register(prefix, seed, count, registry_path=None):
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from build_gold_batch import SEED_REGISTRY, load_registry, save_registry
    path = registry_path or SEED_REGISTRY
    registry = load_registry(path)
    registry.setdefault("used", []).append({
        "prefix": prefix, "seed": seed, "count": count,
        "generated_at": datetime.now().isoformat(timespec="seconds")})
    save_registry(registry, path)


def main() -> int:
    for _stream in ("stdout", "stderr"):   # Windows GBK 控制台下中文报错会乱码/炸（同 run_eval.py）
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(description="生成金标标注任务包")
    ap.add_argument("--count", type=int, default=30)
    ap.add_argument("--seed", type=int, default=20261128)
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "gold", "pack"))
    ap.add_argument("--prefix", default="FG-G", help="案件号前缀；不同批次用不同前缀")
    ap.add_argument(
        "--replace-head", default=None,
        help="头段替换：新批次 PREFIX:COUNT:SEED —— 生成 COUNT 件新批次案件，"
             "替换本批次的前 COUNT 号位（用于 B1-005 / P-3 失盲处置）")
    ap.add_argument(
        "--replace-reason", default="",
        help="头段替换的原因（写进 manifest，须可审计）")
    ap.add_argument("--registry", default=None,
                    help="seed 区间登记表路径（默认 data/gold/seed_registry.json）")
    ap.add_argument("--repro", action="store_true",
                    help="复现模式：跳过全局登记检查与登记——用于**审计重放**"
                         "（按登记命令重新生成对字节），不得用作新批次发布")
    args = ap.parse_args()

    # 全局 seed 区间检查（评审 9.6 修正）：新批次不允许踩已登记区间；
    # --repro 明确豁免（复现不是发布）
    if not args.repro:
        _registry_guard(args.seed, args.count, registry_path=args.registry)

    rules = sorted(CREDIT_RULES, key=lambda r: (r.rule_id, r.version))
    cases = list(generate_cases(rules, count=args.count, seed=args.seed,
                                case_prefix=args.prefix))

    # ---- 头段替换（P-3 失盲处置）：新批次顶掉本批次的前 N 号位 ----
    replaced_head = None
    if args.replace_head:
        try:
            head_prefix, head_count, head_seed = args.replace_head.split(":")
            head_count = int(head_count)
            head_seed = int(head_seed)
        except ValueError:
            raise SystemExit("--replace-head 格式应为 PREFIX:COUNT:SEED")
        # 原因必填要**真必填**（评审 8.3 修正）：旧实现缺原因时填占位串，
        # 「原因非空」断言照样绿——没写原因的替换等于没留痕。
        if not (args.replace_reason or "").strip():
            raise SystemExit("--replace-head 必须同时给 --replace-reason："
                             "头段替换不留原因等于没留痕")
        if head_prefix == args.prefix:
            raise SystemExit("--replace-head 的前缀不得与本批次前缀相同："
                             "%s（号段会互相覆盖，无法审计谁顶了谁）" % head_prefix)
        if not 0 < head_count <= args.count:
            raise SystemExit("--replace-head 的 COUNT 必须在 (0, %d] 内" % args.count)
        # seed 区间防重叠（评审 8.3 修正）：case_seed = seed + index，两批的
        # seed 区间交叠会生成**内容相同、号段不同**的案件——「换一批没人见过
        # 的案件」的盲性论证随之失效。
        if head_seed < args.seed + args.count and args.seed < head_seed + head_count:
            raise SystemExit(
                "头段 seed 区间 [%d, %d] 与本批次 [%d, %d] 重叠——"
                "会生成内容相同的案件，盲性不成立（协议 §7）"
                % (head_seed, head_seed + head_count - 1,
                   args.seed, args.seed + args.count - 1))
        # 跨批次也要查全局登记表（评审 9.6 修正）：8.3 只查了「头段 vs 本批」，
        # FG-C 的 seed 20261129 恰恰撞的是**历史批次** FG-G 的区间——
        # 失盲处置换上来的是另一件旧题（B1-007）。
        if not args.repro:
            _registry_guard(args.seed, args.count,
                            head_seed=head_seed, head_count=head_count,
                            registry_path=args.registry)
        head_cases = list(generate_cases(rules, count=head_count, seed=head_seed,
                                         case_prefix=head_prefix))
        dropped = cases[:head_count]
        cases = head_cases + cases[head_count:]
        replaced_head = {
            "prefix": head_prefix,
            "seed": head_seed,
            "count": head_count,
            "batch_seed_range": [args.seed, args.seed + args.count - 1],
            "replaced_batch": {"prefix": args.prefix, "seed": args.seed,
                               "count": args.count},
            "new_case_ids": [c.case_id for c in head_cases],
            "dropped_case_ids": [c.case_id for c in dropped],
            "reason": args.replace_reason.strip(),
        }

    if not os.path.isdir(args.out):
        os.makedirs(args.out)

    view = rules_view(rules)
    with io.open(os.path.join(args.out, "materials.jsonl"), "w", encoding="utf-8") as fh:
        for case in cases:
            pack = case.task_pack()
            pack["rules"] = view
            fh.write(json.dumps(pack, ensure_ascii=False) + "\n")

    with io.open(os.path.join(args.out, "truth.jsonl"), "w", encoding="utf-8") as fh:
        for case in cases:
            fh.write(json.dumps(case.ground_truth(), ensure_ascii=False) + "\n")

    manifest = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "seed": args.seed,
        "count": len(cases),
        "case_ids": [c.case_id for c in cases],
        "rules_fingerprint": rules_fingerprint(rules),
        "rules": ["%s@%s" % (r.rule_id, r.version) for r in rules],
        "split": "任务包（materials）与技术真值（truth）分离；裁判只读任务包",
        "blind_batch": True,
        "blind_note": (
            "盲标批次要求：该批次的真值**未被任何裁判接触过**。"
            "实现方在开发生成器时必然见过早期批次的真值，"
            "因此换批次（不同 seed / 前缀）后该批次才可作盲标样本。"),
    }
    if replaced_head is not None:
        manifest["replaced_head"] = replaced_head
    with io.open(os.path.join(args.out, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2, sort_keys=True)

    if not args.repro:
        _registry_register(args.prefix, args.seed, args.count,
                           registry_path=args.registry)
        if replaced_head:
            _registry_register(replaced_head["prefix"], replaced_head["seed"],
                               replaced_head["count"], registry_path=args.registry)
    print("已生成 %d 件案件 -> %s%s"
          % (len(cases), args.out, "（复现模式，不登记）" if args.repro else ""))
    print("  materials.jsonl  任务包（裁判读这个）")
    print("  truth.jsonl      技术真值（系统比对读这个）")
    print("  manifest.json    指纹 %s" % manifest["rules_fingerprint"][:23])
    if replaced_head is not None:
        print("  头段替换：%s（%d 件）顶掉 %s"
              % (replaced_head["prefix"], replaced_head["count"],
                 "、".join(replaced_head["dropped_case_ids"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())