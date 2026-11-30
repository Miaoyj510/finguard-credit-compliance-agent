# -*- coding: utf-8 -*-
"""身份与鉴权（PRD 9.4 权限模型 · 选型轴⑩）。

分层：

    models.py    Principal / AuthResult / SignToken + 细分错误族
    roles.py     PRD 9.4 的角色与权限矩阵（可执行版）
    provider.py  IdentityProvider 抽象接口（换实现只加一个类）
    local.py     自建账号与角色体系（候选 B）——含会话与一次性签核令牌
    oidc.py      机构统一认证接入骨架（候选 A）——未接入时明确不可用

**这个包解决评审意见 A5 的根因**：此前签核人身份是**调用方构造的对象**，
没有任何「这个人是谁」的认证层——登录页走的是演示路径，签核人身份全凭调用方声明。
现在有了账号、口令、会话与**一次性签核令牌**：签核从「声明」变成「证明」。
"""
from __future__ import annotations

from typing import Any, Optional

from .local import LocalIdentityProvider
from .models import (
    AccountDisabledError,
    AccountLockedError,
    AuthError,
    AuthorizationError,
    AuthResult,
    CredentialsError,
    IdentityProviderUnavailable,
    Principal,
    SessionExpiredError,
    SignToken,
    SignTokenError,
)
from .oidc import OIDC_SETUP_SPEC, OidcIdentityProvider
from .provider import IdentityProvider, TokenVerifier
from .roles import (
    GATE_ROLES,
    ROLES,
    RoleSpec,
    authority_level_for,
    can_publish_rule,
    can_read_case_scope,
    can_sign_gate,
    describe_matrix,
    role_for,
)

__all__ = [
    "AccountDisabledError", "AccountLockedError", "AuthError", "AuthorizationError",
    "AuthResult", "CredentialsError", "IdentityProviderUnavailable", "Principal",
    "SessionExpiredError", "SignToken", "SignTokenError",
    "LocalIdentityProvider", "OidcIdentityProvider", "OIDC_SETUP_SPEC",
    "IdentityProvider", "TokenVerifier",
    "ROLES", "GATE_ROLES", "RoleSpec", "authority_level_for", "can_publish_rule",
    "can_read_case_scope", "can_sign_gate", "describe_matrix", "role_for",
    "SignTokenVerifier",
]


class SignTokenVerifier(TokenVerifier):
    """把身份提供方的「消费令牌」适配成闸门要的「校验令牌」。

    闸门只调用 ``verify()``，不关心背后是本地账号还是机构 IdP。
    校验即**消费**（一次性）——因此一次失败的签核尝试也会烧掉这枚令牌，
    需要重新申请。这是刻意的：令牌是「一次签核机会」，不是「一个身份证明」。
    """

    def __init__(self, provider: IdentityProvider) -> None:
        self.provider = provider

    def verify(
        self,
        token: str,
        *,
        case_id: str = "",
        gate_id: str = "",
        action: str = "签核",
        account_id: str = "",
        device_fingerprint: str = "",
    ) -> bool:
        from .models import SignTokenError as _SignTokenError

        try:
            self.provider.consume_sign_token(
                token,
                case_id=case_id,
                gate_id=gate_id,
                action=action,
                account_id=account_id,
                device_fingerprint=device_fingerprint,
            )
            return True
        except _SignTokenError:
            return False
