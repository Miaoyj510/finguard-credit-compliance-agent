# -*- coding: utf-8 -*-
"""案件落库：把跑完的案件写成**可查的卷宗**（PRD 8.9 六层 · FR-GATE-05/06）。

**这条路径补的是什么**：此前闸门签核只进事件日志，卷宗第五层
（L5 人审签核层）**没有随签核落库**——「签核记录写进第五层」这条 PRD 要求
在运行时没有实现方。本模块把它接上：

    案件行（cases）
      + L4 审查意见层（opinions）
      + L5 人审签核层（gates + 阶段轨迹）
      + 逐条意见（opinions 表，可逐版回看）

**签核记录的内容**（来自闸门记录本身，不是另编一份）：
签核人 / 岗位 / 时间戳 / 设备指纹 / IP / 授权层级 / 案件类型 /
**身份是否经服务端校验**（signed_with_identity_token）/ 改写留痕 / 退回与升级。
"""
from __future__ import annotations

from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, Tuple

from ..storage.dossier import (
    DossierLayer,
    LayerSnapshot,
    content_hash,
    opinions_layer_payload,
    signatures_layer_payload,
)

__all__ = ["build_case_payload", "signatures_layer", "persist_case"]


def build_case_payload(case_file: Any) -> Dict[str, Any]:
    """案件行的载荷（覆盖度 / 未判定 / 规则绑定摘要）。"""
    coverage = getattr(case_file, "coverage", None)
    unresolved = list(getattr(case_file, "unresolved", ()) or ())
    payload: Dict[str, Any] = {
        "coverage": coverage.to_dict() if hasattr(coverage, "to_dict") else dict(coverage or {}),
        "unresolved": [
            u.to_dict() if hasattr(u, "to_dict") else dict(u) for u in unresolved
        ],
        "rule_binding": [
            b.to_dict() if hasattr(b, "to_dict") else dict(b)
            for b in (getattr(case_file, "rule_binding", ()) or ())
        ],
    }
    return payload


def signatures_layer(case_file: Any,
                     stage_trail: Sequence[str] = ()) -> Dict[str, Any]:
    """第五层（人审签核层）载荷。"""
    return signatures_layer_payload(
        getattr(case_file, "gates", {}) or {}, stage_trail)


def persist_case(
    repository: Any,
    case_file: Any,
    *,
    stage_trail: Sequence[str] = (),
    written_at: Optional[str] = None,
) -> Dict[str, Any]:
    """把一个案件落库，返回落库摘要。

    写四样：案件行、L4 意见层、L5 签核层、逐条意见。
    **L5 的内容来自闸门记录本身**——不另编一份，避免「痕迹与实际不符」。
    """
    moment = written_at or ""
    case_id = case_file.case_id
    triple = case_file.triple_key
    repository.save_case(
        case_id,
        case_type=getattr(case_file, "case_type", "corp_credit_review"),
        product_type=triple.product_type,
        org_level=triple.org_level,
        business_date=triple.business_date.isoformat(),
        stage=case_file.stage.value,
        payload=build_case_payload(case_file),
    )

    opinions = list(getattr(case_file, "opinions", ()) or ())
    if opinions:
        l4 = opinions_layer_payload(opinions)
        repository.save_dossier_layer(case_id, LayerSnapshot(
            layer=DossierLayer.L4, payload=l4,
            content_hash=content_hash(l4), written_at=moment))
        for opinion in opinions:
            repository.save_opinion(case_id, opinion)

    l5 = signatures_layer(case_file, stage_trail)
    repository.save_dossier_layer(case_id, LayerSnapshot(
        layer=DossierLayer.L5, payload=l5,
        content_hash=content_hash(l5), written_at=moment))

    return {
        "case_id": case_id,
        "stage": case_file.stage.value,
        "opinions": len(opinions),
        "gates": sorted((getattr(case_file, "gates", {}) or {}).keys()),
        "layers_written": ([DossierLayer.L4.value] if opinions else [])
                          + [DossierLayer.L5.value],
    }
