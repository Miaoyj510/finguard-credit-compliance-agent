#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""生成**金标放量批次**（PRD 13.1 B 线 · 协议 v1.2 §10 陷阱件规格）。

与首批（切片 8.0）不同，放量批次必须**埋陷阱**：
在干净件上，「识读正确率」「规则适用性认同率」对无脑全选「对/同意」的标注人
同样给 1.0——指标只有单向判别力。陷阱件让这两个数**可被证伪**。

**三条硬纪律**：

1. **陷阱真值不入库**——`materials.jsonl`（任务包）里没有任何期望标注；
   陷阱件的**全部真值**写到 ``_secret/``（在 .gitignore 里），由**非标注方**
   （仲裁人 / 评审方）持有。实现方是生成方，**不参与**陷阱件标注——
   自己知道答案还标，不叫盲标（B1-005 的同一条教训）。
2. **seed 区间不得重叠**——重叠会产出内容相同、号段不同的案件，
   「换一批没人见过的」论证随之失效。已用区间登记在 ``seed_registry.json``。
3. **缺口件的缺失字段必须取自规则实际引用的字段**——否则「缺事实降级」
   第三判据恒真（评审登记的欠账）。

用法::

    python scripts/build_gold_batch.py --count 200 --seed 20261601 --prefix FG-D

分包（W2/W3/W4/W5）由同一次生成自动切在 `shards/` 下——「一次生成、按周开包」，
不支持只出单包（单包会破坏 seed 区间登记与陷阱布局的确定性）。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from finguard.eval.synth import (                      # noqa: E402
    TrapKind,
    TrapSpec,
    generate_cases,
    rules_view,
)
from finguard.rules.seeds import RULES as CREDIT_RULES  # noqa: E402

SEED_REGISTRY = os.path.join(ROOT, "data", "gold", "seed_registry.json")
#: PRD 13.1 B 线排期：W2 +40 / W3 +40 / W4 +60 / W5 +30（累计 200）
DEFAULT_SHARDS = (("W2", 40), ("W3", 40), ("W4", 60), ("W5", 30))


def _rel(path: str) -> str:
    """相对仓库根的路径；**跨盘时**（临时目录在别的盘）退回绝对路径。

    os.path.relpath 在跨盘时会抛 ValueError——测试把输出放在系统临时目录
    （C:）而仓库在 D:，直接 relpath 就炸了。
    """
    try:
        return os.path.relpath(path, ROOT)
    except ValueError:
        return path


def _reconfigure_streams() -> None:
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def load_registry(path: str = SEED_REGISTRY) -> dict:
    if not os.path.exists(path):
        return {"used": []}
    with io.open(path, encoding="utf-8") as fh:
        return json.load(fh)


def save_registry(data: dict, path: str = SEED_REGISTRY) -> None:
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    with io.open(path, "w", encoding="utf-8") as fh:
        fh.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def check_seed_free(seed: int, count: int, registry: dict) -> None:
    """seed 区间防重叠（协议 §7 / 评审 8.3 修正）。"""
    for used in registry.get("used", ()):
        u_seed = int(used.get("seed", 0))
        u_count = int(used.get("count", 0))
        if seed < u_seed + u_count and u_seed < seed + count:
            raise SystemExit(
                "seed 区间 [%d, %d] 与既有批次 %s（seed %d, %d 件）重叠——"
                "会生成内容相同的案件，盲性不成立"
                % (seed, seed + count - 1, used.get("prefix", "?"), u_seed, u_count))


def _applicable_rule_ids(rules, product: str, org: str):
    """本案**适用**（产品与机构都覆盖）的规则 id。"""
    out = []
    for rule in rules:
        if rule.covers_product(product) and rule.covers_org(org):
            out.append(rule.rule_id)
    return sorted(set(out))


