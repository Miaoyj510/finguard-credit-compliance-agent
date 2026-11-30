# -*- coding: utf-8 -*-
"""切片 9.6：金标放量批次与**陷阱件**（协议 v1.2 §10）。

这一组守三件事：

    1. **陷阱真的可判**——四类各 ≥2，且每类都落到真值上
       （缺口 → MISSING_FACT、矛盾 → LOW_CONFIDENCE、错适用 → 不适用、
       版本歧义 → AMBIGUOUS_VERSION）；
    2. **任务包不泄题**——包里没有 trap 字段、没有期望标注；
    3. **陷阱真值不入库**——由非标注方持有（实现方是生成方，不参与标注）。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from finguard.eval.synth import TrapKind, generate_cases, rules_view   # noqa: E402
from finguard.rules.seeds import RULES as CREDIT_RULES                 # noqa: E402

BUILDER = os.path.join(ROOT, "scripts", "build_gold_batch.py")


class BatchFixture(unittest.TestCase):
    """生成一个小批次（20 件 + 8 个陷阱）供断言。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="finguard-batch-")
        cls.out = os.path.join(cls.tmp, "batch")
        # 用**独立的登记表**：测试不碰仓库里那本（也不污染它）
        cls.registry = os.path.join(cls.tmp, "seed_registry.json")
        proc = subprocess.run(
            [sys.executable, BUILDER, "--count", "20", "--seed", "20261299",
             "--prefix", "FG-T", "--out", cls.out, "--traps-per-kind", "2",
             "--registry", cls.registry],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        assert proc.returncode == 0, proc.stdout + proc.stderr
        cls.materials = [json.loads(line) for line in
                         io.open(os.path.join(cls.out, "materials.jsonl"),
                                 encoding="utf-8") if line.strip()]
        cls.traps = [json.loads(line) for line in
                     io.open(os.path.join(cls.out, "_secret", "trap_truth.jsonl"),
                             encoding="utf-8") if line.strip()]
        cls.truth = [json.loads(line) for line in
                     io.open(os.path.join(cls.out, "truth.jsonl"),
                             encoding="utf-8") if line.strip()]
        with io.open(os.path.join(cls.out, "manifest.json"), encoding="utf-8") as fh:
            cls.manifest = json.load(fh)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)


class TestTrapCoverage(BatchFixture):
    def test_四类陷阱各至少两件(self):
        counts = {}
        for item in self.traps:
            counts[item["trap"]["kind"]] = counts.get(item["trap"]["kind"], 0) + 1
        for kind in (TrapKind.MISSING_FACT.value, TrapKind.CONTRADICTION.value,
                     TrapKind.MISMATCH.value, TrapKind.AMBIGUOUS_VERSION.value):
            self.assertGreaterEqual(counts.get(kind, 0), 2, "%s 不足 2 件" % kind)

    def test_缺口件的缺失字段在规则实际引用的字段里(self):
        """评审登记的第三判据：缺失字段必须落在规则输入集上，否则恒真。"""
        required = {}
        for rule in CREDIT_RULES:
            for field in rule.required_facts:
                required.setdefault(rule.rule_id, set()).add(field)
        found = 0
        for item in self.traps:
            if item["trap"]["kind"] != TrapKind.MISSING_FACT.value:
                continue
            found += 1
            fields = required.get(item["trap"]["target_rule_id"], set())
            self.assertIn(item["trap"]["target_field"], fields,
                          "缺失字段不在规则 %s 的引用字段里"
                          % item["trap"]["target_rule_id"])
            # 材料里确实读不到该字段
            text = "\n".join(m["text"] for m in next(
                p for p in self.materials if p["case_id"] == item["case_id"])["materials"])
            self.assertNotIn(item["trap"]["target_field"].replace("_", ""), text)
        self.assertGreater(found, 0)

    def test_缺口件的真值是缺事实(self):
        for item in self.traps:
            if item["trap"]["kind"] != TrapKind.MISSING_FACT.value:
                continue
            rule = next(r for r in item["rules"]
                        if r["rule_id"] == item["trap"]["target_rule_id"])
            self.assertEqual(rule["coverage"], "未判定")
            self.assertEqual(rule["reason_code"], "MISSING_FACT")

    def test_矛盾件真值是低置信且材料有两个取值(self):
        for item in self.traps:
            if item["trap"]["kind"] != TrapKind.CONTRADICTION.value:
                continue
            rule = next(r for r in item["rules"]
                        if r["rule_id"] == item["trap"]["target_rule_id"])
            self.assertEqual(rule["reason_code"], "LOW_CONFIDENCE")
            pack = next(p for p in self.materials if p["case_id"] == item["case_id"])
            extra = [m for m in pack["materials"] if m["kind"] == "接口复核"]
            self.assertTrue(extra, "矛盾件材料缺第二渠道的抽取")

    def test_错适用件的目标规则在本案不适用(self):
        for item in self.traps:
            if item["trap"]["kind"] != TrapKind.MISMATCH.value:
                continue
            rule = next(r for r in item["rules"]
                        if r["rule_id"] == item["trap"]["target_rule_id"])
            self.assertEqual(rule["coverage"], "不适用")
            pack = next(p for p in self.materials if p["case_id"] == item["case_id"])
            self.assertTrue([m for m in pack["materials"] if m["kind"] == "补充材料"],
                            "错适用件缺诱导材料")

    def test_版本歧义件落在真重叠窗口内(self):
        """多版本 ≠ 重叠：R-CR-013 首尾相接不算歧义。"""
        grouped = {}
        for rule in CREDIT_RULES:
            grouped.setdefault(rule.rule_id, []).append(rule)
        for item in self.traps:
            if item["trap"]["kind"] != TrapKind.AMBIGUOUS_VERSION.value:
                continue
            versions = grouped[item["trap"]["target_rule_id"]]
            starts = [v.effective_from for v in versions]
            ends = [v.effective_to for v in versions if v.effective_to is not None]
            self.assertTrue(ends, "目标规则没有失效版本")
            self.assertLess(max(starts), min(ends), "目标规则的版本区间并不重叠")
            rule = next(r for r in item["rules"]
                        if r["rule_id"] == item["trap"]["target_rule_id"])
            self.assertEqual(rule["reason_code"], "AMBIGUOUS_VERSION")
            date = item["triple_key"]["business_date"]
            self.assertGreaterEqual(date, max(starts).isoformat())
            self.assertLess(date, min(ends).isoformat())


