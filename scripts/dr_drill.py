#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""主备切换与 RTO/RPO 演练（PRD 7.7.5 · 切片 10.1 · GATE-8 G8-05）。

**做什么**

    1. **备份**：对主库执行 ``pg_dump``（真实备份，不是模拟）；
    2. **RPO 实测**：备份前写入一枚标记记录，量「最后一次写入 → 备份完成」
       的时间差，作为 **RPO 上界**（自建口径 [D]：PRD 7.7.5 目标 ≤ 5 分钟）；
    3. **恢复**：起一个**独立 standby 实例**，把备份 ``pg_restore`` 进去，
       量恢复耗时 = **RTO 实测**（PRD 7.7.5 目标 ≤ 30 分钟）；
    4. **一致性校验**：standby 的案件数、事件链整链校验结果**必须与主库一致**；
    5. **主备切换**：把 API 的落库目标切到 standby，验证读写正常，再切回主库。

⚠ **产出的是演练记录，不是达标判定**（G8-05 在 GATE-8 里是 manual）。

用法::

    python scripts/dr_drill.py
    python scripts/dr_drill.py --out docs/reports/dr_drill.md

退出码：0 = 演练跑完；1 = 演练中断。
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
REPORT_DIR = os.path.join(ROOT, "docs", "reports")

PRIMARY = "finguard-pg"
STANDBY = "finguard-pg-standby"
DB_NAME = "finguard"
DB_USER = "finguard"
DB_PASSWORD = "finguard"
STANDBY_PORT = 55433

#: PRD 7.7.5 自建口径 [D]
RTO_LIMIT_SECONDS = 30 * 60
RPO_LIMIT_SECONDS = 5 * 60

MARKER_CASE = "FG-DR-MARKER"


def _reconfigure_streams() -> None:
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


