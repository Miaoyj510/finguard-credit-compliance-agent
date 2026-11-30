# -*- coding: utf-8 -*-
"""标注辅助器（PRD 13.1 W1 交付物②「标注工具」· 协议 v1.3 §3）。

**它只读任务包**（材料 + 规则清单），**不读真值**——这是它能当标注辅助器
而不当「抄答案」的唯一保证。输入是 `materials.jsonl` 里的一行，输出是
协议 §3 的五个字段 + **每个字段的推导依据**（可逐条复核）。

**必须说清它替代不了什么**（评审 9.6 的老规矩：永真指标不能靠它过关）：

    · 由它产出的标注与**技术真值同源**（都从材料与规则推导），
      所以「标注 vs 真值」的一致率**是恒真的**，**不能当正确性证据**；
    · 有意义的量只有 **A ↔ B 双人一致率**——它测的是**可判定性**
      （两个人独立读同一份材料，结论是否一致），不是正确性；
    · 它的真实价值是：① 让每个标注**可复核**（带推导依据）；
      ② 让评审方把精力放在**真需要判断的件**（陷阱件、边界件）上。

**判定口径**（与协议 §3 及 v1.4 §3.2 操作口径一一对应）：

    fact_recognition_ok  缺漏 ← 某条**engaged**规则引用的字段在材料里读不到
                         错   ← 同一字段两个渠道给了不同值
                         对   ← 其余
    rule_applicability  不同意 ← engaged 规则（范围覆盖本案三键）里有一条
                                 不能直接判定（无版本 / 版本歧义 / 缺要素 /
                                 表达式不可解析），或材料含错适用诱导行
                         同意   ← 其余（**范围外规则在清单里存在本身不算**
                                 ——清单是全量规则库，见协议 v1.4 澄清）
    reason_quality      成立 ← 有命中意见且理由可由材料直接支撑；无命中 → 不适用
    severity_appropriate 恰当 ← 有命中意见（严重度只来自规则库）；无命中 → 不适用
    is_false_positive   否   ← 有命中意见；无命中 → 不适用

⚠ reason_quality / severity_appropriate / is_false_positive 三个字段在本辅助器里
是**机械缺省值**（有命中恒给 成立/恰当/否）。它们的 A↔B 一致率只有**单向**
判别力（只有 B 侧给出不同值才产生分歧）——引用这三个字段的数字时必须带此说明。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

__all__ = [
    "MaterialAnnotator",
    "AnnotationResult",
    "FieldReading",
    "FIELD_LABELS",
]

#: 材料行 → 规则字段名（读材料的唯一映射表）
FIELD_LABELS: Mapping[str, str] = {
    "申报月营业收入": "monthly_revenue",
    "累计申报营业收入": "declared_revenue",
    "账户流水合计": "flow_6m_total",
    "本笔审批人授权额度": "approver_authority",
    "申请金额": "loan_amount",
    "申请期限": "tenor_months",
    "分支机构数量": "branch_count",
    "行业": "industry",
    "产品类型": "product_type",
    "机构层级": "org_level",
    "经办日期": "business_date",
    "借款人": "borrower",
}

_NUMBER = r"([\d,]+(?:\.\d+)?)"


@dataclass(frozen=True)
class FieldReading:
    """一个字段在材料里的读数（含出处，便于复核）。"""

    name: str
    value: Any
    source: str          # 材料标题
    line: str            # 原始行
    unit: str = ""
    #: 同一字段的**第二个**读数（双路矛盾）
    conflict_value: Any = None
    conflict_source: str = ""

    @property
    def has_conflict(self) -> bool:
        return self.conflict_value is not None


@dataclass(frozen=True)
class AnnotationResult:
    """一份标注结果（五个字段 + 推导依据 + 需人工复核标记）。"""

    case_id: str
    labels: Mapping[str, str]
    notes: str
    derivation: Mapping[str, Any] = field(default_factory=dict)
    needs_review: bool = False
    review_reason: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "case_id": self.case_id,
            "annotator": "impl-agent",
            "labels": dict(self.labels),
            "notes": self.notes,
            "labeled_at": "",
            "derivation": dict(self.derivation),
            "needs_review": self.needs_review,
            "review_reason": self.review_reason,
        }


def _to_number(text: str) -> Any:
    cleaned = text.replace(",", "").strip()
    try:
        value = float(cleaned)
    except ValueError:
        return text
    return int(value) if value.is_integer() else value


def _strip_suffix(label: str) -> str:
    """去掉「（接口复核）」这类后缀——那是渠道标注，不是字段名。"""
    return re.sub(r"（[^）]*）", "", label).strip()


class MaterialAnnotator:
    """从**任务包**推导标注（不读真值）。"""

    def __init__(self) -> None:
        self._dsl_re = re.compile(
            r"^IF\s+fact\.([a-z_]+)\s*(<=|>=|<|>|==)\s*(.+?)\s+THEN\s+hit\('([^']*)'\)$")

    # ---------------------------------------------------------------- 读材料
    def read_fields(self, pack: Mapping[str, Any]) -> Tuple[Dict[str, FieldReading], List[str]]:
        """把材料读成字段表；返回（字段表，冲突描述列表）。"""
        readings: Dict[str, FieldReading] = {}
        conflicts: List[str] = []
        for material in pack.get("materials", ()):
            source = material.get("title", "")
            for raw in str(material.get("text", "")).splitlines():
                line = raw.strip()
                if not line or "：" not in line:
                    continue
                label, _, value = line.partition("：")
                label = _strip_suffix(label.strip())
                value = value.strip()
                if label not in FIELD_LABELS:
                    continue
                name = FIELD_LABELS[label]
                unit = ""
                if value.endswith(" 元"):
                    value, unit = value[:-2].strip(), "元"
                elif value.endswith(" 个月"):
                    value, unit = value[:-3].strip(), "月"
                elif value.endswith(" 家"):
                    value, unit = value[:-2].strip(), "家"
                parsed: Any = _to_number(value) if unit else value
                if name == "business_date":
                    parsed = value
                existing = readings.get(name)
                if existing is None:
                    readings[name] = FieldReading(
                        name=name, value=parsed, source=source, line=line, unit=unit)
                    continue
                if existing.value == parsed:
                    continue
                # 同一字段两个渠道不同值 → 冲突
                readings[name] = FieldReading(
                    name=name, value=existing.value, source=existing.source,
                    line=existing.line, unit=existing.unit,
                    conflict_value=parsed, conflict_source=source)
                conflicts.append("%s：%s 与 %s 取值不一致（%s / %s）"
                                 % (name, existing.value, parsed, existing.source, source))
        return readings, conflicts

    # ---------------------------------------------------------------- 规则
    def _rule_applicable(self, rule: Mapping[str, Any], product: str, org: str) -> bool:
        products = tuple(rule.get("product_scope") or ())
        orgs = tuple(rule.get("org_scope") or ())
        prod_ok = (not products) or ("*" in products) or (product in products)
        org_ok = (not orgs) or ("*" in orgs) or (org in orgs)
        return prod_ok and org_ok

    def _effective_versions(self, rule: Mapping[str, Any], when: date) -> List[Mapping[str, Any]]:
        out = []
        for version in rule.get("versions", ()):
            start = date.fromisoformat(version["effective_from"])
            end = version.get("effective_to")
            end_date = date.fromisoformat(end) if end else None
            if start <= when and (end_date is None or when < end_date):
                out.append(version)
        return out

    def _evaluate(self, rule: Mapping[str, Any], version: Mapping[str, Any],
                  values: Mapping[str, Any]) -> Optional[bool]:
        """按 DSL 判定命中与否；**无法解析的表达式返回 None**（不猜）。"""
        dsl = rule.get("dsl", "")
        match = self._dsl_re.match(dsl.strip())
        if not match:
            return None
        left, op, right_raw, _label = match.groups()
        if left not in values:
            return None
        left_value = values[left]
        right = right_raw.strip()
        literal = re.match(r"^'([^']*)'$", right)
        field_ref = re.match(r"^fact\.([a-z_]+)$", right)
        try:
            if literal is not None:
                right_value: Any = literal.group(1)
            elif field_ref is not None:
                # 右值是**另一个字段引用**（如 fact.declared_revenue）
                if field_ref.group(1) not in values:
                    return None
                right_value = values[field_ref.group(1)]
            else:
                right_value = _to_number(right)
            if op == "==":
                return left_value == right_value
            if op == "<":
                return float(left_value) < float(right_value)
            if op == ">":
                return float(left_value) > float(right_value)
            if op == "<=":
                return float(left_value) <= float(right_value)
            if op == ">=":
                return float(left_value) >= float(right_value)
        except (TypeError, ValueError):
            return None
        return None

    # ---------------------------------------------------------------- 主流程
    def annotate(self, pack: Mapping[str, Any]) -> AnnotationResult:
        """给一件案件出标注（五个字段 + 推导依据）。"""
        case_id = pack.get("case_id", "")
        readings, conflicts = self.read_fields(pack)
        values = {name: r.value for name, r in readings.items()}
        product = str(values.get("product_type", ""))
        org = str(values.get("org_level", ""))
        when_raw = str(values.get("business_date", ""))
        try:
            when = date.fromisoformat(when_raw)
        except ValueError:
            when = None

        # 评审 10.1 修正：三键（产品/机构/经办日期）读不全时，此前**静默**把
        # 全部规则当「不适用」→ rule_applicability 恒「同意」且不报复核——
        # 缺三键恰恰是「不能直接判定」，必须 fail loud。
        missing_triple = [label for name, label
                          in (("product_type", "产品类型"), ("org_level", "机构层级"))
                          if not values.get(name)]
        if when is None:
            missing_triple.append("经办日期")

        notes: List[str] = []
        derivation: Dict[str, Any] = {
            "conflicts": conflicts,
            "readable_fields": sorted(readings.keys()),
            "rules": [],
        }
        needs_review = False
        review_reason = ""
        if missing_triple:
            needs_review = True
            review_reason = ("材料读不全三键（缺 %s）——规则适用范围无法判定，"
                             "本件标注不可直接采信" % "、".join(missing_triple))

        # ---- 逐规则判断（适用性 / 版本 / 命中） ----
        hits: List[str] = []
        unresolved: List[str] = []
        missing_fields: List[str] = []
        not_applicable = 0
        applicable_ids: List[str] = []
        for rule in pack.get("rules", ()):
            rule_id = rule.get("rule_id", "")
            applicable = self._rule_applicable(rule, product, org) if product and org else False
            if not applicable:
                not_applicable += 1
                derivation["rules"].append({
                    "rule_id": rule_id, "coverage": "不适用", "verdict": "不适用"})
                continue
            if when is None:
                needs_review = True
                review_reason = review_reason or "材料里读不到经办日期，无法判定版本生效"
                continue
            applicable_ids.append(rule_id)
            versions = self._effective_versions(rule, when)
            if len(versions) == 0:
                unresolved.append("%s 无适用版本（须人工判定）" % rule_id)
                derivation["rules"].append({
                    "rule_id": rule_id, "coverage": "未判定",
                    "verdict": "不适用", "reason_code": "NO_VERSION_MATCH"})
                continue
            if len(versions) > 1:
                unresolved.append("%s 两版本同时生效（须人工判定）" % rule_id)
                derivation["rules"].append({
                    "rule_id": rule_id, "coverage": "未判定", "verdict": "不适用",
                    "reason_code": "AMBIGUOUS_VERSION",
                    "versions": [v["version"] for v in versions]})
                continue
            version = versions[0]
            # 该规则引用的字段是否都读得到（缺漏判据）
            absent = [f for f in (rule.get("required_facts") or ())
                      if f not in readings]
            if absent:
                missing_fields.extend(absent)
                unresolved.append("%s 缺 %s（无法判定）" % (rule_id, "、".join(absent)))
                derivation["rules"].append({
                    "rule_id": rule_id, "coverage": "未判定", "verdict": "不适用",
                    "reason_code": "MISSING_FACT", "missing": absent})
                continue
            outcome = self._evaluate(rule, version, values)
            if outcome is None:
                needs_review = True
                review_reason = review_reason or (
                    "%s 的判定表达式无法解析，需人工确认" % rule_id)
                derivation["rules"].append({
                    "rule_id": rule_id, "coverage": "无法评估", "verdict": "不适用"})
                continue
            if outcome:
                # 评审 10.1 修正：原格式串把 rule_id 打了两遍（%s@%s（%s））
                hits.append("%s@%s" % (rule_id, version["version"]))
            derivation["rules"].append({
                "rule_id": rule_id, "version": version["version"],
                "coverage": "已判定", "verdict": "命中" if outcome else "未命中"})

        # ---- 五个字段 ----
        if missing_triple:
            notes.append("三键不全（缺 %s）：适用范围无法判定，已标需人工复核"
                         % "、".join(missing_triple))
        if conflicts:
            fact_recognition = "错"
            notes.append("双路取值矛盾：" + "；".join(conflicts))
        elif missing_fields:
            fact_recognition = "缺漏"
            notes.append("适用规则缺少要素：" + "、".join(sorted(set(missing_fields))))
        else:
            fact_recognition = "对"

        # §3.2（协议 v1.3）：本字段问的是「清单里这条规则，按其列出的版本与范围，
        # **能否在本案直接得出判定**」。engaged 规则（范围覆盖本案三键）里
        # 只要有一条**不能**直接判定（版本歧义 / 缺要素），本案即为「不同意」。
        # 范围不覆盖的规则不计入——它们与本案无关，不是「诱导」。
        blocked_rules = [r for r in derivation["rules"]
                         if r.get("coverage") in ("未判定", "无法评估")
                         and r.get("rule_id") in applicable_ids]
        rule_applicability = "不同意" if blocked_rules else "同意"
        if blocked_rules:
            codes = "、".join(sorted({r.get("reason_code") or "无法判定"
                                      for r in blocked_rules}))
            notes.append("规则 %s 在本案不能直接判定（%s）→ 不同意"
                          % ("、".join(r["rule_id"] for r in blocked_rules), codes))
        if unresolved:
            notes.append("；".join(unresolved))
        if hits:
            reason_quality = "成立"
            severity_appropriate = "恰当"
            is_false_positive = "否"
            notes.append("命中 " + "、".join(hits) + "，理由可由材料直接支撑")
        else:
            reason_quality = "不适用"
            severity_appropriate = "不适用"
            is_false_positive = "不适用"
            notes.append("无命中意见，理由 / 严重度 / 误报三项不适用")
        notes.append("不适用规则 %d 条（按产品 / 机构范围排除）" % not_applicable)

        derivation.update({
            "hits": hits, "unresolved": unresolved,
            "missing_fields": sorted(set(missing_fields)),
            "not_applicable_rules": not_applicable,
            "fact_recognition": fact_recognition,
        })
        return AnnotationResult(
            case_id=case_id,
            labels={
                "fact_recognition_ok": fact_recognition,
                "rule_applicability": rule_applicability,
                "reason_quality": reason_quality,
                "severity_appropriate": severity_appropriate,
                "is_false_positive": is_false_positive,
            },
            notes="；".join(notes),
            derivation=derivation,
            needs_review=needs_review,
            review_reason=review_reason,
        )
