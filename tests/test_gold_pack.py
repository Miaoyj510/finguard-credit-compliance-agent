# -*- coding: utf-8 -*-
"""切片 8.0 · 金标任务包与双盲比对断言。"""
from __future__ import annotations

import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest

from finguard.eval.gold import (
    LABEL_FIELDS,
    LABEL_SCALES,
    Annotation,
    AnnotationError,
    agreement_report,
    compare_annotations,
    validate_annotation,
)
from finguard.eval.synth import generate_cases
from finguard.rules.seeds import RULES

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PACK_B = os.path.join(ROOT, "data", "gold", "pack-b")
LABELS = os.path.join(ROOT, "data", "gold", "labels")


def read_jsonl(path):
    with io.open(path, encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.strip()]


def _load_script(filename):
    """把 scripts/ 下的脚本当模块加载（它们不在包内）。"""
    path = os.path.join(ROOT, "scripts", filename)
    name = "finguard_script_" + filename[:-3]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestP3HeadReplacement(unittest.TestCase):
    """切片 8.3：B1-005 / P-3 失盲处置的落地（FG-C 顶替 FG-B 前 5 号位）。"""

    def test_manifest记录头段替换与原因(self):
        manifest = json.load(io.open(os.path.join(PACK_B, "manifest.json"), encoding="utf-8"))
        head = manifest.get("replaced_head")
        self.assertIsNotNone(head, "manifest 未记录头段替换")
        self.assertEqual(head["prefix"], "FG-C")
        self.assertEqual(head["count"], 5)
        self.assertEqual(len(head["new_case_ids"]), 5)
        self.assertEqual(len(head["dropped_case_ids"]), 5)
        # 原因必须写明：头段替换不留原因等于没留痕
        self.assertTrue(head["reason"].strip())
        self.assertIn("P-3", head["reason"])

    def test_包内头段是FG_C且旧号段已退出(self):
        ids = [m["case_id"] for m in read_jsonl(os.path.join(PACK_B, "materials.jsonl"))]
        self.assertEqual(ids[:5], ["FG-C-0001", "FG-C-0002", "FG-C-0003",
                                   "FG-C-0004", "FG-C-0005"])
        for dropped in ("FG-B-0001", "FG-B-0002", "FG-B-0003", "FG-B-0004", "FG-B-0005"):
            self.assertNotIn(dropped, ids)

    def test_未被替换的号段内容不变(self):
        """FG-B-0006…0030 的内容必须与替换前**逐字节**一致。

        评审 8.3 修正：旧断言只查 case_id 与数量——改了 FG-B-0007 的某条
        事实而号段不变时旧断言照样绿，与 HANDOFF「逐字节不变（已断言）」
        错位。现在钉住尾部 25 行整段的 SHA256（值来自 7b6eab6 实测），
        任何人动内容都会红；若确属放量批次的合法重出，改动必须过评审。
        """
        ids = [m["case_id"] for m in read_jsonl(os.path.join(PACK_B, "materials.jsonl"))]
        self.assertEqual(ids[5], "FG-B-0006")
        self.assertEqual(len(ids), 30)
        for filename, expected in (
            ("truth.jsonl",
             "cb6231d2bbc8d6c9a439e0bb64a0d9704a71a0bbf3bbb845e468a3af1e54b0cc"),
            ("materials.jsonl",
             "31a797a98d08d7c1c3836523b48fd4cf1a0988df2282204903257bb6f7640512"),
        ):
            lines = io.open(os.path.join(PACK_B, filename),
                            encoding="utf-8").readlines()
            tail = "".join(lines[5:]).encode("utf-8")
            self.assertEqual(
                hashlib.sha256(tail).hexdigest(), expected,
                "%s 的 FG-B 尾部内容变了——替换头段不得动其余号段" % filename)

    def test_作废标注不参与一致率(self):
        rows = read_jsonl(os.path.join(LABELS, "impl-agent.jsonl"))
        void = [r for r in rows if r.get("void")]
        live = [r for r in rows if not r.get("void")]
        self.assertEqual(len(void), 5)
        self.assertEqual(len(live), 5)
        for r in void:
            self.assertTrue(r.get("void_reason", "").strip())
            self.assertTrue(r.get("voided_at", "").strip())
        self.assertTrue(all(r["case_id"].startswith("FG-B-000") for r in void))
        self.assertTrue(all(r["case_id"].startswith("FG-C-000") for r in live))

    def test_作废标注字段仍然合法(self):
        """作废不等于格式坏掉——保留的协议历史必须仍可校验。"""
        rows = read_jsonl(os.path.join(LABELS, "impl-agent.jsonl"))
        for r in rows:
            validate_annotation(Annotation.from_dict(r))

    def test_协议已改为双方全量标注(self):
        """P-1 修订：拆分标注的分工表不许再留在协议里。"""
        spec = io.open(os.path.join(ROOT, "docs", "GOLD_LABELING.md"), encoding="utf-8").read()
        self.assertNotIn("标注 A 组（奇数号案件）", spec)
        self.assertNotIn("标注 B 组（偶数号案件）", spec)
        self.assertIn("全量案件", spec)


