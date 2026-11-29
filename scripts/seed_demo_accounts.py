#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""预置**演示账号**（切片 9.3-b · 评审意见 A5 闭环）。

登录页上的「按岗位快速进入」需要**服务端真实存在**的账号——
所以账号必须由本脚本写进本地身份库，而不是前端那张对照表。

纪律：

    · 账号与口令**全部是合成的**（Demo-…-2026），不含任何真实人员信息；
    · 身份库默认在**本地**（``data/identity.db``），已被 .gitignore 排除；
    · 脚本**幂等**：重复执行只是把演示账号重置回初始口令；
    · **不碰任何真实机构账号**——只写这几个固定的演示账号号段。

用法::

    python scripts/seed_demo_accounts.py                 # 写默认身份库
    python scripts/seed_demo_accounts.py --db path.db    # 指定库
"""
from __future__ import annotations

import argparse
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from finguard.identity import LocalIdentityProvider   # noqa: E402

#: 演示账号表（全部合成）
DEMO_ACCOUNTS = (
    ("FG-U2", "Demo-GATEA-2026", "合规员甲（演示）", "内控合规审查岗",
     ("corp_credit_review",), False),
    ("FG-L3", "Demo-GATEB-2026", "研判员乙（演示）", "风险研判岗",
     ("corp_credit_review",), False),
    ("FG-L4", "Demo-GATEC-2026", "贷后员丙（演示）", "贷后管理岗",
     ("post_monitoring",), False),
    ("FG-L6", "Demo-AUDIT-2026", "稽核员丁（演示）", "内审稽核岗",
     ("corp_credit_review",), False),
)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="预置演示账号（合成数据）")
    parser.add_argument("--db", default=os.path.join(ROOT, "data", "identity.db"),
                        help="身份库路径")
    args = parser.parse_args(argv)

    directory = os.path.dirname(os.path.abspath(args.db))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    provider = LocalIdentityProvider(args.db)
    try:
        for account_id, password, name, role, case_types, is_author in DEMO_ACCOUNTS:
            provider.create_account(
                account_id, password,
                display_name=name, role=role,
                authorized_case_types=case_types,
                is_rule_author=is_author,
            )
        print("已写入 %d 个演示账号 → %s" % (len(DEMO_ACCOUNTS), args.db))
        print("-" * 68)
        print("%-8s %-16s %-14s %s" % ("账号", "口令（合成）", "岗位", "可签核"))
        for account_id, password, name, role, _case_types, _a in DEMO_ACCOUNTS:
            from finguard.identity.roles import can_sign_gate
            gates = [g for g in ("GATE-A", "GATE-B", "GATE-C") if can_sign_gate(role, g)]
            print("%-8s %-16s %-14s %s"
                  % (account_id, password, role, "、".join(gates) or "只读"))
        print("-" * 68)
        print("⚠ 这些是**合成演示账号**，仅用于本地演示环境；不要在任何真实环境复用。")
        print("  以身份模式启动 API：FINGUARD_IDENTITY_DB=%s FINGUARD_REQUIRE_AUTH=1"
              % args.db)
    finally:
        provider.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
