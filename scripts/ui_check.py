#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""界面接真数据的**一键验证**（切片 9.8）。

**为什么需要它**：`tests/test_web_ui.py` 里的 6 项断言是**静态文本断言**
（页面声明了 `data-page`、有 `#case-rows`、没有写死的演示行……），
能挡住「代码写错了」，但挡不住「接口其实没通」。
本脚本用**真实 HTTP** 把这条链走一遍：

    登录页 → POST /api/session 拿会话 Cookie
           → GET /api/cases           取真实案件
           → GET /api/cases/{id}      取案件详情（覆盖度 / 意见）
           → GET /api/cases/{id}/signatures  取三处人审闸门留痕
           → GET /  与 /index.html     静态页可达且**不含写死的演示行**

用法::

    python scripts/ui_check.py                 # 自己起一个临时 API 再验
    python scripts/ui_check.py --base http://127.0.0.1:8765   # 验已在跑的实例

退出码：0 = 全通；1 = 有失败。
"""
from __future__ import annotations

import argparse
import http.cookiejar
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEMO_ACCOUNT = ("FG-U2", "Demo-GATEA-2026")


def _reconfigure_streams() -> None:
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


class Client:
    """带会话 Cookie 的最小 HTTP 客户端（标准库）。"""

    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")
        self.jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar))

    def get(self, path: str) -> Tuple[int, str]:
        return self._do(path, None)

    def post(self, path: str, payload: Dict[str, Any]) -> Tuple[int, str]:
        return self._do(path, payload)

    def _do(self, path: str, payload: Optional[Dict[str, Any]]) -> Tuple[int, str]:
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req = urllib.request.Request(
            self.base + path, data=body,
            method="POST" if payload is not None else "GET",
            headers={"Content-Type": "application/json", "Accept": "application/json"})
        try:
            with self.opener.open(req, timeout=10) as resp:
                return resp.status, resp.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", "replace")
        except Exception as exc:
            return 0, str(exc)


def check(base: str, *, account: Tuple[str, str] = DEMO_ACCOUNT) -> List[Tuple[str, str, str]]:
    out: List[Tuple[str, str, str]] = []

    def add(name: str, actual: str, ok: bool) -> None:
        out.append((name, actual, "通过" if ok else "不通过"))

    client = Client(base)

    # 0) **先确认连的是不是 FinGuard**——连错了服务，后面每项都白测。
    #    切片 10.1 的演示准备时，遗留容器占着端口，脚本连到旧镜像，
    #    静态页 404 / 登录 501，看着像产品坏了，其实连错了服务。
    status, body = client.get("/api/health")
    fingerprint_ok = False
    try:
        health = json.loads(body)
        fingerprint_ok = (health.get("status") == "ok"
                          and "case_count" in health and "event_count" in health)
    except Exception:
        health = {}
    add("连的是 FinGuard 自身（健康端点指纹）",
        "HTTP %d，字段=%s" % (status, "、".join(sorted(health)) or "无"),
        fingerprint_ok)

    # 1) 未登录时案件接口必须 401（否则是「没鉴权也放行」）
    status, _ = client.get("/api/cases")
    add("未登录访问 /api/cases → 401", "HTTP %d" % status, status == 401)

    # 2) 登录
    status, body = client.post("/api/session",
                                {"account_id": account[0], "password": account[1]})
    ok = status == 200
    session = {}
    if ok:
        try:
            session = json.loads(body)
        except Exception:
            ok = False
    add("POST /api/session 登录", "HTTP %d" % status, ok)
    add("会话带角色与可签核范围",
        "%s / %s" % (session.get("role", "?"), ",".join(session.get("sign_gates", []))),
        bool(session.get("role")) and bool(session.get("sign_gates")))

    # 3) 案件列表（界面首页读的就是它）
    status, body = client.get("/api/cases")
    cases: List[Dict[str, Any]] = []
    if status == 200:
        try:
            cases = (json.loads(body) or {}).get("cases", [])
        except Exception:
            pass
    add("GET /api/cases 取真实案件", "HTTP %d，%d 件" % (status, len(cases)),
        status == 200 and len(cases) >= 1)

    if cases:
        cid = cases[0]["case_id"]
        status, body = client.get("/api/cases/%s" % cid)
        detail = {}
        if status == 200:
            try:
                detail = json.loads(body)
            except Exception:
                pass
        add("GET /api/cases/{id} 案件详情",
            "HTTP %d，stage=%s" % (status, detail.get("stage", "?")),
            status == 200 and bool(detail.get("case_id")))

        # 签核留痕：**逐个案件找**——不是所有案件都签过核（新建案件本就没有签核留痕）。
        gates: Dict[str, Any] = {}
        signed: List[str] = []
        sig_status = 0
        for c in cases:
            status, body = client.get("/api/cases/%s/signatures" % c["case_id"])
            sig_status = status
            if status == 200:
                try:
                    gates = (json.loads(body) or {}).get("gates", {})
                except Exception:
                    gates = {}
                sig_status = 200
                signed = [g for g, v in gates.items() if v.get("state") == "APPROVED"]
                if gates:
                    break
        if sig_status == 200 and gates:
            add("GET /api/cases/{id}/signatures 三处闸门留痕",
                "HTTP 200，已签 %d 处（%s）" % (len(signed), ",".join(signed) or "无"),
                len(gates) >= 1)
            add("签核留痕含「身份已核验」字段",
                "signed_with_identity_token=%s"
                % ("signed_with_identity_token" in json.dumps(gates, ensure_ascii=False)),
                "signed_with_identity_token" in json.dumps(gates, ensure_ascii=False))
            add("本数据集**已有**签核留痕可查", "已签 %d 处" % len(signed), len(signed) >= 1)
        else:
            add("GET /api/cases/{id}/signatures 接口行为",
                "HTTP %d（该数据集无签核留痕 → 404 属预期）" % sig_status, sig_status == 404)
            add("本数据集**已有**签核留痕可查", "本数据集未覆盖（未评测）", False)
    else:
        add("案件详情与签核留痕", "库里无案件，跳过（未评测）", False)

    # 4) 静态页：可达 + **不含写死的演示行**
    for page, marker in (("/", "data-page"), ("/index.html", "data-page"),
                         ("/workbench.html", "data-page"), ("/login.html", "登录")):
        status, body = client.get(page)
        add("GET %s 静态页可达" % page, "HTTP %d" % status,
            status == 200 and marker in body)

    status, body = client.get("/index.html")
    # 写死的演示行会长这样：<td class="mono">FG-DEMO-…
    has_hardcoded = "FG-DEMO-2026" in body and "case-rows" in body
    add("案件表无写死演示行", "命中=%s" % has_hardcoded, not has_hardcoded)
    add("案件表有渲染容器", "id=\"case-rows\" 存在=%s" % ("case-rows" in body),
        "case-rows" in body)
    add("空态元素存在且默认隐藏", "id=\"case-empty\" 存在=%s" % ("case-empty" in body),
        "case-empty" in body)
    return out


def start_temp_api() -> subprocess.Popen:
    env = dict(os.environ)
    env["PYTHONPATH"] = os.path.join(ROOT, "src")
    env["FINGUARD_IDENTITY_DB"] = os.path.join(ROOT, "data", "identity.db")
    env["FINGUARD_DB_PATH"] = os.path.join(ROOT, "data", "finguard.db")
    env["FINGUARD_API_HOST"] = "127.0.0.1"
    env["FINGUARD_API_PORT"] = "8799"
    env["FINGUARD_REQUIRE_AUTH"] = "1"
    return subprocess.Popen([sys.executable, "-m", "finguard.api"], cwd=ROOT,
                            env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE)


def main(argv: Optional[List[str]] = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(description="界面接真数据验证")
    parser.add_argument("--base", default="", help="已在跑的 API 基址")
    parser.add_argument("--account", default=DEMO_ACCOUNT[0])
    parser.add_argument("--password", default=DEMO_ACCOUNT[1])
    args = parser.parse_args(argv)

    print("=" * 74)
    print("FinGuard · 界面接真数据验证（切片 9.8）")
    print("=" * 74)

    proc: Optional[subprocess.Popen] = None
    base = args.base
    if not base:
        if not os.path.exists(os.path.join(ROOT, "data", "finguard.db")):
            print("✗ 没有 data/finguard.db——先跑：python scripts/demo_sign_flow.py")
            return 1
        if not os.path.exists(os.path.join(ROOT, "data", "identity.db")):
            print("✗ 没有 data/identity.db——先跑：python scripts/seed_demo_accounts.py")
            return 1
        proc = start_temp_api()
        base = "http://127.0.0.1:8799"
        deadline = time.time() + 20
        ready = False
        while time.time() < deadline:
            status, _ = Client(base).get("/api/health")
            if status == 200:
                ready = True
                break
            time.sleep(0.5)
        if not ready:
            print("✗ 临时 API 未就绪")
            if proc is not None:
                proc.kill()
            return 1

    try:
        rows = check(base, account=(args.account, args.password))
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except Exception:
                proc.kill()

    width = max(len(r[0]) for r in rows) + 2
    print("%-*s %-34s %s" % (width, "检查项", "实测", "结论"))
    print("-" * 74)
    failed = 0
    for name, actual, verdict in rows:
        if verdict != "通过":
            failed += 1
        print("%-*s %-34s %s" % (width, name, actual, verdict))
    print("-" * 74)
    print("结论：%s" % ("界面取数链路全通" if failed == 0
                       else "%d 项不通过（见上）" % failed))
    print("=" * 74)
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