class TestTaskPackSeparation(unittest.TestCase):
    """任务包与技术真值必须分离——裁判看不到答案。"""

    def setUp(self):
        self.materials = read_jsonl(os.path.join(PACK_B, "materials.jsonl"))
        self.truth = read_jsonl(os.path.join(PACK_B, "truth.jsonl"))

    def test_任务包不含任何真值字段(self):
        forbidden = ("facts", "rules_truth", "coverage", "verdict", "reason_code",
                     "ground_truth", "hit_label")
        for pack in self.materials:
            for key in forbidden:
                self.assertNotIn(key, pack, "任务包泄漏真值字段 %s" % key)

    def test_任务包与真值案件号一一对应(self):
        self.assertEqual([p["case_id"] for p in self.materials],
                         [t["case_id"] for t in self.truth])

    def test_任务包含规则清单(self):
        """裁判要判断规则适用性，必须知道有哪些规则及其适用范围。"""
        for pack in self.materials:
            self.assertIn("rules", pack)
            for rule in pack["rules"]:
                for key in ("rule_id", "product_scope", "org_scope", "required_facts",
                            "versions", "severity" if "severity" in rule else "versions"):
                    self.assertIn(key, rule)

    def test_材料含三键(self):
        """产品类型 / 机构层级 / 经办日期——缺一个就无法判断规则适用性。"""
        for pack in self.materials:
            text = "\n".join(m["text"] for m in pack["materials"])
            for token in ("产品类型：", "机构层级：", "经办日期："):
                self.assertIn(token, text, "材料缺 %s" % token)

    def test_盲标批次标记(self):
        with io.open(os.path.join(PACK_B, "manifest.json"), encoding="utf-8") as fh:
            manifest = json.load(fh)
        self.assertTrue(manifest.get("blind_batch"))
        self.assertIn("blind_note", manifest)
        self.assertTrue(manifest["rules_fingerprint"].startswith("sha256:"))


class TestReproducible(unittest.TestCase):
    def test_同seed生成同一批材料(self):
        rules = sorted(RULES, key=lambda r: (r.rule_id, r.version))
        a = generate_cases(rules, count=3, seed=777, case_prefix="FG-T")
        b = generate_cases(rules, count=3, seed=777, case_prefix="FG-T")
        self.assertEqual([c.case_id for c in a], [c.case_id for c in b])
        self.assertEqual([m.text for c in a for m in c.materials],
                         [m.text for c in b for m in c.materials])

    def test_覆盖度三类可同时出现(self):
        """已判定 / 不适用 / 未判定（版本重叠）三条分支都要有样本。"""
        rules = sorted(RULES, key=lambda r: (r.rule_id, r.version))
        cases = generate_cases(rules, count=12, seed=4242, case_prefix="FG-C")
        coverages = [dict(c.coverage) for c in cases]
        has_na = any(c["not_applicable"] > 0 for c in coverages)
        has_unresolved = any(c["unresolved"] > 0 for c in coverages)
        has_judged = any(c["judged"] > 0 for c in coverages)
        self.assertTrue(has_na and has_unresolved and has_judged, coverages)


