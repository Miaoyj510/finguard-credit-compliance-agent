# -*- coding: utf-8 -*-
"""切片 9.7-B：签核动作落库与第五层可查。

**这一组守的是「签核痕迹不许丢」**：

    · 签核后第五层（L5）里能查到签核人 / 时间 / 设备 / IP / **身份是否经服务端校验**；
    · 没签的闸门在第五层里 state=NOT_REACHED（**不伪造**）；
    · 签核动作进事件日志（gate_signed + identity_verified）；
    · 只读 API 读第五层要会话（未带 → 401）。
"""
from __future__ import annotations

import os
import unittest
from datetime import date

from finguard.agents.harness.orchestrator import Harness
from finguard.api.server import ApiApp
from finguard.domain.case import TripleKey
from finguard.domain.case_state import CaseFile
from finguard.identity import LocalIdentityProvider, SignTokenVerifier
from finguard.services.case_dossier import persist_case, signatures_layer
from finguard.storage.dossier import DossierLayer
from finguard.storage.persistence import Repository, SqliteEventLog

CASE_ID = "FG-TEST-0001"
NOW = "2026-11-29T10:00:00"


class CaseDossierFixture(unittest.TestCase):
    def setUp(self):
        self.repository = Repository(":memory:")
        self.event_log = SqliteEventLog(self.repository)
        self.identity = LocalIdentityProvider(":memory:")
        self.identity.create_account(
            "FG-U2", "Demo-GATEA-2026", display_name="合规员甲",
            role="内控合规审查岗", authorized_case_types=("corp_credit_review",))
        self.principal = self.identity.authenticate(
            "FG-U2", "Demo-GATEA-2026",
            device_fingerprint="dev-test", ip="127.0.0.1").principal
        self.case = CaseFile(
            case_id=CASE_ID,
            triple_key=TripleKey(date(2026, 10, 28), "小额经营贷", "二级分行"),
            case_type="corp_credit_review")

    def _sign(self, harness):
        token = self.identity.authorize_sign(
            self.principal, case_id=CASE_ID, case_type="corp_credit_review",
            gate_id="GATE-A", action="签核")
        harness.sign_gate("GATE-A", signer=self.principal.to_signer(),
                          note="测试签核", sign_token=token.token,
                          verifier=SignTokenVerifier(self.identity),
                          case_id=CASE_ID)


class TestPersistCase(CaseDossierFixture):
    def test_落库后第五层可查签核留痕(self):
        harness = Harness(self.case, clock=lambda: NOW)
        harness.auto_advance()
        self._sign(harness)
        self.repository.save_case(
            CASE_ID, case_type=self.case.case_type, product_type="小额经营贷",
            org_level="二级分行", business_date="2026-10-28",
            stage=self.case.stage.value, payload={})
        summary = persist_case(self.repository, self.case,
                               stage_trail=[self.case.stage.value])
        self.assertIn(DossierLayer.L5.value, summary["layers_written"])

        dossier = self.repository.load_dossier(CASE_ID)
        layer = next(l for l in dossier.layers() if l.layer is DossierLayer.L5)
        gate = layer.payload["gates"]["GATE-A"]
        self.assertEqual(gate["signed_by"], "FG-U2")
        self.assertEqual(gate["signed_role"], "内控合规审查岗")
        self.assertTrue(gate["signed_at"])
        self.assertEqual(gate["device_fingerprint"], "dev-test")
        self.assertEqual(gate["ip"], "127.0.0.1")
        self.assertTrue(gate["signed_with_identity_token"],
                        "带令牌签核必须记「身份已核验」")

    def test_未签的闸门如实记未到达(self):
        harness = Harness(self.case, clock=lambda: NOW)
        harness.auto_advance()
        self.repository.save_case(
            CASE_ID, case_type=self.case.case_type, product_type="小额经营贷",
            org_level="二级分行", business_date="2026-10-28",
            stage=self.case.stage.value, payload={})
        persist_case(self.repository, self.case)
        dossier = self.repository.load_dossier(CASE_ID)
        layer = next(l for l in dossier.layers() if l.layer is DossierLayer.L5)
        for gate_id in ("GATE-B", "GATE-C"):
            self.assertEqual(layer.payload["gates"][gate_id]["state"], "NOT_REACHED")
            self.assertIsNone(layer.payload["gates"][gate_id]["signed_by"])

    def test_签核动作进事件日志且带身份核验标志(self):
        harness = Harness(self.case, clock=lambda: NOW)
        harness.auto_advance()
        self._sign(harness)
        self.repository.save_case(
            CASE_ID, case_type=self.case.case_type, product_type="小额经营贷",
            org_level="二级分行", business_date="2026-10-28",
            stage=self.case.stage.value, payload={})
        for event in harness.events:
            self.event_log.append(event["case_id"], event["kind"],
                                  event.get("detail") or {})
        kinds = [e.kind for e in self.event_log.events()]
        self.assertIn("gate_signed", kinds)
        signed = [e for e in self.event_log.events() if e.kind == "gate_signed"][0]
        self.assertTrue(signed.payload.get("identity_verified"))
        self.assertTrue(self.event_log.verify().ok)


class TestSignaturesEndpoint(CaseDossierFixture):
    def test_未带会话读第五层被拒(self):
        harness = Harness(self.case, clock=lambda: NOW)
        harness.auto_advance()
        self._sign(harness)
        self.repository.save_case(
            CASE_ID, case_type=self.case.case_type, product_type="小额经营贷",
            org_level="二级分行", business_date="2026-10-28",
            stage=self.case.stage.value, payload={})
        persist_case(self.repository, self.case)
        app = ApiApp(self.repository, event_log=self.event_log,
                     identity=self.identity, require_auth=True)
        status, payload = app.handle("GET", "/api/cases/%s/signatures" % CASE_ID)
        self.assertEqual(status, 401)

    def test_带会话读第五层返回签核留痕(self):
        harness = Harness(self.case, clock=lambda: NOW)
        harness.auto_advance()
        self._sign(harness)
        self.repository.save_case(
            CASE_ID, case_type=self.case.case_type, product_type="小额经营贷",
            org_level="二级分行", business_date="2026-10-28",
            stage=self.case.stage.value, payload={})
        persist_case(self.repository, self.case)
        app = ApiApp(self.repository, event_log=self.event_log,
                     identity=self.identity, require_auth=True)
        session = self.identity.authenticate(
            "FG-U2", "Demo-GATEA-2026", device_fingerprint="dev-test", ip="127.0.0.1")
        status, payload = app.handle(
            "GET", "/api/cases/%s/signatures" % CASE_ID,
            headers={"cookie": "finguard_session=%s" % session.session_token})
        self.assertEqual(status, 200)
        self.assertEqual(payload["identity_verified"], 1)
        self.assertEqual(payload["identity_unverified"], 0)
        self.assertEqual(payload["gates"]["GATE-A"]["signed_by"], "FG-U2")


if __name__ == "__main__":
    unittest.main()
