# -*- coding: utf-8 -*-
"""切片 9.3-b：身份接进 API（登录 / 会话 / 登出 / 签核令牌）。

**这一组锁的是「接线」纪律**：

    · 写端点必须**带会话**，未认证 401、无内容读权限 403；
    · 登录响应体**不含凭证**（凭证只进 HttpOnly Cookie）；
    · 契约不许漂移：每个端点的必填字段都必须在响应里；
    · 未接入身份服务时，既有只读行为**一点不变**（回归保护）。
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import unittest

from finguard.api.contracts import ROUTES, route_for
from finguard.api.server import ApiApp, session_token_from_headers
from finguard.identity import LocalIdentityProvider
from finguard.storage.persistence import Repository

CASE_TYPE = "corp_credit_review"


class ApiIdentityFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="finguard-api-id-")
        self.identity = LocalIdentityProvider(
            os.path.join(self.tmp, "identity.db"))
        self.identity.create_account(
            "FG-U2", "合规岗口令-2026", display_name="合规员甲",
            role="内控合规审查岗", authorized_case_types=(CASE_TYPE,))
        self.identity.create_account(
            "FG-L7", "运维岗口令-2026", display_name="运维员丁",
            role="运维/系统管理员", authorized_case_types=())
        self.repo = Repository(":memory:")
        self.app = ApiApp(self.repo, identity=self.identity, require_auth=True)

    def tearDown(self):
        self.identity.close()
        self.repo.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self, account_id="FG-U2", password="合规岗口令-2026", device="device-1"):
        status, payload = self.app.handle("POST", "/api/session", {}, {
            "account_id": account_id, "password": password,
            "device_fingerprint": device})
        token = payload.pop("_session_token", "") if isinstance(payload, dict) else ""
        return status, payload, token

    def _auth(self, token):
        return {"cookie": "finguard_session=%s" % token}


class TestSessionEndpoints(ApiIdentityFixture):
    def test_登录成功返回主体信息(self):
        status, payload, token = self._login()
        self.assertEqual(status, 200)
        self.assertEqual(payload["account_id"], "FG-U2")
        self.assertEqual(payload["role"], "内控合规审查岗")
        self.assertTrue(payload["session_id"])
        self.assertTrue(token)

    def test_会话下发可签核闸门_来自服务端权限矩阵(self):
        """前端不再自己猜岗位——可签核闸门由服务端按 PRD 9.4 矩阵下发。"""
        status, payload, token = self._login()
        self.assertEqual(payload["sign_gates"], ["GATE-A"])

    def test_无签核权的岗位拿不到闸门(self):
        _, payload, _ = self._login("FG-L7", "运维岗口令-2026")
        self.assertEqual(payload["sign_gates"], [])

    def test_登录响应体不含凭证(self):
        status, payload, token = self._login()
        self.assertNotIn("password", payload)
        self.assertNotIn("合规岗口令-2026", str(payload))
        self.assertNotIn(token, str(payload))

    def test_口令错误返回401且文案不区分账号(self):
        s1, p1, _ = self._login(password="错口令-0000")
        s2, p2, _ = self._login(account_id="不存在的账号", password="错口令-0000")
        self.assertEqual(s1, 401)
        self.assertEqual(s2, 401)
        self.assertEqual(p1["error"], p2["error"])

    def test_缺必填请求体字段返回400(self):
        status, payload = self.app.handle("POST", "/api/session", {}, {"account_id": "FG-U2"})
        self.assertEqual(status, 400)
        self.assertIn("password", payload["error"])

    def test_未接入身份服务时登录返回503(self):
        app = ApiApp(Repository(":memory:"))
        status, payload = app.handle("POST", "/api/session", {},
                                     {"account_id": "a", "password": "b"})
        self.assertEqual(status, 503)

    def test_登出后会话失效(self):
        status, payload, token = self._login()
        self.assertEqual(status, 200)
        s, p = self.app.handle("DELETE", "/api/session", {}, {}, self._auth(token))
        self.assertEqual(s, 200)
        self.assertTrue(p["revoked"])
        s, p = self.app.handle("GET", "/api/session", {}, {}, self._auth(token))
        self.assertEqual(s, 401)


class TestAuthEnforcement(ApiIdentityFixture):
    def test_业务端点未带会话返回401(self):
        status, payload = self.app.handle("GET", "/api/cases")
        self.assertEqual(status, 401)
        self.assertIn("未认证", payload["error"])

    def test_带有效会话可读业务端点(self):
        _, _, token = self._login()
        status, payload = self.app.handle("GET", "/api/cases", {}, {}, self._auth(token))
        self.assertEqual(status, 200)
        self.assertIn("cases", payload)

    def test_探活端点不要求会话(self):
        """容器健康检查不能被鉴权挡住。"""
        status, payload = self.app.handle("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")

    def test_运维岗无内容读权限返回403(self):
        _, _, token = self._login("FG-L7", "运维岗口令-2026")
        status, payload = self.app.handle("GET", "/api/cases", {}, {}, self._auth(token))
        self.assertEqual(status, 403)
        self.assertIn("无内容读取权限", payload["error"])

    def test_撤销后旧会话立即失效(self):
        _, _, token = self._login()
        self.identity.revoke_session(token)
        status, _ = self.app.handle("GET", "/api/cases", {}, {}, self._auth(token))
        self.assertEqual(status, 401)

    def test_未接入身份服务时既有只读行为不变(self):
        app = ApiApp(Repository(":memory:"))
        status, payload = app.handle("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")


class TestSignTokenEndpoint(ApiIdentityFixture):
    def test_申请签核令牌需会话(self):
        status, payload = self.app.handle("POST", "/api/session/sign-token", {}, {
            "case_id": "FG-2026-0001", "case_type": CASE_TYPE, "gate_id": "GATE-A"})
        self.assertEqual(status, 401)

    def test_有权主体可申请令牌(self):
        _, _, token = self._login()
        status, payload = self.app.handle("POST", "/api/session/sign-token", {}, {
            "case_id": "FG-2026-0001", "case_type": CASE_TYPE, "gate_id": "GATE-A"},
            self._auth(token))
        self.assertEqual(status, 200)
        self.assertTrue(payload["token"])
        self.assertEqual(payload["gate_id"], "GATE-A")

    def test_无权岗位申请令牌返回403(self):
        """运维岗既不能读内容，也不能签核。"""
        _, _, token = self._login("FG-L7", "运维岗口令-2026")
        status, payload = self.app.handle("POST", "/api/session/sign-token", {}, {
            "case_id": "FG-2026-0001", "case_type": CASE_TYPE, "gate_id": "GATE-A"},
            self._auth(token))
        self.assertEqual(status, 403)

    def test_缺请求体字段返回400(self):
        _, _, token = self._login()
        status, payload = self.app.handle("POST", "/api/session/sign-token", {},
                                          {"case_id": "FG-2026-0001"},
                                          self._auth(token))
        self.assertEqual(status, 400)


class TestContractAndHeaders(unittest.TestCase):
    def test_会话端点都在契约里且有必填字段(self):
        for method, path in (("POST", "/api/session"), ("GET", "/api/session"),
                             ("DELETE", "/api/session"),
                             ("POST", "/api/session/sign-token")):
            route = route_for(method, path)
            self.assertIsNotNone(route, "%s %s 不在契约里" % (method, path))
            self.assertTrue(route.response, "%s 缺响应字段声明" % path)

    def test_写端点声明了必填请求体字段(self):
        for method, path in (("POST", "/api/session"),
                             ("POST", "/api/session/sign-token")):
            route = route_for(method, path)
            required = [f.name for f in route.body if f.required]
            self.assertTrue(required, "%s 没有任何必填请求体字段" % path)

    def test_契约路由无重复(self):
        keys = [(r.method, r.path) for r in ROUTES]
        self.assertEqual(len(keys), len(set(keys)))

    def test_会话令牌可从Cookie或Bearer取(self):
        self.assertEqual(
            session_token_from_headers({"cookie": "a=1; finguard_session=abc"}), "abc")
        self.assertEqual(
            session_token_from_headers({"authorization": "Bearer xyz"}), "xyz")
        self.assertEqual(session_token_from_headers({}), "")
        self.assertEqual(session_token_from_headers(None), "")


if __name__ == "__main__":
    unittest.main()


class TestHttpLayer(unittest.TestCase):
    """真起一个 HTTP 服务，走 Cookie / POST / DELETE 全链。"""

    def setUp(self):
        import threading
        import urllib.error
        import urllib.request
        from finguard.api.server import make_server

        self.urllib = urllib
        tmp = tempfile.mkdtemp(prefix="finguard-http-id-")
        self.tmp = tmp
        self.identity = LocalIdentityProvider(os.path.join(tmp, "identity.db"))
        self.identity.create_account(
            "FG-U2", "合规岗口令-2026", display_name="合规员甲",
            role="内控合规审查岗", authorized_case_types=(CASE_TYPE,))
        self.app = ApiApp(Repository(":memory:"), identity=self.identity,
                          require_auth=True)
        self.server = make_server(self.app, host="127.0.0.1", port=0)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever,
                                       kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.identity.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _request(self, method, path, body=None, cookie=None):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if cookie:
            headers["Cookie"] = cookie
        req = self.urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with self.urllib.request.urlopen(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), resp.headers
        except self.urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8")), exc.headers

    def test_登录下发HttpOnlyCookie且响应体不含凭证(self):
        status, payload, headers = self._request("POST", "/api/session", {
            "account_id": "FG-U2", "password": "合规岗口令-2026",
            "device_fingerprint": "device-1"})
        self.assertEqual(status, 200)
        cookie = headers.get("Set-Cookie", "")
        self.assertIn("finguard_session=", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertNotIn("合规岗口令-2026", json.dumps(payload, ensure_ascii=False))
        self.assertNotIn("session_token", payload)

    def test_带Cookie可访问业务端点(self):
        _, _, headers = self._request("POST", "/api/session", {
            "account_id": "FG-U2", "password": "合规岗口令-2026",
            "device_fingerprint": "device-1"})
        cookie = headers.get("Set-Cookie", "").split(";")[0]
        status, payload, _ = self._request("GET", "/api/cases", cookie=cookie)
        self.assertEqual(status, 200)
        self.assertIn("cases", payload)

    def test_无Cookie访问业务端点被拒(self):
        status, payload, _ = self._request("GET", "/api/cases")
        self.assertEqual(status, 401)

    def test_登出后Cookie失效(self):
        _, _, headers = self._request("POST", "/api/session", {
            "account_id": "FG-U2", "password": "合规岗口令-2026",
            "device_fingerprint": "device-1"})
        cookie = headers.get("Set-Cookie", "").split(";")[0]
        status, _, _ = self._request("DELETE", "/api/session", cookie=cookie)
        self.assertEqual(status, 200)
        status, _, _ = self._request("GET", "/api/cases", cookie=cookie)
        self.assertEqual(status, 401)

    def test_申请签核令牌并用令牌签核(self):
        """全链：登录 → 申请令牌 → 闸门签核（令牌一次性）。"""
        from finguard.agents.harness.gates import build_gates
        from finguard.identity import SignTokenVerifier

        _, _, headers = self._request("POST", "/api/session", {
            "account_id": "FG-U2", "password": "合规岗口令-2026",
            "device_fingerprint": "device-1"})
        cookie = headers.get("Set-Cookie", "").split(";")[0]
        status, payload, _ = self._request("POST", "/api/session/sign-token", {
            "case_id": "FG-2026-0001", "case_type": CASE_TYPE, "gate_id": "GATE-A"},
            cookie=cookie)
        self.assertEqual(status, 200)
        token = payload["token"]

        gates = build_gates()
        gate = gates["GATE-A"]
        gate.open("2026-11-29T09:00:00")
        principal = self.identity.verify_session(cookie.split("=", 1)[1])
        verifier = SignTokenVerifier(self.identity)
        gate.sign(principal.to_signer(), "2026-11-29T09:00:00",
                  case_type=CASE_TYPE, verifier=verifier, sign_token=token,
                  case_id="FG-2026-0001")
        self.assertEqual(gate.signed_by, "FG-U2")
        self.assertTrue(gate.signed_with_identity_token)


class TestStaticHosting(unittest.TestCase):
    """同源静态托管：登录页要 fetch("/api/session") 并带 HttpOnly Cookie，
    跨源拿不到会话，登录就是假的。"""

    @classmethod
    def setUpClass(cls):
        import threading
        from finguard.api.server import make_server
        cls.root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        cls.web = os.path.join(cls.root, "web")
        cls.identity = LocalIdentityProvider(":memory:")
        cls.app = ApiApp(Repository(":memory:"), identity=cls.identity,
                         require_auth=True)
        cls.server = make_server(cls.app, host="127.0.0.1", port=0,
                                 static_dir=cls.web)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever,
                                      kwargs={"poll_interval": 0.05}, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.identity.close()

    def _get(self, path):
        import urllib.error
        import urllib.request
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                return resp.status, resp.read().decode("utf-8", errors="replace"), resp.headers
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read().decode("utf-8", errors="replace"), exc.headers

    def test_根路径返回首页(self):
        status, body, headers = self._get("/")
        self.assertEqual(status, 200)
        self.assertIn("<html", body)
        self.assertIn("text/html", headers.get("Content-Type", ""))

    def test_登录页可访问且调用真实登录接口(self):
        status, body, _ = self._get("/login.html")
        self.assertEqual(status, 200)
        self.assertIn("login-form", body)
        self.assertIn("/api/session", body, "登录页应调用真实登录接口")

    def test_静态资源可访问(self):
        status, body, _ = self._get("/assets/app.js")
        self.assertEqual(status, 200)
        self.assertIn("fetchSession", body)

    def test_路径穿越被拒(self):
        status, _, _ = self._get("/../app.py")
        self.assertIn(status, (403, 404), "目录穿越必须被拒")

    def test_API端点仍走API(self):
        status, body, _ = self._get("/api/health")
        self.assertEqual(status, 200)
        self.assertIn("ok", body)
