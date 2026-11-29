"""只读 API 的**标准库实现**（切片 9.0）。

    · ``ApiApp.handle`` 是**纯函数**（方法 + 路径 → 状态码 + JSON），
      不起服务器就能测——这是本切片测试策略的关键。
    · ``make_server`` 用标准库 ``http.server`` 起服务，**零外部依赖**，
      本机 16GB 的演示形态直接可跑；切片 9.1 换 FastAPI 时 ``handle`` 与
      契约（``api/contracts.py``）都不变。

**只读**：本切片不实现任何写端点。写入只经受控接口与人工操作
（PRD 9.4 权限三原则第 2 条「只读优先」）——写端点在切片 9.1 随鉴权一起上。
"""
from __future__ import annotations

import json
import os
import sys
from typing import Any, Dict, Mapping, Optional, Tuple

from ..agents.replay import ReplayEngine
from ..identity.models import AuthError, AuthorizationError
from ..identity.roles import can_read_case_scope, can_sign_gate
from ..storage.persistence import Repository, SqliteEventLog
from .contracts import API_VERSION, ROUTES, Route, route_for

__all__ = ["ApiApp", "make_server", "validate_response"]


#: 会话 Cookie 名（HTTP 层设置与读取用；**HttpOnly**）
SESSION_COOKIE = "finguard_session"


def session_token_from_headers(headers: Optional[Mapping[str, str]]) -> str:
    """从请求头里取会话凭证。

    两个来源：``Cookie: finguard_session=...``（浏览器）与
    ``Authorization: Bearer ...``（脚本 / 集成）。都取不到就是未认证。
    """
    if not headers:
        return ""
    cookie = headers.get("cookie") or headers.get("Cookie") or ""
    for part in cookie.split(";"):
        name, _, value = part.strip().partition("=")
        if name == SESSION_COOKIE and value:
            return value.strip()
    auth = headers.get("authorization") or headers.get("Authorization") or ""
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return ""


def _sign_gates_of(role: str) -> list:
    """该岗位可签核的闸门（来自 PRD 9.4 权限矩阵，**不由前端决定**）。"""
    try:
        return [g for g in ("GATE-A", "GATE-B", "GATE-C") if can_sign_gate(role, g)]
    except KeyError:
        return []


class ApiError(Exception):
    """端点内部错误（转成 500）。"""

    def __init__(self, message: str, status: int = 500) -> None:
        super().__init__(message)
        self.status = status


def validate_response(route: Route, payload: Mapping[str, Any]) -> None:
    """响应必须含契约声明的全部必填字段——**接口形状不许悄悄漂移**。"""
    missing = [f.name for f in route.response if f.required and f.name not in payload]
    if missing:
        raise ApiError(
            "端点 %s 的响应缺字段：%s" % (route.path, "、".join(missing)), 500)


