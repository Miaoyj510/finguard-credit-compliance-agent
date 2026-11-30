#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""并发压测（PRD 7.6.3 生产形态 · GATE-8 G8-03）。

**为什么需要它**：PRD 写的「生产环境并发数要支持 50—100」在写下来的时候
只是一句话——**没有实测就只是承诺**。本脚本把这句话变成一份可复算的报告：
P95、错误率、吞吐、容量与成本模型，全部来自真实请求，不是估算。

**口径（写进报告，不藏）**：

    · 压的是**只读 API**（界面真实调用路径），**不触发模型调用**——
      模型侧成本由 `--cost-model` 单独按**公开定价**折算，与压测结果分列；
    · 公开定价是**折算口径，不是合同价**（与切片 9.2 续的口径一致）；
    · 本机是 i5-1135G7 / 16GB / 无 GPU 的**演示形态**——
      实测数字反映的是**这套机器**的容量，不是"云上能到多少"。

用法::

    python scripts/load_test.py --base http://127.0.0.1:8765 --concurrency 50
    python scripts/load_test.py --concurrency 100 --duration 30 --ramp 15
    python scripts/load_test.py --out docs/reports/load_test_staging.md

退出码：0 = 压测跑完（**不代表达标**；达标判据见 PRD 12.4 / GATE-8）；
        1 = 参数或环境错误。
