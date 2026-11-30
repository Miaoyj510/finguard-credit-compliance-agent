# -*- coding: utf-8 -*-
"""机构统一认证接入（PRD 7.6.7 选型轴⑩ 候选 A）。

**生产默认走这条路**：对接机构现有 IAM / 统一认证（OIDC / SAML），
而不是自建账号体系。

本模块只做两件事：

    1. 把**接入点**与**配置口径**定死（issuer / client_id / scope / 回调地址）；
    2. 在**未接入**时**明确不可用**——不静默回退到本地账号、不放行。

⚠ **切片 10.1 的变化**：授权码流程**已实现并用本地 mock IdP 端到端验证**
（``identity/mock_idp.py`` + ``tests/test_oidc_mock.py``）。
评审方对 9.3 的原话是「没有真实 IdP 的 OIDC 代码是**写了没测过**，比不写危险」——
所以本切片没有停在规格，而是把**协议路径**跑通了：
发现文档 → 授权码 → 令牌交换 → id_token 验签 → claims 映射 → 建会话 → 签核。

**仍然没做、也仍然要做**：**机构真实 IdP 的接入**（issuer / client_id / 密钥 /
回调登记）——那需要客户方提供租户，是 **GATE-8 上线前提**，不是代码注释。
本模块把接缝留好了：换掉 issuer 与验签算法即可，**claims 映射与拒绝逻辑一字不改**。

**验签算法的可换性**：mock IdP 用 HS256（标准库没有 JWT 库），
真实 IdP 多用 RS256。所以**验签入口是 ``verify_id_token``**——
换实现即可，上层不感知。

切换条件（PRD 7.6.7 轴⑩）：客户方**有**统一认证 → 用本类；
**没有** → 用自建账号体系（``local.py``），且必须补足审计与职责分离。
"""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, Mapping, Optional, Tuple

