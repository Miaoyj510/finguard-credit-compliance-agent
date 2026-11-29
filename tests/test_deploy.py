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

    def test_记录追加写且可读回(self):
        deploy.append_record(self.path, {"env": "dev", "action": "up", "ok": True,
                                         "tag": "dev"})
        deploy.append_record(self.path, {"env": "dev", "action": "verify", "ok": True,
                                         "tag": "dev"})
        records = deploy.read_records(self.path)
        self.assertEqual(len(records), 2)
        self.assertEqual(records[0]["action"], "up")

    def test_坏行不致命(self):
        with io.open(self.path, "w", encoding="utf-8") as fh:
            fh.write('{"env": "dev", "action": "up", "ok": true, "tag": "dev"}\n')
            fh.write("这一行不是 JSON\n")
        records = deploy.read_records(self.path)
        self.assertEqual(len(records), 1)

    def test_回滚目标跳过失败记录(self):
        records = [
            {"env": "dev", "action": "up", "ok": True, "tag": "v1"},
            {"env": "dev", "action": "up", "ok": False, "tag": "v2"},
            {"env": "dev", "action": "up", "ok": True, "tag": "v3"},
        ]
        self.assertEqual(deploy.last_success_tag(records, "dev", "v3"), "v1")

    def test_回滚目标不取同tag(self):
        records = [{"env": "dev", "action": "up", "ok": True, "tag": "v1"}]
        self.assertIsNone(deploy.last_success_tag(records, "dev", "v1"))

    def test_回滚目标不跨环境(self):
        records = [{"env": "staging", "action": "up", "ok": True, "tag": "v1"}]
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
    def test_dry_run不写部署记录(self):
        tmp = tempfile.mkdtemp(prefix="finguard-deploy-")
        path = os.path.join(tmp, "deploy_log.jsonl")
        deploy._record(tmp, "dev", "up", "dev", True, detail="演练", dry_run=True)
        self.assertEqual(deploy.read_records(path), [])


if __name__ == "__main__":
    unittest.main()
