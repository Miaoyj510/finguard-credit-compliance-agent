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


def port_owner(port: int) -> str:
    """谁占着这个端口（Windows）。查不到就返回空串。"""
    try:
        import subprocess
        proc = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True,
            encoding="utf-8", errors="replace")
        for line in proc.stdout.splitlines():
            if ":%d " % port in line and "LISTENING" in line:
                return line.strip()[-6:]
    except Exception:
        pass
    return ""


def ensure_port_free(port: int) -> None:
    """**端口被占就直接拒**——绝不默默连到别人的服务上。

    这不是洁癖：切片 10.1 的演示准备时，遗留的 dev 容器占着 8765，
    脚本「起 API」失败却没报错，界面取数连到的是**容器里的旧镜像**——
    静态页 404、登录 501，看起来像产品坏了，其实是端口被占。
    **演示事故多半是环境事故，不是代码事故。**
    """
    import socket
    probe = socket.socket()
    try:
        probe.connect(("127.0.0.1", port))
        probe.close()
    except OSError:
        return          # 没人监听 → 端口可用
    owner = port_owner(port)
    raise SystemExit(
        "✗ 端口 %d 已被占用（PID %s）——**先停掉它再演示**，否则界面会连到别人的服务。\n"
        "  查：netstat -ano | findstr :%d\n"
        "  若是本项目的 docker 容器：docker compose --project-name finguard-dev down"
        % (port, owner or "?", port))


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

    # 压测那步需要**一个跑着的 API**——演示脚本必须自己起，
    # 不能指望「事先有人起着」（答辩现场没人会替你做这一步）。
    api_proc = None
    if not args.quick:
        api_env = dict(os.environ)
        api_env["PYTHONPATH"] = SRC
        api_env["FINGUARD_IDENTITY_DB"] = os.path.join(ROOT, "data", "identity.db")
        api_env["FINGUARD_DB_PATH"] = db_target
        api_env["FINGUARD_API_HOST"] = "127.0.0.1"
        api_env["FINGUARD_API_PORT"] = str(args.port)
        api_env["FINGUARD_REQUIRE_AUTH"] = "1"
        print("· 启动临时 API（压测用）：127.0.0.1:%d" % args.port)
        ensure_port_free(args.port)
        api_proc = subprocess.Popen([sys.executable, "-m", "finguard.api"],
                                    cwd=ROOT, env=api_env,
                                    stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)
        import urllib.request
        deadline = time.time() + 25
        ready = False
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/api/health" % args.port, timeout=3) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                pass
            time.sleep(0.4)
        if not ready:
            print("✗ 临时 API 未就绪——压测这步会失败，先查启动日志")
            if api_proc is not None:
                api_proc.terminate()
            return 1
        print("· 临时 API 已就绪")

    results: List[Tuple[bool, str]] = []
    try:
        for step in steps:
            ok, detail = step.run()
            results.append((ok, step.title))
            mark = "✓" if ok else "✗"
            print("%s %s" % (mark, step.title))
            if not ok:
                print(detail)
            print("-" * 74)
    finally:
        if api_proc is not None:
            try:
                api_proc.terminate()
                api_proc.wait(timeout=10)
            except Exception:
                try:
                    api_proc.kill()
                except Exception:
                    pass

    passed = sum(1 for ok, _ in results if ok)
    print("结果：%d / %d 步通过" % (passed, len(results)))
    if passed != len(results):
        print("⚠ 有步骤失败——**先修再上台**，别在答辩现场调。")
    print("=" * 74)
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
