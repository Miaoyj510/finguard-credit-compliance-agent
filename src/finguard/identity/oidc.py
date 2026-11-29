# -*- coding: utf-8 -*-
"""机构统一认证接入（PRD 7.6.7 选型轴⑩ 候选 A）。

**生产默认走这条路**：对接机构现有 IAM / 统一认证（OIDC / SAML），
而不是自建账号体系。

本模块只做两件事：

    1. 把**接入点**与**配置口径**定死（issuer / client_id / scope / 回调地址）；
    2. 在**未接入**时**明确不可用**——不静默回退到本地账号、不放行。

⚠ 为什么没有实现完整的 OIDC 授权码流程：本项目**没有可对接的真实 IdP**
（无测试租户、无客户端凭据），写出来也无法验证——那属于「写了但没测过」，
比不写更危险。因此这里给出**明确的接入规格**与**不可用语义**，
等拿到机构 IdP 的 issuer / client_id 后，按规格实现 ``_exchange_code``
即可，**闸门与业务层不受影响**（它们只认识 ``IdentityProvider`` 接口）。

切换条件（PRD 7.6.7 轴⑩）：客户方**有**统一认证 → 用本类；
**没有** → 用自建账号体系（``local.py``），且必须补足审计与职责分离。
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from .models import (
    AuthResult,
    IdentityProviderUnavailable,
    Principal,
    SignToken,
)
from .provider import IdentityProvider

__all__ = ["OidcIdentityProvider", "OIDC_SETUP_SPEC"]


#: 接入机构 IdP 时需要落实的规格（缺一项即视为未接入）
OIDC_SETUP_SPEC: Dict[str, Any] = {
    "issuer": "IdP 的 issuer（如 https://id.example.internal/realms/finguard）",
    "client_id": "客户端标识（只申请必要的 scope）",
    "client_secret": "客户端密钥——**由密钥管理托管，不落盘**（PRD 11.2）",
    "redirect_uri": "回调地址（须与 IdP 侧登记一致）",
    "scopes": ["openid", "profile", "roles", "case_types", "authority_level"],
    "claims_mapping": {
        "sub": "account_id（实名账号，须与签核留痕一致）",
        "name": "display_name",
        "role": "role（须落在 PRD 9.4 角色表内，否则拒收）",
        "authority_level": "authority_level（授权层级）",
        "case_types": "authorized_case_types（可签核案件类型）",
    },
    "notes": [
        "IdP 须支持**强制登出**与**会话撤销**通知，否则本地无法主动踢下线",
        "属性缺失或角色未知时**拒收**（不默认给权限）",
        "生产启用前须过 PP-1 / PP-2（数据条款与跨境）法务确认（PRD 7.7.6）",
    ],
}


class OidcIdentityProvider(IdentityProvider):
    """OIDC 接入骨架（未接入时**明确不可用**）。"""

    name = "oidc"

    def __init__(
        self,
        issuer: str = "",
        client_id: str = "",
        *,
        client_secret: str = "",
        redirect_uri: str = "",
        scopes: Optional[Any] = None,
    ) -> None:
        self.issuer = issuer
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        # scopes 是**列表**（OIDC 的 scope 本来就是字符串列表）
        self.scopes = list(scopes or OIDC_SETUP_SPEC["scopes"])

    # ---------------------------------------------------------------- 守卫
    def _require_ready(self) -> None:
        missing = []
        if not self.issuer:
            missing.append("issuer")
        if not self.client_id:
            missing.append("client_id")
        if not self.client_secret:
            missing.append("client_secret")
        if not self.redirect_uri:
            missing.append("redirect_uri")
        if missing:
            raise IdentityProviderUnavailable(
                "OIDC 尚未接入（缺 %s）：按 OIDC_SETUP_SPEC 落实后实现授权码交换；"
                "**未接入时不得回退到本地账号、也不得放行**" % "、".join(missing))

    # ---------------------------------------------------------------- 接口
    def authenticate(
        self,
        account_id: str,
        password: str,
        *,
        device_fingerprint: str = "",
        ip: str = "",
    ) -> AuthResult:
        """OIDC 下**不存在本地口令认证**——口令由 IdP 校验。"""
        self._require_ready()
        raise IdentityProviderUnavailable(
            "OIDC 模式下本地口令认证已禁用，应走授权码流程")

    def verify_session(self, token: str) -> Principal:
        self._require_ready()
        raise IdentityProviderUnavailable("OIDC 会话校验待接入 IdP 后实现")

    def revoke_session(self, token: str) -> bool:
        self._require_ready()
        raise IdentityProviderUnavailable("OIDC 会话撤销待接入 IdP 后实现")

    def authorize_sign(
        self,
        principal: Principal,
        *,
        case_id: str,
        case_type: str,
        gate_id: str,
        action: str = "签核",
    ) -> SignToken:
        self._require_ready()
        raise IdentityProviderUnavailable("OIDC 签核令牌待接入 IdP 后实现")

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
        self._require_ready()
        raise IdentityProviderUnavailable("OIDC 签核令牌校验待接入 IdP 后实现")

    def setup_status(self) -> Dict[str, Any]:
        """接入状态自检（部署前查一遍，少项就别开）。"""
        missing = [k for k in ("issuer", "client_id", "client_secret", "redirect_uri")
                   if not getattr(self, k)]
        return {
            "provider": self.name,
            "ready": not missing,
            "missing": missing,
            "scopes": self.scopes,
            "spec": OIDC_SETUP_SPEC,
        }
