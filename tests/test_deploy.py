# -*- coding: utf-8 -*-
"""切片 9.1：部署形态与部署脚本断言。

**这一组不碰 Docker**——断言的是「部署的纪律」本身：
三环境隔离、幂等、记录只追加、dry-run 不污染历史、回滚不挑失败版本、
镜像不以 root 运行、带健康检查与资源上限。

真机验证（构建 / 起服务 / 健康检查 / 回滚）由
``scripts/deploy.py`` 在本机执行，命令见 docs/HANDOFF.md。
"""
from __future__ import annotations

import importlib.util
import io
import json
import os
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_deploy_module():
    """把 scripts/deploy.py 当模块加载（它不在包内）。"""
    path = os.path.join(ROOT, "scripts", "deploy.py")
    spec = importlib.util.spec_from_file_location("finguard_deploy", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


deploy = _load_deploy_module()


class TestEnvIsolation(unittest.TestCase):
    """三套环境**不共享**数据、端口与卷（PRD 7.7.1）。"""

    def setUp(self):
        self.configs = {}
        for env in deploy.ENVS:
            path = deploy.env_file(ROOT, env)
            self.assertTrue(os.path.exists(path), "缺少环境文件：%s" % path)
            self.configs[env] = deploy.parse_env_file(path)

    def test_三套环境文件齐备(self):
        self.assertEqual(sorted(self.configs), ["dev", "prod", "staging"])

    def test_项目名与端口互不相同(self):
        projects = [c.get("FINGUARD_PROJECT") for c in self.configs.values()]
        ports = [c.get("FINGUARD_HOST_PORT") for c in self.configs.values()]
        self.assertEqual(len(set(projects)), 3, "环境项目名重复——会导致共享卷")
        self.assertEqual(len(set(ports)), 3, "环境端口重复")

    def test_模型档位按环境分列(self):
        profiles = [c.get("FINGUARD_MODEL_PROFILE") for c in self.configs.values()]
        self.assertEqual(sorted(profiles), ["dev", "prod", "staging"])

    def test_环境文件里没有密钥(self):
        """密钥**不落盘**（PRD 7.7.1 / 11.2）——只允许非密钥配置。"""
        for env, config in self.configs.items():
            for key, value in config.items():
                self.assertNotIn("API_KEY", key.upper(),
                                 "%s 环境文件里出现密钥字段：%s" % (env, key))
                self.assertNotIn("SECRET", key.upper(),
                                 "%s 环境文件里出现密钥字段：%s" % (env, key))
                self.assertNotIn("PASSWORD", key.upper(),
                                 "%s 环境文件里出现密钥字段：%s" % (env, key))

    def test_模型调用默认关闭(self):
        """三套环境默认都不调用模型（TB-11 未闭环前一律关闭）。"""
        for env, config in self.configs.items():
            self.assertEqual(config.get("FINGUARD_LLM_ENABLED"), "0",
                             "%s 环境默认不应开启模型调用" % env)

    def test_未知环境直接报错(self):
        with self.assertRaises(ValueError):
            deploy.env_file(ROOT, "test-env")


class TestDeployRecords(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="finguard-deploy-")
        self.path = os.path.join(self.tmp, "deploy_log.jsonl")

    def test_image_digest_在记录白名单内(self):
        """Runbook §5 承诺记录 image_digest、G8-19 以此为机器侧前提：
        同一 tag 先后指向两个镜像时，P-11 幂等必须有可比对象。"""
        rec = deploy._record(self.tmp, "dev", "up", "v1", True,
                             extra={"changed": True,
                                    "image_digest": "sha256:demo"})
        self.assertEqual(rec.get("image_digest"), "sha256:demo")
        self.assertTrue(hasattr(deploy, "image_digest"))

    def test_记录追加写且可读回(self):
        deploy.append_record(self.path, {"env": "dev", "action": "up", "ok": True,
                                         "tag": "dev"})
        deploy.append_record(self.path, {"env": "dev", "action": "verify", "ok": True,
                                         "tag": "dev"})
        records = deploy.read_records(self.path)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["action"], "up")

    def test_坏行不致命但必须告警(self):
        """半行 = 撕裂写留下的最近历史。跳过可以，**无声**不行：
        current_tag 会因此回退，回滚/幂等判定跟着错位（评审 9.1 修正）。"""
        with io.open(self.path, "w", encoding="utf-8") as fh:
            fh.write('{"env": "dev", "action": "up", "ok": true, "tag": "dev"}\n')
            fh.write('{"env": "dev", "act\n')
        records = deploy.read_records(self.path)
        self.assertEqual(len(records), 1)
        self.assertEqual(getattr(deploy.read_records, "last_corrupt_lines", []),
                         [2], "坏行没被点名——损坏历史必须可见")

    def test_记录键白名单_env变量不落盘(self):
        """部署记录是长期本地文件：extra 里的非白名单键（如 env_vars）
        必须被丢弃——通道一旦开好，下一次塞进去的可能就是密钥。"""
        rec = deploy._record(self.tmp, "dev", "up", "v1", True,
                             extra={"changed": True, "previous_tag": "v0",
                                    "env_vars": ["FINGUARD_TAG=v1"]})
        self.assertNotIn("env_vars", rec)
        self.assertTrue(rec["changed"])
        saved = deploy.read_records(deploy.log_path(self.tmp))
        self.assertNotIn("env_vars", saved[0])

    def test_回滚目标跳过失败记录(self):
        records = [
            {"env": "dev", "action": "up", "ok": True, "tag": "v1"},
            {"env": "dev", "action": "verify", "ok": True, "tag": "v1"},
            {"env": "dev", "action": "up", "ok": False, "tag": "v2"},
            {"env": "dev", "action": "up", "ok": True, "tag": "v3"},
            {"env": "dev", "action": "verify", "ok": True, "tag": "v3"},
        ]
        self.assertEqual(deploy.last_success_tag(records, "dev", "v3"), "v1")

    def test_回滚不挑起没起来的tag_受理不等于健康(self):
        """compose up -d 返回 0 只代表「已受理」。实现方自己的日志里就有
        `up dev ok` 紧跟 `verify dev FAIL`（SQLite 缺陷期）——回滚到那种
        tag 等于把服务滚死（评审 9.1 修正）。"""
        records = [
            {"env": "dev", "action": "up", "ok": True, "tag": "dev"},
            {"env": "dev", "action": "verify", "ok": False, "tag": "dev"},
            {"env": "dev", "action": "up", "ok": True, "tag": "dev2"},
            {"env": "dev", "action": "verify", "ok": True, "tag": "dev2"},
        ]
        self.assertIsNone(
            deploy.last_success_tag(records, "dev", "dev2"),
            "dev 的健康检查是 FAIL，不该成为回滚目标")

    def test_回滚目标需要健康检查证据(self):
        """up.ok 但没有 verify 记录 = 没起过没证据——不当作成功版本。"""
        records = [
            {"env": "dev", "action": "up", "ok": True, "tag": "v1"},
            {"env": "dev", "action": "up", "ok": True, "tag": "v2"},
        ]
        self.assertIsNone(deploy.last_success_tag(records, "dev", "v2"))

    def test_回滚目标不取同tag(self):
        records = [
            {"env": "dev", "action": "up", "ok": True, "tag": "v1"},
            {"env": "dev", "action": "verify", "ok": True, "tag": "v1"},
        ]
        self.assertIsNone(deploy.last_success_tag(records, "dev", "v1"))

    def test_回滚目标不跨环境(self):
        records = [
            {"env": "staging", "action": "up", "ok": True, "tag": "v1"},
            {"env": "staging", "action": "verify", "ok": True, "tag": "v1"},
        ]
        self.assertIsNone(deploy.last_success_tag(records, "dev", "dev"))

    def test_回滚后当前tag取回滚目标(self):
        records = [
            {"env": "dev", "action": "up", "ok": True, "tag": "v2"},
            {"env": "dev", "action": "rollback", "ok": True, "tag": "v1"},
        ]
        self.assertEqual(deploy.current_tag(records, "dev"), "v1")