class TestAnnotationContract(unittest.TestCase):
    def _labels(self):
        return {f: LABEL_SCALES[f][0] for f in LABEL_FIELDS}

    def test_五个字段且枚举封闭(self):
        self.assertEqual(len(LABEL_FIELDS), 5)
        for name, scale in LABEL_SCALES.items():
            self.assertTrue(scale)

    def test_合法标注通过校验(self):
        validate_annotation(Annotation("C1", "a", self._labels()))

    def test_缺字段被拒(self):
        labels = self._labels()
        labels.pop("reason_quality")
        with self.assertRaises(AnnotationError):
            validate_annotation(Annotation("C1", "a", labels))

    def test_非法取值被拒(self):
        labels = self._labels()
        labels["reason_quality"] = "还行吧"
        with self.assertRaises(AnnotationError):
            validate_annotation(Annotation("C1", "a", labels))

    def test_缺标注人被拒(self):
        with self.assertRaises(AnnotationError):
            validate_annotation(Annotation("C1", "", self._labels()))

    def test_无对象时用不适用(self):
        """无命中意见时三个字段无对象，枚举必须留「不适用」这个出口。"""
        for name in ("reason_quality", "severity_appropriate", "is_false_positive"):
            self.assertIn("不适用", LABEL_SCALES[name])


class TestBlindComparison(unittest.TestCase):
    def _annotation(self, case_id, annotator, override=None):
        labels = {f: LABEL_SCALES[f][0] for f in LABEL_FIELDS}
        labels.update(override or {})
        return Annotation(case_id, annotator, labels)

    def test_一致与分歧都能识别(self):
        a = self._annotation("C1", "impl")
        b = self._annotation("C1", "review")
        self.assertTrue(compare_annotations(a, b)["agree"])
        b2 = self._annotation("C1", "review", {"rule_applicability": "不同意"})
        result = compare_annotations(a, b2)
        self.assertFalse(result["agree"])
        self.assertEqual(len(result["diffs"]), 1)

    def test_一致率与分歧清单(self):
        a = self._annotation("C1", "impl")
        b = self._annotation("C1", "review", {"severity_appropriate": "偏高"})
        report = agreement_report([a], [b])
        self.assertEqual(report["cases_compared"], 1)
        self.assertEqual(report["cases_agree"], 0)
        self.assertEqual(report["diff_count"], 1)
        self.assertIsNotNone(report["field_agreement_rate"])

    def test_不能比对不同案件(self):
        with self.assertRaises(AnnotationError):
            compare_annotations(self._annotation("C1", "a"), self._annotation("C2", "b"))

    def test_已交付的标注文件合法(self):
        path = os.path.join(LABELS, "impl-agent.jsonl")
        rows = read_jsonl(path)
        self.assertTrue(rows)
        for row in rows:
            validate_annotation(Annotation.from_dict(row))
        pack_ids = {p["case_id"] for p in
                    read_jsonl(os.path.join(PACK_B, "materials.jsonl"))}
        # 作废行（B1-005 / P-3）指向的是**已退出任务包**的旧号位：
        # 它们是协议历史，不要求仍在包内；但**有效**标注必须在包内。
        live_ids = [r["case_id"] for r in rows if not r.get("void")]
        self.assertTrue(live_ids)
        self.assertTrue(set(live_ids).issubset(pack_ids),
                        "有效标注引用了任务包里没有的案件")


