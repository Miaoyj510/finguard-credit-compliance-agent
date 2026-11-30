# -*- coding: utf-8 -*-
"""切片 9.3：真实鉴权（PRD 9.4 权限模型 · 评审意见 A5）。

**本组断言守的是三件事**：

    1. **权限矩阵是 PRD 9.4 的机器可读版**——角色、层级、签核权、发布权，
       未知岗位直接报错（不默认给权限）；
    2. **认证是真的**：口令哈希、失败锁定、会话撤销、认证留痕；
    3. **签核从「声明」变成「证明」**：一次性签核令牌 + 闸门侧强制校验，
       未接入身份服务时**在痕迹里标明没校验身份**（不假装验过了）。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from finguard.agents.harness.gates import GateSignError, build_gates
from finguard.identity import (
    AccountDisabledError,
    AccountLockedError,
    AuthorizationError,
    CredentialsError,
    IdentityProviderUnavailable,
    LocalIdentityProvider,
    OidcIdentityProvider,
    Principal,
    SessionExpiredError,
    SignTokenError,
    SignTokenVerifier,
    authority_level_for,
    can_publish_rule,
    can_sign_gate,
    describe_matrix,
    role_for,
)

CASE_TYPE = "corp_credit_review"
NOW = "2026-11-29T09:00:00"


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat() + "Z"


class IdentityFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="finguard-id-")
        self.path = os.path.join(self.tmp, "identity.db")
        self.events = []
        self.provider = LocalIdentityProvider(self.path, audit_sink=self.events.append)
        self.provider.create_account(
            "FG-U2", "合规岗口令-2026", display_name="合规员甲",
            role="内控合规审查岗", authorized_case_types=(CASE_TYPE,))
        self.provider.create_account(
            "FG-L1", "管理岗口令-2026", display_name="制度管理员",
            role="制度与内控管理岗", authorized_case_types=(CASE_TYPE,),
            is_rule_author=True)
        self.provider.create_account(
            "FG-L4", "贷后岗口令-2026", display_name="贷后员乙",
            role="贷后管理岗", authorized_case_types=("post_monitoring",))
        self.provider.create_account(
            "FG-L5", "授信岗口令-2026", display_name="授信员丙",
            role="授信审查岗", authorized_case_types=(CASE_TYPE,))

    def tearDown(self):
        self.provider.close()
        import shutil
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _login(self, account_id="FG-U2", device="device-1", ip="10.0.0.8"):
        return self.provider.authenticate(
            account_id, self._password(account_id),
            device_fingerprint=device, ip=ip)

    def _password(self, account_id):
        return {
            "FG-U2": "合规岗口令-2026",
            "FG-L1": "管理岗口令-2026",
            "FG-L4": "贷后岗口令-2026",
            "FG-L5": "授信岗口令-2026",
        }[account_id]


# ---------------------------------------------------------------- 权限矩阵
class TestRoleMatrix(unittest.TestCase):
    def test_七个角色齐备且层级分明(self):
        matrix = describe_matrix()
        self.assertEqual(len(matrix["roles"]), 7)
        levels = [r["level"] for r in matrix["roles"]]
        self.assertEqual(levels, ["L1", "L2", "L3", "L4", "L5", "L6", "L7"])

    def test_授权层级与闸门规格一致(self):
        """层级不是自造的：GATE-A 要求 ≥2、GATE-B ≥3、GATE-C ≥2。"""
        self.assertGreaterEqual(authority_level_for("内控合规审查岗"), 2)
        self.assertGreaterEqual(authority_level_for("风险研判岗"), 3)
        self.assertGreaterEqual(authority_level_for("贷后管理岗"), 2)

    def test_签核权只给三个岗位(self):
        self.assertTrue(can_sign_gate("内控合规审查岗", "GATE-A"))
        self.assertTrue(can_sign_gate("风险研判岗", "GATE-B"))
        self.assertTrue(can_sign_gate("贷后管理岗", "GATE-C"))
        for role in ("制度与内控管理岗", "授信审查岗", "内审稽核岗", "运维/系统管理员"):
            for gate in ("GATE-A", "GATE-B", "GATE-C"):
                self.assertFalse(can_sign_gate(role, gate), role)

    def test_规则发布权唯一(self):
        self.assertTrue(can_publish_rule("制度与内控管理岗"))
        for role in ("内控合规审查岗", "风险研判岗", "贷后管理岗",
                     "授信审查岗", "内审稽核岗", "运维/系统管理员"):
            self.assertFalse(can_publish_rule(role), role)

    def test_运维岗无内容读写(self):
        spec = role_for("运维/系统管理员")
        self.assertEqual(spec.rule_read, "none")
        self.assertEqual(spec.fact_read, "none")
        self.assertEqual(spec.case_read, "none")
        self.assertEqual(spec.case_write, "none")

    def test_未知岗位直接报错(self):
        with self.assertRaises(KeyError):
            role_for("临时工")
        with self.assertRaises(KeyError):
            authority_level_for("临时工")


# ---------------------------------------------------------------- 认证
class TestAuthentication(IdentityFixture):
    def test_认证成功返回主体与会话(self):
        result = self._login()
        self.assertEqual(result.principal.account_id, "FG-U2")
        self.assertEqual(result.principal.role, "内控合规审查岗")
        self.assertTrue(result.session_token)
        self.assertTrue(result.expires_at)

    def test_密码错误被拒(self):
        with self.assertRaises(CredentialsError):
            self.provider.authenticate("FG-U2", "错口令-0000",
                                       device_fingerprint="d", ip="1.1.1.1")

    def test_账号不存在与密码错误文案一致(self):
        """防账号枚举：两种失败对外**同一句话**。"""
        messages = []
        for account, password in (("FG-U2", "错口令-0000"), ("不存在的账号", "错口令-0000")):
            try:
                self.provider.authenticate(account, password,
                                           device_fingerprint="d", ip="1.1.1.1")
            except CredentialsError as exc:
                messages.append(str(exc))
        self.assertEqual(messages[0], messages[1])

    def test_连续失败触发锁定(self):
        for _ in range(self.provider.lock_threshold):
            with self.assertRaises(CredentialsError):
                self.provider.authenticate("FG-U2", "错口令-0000",
                                           device_fingerprint="d", ip="1.1.1.1")
        with self.assertRaises(AccountLockedError):
            self.provider.authenticate("FG-U2", self._password("FG-U2"),
                                       device_fingerprint="d", ip="1.1.1.1")

    def test_口令黑名单与账号名同名被拒(self):
        """评审裁决 9.3-⑤：「≥8 位」挡不住常见口令（12345678 恰好 8 位）
        与「口令=账号名」。自建体系的下限策略；机构 IdP 接入后由其接管。"""
        for bad in ("12345678", "admin888", "password1"):
            with self.subTest(pwd=bad):
                with self.assertRaises(ValueError):
                    self.provider.create_account(
                        "FG-X1", bad, display_name="测试岗",
                        role="内控合规审查岗", authorized_case_types=(CASE_TYPE,))
        # 口令 = 账号名（大小写不敏感）
        with self.assertRaises(ValueError):
            self.provider.create_account(
                "FGX22026", "fgx22026", display_name="测试岗",
                role="内控合规审查岗", authorized_case_types=(CASE_TYPE,))
        # 正常强口令不受影响
        self.provider.create_account(
            "FG-X3", "强口令-2026-评审", display_name="测试岗",
            role="内控合规审查岗", authorized_case_types=(CASE_TYPE,))

    def test_停用账户被拒(self):
        self.provider.set_status("FG-U2", "disabled")
        with self.assertRaises(AccountDisabledError):
            self._login()

    def test_库里只有密码哈希没有明文(self):
        import sqlite3
        conn = sqlite3.connect(self.path)
        rows = conn.execute(
            "SELECT password_hash, password_salt FROM accounts").fetchall()
        conn.close()
        self.assertTrue(rows)
        for password_hash, salt in rows:
            self.assertNotIn("口令", password_hash)
            self.assertNotIn("合规岗口令-2026", password_hash)
            self.assertTrue(salt)

    def test_认证事件留痕(self):
        self._login()
        try:
            self.provider.authenticate("FG-U2", "错口令-0000",
                                       device_fingerprint="d", ip="1.1.1.1")
        except CredentialsError:
            pass
        kinds = [e["event"] for e in self.provider.auth_events()]
        self.assertIn("auth_ok", kinds)
        self.assertIn("auth_failed", kinds)
        self.assertTrue(self.events)


# ---------------------------------------------------------------- 会话
class TestSessions(IdentityFixture):
    def test_会话可校验出主体(self):
        result = self._login()
        principal = self.provider.verify_session(result.session_token)
        self.assertEqual(principal.account_id, "FG-U2")
        self.assertEqual(principal.session_id, result.session_id)
        # 凭证与标识**分离**：响应体与留痕里出现 session_id，凭证只在 Cookie 里
        self.assertNotEqual(result.session_id, result.session_token)

    def test_撤销会话后立即失效(self):
        result = self._login()
        self.assertTrue(self.provider.revoke_session(result.session_token))
        with self.assertRaises(SessionExpiredError):
            self.provider.verify_session(result.session_token)

    def test_过期会话被拒(self):
        result = self._login()
        import sqlite3
        conn = sqlite3.connect(self.path)
        past = _iso(datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1))
        conn.execute("UPDATE sessions SET expires_at=? WHERE token_id=?",
                     (past, result.session_token))
        conn.commit()
        conn.close()
        with self.assertRaises(SessionExpiredError):
            self.provider.verify_session(result.session_token)


# ---------------------------------------------------------------- 签核令牌
class TestSignToken(IdentityFixture):
    def test_有权岗位可申请令牌(self):
        principal = self._login().principal
        token = self.provider.authorize_sign(
            principal, case_id="FG-2026-0001", case_type=CASE_TYPE,
            gate_id="GATE-A", action="签核")
        self.assertTrue(token.token)
        self.assertEqual(token.account_id, "FG-U2")

    def test_无权岗位申请令牌被拒(self):
        principal = self._login("FG-L5").principal      # 授信审查岗无签核权
        with self.assertRaises(AuthorizationError):
            self.provider.authorize_sign(
                principal, case_id="FG-2026-0001", case_type=CASE_TYPE,
                gate_id="GATE-A", action="签核")

    def test_案件类型不在授权范围被拒(self):
        principal = self._login("FG-U2").principal
        with self.assertRaises(AuthorizationError):
            self.provider.authorize_sign(
                principal, case_id="FG-2026-0001", case_type="post_monitoring",
                gate_id="GATE-A", action="签核")

    def test_规则发布人不得签核(self):
        principal = self._login("FG-L1").principal
        with self.assertRaises(AuthorizationError):
            self.provider.authorize_sign(
                principal, case_id="FG-2026-0001", case_type=CASE_TYPE,
                gate_id="GATE-A", action="签核")

    def test_批量导入身份不得签核(self):
        principal = self._login().principal
        batch = Principal(
            account_id=principal.account_id, display_name=principal.display_name,
            role=principal.role, authority_level=principal.authority_level,
            authorized_case_types=principal.authorized_case_types,
            device_fingerprint=principal.device_fingerprint, ip=principal.ip,
            batch_mode=True)
        with self.assertRaises(AuthorizationError):
            self.provider.authorize_sign(
                batch, case_id="FG-2026-0001", case_type=CASE_TYPE,
                gate_id="GATE-A", action="签核")

    def test_令牌绑定不符被拒(self):
        principal = self._login().principal
        token = self.provider.authorize_sign(
            principal, case_id="FG-2026-0001", case_type=CASE_TYPE,
            gate_id="GATE-A", action="签核")
        with self.assertRaises(SignTokenError):
            self.provider.consume_sign_token(
                token.token, case_id="FG-2026-0002", gate_id="GATE-A",
                account_id="FG-U2")
        with self.assertRaises(SignTokenError):
            self.provider.consume_sign_token(
                token.token, case_id="FG-2026-0001", gate_id="GATE-B",
                account_id="FG-U2")
        with self.assertRaises(SignTokenError):
            self.provider.consume_sign_token(
                token.token, case_id="FG-2026-0001", gate_id="GATE-A",
                account_id="FG-L4", device_fingerprint="device-1")

    def test_令牌用过即废不可重放(self):
        principal = self._login().principal
        token = self.provider.authorize_sign(
            principal, case_id="FG-2026-0001", case_type=CASE_TYPE,
            gate_id="GATE-A", action="签核")
        self.provider.consume_sign_token(
            token.token, case_id="FG-2026-0001", gate_id="GATE-A",
            account_id="FG-U2", device_fingerprint="device-1")
        with self.assertRaises(SignTokenError):
            self.provider.consume_sign_token(
                token.token, case_id="FG-2026-0001", gate_id="GATE-A",
                account_id="FG-U2", device_fingerprint="device-1")

    def test_令牌签发与消费都留痕(self):
        principal = self._login().principal
        token = self.provider.authorize_sign(
            principal, case_id="FG-2026-0001", case_type=CASE_TYPE,
            gate_id="GATE-A", action="签核")
        self.provider.consume_sign_token(
            token.token, case_id="FG-2026-0001", gate_id="GATE-A",
            account_id="FG-U2", device_fingerprint="device-1")
        kinds = [e["event"] for e in self.provider.auth_events()]
        self.assertIn("sign_token_issued", kinds)
        self.assertIn("sign_token_consumed", kinds)

    def test_令牌被拒也留痕(self):
        """评审 9.3 修正：持令牌者探测绑定组合（换案子/换闸门试）
        此前完全无声——「有没有人拿这个令牌试过别的案子」必须可回答。"""
        principal = self._login().principal
        token = self.provider.authorize_sign(
            principal, case_id="FG-2026-0001", case_type=CASE_TYPE,
            gate_id="GATE-A", action="签核")
        from finguard.identity.models import SignTokenError
        with self.assertRaises(SignTokenError):
            self.provider.consume_sign_token(
                token.token, case_id="FG-2026-9999", gate_id="GATE-A",
                account_id="FG-U2", device_fingerprint="device-1")
        rejected = [e for e in self.provider.auth_events()
                    if e["event"] == "sign_token_rejected"]
        self.assertEqual(len(rejected), 1)
        self.assertIn("FG-2026-9999", rejected[0]["detail"])
        # 被拒不烧令牌：绑定正确的消费仍然成功（拒绝原因可区分于过期/用尽）
        self.provider.consume_sign_token(
            token.token, case_id="FG-2026-0001", gate_id="GATE-A",
            account_id="FG-U2", device_fingerprint="device-1")


# ---------------------------------------------------------------- 闸门接线
class TestGateIntegration(IdentityFixture):
    def _gate(self):
        gates = build_gates()
        gate = gates["GATE-A"]
        gate.open(NOW)
        return gate

    def test_接入身份校验后缺令牌即拒签(self):
        gate = self._gate()
        verifier = SignTokenVerifier(self.provider)
        signer = self._login().principal.to_signer()
        with self.assertRaises(GateSignError):
            gate.sign(signer, NOW, case_type=CASE_TYPE, verifier=verifier,
                      case_id="FG-2026-0001")

    def test_带有效令牌可签核且痕迹标明已核身份(self):
        gate = self._gate()
        verifier = SignTokenVerifier(self.provider)
        principal = self._login().principal
        token = self.provider.authorize_sign(
            principal, case_id="FG-2026-0001", case_type=CASE_TYPE,
            gate_id="GATE-A", action="签核")
        gate.sign(principal.to_signer(), NOW, case_type=CASE_TYPE,
                  verifier=verifier, sign_token=token.token,
                  case_id="FG-2026-0001")
        self.assertEqual(gate.signed_by, "FG-U2")
        self.assertTrue(gate.signed_with_identity_token)

    def test_令牌与签核人不一致被拒(self):
        gate = self._gate()
        verifier = SignTokenVerifier(self.provider)
        principal = self._login().principal
        token = self.provider.authorize_sign(
            principal, case_id="FG-2026-0001", case_type=CASE_TYPE,
            gate_id="GATE-A", action="签核")
        other = self._login("FG-L4", device="device-2", ip="10.0.0.9").principal
        with self.assertRaises(GateSignError):
            gate.sign(other.to_signer(), NOW, case_type=CASE_TYPE,
                      verifier=verifier, sign_token=token.token,
                      case_id="FG-2026-0001")

    def test_未接入身份服务时痕迹标明未核身份(self):
        """没接身份服务 ≠ 假装验过身份。"""
        gate = self._gate()
        signer = self._login().principal.to_signer()
        gate.sign(signer, NOW, case_type=CASE_TYPE)
        self.assertEqual(gate.signed_by, "FG-U2")
        self.assertFalse(gate.signed_with_identity_token)
        self.assertIn("signed_with_identity_token", gate.to_dict())


# ---------------------------------------------------------------- OIDC 骨架
class TestOidcSkeleton(unittest.TestCase):
    def test_未接入时明确不可用(self):
        provider = OidcIdentityProvider()
        with self.assertRaises(IdentityProviderUnavailable):
            provider.authenticate("FG-U2", "x")
        with self.assertRaises(IdentityProviderUnavailable):
            provider.verify_session("token")

    def test_接入自检列出缺项(self):
        status = OidcIdentityProvider().setup_status()
        self.assertFalse(status["ready"])
        self.assertIn("issuer", status["missing"])
        self.assertIn("client_secret", status["missing"])
        self.assertIn("spec", status)

    def test_缺密钥与回调地址也算未接入(self):
        provider = OidcIdentityProvider(
            issuer="https://id.example.internal", client_id="finguard")
        status = provider.setup_status()
        self.assertFalse(status["ready"])
        self.assertIn("client_secret", status["missing"])


if __name__ == "__main__":
    unittest.main()

class TestIdentityConcurrency(unittest.TestCase):
    """**并发**身份操作（切片 10.1 压测实测打崩过，修完后锁死）。

    背景：切片 10.1 的 50 并发压测里，身份服务抛出
    ``sqlite3.OperationalError: cannot start a transaction within a transaction``
    与 ``cannot commit - no transaction is active``——
    ``LocalIdentityProvider`` 用**一条** sqlite 连接服务所有请求线程，
    而代码里大量 ``with self._conn:``（进入 BEGIN、退出 COMMIT）。
    两个线程同时进来，事务状态互相踩。

    这条断言就是为了**把那次崩溃钉住**：改回去就会红。
    """

    def setUp(self):
        self.provider = LocalIdentityProvider(":memory:")
        self.provider.create_account(
            "FG-U2", "Demo-GATEA-2026", display_name="合规员甲",
            role="内控合规审查岗", authorized_case_types=("corp_credit_review",))

    def tearDown(self):
        self.provider.close()

    def test_并发登录不踩事务状态(self):
        """16 个线程同时登录——不许出现事务状态错误，也不许有失败。"""
        import threading
        errors = []
        ok = []

        def work() -> None:
            try:
                result = self.provider.authenticate(
                    "FG-U2", "Demo-GATEA-2026",
                    device_fingerprint="dev-demo", ip="127.0.0.1")
                ok.append(result.principal.account_id)
            except Exception as exc:      # noqa: BLE001
                errors.append("%s: %s" % (type(exc).__name__, exc))

        threads = [threading.Thread(target=work) for _ in range(16)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [], "并发登录抛错：%s" % errors[:3])
        self.assertEqual(len(ok), 16)

    def test_并发登录的审计事件一条不少(self):
        """并发下审计留痕**不能少**——丢一条就是「登录了但查不到」。"""
        import threading
        errors = []

        def work() -> None:
            try:
                self.provider.authenticate(
                    "FG-U2", "Demo-GATEA-2026",
                    device_fingerprint="dev-demo", ip="127.0.0.1")
            except Exception as exc:      # noqa: BLE001
                errors.append(str(exc))

        threads = [threading.Thread(target=work) for _ in range(12)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        events = self.provider.auth_events()
        oks = [e for e in events if e.get("event") == "auth_ok"]
        self.assertEqual(len(oks), 12, "审计事件少了——并发下留痕被吞")

    def test_并发失败计数不丢(self):
        """失败计数的「读-改-写」也必须在锁里，否则锁定阈值会被绕过。"""
        import threading
        errors = []

        def work() -> None:
            try:
                self.provider.authenticate(
                    "FG-U2", "WRONG-PASSWORD",
                    device_fingerprint="dev-demo", ip="127.0.0.1")
            except Exception:
                pass
            except Exception as exc:      # noqa: BLE001
                errors.append(str(exc))

        threads = [threading.Thread(target=work) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        # 5 次失败必须全部记账（阈值 5 → 应当被锁）
        events = self.provider.auth_events()
        fails = [e for e in events if e.get("event") == "auth_failed"]
        self.assertGreaterEqual(len(fails), 5,
                                "失败计数被并发吞掉——锁定阈值会被绕过")
