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


#: 本形态的鉴权/身份链路还没接完（9.3-b），生产环境禁止用这份入口直接起服务
_REPO_ROOT = os.path.dirname(  # .../src/finguard/api -> 仓库根
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def startup_block_reason(env_name: str, deploy_mode: str) -> str:
    """prod 环境 + 未显式声明生产部署形态 = 拒绝启动（评审 9.1 修正）。

    本入口是**本地演示形态**的：只读 API 无鉴权、容器内绑 0.0.0.0。
    「靠人不手滑改端口绑定」不是机制——同一份 compose 服务三套环境，
    误用成本太低。生产形态切片落地前，prod 一律拒起。
    """
    if env_name == "prod" and deploy_mode != "prod":
        return ("FINGUARD_ENV=prod 但 FINGUARD_DEPLOY_MODE=%r（非 prod）："
                "本入口为本地演示形态（无鉴权），生产启动须先接 9.3-b 身份链路"
                % deploy_mode)
    return ""


def main(argv: Optional[Any] = None) -> int:
    host = os.environ.get("FINGUARD_API_HOST", "127.0.0.1")
    port = int(os.environ.get("FINGUARD_API_PORT", "8765"))
    # 默认库路径锚定**仓库根**（评审 9.1 修正）：相对路径会让换目录重启
    # 静默新建空库，与「数据活过进程」的目标正好相反。
    db_path = os.environ.get("FINGUARD_DB_PATH",
                             os.path.join(_REPO_ROOT, "data", "finguard.db"))
    env_name = os.environ.get("FINGUARD_ENV", "dev")
    deploy_mode = os.environ.get("FINGUARD_DEPLOY_MODE", "demo")

    blocked = startup_block_reason(env_name, deploy_mode)
    if blocked:
        sys.stderr.write("拒绝启动：%s\n" % blocked)
        return 2

    app = build_app(db_path)
    server = make_server(app, host=host, port=port)

    def _shutdown(signum, frame):        # noqa: ARG001
        # 优雅停机：在另一个线程里 shutdown，避免与 serve_forever 同线程死锁
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _shutdown)
        except (ValueError, OSError) as exc:   # 非主线程 / 不支持的平台
            sys.stderr.write("⚠ SIGTERM 处理未安装（%s）：停机将依赖 "
                             "stop_grace_period 兜底\n" % exc)

    sys.stderr.write(
        "finguard-api 启动：env=%s mode=%s host=%s port=%d db=%s\n"
        % (env_name, deploy_mode, host, port, db_path))
    sys.stderr.flush()
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        # 退出前把 WAL 合并回主库文件（评审 9.1 修正）：否则事件留在
        # -wal 边文件里，只拷 finguard.db 的备份会丢全部事件且毫无察觉。
        try:
            app.repository.close()
        except Exception:                    # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