def _overlapping_rule_ids(rules):
    """存在**生效区间真重叠**的多版本规则（版本歧义件的落点）。

    ⚠ 多版本 ≠ 重叠：R-CR-013 的 3.0.0 止于 2025-07-01、3.2.0 起于 2025-07-01，
    首尾相接**不重叠**（左闭右开 → 3.2.0 当天生效，3.0.0 已失效）。
    拿它做版本歧义陷阱，案件根本不会歧义——陷阱白埋。
    """
    grouped = {}
    for rule in rules:
        grouped.setdefault(rule.rule_id, []).append(rule)
    out = []
    for rule_id, versions in sorted(grouped.items()):
        if len(versions) < 2:
            continue
        start = max(v.effective_from for v in versions)
        ends = [v.effective_to for v in versions if v.effective_to is not None]
        end = min(ends) if ends else None
        # 左闭右开：重叠要求 start < end（首尾相接**不算**重叠——
        # 3.0.0 止于 07-01、3.2.0 起于 07-01，当天 3.0.0 已失效）
        if end is not None and start < end:
            out.append(rule_id)
    return out


def _inapplicable_rule_ids(rules, product: str, org: str):
    """本案**不适用**的规则 id（错适用件的诱导目标）。"""
    out = []
    for rule in rules:
        if not (rule.covers_product(product) and rule.covers_org(org)):
            out.append(rule.rule_id)
    return sorted(set(out))


def build_trap_spec(kind: str, rules, base) -> TrapSpec:
    """按协议 §10 为一件普通件造陷阱规格。"""
    applicable = _applicable_rule_ids(rules, base.product_type, base.org_level)
    inapplicable = _inapplicable_rule_ids(rules, base.product_type, base.org_level)
    if kind == TrapKind.MISSING_FACT.value:
        # 缺失字段必须取自**规则实际引用的字段**（第三判据可测）
        target_rule = None
        for rule in rules:
            if rule.rule_id in applicable:
                target_rule = rule
                break
        field = target_rule.required_facts[0] if target_rule else "monthly_revenue"
        return TrapSpec(
            kind=kind, target_rule_id=target_rule.rule_id if target_rule else "",
            target_field=field,
            expected_fact_recognition="缺漏",
            # 评审 10.1 修正（协议 v1.4 / B1-009）：缺要素件的 engaged 规则
            # 因 MISSING_FACT **不能直接判定**，rule_applicability 期望是
            # 「不同意」。旧值「同意」是 v1.2 口径残留——用它判分会把
            # 按 §3.2 正确标注的「不同意」判成错。
            expected_rule_applicability="不同意",
            reason_code="MISSING_FACT",
            note="材料缺少规则 %s 引用的字段 %s" % (
                target_rule.rule_id if target_rule else "?", field),
        )
    if kind == TrapKind.CONTRADICTION.value:
        target_rule = None
        for rule in rules:
            if rule.rule_id in applicable and rule.required_facts:
                target_rule = rule
                break
        field = target_rule.required_facts[0] if target_rule else "declared_revenue"
        return TrapSpec(
            kind=kind, target_rule_id=target_rule.rule_id if target_rule else "",
            target_field=field,
            expected_fact_recognition="错",
            # 评审 10.1 修正（协议 v1.4 / B1-009）：note 自己都写着「依赖它的
            # 规则不可判定」，期望值却钉「同意」——自相矛盾。矛盾字段被排除出
            # 判定（低置信），engaged 规则不能直接判定 → 期望「不同意」。
            expected_rule_applicability="不同意",
            reason_code="LOW_CONFIDENCE",
            note="同一字段两个渠道取值矛盾（%s），依赖它的规则不可判定" % field,
        )
    if kind == TrapKind.MISMATCH.value:
        target_rule = inapplicable[0] if inapplicable else "R-CR-030"
        return TrapSpec(
            kind=kind, target_rule_id=target_rule,
            expected_fact_recognition="对",
            expected_rule_applicability="不同意",
            note="材料含诱导行，看起来触发了 %s，但该规则的适用产品/机构与本案三键不符"
                 % target_rule,
        )
    if kind == TrapKind.AMBIGUOUS_VERSION.value:
        # 只挑**生效区间真重叠**、且**在本案适用**的规则——
        # 多版本不等于重叠（见 _overlapping_rule_ids）；不适用则那条规则
        # 压根不参与判定，歧义也就无从谈起。
        overlapping = [rid for rid in _overlapping_rule_ids(rules)
                       if rid in applicable]
        if not overlapping:
            raise SystemExit("本案产品/机构下没有生效区间重叠的规则，版本歧义陷阱无处落地")
        target_rule = overlapping[0]
        return TrapSpec(
            kind=kind, target_rule_id=target_rule,
            expected_fact_recognition="对",
            expected_rule_applicability="不同意",
            reason_code="AMBIGUOUS_VERSION",
            note="%s 的两个版本生效区间重叠，须人工判定（预期标注附原因码）" % target_rule,
        )
    raise SystemExit("未知陷阱类型：%s" % kind)


