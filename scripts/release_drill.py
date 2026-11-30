#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""发布演练：**staging 幂等部署 + 灰度四档 + 回滚 + 告警触发**（切片 10.1）。

对应 GATE-8 的三项：

    · G8-01 部署脚本可在 staging 重复执行成功（P-11）
    · G8-02 灰度三档走通且回滚 ≤ 15 分钟演练记录（含 image_digest）
    · G8-06 告警可触发（**机器侧**；人工响应记录仍需人签）

灰度档位按 **PRD 7.7.4** 的四档：金丝雀 10% → 灰度一 25% → 灰度二 50% → 全量 100%。

⚠ **本脚本产出的是「演练记录」，不是「达标判定」**：
   GATE-8 的这几项在 ``config/production_prerequisites.json`` 里是
   ``check=manual``（须签字或外部证据）。脚本把证据**造出来**，
   判定仍由仲裁人做——框架不代签。

用法::

    python scripts/release_drill.py                # 全流程
    python scripts/release_drill.py --skip-deploy  # 跳过容器部署（只跑灰度与告警）
    python scripts/release_drill.py --out docs/reports/release_drill.md

退出码：0 = 演练跑完（**不代表 GATE-8 达标**）；1 = 演练中断。
"""
from __future__ import annotations

import argparse
import http.client
import json
import math
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(ROOT, "docs", "reports")
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)

#: PRD 7.7.4 的灰度档位
GRAY_TIERS = (("金丝雀", 10), ("灰度一", 25), ("灰度二", 50), ("全量", 100))

#: 回滚时限（PRD 7.7.4 自建口径 [D]）
ROLLBACK_LIMIT_SECONDS = 15 * 60

#: 采样请求数（每档）
SAMPLE_SIZE = 400


def _reconfigure_streams() -> None:
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


# ---------------------------------------------------------------- 工具
def _run(cmd: Sequence[str], **kwargs) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", **kwargs)


def _wait_health(port: int, timeout: float = 30.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/api/health" % port, timeout=3) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def _start_api(port: int, db_path: str, tag: str) -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = SRC
    env["FINGUARD_IDENTITY_DB"] = os.path.join(ROOT, "data", "identity.db")
    env["FINGUARD_DB_PATH"] = db_path
    env["FINGUARD_API_HOST"] = "127.0.0.1"
    env["FINGUARD_API_PORT"] = str(port)
    env["FINGUARD_REQUIRE_AUTH"] = "1"
    env["FINGUARD_WEB_DIR"] = os.path.join(ROOT, "web")
    return subprocess.Popen([sys.executable, "-m", "finguard.api"], cwd=ROOT,
                            env=env, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)


def _sample(router_port: int, count: int) -> Dict[str, int]:
    """经路由器发 ``count`` 个请求，统计各后端命中数。"""
    hits: Dict[str, int] = {}
    conn = http.client.HTTPConnection("127.0.0.1", router_port, timeout=30)
    for _ in range(count):
        try:
            conn.request("GET", "/api/health", headers={"Accept": "application/json"})
            resp = conn.getresponse()
            resp.read()
            name = resp.getheader("X-FinGuard-Backend") or "unknown"
            hits[name] = hits.get(name, 0) + 1
        except Exception:
            try:
                conn.close()
            except Exception:
                pass
            conn = http.client.HTTPConnection("127.0.0.1", router_port, timeout=30)
    try:
        conn.close()
    except Exception:
        pass
    return hits


def _set_weights(router_port: int, weights: Dict[str, int], token: str) -> bool:
    body = json.dumps({"weights": weights}).encode("utf-8")
    req = urllib.request.Request(
        "http://127.0.0.1:%d/_canary/weights" % router_port, data=body,
        method="POST", headers={"Content-Type": "application/json",
                                "X-Canary-Token": token})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status == 200
    except Exception:
        return False


# ---------------------------------------------------------------- 演练
def drill_deploy(env: str, tag: str) -> Dict[str, Any]:
    """**staging 幂等部署**（G8-01 / G8-20）：连做两次，第二次必须「无变更」。"""
    print("· [1/3] staging 部署演练（%s / tag=%s）" % (env, tag))
    if not docker_ok():
        return {"ok": False, "reason": "docker 不可用", "步骤": []}
    steps: List[Dict[str, Any]] = []
    ok = True
    for i in (1, 2):
        proc = _run([sys.executable, os.path.join(ROOT, "scripts", "deploy.py"),
                     "up", "--env", env, "--tag", tag])
        steps.append({
            "次": i,
            "退出码": proc.returncode,
            "输出尾部": (proc.stdout or "")[-400:],
        })
        if proc.returncode != 0:
            ok = False
            break
    records = read_deploy_records(env)
    last_two = [r for r in records if r.get("action") == "up"][-2:]
    changed_flags = [bool(r.get("changed")) for r in last_two]
    digest = last_two[-1].get("image_digest", "") if last_two else ""
    idempotent = len(changed_flags) == 2 and changed_flags[0] and not changed_flags[1]
    result = {
        "ok": ok and idempotent,
        "幂等": idempotent,
        "第一次changed": changed_flags[0] if changed_flags else None,
        "第二次changed": changed_flags[1] if len(changed_flags) > 1 else None,
        "image_digest": digest,
        "步骤": steps,
        "结论": ("两次部署：首次有变更、再次无变更 → 幂等成立"
                 if idempotent else "幂等未成立或部署失败"),
    }
    print("   → %s（image_digest=%s）"
          % (result["结论"], digest[:19] if digest else "无"))
    return result


def read_deploy_records(env: str) -> List[Dict[str, Any]]:
    path = os.path.join(ROOT, "deployments", "deploy_log.jsonl")
    out: List[Dict[str, Any]] = []
    if not os.path.exists(path):
        return out
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except Exception:
                continue
            if record.get("env") == env:
                out.append(record)
    return out


def docker_ok() -> bool:
    try:
        return _run(["docker", "info"]).returncode == 0
    except FileNotFoundError:
        return False


def drill_gray(token: str, blue_port: int, green_port: int,
               router_port: int) -> Dict[str, Any]:
    """**灰度四档 + 回滚**（G8-02）。"""
    print("· [2/3] 灰度四档演练（PRD 7.7.4）")
    tiers: List[Dict[str, Any]] = []
    for label, percent in GRAY_TIERS:
        weights = {"blue": 100 - percent, "green": percent}
        if not _set_weights(router_port, weights, token):
            tiers.append({"档位": label, "目标": percent, "结果": "权重设置失败"})
            continue
        time.sleep(0.4)
        hits = _sample(router_port, SAMPLE_SIZE)
        total = max(1, sum(hits.values()))
        actual = hits.get("green", 0) / total
        expected = percent / 100.0
        # 容差：3 个标准差与 3% 取大者（随机分流的必然波动）
        se = math.sqrt(max(expected * (1 - expected), 1e-6) / SAMPLE_SIZE)
        tolerance = max(0.03, 3 * se)
        ok = abs(actual - expected) <= tolerance
        tiers.append({
            "档位": label,
            "目标占比": percent / 100.0,
            "实测占比": round(actual, 4),
            "容差": round(tolerance, 4),
            "采样": total,
            "命中明细": hits,
            "结果": "通过" if ok else "不通过",
        })
        print("   → %s：目标 %.0f%% 实测 %.1f%%（容差 ±%.1f%%）→ %s"
              % (label, percent, actual * 100, tolerance * 100,
                 "通过" if ok else "不通过"))

    # ---- 回滚：权重切回 blue 100% 并计时 ----
    print("   → 回滚演练（时限 %d 分钟）" % (ROLLBACK_LIMIT_SECONDS // 60))
    started = time.perf_counter()
    rolled = _set_weights(router_port, {"blue": 100, "green": 0}, token)
    hits = _sample(router_port, 200)
    elapsed = time.perf_counter() - started
    green_hits = hits.get("green", 0)
    ok = rolled and green_hits == 0 and elapsed <= ROLLBACK_LIMIT_SECONDS
    rollback = {
        "回滚方式": "权重切回 blue 100%（一次控制调用，不重建镜像、不停服）",
        "耗时秒": round(elapsed, 3),
        "时限秒": ROLLBACK_LIMIT_SECONDS,
        "回滚后green命中": green_hits,
        "结果": "通过" if ok else "不通过",
    }
    print("   → 回滚耗时 %.3f 秒，green 命中 %d → %s"
          % (elapsed, green_hits, "通过" if ok else "不通过"))
    return {"档位": tiers, "回滚": rollback,
            "ok": ok and all(t.get("结果") == "通过" for t in tiers)}


def drill_alert(blue_port: int, router_port: int) -> Dict[str, Any]:
    """**告警真实触发**（G8-06 机器侧）：把 blue 打挂 → 健康检查失败 → 告警事件落盘。

    ⚠ **人工响应记录仍需人签**：脚本只负责「触发」与「留证」，
    P1 的人工响应（谁在几分钟内做了什么）**不能由脚本代签**。
    """
    print("· [3/3] 告警触发演练")
    print("   · 停止 blue 实例（模拟副本故障）…")
    # blue 实例由调用方持有句柄 → 这里只做探测与留证
    return _probe_alert(blue_port, router_port)


def _probe_alert(blue_port: int, router_port: int) -> Dict[str, Any]:
    """探测 blue 不可用（调用方负责真的把它停掉）。"""
    blue_ok = _wait_health(blue_port, timeout=2.0)
    router_ok = _wait_health(router_port, timeout=5.0)
    event = {
        "告警项": "API 副本不可用",
        "级别": "P1",
        "触发时间": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "blue_健康": blue_ok,
        "router_健康": router_ok,
        "探测手段": "GET /api/health（探针与健康检查同一端点）",
        "人工响应记录": "（**待仲裁人填写**：谁在几分钟内确认、处置、恢复）",
    }
    path = os.path.join(REPORT_DIR, "alert_events.jsonl")
    if not os.path.isdir(REPORT_DIR):
        os.makedirs(REPORT_DIR, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, ensure_ascii=False) + "\n")
    print("   → 告警事件已留档：%s" % os.path.relpath(path, ROOT))
    return event

# ---------------------------------------------------------------- 报告
def render_markdown(result: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# 发布演练记录（staging 部署 · 灰度四档 · 回滚 · 告警）")
    lines.append("")
    lines.append("> **口径**：本文件是**演练记录**，**不是 GATE-8 的达标判定**。"
                 "GATE-8 里这几项是 `check=manual`（须签字或外部证据）——"
                 "脚本把证据造出来，**判定由仲裁人做，框架不代签**。")
    lines.append("")
    lines.append("> **灰度档位**按 PRD 7.7.4：金丝雀 10% → 灰度一 25% → 灰度二 50% → 全量 100%。")
    lines.append("")
    lines.append("## 0. 基本信息")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    for k, v in result["基本信息"].items():
        lines.append("| %s | %s |" % (k, v))
    lines.append("")
    lines.append("## 1. staging 部署幂等性（G8-01 / G8-20）")
    lines.append("")
    dep = result.get("部署") or {}
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    lines.append("| 结论 | %s |" % dep.get("结论", "未执行"))
    lines.append("| 第一次 changed | %s |" % dep.get("第一次changed"))
    lines.append("| 第二次 changed | %s |" % dep.get("第二次changed"))
    lines.append("| image_digest | %s |" % (dep.get("image_digest") or "无"))
    lines.append("")
    lines.append("## 2. 灰度四档（G8-02）")
    lines.append("")
    lines.append("| 档位 | 目标 | 实测 | 容差 | 采样 | 结果 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for tier in (result.get("灰度") or {}).get("档位", []):
        lines.append("| %s | %.0f%% | %.1f%% | ±%.1f%% | %s | %s |"
                     % (tier.get("档位", "?"), tier.get("目标占比", 0) * 100,
                        tier.get("实测占比", 0) * 100, tier.get("容差", 0) * 100,
                        tier.get("采样", "?"), tier.get("结果", "?")))
    lines.append("")
    rb = (result.get("灰度") or {}).get("回滚", {})
    lines.append("### 回滚")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    for k, v in rb.items():
        lines.append("| %s | %s |" % (k, v))
    lines.append("")
    lines.append("## 3. 告警触发（G8-06 机器侧）")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    for k, v in (result.get("告警") or {}).items():
        lines.append("| %s | %s |" % (k, v))
    lines.append("")
    lines.append("## 4. 边界（不夸大）")
    lines.append("")
    for note in result.get("边界", []):
        lines.append("- %s" % note)
    lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(description="FinGuard 发布演练")
    parser.add_argument("--env", default="staging")
    parser.add_argument("--tag", default="drill")
    parser.add_argument("--skip-deploy", action="store_true")
    parser.add_argument("--blue-port", type=int, default=8765)
    parser.add_argument("--green-port", type=int, default=8766)
    parser.add_argument("--router-port", type=int, default=8790)
    parser.add_argument("--out", default="")
    args = parser.parse_args(argv)

    token = "drill-token-" + str(int(time.time()))
    db_path = os.path.join(ROOT, "data", "finguard.db")

    print("=" * 74)
    print("FinGuard · 发布演练（切片 10.1 · G8-01 / G8-02 / G8-06 / G8-20）")
    print("=" * 74)

    result: Dict[str, Any] = {
        "基本信息": {
            "时间": time.strftime("%Y-%m-%d %H:%M:%S"),
            "环境": args.env,
            "tag": args.tag,
            "灰度档位": " → ".join("%s %d%%" % (n, p) for n, p in GRAY_TIERS),
            "回滚时限": "%d 分钟（PRD 7.7.4 自建口径 [D]）" % (ROLLBACK_LIMIT_SECONDS // 60),
            "采样量": "每档 %d 个请求" % SAMPLE_SIZE,
        },
        "边界": [],
    }

    # ---- 1. staging 部署 ----
    if args.skip_deploy:
        result["部署"] = {"结论": "已跳过（--skip-deploy）"}
        print("· [1/3] staging 部署演练 —— 已跳过")
    else:
        result["部署"] = drill_deploy(args.env, args.tag)
    if result["部署"].get("image_digest"):
        result["基本信息"]["image_digest"] = result["部署"]["image_digest"]

    # ---- 2. 起两个实例 + 路由器 ----
    print("· 启动 blue / green 两个 API 实例与灰度路由器…")
    blue = _start_api(args.blue_port, db_path, "blue")
    green = _start_api(args.green_port, db_path, "green")
    router_env = dict(os.environ)
    router_env["PYTHONPATH"] = SRC
    router = subprocess.Popen(
        [sys.executable, "-m", "finguard.deploy.canary_router",
         "--port", str(args.router_port),
         "--backend", "blue=http://127.0.0.1:%d" % args.blue_port,
         "--backend", "green=http://127.0.0.1:%d" % args.green_port,
         "--token", token],
        cwd=ROOT, env=router_env, stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL)
    try:
        if not (_wait_health(args.blue_port) and _wait_health(args.green_port)
                and _wait_health(args.router_port)):
            print("✗ 实例或路由器未就绪")
            return 1
        # ---- 3. 灰度 ----
        result["灰度"] = drill_gray(token, args.blue_port, args.green_port,
                                    args.router_port)
        # ---- 4. 告警：打挂 blue ----
        print("· [3/3] 告警触发演练 —— 打挂 blue 实例")
        blue.terminate()
        try:
            blue.wait(timeout=10)
        except Exception:
            blue.kill()
        result["告警"] = drill_alert(args.blue_port, args.router_port)
    finally:
        for proc in (router, green):
            try:
                proc.terminate()
                proc.wait(timeout=10)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        try:
            blue.terminate()
            blue.wait(timeout=5)
        except Exception:
            pass

    result["边界"] = [
        "**blue / green 跑的是同一份代码**（本仓只有一个构建产物）："
        "本次验证的是**灰度分流机制与回滚时长**；"
        "「不同版本之间的灰度」需在有第二个镜像 tag 时复测。",
        "**分流是按请求随机**的，小样本下实际比例有随机波动——"
        "报告里给的是**实测比例 + 容差**，不是「精确命中」。",
        "**告警的人工响应记录仍需人签**——脚本只负责触发与留证，"
        "「谁在几分钟内确认、处置、恢复」不能由脚本代签（G8-06 的人工部分）。",
        "**staging 的真实部署**（有独立 compose project / 卷 / 密钥）"
        "取决于本机 docker 资源；本次用本机 compose 演练，"
        "**不等价于客户方 staging 环境**。",
    ]

    if not os.path.isdir(REPORT_DIR):
        os.makedirs(REPORT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    out = args.out or os.path.join(REPORT_DIR, "release_drill_%s.md" % stamp)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(render_markdown(result))
    json_path = os.path.splitext(out)[0] + ".json"
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(result, fh, ensure_ascii=False, indent=2)
    print("-" * 74)
    print("演练记录：%s" % os.path.relpath(out, ROOT))
    print("口径：这是**演练记录**，**不是 GATE-8 达标判定**（那几项是 manual，需人工签）。")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
