# -*- coding: utf-8 -*-
"""只读 API 的可运行入口（``python -m finguard.api``）。

**容器与本地同一份入口**——部署形态与开发形态不写两套启动逻辑
（PRD 7.7.1「一份定义，三处部署」）。

配置一律从**环境变量**读，密钥不落盘、不进镜像、不进日志：

    FINGUARD_API_HOST   监听地址（容器内 0.0.0.0，本地 127.0.0.1）
    FINGUARD_API_PORT   监听端口（默认 8765）
    FINGUARD_DB_PATH    SQLite 落库路径（容器内 /app/data/finguard.db）
    FINGUARD_IDENTITY_DB  身份库路径（**给了才接入身份服务**）
    FINGUARD_REQUIRE_AUTH  是否要求会话（默认 1；身份库未配置时忽略）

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


def build_identity() -> Optional[Any]:
    """按环境变量接入身份服务；**未配置则返回 None**（只读演示模式）。

    ⚠ 未接入身份服务时，API **不鉴权**——这是既有只读用法的兼容行为。
    生产必须配置 ``FINGUARD_IDENTITY_DB`` 并把 ``FINGUARD_REQUIRE_AUTH`` 置 1。
    """
    from ..identity import LocalIdentityProvider

    identity_db = os.environ.get("FINGUARD_IDENTITY_DB", "").strip()
    if not identity_db:
        return None
    directory = os.path.dirname(os.path.abspath(identity_db))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    return LocalIdentityProvider(identity_db)


def main(argv: Optional[Any] = None) -> int:
    host = os.environ.get("FINGUARD_API_HOST", "127.0.0.1")
    port = int(os.environ.get("FINGUARD_API_PORT", "8765"))
    db_path = os.environ.get("FINGUARD_DB_PATH", "data/finguard.db")
    env_name = os.environ.get("FINGUARD_ENV", "dev")
    require_auth = os.environ.get("FINGUARD_REQUIRE_AUTH", "1") not in ("0", "false", "")

    identity = build_identity()
    app = build_app(db_path)
    if identity is not None:
        app.identity = identity
        app.require_auth = require_auth
    # 同源托管前端静态页：登录页要 fetch("/api/session") 并带 HttpOnly Cookie，
    # 跨源拿不到会话，登录就是假的。
    web_dir = os.environ.get("FINGUARD_WEB_DIR", "").strip()
    if not web_dir:
        guess = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.dirname(os.path.abspath(__file__))))), "web")
        web_dir = guess if os.path.isdir(guess) else ""
    server = make_server(app, host=host, port=port, static_dir=web_dir or None)

    def _shutdown(signum, frame):        # noqa: ARG001
        # 优雅停机：在另一个线程里 shutdown，避免与 serve_forever 同线程死锁
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError):     # 非主线程 / 不支持的平台
            pass

    if identity is None:
        sys.stderr.write(
            "finguard-api 启动：env=%s host=%s port=%d db=%s\n"
            "⚠ 未接入身份服务（只读演示模式，**不鉴权**）；"
            "生产必须设置 FINGUARD_IDENTITY_DB 与 FINGUARD_REQUIRE_AUTH=1\n"
            % (env_name, host, port, db_path))
    else:
        sys.stderr.write(
            "finguard-api 启动：env=%s host=%s port=%d db=%s 鉴权=%s 静态页=%s\n"
            % (env_name, host, port, db_path, "开" if require_auth else "关",
               web_dir or "无"))
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