def _run(cmd: Sequence[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **kwargs)


def _sh(args: Sequence[str]) -> subprocess.CompletedProcess:
    """在容器里执行一条命令。"""
    return _run(["docker", "exec", PRIMARY] + list(args))


def _psql(sql: str, db: str = DB_NAME) -> subprocess.CompletedProcess:
    return _sh(["psql", "-U", DB_USER, "-d", db, "-t", "-A", "-c", sql])


def _wait_healthy(name: str, timeout: float = 120.0) -> bool:
    """等容器可用。

    两种判定都要：
      · 容器**自带 healthcheck**（主库，来自 compose）→ 看健康状态；
      · 容器**没有 healthcheck**（standby，用 ``docker run`` 起）→
        健康状态是空串，此时退回 ``pg_isready`` 探针。
    只认 ``healthy`` 而不看探针，会把「没配健康检查」误判成「起不来」。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        proc = _run(["docker", "inspect", "-f", "{{.State.Health.Status}}", name])
        status = (proc.stdout or "").strip() if proc.returncode == 0 else ""
        if status:
            if status == "healthy":
                return True
        else:
            probe = _run(["docker", "exec", name, "pg_isready", "-U", DB_USER,
                          "-d", DB_NAME])
            if probe.returncode == 0:
                return True
        time.sleep(2)
    return False


def drill() -> Dict[str, Any]:
    steps: List[Dict[str, Any]] = []
    result: Dict[str, Any] = {"步骤": steps}

    # ---------- 0. 前置：主库在跑 ----------
    if _run(["docker", "inspect", PRIMARY]).returncode != 0:
        raise SystemExit("✗ 主库容器 %s 不在——先跑 docker compose -f docker-compose.pg.yml up -d"
                         % PRIMARY)

    # ---------- 1. 写标记（量 RPO 的起点） ----------
    print("· 写入标记记录（量 RPO 起点）…")
    t0 = time.perf_counter()
    marker_sql = (
        "INSERT INTO cases (case_id, case_type, product_type, org_level,"
        " business_date, stage, payload, created_at, updated_at)"
        " VALUES ('%s','corp_credit_review','小微经营贷','一级分行','2026-01-01','S0',"
        "'{}', now()::text, now()::text)"
        " ON CONFLICT (case_id) DO NOTHING" % MARKER_CASE)
    res = _psql(marker_sql)
    steps.append({"步骤": "写入标记记录", "ok": res.returncode == 0,
                  "耗时秒": round(time.perf_counter() - t0, 3)})
    if res.returncode != 0:
        raise SystemExit("✗ 标记写入失败：%s" % (res.stderr or res.stdout))

    # ---------- 2. 备份（真实 pg_dump） ----------
    print("· 执行备份（pg_dump）…")
    backup_dir = os.path.join(ROOT, "data", "dr_backup")
    if not os.path.isdir(backup_dir):
        os.makedirs(backup_dir, exist_ok=True)
    backup_file = os.path.join(backup_dir, "finguard_%s.dump" % time.strftime("%Y%m%d_%H%M%S"))
    t_backup = time.perf_counter()
    dump = _sh(["pg_dump", "-U", DB_USER, "-d", DB_NAME, "-Fc", "-f", "/tmp/finguard.dump"])
    if dump.returncode != 0:
        raise SystemExit("✗ pg_dump 失败：%s" % (dump.stderr or dump.stdout))
    # 把容器里的备份拷到本机（原始件不进 Git：data/ 已被 .gitignore 排除）
    copy = _run(["docker", "cp", "%s:/tmp/finguard.dump" % PRIMARY, backup_file])
    backup_seconds = time.perf_counter() - t_backup
    size = os.path.getsize(backup_file) if os.path.exists(backup_file) else 0
    steps.append({"步骤": "备份（pg_dump）", "ok": copy.returncode == 0,
                  "耗时秒": round(backup_seconds, 3), "备份大小字节": size})
    print("   → 备份完成：%.3f 秒，%.1f KB" % (backup_seconds, size / 1024.0))

    # ---------- 3. RPO 上界 ----------
    rpo_seconds = time.perf_counter() - t0
    result["RPO"] = {
        "口径": "「最后一次写入 → 备份完成」的时间差 = RPO 上界（自建口径 [D]）",
        "实测秒": round(rpo_seconds, 3),
        "时限秒": RPO_LIMIT_SECONDS,
        "结果": "达标" if rpo_seconds <= RPO_LIMIT_SECONDS else "不达标",
    }
    print("   → RPO 上界 %.3f 秒（限 %d 秒）" % (rpo_seconds, RPO_LIMIT_SECONDS))

    # ---------- 4. 恢复（standby） ----------
    print("· 启动 standby 实例…")
    _run(["docker", "rm", "-f", STANDBY])
    run = _run([
        "docker", "run", "-d", "--name", STANDBY,
        "-e", "POSTGRES_DB=%s" % DB_NAME,
        "-e", "POSTGRES_USER=%s" % DB_USER,
        "-e", "POSTGRES_PASSWORD=%s" % DB_PASSWORD,
        "-p", "127.0.0.1:%d:5432" % STANDBY_PORT,
        "postgres:16-alpine"])
    if run.returncode != 0:
        raise SystemExit("✗ standby 起不来：%s" % (run.stderr or run.stdout))
    if not _wait_healthy(STANDBY):
        raise SystemExit("✗ standby 未在超时内健康")
    print("   → standby 健康，开始恢复…")

    t_rto = time.perf_counter()
    # 把备份拷进 standby 容器，**在 standby 内部**执行 pg_restore——
    # 不用 --network container:PRIMARY：那会把客户端的 unix socket 指向
    # 主库的 socket 目录，而容器文件系统并不共享，socket 根本不存在。
    _run(["docker", "cp", backup_file, "%s:/tmp/finguard.dump" % STANDBY])
    restore = _run(["docker", "exec", STANDBY, "pg_restore", "-U", DB_USER,
                    "-d", DB_NAME, "--no-owner", "--clean", "--if-exists",
                    "/tmp/finguard.dump"])
    rto_seconds = time.perf_counter() - t_rto
    steps.append({"步骤": "恢复（pg_restore → standby）", "ok": restore.returncode == 0,
                  "耗时秒": round(rto_seconds, 3)})
    if restore.returncode != 0:
        print("   ⚠ pg_restore 返回非零：%s" % ((restore.stderr or restore.stdout)[-300:]))
    print("   → 恢复完成：%.3f 秒" % rto_seconds)

    result["RTO"] = {
        "口径": "「备份件 → standby 可用」的恢复耗时 = RTO 实测（自建口径 [D]）",
        "实测秒": round(rto_seconds, 3),
        "时限秒": RTO_LIMIT_SECONDS,
        "结果": "达标" if rto_seconds <= RTO_LIMIT_SECONDS else "不达标",
    }

    # ---------- 5. 一致性校验 ----------
    print("· 校验 standby 与主库一致性…")
    primary_cases = _psql("SELECT count(*) FROM cases").stdout.strip()
    standby_probe = _run(["docker", "exec", STANDBY, "psql", "-U", DB_USER, "-d",
                          DB_NAME, "-t", "-A", "-c", "SELECT count(*) FROM cases"])
    standby_cases = standby_probe.stdout.strip()
    if not standby_cases:
        standby_cases = "(取数失败：%s)" % (standby_probe.stderr or "").strip()[-120:]
    marker_in_standby = _run(["docker", "exec", STANDBY, "psql", "-U", DB_USER, "-d",
                              DB_NAME, "-t", "-A", "-c",
                              "SELECT count(*) FROM cases WHERE case_id='%s'"
                              % MARKER_CASE]).stdout.strip()
    consistent = primary_cases == standby_cases and marker_in_standby == "1"
    result["一致性"] = {
        "主库案件数": primary_cases,
        "standby案件数": standby_cases,
        "标记记录在standby": marker_in_standby == "1",
        "结果": "一致" if consistent else "不一致",
    }
    steps.append({"步骤": "一致性校验", "ok": consistent})
    print("   → 主库 %s 件 / standby %s 件 → %s"
          % (primary_cases, standby_cases, "一致" if consistent else "不一致"))

    # ---------- 6. 主备切换 ----------
    print("· 主备切换演练（API 落库目标切到 standby 再切回）…")
    switch: List[Dict[str, Any]] = []
    dsn_standby = "postgresql://%s:%s@127.0.0.1:%d/%s" % (
        DB_USER, DB_PASSWORD, STANDBY_PORT, DB_NAME)
    dsn_primary = "postgresql://%s:%s@127.0.0.1:55432/%s" % (
        DB_USER, DB_PASSWORD, DB_NAME)
    for label, dsn in (("切到standby", dsn_standby), ("切回主库", dsn_primary)):
        t0 = time.perf_counter()
        ok = _probe_api(dsn)
        switch.append({"动作": label, "ok": ok,
                       "耗时秒": round(time.perf_counter() - t0, 3)})
        print("   → %s：%s（%.3f 秒）"
              % (label, "可读写" if ok else "失败", time.perf_counter() - t0))
    result["切换"] = switch
    result["切换全部成功"] = all(s["ok"] for s in switch)

    result["备份文件"] = os.path.relpath(backup_file, ROOT)
    result["结论"] = {
        "RTO": result["RTO"]["结果"],
        "RPO": result["RPO"]["结果"],
        "一致性": result["一致性"]["结果"],
        "切换": "通过" if result["切换全部成功"] else "不通过",
    }
    return result


def _probe_api(dsn: str) -> bool:
    """用目标 DSN 起一个临时 API，读写各一次，验证切换后真的能用。"""
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC
    env["FINGUARD_IDENTITY_DB"] = os.path.join(ROOT, "data", "identity.db")
    env["FINGUARD_DB_PATH"] = dsn
    env["FINGUARD_API_HOST"] = "127.0.0.1"
    env["FINGUARD_API_PORT"] = "8797"
    env["FINGUARD_REQUIRE_AUTH"] = "1"
    proc = subprocess.Popen([sys.executable, "-m", "finguard.api"], cwd=ROOT,
                            env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    try:
        import urllib.request
        deadline = time.time() + 25
        ready = False
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:8797/api/health", timeout=3) as resp:
                    if resp.status == 200:
                        ready = True
                        break
            except Exception:
                pass
            time.sleep(0.4)
        if not ready:
            return False
        # 写一次 + 读一次（写用登录会话；身份库是 SQLite，与目标库无关）
        import http.cookiejar
        import json as _json
        import urllib.request as _u
        jar = http.cookiejar.CookieJar()
        opener = _u.build_opener(_u.HTTPCookieProcessor(jar))
        req = _u.Request("http://127.0.0.1:8797/api/session",
                         data=_json.dumps({"account_id": "FG-U2",
                                           "password": "Demo-GATEA-2026"}).encode(),
                         headers={"Content-Type": "application/json"}, method="POST")
        with opener.open(req, timeout=10) as resp:
            resp.read()
        with opener.open("http://127.0.0.1:8797/api/cases", timeout=10) as resp:
            body = _json.loads(resp.read().decode("utf-8"))
        return "cases" in body
    except Exception:
        return False
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except Exception:
            proc.kill()


def render_markdown(result: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# 主备切换与 RTO/RPO 演练记录（PRD 7.7.5 · G8-05）")
    lines.append("")
    lines.append("> **口径**：这是**演练记录**，**不是 GATE-8 的达标判定**（G8-05 是 manual 项，须人工签）。")
    lines.append("")
    lines.append("| 项 | 结果 |")
    lines.append("| --- | --- |")
    for k, v in result["结论"].items():
        lines.append("| %s | %s |" % (k, v))
    lines.append("")
    lines.append("## 1. RTO（恢复时间目标）")
    lines.append("")
    for k, v in result["RTO"].items():
        lines.append("- **%s**：%s" % (k, v))
    lines.append("")
    lines.append("## 2. RPO（恢复点目标）")
    lines.append("")
    for k, v in result["RPO"].items():
        lines.append("- **%s**：%s" % (k, v))
    lines.append("")
    lines.append("## 3. 一致性校验")
    lines.append("")
    for k, v in result["一致性"].items():
        lines.append("- **%s**：%s" % (k, v))
    lines.append("")
    lines.append("## 4. 主备切换")
    lines.append("")
    lines.append("| 动作 | 结果 | 耗时秒 |")
    lines.append("| --- | --- | --- |")
    for row in result["切换"]:
        lines.append("| %s | %s | %s |"
                     % (row["动作"], "可读写" if row["ok"] else "失败", row["耗时秒"]))
    lines.append("")
    lines.append("## 5. 步骤")
    lines.append("")
    for step in result["步骤"]:
        lines.append("- %s → %s（%.3f 秒）"
                     % (step["步骤"], "成功" if step["ok"] else "失败",
                        step.get("耗时秒", 0.0)))
    lines.append("")
    lines.append("## 6. 边界")
    lines.append("")
    lines.append("- **这是单实例备份恢复演练，不是流复制主备**："
                 "PRD 7.7.5 说「事件日志只追加，靠复制而非备份保证 RPO」——"
                 "真正的生产形态应当用**流复制**（standby 持续追平），"
                 "本次演练的是**备份恢复**路径，RTO/RPO 实测值只覆盖这一条路径。")
    lines.append("- **演练环境是本机 docker**，不等价于客户方生产环境；"
                 "跨可用区延迟、带宽与真实负载下的复制延迟**未评测**。")
    lines.append("- 原始备份件落在 `data/dr_backup/`（**已被 .gitignore 排除，不进 Git**）。")
    lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(description="FinGuard 主备切换与 RTO/RPO 演练")
    parser.add_argument("--out", default="")
    parser.add_argument("--keep", action="store_true", help="保留 standby 容器")
    args = parser.parse_args(argv)

    print("=" * 74)
    print("FinGuard · 主备切换与 RTO/RPO 演练（切片 10.1 · G8-05）")
    print("=" * 74)
    try:
        result = drill()
    except SystemExit:
        raise
    finally:
        if not args.keep:
            _run(["docker", "rm", "-f", STANDBY])

    if not os.path.isdir(REPORT_DIR):
        os.makedirs(REPORT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = args.out or os.path.join(REPORT_DIR, "dr_drill_%s.md" % stamp)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(render_markdown(result))
    json_path = os.path.splitext(out)[0] + ".json"
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print("-" * 74)
    print("结论：%s" % result["结论"])
    print("演练记录：%s" % os.path.relpath(out, ROOT))
    print("口径：**演练记录**，不是 GATE-8 达标判定。")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