class TestIdempotency(unittest.TestCase):
    def test_同tag重复执行为幂等(self):
        plan = deploy.plan_up("dev", "dev")
        self.assertFalse(plan["changed"])
        self.assertIn("幂等", plan["reason"])

    def test_换tag视为变更(self):
        plan = deploy.plan_up("dev", "dev2")
        self.assertTrue(plan["changed"])

    def test_首次部署视为变更(self):
        plan = deploy.plan_up("", "dev")
        self.assertTrue(plan["changed"])


class TestComposeAndImage(unittest.TestCase):
    """镜像与编排的**关键不变量**（用文本断言锁住，改坏了会红）。"""

    def setUp(self):
        with io.open(os.path.join(ROOT, "Dockerfile"), encoding="utf-8") as fh:
            self.dockerfile = fh.read()
        with io.open(os.path.join(ROOT, "docker-compose.yml"), encoding="utf-8") as fh:
            self.compose = fh.read()

    def test_镜像不以root运行(self):
        self.assertIn("USER finguard", self.dockerfile)
        self.assertNotIn("USER root", self.dockerfile)

    def test_镜像带健康检查且不依赖curl(self):
        self.assertIn("HEALTHCHECK", self.dockerfile)
        self.assertIn("urllib.request", self.dockerfile)
        # 只看**可执行行**：注释里提到「不引入 curl」不算用 curl
        code_lines = [line for line in self.dockerfile.splitlines()
                      if not line.strip().startswith("#")]
        code = "\n".join(code_lines)
        self.assertNotIn("curl", code)

    def test_镜像不拷贝数据与密钥(self):
        self.assertIn("COPY --chown=finguard:finguard src /app/src", self.dockerfile)
        for forbidden in ("COPY . ", "COPY data", "COPY .env"):
            self.assertNotIn(forbidden, self.dockerfile)

    def test_编排带健康检查与资源上限(self):
        for key in ("healthcheck:", "mem_limit:", "cpus:", "stop_grace_period:"):
            self.assertIn(key, self.compose, "编排缺少 %s" % key)

    def test_编排卷按环境命名(self):
        self.assertIn("FINGUARD_PROJECT", self.compose)

    def test_编排里没有硬编码密钥(self):
        for key in ("API_KEY", "PASSWORD", "SECRET"):
            self.assertNotIn(key, self.compose)