class ApiApp:
    """只读 API 应用（纯函数派发）。"""

    def __init__(
        self,
        repository: Repository,
        *,
        event_log: Optional[SqliteEventLog] = None,
        doc_store: Optional[Any] = None,
        identity: Optional[Any] = None,
        require_auth: bool = False,
    ) -> None:
        self.repository = repository
        self.event_log = event_log or SqliteEventLog(repository)
        self.doc_store = doc_store
        #: 身份服务（切片 9.3-b）。**不配置 = 不鉴权**（既有只读用法保持不变）；
        #: 生产接线时必须配置并把 require_auth 打开。
        self.identity = identity
        self.require_auth = require_auth

    # ---------------- 派发 ----------------
    def handle(
        self,
        method: str,
        path: str,
        query: Optional[Mapping[str, str]] = None,
        body: Optional[Mapping[str, Any]] = None,
        headers: Optional[Mapping[str, str]] = None,
    ) -> Tuple[int, Dict[str, Any]]:
        """处理一次请求，返回 ``(状态码, 响应体)``。

        鉴权（切片 9.3-b）：``identity`` 已配置且 ``require_auth`` 打开时，
        除运维探活端点外**一律要求有效会话**；未认证 → 401，
        岗位无内容读权限 → 403。**未配置身份服务时不做鉴权**——
        这是既有只读用法的兼容行为，生产接线必须打开（README 与 Runbook 都要写）。
        """
        route = route_for(method, path)
        if route is None:
            return 404, {"error": "未知端点：%s %s" % (method, path)}
        params = self._path_params(route, path)
        args = dict(query or {})
        body_map = dict(body or {})

        # 1) 请求体必填字段
        for field in route.body:
            if field.required and not str(body_map.get(field.name, "") or "").strip():
                return 400, {"error": "缺少请求体字段：%s" % field.name}

        # 2) 会话解析
        principal = None
        if self.identity is not None:
            token = session_token_from_headers(headers)
            if token:
                try:
                    principal = self.identity.verify_session(token)
                except Exception:                      # 会话无效按未认证处理
                    principal = None

        # 3) 是否要求会话
        requires = route.requires_session
        if requires is None:
            requires = "会话" in route.tags or "业务" in route.tags \
                or "审计" in route.tags or "知识" in route.tags
        if self.require_auth and requires and principal is None:
            return 401, {"error": "未认证或会话已失效"}

        # 4) 最小权限：运维 / 系统集成账号无内容读
        if principal is not None and self.require_auth:
            if any(tag in route.tags for tag in ("业务", "审计", "知识")):
                try:
                    scope = can_read_case_scope(principal.role)
                except KeyError:
                    scope = "none"
                if scope == "none":
                    return 403, {"error": "岗位 %s 无内容读取权限" % principal.role}

        try:
            handler = getattr(self, "_h_%s_%s" % (
                method.upper(),
                route.path.strip("/").replace("/", "_")
                .replace("-", "_")
                .replace("{", "").replace("}", "")))
            payload = handler(params, args, body_map, principal)
        except ApiError as exc:
            return exc.status, {"error": str(exc)}
        except KeyError as exc:
            return 404, {"error": "未找到：%s" % exc}
        except AuthorizationError as exc:
            # ⚠ 必须在 AuthError **之前**：AuthorizationError 是 AuthError 的子类，
            # 顺序反了会把「无权」报成「未认证」（401），把权限问题说成身份问题——
            # 排障方向会被带偏。
            return 403, {"error": str(exc)}
        except AuthError as exc:
            return 401, {"error": str(exc)}
        validate_response(route, payload)
        return 200, payload

    @staticmethod
    def _path_params(route: Route, path: str) -> Dict[str, str]:
        parts = path.strip("/").split("/")
        route_parts = route.path.strip("/").split("/")
        out: Dict[str, str] = {}
        for rp, p in zip(route_parts, parts):
            if rp.startswith("{"):
                out[rp[1:-1]] = p
        return out

    # ---------------- 端点 ----------------
    # ---------------- 会话与身份（切片 9.3-b） ----------------
    def _h_POST_api_session(self, params, args, body=None, principal=None):
        """登录。

        响应体**不含会话凭证**——凭证走 HttpOnly Cookie（HTTP 层设置），
        响应体只给 session_id 与身份信息，避免令牌出现在前端可见的 JSON 里。
        """
        if self.identity is None:
            raise ApiError("未接入身份服务，无法登录", 503)
        result = self.identity.authenticate(
            (body or {}).get("account_id", ""),
            (body or {}).get("password", ""),
            device_fingerprint=(body or {}).get("device_fingerprint", ""),
            ip=(args or {}).get("ip", ""),
        )
        p = result.principal
        payload = {
            "account_id": p.account_id,
            "display_name": p.display_name,
            "role": p.role,
            "authority_level": p.authority_level,
            "authorized_case_types": list(p.authorized_case_types),
            "sign_gates": _sign_gates_of(p.role),
            "session_id": result.session_id,
            "expires_at": result.expires_at,
        }
        # 内部字段：给 HTTP 层设置 HttpOnly Cookie 用。**HTTP 层会摘掉它**，
        # 浏览器与前端 JS 都拿不到凭证。
        payload["_session_token"] = result.session_token
        return payload

    def _h_GET_api_session(self, params, args, body=None, principal=None):
        """当前身份。"""
        if principal is None:
            raise ApiError("未认证", 401)
        return {
            "account_id": principal.account_id,
            "display_name": principal.display_name,
            "role": principal.role,
            "authority_level": principal.authority_level,
            "authorized_case_types": list(principal.authorized_case_types),
            "sign_gates": _sign_gates_of(principal.role),
            "session_id": principal.session_id,
            "expires_at": principal.authenticated_at,
        }

    def _h_DELETE_api_session(self, params, args, body=None, principal=None):
        """登出：撤销会话。"""
        if principal is None:
            raise ApiError("未认证", 401)
        revoked = False
        if self.identity is not None:
            revoked = bool(self.identity.revoke_session_by_id(principal.session_id))
        return {"revoked": revoked, "session_id": principal.session_id}

    def _h_POST_api_session_sign_token(self, params, args, body=None, principal=None):
        """申请一次性签核令牌（身份服务签发，绑定账号/设备/案件/闸门/动作）。"""
        if self.identity is None:
            raise ApiError("未接入身份服务，无法申请签核令牌", 503)
        if principal is None:
            raise ApiError("未认证", 401)
        payload = body or {}
        token = self.identity.authorize_sign(
            principal,
            case_id=payload.get("case_id", ""),
            case_type=payload.get("case_type", ""),
            gate_id=payload.get("gate_id", ""),
            action=payload.get("action") or "签核",
        )
        return {
            "token": token.token,
            "expires_at": token.expires_at,
            "case_id": token.case_id,
            "gate_id": token.gate_id,
            "action": token.action,
        }

    def _h_GET_api_health(self, params, args, body=None, principal=None):
        return {
            "status": "ok",
            "version": API_VERSION,
            "case_count": len(self.repository.list_cases()),
            "event_count": len(self.event_log.events()),
        }

    def _h_GET_api_cases(self, params, args, body=None, principal=None):
        cases = [
            {
                "case_id": c["case_id"],
                "case_type": c["case_type"],
                "product_type": c["product_type"],
                "org_level": c["org_level"],
                "business_date": c["business_date"],
                "stage": c["stage"],
            }
            for c in self.repository.list_cases()
        ]
        return {"cases": cases, "count": len(cases)}

    def _h_GET_api_cases_case_id(self, params, args, body=None, principal=None):
        row = self.repository.load_case(params["case_id"])
        if row is None:
            raise ApiError("案件不存在：%s" % params["case_id"], 404)
        payload = row["payload"]
        return {
            "case_id": row["case_id"],
            "case_type": row["case_type"],
            "product_type": row["product_type"],
            "org_level": row["org_level"],
            "business_date": row["business_date"],
            "stage": row["stage"],
            "coverage": payload.get("coverage", {}),
            "opinions": list(self.repository.load_opinions(row["case_id"])),
        }

    def _h_GET_api_cases_case_id_events(self, params, args, body=None, principal=None):
        case_id = params["case_id"]
        if self.repository.load_case(case_id) is None:
            raise ApiError("案件不存在：%s" % case_id, 404)
        events = self.event_log.events(case_id)
        chain = self.event_log.verify()
        return {
            "case_id": case_id,
            "events": [e.to_dict() for e in events],
            "count": len(events),
            "chain_ok": chain.ok,
        }

    def _h_GET_api_cases_case_id_dossier(self, params, args, body=None, principal=None):
        case_id = params["case_id"]
        dossier = self.repository.load_dossier(case_id)
        verification = dossier.verify()
        return {
            "case_id": case_id,
            "layers": [s.to_dict() for s in dossier.layers()],
            "completeness": verification.completeness.value,
            "missing_layers": [l.value for l in verification.missing_layers],
            "usable_for_audit": verification.usable_for_audit,
        }

    def _h_GET_api_cases_case_id_replay(self, params, args, body=None, principal=None):
        case_id = params["case_id"]
        dossier = self.repository.load_dossier(case_id)
        engine = ReplayEngine(self.event_log, dossier)
        from_seq = int(args.get("from_seq", 1) or 1)
        expected = args.get("expected_stage") or None
        result = engine.replay(case_id, from_seq=from_seq, expected_stage=expected)
        return {
            "case_id": case_id,
            "from_seq": result.from_seq,
            "trace": result.trace.to_dict(),
            "matches_dossier": result.matches_dossier,
            "usable_for_audit": result.usable_for_audit,
        }

    def _h_GET_api_knowledge_search(self, params, args, body=None, principal=None):
        query = (args.get("q") or "").strip()
        if not query:
            raise ApiError("检索词 q 必填", 400)
        if self.doc_store is None:
            return {"query": query, "hits": [], "count": 0}
        from ..knowledge.retrieval import DocRetriever
        retriever = DocRetriever(self.doc_store)
        top_k = int(args.get("top_k", 5) or 5)
        hits = retriever.search(query, top_k=top_k, role=args.get("role") or None)
        return {
            "query": query,
            "hits": [h.to_dict() for h in hits],
            "count": len(hits),
        }


