#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""金标标注辅助器 CLI（PRD 13.1 W1 交付物②「标注工具」）。

给一批任务包（``materials.jsonl``）产出**标注人 A**的判断 + **逐条推导依据**。

**三条纪律**：

1. **只读任务包**——本脚本只打开 ``materials.jsonl``（材料 + 规则清单），
   **不读真值**；真值在磁盘上，但这条路径压根不碰它。
2. **陷阱件不标**——实现方是生成方（B1-005 教训），陷阱件由**非标注方**判分；
   脚本按 ``_secret/trap_truth.jsonl`` 的 case_id **排除**（该文件不入库）。
3. **推导依据随标注留痕**——每个字段都能回看它是怎么来的；``needs_review``
   的件单独点出来，等人确认。

用法::

    python scripts/label_gold.py --batch data/gold/batch-d \\
        --out data/gold/labels/impl-agent-batchd.jsonl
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

from finguard.eval.annotator import MaterialAnnotator     # noqa: E402
from finguard.eval.gold import LABEL_SCALES                 # noqa: E402


def _read_jsonl(path):
    if not os.path.exists(path):
        return []
    with io.open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="金标标注辅助器（标注人 A）")
    parser.add_argument("--batch", default=os.path.join(ROOT, "data", "gold", "batch-d"))
    parser.add_argument("--out", default=os.path.join(
        ROOT, "data", "gold", "labels", "impl-agent-batchd.jsonl"))
    parser.add_argument("--shard", default="", help="只标某个分包（如 W2）")
    parser.add_argument("--include-traps", action="store_true",
                        help="⚠ 连陷阱件一起标（默认排除——实现方是生成方）")
    args = parser.parse_args(argv)

    batch_dir = args.batch
    materials = _read_jsonl(os.path.join(batch_dir, "materials.jsonl"))
    if not materials:
        print("批次里没有任务包：%s" % batch_dir)
        return 2

    if args.shard:
        shard_path = os.path.join(batch_dir, "shards", "%s.json" % args.shard)
        with io.open(shard_path, encoding="utf-8") as fh:
            wanted = set(json.load(fh)["case_ids"])
        materials = [m for m in materials if m["case_id"] in wanted]

    trap_ids = set()
    if not args.include_traps:
        secret_path = os.path.join(batch_dir, "_secret", "trap_truth.jsonl")
        if not os.path.exists(secret_path):
            # 评审 10.1 修正：此前缺 _secret 文件时 trap_ids 静默为空——
            # 「自动排除陷阱件」这条纪律在任何没有真值的机器上**悄悄失效**，
            # 生成方会把陷阱件当普通件标掉。排除不了就必须停下来，
            # 这是 fail-closed，不是可选项。
            print("拒绝标注：找不到陷阱真值 %s ——无法排除陷阱件。\n"
                  "  本脚本只应在**持有 _secret 的实现方机器**上跑；\n"
                  "  确要连陷阱一起标（如非标注方判分复核），显式加 --include-traps。"
                  % secret_path)
            return 2
        for item in _read_jsonl(secret_path):
            trap_ids.add(item["case_id"])

    annotator = MaterialAnnotator()
    today = datetime.utcnow().strftime("%Y-%m-%d")
    rows = []
    review = []
    distribution: Dict[str, Dict[str, int]] = {}
    skipped_traps = 0
    for pack in materials:
        case_id = pack.get("case_id", "")
        if case_id in trap_ids:
            skipped_traps += 1
            continue
        result = annotator.annotate(pack)
        for name, value in result.labels.items():
            if value not in LABEL_SCALES[name]:
                raise SystemExit("标注取值 %r 不在枚举 %s 内（%s）"
                                 % (value, name, case_id))
        distribution_row = result.to_dict()
        distribution_row["labeled_at"] = today
        rows.append(distribution_row)
        if result.needs_review:
            review.append("%s：%s" % (case_id, result.review_reason))
        for name, value in result.labels.items():
            distribution.setdefault(name, {})
            distribution[name][value] = distribution.get(name, {}).get(value, 0) + 1

    out_dir = os.path.dirname(os.path.abspath(args.out))
    if out_dir and not os.path.isdir(out_dir):
        os.makedirs(out_dir, exist_ok=True)
    with io.open(args.out, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")

    print("已标注 %d 件 → %s" % (len(rows), os.path.relpath(args.out, ROOT)))
    if skipped_traps:
        print("  排除陷阱件 %d 件（实现方是生成方，不参与陷阱件标注）" % skipped_traps)
    print("  标签分布：")
    for name in sorted(distribution):
        parts = ["%s=%d" % (v, n) for v, n in sorted(distribution[name].items())]
        print("    %-24s %s" % (name, "、".join(parts)))
    if review:
        print("  ⚠ 需人工确认 %d 件：" % len(review))
        for line in review[:10]:
            print("    · %s" % line)
    else:
        print("  需人工确认：0 件")
    return 0


if __name__ == "__main__":
    sys.exit(main())