class TestDryRun(unittest.TestCase):
    """演练不污染历史——但此前这条断言查的是**错误路径**。

    `_record` 写 `deploy.log_path(root)` = `<root>/deployments/deploy_log.jsonl`，
    旧测试查 `<root>/deploy_log.jsonl`：一个从不存在的路径，读永远是 []。
    把 dry-run 分支改成「演练也写记录」，旧断言照样全绿（评审 9.1 修正）。
    """

    def test_dry_run不写部署记录(self):
        tmp = tempfile.mkdtemp(prefix="finguard-deploy-")
        deploy._record(tmp, "dev", "up", "dev", True, detail="演练",
                       dry_run=True)
        self.assertEqual(deploy.read_records(deploy.log_path(tmp)), [],
                         "dry-run 污染了部署历史——回滚会挑到没执行过的版本")
        # 配对断言：正常路径**必须**写得出去（否则上一条是永真断言）
        deploy._record(tmp, "dev", "up", "dev", True, detail="实做")
        records = deploy.read_records(deploy.log_path(tmp))
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["action"], "up")


class TestComposeEnvironment(unittest.TestCase):
    """编排的环境注入路径（评审 9.1 修正后新增）。"""

    def setUp(self):
        with io.open(os.path.join(ROOT, "docker-compose.yml"),
                     encoding="utf-8") as fh:
            self.compose = fh.read()
        with io.open(os.path.join(ROOT, ".dockerignore"), encoding="utf-8") as fh:
            self.dockerignore = fh.read()

    def test_容器env_file跟着FINGUARD_ENV走(self):
        """此前 `${FINGUARD_ENV_FILE:-deploy/env/dev.env}` 且 FINGUARD_ENV_FILE
        全仓库无人设置——三套环境的容器永远吃到 dev.env，模型档位串环境。
        只看**非注释行**（历史缺陷写在注释里供人理解，不算复活）。"""
        self.assertIn("deploy/env/${FINGUARD_ENV:-dev}.env", self.compose)
        code = "\n".join(l for l in self.compose.splitlines()
                         if not l.strip().startswith("#"))
        self.assertNotIn("FINGUARD_ENV_FILE", code)

    def test_编排声明演示形态(self):
        """prod 用这份编排起服务必须被入口拒绝（机制，不是自觉）。"""
        self.assertIn("FINGUARD_DEPLOY_MODE: demo", self.compose)

    def test_构建上下文排除数据与文档(self):
        """镜像靠 `COPY src` 保持干净，但排除清单要在**声明层**也成立：
        data/（含金标答案）、docs/、tests/、scripts/ 不得留在构建上下文。"""
        for pattern in ("data/", "docs/", ".env", "tests/"):
            self.assertIn(pattern, self.dockerignore,
                          ".dockerignore 缺少排除：%s" % pattern)

    def test_prod用演示入口被拒绝(self):
        import importlib
        import sys
        api_main_name = "finguard.api.__main__"
        mod = importlib.import_module(api_main_name)
        self.assertNotEqual(mod.startup_block_reason("prod", "demo"), "")
        self.assertEqual(mod.startup_block_reason("dev", "demo"), "")
        self.assertEqual(mod.startup_block_reason("prod", "prod"), "")


if __name__ == "__main__":
    unittest.main()