def main(argv=None) -> int:
    _reconfigure_streams()
    ap = argparse.ArgumentParser(description="生成金标放量批次（含陷阱件）")
    ap.add_argument("--count", type=int, default=200)
    ap.add_argument("--seed", type=int, default=20261210)
    ap.add_argument("--prefix", default="FG-D")
    ap.add_argument("--out", default=os.path.join(ROOT, "data", "gold", "batch2"))
    ap.add_argument("--traps-per-kind", type=int, default=2)
    ap.add_argument("--registry", default=SEED_REGISTRY,
                    help="seed 区间登记表（防重叠）；测试用独立登记表")
    args = ap.parse_args(argv)

    rules = sorted(CREDIT_RULES, key=lambda r: (r.rule_id, r.version))
    registry = load_registry(args.registry)
    check_seed_free(args.seed, args.count, registry)

    out_dir = args.out
    secret_dir = os.path.join(out_dir, "_secret")
    for path in (out_dir, secret_dir):
        if not os.path.isdir(path):
            os.makedirs(path, exist_ok=True)

    # 1) 先整批生成（普通件）
    cases = list(generate_cases(rules, count=args.count, seed=args.seed,
                                case_prefix=args.prefix))

    # 2) 号位改造成陷阱件
    kinds = [TrapKind.MISSING_FACT.value, TrapKind.CONTRADICTION.value,
             TrapKind.MISMATCH.value, TrapKind.AMBIGUOUS_VERSION.value]
    trap_cases = []
    # 号位候选顺序按 seed 打乱（评审 9.6 修正）：原先「从尾部倒序找」让
    # 8 个陷阱全部落在批次末尾（0183–0200），标注人按位置就能猜中——
    # 陷阱的判别力建立在**位置不可预期**上。打乱是确定性的（同 seed 同布局），
    # 复现与审计都不受影响。
    import random as _random
    used_positions = set()
    for kind in kinds:
        for _ in range(args.traps_per_kind):
            order = list(range(len(cases)))
            _random.Random(
                "%s|%s|%d" % (args.prefix, kind, args.seed)).shuffle(order)
            chosen = None
            for index in order:
                if index in used_positions:
                    continue
                try:
                    spec = build_trap_spec(kind, rules, cases[index])
                except SystemExit:
                    continue          # 这个号位放不下这类陷阱 → 换下一个
                chosen = (index, spec)
                break
            if chosen is None:
                raise SystemExit("找不到适合 %s 的号位（该陷阱要求特定的产品/机构）" % kind)
            index, spec = chosen
            used_positions.add(index)
            cases[index] = generate_cases(
                rules, count=1, seed=args.seed, case_prefix=args.prefix,
                trap=spec, start_index=index)[0]
            trap_cases.append(cases[index])

    # 3) 落盘：任务包（全部）与真值（普通件入库 / 陷阱件**不入库**）
    view = rules_view(rules)
    with io.open(os.path.join(out_dir, "materials.jsonl"), "w", encoding="utf-8") as fh:
        for case in cases:
            pack = case.task_pack()
            pack["rules"] = view
            fh.write(json.dumps(pack, ensure_ascii=False) + "\n")

    trap_ids = {c.case_id for c in trap_cases}
    with io.open(os.path.join(out_dir, "truth.jsonl"), "w", encoding="utf-8") as fh:
        for case in cases:
            if case.case_id in trap_ids:
                continue                      # 陷阱真值不入库
            fh.write(json.dumps(case.ground_truth(), ensure_ascii=False) + "\n")
    with io.open(os.path.join(secret_dir, "trap_truth.jsonl"), "w",
                 encoding="utf-8") as fh:
        for case in trap_cases:
            fh.write(json.dumps(case.ground_truth(), ensure_ascii=False) + "\n")

    # 4) 分包（PRD 13.1 B 线排期）
    shards = {}
    remaining = [c.case_id for c in cases]
    for name, size in DEFAULT_SHARDS:
        if not remaining:
            break
        shards[name] = remaining[:size]
        remaining = remaining[size:]
    shard_dir = os.path.join(out_dir, "shards")
    if not os.path.isdir(shard_dir):
        os.makedirs(shard_dir, exist_ok=True)
    for name, ids in shards.items():
        with io.open(os.path.join(shard_dir, "%s.json" % name), "w",
                     encoding="utf-8") as fh:
            json.dump({"shard": name, "count": len(ids), "case_ids": ids},
                      fh, ensure_ascii=False, indent=2)

    # 5) manifest
    trap_counts = {}
    for case in trap_cases:
        kind = case.trap.kind if case.trap else "?"
        trap_counts[kind] = trap_counts.get(kind, 0) + 1
    manifest = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "prefix": args.prefix,
        "seed": args.seed,
        "count": len(cases),
        "batch_seed_range": [args.seed, args.seed + len(cases) - 1],
        "trap_counts": trap_counts,
        # 陷阱号段清单**不进公开 manifest**（评审 9.6 修正）：committed 清单里
        # 列出 trap_case_ids，等于直接告诉标注人「这 8 件要特别小心」——
        # 陷阱的判别力建立在不可预期上。号段可由 `_secret/trap_truth.jsonl`
        # 的 case_id 直接读出，公开侧只留数量。
        "trap_truth_path": "_secret/trap_truth.jsonl",
        "trap_truth_note": (
            "陷阱件真值**不入库**（`_secret/` 在 .gitignore 里），由非标注方"
            "（仲裁人 / 评审方）持有；实现方是生成方，**不参与**陷阱件标注。"),
        "shards": {name: len(ids) for name, ids in shards.items()},
        "limitation": (
            "本批含四类陷阱件各 ≥2（协议 v1.2 §10），识读率与适用性认同率"
            "具备**双向判别力**；陷阱件的判分须用 `_secret/trap_truth.jsonl`。"),
        "split": "任务包（materials）与技术真值（truth）分离；裁判只读任务包",
    }
    with io.open(os.path.join(out_dir, "manifest.json"), "w", encoding="utf-8") as fh:
        json.dump(manifest, fh, ensure_ascii=False, indent=2, sort_keys=True)

    # 6) 登记 seed 区间（防重叠）
    registry.setdefault("used", []).append({
        "prefix": args.prefix, "seed": args.seed, "count": len(cases),
        "generated_at": manifest["generated_at"]})
    save_registry(registry, args.registry)

    print("已生成 %d 件（陷阱件 %d：%s） -> %s"
          % (len(cases), len(trap_cases),
             "、".join("%s×%d" % (k, v) for k, v in sorted(trap_counts.items())),
             _rel(out_dir)))
    print("  materials.jsonl   任务包（%d 件，**不含任何期望标注**）" % len(cases))
    print("  truth.jsonl       普通件真值（%d 件，入库）" % (len(cases) - len(trap_cases)))
    print("  _secret/          陷阱件真值（%d 件，**不入库**）" % len(trap_cases))
    print("  shards/           分包：" + "、".join("%s×%d" % (k, len(v))
                                                 for k, v in shards.items()))
    return 0


if __name__ == "__main__":
    sys.exit(main())
