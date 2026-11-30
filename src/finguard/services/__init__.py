# -*- coding: utf-8 -*-
"""应用服务层：把「跑完的案件」落成**可查的卷宗**。

    case_dossier.py  案件落库（案件行 + L4 意见层 + L5 签核层）
"""
from __future__ import annotations

from .case_dossier import (
    build_case_payload,
    persist_case,
    signatures_layer,
)

__all__ = ["build_case_payload", "persist_case", "signatures_layer"]
