# -*- coding: utf-8 -*-
"""切片 9.4：GATE-8 上线前提检查器 + 签核身份核验可查性 + Runbook。

**本组守三件事**：

    1. **检查器不许有永真断言**——注释里提到某个能力 ≠ 该能力存在
       （评审方在 persistence.py 里留过一句「那需要 HMAC 链密钥（FINGUARD_CHAIN_KEY）」，
        纯文本匹配会判出假阳性；这条断言就是钉死它）；
    2. **未评测 ≠ 达标**——人工项一律记「未评测」，不因「有人说好了」自动通过；
    3. **「多少签核没验过身份」必须能聚合出来**——留痕能查，才叫留痕。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import date

from finguard.agents.harness.gates import Signer
from finguard.agents.harness.orchestrator import Harness
from finguard.audit.identity_audit import count_identity_audit
from finguard.domain.case import TripleKey
from finguard.domain.case_state import CaseFile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECKER = os.path.join(ROOT, "scripts", "gate8_check.py")


def _load_checker():
    import importlib.util
    spec = importlib.util.spec_from_file_location("finguard_gate8", CHECKER)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gate8 = _load_checker()


class TestCheckerHonesty(unittest.TestCase):
    """检查器本身不许骗人。"""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="finguard-gate8-")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _write(self, name, text):
        path = os.path.join(self.tmp, name)
        with io.open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        return path

    def test_注释里提到能力不算达标(self):
        """永真断言回归：评审方在注释里提过 FINGUARD_CHAIN_KEY。"""
        path = self._write("a.py", '"""说明：这里将来需要 FINGUARD_CHAIN_KEY。"""\n'
                                   '# TODO: 用 getenv("FINGUARD_CHAIN_KEY") 参与哈希\n')
        outcome = gate8.check_item({
            "check": "file_contains",
            "params": {"file": path, "pattern": "getenv\\([^\\n]*FINGUARD_CHAIN_KEY"},
        })
        self.assertEqual(outcome["status"], gate8.STATUS_FAIL,
                         "注释里的提及被当成了已实现")

    def test_代码里真实现了才算达标(self):
        path = self._write("b.py", 'import os\n'
                                   'KEY = os.getenv("FINGUARD_CHAIN_KEY")\n')
        outcome = gate8.check_item({
            "check": "file_contains",
            "params": {"file": path, "pattern": "getenv\\([^\\n]*FINGUARD_CHAIN_KEY"},
        })
        self.assertEqual(outcome["status"], gate8.STATUS_OK)

    def test_文件不存在判未达标(self):
        outcome = gate8.check_item({
            "check": "file_contains",
            "params": {"file": os.path.join(self.tmp, "不存在.py"), "pattern": "x"},
        })
        self.assertEqual(outcome["status"], gate8.STATUS_FAIL)

    def test_人工项一律未评测(self):
        outcome = gate8.check_item({"check": "manual"})
        self.assertEqual(outcome["status"], gate8.STATUS_PENDING)

    def test_环境干净判达标(self):
        example = self._write(".env.example", "MINIMAX_API_KEY=\nFINGUARD_ENV=dev\n")
        outcome = gate8.check_item({
            "check": "env_clean",
            "params": {"gitignore": ".env", "example": example},
        })
        self.assertEqual(outcome["status"], gate8.STATUS_OK)

    def test_环境样例里有关键字值判未达标(self):
        example = self._write(".env.example", "MINIMAX_API_KEY=sk-abcdefghijklmnop\n")
        outcome = gate8.check_item({
            "check": "env_clean",
            "params": {"gitignore": ".env", "example": example},
        })
        self.assertEqual(outcome["status"], gate8.STATUS_FAIL)

    def test_章节缺失判未达标(self):
        path = self._write("runbook.md", "# 值班\n\n内容\n")
        outcome = gate8.check_item({
            "check": "file_sections",
            "params": {"file": path, "sections": ["值班", "告警分级"]},
        })
        self.assertEqual(outcome["status"], gate8.STATUS_FAIL)
        self.assertIn("告警分级", outcome["detail"])

    def test_禁止模式遇文件缺失不得判达标(self):
        """评审修正：`file_missing_pattern` 遇文件不存在返回「达标」
        （视为不含）是永真路径——目标被删/改名后该项永远绿灯。"""
        outcome = gate8.check_item({
            "check": "file_missing_pattern",
            "params": {"file": os.path.join(self.tmp, "已被改名.py"),
                       "pattern": "API_KEY"},
        })
        self.assertEqual(outcome["status"], gate8.STATUS_FAIL,
                         "文件都不存在，凭什么判「不含密钥 = 达标」？")

    def test_strict_未评测也不放行(self):
        """评审修正：--strict 只拦「未达标」的话，G8-15/16 落地后 CI 会在
        10 项外部证据仍欠着时变绿——未评测 ≠ 达标必须落到退出码上。"""
        cfg = self._write("pending.json", json.dumps({
            "gate": "T", "version": "t",
            "items": [{"id": "T-01", "group": "g", "requirement": "r",
                       "check": "manual", "basis": "[4]", "note": "n"}],
        }, ensure_ascii=False))
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate8.main(["--config", cfg, "--strict"]), 1,
                             "全部「未评测」时 strict 必须非零退出")

    def test_strict_全达标才绿灯(self):
        good = self._write("ok.py", 'import os\nKEY = os.getenv("X")\n')
        cfg = self._write("ok.json", json.dumps({
            "gate": "T", "version": "t",
            "items": [{"id": "T-01", "group": "g", "requirement": "r",
                       "check": "file_contains", "basis": "[4]",
                       "params": {"file": good, "pattern": "getenv"}}],
        }, ensure_ascii=False))
        import contextlib
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(gate8.main(["--config", cfg, "--strict"]), 0)


class TestPrerequisiteList(unittest.TestCase):
    def setUp(self):
        with io.open(os.path.join(ROOT, "config", "production_prerequisites.json"),
                     encoding="utf-8") as fh:
            self.config = json.load(fh)

    def test_清单结构合法(self):
        ids = [i["id"] for i in self.config["items"]]
        self.assertEqual(len(ids), len(set(ids)), "前提项编号重复")
        for item in self.config["items"]:
            self.assertTrue(item.get("requirement"), item.get("id"))
            self.assertTrue(item.get("check"), item.get("id"))
            self.assertTrue(item.get("basis"), item.get("id"))

    def test_七项GATE8都在清单里(self):
        groups = " ".join(i.get("group", "") for i in self.config["items"])
        for mark in ("①", "②", "③", "④", "⑤", "⑥", "⑦"):
            self.assertIn(mark, groups, "GATE-8 第 %s 项缺失" % mark)

    def test_人工项都有说明(self):
        for item in self.config["items"]:
            if item["check"] == "manual":
                self.assertTrue(item.get("note", "").strip(),
                                "%s 人工项缺说明" % item["id"])

    def test_总判定未通过且区分未达标与未评测(self):
        report = gate8.run_check()
        self.assertIn(report["overall"], ("未通过", "待补齐", "通过"))
        counts = report["counts"]
        self.assertEqual(
            counts["达标"] + counts["未达标"] + counts["未评测"],
            len(self.config["items"]))
        # 人工项必须全在「未评测」里
        manual_ids = {i["id"] for i in self.config["items"] if i["check"] == "manual"}
        pending_ids = {i["id"] for i in report["items"]
                       if i["status"] == gate8.STATUS_PENDING}
        self.assertTrue(manual_ids.issubset(pending_ids))


class TestIdentityAudit(unittest.TestCase):
    """「多少签核没验过身份」必须能聚合出来。"""

    def _event(self, kind, payload, case_id="FG-1"):
        return {"kind": kind, "case_id": case_id, "payload": payload}

    def test_只统计签核事件(self):
        events = [
            self._event("gate_signed", {"gate_id": "GATE-A", "identity_verified": True}),
            self._event("gate_sign_rejected", {"gate_id": "GATE-A"}),
            self._event("stage_transition", {}),
        ]
        audit = count_identity_audit(events)
        self.assertEqual(audit.total_signings, 1)
        self.assertEqual(audit.verified_signings, 1)
        self.assertEqual(audit.unverified_signings, 0)

    def test_旧事件没有该字段算未核验(self):
        """fail-closed：拿不出证据就不算验过。"""
        events = [self._event("gate_signed", {"gate_id": "GATE-A"})]
        audit = count_identity_audit(events)
        self.assertEqual(audit.unverified_signings, 1)
        self.assertEqual(audit.unverified_cases, ("FG-1",))

    def test_按闸门分组(self):
        events = [
            self._event("gate_signed", {"gate_id": "GATE-A", "identity_verified": True}),
            self._event("gate_signed", {"gate_id": "GATE-A", "identity_verified": False}),
            self._event("gate_signed", {"gate_id": "GATE-C", "identity_verified": True}),
        ]
        audit = count_identity_audit(events)
        self.assertEqual(audit.total_signings, 3)
        self.assertEqual(audit.verified_signings, 2)
        self.assertEqual(audit.by_gate["GATE-A"]["unverified"], 1)
        self.assertEqual(audit.by_gate["GATE-C"]["unverified"], 0)

    def test_未核验率(self):
        events = [
            self._event("gate_signed", {"gate_id": "GATE-A", "identity_verified": True}),
            self._event("gate_signed", {"gate_id": "GATE-A", "identity_verified": False}),
        ]
        self.assertAlmostEqual(count_identity_audit(events).unverified_rate, 0.5)

    def test_编排器的签核事件带身份核验标志(self):
        """端到端：签核 → 事件 → 聚合。"""
        case = CaseFile(
            case_id="FG-20261129-000001",
            triple_key=TripleKey(date(2026, 10, 28), "小额经营贷", "二级分行"),
        )
        harness = Harness(case, clock=lambda: "2026-11-29T10:00:00")
        harness.auto_advance()
        harness.sign_gate(
            "GATE-A",
            signer=Signer(
                account_id="FG-U2", display_name="合规员甲",
                role="内控合规审查岗", authority_level=2,
                authorized_case_types=("corp_credit_review",),
                device_fingerprint="fp-1", ip="10.0.0.8",
            ),
        )
        audit = count_identity_audit(harness.events)
        self.assertEqual(audit.total_signings, 1)
        # 未接身份服务时签核 → 事件里明确记「未核验」
        self.assertEqual(audit.unverified_signings, 1)


if __name__ == "__main__":
    unittest.main()
