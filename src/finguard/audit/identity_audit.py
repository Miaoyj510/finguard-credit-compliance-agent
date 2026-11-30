# -*- coding: utf-8 -*-
"""签核身份核验审计（PRD 12.2.3 SEC-03 / 评审裁决 9.3-② 留档项）。

**要回答的问题只有一个**：「有多少签核**没有**经过身份核验？」

为什么需要它：`signed_with_identity_token=False` 写在每条闸门记录里，
但没人会去翻几千条卷宗——留一个**能被聚合出来的数**，这条留痕才有用。
评审方把它列为放量批次的必查项，本模块提供查询能力。

口径（写死，避免各处口径漂移）：

    · 统计对象 = 事件日志里 ``kind == "gate_signed"`` 的条目；
    · 「未核验」= 该事件载荷里 ``identity_verified`` 不为真；
    · **旧事件没有这个字段** → 视为未核验（fail-closed：
      拿不出证据就不算验过）。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

__all__ = ["IdentityAudit", "count_identity_audit"]


@dataclass(frozen=True)
class IdentityAudit:
    """签核身份核验统计。"""

    total_signings: int = 0
    verified_signings: int = 0
    unverified_signings: int = 0
    unverified_cases: Tuple[str, ...] = ()
    by_gate: Mapping[str, Dict[str, int]] = None

    @property
    def unverified_rate(self) -> Optional[float]:
        if self.total_signings == 0:
            return None
        return self.unverified_signings / float(self.total_signings)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_signings": self.total_signings,
            "verified_signings": self.verified_signings,
            "unverified_signings": self.unverified_signings,
            "unverified_rate": self.unverified_rate,
            "unverified_cases": list(self.unverified_cases),
            "by_gate": {k: dict(v) for k, v in (self.by_gate or {}).items()},
        }


def _payload_of(event: Any) -> Mapping[str, Any]:
    payload = getattr(event, "payload", None)
    if isinstance(payload, Mapping):
        return payload
    if isinstance(event, Mapping):
        return event.get("payload") or {}
    return {}


def count_identity_audit(events: Iterable[Any]) -> IdentityAudit:
    """从事件日志聚合签核身份核验情况。"""
    total = 0
    verified = 0
    unverified_cases: List[str] = []
    by_gate: Dict[str, Dict[str, int]] = {}
    for event in events:
        kind = getattr(event, "kind", None)
        if kind is None and isinstance(event, Mapping):
            kind = event.get("kind")
        if kind != "gate_signed":
            continue
        total += 1
        payload = _payload_of(event)
        flag = payload.get("identity_verified")
        gate_id = str(payload.get("gate_id") or "未知闸门")
        slot = by_gate.setdefault(gate_id, {"total": 0, "verified": 0, "unverified": 0})
        slot["total"] += 1
        if flag is True:
            verified += 1
            slot["verified"] += 1
        else:
            slot["unverified"] += 1
            case_id = getattr(event, "case_id", "") or ""
            if not case_id and isinstance(event, Mapping):
                case_id = event.get("case_id", "")
            if case_id and case_id not in unverified_cases:
                unverified_cases.append(case_id)
    return IdentityAudit(
        total_signings=total,
        verified_signings=verified,
        unverified_signings=total - verified,
        unverified_cases=tuple(sorted(unverified_cases)),
        by_gate=by_gate,
    )
