# -*- coding: utf-8 -*-
"""存储后端工厂（切片 9.8）。

**一句话**：给一个目标串（SQLite 路径或 postgres DSN），拿到一个
**接口一致**的仓库对象——上层（API、回放、评测）不需要知道底下是什么库。

    >>> repo = open_repository("data/finguard.db")            # SQLite
    >>> repo = open_repository("postgresql://user@host/db")   # postgres

**为什么用工厂而不是到处 if**：生产形态与演示形态的切换点收敛到**一处**，
就不会出现「某个脚本还硬编码着 SQLite 路径」这种漏改——漏改在评审里是
「生产形态未经真实验证」的常见成因。

**纪律**：postgres 分支**不做静默降级**。缺依赖、连不上、认证失败一律
抛错退出，绝不偷偷退回 SQLite——那会让「以为在生产形态跑的演示」变成
假象，而假象正是本项目最忌讳的东西。
"""
from __future__ import annotations

import os
from typing import Any

__all__ = ["open_repository", "is_postgres_target", "backend_of"]


#: postgres 连接串的两种前缀
PG_SCHEMES = ("postgres://", "postgresql://")


def is_postgres_target(target: str) -> bool:
    """目标串是否是 postgres DSN。"""
    t = (target or "").strip().lower()
    return t.startswith(PG_SCHEMES)


def backend_of(target: str) -> str:
    """目标串对应的后端名（``"postgres"`` / ``"sqlite"``）。"""
    return "postgres" if is_postgres_target(target) else "sqlite"


def open_repository(target: str) -> Any:
    """按目标串开后端仓库。

    * ``postgresql://`` / ``postgres://`` → ``PostgresRepository``
    * 其他（含 ``:memory:`` 与普通路径）    → ``Repository``（SQLite）

    postgres 的失败一律**抛出**，不降级。
    """
    if is_postgres_target(target):
        from .postgres_repo import PostgresRepository
        return PostgresRepository(target)
    if target != ":memory:":
        directory = os.path.dirname(os.path.abspath(target))
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
    from .persistence import Repository
    return Repository(target)
