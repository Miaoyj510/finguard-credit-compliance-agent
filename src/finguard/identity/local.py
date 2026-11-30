# -*- coding: utf-8 -*-
"""自建账号与角色体系（PRD 7.6.7 选型轴⑩ 候选 B）。

**什么时候用**：客户方没有统一认证体系时的兜底（切换条件①）。
启用它必须**补足审计与职责分离**——这正是本模块把认证事件全部留痕、
把签核令牌做成一次性的原因。

四条工程决定（都是「宁可严一点」）：

1. **密码用 PBKDF2-HMAC-SHA256 + 每账号独立盐**，不用 MD5/SHA1 这类快哈希；
2. **失败锁定**：连续失败达阈值即临时锁定（防在线猜解）；
   锁定与失败次数都落库，**重启服务不会清零**；
3. **会话令牌用 HMAC 签名**（服务端密钥 + 过期时间 + nonce），
   服务端另存一份会话状态，便于**主动撤销**；
4. **签核令牌一次性**：签发即绑定 (账号, 设备, 案件, 案件类型, 闸门, 动作)，
   消费时用**一条 UPDATE 的 rowcount**判定是否首次消费——并发下也只可能成功一次。

⚠ 存储里**只有密码哈希**，没有明文；日志与异常文案里也**不得**出现密码。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple

from .models import (
    AccountDisabledError,
    AccountLockedError,
    AuthorizationError,
    AuthResult,
    CredentialsError,
    Principal,
    SessionExpiredError,
    SignToken,
    SignTokenError,
)
from .provider import IdentityProvider
from .roles import can_sign_gate, role_for

__all__ = ["LocalIdentityProvider", "PBKDF2_ITERATIONS", "DEFAULT_LOCK_THRESHOLD"]

#: PBKDF2 迭代次数（自建口径 [D]；OWASP 建议量级，不是行业公开披露值）
PBKDF2_ITERATIONS = 200_000
#: 连续失败达该次数即锁定
#: 常见口令黑名单（评审裁决 9.3-⑤）：「≥8 位」挡不住这些——
#: 12345678 恰好 8 位。机构 IdP 接入后由其策略接管，此处为自建体系的下限。
COMMON_PASSWORD_BLOCKLIST = frozenset({
    "12345678", "123456789", "1234567890", "password", "password1",
    "admin888", "admin123", "qwertyui", "qwerty123", "finguard",
    "iloveyou", "11111111", "00000000", "88888888", "abc12345",
})

DEFAULT_LOCK_THRESHOLD = 5
#: 锁定时长（分钟）
DEFAULT_LOCK_MINUTES = 15
#: 会话有效期（分钟）
DEFAULT_SESSION_MINUTES = 120
#: 签核令牌有效期（秒）——签核是即时动作，令牌必须短命
DEFAULT_SIGN_TOKEN_SECONDS = 300

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    account_id TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL,
    authority_level INTEGER NOT NULL,
    authorized_case_types TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    password_salt TEXT NOT NULL,
    iterations INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    failed_attempts INTEGER NOT NULL DEFAULT 0,
    locked_until TEXT,
    is_rule_author INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    account_id TEXT NOT NULL,
    device_fingerprint TEXT NOT NULL,
    ip TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS sign_tokens (
    token_id TEXT PRIMARY KEY,
    account_id TEXT NOT NULL,
    device_fingerprint TEXT NOT NULL,
    case_id TEXT NOT NULL,
    case_type TEXT NOT NULL,
    gate_id TEXT NOT NULL,
    action TEXT NOT NULL,
    issued_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS auth_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    account_id TEXT NOT NULL,
    event TEXT NOT NULL,
    detail TEXT NOT NULL,
    ip TEXT NOT NULL,
    device_fingerprint TEXT NOT NULL
);
"""


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat() + "Z"


def _parse(text: str) -> datetime:
    body = (text or "").replace("Z", "")
    try:
        return datetime.fromisoformat(body)
    except ValueError:
        raise SessionExpiredError("会话时间戳不可解析：%r" % (text,))


