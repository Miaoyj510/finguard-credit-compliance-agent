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

__all__ = ["default_config_path", "load_registry", "price_table_from_registry"]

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
