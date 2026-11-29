# -*- coding: utf-8 -*-
"""模型档位配置的读取。

配置是**外置**的（PRD 7.7.1「一份定义，三处部署」）：同一份
``config/model_profiles.json`` 在 dev / staging / prod 三处环境共用，
靠 profile id 区分，不靠改代码。

**默认全关**：三套环境的 profile 默认都是 ``enabled: false``——
没有显式开关与密钥时，系统走模板理由，**不发任何请求**。
生产档位的开启前提是 TB-11（云服务方数据条款）闭环。
"""
from __future__ import annotations

import io
import json
import os
from typing import Any, Dict, Mapping, Optional

from .provider import LLMProvider, ModelProfile, ModelRegistry, ProviderUnavailable

__all__ = [
    "default_config_path",
    "load_registry",
    "price_table_from_registry",
    "price_sources_from_registry",
    "load_dotenv",
    "env_value",
    "dotenv_path",
    # 评审修正新增：三道开关的代码兑现（.env.example 的承诺不是装饰）
    "ENV_LLM_ENABLED", "ENV_MASK_SALT",
    "model_call_block_reason", "build_primary_provider", "mask_registry_from_env",
]

#: 显式开关的环境变量名（.env.example 承诺过的三个控制点）
ENV_LLM_ENABLED = "FINGUARD_LLM_ENABLED"
ENV_MASK_SALT = "FINGUARD_MASK_SALT"

DEFAULT_CONFIG = os.path.join("config", "model_profiles.json")


def default_config_path() -> str:
    """默认配置文件（仓库内相对路径的绝对形式）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(os.path.dirname(os.path.dirname(here)))
    return os.path.join(root, DEFAULT_CONFIG)


def load_registry(path: Optional[str] = None) -> ModelRegistry:
    """读档位配置。文件不存在时返回**空注册表**（不是报错——没配就是没开）。"""
    target = path or default_config_path()
    if not os.path.exists(target):
        return ModelRegistry(())
    with io.open(target, encoding="utf-8") as fh:
        return ModelRegistry.from_config(json.load(fh))


def model_call_block_reason(profile: Optional[ModelProfile],
                            env: Optional[Mapping[str, str]] = None) -> str:
    """模型调用的**前置拒绝理由**；返回 "" 才允许构造真实客户端。

    `.env.example` 与 HANDOFF 承诺过的开关必须由代码兑现，否则「默认关闭」
    只是配置文件里的姿态：
      · FINGUARD_LLM_ENABLED 未显式置 1 → 拒（0 或缺省都是关）；
      · 档位 enabled=false → 拒；
      · 模型名留空 → 拒（不杜撰默认模型）。
    """
    env = os.environ if env is None else env
    flag = str(env.get(ENV_LLM_ENABLED, "")).strip().lower()
    if flag not in ("1", "true", "on", "yes"):
        return "%s 未显式置 1：默认不调用任何模型" % ENV_LLM_ENABLED
    if profile is None:
        return "模型档位不存在：拒绝调用"
    if not profile.enabled:
        return "档位 %s enabled=false：拒绝调用（开启须显式改配置）" % profile.profile_id
    if not profile.primary.model:
        return "档位 %s 未填模型名：拒绝调用（不杜撰默认模型）" % profile.profile_id
    return ""


def build_primary_provider(registry: ModelRegistry, profile_id: str = "",
                           env: Optional[Mapping[str, str]] = None,
                           transport=None) -> LLMProvider:
    """按档位构造提供方客户端——声明的三道开关在这里**真正生效**。"""
    from .minimax import MiniMaxProvider
    profile = registry.get(profile_id)
    reason = model_call_block_reason(profile, env=env)
    if reason:
        raise ProviderUnavailable(reason)
    spec = profile.primary
    if spec.provider != "minimax":
        raise ProviderUnavailable("未实现的提供方：%s" % spec.provider)
    return MiniMaxProvider(model=spec.model, timeout=spec.timeout,
                           max_retries=spec.max_retries, transport=transport)


def mask_registry_from_env(env: Optional[Mapping[str, str]] = None):
    """假名盐只认环境注入（不入库、不给默认值）——缺盐即拒绝构造。"""
    from .egress import MaskRegistry
    env = os.environ if env is None else env
    salt = str(env.get(ENV_MASK_SALT, "")).strip()
    if not salt:
        raise ValueError("%s 未配置：假名盐不落盘、不默认生成" % ENV_MASK_SALT)
    return MaskRegistry(salt)


def price_table_from_registry(registry: ModelRegistry) -> Dict[str, Dict[str, float]]:
    """从档位配置汇总单价表（**没配就是没有**，不猜）。"""
    table: Dict[str, Dict[str, float]] = {}
    for profile in registry.profile_ids():
        spec = registry.get(profile).primary
        if spec.price_per_million and spec.model:
            table[spec.model] = dict(spec.price_per_million)
        fallback = registry.get(profile).fallback
        if fallback and fallback.price_per_million and fallback.model:
            table[fallback.model] = dict(fallback.price_per_million)
    return table


def price_sources_from_registry(registry: ModelRegistry) -> Dict[str, str]:
    """单价出处与读取日期（报告里要能回答「这个价是哪来的、什么时候看的」）。"""
    sources: Dict[str, str] = {}
    for profile in registry.profile_ids():
        for spec in (registry.get(profile).primary, registry.get(profile).fallback):
            if spec is None or not spec.model:
                continue
            if spec.price_source:
                sources[spec.model] = "%s（读取日期 %s）" % (
                    spec.price_source, spec.price_checked_at or "未记录")
    return sources


# ---------------------------------------------------------------- .env
def dotenv_path() -> str:
    """仓库根目录下的 ``.env``（**已被 .gitignore 排除**，不进仓库）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    root = os.path.dirname(os.path.dirname(os.path.dirname(here)))
    return os.path.join(root, ".env")


def load_dotenv(path: Optional[str] = None, *, override: bool = False) -> Dict[str, str]:
    """读 ``.env`` 到 ``os.environ``。

    规则刻意保守：

        · **只认** ``KEY=VALUE``（忽略 ``export`` 前缀、注释、空行）；
        · **不覆盖**已存在的环境变量（``override=False``）——
          真实环境变量优先于文件，容器里的注入优先于本地文件；
        · 值两侧的引号会被去掉；``#`` 之后的行内注释不解析（避免误删值）；
        · **永不打印**文件内容——密钥不进日志。
    """
    target = path or dotenv_path()
    loaded: Dict[str, str] = {}
    if not os.path.exists(target):
        return loaded
    with io.open(target, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("export "):
                line = line[len("export "):].strip()
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ("\"", "'"):
                value = value[1:-1]
            if not key:
                continue
            loaded[key] = value
            if override or key not in os.environ:
                os.environ[key] = value
    return loaded


def env_value(key: str, default: str = "") -> str:
    """读环境变量（先看进程环境，再看 .env 文件）。"""
    value = os.environ.get(key, "")
    if value:
        return value
    load_dotenv()
    return os.environ.get(key, default)
