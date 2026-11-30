#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""**答辩现场一条命令**：把整个 Demo 链路跑一遍（切片 10.1）。

**为什么需要它**：答辩最怕的不是系统不好，是**现场跑不起来**。
这个脚本把「造数据 → 落库 → 起 API → 验接口 → 跑评测 → 出 Gate 判定」
串成一条命令，每一步都打印**真实结果**（不预录、不美化）。

用法::

    python scripts/demo_all.py                 # SQLite 形态（零依赖）
    python scripts/demo_all.py --postgres      # postgres 形态（需 docker）
    python scripts/demo_all.py --quick         # 跳过压测与演练（只跑主链）

退出码：0 = 全链跑通。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from typing import List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")

PG_DSN = "postgresql://finguard:finguard@127.0.0.1:55432/finguard"


def _reconfigure_streams() -> None:
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


class Step:
    """一步演示：标题 + 命令 + 成功判据。"""

    def __init__(self, title: str, cmd: Sequence[str], env: Optional[dict] = None,
                 checker=None) -> None:
        self.title = title
        self.cmd = list(cmd)
        self.env = env or {}
        self.checker = checker

    def run(self) -> Tuple[bool, str]:
        env = dict(os.environ)
        env["PYTHONPATH"] = SRC
        env["PYTHONIOENCODING"] = "utf-8"
        env.update(self.env)
        started = time.perf_counter()
        proc = subprocess.run(self.cmd, cwd=ROOT, env=env, capture_output=True,
                              text=True, encoding="utf-8", errors="replace")
        out = (proc.stdout or "") + (proc.stderr or "")
        ok = proc.returncode == 0
        if ok and self.checker is not None:
            ok, note = self.checker(out)
            out += "\n" + note
        elapsed = time.perf_counter() - started
        return ok, "[%s] %s（%.1f 秒）\n%s" % (
            "通过" if ok else "失败", self.title, elapsed, out[-2500:])


def main(argv: Optional[Sequence[str]] = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(description="答辩演示全链")
    parser.add_argument("--postgres", action="store_true", help="用 postgres 形态")
    parser.add_argument("--quick", action="store_true", help="跳过压测与演练")
    parser.add_argument("--port", type=int, default=8795)
    args = parser.parse_args(argv)

    db_target = PG_DSN if args.postgres else os.path.join(ROOT, "data", "finguard.db")
    print("=" * 74)
    print("FinGuard · 答辩演示全链（形态：%s）"
          % ("postgres" if args.postgres else "SQLite"))
    print("=" * 74)

    steps: List[Step] = [
        Step("预置演示账号（合成）",
             [sys.executable, os.path.join(ROOT, "scripts", "seed_demo_accounts.py")]),
        Step("全量回归（累积）",
             [sys.executable, os.path.join(ROOT, "scripts", "verify.py")]),
        Step("端到端演示：规则→判定→意见→签核→落库→回放→API",
             [sys.executable, os.path.join(ROOT, "scripts", "demo_sign_flow.py"),
              "--db", db_target]),
        Step("评测指标与 Gate 判定",
             [sys.executable, os.path.join(ROOT, "scripts", "run_eval.py")]),
        Step("GATE-8 上线前提清单",
             [sys.executable, os.path.join(ROOT, "scripts", "gate8_check.py")]),
    ]
    if not args.quick:
        steps.append(Step(
            "并发压测（50 并发，短窗）",
            [sys.executable, os.path.join(ROOT, "scripts", "load_test.py"),
             "--base", "http://127.0.0.1:%d" % args.port,
             "--concurrency", "50", "--duration", "10", "--ramp", "5",
             "--out", os.path.join(ROOT, "docs", "reports", "load_test_demo.md")]))

    results: List[Tuple[bool, str]] = []
    for step in steps:
        ok, detail = step.run()
        results.append((ok, step.title))
        mark = "✓" if ok else "✗"
        print("%s %s" % (mark, step.title))
        if not ok:
            print(detail)
        print("-" * 74)

    passed = sum(1 for ok, _ in results if ok)
    print("结果：%d / %d 步通过" % (passed, len(results)))
    if passed != len(results):
        print("⚠ 有步骤失败——**先修再上台**，别在答辩现场调。")
    print("=" * 74)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