from .models import (
    AuthError,
    AuthResult,
    IdentityProviderUnavailable,
    Principal,
    SignToken,
)
from .provider import IdentityProvider
from .roles import role_for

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
        session_store: Optional[Any] = None,
        verify: Optional[Any] = None,
    ) -> None:
        self.issuer = issuer
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        # scopes 是**列表**（OIDC 的 scope 本来就是字符串列表）
        self.scopes = list(scopes or OIDC_SETUP_SPEC["scopes"])
        #: **会话存储**：OIDC 只负责「证明你是谁」，
        #: 会话、签核令牌、审计仍由本地身份库管（PRD 9.4 的权限矩阵不变）。
        #: 传入 ``LocalIdentityProvider`` 实例即可复用同一套语义。
        self.session_store = session_store
        #: **id_token 验签函数**：``(token, secret, issuer, audience) -> claims``。
        #: 默认用 ``identity.mock_idp.verify_id_token``（HS256）。
        #: 接真实 IdP（RS256）时换成对应实现，**上层不感知**。
        self._verify = verify
        self._discovery: Dict[str, Any] = {}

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

    # ---------------------------------------------------------------- 发现
    def discover(self, *, timeout: float = 10.0) -> Dict[str, Any]:
        """读 IdP 的发现文档（``/.well-known/openid-configuration``）。

        端点**从发现文档取**，不写死——真实 IdP 的端点路径可能不同。
        """
        if self._discovery:
            return self._discovery
        if not self.issuer:
            raise IdentityProviderUnavailable("未配置 issuer")
        url = self.issuer.rstrip("/") + "/.well-known/openid-configuration"
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            raise IdentityProviderUnavailable(
                "OIDC 发现文档取不到（%s）：%s" % (url, exc))
        if payload.get("issuer") != self.issuer.rstrip("/"):
            raise IdentityProviderUnavailable(
                "发现文档 issuer 与配置不一致：%r" % payload.get("issuer"))
        self._discovery = payload
        return payload

    def authorization_url(self, *, login_hint: str = "", nonce: str = "",
                          state: str = "") -> str:
        """拼授权跳转地址（前端拿它跳 IdP）。"""
        discovery = self.discover()
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "scope": " ".join(self.scopes),
        }
        if login_hint:
            params["login_hint"] = login_hint
        if nonce:
            params["nonce"] = nonce
        if state:
            params["state"] = state
        endpoint = discovery.get("authorization_endpoint") or (
            self.issuer.rstrip("/") + "/authorize")
        return endpoint + "?" + urllib.parse.urlencode(params)

    # ---------------------------------------------------------------- 令牌交换
    def _exchange_code(self, code: str, *, timeout: float = 10.0) -> Dict[str, Any]:
        """用授权码换 id_token（**客户端凭据走 HTTP Basic**，符合 OIDC 规范）。"""
        discovery = self.discover()
        endpoint = discovery.get("token_endpoint") or (
            self.issuer.rstrip("/") + "/token")
        form = urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
        }).encode("utf-8")
        basic = ("%s:%s" % (self.client_id, self.client_secret)).encode("utf-8")
        import base64
        request = urllib.request.Request(
            endpoint, data=form, method="POST",
            headers={
                "Content-Type": "application/x-www-form-urlencoded",
                "Authorization": "Basic " + base64.b64encode(basic).decode("ascii"),
            })
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise IdentityProviderUnavailable(
                "令牌交换被 IdP 拒绝（HTTP %d）" % exc.code)
        except Exception as exc:
            raise IdentityProviderUnavailable("令牌交换失败：%s" % exc)
        if not payload.get("id_token"):
            raise IdentityProviderUnavailable("IdP 未返回 id_token")
        return payload

    def _verify_token(self, id_token: str) -> Dict[str, Any]:
        verify = self._verify
        if verify is None:
            from .mock_idp import verify_id_token
            verify = verify_id_token
        try:
            return verify(id_token, self.client_secret,
                          issuer=self.issuer.rstrip("/"),
                          audience=self.client_id)
        except Exception as exc:
            raise AuthError("id_token 校验失败：%s" % exc)

    def _claims_to_principal(self, claims: Mapping[str, Any], *,
                              device_fingerprint: str, ip: str) -> Principal:
        """claims → Principal（**缺一项即拒收**，不默认给权限）。

        拒收的情形：
          · 缺 ``sub``（账号标识）→ 拒
          · 缺 ``role`` 或 role 不在 PRD 9.4 角色表内 → 拒
          · 缺 ``authority_level`` → 拒（不从别处推）
          · ``case_types`` 缺失或为空 → 拒（**最小权限**：不明不给）
        """
        account_id = str(claims.get("sub") or "").strip()
        if not account_id:
            raise AuthError("id_token 缺 sub（账号标识）——拒收")
        role_name = str(claims.get("role") or "").strip()
        if not role_name:
            raise AuthError("id_token 缺 role —— 拒收（不默认给权限）")
        try:
            spec = role_for(role_name)
        except KeyError as exc:
            raise AuthError("id_token 的 role 不在 PRD 9.4 角色表内 —— 拒收：%s" % exc)
        if "authority_level" not in claims or claims.get("authority_level") is None:
            raise AuthError("id_token 缺 authority_level —— 拒收")
        try:
            level = int(claims["authority_level"])
        except (TypeError, ValueError):
            raise AuthError("authority_level 不是整数 —— 拒收")
        case_types = claims.get("case_types")
        if not case_types:
            raise AuthError("id_token 缺 case_types —— 拒收（最小权限）")
        return Principal(
            account_id=account_id,
            display_name=str(claims.get("name") or account_id),
            role=spec.role,
            authority_level=level,
            authorized_case_types=tuple(str(c) for c in case_types),
            device_fingerprint=device_fingerprint,
            ip=ip,
            is_rule_author=False,
            is_agent_principal=False,
            batch_mode=False,
            session_id=str(claims.get("session_id") or ""),
            authenticated_at=str(claims.get("iat") or ""),
        )

    # ---------------------------------------------------------------- 授权码登录
    def authenticate_code(self, code: str, *, device_fingerprint: str = "",
                          ip: str = "") -> AuthResult:
        """**授权码登录**（OIDC 的正路）。

        流程：授权码 → 令牌交换 → id_token 验签 → claims 映射 → 建本地会话。
        任一步失败都**抛错，不降级到本地口令**。
        """
        self._require_ready()
        if not code:
            raise AuthError("缺少授权码")
        payload = self._exchange_code(code)
        claims = self._verify_token(payload["id_token"])
        principal = self._claims_to_principal(
            claims, device_fingerprint=device_fingerprint, ip=ip)
        if self.session_store is None:
            raise IdentityProviderUnavailable(
                "OIDC 模式需要会话存储（session_store）——未配置不得放行")
        token_id, session_id, expires = self.session_store.open_session_for(
            principal, device_fingerprint=device_fingerprint, ip=ip)
        # Principal 是 **frozen dataclass**——不能就地改字段，得造一个新的。
        principal = Principal(
            account_id=principal.account_id,
            display_name=principal.display_name,
            role=principal.role,
            authority_level=principal.authority_level,
            authorized_case_types=principal.authorized_case_types,
            device_fingerprint=principal.device_fingerprint,
            ip=principal.ip,
            is_rule_author=principal.is_rule_author,
            is_agent_principal=principal.is_agent_principal,
            batch_mode=principal.batch_mode,
            session_id=session_id,
            authenticated_at=principal.authenticated_at,
        )
        return AuthResult(
            principal=principal,
            session_token=token_id,
            expires_at=expires,
            session_id=session_id,
        )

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

    def _store(self):
        if self.session_store is None:
            raise IdentityProviderUnavailable(
                "OIDC 模式需要会话存储（session_store）——未配置不得放行")
        return self.session_store

    def verify_session(self, token: str) -> Principal:
        """会话校验走**本地会话存储**（OIDC 只负责登录，会话语义本地统一）。"""
        self._require_ready()
        return self._store().verify_session(token)

    def revoke_session(self, token: str) -> bool:
        self._require_ready()
        return self._store().revoke_session(token)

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
        return self._store().authorize_sign(
            principal, case_id=case_id, case_type=case_type,
            gate_id=gate_id, action=action)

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
        return self._store().consume_sign_token(
            token, case_id=case_id, gate_id=gate_id, action=action,
            account_id=account_id, device_fingerprint=device_fingerprint)

    def setup_status(self) -> Dict[str, Any]:
        """接入状态自检（部署前查一遍，少项就别开）。"""
        missing = [k for k in ("issuer", "client_id", "client_secret", "redirect_uri")
                   if not getattr(self, k)]
        if not missing and self.session_store is None:
            missing.append("session_store")
        return {
            "provider": self.name,
            "ready": not missing,
            "missing": missing,
            "scopes": self.scopes,
            "授权码流程": "**已实现**（切片 10.1，用本地 mock IdP 端到端验证）",
            "机构真实IdP": "**未接入**——需客户方提供 issuer/client_id/密钥，"
                           "属 GATE-8 上线前提，不是代码注释",
            "spec": OIDC_SETUP_SPEC,
        }
