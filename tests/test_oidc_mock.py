# -*- coding: utf-8 -*-
"""OIDC 授权码流程的**端到端验证**（切片 10.1）。

**为什么有这条**：评审方对切片 9.3 的原话是——
「没有真实 IdP 的 OIDC 代码是『写了没测过』，比不写危险」。
本项目的现实是**拿不到机构真实 IdP 的租户**，所以本切片用**本地 mock IdP**
把协议路径**真跑一遍**：发现文档 → 授权跳转 → 授权码 → 令牌交换 →
id_token 验签 → claims 映射 → 建会话 → 一次性签核令牌。

**边界（写清楚，不夸大）**

    · 这验证的是**协议路径**，**不是**机构真实 IdP 的接入；
    · mock IdP 在 ``FINGUARD_ENV=prod`` 下**拒起**（有断言）；
    · 真实 IdP 多用 RS256，本地 mock 用 HS256——
      **验签入口是 ``verify_id_token``**，换实现即可，上层不感知。
"""
from __future__ import annotations

import json
import os
import socket
import threading
import time
import unittest
import urllib.error
import urllib.request

from finguard.identity.local import LocalIdentityProvider
from finguard.identity.mock_idp import (
    MockIdP,
    make_server,
    sign_id_token,
    verify_id_token,
)
from finguard.identity.models import AuthError, IdentityProviderUnavailable
from finguard.identity.oidc import OidcIdentityProvider


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随跳转——我们要的就是 Location 里的授权码。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class OidcEndToEnd(unittest.TestCase):
    """授权码全流程。"""

    @classmethod
    def setUpClass(cls):
        cls.port = _free_port()
        cls.issuer = "http://127.0.0.1:%d" % cls.port
        cls.redirect_uri = "http://127.0.0.1:8765/oidc/callback"
        cls.idp = MockIdP(issuer=cls.issuer, client_id="finguard-demo",
                          client_secret="demo-secret")
        cls.server = make_server(cls.idp, "127.0.0.1", cls.port, cls.redirect_uri)
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      kwargs={"poll_interval": 0.1}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.store = LocalIdentityProvider(":memory:")
        self.provider = OidcIdentityProvider(
            cls.issuer if False else self.issuer,
            "finguard-demo",
            client_secret="demo-secret",
            redirect_uri=self.redirect_uri,
            session_store=self.store,
        )

    def tearDown(self):
        self.store.close()

    # ---------------- 正路 ----------------
    def test_发现文档能取到且端点齐全(self):
        discovery = self.provider.discover()
        for key in ("issuer", "authorization_endpoint", "token_endpoint", "jwks_uri"):
            self.assertIn(key, discovery)
        self.assertEqual(discovery["issuer"], self.issuer)

    def test_授权跳转地址带齐参数(self):
        url = self.provider.authorization_url(login_hint="FG-IDP-001", nonce="n1")
        self.assertIn("client_id=finguard-demo", url)
        self.assertIn("response_type=code", url)
        self.assertIn("redirect_uri=", url)
        self.assertIn("login_hint=FG-IDP-001", url)

    def _get_code(self, account: str = "FG-IDP-001") -> str:
        """模拟浏览器跳转，拿到 Location 里的授权码。"""
        url = self.provider.authorization_url(login_hint=account, nonce="n1")
        opener = urllib.request.build_opener(NoRedirect)
        try:
            with opener.open(url, timeout=10) as resp:
                location = resp.getheader("Location") or ""
                status = resp.status
        except urllib.error.HTTPError as exc:
            location = exc.headers.get("Location") or ""
            status = exc.code
        self.assertEqual(status, 302, "授权端点应返回 302 跳转")
        code = ""
        if "code=" in location:
            code = location.split("code=", 1)[1].split("&", 1)[0]
        self.assertTrue(code, "Location 里没有授权码：%s" % location)
        return code

    def test_授权码登录成功并建出会话(self):
        code = self._get_code()
        result = self.provider.authenticate_code(
            code, device_fingerprint="dev-demo", ip="127.0.0.1")
        self.assertEqual(result.principal.account_id, "FG-IDP-001")
        self.assertEqual(result.principal.role, "内控合规审查岗")
        self.assertEqual(result.principal.authority_level, 2)
        self.assertTrue(result.session_token)
        # 会话可校验
        principal = self.provider.verify_session(result.session_token)
        self.assertEqual(principal.account_id, "FG-IDP-001")

    def test_授权码只能用一次(self):
        code = self._get_code()
        self.provider.authenticate_code(code)
        with self.assertRaises(Exception):
            self.provider.authenticate_code(code)

    def test_一次性签核令牌可用且烧掉即失效(self):
        code = self._get_code()
        result = self.provider.authenticate_code(code)
        token = self.provider.authorize_sign(
            result.principal, case_id="FG-1", case_type="corp_credit_review",
            gate_id="GATE-A")
        principal = self.provider.consume_sign_token(
            token.token, case_id="FG-1", gate_id="GATE-A")
        self.assertEqual(principal.account_id, "FG-IDP-001")
        with self.assertRaises(Exception):
            self.provider.consume_sign_token(
                token.token, case_id="FG-1", gate_id="GATE-A")

    def test_会话可撤销(self):
        code = self._get_code()
        result = self.provider.authenticate_code(code)
        self.assertTrue(self.provider.revoke_session(result.session_token))
        with self.assertRaises(Exception):
            self.provider.verify_session(result.session_token)

    # ---------------- 反路（必须拒收） ----------------
    def test_未知角色被拒收(self):
        """claims 里的 role 不在 PRD 9.4 角色表内 → **拒收**，不降级给默认权限。"""
        claims = {
            "iss": self.issuer, "aud": "finguard-demo", "sub": "FG-IDP-009",
            "role": "超级管理员", "authority_level": 7,
            "case_types": ["corp_credit_review"], "iat": int(time.time()),
            "exp": int(time.time()) + 600,
        }
        token = sign_id_token(claims, "demo-secret")
        with self.assertRaises(AuthError):
            self.provider._claims_to_principal(claims, device_fingerprint="d",
                                               ip="127.0.0.1")

    def test_缺sub被拒收(self):
        claims = {
            "iss": self.issuer, "aud": "finguard-demo",
            "role": "内控合规审查岗", "authority_level": 2,
            "case_types": ["corp_credit_review"], "exp": int(time.time()) + 600,
        }
        with self.assertRaises(AuthError):
            self.provider._claims_to_principal(claims, device_fingerprint="d",
                                               ip="127.0.0.1")

    def test_缺case_types被拒收(self):
        """最小权限：不明不给。"""
        claims = {
            "iss": self.issuer, "aud": "finguard-demo", "sub": "FG-IDP-001",
            "role": "内控合规审查岗", "authority_level": 2,
            "exp": int(time.time()) + 600,
        }
        with self.assertRaises(AuthError):
            self.provider._claims_to_principal(claims, device_fingerprint="d",
                                               ip="127.0.0.1")

    def test_签名不对被拒(self):
        claims = {
            "iss": self.issuer, "aud": "finguard-demo", "sub": "FG-IDP-001",
            "role": "内控合规审查岗", "authority_level": 2,
            "case_types": ["corp_credit_review"], "exp": int(time.time()) + 600,
        }
        token = sign_id_token(claims, "wrong-secret")
        with self.assertRaises(Exception):
            verify_id_token(token, "demo-secret", issuer=self.issuer,
                            audience="finguard-demo")

    def test_过期令牌被拒(self):
        claims = {
            "iss": self.issuer, "aud": "finguard-demo", "sub": "FG-IDP-001",
            "role": "内控合规审查岗", "authority_level": 2,
            "case_types": ["corp_credit_review"],
            "iat": int(time.time()) - 7200, "exp": int(time.time()) - 3600,
        }
        token = sign_id_token(claims, "demo-secret")
        with self.assertRaises(Exception):
            verify_id_token(token, "demo-secret", issuer=self.issuer,
                            audience="finguard-demo")

    def test_aud不对被拒(self):
        claims = {
            "iss": self.issuer, "aud": "someone-else", "sub": "FG-IDP-001",
            "role": "内控合规审查岗", "authority_level": 2,
            "case_types": ["corp_credit_review"], "exp": int(time.time()) + 600,
        }
        token = sign_id_token(claims, "demo-secret")
        with self.assertRaises(Exception):
            verify_id_token(token, "demo-secret", issuer=self.issuer,
                            audience="finguard-demo")

    def test_OIDC模式下本地口令认证仍然禁用(self):
        """OIDC 里不存在本地口令——**不得回退**。"""
        with self.assertRaises(IdentityProviderUnavailable):
            self.provider.authenticate("FG-IDP-001", "Demo-Idp-2026")

    def test_未配置会话存储不放行(self):
        provider = OidcIdentityProvider(self.issuer, "finguard-demo",
                                         client_secret="demo-secret",
                                         redirect_uri=self.redirect_uri)
        with self.assertRaises(IdentityProviderUnavailable):
            provider.authenticate_code("whatever")

    def test_setup_status把机构IdP列为未接入(self):
        status = self.provider.setup_status()
        self.assertTrue(status["ready"])
        self.assertIn("未接入", status["机构真实IdP"])


