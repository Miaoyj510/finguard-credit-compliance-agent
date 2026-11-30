#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""postgres 生产形态存储的**一键验证**（切片 9.8）。

**为什么单独一个入口**：默认回归里 postgres 契约是**跳过项**（别人的机器、
CI 上不一定有 postgres），跳过 = 未评测。要说「postgres 形态验过了」，
就必须有一条能当场把 postgres 拉起来、把契约跑完、把结论打出来的命令。

用法::

    python scripts/pg_check.py                # 起容器 → 跑契约 → 打印结论
    python scripts/pg_check.py --no-start     # 不起容器（用已有实例）
    python scripts/pg_check.py --keep         # 跑完不删容器（默认保留）

退出码：0 = 契约全过；1 = 有失败或环境不可用。

⚠ **口径**：本脚本跑过才可以说「postgres 形态已验证」；
   没跑过就是未评测，报告里不能写成「生产就绪」。
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time
from typing import List, Optional

def _reconfigure_streams() -> None:
    """把标准流切到 utf-8。

    Windows 控制台默认 GBK，验证输出里有 ✓ / ✗ / — 等字符，直接写会
    UnicodeEncodeError——**脚本自己崩在打印结果上**，比打印不出来更糟：
    崩了就看不出契约到底过没过。放在 main() 里（被当库导入时不产生副作用）。
    """
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
COMPOSE_FILE = os.path.join(ROOT, "docker-compose.pg.yml")
DEFAULT_DSN = "postgresql://finguard:finguard@127.0.0.1:55432/finguard"


def _run(cmd: List[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **kwargs)


def docker_available() -> bool:
    try:
        proc = _run(["docker", "info"])
    except FileNotFoundError:
        return False
    return proc.returncode == 0


def container_running() -> bool:
    proc = _run(["docker", "ps", "--filter", "name=finguard-pg",
                 "--filter", "status=running", "-q"])
    return proc.returncode == 0 and bool(proc.stdout.strip())


def start_container() -> bool:
    proc = _run(["docker", "compose", "-f", COMPOSE_FILE, "up", "-d"])
    if proc.returncode != 0:
        sys.stderr.write(proc.stdout + proc.stderr)
        return False
    return True


def wait_healthy(timeout: int = 90) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        proc = _run(["docker", "inspect", "-f", "{{.State.Health.Status}}",
                     "finguard-pg"])
        if proc.returncode == 0 and "healthy" in proc.stdout:
            return True
        time.sleep(2)
    return False


def run_contract(dsn: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["FINGUARD_TEST_PG_DSN"] = dsn
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run([sys.executable, os.path.join(ROOT, "scripts", "verify.py"),
                           "--suite", "storage"],
                          cwd=ROOT, env=env, capture_output=True, text=True,
                          encoding="utf-8", errors="replace")


def main(argv: Optional[List[str]] = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(description="postgres 生产形态存储验证")
    parser.add_argument("--dsn", default=os.environ.get("FINGUARD_TEST_PG_DSN",
                                                         DEFAULT_DSN))
    parser.add_argument("--no-start", action="store_true",
                        help="不起容器（用已有实例）")
    parser.add_argument("--keep", action="store_true",
                        help="跑完保留容器（默认也保留，保留是为了能复查）")
    args = parser.parse_args(argv)

    print("=" * 74)
    print("FinGuard · postgres 生产形态存储验证（切片 9.8）")
    print("=" * 74)
    print("DSN：%s" % _mask_dsn(args.dsn))

    if not docker_available():
        print("✗ docker 不可用——postgres 形态**未评测**（不是通过）")
        return 1

    if not container_running():
        if args.no_start:
            print("✗ 容器 finguard-pg 未运行，且指定了 --no-start")
            return 1
        print("· 启动 postgres 容器…")
        if not start_container():
            print("✗ 容器启动失败")
            return 1
    print("· 等待容器健康…")
    if not wait_healthy():
        print("✗ 容器未在超时内进入 healthy 状态")
        return 1
    print("· 容器健康，开始跑存储契约（SQLite + postgres 同一套断言）")

    proc = run_contract(args.dsn)
    sys.stdout.write(proc.stdout or "")
    if proc.stderr:
        sys.stderr.write(proc.stderr)
    ok = proc.returncode == 0
    print("-" * 74)
    print("结论：%s" % ("postgres 生产形态存储契约全部通过" if ok
                       else "postgres 生产形态存储契约**未通过**（见上）"))
    print("口径：本命令跑过才可写「postgres 形态已验证」；否则一律写「未评测」。")
    print("=" * 74)
    return 0 if ok else 1


def _mask_dsn(dsn: str) -> str:
    """口令在日志里打码——编排与报告都不该出现明文凭据。"""
    if "://" not in dsn:
        return dsn
    head, _, tail = dsn.partition("://")
    if "@" in tail:
        userinfo, _, host = tail.partition("@")
        if ":" in userinfo:
            user, _, _pw = userinfo.partition(":")
            userinfo = "%s:***" % user
        tail = "%s@%s" % (userinfo, host)
    return "%s://%s" % (head, tail)


if __name__ == "__main__":
    sys.exit(main())