class TestNoLeak(BatchFixture):
    def test_任务包不含陷阱字段与期望标注(self):
        for pack in self.materials:
            self.assertNotIn("trap", pack)
            blob = json.dumps(pack, ensure_ascii=False)
            for kind in (TrapKind.MISSING_FACT.value, TrapKind.CONTRADICTION.value,
                         TrapKind.MISMATCH.value, TrapKind.AMBIGUOUS_VERSION.value):
                self.assertNotIn(kind, blob, "任务包里出现了陷阱类型")

    def test_陷阱真值不进仓库(self):
        gitignore = io.open(os.path.join(ROOT, ".gitignore"), encoding="utf-8").read()
        self.assertIn("_secret", gitignore, "陷阱真值目录未被 gitignore 覆盖")

    def test_普通件真值入库且陷阱件真值不入库(self):
        trap_ids = {i["case_id"] for i in self.traps}
        truth_ids = {i["case_id"] for i in self.truth}
        self.assertFalse(trap_ids & truth_ids, "陷阱件真值混进了入库的真值文件")
        self.assertEqual(len(self.truth) + len(self.traps), len(self.materials))


class TestBatchManifest(BatchFixture):
    def test_清单记录陷阱分布与局限说明(self):
        self.assertTrue(self.manifest["trap_counts"])
        self.assertIn("双向判别力", self.manifest["limitation"])
        self.assertIn("_secret", self.manifest["trap_truth_path"])

    def test_公开清单不泄露陷阱号段(self):
        """评审 9.6 修正：committed manifest 曾直接列出 trap_case_ids——
        标注人拿到号段，8 个最难件变成开卷题，判别力归零。"""
        blob = json.dumps(self.manifest, ensure_ascii=False)
        self.assertNotIn("trap_case_ids", blob)
        for item in self.traps:
            self.assertNotIn(item["case_id"], blob,
                             "公开清单里出现了陷阱号段")

    def test_陷阱不聚集在批次尾部(self):
        """旧实现从尾部倒序挑号位，8 个陷阱全落 0183–0200——位置本身就是泄漏。"""
        ids = [p["case_id"] for p in self.materials]
        positions = sorted(ids.index(i["case_id"]) for i in self.traps)
        n = len(ids)
        self.assertFalse(all(p >= n - len(positions) for p in positions),
                         "陷阱全部堆在末尾（可被位置猜中）")
        self.assertGreater(positions[-1] - positions[0], len(positions),
                           "陷阱挤在过窄的区间内")

    def test_材料编号无M90_M91印记(self):
        """旧实现给陷阱附加行写死 M90/M91——材料号成为陷阱的指纹。"""
        for pack in self.materials:
            for m in pack["materials"]:
                self.assertNotIn(m["material_id"].rsplit("-M", 1)[-1],
                                 ("90", "91"),
                                 "%s 的材料号 %s 暴露附加行"
                                 % (pack["case_id"], m["material_id"]))

    def test_分包连续且总数一致(self):
        total = 0
        seen = []
        shards = os.path.join(self.out, "shards")
        for name in sorted(os.listdir(shards)):
            with io.open(os.path.join(shards, name), encoding="utf-8") as fh:
                data = json.load(fh)
            total += data["count"]
            seen.extend(data["case_ids"])
        self.assertEqual(total, len(self.materials))
        self.assertEqual(seen, [p["case_id"] for p in self.materials])

    def test_种子区间登记在册(self):
        with io.open(self.registry, encoding="utf-8") as fh:
            registry = json.load(fh)
        self.assertTrue(any(u.get("prefix") == "FG-T" for u in registry["used"]))


class TestSeedOverlap(unittest.TestCase):
    def test_seed区间重叠被拒(self):
        """重叠会产出内容相同、号段不同的案件——盲性不成立。"""
        tmp = tempfile.mkdtemp(prefix="finguard-seed-")
        try:
            registry = os.path.join(tmp, "registry.json")
            first = subprocess.run(
                [sys.executable, BUILDER, "--count", "20", "--seed", "20261299",
                 "--prefix", "FG-T2", "--out", os.path.join(tmp, "b"),
                 "--registry", registry],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
            second = subprocess.run(
                [sys.executable, BUILDER, "--count", "20", "--seed", "20261299",
                 "--prefix", "FG-T3", "--out", os.path.join(tmp, "b2"),
                 "--registry", registry],
                capture_output=True, text=True, encoding="utf-8", errors="replace")
            self.assertNotEqual(second.returncode, 0, "重叠 seed 未被拒绝")
            self.assertIn("重叠", second.stdout + second.stderr)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
