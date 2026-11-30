# -*- coding: utf-8 -*-
"""身份提供方接口（PRD 7.6.7 选型轴⑩ 身份与鉴权）。

**抽象层按「可替换」设计**：生产默认候选 A（对接机构现有 IAM / OIDC），
自建账号体系是候选 B（客户方无统一认证时启用，须补足审计与职责分离）。
换实现**只加一个类**，产品语义、闸门契约与评测口径都不动。

四个动作，缺一不可：

    authenticate        —— 你是谁（凭据 → 主体 + 会话）
    verify_session      —— 你还是谁吗（会话令牌 → 主体）
    authorize_sign      —— 你能给这件事签字吗（→ **一次性**签核令牌）
    consume_sign_token  —— 签字（令牌用过即废，防代签与重放）

最后两个是**闸门真正需要的东西**：闸门要的从来不是「密码对不对」，
而是「这个人此刻有权为这个案件的这个闸门签字」——而且**说得出是谁**。
"""
from __future__ import annotations

import abc
from typing import Any, Dict, Optional

from .models import AuthResult, Principal, SignToken

__all__ = ["IdentityProvider", "TokenVerifier"]


class IdentityProvider(abc.ABC):
    """身份提供方接口。"""

    name: str = "base"

    @abc.abstractmethod
    def authenticate(
        self,
        account_id: str,
        password: str,
        *,
        device_fingerprint: str = "",
        ip: str = "",
    ) -> AuthResult:
        """凭据认证。失败抛 AuthError 子类。"""

    @abc.abstractmethod
    def verify_session(self, token: str) -> Principal:
        """校验会话令牌，返回主体。过期/撤销抛 SessionExpiredError。"""

    @abc.abstractmethod
    def revoke_session(self, token: str) -> bool:
        """撤销会话（登出 / 强制下线）。返回是否确实撤销了一条。"""

    @abc.abstractmethod
    def authorize_sign(
        self,
        principal: Principal,
        *,
        case_id: str,
        case_type: str,
        gate_id: str,
        action: str = "签核",
    ) -> SignToken:
        """申请签核令牌。

        **必须校验**：岗位有权签该闸门、案件类型在其授权范围内、
        主体不是规则发布人 / 不是 Agent 运行主体、不是批量导入身份。
        不满足抛 AuthorizationError。
        """

    @abc.abstractmethod
    def consume_sign_token(
        self,
        token: str,
        *,
        case_id: str,
        gate_id: str,
        action: str = "签核",
        account_id: str = "",
        device_fingerprint: str = "",
    ) -> Principal:
        """消费签核令牌（**一次性**）。

        校验令牌存在、未使用、未过期，且绑定与本次签核一致
        （案件 / 闸门 / 动作 / 账号 / 设备）。**用过即废**。
        """


class TokenVerifier:
    """闸门侧使用的令牌校验器（鸭子类型，不反向依赖身份实现）。

    闸门模块**不认识**任何具体的身份实现——它只会在配置了校验器时，
    要求签核必须带一枚可验证的令牌。生产接线时必须配置；
    未配置时闸门按既有规则放行，并在签核记录里标注「未接入身份校验」。
    """

    def verify(
        self,
        token: str,
        *,
        case_id: str = "",
        gate_id: str = "",
        action: str = "",
        account_id: str = "",
        device_fingerprint: str = "",
    ) -> bool:
        """返回令牌是否有效且绑定匹配。"""
        raise NotImplementedError