class TestTruthAgreementFalsifiable(unittest.TestCase):
    """单边真值比对必须**可证伪**（评审 8.0/8.3 修正）。

    旧实现只数「标了几个 对/同意」、从不读真值内容——标注人无脑全选也
    得 1.0，HANDOFF 的「识读正确率 1.0」当时是永真计数器的输出。
    """

    def setUp(self):
        self.mod = _load_script("compare_gold.py")

    def test_陈旧陷阱期望按v14口径覆盖(self):
        """评审 10.1（B1-009）：batch-d 的陷阱真值文件里，缺要素/矛盾件的
        expected_rule_applicability 钉的是 v1.2 旧口径「同意」。§3.2 v1.3/v1.4
        之下这两类件的 engaged 规则不能直接判定，正确标注是「不同意」——
        判分必须按 kind 取 §10 v1.4 期望，**不采信文件里的陈旧钉值**。"""
        case = {
            "trap": {"kind": "缺要素件",
                     "expected_fact_recognition": "缺漏",
                     "expected_rule_applicability": "同意"},   # 陈旧钉值
            "rules": [], "facts": [],
        }
        expected = self.mod.expected_labels_from_truth(case)
        self.assertEqual(expected["fact_recognition_ok"], "缺漏")
        self.assertEqual(expected["rule_applicability"], "不同意")
        case["trap"] = {"kind": "双路矛盾件",
                        "expected_fact_recognition": "错",
                        "expected_rule_applicability": "同意"}  # 陈旧钉值
        expected = self.mod.expected_labels_from_truth(case)
        self.assertEqual(expected["fact_recognition_ok"], "错")
        self.assertEqual(expected["rule_applicability"], "不同意")
        # 错适用/版本歧义本就钉「不同意」，维持
        case["trap"] = {"kind": "版本歧义件",
                        "expected_fact_recognition": "对",
                        "expected_rule_applicability": "不同意"}
        expected = self.mod.expected_labels_from_truth(case)
        self.assertEqual(expected["rule_applicability"], "不同意")

    def _truth(self, missing_field=False):
        facts = [{"field_path": "income.monthly_revenue", "value": 1},
                 {"field_path": "income.declared_revenue", "value": 2}]
        rules = [{"rule_id": "R-CR-013", "coverage": "已判定",
                  "evidence_fields": ["monthly_revenue", "declared_revenue"]}]
        if missing_field:
            facts.pop()  # 规则要 declared_revenue，真值里没有 → 期望「缺漏」
        return {"FG-X-0001": {"case_id": "FG-X-0001", "facts": facts,
                              "rules": rules}}

    def _ann(self, fact_label, rule_label, notes=""):
        return Annotation("FG-X-0001", "tester",
                          {"fact_recognition_ok": fact_label,
                           "rule_applicability": rule_label,
                           "reason_quality": "不适用",
                           "severity_appropriate": "不适用",
                           "is_false_positive": "不适用"}, notes=notes)

    def test_无脑全选对_在缺要素件上必须露馅(self):
        truth = self._truth(missing_field=True)
        info = self.mod.truth_agreement([self._ann("对", "同意")], truth)
        self.assertEqual(info["fact_recognition_rate"], 0.0,
                         "真值缺要素、标注仍答『对』——一致率必须掉下来")
        self.assertEqual(info["trap_cases"], 1)
        self.assertTrue(info["mismatches"])

    def test_双向可查_答错方向也计入(self):
        truth = self._truth()
        info = self.mod.truth_agreement([self._ann("错", "同意", notes="x")], truth)
        self.assertEqual(info["fact_recognition_rate"], 0.0)
        self.assertIn("fact_recognition_ok", " ".join(info["mismatches"]))

    def test_不同意必须带理由(self):
        truth = self._truth()
        info = self.mod.truth_agreement([self._ann("对", "不同意")], truth)
        self.assertTrue(any("未写理由" in m for m in info["mismatches"]),
                        "协议 §3.2 要求不同意注明理由——脚本必须查")

    def test_无陷阱批次的局限必须随输出声明(self):
        truth = self._truth()
        info = self.mod.truth_agreement([self._ann("对", "同意")], truth)
        self.assertIn("无陷阱件", info["limitation"],
                      "全干净批次上 1.0 只证伪『误报』——局限必须写在结果里")


class TestSelfCompareGuard(unittest.TestCase):
    def test_同一份文件不许自比(self):
        """自比一致率恒 1.0——「双人独立」必须先于「一致率」成立。"""
        labels = os.path.join(ROOT, "data", "gold", "labels", "impl-agent.jsonl")
        p = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "compare_gold.py"),
             "--left", labels, "--right", labels],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(p.returncode, 2)
        self.assertIn("同一份文件", p.stdout)

    def test_同标注人两份文件不许冒充双人(self):
        labels = os.path.join(ROOT, "data", "gold", "labels", "impl-agent.jsonl")
        tmp = tempfile.mkdtemp(prefix="gold-copy-")
        copy = os.path.join(tmp, "copy.jsonl")
        with io.open(labels, encoding="utf-8") as src, \
                io.open(copy, "w", encoding="utf-8") as dst:
            dst.write(src.read())
        p = subprocess.run(
            [sys.executable, os.path.join(ROOT, "scripts", "compare_gold.py"),
             "--left", labels, "--right", copy],
            capture_output=True, text=True, encoding="utf-8", errors="replace")
        self.assertEqual(p.returncode, 2)
        self.assertIn("同一标注主体", p.stdout)


