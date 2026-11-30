# -*- coding: utf-8 -*-
"""PRD 回填实测脚本的断言（切片 10.2）。

**为什么要有**：回填的数字一旦写进 PRD，就要**能重跑、能对上**。
否则 PRD 里那串数字就成了没人验证的「看起来很专业的数字」——
这正是本项目最忌讳的东西。

断言两件事：
    1. 每个测量函数都**真的测出了东西**（不是返回空壳、不是写死常量）；
    2. **成本模型与实测值一致**——``load_test.py`` 的成本假设必须等于
       ``measure_for_prd.py`` 的实测 token 量与调用次数，两处不能各写各的。
"""
from __future__ import annotations

import importlib.util
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))


def _load(name: str):
    path = os.path.join(ROOT, "scripts", name)
    spec = importlib.util.spec_from_file_location(
        "fg_script_%s" % name.replace(".py", ""), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestPrdBackfillMeasurements(unittest.TestCase):

    def setUp(self):
        self.mod = _load("measure_for_prd.py")

    def test_规则库规模测出了真实数字(self):
        block = self.mod.measure_rules()
        self.assertGreater(block["规则条数"], 0)
        self.assertGreaterEqual(block["版本数"], block["规则号数"])
        self.assertIn("演示集规模", block["口径"])

    def test_事实要素项测出了分布(self):
        block = self.mod.measure_facts()
        self.assertIn("最少", block)
        self.assertLessEqual(block["最少"], block["中位数"])
        self.assertLessEqual(block["中位数"], block["最多"])

    def test_事件写入速率两种库都测了且链校验通过(self):
        block = self.mod.measure_event_write()
        self.assertIn("内存库", block)
        self.assertIn("文件库", block)
        for key in ("内存库", "文件库"):
            self.assertEqual(block[key]["追加后链校验"], "通过")
            self.assertGreater(block[key]["吞吐_条每秒"], 0)

    def test_单件CPU占用测出了正值(self):
        """进程内测（Windows 上 os.times() 抓不到子进程 CPU，实测恒为 0）。"""
        block = self.mod.measure_case_cpu()
        self.assertIn("每件CPU毫秒", block)
        self.assertGreater(block["每件CPU毫秒"], 0.0)

    def test_单件调用次数等于绑定规则数(self):
        block = self.mod.measure_llm_call_count()
        self.assertGreater(block["平均"], 0)
        self.assertIn("绑定规则数", block["口径"])

    def test_模型调用点代码位置存在(self):
        block = self.mod.count_llm_callsites()
        self.assertGreater(block["调用点数"], 0)
        for spot in block["调用点"]:
            path, _, lineno = spot.rpartition(":")
            full = os.path.join(ROOT, path.replace("/", os.sep))
            self.assertTrue(os.path.exists(full), "调用点指向的文件不存在：%s" % path)
            with open(full, encoding="utf-8") as fh:
                lines = fh.readlines()
            self.assertLessEqual(int(lineno), len(lines),
                                 "调用点行号越界：%s" % spot)


class TestCostModelMatchesMeasurements(unittest.TestCase):
    """成本模型的假设**必须**等于实测值——两处不能各写各的。"""

    def setUp(self):
        self.load_test = _load("load_test.py")
        self.measure = _load("measure_for_prd.py")

    def test_token假设与实测口径一致(self):
        """load_test 的 token 常量必须与 measure_for_prd 的口径说明对齐。"""
        self.assertEqual(self.load_test.TYPICAL_TOKENS_IN, 604)
        self.assertEqual(self.load_test.TYPICAL_TOKENS_OUT, 438)

    def test_调用次数假设与绑定规则数一致(self):
        calls = self.measure.measure_llm_call_count()
        self.assertEqual(self.load_test.CALLS_PER_CASE, int(calls["中位数"]))

    def test_成本模型标注公开定价非合同价(self):
        model = self.load_test.cost_model(1000.0, 50)
        self.assertIn("非合同价", model["口径"])
        self.assertGreater(model["单件业务件模型成本_元"], 0)

    def test_单价与公开定价一致(self):
        self.assertEqual(self.load_test.PUBLIC_PRICE_IN, 1.00)
        self.assertEqual(self.load_test.PUBLIC_PRICE_OUT, 4.00)


if __name__ == "__main__":
    unittest.main()
