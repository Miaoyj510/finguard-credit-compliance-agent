# -*- coding: utf-8 -*-
"""切片 9.7-A：标注辅助器（材料只读，不碰真值）。

**这一组守的是标注纪律**：

    · 标注器**只吃任务包**（材料 + 规则清单），函数签名里没有真值入口；
    · 五个字段的取值恒在协议枚举内；
    · §3.2（协议 v1.3）：engaged 规则不能直接判定 → 「不同意」；
    · 缺口 → 缺漏；同字段两取值 → 错。
"""
from __future__ import annotations

import io
import json
import os
import unittest

from finguard.eval.annotator import MaterialAnnotator
from finguard.eval.gold import LABEL_SCALES

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BATCH = os.path.join(ROOT, "data", "gold", "batch-d")


def _pack(case_id):
    path = os.path.join(BATCH, "materials.jsonl")
    with io.open(path, encoding="utf-8") as fh:
        for line in fh:
            data = json.loads(line)
            if data["case_id"] == case_id:
                return data
    raise KeyError(case_id)


class TestAnnotatorBasics(unittest.TestCase):
    def setUp(self):
        self.annotator = MaterialAnnotator()

    def test_接口只接受任务包(self):
        """签名里没有真值入口——「不读真值」是结构保证，不是自觉。"""
        import inspect
        params = list(inspect.signature(self.annotator.annotate).parameters)
        self.assertEqual(params, ["pack"])

    def test_命中件给出成立恰当否(self):
        packs = [json.loads(line) for line in
                 io.open(os.path.join(BATCH, "materials.jsonl"), encoding="utf-8")
                 if line.strip()]
        hit = None
        for pack in packs:
            result = self.annotator.annotate(pack)
            if result.labels["reason_quality"] == "成立":
                hit = result
                break
        self.assertIsNotNone(hit, "批里应有命中件")
        self.assertEqual(hit.labels["fact_recognition_ok"], "对")
        self.assertEqual(hit.labels["reason_quality"], "成立")
        self.assertEqual(hit.labels["severity_appropriate"], "恰当")
        self.assertEqual(hit.labels["is_false_positive"], "否")

    def test_取值恒在协议枚举内(self):
        packs = [json.loads(line) for line in
                 io.open(os.path.join(BATCH, "materials.jsonl"), encoding="utf-8")
                 if line.strip()][:40]
        for pack in packs:
            labels = self.annotator.annotate(pack).labels
            for name, value in labels.items():
                self.assertIn(value, LABEL_SCALES[name], "%s / %s" % (pack["case_id"], name))

    def test_版本歧义件判不同意(self):
        """§3.2（v1.3）：版本歧义 → 该规则不能直接判定 → 不同意。"""
        packs = [json.loads(line) for line in
                 io.open(os.path.join(BATCH, "materials.jsonl"), encoding="utf-8")
                 if line.strip()]
        found = 0
        for pack in packs:
            result = self.annotator.annotate(pack)
            blocked = [r for r in result.derivation["rules"]
                       if r.get("reason_code") == "AMBIGUOUS_VERSION"]
            if not blocked:
                continue
            found += 1
            self.assertEqual(result.labels["rule_applicability"], "不同意",
                             "%s 有歧义规则却判同意" % pack["case_id"])
            self.assertIn("不能直接判定", result.notes)
        self.assertGreater(found, 0, "批里应存在版本歧义件")

    def test_缺要素件判缺漏(self):
        packs = [json.loads(line) for line in
                 io.open(os.path.join(BATCH, "materials.jsonl"), encoding="utf-8")
                 if line.strip()]
        found = 0
        for pack in packs:
            result = self.annotator.annotate(pack)
            if result.derivation["missing_fields"]:
                found += 1
                self.assertEqual(result.labels["fact_recognition_ok"], "缺漏",
                                 "%s 有缺字段却判对" % pack["case_id"])
        self.assertGreater(found, 0, "批里应存在缺要素件")

    def test_矛盾件判错(self):
        packs = [json.loads(line) for line in
                 io.open(os.path.join(BATCH, "materials.jsonl"), encoding="utf-8")
                 if line.strip()]
        found = 0
        for pack in packs:
            result = self.annotator.annotate(pack)
            if result.derivation["conflicts"]:
                found += 1
                self.assertEqual(result.labels["fact_recognition_ok"], "错",
                                 "%s 有矛盾却判对" % pack["case_id"])
        self.assertGreater(found, 0, "批里应存在矛盾件")


