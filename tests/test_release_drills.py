# -*- coding: utf-8 -*-
"""切片 10.1 · 生产形态落地包的断言（压测 / 灰度 / 演练 / 判别力检查）。

**纪律**：每新增一项能力，就必须同时新增对应断言——否则
``scripts/verify.py`` 反映不出真实状态（这是验证脚本自己的约定）。

本模块覆盖三件**不需要外部环境**就能验的东西：

    1. **灰度路由器**的权重与分流逻辑（纯逻辑，不起容器）；
    2. **压测统计口径**（分位数、错误率、成本模型折算）；
    3. **判别力检查**的判定逻辑（恒真 → 必须报出来）。

容器相关的部分（真压测、真演练）由 ``scripts/pg_check.py`` /
``scripts/release_drill.py`` / ``scripts/dr_drill.py`` 出**报告**，
不在单元测试里跑（单元测试要能在任何机器上跑）。
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if os.path.join(ROOT, "src") not in sys.path:
    sys.path.insert(0, os.path.join(ROOT, "src"))


def _load_script(name: str):
    """按路径加载 scripts/ 下的脚本（它们不是包，但要被断言）。"""
    path = os.path.join(ROOT, "scripts", name)
    spec = importlib.util.spec_from_file_location(
        "fg_script_%s" % name.replace(".py", ""), path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class TestCanaryRouter(unittest.TestCase):
    """灰度路由（PRD 7.7.4 四档）。"""

    def setUp(self):
        from finguard.deploy.canary_router import CanaryRouter
        self.router = CanaryRouter(
            ["blue=http://127.0.0.1:1", "green=http://127.0.0.1:2"],
            {"blue": 90, "green": 10}, admin_token="tok")

    def test_初始权重按后端名生效(self):
        """踩过的坑：把 ``name=url`` 整串当成后端名，权重全落空。"""
        weights = self.router.weights()
        self.assertEqual(weights, {"blue": 90, "green": 10})

    def test_权重之和必须为100(self):
        with self.assertRaises(ValueError):
            self.router.set_weights({"blue": 90, "green": 5})

    def test_未知后端被拒(self):
        with self.assertRaises(ValueError):
            self.router.set_weights({"blue": 100, "purple": 0})

    def test_全量档位只打新版本(self):
        self.router.set_weights({"blue": 0, "green": 100})
        picks = {self.router.pick() for _ in range(200)}
        self.assertEqual(picks, {"green"})

    def test_分流比例贴近权重(self):
        """10% 档：实测比例应落在 3 个标准差 + 3% 的容差内。"""
        self.router.set_weights({"blue": 90, "green": 10})
        n = 4000
        green = sum(1 for _ in range(n) if self.router.pick() == "green")
        ratio = green / n
        self.assertAlmostEqual(ratio, 0.10, delta=0.03)

    def test_回滚把新版本流量降到零(self):
        """回滚 = 权重切回 100/0；新版本命中必须**归零**。"""
        self.router.set_weights({"blue": 0, "green": 100})
        self.router.set_weights({"blue": 100, "green": 0})
        self.assertEqual({self.router.pick() for _ in range(200)}, {"blue"})

    def test_统计里能看到实测占比(self):
        self.router.set_weights({"blue": 50, "green": 50})
        for _ in range(100):
            self.router.pick()
        stats = self.router.stats()
        self.assertEqual(stats["总请求"], 100)
        self.assertIn("green", stats["按后端"])

    def test_空权重落到第一个后端(self):
        from finguard.deploy.canary_router import CanaryRouter
        router = CanaryRouter(["a=http://x", "b=http://y"])
        self.assertEqual(router.weights(), {"a": 100, "b": 0})


class TestLoadTestMath(unittest.TestCase):
    """压测统计口径。"""

    def setUp(self):
        self.mod = _load_script("load_test.py")

    def test_分位数口径(self):
        values = [float(i) for i in range(1, 101)]
        self.assertAlmostEqual(self.mod.percentile(values, 50), 50.5, delta=0.6)
        self.assertAlmostEqual(self.mod.percentile(values, 95), 95.05, delta=0.6)
        self.assertAlmostEqual(self.mod.percentile(values, 99), 99.01, delta=0.6)

    def test_空序列不炸(self):
        self.assertEqual(self.mod.percentile([], 95), 0.0)

    def test_单值序列(self):
        self.assertEqual(self.mod.percentile([7.0], 95), 7.0)

    def test_成本模型标注公开定价(self):
        """成本模型必须写明「公开定价折算，非合同价」——口径不能丢。"""
        model = self.mod.cost_model(100.0, 50)
        self.assertIn("非合同价", model["口径"])
        self.assertIn(model["输入单价_元每百万"], (1.0, 1.00))
        self.assertGreater(model["单件业务件模型成本_元"], 0)

    def test_请求混合覆盖全部只读端点(self):
        """混合比例要覆盖界面真实调用的端点，不能只打健康检查。"""
        mix = dict(self.mod.build_mix("FG-1"))
        for path in ("/api/cases", "/api/cases/FG-1", "/api/cases/FG-1/dossier",
                     "/api/cases/FG-1/replay", "/api/cases/FG-1/signatures"):
            self.assertIn(path, mix)
        self.assertEqual(sum(mix.values()), 100)

    def test_错误直方图按状态码归类(self):
        hist = self.mod._error_histogram([("/a", 500, 1.0), ("/b", 500, 1.0),
                                          ("/c", 0, 1.0)])
        self.assertEqual(hist.get("HTTP 500"), 2)
        self.assertEqual(hist.get("连接失败"), 1)


class TestThirdCriterionCheck(unittest.TestCase):
    """第三判据的判别力检查。"""

    def setUp(self):
        self.mod = _load_script("third_criterion_check.py")

    def test_评测集里有判别力样本(self):
        """**这正是 G8-19 的要求**：缺失字段要落在规则真实引用的字段上。"""
        result = self.mod.check("data/gold/eval_rev_batch1.json")
        self.assertGreater(result["缺事实样本数"], 0, "评测集里没有缺事实样本")
        self.assertFalse(result["恒真"], "第三判据恒真——指标没有判别力")
        self.assertEqual(result["有判别力样本数"], result["缺事实样本数"])

    def test_陷阱件批次同样有判别力(self):
        # 评审 10.1 修正：陷阱真值在 `_secret/`（.gitignore，只在实现方/仲裁人
        # 本机）。缺文件的机器上此前直接 FileNotFoundError 把全量回归打红；
        # 且 B 侧（评审方）工作树**本来就不该有**这份真值（双盲纪律）。
        # 缺文件 → 显式跳过（跳过 = 未评测，不等于通过；GATE-8 口径一致）。
        secret = os.path.join(ROOT, "data", "gold", "batch-d", "_secret",
                              "trap_truth.jsonl")
        if not os.path.exists(secret):
            self.skipTest("陷阱真值不在本机（_secret/ 不入库）——未评测，"
                          "在实现方/仲裁人机器上跑 scripts/third_criterion_check.py")
        result = self.mod.check_trap_batch(secret)
        self.assertGreater(result["缺事实样本数"], 0)
        self.assertFalse(result["恒真"])

    def test_恒真时必须报出来而不是放过(self):
        """构造一个「缺失字段不在规则引用里」的假批次 → 必须判恒真。"""
        tmp = os.path.join(ROOT, "data", "_tmp_third_criterion.json")
        payload = {
            "cases": [{
                "case_id": "X-1",
                "missing_facts": ["never_referenced_field"],
                "gold": {"binding": [{"rule_id": "R-CR-013", "version": "3.2.0"}],
                         "verdicts": []},
            }]
        }
        with io.open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        try:
            result = self.mod.check(tmp)
            self.assertTrue(result["恒真"])
            self.assertEqual(result["有判别力样本数"], 0)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)


class TestReleaseDrillMath(unittest.TestCase):
    """发布演练的判定口径。"""

    def setUp(self):
        self.mod = _load_script("release_drill.py")

    def test_灰度档位符合PRD(self):
        """PRD 7.7.4：金丝雀 10% → 灰度一 25% → 灰度二 50% → 全量 100%。"""
        self.assertEqual([p for _, p in self.mod.GRAY_TIERS], [10, 25, 50, 100])

    def test_回滚时限是15分钟(self):
        self.assertEqual(self.mod.ROLLBACK_LIMIT_SECONDS, 15 * 60)


class TestDeployTargetFactory(unittest.TestCase):
    """后端工厂：换库只改一处，且**失败不降级**。"""

    def test_按目标串选后端(self):
        from finguard.storage.factory import backend_of, is_postgres_target
        self.assertTrue(is_postgres_target("postgresql://u@h/db"))
        self.assertTrue(is_postgres_target("postgres://u@h/db"))
        self.assertFalse(is_postgres_target("data/finguard.db"))
        self.assertEqual(backend_of("postgresql://u@h/db"), "postgres")
        self.assertEqual(backend_of("data/x.db"), "sqlite")

    def test_sqlite目标照常开库(self):
        from finguard.storage.factory import open_repository
        repo = open_repository(":memory:")
        try:
            self.assertEqual(type(repo).__name__, "Repository")
        finally:
            repo.close()

    def test_postgres缺依赖时抛错不降级(self):
        """**绝不静默退回 SQLite**——那会让「以为在生产形态跑的演示」变成假象。"""
        from finguard.storage.postgres_repo import PostgresError, psycopg_available
        if psycopg_available():
            self.skipTest("本机装了 psycopg，构造不会因缺依赖失败")
        from finguard.storage.factory import open_repository
        with self.assertRaises(PostgresError):
            open_repository("postgresql://u@h/db")


class TestIdentitySerialization(unittest.TestCase):
    """身份服务必须**串行化**——切片 10.1 压测实测打崩过。"""

    def test_碰库的方法都加了锁(self):
        """静态断言：``LocalIdentityProvider`` 里每个碰库的方法都带
        ``@_serialized``——漏一个就是并发下的事务状态竞争。"""
        import inspect
        from finguard.identity import local as local_mod
        source = io.open(local_mod.__file__, encoding="utf-8").read()
        missing = []
        for name, method in inspect.getmembers(local_mod.LocalIdentityProvider,
                                               inspect.isfunction):
            if name.startswith("__"):
                continue
            if "_conn" not in inspect.getsource(method):
                continue
            if not getattr(method, "__serialized__", False):
                missing.append(name)
        self.assertEqual(missing, [], "未串行化的碰库方法：%s" % missing)
        self.assertIn("_serialized", source)


if __name__ == "__main__":
    unittest.main()
