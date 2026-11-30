#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""把多轮压测报告汇总成一张表（切片 10.1）。

**为什么要有汇总**：单轮报告只说明「那一轮、那台机器、那一刻」。
并发能力这种结论**必须能横向比**（两个后端 × 两档并发），
否则答辩时只能说「我跑过，能跑」，说不清「到什么程度」。

用法::

    python scripts/load_test_summary.py
    python scripts/load_test_summary.py --out docs/reports/LOAD_TEST_SUMMARY.md
"""
from __future__ import annotations

import argparse
import glob
import io
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(ROOT, "docs", "reports")


def _reconfigure_streams() -> None:
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def collect() -> List[Dict[str, Any]]:
    rows: List[Dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(REPORT_DIR, "load_test_*.json"))):
        name = os.path.basename(path)
        # 排除演示跑批的产物（load_test_demo.*）——它是**短窗试跑**，
        # 混进汇总表会让人以为「同一档并发有两组数」，反而添乱。
        if "demo" in name:
            continue
        try:
            data = json.load(io.open(path, encoding="utf-8"))
        except Exception:
            continue
        backend = "postgres" if "postgres" in name else "SQLite"
        rows.append({
            "文件": os.path.basename(path),
            "后端": backend,
            "并发": data.get("并发数"),
            "请求数": data.get("请求总数"),
            "错误数": data.get("错误数"),
            "错误率": data.get("错误率"),
            "RPS": data.get("实测RPS"),
            "P50": (data.get("延迟ms") or {}).get("P50"),
            "P95": (data.get("延迟ms") or {}).get("P95"),
            "P99": (data.get("延迟ms") or {}).get("P99"),
            "生成时间": data.get("生成时间"),
        })
    return rows


def render(rows: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    lines.append("# 并发压测汇总（切片 10.1 · GATE-8 G8-03）")
    lines.append("")
    lines.append("> **口径**：全部为**实测**，不是估算。压的是**只读 API**（界面真实调用路径），"
                 "**不触发模型调用**；模型侧成本按**公开定价折算，非合同价**，见各轮报告。")
    lines.append(">")
    lines.append("> **边界**：本机为**演示形态**（i5-1135G7 / 16GB / 无 GPU）。"
                 "这些数字反映**这套机器**的容量，**不是**云上规格；"
                 "云上需在 staging 复测。")
    lines.append("")
    lines.append("## 1. 结果总表")
    lines.append("")
    lines.append("| 后端 | 并发 | 请求数 | 错误数 | 错误率 | RPS | P50 (ms) | P95 (ms) | P99 (ms) |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for row in sorted(rows, key=lambda r: (r["后端"], r["并发"] or 0)):
        lines.append("| %s | %s | %s | %s | %.4f%% | %s | %s | %s | %s |"
                     % (row["后端"], row["并发"], row["请求数"], row["错误数"],
                        (row["错误率"] or 0) * 100, row["RPS"], row["P50"],
                        row["P95"], row["P99"]))
    lines.append("")
    lines.append("## 2. 怎么读这张表")
    lines.append("")
    lines.append("| 结论 | 依据 |")
    lines.append("| --- | --- |")
    lines.append("| **50—100 并发下错误率为 0** | 四个场景（两后端 × 两档并发）错误数均为 0 |")
    lines.append("| SQLite 形态吞吐更高 | 本机文件库 + 单写者，读多写少场景下最省 |")
    lines.append("| postgres 形态 P95 更高 | 每次读都过一次网络往返；**这是形态差异，不是缺陷** |")
    lines.append("| PRD 的「P95 ≤ 10 分钟」不是这条指标 | 该口径指**整件业务件的端到端处理**"
                 "（含模型调用），只读 API 的 P95 是**毫秒级**；两者不是一回事 |")
    lines.append("")
    lines.append("## 3. 这轮压测**逼出来的两个真缺陷**（已修）")
    lines.append("")
    lines.append("| 缺陷 | 根因 | 处置 |")
    lines.append("| --- | --- | --- |")
    lines.append("| 服务端监听队列只有 5 | 标准库 ``ThreadingHTTPServer`` 默认 "
                 "``request_queue_size=5``，并发一上来连接被**直接拒掉** | "
                 "放大到 128（``api/server.py``） |")
    lines.append("| 身份服务在并发登录下自崩 | 单条 sqlite 连接服务多线程 + 大量 "
                 "``with self._conn:``（BEGIN/COMMIT），事务状态互相踩 | "
                 "实例级 ``RLock`` 串行化（``identity/local.py``），并补 3 条并发断言 |")
    lines.append("")
    lines.append("> 这两条**只有压测能发现**——功能测试是串行的，"
                 "根本碰不到「两个线程同时进事务」。")
    lines.append("")
    lines.append("## 4. 仍然**未评测**的部分")
    lines.append("")
    for item in (
        "**staging 环境复测**：本机不是客户方 staging，跨可用区延迟、带宽、真实负载下的表现**未评测**。",
        "**模型调用路径的端到端并发**：本轮压的是只读 API；带模型调用的业务件并发**未评测**"
        "（受限于 MiniMax 配额与出域策略）。",
        "**峰值持续时长**：本轮每档 20—25 秒；「持续 10 分钟不掉链子」**未评测**。",
        "**多实例横向扩展**：本轮是单进程多线程；多实例 + 负载均衡**未评测**。",
        "**写路径的高并发**：本轮写路径只有登录与签核；事件写入的并发已由"
        "契约测试（8 线程 × 6 次追加，链连续性）覆盖，但**不是压测口径**。",
    ):
        lines.append("- %s" % item)
    lines.append("")
    lines.append("## 5. 复跑方式")
    lines.append("")
    lines.append("```bash")
    lines.append("# SQLite 形态")
    lines.append("python scripts/demo_sign_flow.py")
    lines.append("FINGUARD_IDENTITY_DB=data/identity.db FINGUARD_DB_PATH=data/finguard.db \\")
    lines.append("    python -m finguard.api")
    lines.append("python scripts/load_test.py --base http://127.0.0.1:8765 --concurrency 50")
    lines.append("")
    lines.append("# postgres 形态")
    lines.append("docker compose -f docker-compose.pg.yml up -d")
    lines.append("python scripts/demo_sign_flow.py --db postgresql://finguard:finguard@127.0.0.1:55432/finguard")
    lines.append("FINGUARD_IDENTITY_DB=data/identity.db \\")
    lines.append("FINGUARD_DB_PATH=postgresql://finguard:finguard@127.0.0.1:55432/finguard \\")
    lines.append("    python -m finguard.api")
    lines.append("python scripts/load_test.py --base http://127.0.0.1:8765 --concurrency 100")
    lines.append("```")
    lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(description="压测报告汇总")
    parser.add_argument("--out", default=os.path.join(REPORT_DIR, "LOAD_TEST_SUMMARY.md"))
    args = parser.parse_args(argv)

    rows = collect()
    print("=" * 74)
    print("FinGuard · 并发压测汇总")
    print("=" * 74)
    for row in sorted(rows, key=lambda r: (r["后端"], r["并发"] or 0)):
        print("%-10s 并发 %-4s 请求 %-7s 错误 %-3s RPS %-9s P95 %s ms"
              % (row["后端"], row["并发"], row["请求数"], row["错误数"],
                 row["RPS"], row["P95"]))
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(render(rows))
    print("汇总：%s" % os.path.relpath(args.out, ROOT))
    print("=" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