class TestAnnotatorOutputs(unittest.TestCase):
    def test_标注文件覆盖普通件且排除陷阱件(self):
        labels_path = os.path.join(ROOT, "data", "gold", "labels",
                                   "impl-agent-batchd.jsonl")
        rows = [json.loads(line) for line in
                io.open(labels_path, encoding="utf-8") if line.strip()]
        secret = os.path.join(BATCH, "_secret", "trap_truth.jsonl")
        self.assertEqual(len(rows), 192)
        # 评审 10.1 修正：此前缺 _secret 时 trap_ids 为空集，交集断言**永真**
        # ——「排除陷阱件」在没有真值的机器上根本没被检查（假绿）。
        # 缺文件 → 显式跳过这条断言（跳过 = 未评测），其余结构断言照跑。
        if not os.path.exists(secret):
            for row in rows:
                self.assertTrue(row["notes"])
                self.assertIn("derivation", row)
            raise unittest.SkipTest(
                "陷阱真值不在本机（_secret/ 不入库）——「排除陷阱件」未评测")
        trap_ids = set()
        for line in io.open(secret, encoding="utf-8"):
            if line.strip():
                trap_ids.add(json.loads(line)["case_id"])
        self.assertFalse(trap_ids & {r["case_id"] for r in rows},
                         "陷阱件不得出现在 A 侧标注里")
        for row in rows:
            self.assertTrue(row["notes"])
            self.assertIn("derivation", row)

    def test_标注与真值口径自洽(self):
        """A 侧与真值同源（材料推导），因此一致率**恒真**——
        这里只锁「口径自洽」，不把它当正确性证据。"""
        import subprocess
        import sys
        proc = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "compare_gold.py"),
             "--left", os.path.join(ROOT, "data", "gold", "labels",
                                    "impl-agent-batchd.jsonl"),
             "--truth", os.path.join(BATCH, "truth.jsonl")],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertIn("1.0（192 / 192）", proc.stdout)


class TestReview101Fixes(unittest.TestCase):
    """评审 10.1 修正的守护断言。"""

    def setUp(self):
        self.annotator = MaterialAnnotator()

    def test_三键不全必须标复核而不是静默同意(self):
        """材料读不出产品类型时，此前所有规则被静默归「不适用」→
        rule_applicability 恒「同意」且不报复核。缺三键恰是「不能直接
        判定」，必须 fail loud。"""
        pack = {
            "case_id": "X-TRIPLE-1",
            "materials": [{
                "material_id": "X-TRIPLE-1-M01", "kind": "申请要素表",
                "title": "授信申请要素",
                "text": "借款人：测试\n机构层级：总行\n经办日期：2026-01-01",
            }],
            "rules": [],
        }
        result = self.annotator.annotate(pack)
        self.assertTrue(result.needs_review)
        self.assertIn("产品类型", result.review_reason)
        self.assertIn("三键不全", result.notes)

    def test_缺陷阱清单时拒绝标注(self):
        """label_gold 的陷阱排除依赖 _secret/trap_truth.jsonl；
        缺文件时 trap_ids 静默为空 = 排除纪律悄悄失效。必须 fail-closed。"""
        import importlib.util
        import tempfile
        path = os.path.join(ROOT, "scripts", "label_gold.py")
        spec = importlib.util.spec_from_file_location("label_gold_under_test", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as tmp:
            with io.open(os.path.join(tmp, "materials.jsonl"), "w",
                         encoding="utf-8") as fh:
                fh.write(json.dumps(
                    {"case_id": "X-1", "materials": [], "rules": []},
                    ensure_ascii=False) + "\n")
            out = os.path.join(tmp, "labels.jsonl")
            rc = mod.main(["--batch", tmp, "--out", out])
            self.assertEqual(rc, 2)
            self.assertFalse(os.path.exists(out))

    def test_任务包scale是旧枚举已披露(self):
        """试点缺陷 4 只修了 LABEL_SCALES，任务包 scale 一直是旧枚举。
        评审 10.1 **不就地修**（会打断存量批次逐字节重放链），改为披露：
        包内 scale 缺「不适用」+ 代码注释指向 B1-009 + 规范 v1.4 声明
        「以 GOLD_LABELING §3 为准」。本测试钉住这个披露状态——
        下一次放量批次修正枚举时，此测试应随之改写。"""
        from finguard.eval.synth import generate_cases
        from finguard.rules.seeds import RULES as CREDIT_RULES
        cases = generate_cases(CREDIT_RULES, count=1, seed=12345,
                               case_prefix="FG-SCALE")
        pack = cases[0].task_pack()
        for field_name in ("reason_quality", "severity_appropriate",
                           "is_false_positive"):
            self.assertNotIn("不适用", pack["scale"][field_name])
        # LABEL_SCALES（判分用的封闭枚举）必须有「不适用」——两边不一致是已知披露项
        for field_name in ("reason_quality", "severity_appropriate",
                           "is_false_positive"):
            self.assertIn("不适用", LABEL_SCALES[field_name])


if __name__ == "__main__":
    unittest.main()