class MockIdpGuards(unittest.TestCase):
    """mock IdP 的硬边界。"""

    def test_prod环境拒起(self):
        """**生产环境禁止启用 mock IdP**：它只验协议不验生产接入。"""
        old = os.environ.get("FINGUARD_ENV", "")
        os.environ["FINGUARD_ENV"] = "prod"
        try:
            with self.assertRaises(RuntimeError):
                MockIdP(issuer="http://127.0.0.1:1")
        finally:
            if old:
                os.environ["FINGUARD_ENV"] = old
            else:
                os.environ.pop("FINGUARD_ENV", None)

    def test_dev环境可起(self):
        old = os.environ.get("FINGUARD_ENV", "")
        os.environ["FINGUARD_ENV"] = "dev"
        try:
            MockIdP(issuer="http://127.0.0.1:1")
        finally:
            if old:
                os.environ["FINGUARD_ENV"] = old
            else:
                os.environ.pop("FINGUARD_ENV", None)

    def test_授权码一次性(self):
        idp = MockIdP(issuer="http://x", client_secret="s")
        idp._redirect_uri = "http://cb"
        code = idp.issue_code("FG-IDP-001", "http://cb")
        idp.exchange_code(code)
        with self.assertRaises(ValueError):
            idp.exchange_code(code)


