# -*- coding: utf-8 -*-
"""灰度流量路由（PRD 7.7.4 · 切片 10.1）。

**为什么它是产品代码而不是演练脚本**：PRD 7.7.4 把「金丝雀 10% → 灰度一 25%
→ 灰度二 50% → 全量 100%」写成发布纪律，回滚必须在 15 分钟内完成。
**没有流量分配机制，这套纪律就只是文档**。所以这里给一个**真能按权重分流**
的最小路由器——标准库实现，零外部依赖。

**它做什么**

    客户端 → 路由器（按权重分流）→ blue 实例（当前版本）/ green 实例（候选版本）

    · 权重是**整数百分比**（如 ``{"blue": 90, "green": 10}``），随时可改；
    · 每次响应带 ``X-FinGuard-Backend`` 头——**分到哪一档是可观测的**，
      演练才能统计实际比例（不能靠猜）；
    · 回滚 = **把权重改回 100/0**（一次控制调用，秒级），
      不需要重建镜像、不需要停服；
    · 控制端点要带**管理令牌**（``X-Canary-Token``），否则谁都能改权重。

**边界（写清楚，不夸大）**

    · 路由器是**单进程**的：它自己是单点。真生产形态要放到 L7 网关或
      Service Mesh 里，这里做的是「灰度机制本身可验证、可回滚」；
    · 权重用**整数百分比**，分流是**按请求随机**（不是按连接），
      因此小样本下实际比例会有偏差——演练脚本用**容差**判定，
      并报告实测比例，不把随机波动说成「精确」；
    · 路由器**不重写请求体**、不改业务响应，只加一个后端标识头。

用法::

    python -m finguard.deploy.canary_router \\
        --port 8790 \\
        --backend blue=http://127.0.0.1:8765 \\
        --backend green=http://127.0.0.1:8766 \\
        --token "$FINGUARD_CANARY_TOKEN"
"""
from __future__ import annotations

import argparse
import hmac
import http.client
import json
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Sequence, Tuple

__all__ = ["CanaryRouter", "make_server", "main"]

#: 控制端点路径
CONTROL_PATHS = ("/_canary/weights", "/_canary/stats")


class CanaryRouter:
    """按权重分流的路由器核心（与 HTTP 层解耦，便于单测）。"""

    def __init__(self, backends: Sequence[str], weights: Optional[Dict[str, int]] = None,
                 *, admin_token: str = "", sticky: bool = False) -> None:
        """``backends`` 是 ``name=url`` 列表（见 ``_split_backend``）。"""
        if not backends:
            raise ValueError("至少要给一个后端")
        self.specs: List[str] = list(backends)
        self.backends: List[str] = [_split_backend(spec)[0] for spec in self.specs]
        self.admin_token = admin_token
        self.sticky = sticky
        self._lock = threading.Lock()
        self._counters: Dict[str, int] = {name: 0 for name in self.backends}
        self._total = 0
        self._sticky_map: Dict[str, str] = {}
        init = {name: 0 for name in self.backends}
        if weights:
            for name, value in weights.items():
                if name in init:
                    init[name] = int(value)
        if sum(init.values()) <= 0:
            init[self.backends[0]] = 100
        self._weights: Dict[str, int] = init

    # ---------------- 权重 ----------------
    def weights(self) -> Dict[str, int]:
        with self._lock:
            return dict(self._weights)

    def set_weights(self, weights: Dict[str, int]) -> Dict[str, int]:
        """设置权重（整数百分比，和应为 100）。"""
        cleaned: Dict[str, int] = {name: 0 for name in self.backends}
        for name, value in (weights or {}).items():
            if name not in cleaned:
                raise ValueError("未知后端：%s" % name)
            cleaned[name] = max(0, min(100, int(value)))
        total = sum(cleaned.values())
        if total != 100:
            raise ValueError("权重之和必须为 100，当前为 %d" % total)
        with self._lock:
            self._weights = cleaned
            self._sticky_map.clear()
        return cleaned

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            total = self._total
            return {
                "总请求": total,
                "按后端": {
                    name: {
                        "次数": self._counters.get(name, 0),
                        "实测占比": round(self._counters.get(name, 0) / total, 4)
                        if total else 0.0,
                    } for name in self.backends
                },
                "权重": dict(self._weights),
            }

    def reset_stats(self) -> None:
        with self._lock:
            for name in self._counters:
                self._counters[name] = 0
            self._total = 0
            self._sticky_map.clear()

    # ---------------- 分流 ----------------
    def pick(self, client_key: str = "") -> str:
        """按权重挑一个后端。"""
        import random
        with self._lock:
            weights = dict(self._weights)
            if self.sticky and client_key:
                chosen = self._sticky_map.get(client_key)
                if chosen and weights.get(chosen, 0) > 0:
                    self._counters[chosen] = self._counters.get(chosen, 0) + 1
                    self._total += 1
                    return chosen
            total = sum(weights.values())
            if total <= 0:
                chosen = self.backends[0]
            else:
                target = random.randint(1, total)
                running = 0
                chosen = self.backends[-1]
                for name in self.backends:
                    running += weights.get(name, 0)
                    if target <= running:
                        chosen = name
                        break
            if self.sticky and client_key:
                self._sticky_map[client_key] = chosen
            self._counters[chosen] = self._counters.get(chosen, 0) + 1
            self._total += 1
            return chosen