class TestReplaceHeadGuards(unittest.TestCase):
    """头段替换的三道闸（评审 8.3 修正）：原因必填、前缀不得撞、seed 区间不得叠。"""

    def _run(self, *extra, use_global_registry=False):
        tmp = tempfile.mkdtemp(prefix="gold-pack-")
        cmd = [sys.executable, os.path.join(ROOT, "scripts", "build_gold_pack.py"),
               "--out", tmp, "--count", "6", "--seed", "20261201",
               "--prefix", "FG-T", *extra]
        if not use_global_registry:
            # 测试用独立登记表——仓库那本已登记 FG-B（20261201×30），
            # 与本测试号段故意重叠，用来验证全局拦截（见下方新断言）
            cmd += ["--registry", os.path.join(tmp, "reg.json")]
        proc = subprocess.run(cmd, capture_output=True, text=True,
                              encoding="utf-8", errors="replace")
        return proc, tmp

    def test_替换必须带原因(self):
        p, _ = self._run("--replace-head", "FG-U:2:20260101")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("--replace-reason", p.stderr + p.stdout)

    def test_替换前缀不得与本批相同(self):
        p, _ = self._run("--replace-head", "FG-T:2:20260101",
                         "--replace-reason", "测试")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("前缀", p.stderr + p.stdout)

    def test_seed区间重叠被拒(self):
        p, _ = self._run("--replace-head", "FG-U:3:20261202",
                         "--replace-reason", "测试")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("重叠", p.stderr + p.stdout)

    def test_合规替换成功且manifest记全血缘(self):
        p, tmp = self._run("--replace-head", "FG-U:2:20260101",
                           "--replace-reason", "断言演练：留痕完整性")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        m = json.load(io.open(os.path.join(tmp, "manifest.json"), encoding="utf-8"))
        head = m["replaced_head"]
        self.assertEqual(head["reason"], "断言演练：留痕完整性")
        self.assertEqual(head["batch_seed_range"], [20261201, 20261206])
        self.assertEqual(head["replaced_batch"]["prefix"], "FG-T")


class TestGlobalSeedRegistry(unittest.TestCase):
    """跨批次 seed 拦截 + 复现模式（评审 9.6 修正，B1-007 的直接教训）。"""

    def test_复用已登记seed段被拒_不加repro(self):
        """FG-B 已登记 20261201×30；再发同段必须被拒——8.3 只查「头段 vs
        本批」，拦不住 FG-C 撞 FG-G 那种**跨批次**重叠。"""
        tmp = tempfile.mkdtemp(prefix="gold-pack-")
        cmd = [sys.executable, os.path.join(ROOT, "scripts", "build_gold_pack.py"),
               "--out", tmp, "--count", "30", "--seed", "20261201",
               "--prefix", "FG-X"]     # 不带 --registry → 用仓库全局登记表
        p = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        self.assertNotEqual(p.returncode, 0,
                            "与已登记批次重叠的 seed 段竟然发出来了")
        self.assertIn("重叠", p.stdout + p.stderr)

    def test_repro模式可复现pack_b且逐字节一致(self):
        """审计重放：按 GOLD_LABELING 登记命令加 --repro 重出 pack-b，
        materials/truth 必须与入库内容**逐字节一致**——synth 的 schema
        演进（如 trap 键）不得破坏存量批次的可复现性。"""
        tmp = tempfile.mkdtemp(prefix="gold-repro-")
        cmd = [sys.executable, os.path.join(ROOT, "scripts", "build_gold_pack.py"),
               "--out", tmp, "--count", "30", "--seed", "20261201",
               "--prefix", "FG-B",
               "--replace-head", "FG-C:5:20261129",
               "--replace-reason", "评审 9.6 复现回归", "--repro"]
        p = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace")
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        for fn in ("materials.jsonl", "truth.jsonl"):
            a = io.open(os.path.join(ROOT, "data", "gold", "pack-b", fn),
                        encoding="utf-8").read()
            b = io.open(os.path.join(tmp, fn), encoding="utf-8").read()
            self.assertEqual(
                hashlib.sha256(a.encode("utf-8")).hexdigest(),
                hashlib.sha256(b.encode("utf-8")).hexdigest(),
                "%s 重放不一致——可复现链断了" % fn)
        # 复现模式不得往全局登记表里写：FG-B/FG-C 的追溯登记只有评审那一条
        reg = json.load(io.open(os.path.join(ROOT, "data", "gold",
                                             "seed_registry.json"), encoding="utf-8"))
        self.assertEqual(sum(1 for u in reg["used"] if u.get("prefix") == "FG-B"), 1)
        self.assertEqual(sum(1 for u in reg["used"] if u.get("prefix") == "FG-C"), 1)


if __name__ == "__main__":
    unittest.main()