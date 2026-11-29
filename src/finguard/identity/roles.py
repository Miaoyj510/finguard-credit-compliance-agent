# -*- coding: utf-8 -*-
"""角色与权限矩阵（PRD 9.4）。

**这张表是 PRD 9.4 的机器可读版**，不是我的发明：
角色、层级、可读可写范围、签核权、发布权，逐格照抄 PRD 的矩阵，
只有「授权层级数字」是**从既有闸门规格反推**的（GATE-A 要求 ≥2、GATE-B ≥3、
GATE-C ≥2），不另造一套等级。

三条权限原则（PRD 9.4）在这里落成可执行的判定：

    1. **职责分离**——规则发布人 ≠ 规则作者 ≠ 案件签核人；
    2. **只读优先**——Agent 与系统集成账号一律只读，写入仅经人工操作；
    3. **最小披露**——个案默认脱敏，跨案件统计在聚合视图层做。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Mapping, Optional, Tuple

__all__ = [
    "RoleSpec",
    "ROLES",
    "ROLE_NAMES",
    "GATE_ROLES",
    "role_for",
    "authority_level_for",
    "can_sign_gate",
    "can_publish_rule",
    "can_read_case_scope",
    "can_write_rule",
    "describe_matrix",
]


@dataclass(frozen=True)
class RoleSpec:
    """一个角色的权限画像。"""

    level: str                    # L1 ~ L7
    role: str                     # 岗位名（与闸门规格里的 role 对齐）
    authority_level: int          # 授权层级（越大权限越高）
    rule_read: str                # all / effective / none
    rule_write: bool
    doc_read: str
    fact_read: str                # all / scoped / masked / none
    case_read: str                # all / scoped / audit / none
    case_write: str               # scoped / none
    sign_gates: Tuple[str, ...]   # 可签核的闸门（GATE-A/B/C）
    publish_rule: bool            # 规则发布权（须双人复核，不可自审）
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "level": self.level,
            "role": self.role,
            "authority_level": self.authority_level,
            "rule_read": self.rule_read,
            "rule_write": self.rule_write,
            "doc_read": self.doc_read,
            "fact_read": self.fact_read,
            "case_read": self.case_read,
            "case_write": self.case_write,
            "sign_gates": list(self.sign_gates),
            "publish_rule": self.publish_rule,
            "note": self.note,
        }


#: PRD 9.4 的权限矩阵（逐格照抄；授权层级由既有闸门规格反推）
ROLES: Mapping[str, RoleSpec] = {
    "制度与内控管理岗": RoleSpec(
        level="L1", role="制度与内控管理岗", authority_level=4,
        rule_read="all", rule_write=True, doc_read="all",
        fact_read="masked", case_read="scoped", case_write="scoped",
        sign_gates=(), publish_rule=True,
        note="可发布版本（须双人复核，不可自审）"),
    "内控合规审查岗": RoleSpec(
        level="L2", role="内控合规审查岗", authority_level=2,
        rule_read="all", rule_write=False, doc_read="all",
        fact_read="scoped", case_read="scoped", case_write="scoped",
        sign_gates=("GATE-A",), publish_rule=False),
    "风险研判岗": RoleSpec(
        level="L3", role="风险研判岗", authority_level=3,
        rule_read="all", rule_write=False, doc_read="all",
        fact_read="scoped", case_read="scoped", case_write="scoped",
        sign_gates=("GATE-B",), publish_rule=False),
    "贷后管理岗": RoleSpec(
        level="L4", role="贷后管理岗", authority_level=2,
        rule_read="all", rule_write=False, doc_read="all",
        fact_read="scoped", case_read="scoped", case_write="scoped",
        sign_gates=("GATE-C",), publish_rule=False),
    "授信审查岗": RoleSpec(
        level="L5", role="授信审查岗", authority_level=1,
        rule_read="effective", rule_write=False, doc_read="effective",
        fact_read="scoped", case_read="scoped", case_write="scoped",
        sign_gates=(), publish_rule=False,
        note="无签核权"),
    "内审稽核岗": RoleSpec(
        level="L6", role="内审稽核岗", authority_level=2,
        rule_read="all", rule_write=False, doc_read="all",
        fact_read="masked", case_read="audit", case_write="none",
        sign_gates=(), publish_rule=False,
        note="只读取证视图，无签核权"),
    "运维/系统管理员": RoleSpec(
        level="L7", role="运维/系统管理员", authority_level=1,
        rule_read="none", rule_write=False, doc_read="none",
        fact_read="none", case_read="none", case_write="none",
        sign_gates=(), publish_rule=False,
        note="无内容读；仅读写审计日志元数据"),
}

ROLE_NAMES: Tuple[str, ...] = tuple(ROLES.keys())

#: 闸门 -> 负责岗位（PRD 8.7 / 切片 5 的闸门规格）
GATE_ROLES: Mapping[str, str] = {
    "GATE-A": "内控合规审查岗",
    "GATE-B": "风险研判岗",
    "GATE-C": "贷后管理岗",
}


def role_for(role_name: str) -> RoleSpec:
    """取角色画像。**未知岗位直接报错**——不默认给权限。"""
    spec = ROLES.get(role_name)
    if spec is None:
        raise KeyError("未知岗位：%r（合法：%s）" % (role_name, "、".join(ROLE_NAMES)))
    return spec


def authority_level_for(role_name: str) -> int:
    return role_for(role_name).authority_level


def can_sign_gate(role_name: str, gate_id: str) -> bool:
    """该岗位能否签该闸门（**只看职责**，不含案件类型与层级）。"""
    return gate_id in role_for(role_name).sign_gates


def can_publish_rule(role_name: str) -> bool:
    """该岗位能否发布规则版本（发布权唯一，且须双人复核）。"""
    return role_for(role_name).publish_rule


def can_read_case_scope(role_name: str) -> str:
    """个案读取范围（all / scoped / audit / none）。"""
    return role_for(role_name).case_read


def can_write_rule(role_name: str) -> bool:
    return role_for(role_name).rule_write


def describe_matrix() -> Dict[str, Any]:
    """整张矩阵（导出给文档与评审用）。"""
    return {
        "roles": [spec.to_dict() for spec in ROLES.values()],
        "gate_roles": dict(GATE_ROLES),
        "principles": [
            "职责分离：规则发布人 ≠ 规则作者 ≠ 案件签核人",
            "只读优先：Agent 与系统集成账号一律只读业务数据",
            "最小披露：个案默认脱敏，跨案件统计在聚合视图层进行",
        ],
    }