def make_server(
    app: ApiApp,
    host: str = "127.0.0.1",
    port: int = 8765,
    static_dir: Optional[str] = None,
):
    """用标准库起一个只读 API 服务（演示形态用）。

    ``static_dir`` 给了就**同源托管**前端静态页（web/）。
    为什么必须同源：登录页要 ``fetch("/api/session")`` 并让浏览器带上
    **HttpOnly Cookie**——跨源拿不到会话，登录就形同虚设。
    路径穿越一律拒（解析后的路径必须仍在 static_dir 内）。
    """
    import os

    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from typing import Dict, List, Sequence, Tuple
    from urllib.parse import parse_qs, urlparse

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _respond(self, status: int, payload: Mapping[str, Any],
                     extra_headers: Optional[Sequence[Tuple[str, str]]] = None) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            for name, value in (extra_headers or ()):
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(body)

        def _headers(self) -> Dict[str, str]:
            return {k: v for k, v in self.headers.items()}

        def _read_json(self) -> Dict[str, Any]:
            length = int(self.headers.get("Content-Length") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length).decode("utf-8", errors="replace")
            try:
                data = json.loads(raw)
            except ValueError:
                return {}
            return data if isinstance(data, dict) else {}

        def _dispatch(self, method: str) -> None:
            parsed = urlparse(self.path)
            query = {k: v[0] for k, v in parse_qs(parsed.query).items()}
            # 客户端 IP 供审计留痕（认证事件要记来源 IP）
            query.setdefault("ip", self.client_address[0] if self.client_address else "")
            body = self._read_json() if method == "POST" else {}
            status, payload = app.handle(method, parsed.path, query, body, self._headers())
            extra: List[Tuple[str, str]] = []
            # 凭证只进 Cookie：摘掉内部字段再回响应体
            token = payload.pop("_session_token", "") if isinstance(payload, dict) else ""
            if token and status == 200:
                extra.append((
                    "Set-Cookie",
                    "%s=%s; Path=/; HttpOnly; SameSite=Strict" % (SESSION_COOKIE, token)))
            self._respond(status, payload, extra)

        def _serve_static(self, path: str) -> bool:
            """同源静态页。返回 True 表示已处理。"""
            if not static_dir:
                return False
            rel = path.split("?", 1)[0].lstrip("/") or "index.html"
            base = os.path.abspath(static_dir)
            target = os.path.abspath(os.path.join(base, rel))
            # 目录穿越防护：解析后的路径必须仍在 static_dir 内
            if not target.startswith(base + os.sep) and target != base:
                self._respond(403, {"error": "路径非法"})
                return True
            if os.path.isdir(target):
                target = os.path.join(target, "index.html")
            if not os.path.isfile(target):
                return False
            try:
                with open(target, "rb") as fh:
                    data = fh.read()
            except OSError:
                self._respond(500, {"error": "静态文件读取失败"})
                return True
            ctype = {
                ".html": "text/html; charset=utf-8",
                ".css": "text/css; charset=utf-8",
                ".js": "application/javascript; charset=utf-8",
                ".json": "application/json; charset=utf-8",
                ".svg": "image/svg+xml",
                ".png": "image/png",
            }.get(os.path.splitext(target)[1].lower(), "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
            return True

        def do_GET(self) -> None:      # noqa: N802
            parsed = urlparse(self.path)
            if not parsed.path.startswith("/api/") and self._serve_static(parsed.path):
                return
            self._dispatch("GET")

        def do_POST(self) -> None:     # noqa: N802
            self._dispatch("POST")

        def do_DELETE(self) -> None:   # noqa: N802
            self._dispatch("DELETE")

        def log_message(self, fmt, *args):   # 静音默认访问日志
            return

    return ThreadingHTTPServer((host, port), Handler)