class MirrorAccountGuard(unittest.TestCase):
    """评审 10.1 修正：OIDC **镜像账号行**的本地口令防护。

    镜像行 password_hash=''、iterations=0。此前对这种行走本地口令认证会在
    pbkdf2(iterations=0) 抛 ValueError——① 异常类型与「账号或口令错误」不同，
    **泄露账号存在性**（破坏防枚举）；② 绕过失败计数与锁定；③ 无 auth_failed
    留痕。修正后必须与口令错误走同一路径。
    """

    def test_镜像账号本地口令认证按口令错误处理(self):
        from finguard.identity.models import CredentialsError, Principal
        store = LocalIdentityProvider(":memory:")
        principal = Principal(
            account_id="FG-IDP-MIRROR", display_name="镜像账号（测试）",
            role="内控合规审查岗", authority_level=2,
            authorized_case_types=("corp_credit_review",))
        store.open_session_for(principal, device_fingerprint="d1", ip="127.0.0.1")
        with self.assertRaises(CredentialsError):
            store.authenticate("FG-IDP-MIRROR", "any-password",
                               device_fingerprint="d1", ip="127.0.0.1")
        # 失败计数照常累加——锁定保护不被绕过
        row = store._conn.execute(
            "SELECT failed_attempts FROM accounts WHERE account_id=?",
            ("FG-IDP-MIRROR",)).fetchone()
        self.assertEqual(int(row["failed_attempts"]), 1)
        # 留痕照常写（auth_events 表）
        audit = store._conn.execute(
            "SELECT COUNT(*) AS n FROM auth_events"
            " WHERE account_id=? AND event='auth_failed'",
            ("FG-IDP-MIRROR",)).fetchone()
        self.assertEqual(int(audit["n"]), 1)


if __name__ == "__main__":
    unittest.main()