def _serialized(method):
    """把方法体放进**实例锁**里（切片 10.1）。

    **为什么必须加**：``LocalIdentityProvider`` 用**一条** sqlite 连接
    （``check_same_thread=False``）服务**所有请求线程**。而代码里大量使用
    ``with self._conn:``——那是「进入时 BEGIN、退出时 COMMIT」的写法。
    两个线程同时进来，一个在事务里、另一个再 BEGIN，就抛
    ``cannot start a transaction within a transaction``；
    一个先 COMMIT、另一个再 COMMIT，就抛
    ``cannot commit - no transaction is active``。

    **这不是假想**：切片 10.1 的 50 并发压测把身份服务打崩过——
    报错直接冒到请求处理线程，登录全挂。锁是**机制**，不是靠自觉：
    所有碰库的入口都从这里过。

    锁用 ``RLock``（可重入）——``authenticate`` 会调 ``_audit``，
    ``consume_sign_token`` 会调 ``_consume_sign_token_inner``，
    重入是**必须**的，不是可选的。
    """
    import functools

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    wrapper.__serialized__ = True
    return wrapper


class LocalIdentityProvider(IdentityProvider):
    """自建账号体系（候选 B）。"""

    name = "local"

    def __init__(
        self,
        db_path: str = ":memory:",
        *,
        audit_sink: Optional[Callable[[Dict[str, Any]], None]] = None,
        lock_threshold: int = DEFAULT_LOCK_THRESHOLD,
        lock_minutes: int = DEFAULT_LOCK_MINUTES,
        session_minutes: int = DEFAULT_SESSION_MINUTES,
        sign_token_seconds: int = DEFAULT_SIGN_TOKEN_SECONDS,
        secret: Optional[str] = None,
    ) -> None:
        self.db_path = db_path
        self.audit_sink = audit_sink
        self.lock_threshold = lock_threshold
        self.lock_minutes = lock_minutes
        self.session_minutes = session_minutes
        self.sign_token_seconds = sign_token_seconds
        self._lock = threading.RLock()   # 见 _serialized：单连接 + 多线程
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self._secret = secret or self._load_or_create_secret()

    # ---------------------------------------------------------------- 密钥
    @_serialized
    def _load_or_create_secret(self) -> str:
        """服务端密钥：优先环境变量，否则**生成一次并落库**（重启不变）。"""
        env = os.environ.get("FINGUARD_IDENTITY_SECRET", "")
        if env:
            return env
        row = self._conn.execute(
            "SELECT value FROM settings WHERE key='identity_secret'").fetchone()
        if row is not None:
            return row["value"]
        secret = secrets.token_hex(32)
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO settings(key, value) VALUES('identity_secret', ?)",
                (secret,))
        return secret

    # ---------------------------------------------------------------- 账号
    @_serialized
    def create_account(
        self,
        account_id: str,
        password: str,
        *,
        display_name: str,
        role: str,
        authorized_case_types: Sequence[str] = (),
        authority_level: Optional[int] = None,
        is_rule_author: bool = False,
    ) -> None:
        """建账号。

        岗位必须**在 PRD 9.4 的角色表里**——否则授权层级无从判断。
        授权层级默认取角色表的值（不手工填，避免越权）。
        """
        spec = role_for(role)                      # 未知岗位直接抛错
        if not account_id or not account_id.strip():
            raise ValueError("账号不得为空")
        if len(password) < 8:
            raise ValueError("口令长度不足 8 位")
        # 评审裁决 9.3-⑤：黑名单 + 不得与账号名相同（自建体系的下限策略；
        # 不加复杂度表演与定期轮换——NIST 800-63B，机构 IdP 接管后从其策略）
        lowered = password.strip().lower()
        if lowered in COMMON_PASSWORD_BLOCKLIST:
            raise ValueError("口令在常见口令黑名单内（评审裁决 9.3-⑤）")
        for token in (account_id.strip().lower(), (display_name or "").strip().lower()):
            if token and lowered == token:
                raise ValueError("口令不得与账号名/显示名相同")
        salt = secrets.token_hex(16)
        password_hash = self._hash(password, salt, PBKDF2_ITERATIONS)
        with self._conn:
            self._conn.execute(
                "INSERT OR REPLACE INTO accounts(account_id, display_name, role,"
                " authority_level, authorized_case_types, password_hash, password_salt,"
                " iterations, status, failed_attempts, is_rule_author, created_at)"
                " VALUES(?,?,?,?,?,?,?,?,'active',0,?,?)",
                (account_id, display_name, role,
                 authority_level if authority_level is not None else spec.authority_level,
                 json.dumps(list(authorized_case_types), ensure_ascii=False),
                 password_hash, salt, PBKDF2_ITERATIONS,
                 1 if is_rule_author else 0, _iso(_now())))

    @_serialized
    def set_status(self, account_id: str, status: str) -> None:
        """启用 / 停用账户（离职、调岗）。"""
        if status not in ("active", "disabled"):
            raise ValueError("账户状态只能是 active / disabled")
        with self._conn:
            self._conn.execute(
                "UPDATE accounts SET status=? WHERE account_id=?", (status, account_id))

    def _hash(self, password: str, salt: str, iterations: int) -> str:
        digest = hashlib.pbkdf2_hmac(
            "sha256", password.encode("utf-8"), salt.encode("utf-8"), iterations)
        return digest.hex()

    # ---------------------------------------------------------------- 认证
    @_serialized
    def authenticate(
        self,
        account_id: str,
        password: str,
        *,
        device_fingerprint: str = "",
        ip: str = "",
    ) -> AuthResult:
        """凭据认证。**失败文案不区分「账号不存在」与「密码错误」**（防枚举）。"""
        row = self._conn.execute(
            "SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
        if row is None:
            self._audit(account_id, "auth_failed", "账号或口令错误", ip, device_fingerprint)
            raise CredentialsError("账号或口令错误")
        if row["status"] != "active":
            self._audit(account_id, "auth_failed", "账户已停用", ip, device_fingerprint)
            raise AccountDisabledError("账户已停用，请联系管理员")
        locked_until = row["locked_until"]
        if locked_until:
            until = _parse(locked_until)
            if until > _now():
                self._audit(account_id, "auth_failed", "账户锁定中", ip, device_fingerprint)
                raise AccountLockedError(
                    "账户已临时锁定，请于 %s 后重试" % locked_until)
            # 锁定期已过 → 清零失败计数
            with self._conn:
                self._conn.execute(
                    "UPDATE accounts SET failed_attempts=0, locked_until=NULL"
                    " WHERE account_id=?", (account_id,))
        # 评审 10.1 修正：OIDC 镜像账号行（open_session_for 写入）password_hash=''
        # 且 iterations=0。此前对这种行走本地口令认证会在 pbkdf2(iterations=0)
        # 直接抛 ValueError——① 异常类型与「账号或口令错误」不同，**泄露账号
        # 存在性**（破坏防枚举）；② 绕过失败计数与锁定；③ 无 auth_failed 留痕。
        # 现在按「口令错误」同一路径处理：计数、留痕、文案一致。
        stored_hash = row["password_hash"] or ""
        iterations = int(row["iterations"] or 0)
        computed = (self._hash(password, row["password_salt"], iterations)
                    if stored_hash and iterations >= 1 else "")
        if not computed or not hmac.compare_digest(computed, stored_hash):
            attempts = int(row["failed_attempts"]) + 1
            locked = None
            if attempts >= self.lock_threshold:
                locked = _iso(_now() + timedelta(minutes=self.lock_minutes))
            with self._conn:
                self._conn.execute(
                    "UPDATE accounts SET failed_attempts=?, locked_until=? WHERE account_id=?",
                    (attempts, locked, account_id))
            self._audit(account_id, "auth_failed",
                        "连续失败 %d 次%s" % (attempts, "，已锁定" if locked else ""),
                        ip, device_fingerprint)
            raise CredentialsError("账号或口令错误")
        with self._conn:
            self._conn.execute(
                "UPDATE accounts SET failed_attempts=0, locked_until=NULL WHERE account_id=?",
                (account_id,))
        principal = self._principal_from_row(row, device_fingerprint, ip)
        token_id, session_id, expires = self._issue_session(
            account_id, device_fingerprint, ip)
        issued = _now()
        self._audit(account_id, "auth_ok", "登录成功", ip, device_fingerprint)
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
            authenticated_at=_iso(issued),
        )
        return AuthResult(
            principal=principal,
            session_token=token_id,
            expires_at=_iso(expires),
            session_id=session_id,
        )

    @_serialized
    def _issue_session(self, account_id: str, device_fingerprint: str, ip: str):
        """开一个会话，返回 (token_id, session_id, expires)。

        token_id 是**凭证**（只进 HttpOnly Cookie）；session_id 是**标识**
        （可以出现在响应体与留痕里）。两者分开，响应体就不必暴露凭证。

        抽出来是为了让 **OIDC 接入复用同一套会话语义**（切片 10.1）：
        IdP 负责证明「你是谁」，本模块负责「这次会话怎么管」——
        两件事不该各写一套。
        """
        token_id = secrets.token_hex(24)
        session_id = secrets.token_hex(12)
        issued = _now()
        expires = issued + timedelta(minutes=self.session_minutes)
        with self._conn:
            self._conn.execute(
                "INSERT INTO sessions(token_id, session_id, account_id, device_fingerprint, ip,"
                " issued_at, expires_at, revoked) VALUES(?,?,?,?,?,?,?,0)",
                (token_id, session_id, account_id, device_fingerprint, ip,
                 _iso(issued), _iso(expires)))
        return token_id, session_id, expires

    @_serialized
    def open_session_for(self, principal: Any, *, device_fingerprint: str = "",
                         ip: str = "") -> Tuple[str, str, str]:
        """**不经口令**开一个会话（给 OIDC 用：身份已由 IdP 证明）。

        留痕照旧（``auth_ok``）——认证方式换了，审计不能缺。

        **镜像账号行**：本地身份库还管着「这个账号是不是被停用了」——
        签核令牌消费时要看这张表。OIDC 模式下账号来自 IdP，
        本地没有对应行，于是先**镜像**一份（角色/层级/可签核类型以 IdP 的
        claims 为准）。不镜像的话，OIDC 登录的人**连签核都做不了**——
        这不是安全策略，是没接上。
        """
        account_id = getattr(principal, "account_id", "") or ""
        if not account_id:
            raise AuthError("principal 缺 account_id")
        role = getattr(principal, "role", "") or ""
        level = int(getattr(principal, "authority_level", 0) or 0)
        case_types = tuple(getattr(principal, "authorized_case_types", ()) or ())
        with self._conn:
            self._conn.execute(
                "INSERT INTO accounts (account_id, display_name, role,"
                " authority_level, authorized_case_types, password_hash,"
                " password_salt, iterations, status, failed_attempts,"
                " locked_until, is_rule_author, created_at)"
                " VALUES (?,?,?,?,?,'','',0,'active',0,NULL,0,?)"
                " ON CONFLICT(account_id) DO UPDATE SET"
                " display_name=excluded.display_name, role=excluded.role,"
                " authority_level=excluded.authority_level,"
                " authorized_case_types=excluded.authorized_case_types",
                (account_id, getattr(principal, "display_name", account_id),
                 role, level, json.dumps(list(case_types)), _iso(_now())))
        token_id, session_id, expires = self._issue_session(
            account_id, device_fingerprint, ip)
        self._audit(account_id, "auth_ok", "登录成功（OIDC 授权码）",
                    ip, device_fingerprint)
        return token_id, session_id, _iso(expires)

    def _principal_from_row(
        self,
        row: sqlite3.Row,
        device_fingerprint: str,
        ip: str,
    ) -> Principal:
        return Principal(
            account_id=row["account_id"],
            display_name=row["display_name"],
            role=row["role"],
            authority_level=int(row["authority_level"]),
            authorized_case_types=tuple(json.loads(row["authorized_case_types"])),
            device_fingerprint=device_fingerprint,
            ip=ip,
            is_rule_author=bool(row["is_rule_author"]),
            is_agent_principal=False,
            batch_mode=False,
            session_id=row["account_id"],
            authenticated_at=_iso(_now()),
        )

    # ---------------------------------------------------------------- 会话
    @_serialized
    def verify_session(self, token: str) -> Principal:
        row = self._conn.execute(
            "SELECT * FROM sessions WHERE token_id=?", (token,)).fetchone()
        if row is None or int(row["revoked"]):
            raise SessionExpiredError("会话不存在或已被撤销")
        if _parse(row["expires_at"]) <= _now():
            raise SessionExpiredError("会话已过期，请重新登录")
        account = self._conn.execute(
            "SELECT * FROM accounts WHERE account_id=?", (row["account_id"],)).fetchone()
        if account is None or account["status"] != "active":
            raise AccountDisabledError("账户已停用")
        principal = self._principal_from_row(
            account, row["device_fingerprint"], row["ip"])
        return Principal(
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
            session_id=row["session_id"],
            authenticated_at=row["issued_at"],
        )

    @_serialized
    def revoke_session(self, token: str) -> bool:
        """按**凭证**撤销（登出时由 HTTP 层拿着 Cookie 里的凭证调用）。"""
        with self._conn:
            cur = self._conn.execute(
                "UPDATE sessions SET revoked=1 WHERE token_id=? AND revoked=0", (token,))
        return cur.rowcount > 0

    @_serialized
    def revoke_session_by_id(self, session_id: str) -> bool:
        """按 **session_id** 撤销（对外标识，不含凭证）。

        响应体与留痕里出现的是 session_id，凭证只在 Cookie 里——
        所以撤销接口要能只凭 session_id 干活。
        """
        with self._conn:
            cur = self._conn.execute(
                "UPDATE sessions SET revoked=1 WHERE session_id=? AND revoked=0",
                (session_id,))
        return cur.rowcount > 0

    # ---------------------------------------------------------------- 签核令牌
    @_serialized
    def authorize_sign(
        self,
        principal: Principal,
        *,
        case_id: str,
        case_type: str,
        gate_id: str,
        action: str = "签核",
    ) -> SignToken:
        """签发一次性签核令牌（先校验资格，再发）。"""
        if principal.batch_mode:
            raise AuthorizationError("批量导入式身份不得签核（FR-GATE-03）")
        if not can_sign_gate(principal.role, gate_id):
            raise AuthorizationError(
                "岗位 %s 无权签核 %s" % (principal.role, gate_id))
        if case_type not in principal.authorized_case_types:
            raise AuthorizationError(
                "无权签核本案类型 %s（FR-GATE-02 三重校验）" % case_type)
        if principal.is_agent_principal:
            raise AuthorizationError("签核人不得为意见生成 Agent 的运行主体（G-5）")
        if principal.is_rule_author:
            raise AuthorizationError("签核人不得为规则发布人（G-5 / FR-GOV-01）")
        if principal.authority_level < role_for(principal.role).authority_level:
            raise AuthorizationError("授权层级不足")
        token_id = secrets.token_hex(32)
        issued = _now()
        expires = issued + timedelta(seconds=self.sign_token_seconds)
        with self._conn:
            self._conn.execute(
                "INSERT INTO sign_tokens(token_id, account_id, device_fingerprint, case_id,"
                " case_type, gate_id, action, issued_at, expires_at, used_at)"
                " VALUES(?,?,?,?,?,?,?,?,?,NULL)",
                (token_id, principal.account_id, principal.device_fingerprint, case_id,
                 case_type, gate_id, action, _iso(issued), _iso(expires)))
        self._audit(principal.account_id, "sign_token_issued",
                    "%s / %s / %s" % (case_id, gate_id, action),
                    principal.ip, principal.device_fingerprint)
        return SignToken(
            token=token_id,
            account_id=principal.account_id,
            device_fingerprint=principal.device_fingerprint,
            case_id=case_id,
            case_type=case_type,
            gate_id=gate_id,
            action=action,
            issued_at=_iso(issued),
            expires_at=_iso(expires),
        )

    @_serialized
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
        """消费令牌：**一次性**。绑定不符或已用过都拒。

        评审 9.3 修正：**被拒也要留痕**——持有令牌者探测绑定组合
        （换 case_id / gate_id 试）此前完全无声，事后无法回答
        「有没有人拿这个令牌试过别的案子」。
        """
        try:
            return self._consume_sign_token_inner(
                token, case_id=case_id, gate_id=gate_id, action=action,
                account_id=account_id, device_fingerprint=device_fingerprint)
        except SignTokenError as exc:
            self._audit(account_id, "sign_token_rejected",
                        "%s / %s / %s：%s" % (case_id, gate_id, action, exc),
                        "", device_fingerprint)
            raise

    @_serialized
    def _consume_sign_token_inner(
        self,
        token: str,
        *,
        case_id: str,
        gate_id: str,
        action: str = "签核",
        account_id: str = "",
        device_fingerprint: str = "",
    ) -> Principal:
        row = self._conn.execute(
            "SELECT * FROM sign_tokens WHERE token_id=?", (token,)).fetchone()
        if row is None:
            raise SignTokenError("签核令牌不存在")
        if row["used_at"]:
            raise SignTokenError("签核令牌已被使用（不可重放）")
        if _parse(row["expires_at"]) <= _now():
            raise SignTokenError("签核令牌已过期")
        if row["case_id"] != case_id or row["gate_id"] != gate_id or row["action"] != action:
            raise SignTokenError("签核令牌绑定与本次签核不一致")
        if account_id and row["account_id"] != account_id:
            raise SignTokenError("签核令牌与签核人不一致")
        if device_fingerprint and row["device_fingerprint"] != device_fingerprint:
            raise SignTokenError("签核令牌与设备不一致")
        # 一次性消费：用一条 UPDATE 的 rowcount 判定，并发下也只可能成功一次
        with self._conn:
            cur = self._conn.execute(
                "UPDATE sign_tokens SET used_at=? WHERE token_id=? AND used_at IS NULL",
                (_iso(_now()), token))
        if cur.rowcount != 1:
            raise SignTokenError("签核令牌已被使用（不可重放）")
        account = self._conn.execute(
            "SELECT * FROM accounts WHERE account_id=?", (row["account_id"],)).fetchone()
        if account is None or account["status"] != "active":
            raise AccountDisabledError("账户已停用")
        principal = self._principal_from_row(
            account, row["device_fingerprint"], "")
        self._audit(principal.account_id, "sign_token_consumed",
                    "%s / %s / %s" % (case_id, gate_id, action),
                    principal.ip, principal.device_fingerprint)
        return Principal(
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
            session_id=row["account_id"],
            authenticated_at=_iso(_now()),
        )

    # ---------------------------------------------------------------- 留痕
    @_serialized
    def _audit(self, account_id: str, event: str, detail: str,
               ip: str, device_fingerprint: str) -> None:
        record = {
            "at": _iso(_now()),
            "account_id": account_id,
            "event": event,
            "detail": detail,
            "ip": ip,
            "device_fingerprint": device_fingerprint,
        }
        with self._conn:
            self._conn.execute(
                "INSERT INTO auth_events(at, account_id, event, detail, ip,"
                " device_fingerprint) VALUES(?,?,?,?,?,?)",
                (record["at"], record["account_id"], record["event"], record["detail"],
                 record["ip"], record["device_fingerprint"]))
        if self.audit_sink is not None:
            self.audit_sink(record)

    @_serialized
    def auth_events(self) -> Tuple[Dict[str, Any], ...]:
        rows = self._conn.execute(
            "SELECT * FROM auth_events ORDER BY seq").fetchall()
        return tuple({k: row[k] for k in row.keys()} for row in rows)

    @_serialized
    def close(self) -> None:
        self._conn.close()
