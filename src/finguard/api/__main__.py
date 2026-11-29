# -*- coding: utf-8 -*-
"""只读 API 的可运行入口（``python -m finguard.api``）。

**容器与本地同一份入口**——部署形态与开发形态不写两套启动逻辑
（PRD 7.7.1「一份定义，三处部署」）。

配置一律从**环境变量**读，密钥不落盘、不进镜像、不进日志：

    FINGUARD_API_HOST   监听地址（容器内 0.0.0.0，本地 127.0.0.1）
    FINGUARD_API_PORT   监听端口（默认 8765）
    FINGUARD_DB_PATH    SQLite 落库路径（容器内 /app/data/finguard.db）

停机：收到 SIGTERM / SIGINT → 优雅停机（先停收新请求，再退出进程），
不给 Docker 的 10 秒 stop 超时留「正在写库被强杀」的窗口。
"""
from __future__ import annotations

import os
import signal
import sys
import threading
from typing import Any, Dict, Optional

from ..storage.persistence import Repository
from .server import ApiApp, make_server

__all__ = ["main", "build_app"]


def build_app(db_path: str) -> ApiApp:
    """按落库路径构造应用（目录不存在则创建）。"""
    directory = os.path.dirname(os.path.abspath(db_path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    return ApiApp(Repository(db_path))


def main(argv: Optional[Any] = None) -> int:
    host = os.environ.get("FINGUARD_API_HOST", "127.0.0.1")
    port = int(os.environ.get("FINGUARD_API_PORT", "8765"))
    db_path = os.environ.get("FINGUARD_DB_PATH", "data/finguard.db")
    env_name = os.environ.get("FINGUARD_ENV", "dev")

    app = build_app(db_path)
    server = make_server(app, host=host, port=port)

    def _shutdown(signum, frame):        # noqa: ARG001
        # 优雅停机：在另一个线程里 shutdown，避免与 serve_forever 同线程死锁
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):     # 非主线程 / 不支持的平台
            pass

    sys.stderr.write(
        "finguard-api 启动：env=%s host=%s port=%d db=%s\n"
        % (env_name, host, port, db_path))
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