def _split_backend(spec: str) -> Tuple[str, str]:
    """``name=http://host:port`` → (name, url)。"""
    if "=" not in spec:
        raise ValueError("后端写法应为 name=http://host:port：%r" % spec)
    name, _, url = spec.partition("=")
    name = name.strip()
    url = url.strip().rstrip("/")
    if not name or not url:
        raise ValueError("后端写法应为 name=http://host:port：%r" % spec)
    return name, url


def make_server(router: CanaryRouter, host: str = "127.0.0.1", port: int = 8790):
    """把路由器挂到一个 HTTP 服务上（标准库）。"""
    urls: Dict[str, str] = {}
    for spec in router.specs:
        name, url = _split_backend(spec)
        urls[name] = url
    parsed = {name: urllib.parse.urlparse(url) for name, url in urls.items()}
    local = threading.local()

    def _conn(name: str):
        key = "conn_" + name
        conn = getattr(local, key, None)
        target = parsed[name]
        if conn is None:
            conn = http.client.HTTPConnection(
                target.hostname or "127.0.0.1", target.port or 80, timeout=30)
            setattr(local, key, conn)
        return conn

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _json(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _authorized(self) -> bool:
            if not router.admin_token:
                return False
            # 评审 10.1 加固：管理令牌走常量时间比较（`==` 有时序旁路；
            # 身份层的令牌/口令比对均已用 compare_digest，这里不能例外）
            return hmac.compare_digest(
                self.headers.get("X-Canary-Token", ""), router.admin_token)

        def do_GET(self) -> None:      # noqa: N802
            if self.path.split("?")[0] == "/_canary/stats":
                self._json(200, router.stats())
                return
            self._proxy("GET")

        def do_POST(self) -> None:     # noqa: N802
            path = self.path.split("?")[0]
            if path == "/_canary/weights":
                if not self._authorized():
                    self._json(403, {"error": "管理令牌不正确"})
                    return
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                try:
                    payload = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    self._json(400, {"error": "请求体不是合法 JSON"})
                    return
                try:
                    weights = router.set_weights(payload.get("weights") or payload)
                except ValueError as exc:
                    self._json(400, {"error": str(exc)})
                    return
                router.reset_stats()
                self._json(200, {"权重": weights})
                return
            if path == "/_canary/reset":
                if not self._authorized():
                    self._json(403, {"error": "管理令牌不正确"})
                    return
                router.reset_stats()
                self._json(200, {"ok": True})
                return
            self._proxy("POST")

        def _proxy(self, method: str) -> None:
            client_key = self.headers.get("X-Canary-Client", "") or \
                self.client_address[0]
            name = router.pick(client_key)
            length = int(self.headers.get("Content-Length", "0") or 0)
            body = self.rfile.read(length) if length else None
            target = parsed[name]
            path = self.path
            if target.path and target.path != "/":
                path = target.path.rstrip("/") + path
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in ("host", "content-length", "x-canary-client")}
            for attempt in (0, 1):
                try:
                    conn = _conn(name)
                    conn.request(method, path, body=body, headers=headers)
                    resp = conn.getresponse()
                    data = resp.read()
                    self.send_response(resp.status)
                    for key, value in resp.getheaders():
                        if key.lower() in ("transfer-encoding", "connection",
                                           "content-length", "x-canary-backend"):
                            continue
                        self.send_header(key, value)
                    self.send_header("Content-Length", str(len(data)))
                    self.send_header("X-FinGuard-Backend", name)
                    self.end_headers()
                    if method != "HEAD":
                        self.wfile.write(data)
                    return
                except Exception:
                    # 后端连接断了：换一条连接再试一次
                    conn = getattr(local, "conn_" + name, None)
                    if conn is not None:
                        try:
                            conn.close()
                        except Exception:
                            pass
                        setattr(local, "conn_" + name, None)
                    if attempt == 1:
                        self._json(502, {"error": "后端不可用：%s" % name})
                        return

        def log_message(self, fmt: str, *args: Any) -> None:
            pass      # 演练期间不刷屏

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    server.request_queue_size = 128
    return server


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="FinGuard 灰度流量路由")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--backend", action="append", required=True,
                        help="name=http://host:port（可重复）")
    parser.add_argument("--weights", default="",
                        help="初始权重，如 blue=90,green=10")
    parser.add_argument("--token", default=os.environ.get("FINGUARD_CANARY_TOKEN", ""),
                        help="控制端点管理令牌（也读 FINGUARD_CANARY_TOKEN）")
    args = parser.parse_args(argv)

    weights = {}
    if args.weights:
        for item in args.weights.split(","):
            name, _, value = item.partition("=")
            weights[name.strip()] = int(value or 0)
    router = CanaryRouter(args.backend, weights, admin_token=args.token)
    server = make_server(router, args.host, args.port)
    sys.stderr.write("canary-router 启动：%s:%d 后端=%s 权重=%s\n"
                     % (args.host, args.port, args.backend, router.weights()))
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
