# -*- coding: utf-8 -*-
"""只读 API 的可运行入口（``python -m finguard.api``）。

**容器与本地同一份入口**——部署形态与开发形态不写两套启动逻辑
（PRD 7.7.1「一份定义，三处部署」）。

配置一律从**环境变量**读，密钥不落盘、不进镜像、不进日志：

    FINGUARD_API_HOST   监听地址（容器内 0.0.0.0，本地 127.0.0.1）
    FINGUARD_API_PORT   监听端口（默认 8765）
    FINGUARD_DB_PATH    落库目标：SQLite 路径（容器内 /app/data/finguard.db）
                        或 postgres DSN（postgresql://…，切片 9.8 生产形态）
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

from ..storage.factory import backend_of, open_repository
from .server import ApiApp, make_server

__all__ = ["main", "build_app"]


def build_app(db_path: str) -> ApiApp:
    """按落库目标构造应用。

    ``db_path`` 既可以是 SQLite 路径，也可以是 postgres DSN
    （切片 9.8：生产形态换库只改**这一处**，其余代码零改动）。
    """
    return ApiApp(open_repository(db_path))


_REPO_ROOT = os.path.dirname(  # .../src/finguard/api -> 仓库根
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


def startup_block_reason(env_name: str, deploy_mode: str) -> str:
    """prod 环境 + 未显式声明生产部署形态 = 拒绝启动（评审 9.1 修正）。

    演示形态入口在容器内绑 0.0.0.0；「靠人不手滑改端口绑定」不是机制——
    同一份 compose 服务三套环境，误用成本太低。prod 必须显式声明。
    """
    if env_name == "prod" and deploy_mode != "prod":
        return ("FINGUARD_ENV=prod 但 FINGUARD_DEPLOY_MODE=%r（非 prod）："
                "演示编排不得承载生产，生产部署须显式声明形态"
                % deploy_mode)
    return ""


def build_identity() -> Optional[Any]:
    """按环境变量接入身份服务；**未配置则返回 None**（只读演示模式）。

    ⚠ 未接入身份服务时，API **不鉴权**——这是既有只读用法的兼容行为。
    生产必须配置 ``FINGUARD_IDENTITY_DB`` 并把 ``FINGUARD_REQUIRE_AUTH`` 置 1
    （main() 里对 prod 有 fail-closed 检查，未配置直接拒起——评审裁决 9.3-②）。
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
    # 默认库路径锚定**仓库根**（评审 9.1 修正）：相对路径会让换目录重启
    # 静默新建空库，与「数据活过进程」的目标正好相反。
    db_path = os.environ.get("FINGUARD_DB_PATH",
                             os.path.join(_REPO_ROOT, "data", "finguard.db"))
    env_name = os.environ.get("FINGUARD_ENV", "dev")
    deploy_mode = os.environ.get("FINGUARD_DEPLOY_MODE", "demo")
    require_auth = os.environ.get("FINGUARD_REQUIRE_AUTH", "1") not in ("0", "false", "")

    blocked = startup_block_reason(env_name, deploy_mode)
    if blocked:
        sys.stderr.write("拒绝启动：%s\n" % blocked)
        return 2

    identity = build_identity()
    # 生产 fail-closed（评审裁决 9.3-②）：prod 下「未接身份」或「关掉鉴权」
    # 不是警告是拒绝——留痕只能事后追责，机制要能拦住「忘接」。
    if env_name == "prod" and (identity is None or not require_auth):
        sys.stderr.write(
            "拒绝启动：FINGUARD_ENV=prod 必须配置 FINGUARD_IDENTITY_DB "
            "且 FINGUARD_REQUIRE_AUTH=1（生产不得以不鉴权形态运行）\n")
        return 2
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
        except (ValueError, OSError) as exc:   # 非主线程 / 不支持的平台
            sys.stderr.write("⚠ SIGTERM 处理未安装（%s）：停机将依赖 "
                             "stop_grace_period 兜底\n" % exc)

    if identity is None:
        sys.stderr.write(
            "finguard-api 启动：env=%s mode=%s host=%s port=%d db=%s\n"
            "⚠ 未接入身份服务（只读演示模式，**不鉴权**）；"
            "生产必须设置 FINGUARD_IDENTITY_DB 与 FINGUARD_REQUIRE_AUTH=1"
            "（prod 下未配置会被直接拒起）\n"
            % (env_name, deploy_mode, host, port, db_path))
    else:
        sys.stderr.write(
            "finguard-api 启动：env=%s mode=%s host=%s port=%d db=%s"
            "（后端=%s） 鉴权=%s 静态页=%s\n"
            % (env_name, deploy_mode, host, port, db_path, backend_of(db_path),
               "开" if require_auth else "关", web_dir or "无"))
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
