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
from typing import Any, Dict, Optional

from .provider import ModelRegistry

__all__ = [
    "default_config_path",
    "load_registry",
    "price_table_from_registry",
    "price_sources_from_registry",
    "load_dotenv",
    "env_value",
    "dotenv_path",
]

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