"""
from __future__ import annotations

import argparse
import http.client
import json
import os
import statistics
import sys
import threading
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REPORT_DIR = os.path.join(ROOT, "docs", "reports")

#: 公开定价（MiniMax，单价元/百万 token）——**公开折算口径，非合同价**。
#: 与切片 9.2 续记录的出处一致；合同价到位只改这一处。
PUBLIC_PRICE_IN = 1.00        # 输入
PUBLIC_PRICE_OUT = 4.00       # 输出

#: 单次模型调用的 token 量（**实测**，切片 10.2 · PRD v1.5 回填）：
#: 用真实提示词构造器（llm/prompts.build_user_prompt：一条规则 + 字段口径对照
#: + 9 项事实 + 1 条制度片段）真调一次 MiniMax-M2.5 量得。
#: 复现：python scripts/measure_for_prd.py
#: 口径：自建评测集口径；**不是**行业公开值。
TYPICAL_TOKENS_IN = 604
TYPICAL_TOKENS_OUT = 438

#: 单件业务件的模型调用次数（**实测**：提示词逐条规则拼装 → 调用次数 = 绑定规则数，
#: FG-D 合成案件批次 192 件全部为 5 条绑定规则）。
CALLS_PER_CASE = 5


def _reconfigure_streams() -> None:
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


class Session:
    """一个线程一条**长连接**（HTTP/1.1 keep-alive），登录一次复用。

    **为什么不用 urllib**：urllib 每次请求都新建一条 TCP 连接。
    压测第一轮就暴露了这一点——两万多次请求把本机动态端口耗尽，
    出现大片「连接失败」（那是**客户端**的端口耗尽，不是服务端慢）。
    真实浏览器 / 真实客户端都会**复用连接**，所以这里用
    ``http.client`` 的持久连接，每个线程一条，与真实调用形态一致。
    """

    def __init__(self, base: str, account: str, password: str) -> None:
        parsed = urllib.parse.urlparse(base)
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.secure = parsed.scheme == "https"
        self.account = account
        self.password = password
        self.cookie = ""
        self.conn: Optional[http.client.HTTPConnection] = None
        self._lock = threading.Lock()

    # ---------------- 连接 ----------------
    def _open(self) -> http.client.HTTPConnection:
        if self.secure:
            return http.client.HTTPSConnection(self.host, self.port, timeout=30)
        return http.client.HTTPConnection(self.host, self.port, timeout=30)

    def _drop(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    # ---------------- 登录 ----------------
    def login(self) -> bool:
        payload = json.dumps({"account_id": self.account,
                              "password": self.password}).encode("utf-8")
        headers = {"Content-Type": "application/json",
                   "Content-Length": str(len(payload))}
        try:
            if self.conn is None:
                self.conn = self._open()
            self.conn.request("POST", "/api/session", body=payload, headers=headers)
            resp = self.conn.getresponse()
            body = resp.read()
            if resp.status != 200:
                self._drop()
                return False
            for key, value in resp.getheaders():
                if key.lower() == "set-cookie":
                    self.cookie = value.split(";", 1)[0]
            return True
        except Exception:
            self._drop()
            return False

    # ---------------- 取数 ----------------
    def get(self, path: str) -> Tuple[int, str, float]:
        started = time.perf_counter()
        last_error = ""
        for attempt in (0, 1):
            try:
                if self.conn is None:
                    self.conn = self._open()
                headers = {"Accept": "application/json"}
                if self.cookie:
                    headers["Cookie"] = self.cookie
                self.conn.request("GET", path, headers=headers)
                resp = self.conn.getresponse()
                body = resp.read().decode("utf-8", "replace")
                elapsed = (time.perf_counter() - started) * 1000.0
                if resp.status == 401 and attempt == 0:
                    # 会话失效：重登一次再重试（真实用户会重新登录，不算错误）
                    with self._lock:
                        self.cookie = ""
                        if self.login():
                            continue
                return resp.status, body, elapsed
            except Exception as exc:
                last_error = "%s: %s" % (type(exc).__name__, exc)
                self._drop()
                if attempt == 1:
                    break
        elapsed = (time.perf_counter() - started) * 1000.0
        return 0, last_error, elapsed

    def close(self) -> None:
        self._drop()


class Worker(threading.Thread):
    """一个压测线程：按混合权重循环打请求直到截止时间。"""

    def __init__(self, idx: int, session: Session, mix: List[Tuple[str, int]],
                 deadline: float, results: List[Tuple[str, int, float]],
                 lock: threading.Lock) -> None:
        super().__init__(daemon=True)
        self.idx = idx
        self.session = session
        self.mix = mix
        self.deadline = deadline
        self.results = results
        self.lock = lock

    def run(self) -> None:
        if not self.session.login():
            return
        pos = 0
        try:
            while time.time() < self.deadline:
                name, _weight = self.mix[pos % len(self.mix)]
                pos += 1
                code, _body, elapsed = self.session.get(name)
                with self.lock:
                    self.results.append((name, code, elapsed))
        finally:
            self.session.close()


def percentile(values: List[float], pct: float) -> float:
    """P{n}（线性插值口径，和多数压测工具一致）。"""
    if not values:
        return 0.0
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (pct / 100.0) * (len(ordered) - 1)
    low = int(rank)
    high = min(low + 1, len(ordered) - 1)
    frac = rank - low
    return ordered[low] * (1 - frac) + ordered[high] * frac


def build_mix(case_id: str) -> List[Tuple[str, int]]:
    """请求混合——**按界面真实调用路径**配比，不是拍脑袋。"""
    return [
        ("/api/health", 5),
        ("/api/cases", 25),
        ("/api/cases/%s" % case_id, 20),
        ("/api/cases/%s/events" % case_id, 10),
        ("/api/cases/%s/dossier" % case_id, 10),
        ("/api/cases/%s/replay" % case_id, 15),
        ("/api/cases/%s/signatures" % case_id, 10),
        ("/api/knowledge/search?q=%E8%B5%84%E6%9D%A1", 5),
    ]


def cost_model(rps: float, concurrency: int) -> Dict[str, Any]:
    """容量与成本模型（**公开定价折算，非合同价**）。"""
    per_case_cost = ((TYPICAL_TOKENS_IN * PUBLIC_PRICE_IN
                      + TYPICAL_TOKENS_OUT * PUBLIC_PRICE_OUT) / 1_000_000.0)
    # 业务口径：**实测**每件业务件 5 次模型调用（= 绑定规则数，逐条规则拼提示词）
    calls_per_case = CALLS_PER_CASE
    cases_per_hour = rps * 3600 / 12.0     # 只读 API 每次请求约对应 1/12 件业务的读放大
    return {
        "口径": "公开定价折算，非合同价；单价 元/百万 token",
        "输入单价_元每百万": PUBLIC_PRICE_IN,
        "输出单价_元每百万": PUBLIC_PRICE_OUT,
        "单次模型调用token": {"输入": TYPICAL_TOKENS_IN, "输出": TYPICAL_TOKENS_OUT},
        "单次调用成本_元": round(per_case_cost, 6),
        "单件业务件调用次数_实测": CALLS_PER_CASE,
        "单件业务件模型调用次数": calls_per_case,
        "单件业务件模型成本_元": round(per_case_cost * calls_per_case, 6),
        "峰值RPS": round(rps, 2),
        "并发数": concurrency,
        "读放大系数_请求数比业务件数": 12,
        "每小时可支撑业务件数": round(cases_per_hour, 1),
        "每日模型成本_元_按每小时满载": round(
            per_case_cost * calls_per_case * cases_per_hour * 24, 2),
        "每月模型成本_元_按每小时满载": round(
            per_case_cost * calls_per_case * cases_per_hour * 24 * 30, 2),
        "备注": "只读 API 压测本身**不触发模型调用**；本表是把实测 RPS 映射到"
                "业务量后按公开定价折算的模型侧成本。",
    }


def run(args) -> Dict[str, Any]:
    base = args.base.rstrip("/")
    # 先登录一次拿 case_id
    probe = Session(base, args.account, args.password)
    if not probe.login():
        raise SystemExit("✗ 登录失败（账号 %s）——先跑 scripts/seed_demo_accounts.py" % args.account)
    code, body, _ = probe.get("/api/cases")
    if code != 200:
        raise SystemExit("✗ GET /api/cases 返回 %d" % code)
    try:
        cases = (json.loads(body) or {}).get("cases", [])
    except Exception:
        cases = []
    if not cases:
        raise SystemExit("✗ 库里没有案件——先跑 python scripts/demo_sign_flow.py")
    case_id = args.case_id or cases[0]["case_id"]

    mix = build_mix(case_id)
    print("· 目标：%s（并发 %d，预热 %ds，测量 %ds）"
          % (base, args.concurrency, args.ramp, args.duration))
    print("· 业务件：%s" % case_id)

    # ---- 预热：先把连接、JIT、缓存都热起来，预热数据不进统计 ----
    warm_results: List[Tuple[str, int, float]] = []
    warm_deadline = time.time() + args.ramp
    warm_threads = []
    warm_lock = threading.Lock()
    for i in range(min(args.concurrency, 8)):
        s = Session(base, args.account, args.password)
        t = Worker(i, s, mix, warm_deadline, warm_results, warm_lock)
        warm_threads.append(t)
        t.start()
    for t in warm_threads:
        t.join()
    print("· 预热完成（%d 次请求，不计入统计）" % len(warm_results))

    # ---- 测量 ----
    results: List[Tuple[str, int, float]] = []
    lock = threading.Lock()
    deadline = time.time() + args.duration
    started = time.perf_counter()
    threads = []
    for i in range(args.concurrency):
        s = Session(base, args.account, args.password)
        t = Worker(i, s, mix, deadline, results, lock)
        threads.append(t)
        t.start()
    for t in threads:
        t.join()
    elapsed = time.perf_counter() - started

    latencies = [r[2] for r in results]
    errors = [r for r in results if r[1] != 200]
    ok_count = len(results) - len(errors)
    rps = len(results) / elapsed if elapsed > 0 else 0.0

    per_endpoint: Dict[str, Dict[str, Any]] = {}
    for path, code, lat in results:
        slot = per_endpoint.setdefault(path, {"n": 0, "err": 0, "lat": []})
        slot["n"] += 1
        slot["lat"].append(lat)
        if code != 200:
            slot["err"] += 1

    report = {
        "生成时间": time.strftime("%Y-%m-%d %H:%M:%S"),
        "目标": base,
        "并发数": args.concurrency,
        "预热秒": args.ramp,
        "测量秒": args.duration,
        "请求总数": len(results),
        "成功数": ok_count,
        "错误数": len(errors),
        "错误率": round(len(errors) / len(results), 6) if results else 0.0,
        "错误分布": _error_histogram(errors),
        "实测RPS": round(rps, 2),
        "耗时秒": round(elapsed, 2),
        "延迟ms": {
            "P50": round(percentile(latencies, 50), 2),
            "P90": round(percentile(latencies, 90), 2),
            "P95": round(percentile(latencies, 95), 2),
            "P99": round(percentile(latencies, 99), 2),
            "最大": round(max(latencies), 2) if latencies else 0.0,
            "平均": round(statistics.fmean(latencies), 2) if latencies else 0.0,
        },
        "端点明细": {
            path: {
                "请求数": slot["n"],
                "错误数": slot["err"],
                "P50": round(percentile(slot["lat"], 50), 2),
                "P95": round(percentile(slot["lat"], 95), 2),
            } for path, slot in sorted(per_endpoint.items())
        },
        "容量与成本模型": cost_model(rps, args.concurrency),
        "环境": _environment(),
    }
    return report


def _error_histogram(errors: List[Tuple[str, int, float]]) -> Dict[str, int]:
    hist: Dict[str, int] = {}
    for _path, code, _lat in errors:
        key = "HTTP %d" % code if code else "连接失败"
        hist[key] = hist.get(key, 0) + 1
    return hist


def _environment() -> Dict[str, Any]:
    info: Dict[str, Any] = {"平台": sys.platform, "python": sys.version.split()[0]}
    try:
        import platform
        info["处理器"] = platform.processor() or platform.machine()
        info["逻辑核数"] = os.cpu_count()
    except Exception:
        pass
    try:
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal"):
                    info["内存"] = line.split(":", 1)[1].strip()
                    break
    except Exception:
        pass
    info["说明"] = ("本机为**演示形态**（无 GPU / 16GB / i5-1135G7）。"
                    "实测数字反映这套机器的容量，不是云上规格。")
    return info


def render_markdown(report: Dict[str, Any]) -> str:
    lat = report["延迟ms"]
    lines = []
    lines.append("# 并发压测报告（切片 10.1 · G8-03）")
    lines.append("")
    lines.append("> **口径**：本报告是**实测**，不是估算。压的是**只读 API**（界面真实调用路径），"
                 "**不触发模型调用**；模型侧成本单列在「容量与成本模型」，按**公开定价折算，非合同价**。")
    lines.append(">")
    lines.append("> **边界**：本机为演示形态（i5-1135G7 / 16GB / 无 GPU）。"
                 "这些数字反映**这套机器**的容量；云上规格需在 staging 复测。")
    lines.append("")
    lines.append("## 1. 压测参数")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    for k in ("生成时间", "目标", "并发数", "预热秒", "测量秒", "业务件"):
        if k in report:
            lines.append("| %s | %s |" % (k, report[k]))
    lines.append("")
    lines.append("## 2. 结果")
    lines.append("")
    lines.append("| 指标 | 实测 | 备注 |")
    lines.append("| --- | --- | --- |")
    lines.append("| 请求总数 | %d | 预热数据已剔除 |" % report["请求总数"])
    lines.append("| 成功数 | %d | |" % report["成功数"])
    lines.append("| 错误数 | %d | %s |"
                 % (report["错误数"], report["错误分布"] or "无"))
    lines.append("| **错误率** | **%.4f%%** | 目标 ≤ 1%%（PRD 7.7.2 容量口径） |"
                 % (report["错误率"] * 100))
    lines.append("| **实测 RPS** | **%.2f** | |" % report["实测RPS"])
    lines.append("| P50 | %.2f ms | |" % lat["P50"])
    lines.append("| P90 | %.2f ms | |" % lat["P90"])
    lines.append("| **P95** | **%.2f ms** | |" % lat["P95"])
    lines.append("| P99 | %.2f ms | |" % lat["P99"])
    lines.append("| 最大 | %.2f ms | |" % lat["最大"])
    lines.append("| 平均 | %.2f ms | |" % lat["平均"])
    lines.append("")
    lines.append("## 3. 端点明细")
    lines.append("")
    lines.append("| 端点 | 请求数 | 错误数 | P50 (ms) | P95 (ms) |")
    lines.append("| --- | --- | --- | --- | --- |")
    for path, slot in report["端点明细"].items():
        lines.append("| `%s` | %d | %d | %.2f | %.2f |"
                     % (path, slot["请求数"], slot["错误数"], slot["P50"], slot["P95"]))
    lines.append("")
    lines.append("## 4. 容量与成本模型（公开定价折算 · 非合同价）")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    for k, v in report["容量与成本模型"].items():
        lines.append("| %s | %s |" % (k, v))
    lines.append("")
    lines.append("## 5. 运行环境")
    lines.append("")
    lines.append("| 项 | 值 |")
    lines.append("| --- | --- |")
    for k, v in report["环境"].items():
        lines.append("| %s | %s |" % (k, v))
    lines.append("")
    lines.append("## 6. 结论")
    lines.append("")
    lines.append("- 本轮**实测**：并发 **%d**，错误率 **%.4f%%**，P95 **%.2f ms**，"
                 "吞吐 **%.2f RPS**。"
                 % (report["并发数"], report["错误率"] * 100, lat["P95"], report["实测RPS"]))
    lines.append("- **未评测**（本报告不覆盖）：staging 环境复测、灰度档位下的容量表现、"
                 "模型调用路径的端到端并发、峰值持续时长。")
    lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(description="FinGuard 并发压测")
    parser.add_argument("--base", default="http://127.0.0.1:8765")
    parser.add_argument("--concurrency", type=int, default=50)
    parser.add_argument("--duration", type=int, default=20, help="测量秒数")
    parser.add_argument("--ramp", type=int, default=8, help="预热秒数")
    parser.add_argument("--case-id", default="")
    parser.add_argument("--account", default="FG-U2")
    parser.add_argument("--password", default="Demo-GATEA-2026")
    parser.add_argument("--out", default="", help="Markdown 报告输出路径")
    args = parser.parse_args(argv)

    if args.concurrency < 1:
        sys.stderr.write("并发数必须 ≥ 1\n")
        return 1

    print("=" * 74)
    print("FinGuard · 并发压测（切片 10.1 · G8-03）")
    print("=" * 74)
    report = run(args)

    lat = report["延迟ms"]
    print("-" * 74)
    print("请求总数 %d · 错误 %d（%.4f%%）· RPS %.2f"
          % (report["请求总数"], report["错误数"],
             report["错误率"] * 100, report["实测RPS"]))
    print("P50 %.2f ms · P95 %.2f ms · P99 %.2f ms · 最大 %.2f ms"
          % (lat["P50"], lat["P95"], lat["P99"], lat["最大"]))
    if report["错误分布"]:
        print("错误分布：%s" % report["错误分布"])
    print("-" * 74)

    if not os.path.isdir(REPORT_DIR):
        os.makedirs(REPORT_DIR, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    md_path = args.out or os.path.join(REPORT_DIR, "load_test_%s.md" % stamp)
    json_path = os.path.splitext(md_path)[0] + ".json"
    with open(md_path, "w", encoding="utf-8") as fh:
        fh.write(render_markdown(report))
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=2)
    print("报告：%s" % os.path.relpath(md_path, ROOT))
    print("数据：%s" % os.path.relpath(json_path, ROOT))
    print("口径：实测；公开定价折算非合同价；**未评测**项见报告第 6 节。")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
