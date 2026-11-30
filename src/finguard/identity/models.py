# -*- coding: utf-8 -*-
"""身份与权限的领域模型（PRD 9.4 · 选型轴⑩ 身份与鉴权）。

**这里回答的问题是「这个人是谁、他能干什么」**，不是「他说了什么」。
与切片 5 的闸门衔接点只有一个：``Principal.to_signer()`` —— 把身份服务的
主体转成闸门认识的 ``Signer``。闸门那边**不认识**任何具体实现，
它只校验「岗位 + 授权层级 + 案件类型」与「实名 + 设备指纹 + IP」。

错误族刻意细分：认证失败（凭据错）、账户被锁、账户被停用、会话过期、
权限不足、令牌无效——**处置动作各不相同**（重试 / 等解锁 / 找管理员 / 重新登录 /
申请授权 / 走签核申请），笼统一个「认证失败」会让运维无从下手。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Tuple

__all__ = [
    "AuthError",
    "CredentialsError",
    "AccountLockedError",
    "AccountDisabledError",
    "SessionExpiredError",
    "AuthorizationError",
    "SignTokenError",
    "IdentityProviderUnavailable",
    "Principal",
    "AuthResult",
    "SignToken",
]


# ---------------------------------------------------------------- 错误族
class AuthError(Exception):
    """身份与鉴权错误的基类。"""


class CredentialsError(AuthError):
    """凭据错误（账号或密码不对）。**对外文案不得区分二者**（防账号枚举）。"""


class AccountLockedError(AuthError):
    """账户因连续失败被临时锁定。"""


class AccountDisabledError(AuthError):
    """账户被停用（离职 / 调岗）。"""


class SessionExpiredError(AuthError):
    """会话过期或已被撤销。"""


class AuthorizationError(AuthError):
    """身份有效，但**无权**做这件事（权限不足 / 职责分离冲突）。"""


class SignTokenError(AuthError):
    """签核令牌无效、已使用、已过期或绑定不匹配。"""


class IdentityProviderUnavailable(AuthError):
    """身份提供方不可用（未配置 / 端点不可达）。**不得静默放行**。"""


# ---------------------------------------------------------------- 主体
@dataclass(frozen=True)
class Principal:
    """已认证的主体（自然人 + 其授权上下文 + 本次会话）。

    与闸门的 ``Signer`` 字段一一对应，但**多两样**：
    ``session_id`` 与 ``authenticated_at``——签核留痕要能追到「哪一次登录」。
    """

    account_id: str
    display_name: str
    role: str
    authority_level: int
    authorized_case_types: Tuple[str, ...] = ()
    device_fingerprint: str = ""
    ip: str = ""
    is_rule_author: bool = False
    is_agent_principal: bool = False
    #: 批量导入式身份一律为 False——闸门 G-2 直接拒收（FR-GATE-03）
    batch_mode: bool = False
    session_id: str = ""
    authenticated_at: str = ""

    def to_signer(self) -> Any:
        """转成闸门认识的 ``Signer``（切片 5 的契约）。

        延迟导入是为了**不让身份层依赖闸门层的加载顺序**——
        闸门那边不认识身份实现，这一边才认识。
        """
        from ..agents.harness.gates import Signer

        return Signer(
            account_id=self.account_id,
            display_name=self.display_name,
            role=self.role,
            authority_level=self.authority_level,
            authorized_case_types=tuple(self.authorized_case_types),
            device_fingerprint=self.device_fingerprint,
            ip=self.ip,
            is_rule_author=self.is_rule_author,
            is_agent_principal=self.is_agent_principal,
            batch_mode=self.batch_mode,
        )

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.account_id,
            "display_name": self.display_name,
            "role": self.role,
            "authority_level": self.authority_level,
            "authorized_case_types": list(self.authorized_case_types),
            "device_fingerprint": self.device_fingerprint,
            "ip": self.ip,
            "is_rule_author": self.is_rule_author,
            "is_agent_principal": self.is_agent_principal,
            "batch_mode": self.batch_mode,
            "session_id": self.session_id,
            "authenticated_at": self.authenticated_at,
        }


@dataclass(frozen=True)
class AuthResult:
    """一次认证的结果。"""

    principal: Principal
    session_token: str
    expires_at: str
    session_id: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "account_id": self.principal.account_id,
            "display_name": self.principal.display_name,
            "role": self.principal.role,
            "session_id": self.session_id,
            "expires_at": self.expires_at,
        }


@dataclass(frozen=True)
class SignToken:
    """**一次性**签核令牌。

    为什么要有它：闸门校验的是「岗位 + 层级 + 案件类型 + 实名 + 设备 + IP」，
    这些都来自**调用方构造的对象**。若没有令牌，任意代码都能伪造一个
    ``Signer`` 直接签核——身份是"声明"的，不是"证明"的。

    令牌把「证明」这一步交给身份服务：
    签发时绑定 (账号, 设备, 案件, 案件类型, 闸门, 动作)，短时效、**用过即废**，
    于是「代签」与「重放」在技术上都不成立。
    """

    token: str
    account_id: str
    device_fingerprint: str
    case_id: str
    case_type: str
    gate_id: str
    action: str
    issued_at: str
    expires_at: str

    def binding(self) -> Dict[str, str]:
        return {
            "account_id": self.account_id,
            "device_fingerprint": self.device_fingerprint,
            "case_id": self.case_id,
            "case_type": self.case_type,
            "gate_id": self.gate_id,
            "action": self.action,
        }

    def to_dict(self) -> Dict[str, Any]:
        data = self.binding()
        data.update({"issued_at": self.issued_at, "expires_at": self.expires_at})
        return data
