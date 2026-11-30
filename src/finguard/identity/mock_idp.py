# -*- coding: utf-8 -*-
"""**本地 mock IdP**（切片 10.1 · dev/staging 专用）。

**为什么需要它**：评审方对切片 9.3 的原话是——
「没有真实 IdP 的 OIDC 代码是**写了没测过**，比不写危险」。
本项目的现实是**拿不到机构真实 IdP 的租户与凭据**，所以
``oidc.py`` 此前只有接入规格、没有可执行路径。

本模块补上**协议路径的可验证性**：一个标准库实现的最小 IdP
（发现文档 / 授权码 / 令牌端点 / JWKS / HS256 签名），
让 OIDC 授权码流程能在**本地端到端跑通并被断言**。

⚠ **三条硬边界（写死，不是注释）**

    1. **生产环境拒起**：`FINGUARD_ENV=prod` 时构造直接抛错——
       mock IdP 只验协议，不验生产接入；
    2. **只签 HS256**：真实机构 IdP 多用 RS256。本模块用 HS256 是因为
       标准库没有 JWT 库，而**验签算法必须能换**——所以验签入口是
       ``verify_id_token``，接真实 IdP 时换成 RS256 验签即可，
       **上层的 claims 映射与拒绝逻辑一字不改**；
    3. **账号与密钥全是合成**：不碰任何真实人员信息。

用法::

    python -m finguard.identity.mock_idp --port 8899
    # 然后：
    OIDC_ISSUER=http://127.0.0.1:8899 OIDC_CLIENT_ID=finguard-demo \\
    OIDC_CLIENT_SECRET=demo-secret OIDC_REDIRECT_URI=http://127.0.0.1:8765/oidc/callback \\
        python -m finguard.api
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlencode, urlparse

__all__ = [
    "MockIdP",
    "sign_id_token",
    "verify_id_token",
    "b64url_encode",
    "b64url_decode",
    "make_server",
    "main",
]

#: 合成账号（**不是真实人员**）：账号 → (口令, 角色, 授权层级, 可签核案件类型)
MOCK_ACCOUNTS: Dict[str, Dict[str, Any]] = {
    "FG-IDP-001": {
        "password": "Demo-Idp-2026",
        "name": "统一认证用户甲（演示）",
        "role": "内控合规审查岗",
        "authority_level": 2,
        "case_types": ["corp_credit_review"],
    },
    "FG-IDP-002": {
        "password": "Demo-Idp-2026",
        "name": "统一认证用户乙（演示）",
        "role": "风险研判岗",
        "authority_level": 3,
        "case_types": ["corp_credit_review"],
    },
}

#: 默认客户端凭据（**合成**，仅本地）
DEFAULT_CLIENT_ID = "finguard-demo"
DEFAULT_CLIENT_SECRET = "demo-secret"


# ---------------------------------------------------------------- JWT(HS256)
def b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def b64url_decode(text: str) -> bytes:
    padding = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + padding)


def sign_id_token(claims: Dict[str, Any], client_secret: str,
                  *, alg: str = "HS256") -> str:
    """签一个 id_token（HS256）。真实 IdP 用 RS256 时这里换实现即可。"""
    header = {"alg": alg, "typ": "JWT"}
    parts = [
        b64url_encode(json.dumps(header, separators=(",", ":"),
                                 ensure_ascii=False).encode("utf-8")),
        b64url_encode(json.dumps(claims, separators=(",", ":"),
                                 ensure_ascii=False).encode("utf-8")),
    ]
    signing_input = ".".join(parts).encode("ascii")
    signature = hmac.new(client_secret.encode("utf-8"), signing_input,
                         hashlib.sha256).digest()
    parts.append(b64url_encode(signature))
    return ".".join(parts)


def verify_id_token(token: str, client_secret: str, *,
                    issuer: str = "", audience: str = "",
                    now: Optional[float] = None) -> Dict[str, Any]:
    """校验并解出 claims。

    **校验项**（少一项即拒收）：
      · 结构（三段、base64url 可解）
      · 签名（HMAC-SHA256，常量时间比较）
      · ``iss`` 与配置的 issuer 一致
      · ``aud`` 含本客户端
      · ``exp`` 未过期（留 30 秒时钟容差）
    """
    if not token or token.count(".") != 2:
        raise ValueError("id_token 结构不合法")
    head_b64, payload_b64, sig_b64 = token.split(".")
    header = json.loads(b64url_decode(head_b64).decode("utf-8"))
    if header.get("alg") != "HS256":
        raise ValueError("只支持 HS256（mock IdP）；接真实 IdP 需换验签实现")
    signing_input = ("%s.%s" % (head_b64, payload_b64)).encode("ascii")
    expect = hmac.new(client_secret.encode("utf-8"), signing_input,
                      hashlib.sha256).digest()
    if not hmac.compare_digest(b64url_decode(sig_b64), expect):
        raise ValueError("id_token 签名不匹配")
    claims = json.loads(b64url_decode(payload_b64).decode("utf-8"))
    if issuer and claims.get("iss") != issuer:
        raise ValueError("iss 不匹配：%r" % claims.get("iss"))
    if audience:
        aud = claims.get("aud")
        aud_list = aud if isinstance(aud, list) else [aud]
        if audience not in aud_list:
            raise ValueError("aud 不含本客户端")
    ts = now if now is not None else time.time()
    exp = claims.get("exp")
    if exp is None or float(exp) + 30 < ts:
        raise ValueError("id_token 已过期")
    return claims


# ---------------------------------------------------------------- mock IdP
class MockIdP:
    """最小可用的 OIDC IdP（**仅 dev/staging**）。"""

    def __init__(self, issuer: str = "", client_id: str = DEFAULT_CLIENT_ID,
                 client_secret: str = DEFAULT_CLIENT_SECRET,
                 *, accounts: Optional[Dict[str, Dict[str, Any]]] = None) -> None:
        env = os.environ.get("FINGUARD_ENV", "dev").strip()
        if env == "prod":
            raise RuntimeError(
                "mock IdP **禁止在 prod 启用**：它只验协议不验生产接入；"
                "生产必须接机构真实 IdP（GATE-8 上线前提）")
        self.issuer = issuer.rstrip("/")
        self.client_id = client_id
        self.client_secret = client_secret
        self.accounts = dict(accounts or MOCK_ACCOUNTS)
        self._codes: Dict[str, Dict[str, Any]] = {}
        self._lock = threading.Lock()

    # ---------------- 授权码 ----------------
    def issue_code(self, account_id: str, redirect_uri: str,
                   nonce: str = "") -> str:
        with self._lock:
            code = "code_%s" % secrets.token_hex(12)
            self._codes[code] = {
                "account_id": account_id,
                "redirect_uri": redirect_uri,
                "nonce": nonce,
                "issued_at": time.time(),
            }
            return code

    def exchange_code(self, code: str) -> Dict[str, Any]:
        """用授权码换 id_token（**校验 client 与 redirect_uri**）。"""
        with self._lock:
            entry = self._codes.pop(code, None)
        if entry is None:
            raise ValueError("授权码无效或已被使用")
        if entry["redirect_uri"] != self._redirect_uri:
            raise ValueError("redirect_uri 不匹配")
        account = self.accounts.get(entry["account_id"])
        if account is None:
            raise ValueError("账号不存在")
        issued = int(time.time())
        claims = {
            "iss": self.issuer,
            "aud": self.client_id,
            "sub": entry["account_id"],
            "name": account["name"],
            "role": account["role"],
            "authority_level": account["authority_level"],
            "case_types": list(account["case_types"]),
            "iat": issued,
            "exp": issued + 3600,
            "nonce": entry["nonce"],
        }
        return {
            "access_token": "at_%s" % secrets.token_hex(12),
            "token_type": "Bearer",
            "expires_in": 3600,
            "id_token": sign_id_token(claims, self.client_secret),
        }

    _redirect_uri = ""


def make_server(idp: MockIdP, host: str = "127.0.0.1", port: int = 8899,
                redirect_uri: str = ""):
    """把 mock IdP 挂到 HTTP 服务上。"""
    idp._redirect_uri = redirect_uri

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _send(self, status: int, payload: Dict[str, Any]) -> None:
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:      # noqa: N802
            parsed = urlparse(self.path)
            base = idp.issuer or ("http://%s:%d" % (host, port))
            if parsed.path == "/.well-known/openid-configuration":
                self._send(200, {
                    "issuer": base,
                    "authorization_endpoint": base + "/authorize",
                    "token_endpoint": base + "/token",
                    "jwks_uri": base + "/jwks",
                    "response_types_supported": ["code"],
                    "subject_types_supported": ["public"],
                    "id_token_signing_alg_values_supported": ["HS256"],
                    "scopes_supported": ["openid", "profile", "roles",
                                         "case_types", "authority_level"],
                })
                return
            if parsed.path == "/jwks":
                # HS256 用对称密钥，没有公钥集——返回空集并说明算法
                self._send(200, {"keys": [], "note": "HS256 对称，不发布公钥"})
                return
            if parsed.path == "/authorize":
                args = parse_qs(parsed.query)
                account = (args.get("login_hint") or [""])[0]
                redirect = (args.get("redirect_uri") or [""])[0]
                nonce = (args.get("nonce") or [""])[0]
                if not account or account not in idp.accounts:
                    self._send(400, {"error": "unknown_account",
                                     "known": sorted(idp.accounts)})
                    return
                code = idp.issue_code(account, redirect, nonce)
                location = "%s?code=%s" % (redirect, code)
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(404, {"error": "not_found"})

        def do_POST(self) -> None:     # noqa: N802
            parsed = urlparse(self.path)
            if parsed.path != "/token":
                self._send(404, {"error": "not_found"})
                return
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            form = {k: v[0] for k, v in parse_qs(raw).items()}
            if form.get("grant_type") != "authorization_code":
                self._send(400, {"error": "unsupported_grant_type"})
                return
            # 客户端认证：**两种方式都支持**（OIDC 规范允许
            # client_secret_basic 与 client_secret_post）——
            # 只认一种的话，客户端换一种写法就登不上，是 IdP 侧的问题。
            client_id = form.get("client_id", "")
            client_secret = form.get("client_secret", "")
            auth_header = self.headers.get("Authorization", "")
            if auth_header.startswith("Basic "):
                try:
                    decoded = base64.b64decode(auth_header[6:]).decode("utf-8")
                    basic_id, _, basic_secret = decoded.partition(":")
                    client_id = client_id or basic_id
                    client_secret = client_secret or basic_secret
                except Exception:
                    self._send(401, {"error": "invalid_client"})
                    return
            if client_id != idp.client_id:
                self._send(401, {"error": "invalid_client"})
                return
            if not hmac.compare_digest(client_secret, idp.client_secret):
                self._send(401, {"error": "invalid_client"})
                return
            try:
                payload = idp.exchange_code(form.get("code", ""))
            except ValueError as exc:
                self._send(400, {"error": str(exc)})
                return
            self._send(200, payload)

        def log_message(self, fmt: str, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer((host, port), Handler)
    server.daemon_threads = True
    return server


def main(argv: Optional[List[str]] = None) -> int:
    import argparse
    parser = argparse.ArgumentParser(description="本地 mock IdP（dev/staging 专用）")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8899)
    parser.add_argument("--client-id", default=DEFAULT_CLIENT_ID)
    parser.add_argument("--client-secret", default=DEFAULT_CLIENT_SECRET)
    parser.add_argument("--redirect-uri",
                        default="http://127.0.0.1:8765/oidc/callback")
    args = parser.parse_args(argv)

    issuer = "http://%s:%d" % (args.host, args.port)
    idp = MockIdP(issuer=issuer, client_id=args.client_id,
                  client_secret=args.client_secret)
    server = make_server(idp, args.host, args.port, args.redirect_uri)
    print("mock IdP 启动：%s（仅 dev/staging；**生产禁止启用**）" % issuer)
    print("合成账号：%s" % "、".join(sorted(idp.accounts)))
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
