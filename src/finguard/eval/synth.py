"""合成案件生成器：产出**材料**与**技术性真值**（切片 8.0）。

**为什么要有它**：金标标注需要**待标的材料**，而材料必须是合成的
（PRD 13.2 数据范围 100% 合成）。更关键的是——合成数据是**按规则生成的**，
所以事实取值、规则应命中状态、适用版本、覆盖度三类计数这些**技术性真值
在生成时就知道**，不必由任何人（或任何 Agent）去标。

于是金标分成两层（这是整个分工的基础）：

    · **技术性真值**（本模块产出）——事实取值、应命中 / 不适用 / 未判定、
      适用版本、严重度、覆盖度计数、未判定原因码
    · **判断性标注**（两个 Agent 各标一半）——识读是否正确、理由是否成立、
      严重度是否恰当、处置档位是否合理、是否算误报

生成器把两者一起产出：**真值**供系统比对，**材料**供裁判盲标。
"""
from __future__ import annotations

import random
import re
from dataclasses import dataclass
from enum import Enum
from datetime import date, timedelta
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

from ..domain.rule import Rule
from ..rules.engine import RuleEngine
from ..rules.registry import RuleStore

__all__ = [
    "Material",
    "TrapKind",
    "TrapSpec",
    "rules_view",
    "FactTruth",
    "RuleTruth",
    "SynthCase",
    "generate_cases",
    "industry_literals",
    "PRODUCTS",
    "ORG_LEVELS",
]

PRODUCTS = ("小额经营贷", "对公流贷")
ORG_LEVELS = ("一级分行", "二级分行")


@dataclass(frozen=True)
class Material:
    """一份材料（裁判**只看**它，不看真值、不看系统输出）。"""

    material_id: str
    kind: str
    title: str
    text: str

    def to_dict(self) -> Dict[str, Any]:
        return {"material_id": self.material_id, "kind": self.kind,
                "title": self.title, "text": self.text}


@dataclass(frozen=True)
class FactTruth:
    """一个事实字段的真值。

    ``field_name`` 是**引擎取值的键**（与规则 DSL 里的 ``fact.xxx`` 对齐），
    ``field_path`` 是**展示路径**（如 ``income.monthly_revenue``）。两者分开，
    让规则表达式保持简洁、界面仍能显示可核对的完整路径。
    """

    field_path: str
    value: Any
    field_name: str = ""
    unit: str = ""
    source_channel: str = "ocr"

    def __post_init__(self) -> None:
        if not self.field_name:
            object.__setattr__(self, "field_name", self.field_path.rsplit(".", 1)[-1])

    def to_dict(self) -> Dict[str, Any]:
        return {"field_path": self.field_path, "field_name": self.field_name,
                "value": self.value, "unit": self.unit,
                "source_channel": self.source_channel}


@dataclass(frozen=True)
class RuleTruth:
    """一条规则的真值判定。"""

    rule_id: str
    rule_version: str
    coverage: str            # 已判定 / 不适用 / 未判定
    verdict: str             # 命中 / 不命中 / 不适用
    severity: str = ""
    reason_code: str = ""
    evidence_fields: Tuple[str, ...] = ()
    hit_label: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"rule_id": self.rule_id, "rule_version": self.rule_version,
                "coverage": self.coverage, "verdict": self.verdict,
                "severity": self.severity, "reason_code": self.reason_code,
                "evidence_fields": list(self.evidence_fields),
                "hit_label": self.hit_label}


#: 字段 → 材料里的中文口径（矛盾件的第二行也要说人话，
#: 不能在材料里突然冒出 ``monthly_revenue`` 这种字段名）
FIELD_LABELS: Mapping[str, str] = {
    "monthly_revenue": "申报月营业收入",
    "declared_revenue": "累计申报营业收入",
    "flow_6m_total": "账户流水合计",
    "approver_authority": "本笔审批人授权额度",
    "approval_limit": "本笔业务授权额度",
    "tenor_months": "申请期限",
    "loan_amount": "申请金额",
    "industry": "行业",
    "branch_count": "分支机构数量",
}


class TrapKind(str, Enum):
    """陷阱件类型（GOLD_LABELING v1.2 §10，评审方定规格）。

    为什么需要陷阱：干净件上「识读正确率」「规则适用性认同率」对
    **无脑全选「对/同意」**的标注人同样给 1.0——指标只有单向判别力。
    埋了陷阱之后，无脑全选在这些件上必然失分，两个数才有证伪力。
    """

    MISSING_FACT = "缺要素件"          # 期望 fact_recognition_ok=缺漏
    CONTRADICTION = "双路矛盾件"      # 期望 fact_recognition_ok=错
    MISMATCH = "错适用件"             # 期望 rule_applicability=不同意
    AMBIGUOUS_VERSION = "版本歧义件"  # 期望 rule_applicability=不同意（注明原因码）


@dataclass(frozen=True)
class TrapSpec:
    """一件陷阱的规格。

    ⚠ 规格里的**期望标注**只进真值，**绝不进任务包**——
    标注人看到期望标注就不叫盲标了（协议 v1.2 §10 配套纪律 1）。
    """

    kind: str
    target_rule_id: str = ""
    target_field: str = ""
    expected_fact_recognition: str = ""
    expected_rule_applicability: str = ""
    reason_code: str = ""
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "kind": self.kind,
            "target_rule_id": self.target_rule_id,
            "target_field": self.target_field,
            "expected_fact_recognition": self.expected_fact_recognition,
            "expected_rule_applicability": self.expected_rule_applicability,
            "reason_code": self.reason_code,
            "note": self.note,
        }


@dataclass(frozen=True)
class SynthCase:
    """一件合成业务件：材料 + 真值。"""

    case_id: str
    product_type: str
    org_level: str
    business_date: str
    borrower: str
    materials: Tuple[Material, ...]
    facts: Tuple[FactTruth, ...]
    rules: Tuple[RuleTruth, ...]
    coverage: Mapping[str, int]
    unresolved_reasons: Tuple[str, ...]
    seed: int = 0
    #: 陷阱规格（**仅真值可见**；任务包里没有）
    trap: Optional[TrapSpec] = None

    def fact_map(self) -> Dict[str, Any]:
        return {f.field_name: f.value for f in self.facts}

    def ground_truth(self) -> Dict[str, Any]:
        """技术性真值（供系统输出比对，不含判断性标注）。"""
        truth = {
            "case_id": self.case_id,
            "seed": self.seed,
            "triple_key": {
                "business_date": self.business_date,
                "product_type": self.product_type,
                "org_level": self.org_level,
            },
            "facts": [f.to_dict() for f in self.facts],
            "rules": [r.to_dict() for r in self.rules],
            "coverage": dict(self.coverage),
            "unresolved_reasons": list(self.unresolved_reasons),
            # 陷阱真值只在这里出现——task_pack() 不带它。
            # **无陷阱时不写这个键**（评审 9.6 修正）：写 `"trap": null`
            # 会让老批次按登记命令重生成时 truth 字节级对不上——
            # 「可复现」是审计链的一部分，schema 演进不得破坏存量重放。
        }
        if self.trap is not None:
            truth["trap"] = self.trap.to_dict()
        return truth

    def task_pack(self) -> Dict[str, Any]:
        """给裁判的**任务包**：只有材料与待标字段清单，**不含真值**。"""
        return {
            "case_id": self.case_id,
            "materials": [m.to_dict() for m in self.materials],
            "fields_to_label": [
                "fact_recognition_ok",
                "rule_applicability",
                "reason_quality",
                "severity_appropriate",
                "is_false_positive",
            ],
            # ⚠ 评审 10.1 披露（B1-009）：这里的三个判断性字段枚举是**旧版**
            # （缺「不适用」），与协议 v1.1 §3.3~3.5 及 LABEL_SCALES 不一致——
            # 人工裁判照包内 scale 标注会没有「不适用」出口。
            # **不在本轮修**：改这里会改变任务包字节，打断存量批次（pack-b /
            # batch-d）的逐字节重放链（审计红线）。处置：标注一律以
            # GOLD_LABELING.md §3 为准（包内 scale 仅示意）；代码修正随
            # **下一次放量批次**一起做（新批次新字节，同轮登记 repro 基线）。
            "scale": {
                "fact_recognition_ok": "对 | 错 | 缺漏",
                "rule_applicability": "同意 | 不同意（请注明）",
                "reason_quality": "成立 | 部分成立 | 不成立",
                "severity_appropriate": "恰当 | 偏高 | 偏低",
                "is_false_positive": "是 | 否 | 无法判断",
            },
        }


def _fmt(amount: float) -> str:
    return "{:,.0f}".format(amount)


def _material(case_id: str, index: int, kind: str, title: str, text: str) -> Material:
    return Material(material_id="%s-M%02d" % (case_id, index), kind=kind,
                    title=title, text=text)


def industry_literals(rules: Sequence[Rule]) -> Tuple[str, ...]:
    """从规则 DSL 里抓出 ``fact.industry == '...'`` 的字面量。

    **不硬编码行业名**——行业取值随规则库走，规则改了生成器自动跟上，
    不会出现"生成器用的行业名和规则里的对不上"这种静默失配。
    """
    found = set()
    for rule in rules:
        for match in re.finditer(r"fact\.industry\s*==\s*'([^']+)'", rule.dsl):
            found.add(match.group(1))
    return tuple(sorted(found))


def rules_view(rules):
    """按 rule_id 分组的规则清单。

    裁判要判断「规则适用性」，必须知道有哪些规则、适用范围、生效区间与严重度。
    **规则本身对所有审查岗可读**，给出它不泄漏任何判定结果——
    真正不能给裁判的是「本案该规则判成了什么」，那在 truth.jsonl 里。
    """
    grouped = {}
    for rule in rules:
        entry = grouped.setdefault(rule.rule_id, {
            "rule_id": rule.rule_id,
            "versions": [],
            "product_scope": list(rule.product_scope),
            "org_scope": list(rule.org_scope),
            "required_facts": list(rule.required_facts),
            "dsl": rule.dsl,
        })
        entry["versions"].append({
            "version": rule.version,
            "effective_from": rule.effective_from.isoformat(),
            "effective_to": rule.effective_to.isoformat() if rule.effective_to else None,
            "severity": rule.severity.value,
            "source_ref": rule.source_ref,
        })
    for entry in grouped.values():
        entry["versions"].sort(key=lambda v: (v["effective_from"], v["version"]))
    return [grouped[k] for k in sorted(grouped)]


def generate_cases(
    rules: Sequence[Rule],
    *,
    count: int = 30,
    seed: int = 20261128,
    case_prefix: str = "FG-G",
    binding_date: Optional[date] = None,
    trap: Optional[TrapSpec] = None,
    start_index: int = 0,
) -> Tuple[SynthCase, ...]:
    """生成 ``count`` 件合成业务件（材料 + 真值）。

    真值路径与系统路径**独立但同源**：都用 ``RuleStore.bind``（三键取版本）
    + ``RuleEngine.evaluate``，但生成器额外知道"事实真值"，因此能给出
    覆盖度三类计数与未判定原因码。
    """
    engine = RuleEngine()
    store = RuleStore(rules)
    industries = industry_literals(rules) or ("制造业",)
    all_industries = tuple(sorted(set(industries) | {"制造业", "批发和零售业"}))
    out: List[SynthCase] = []

    for index in range(start_index, start_index + count):
        case_seed = seed + index
        crng = random.Random(case_seed)
        case_id = "%s-%04d" % (case_prefix, index + 1)
        product = crng.choice(PRODUCTS)
        org = crng.choice(ORG_LEVELS)
        if binding_date is not None:
            business_date = binding_date
        elif index % 3 == 0:
            # 三分之一的案件落在 R-CR-041 两个版本的重叠窗口内，
            # 以覆盖「须人工判定」这条分支（FR-RAG-05）。
            business_date = date(2025, 6, 1) + timedelta(days=crng.randint(0, 180))
        else:
            business_date = date(2026, 1, 1) + timedelta(days=crng.randint(0, 200))
        industry = crng.choice(all_industries)
        borrower = "演示客户 %03d 号（合成）" % (index + 1)

        # ---- 事实（真值） ----
        monthly_revenue = crng.choice([300000, 450000, 620000, 820000, 1000000])
        declared_revenue = crng.choice([300000, 450000, 620000, 820000, 1000000])
        flow_total = int(declared_revenue * 0.9)
        tenor = crng.choice([12, 24, 36, 48])
        loan_amount = crng.choice([200000, 350000, 500000])
        branch_count = crng.choice([1, 1, 2, 3])
        approval_limit = crng.choice([300000, 500000, 800000])
        approver_authority = approval_limit + crng.choice([-100000, 0, 100000])

        facts = (
            FactTruth("income.monthly_revenue", monthly_revenue,
                      unit="元", source_channel="ocr"),
            FactTruth("income.declared_revenue", declared_revenue,
                      unit="元", source_channel="ocr"),
            FactTruth("income.flow_6m_total", flow_total,
                      unit="元", source_channel="api"),
            FactTruth("loan.tenor_months", tenor,
                      unit="月", source_channel="ocr"),
            FactTruth("loan.amount", loan_amount,
                      unit="元", source_channel="ocr"),
            FactTruth("borrower.industry", industry,
                      unit="", source_channel="ocr"),
            FactTruth("borrower.branch_count", branch_count,
                      unit="家", source_channel="ocr"),
            FactTruth("credit.approval_limit", approval_limit,
                      unit="元", source_channel="api"),
            FactTruth("credit.approver_authority", approver_authority,
                      unit="元", source_channel="api"),
        )
        fact_map = {f.field_name: f.value for f in facts}

        # ---- 陷阱改写（协议 v1.2 §10）----
        # 陷阱在**事实层**动手：缺口件少一行、矛盾件多一行且该字段不可判定、
        # 错适用件加一条诱导行、版本歧义件把业务日挪进重叠窗口。
        drop_field: Optional[str] = None
        exclude_from_eval: Set[str] = set()
        # (kind, title, text)；材料号在落盘时**顺序编号**——
        # 曾写死 M90/M91，标注人一眼就能凭材料号认出陷阱件（评审 9.6 修正）
        extra_materials: List[Tuple[str, str, str]] = []
        if trap is not None:
            if trap.kind == TrapKind.MISSING_FACT.value:
                drop_field = trap.target_field
            elif trap.kind == TrapKind.CONTRADICTION.value:
                # 字段**在材料里有两个渠道的取值** → 识读为「错」，
                # 且依赖它的规则**不可判定**（低置信 → 拦截）。
                exclude_from_eval.add(trap.target_field)
                base = fact_map.get(trap.target_field)
                other = (base + 130000) if isinstance(base, (int, float)) else base
                label = FIELD_LABELS.get(trap.target_field, trap.target_field)
                extra_materials.append((
                    "接口复核", "同一字段的第二次抽取",
                    "%s（接口复核）：%s\n复核渠道：核心系统只读接口"
                    % (label, _fmt(other) if isinstance(other, (int, float))
                       else other)))
            elif trap.kind == TrapKind.MISMATCH.value:
                # 诱导行：看起来触发了某条**对本案并不适用**的规则
                extra_materials.append((
                    "补充材料", "授信对象另列",
                    "本笔同时申报大额授信额度：6,000,000 元\n授信对象：另列主体"))
            elif trap.kind == TrapKind.AMBIGUOUS_VERSION.value:
                # 业务日挪进目标规则两个版本的**生效区间交集**
                windows = [(r.effective_from, r.effective_to)
                           for r in rules if r.rule_id == trap.target_rule_id]
                if windows:
                    start = max(w[0] for w in windows)
                    ends = [w[1] for w in windows if w[1] is not None]
                    end = min(ends) if ends else None
                    # 左闭右开：落在 [start, end) 内部才真的歧义
                    if end is not None and start < end:
                        business_date = start + timedelta(
                            days=crng.randint(0, (end - start).days - 1))
        if drop_field:
            facts = tuple(f for f in facts if f.field_name != drop_field)
            fact_map = {f.field_name: f.value for f in facts}
        # 参与判定的取值（矛盾件：字段在材料里有，但**不可判定**）
        eval_map = {k: v for k, v in fact_map.items() if k not in exclude_from_eval}

        # ---- 规则真值：自己细分三类成因 ----
        #
        # 切片 1 的 ``RuleStore.bind()`` 把「产品/机构范围排除」与「时间版本缺口」
        # 都归为 NO_VERSION_MATCH（切片 1 评审意见 9）。但对**真值**来说两者语义
        # 完全不同——前者是"这条规则根本不适用于本案"，后者才是"该适用却没有
        # 适用版本"。所以真值侧自己细分，不复用 bind() 的粗分类。
        truth_rules: List[RuleTruth] = []
        judged = na = unresolved = 0
        unresolved_reasons: List[str] = []

        # 按 rule_id 分组：**同一 rule_id 的多个版本是同一条规则的候选版本**，
        # 不是多条规则——真值里一条规则只能占一行。
        grouped: Dict[str, List[Rule]] = {}
        for rule in rules:
            grouped.setdefault(rule.rule_id, []).append(rule)

        for rule_id, versions in sorted(grouped.items()):
            probe = versions[0]
            if not (probe.covers_product(product) and probe.covers_org(org)):
                truth_rules.append(RuleTruth(
                    rule_id, probe.version, "不适用", "不适用",
                    severity=probe.severity.value,
                    evidence_fields=tuple(probe.required_facts),
                ))
                na += 1
                continue

            effective_versions = [r for r in versions if r.effective_on(business_date)]
            if len(effective_versions) == 0:
                truth_rules.append(RuleTruth(
                    rule_id, probe.version, "未判定", "不适用",
                    severity=probe.severity.value, reason_code="NO_VERSION_MATCH",
                    evidence_fields=tuple(probe.required_facts),
                ))
                unresolved += 1
                unresolved_reasons.append("NO_VERSION_MATCH")
                continue
            if len(effective_versions) > 1:
                truth_rules.append(RuleTruth(
                    rule_id, " / ".join(v.version for v in effective_versions),
                    "未判定", "不适用",
                    severity=probe.severity.value, reason_code="AMBIGUOUS_VERSION",
                    evidence_fields=tuple(probe.required_facts),
                ))
                unresolved += 1
                unresolved_reasons.append("AMBIGUOUS_VERSION")
                continue

            active = effective_versions[0]
            evaluation = engine.evaluate(active, eval_map)
            if evaluation.coverage.value == "未判定":
                code = (evaluation.reason_code.value
                        if evaluation.reason_code else "MISSING_FACT")
                truth_rules.append(RuleTruth(
                    active.rule_id, active.version, "未判定", "不适用",
                    severity=active.severity.value, reason_code=code,
                    evidence_fields=tuple(evaluation.fact_refs),
                ))
                unresolved += 1
                unresolved_reasons.append(code)
                continue
            truth_rules.append(RuleTruth(
                active.rule_id, active.version, "已判定", evaluation.verdict.value,
                severity=active.severity.value,
                evidence_fields=tuple(evaluation.fact_refs),
                hit_label=evaluation.hit_label or "",
            ))
            judged += 1

        if trap is not None and trap.kind == TrapKind.CONTRADICTION.value:
            # 两渠道取值矛盾 → 事实层口径是**低置信**（切片 3），不是「缺事实」
            truth_rules = tuple(
                r if r.reason_code != "MISSING_FACT" else RuleTruth(
                    r.rule_id, r.rule_version, r.coverage, r.verdict,
                    severity=r.severity, reason_code="LOW_CONFIDENCE",
                    evidence_fields=r.evidence_fields, hit_label=r.hit_label)
                for r in truth_rules)

        # ---- 材料（裁判只看这个） ----
        # 缺口件：对应要素的**那一行**不出现（判「缺漏」的前提就是读不到）。
        materials_list: List[Material] = []

        def _add(kind: str, title: str, text: str) -> None:
            materials_list.append(
                _material(case_id, len(materials_list) + 1, kind, title, text))

        element_lines = ["借款人：%s" % borrower, "产品类型：%s" % product]
        if drop_field != "industry":
            element_lines.append("行业：%s" % industry)
        element_lines.append("机构层级：%s" % org)
        if drop_field != "loan_amount":
            element_lines.append("申请金额：%s 元" % _fmt(loan_amount))
        if drop_field != "tenor_months":
            element_lines.append("申请期限：%d 个月" % tenor)
        if drop_field != "branch_count":
            element_lines.append("分支机构数量：%d 家" % branch_count)
        element_lines.append("经办日期：%s" % business_date.isoformat())
        _add("申请要素表", "授信申请要素", "\n".join(element_lines))
        if drop_field != "monthly_revenue":
            _add("财务要素", "营业收入申报（按月）",
                 "申报月营业收入：%s 元\n申报口径：月营业收入\n"
                 "报送方式：纸质扫描件（OCR 录入）" % _fmt(monthly_revenue))
        if drop_field != "declared_revenue":
            _add("财务要素", "营业收入累计申报",
                 "累计申报营业收入：%s 元\n申报口径：近十二个月合计\n"
                 "报送方式：纸质扫描件（OCR 录入）" % _fmt(declared_revenue))
        if drop_field != "flow_6m_total":
            _add("账户流水", "近六个月账户流水汇总",
                 "账户流水合计：%s 元\n统计区间：近六个月\n"
                 "取数渠道：核心系统只读接口" % _fmt(flow_total))
        if drop_field != "approver_authority":
            _add("授权信息", "审批权限主数据",
                 "本笔审批人授权额度：%s 元\n审批人岗位：支行审批岗\n"
                 "额度来源：授权额度与审批权限主数据" % _fmt(approver_authority))
        for kind_m, title_m, text_m in extra_materials:
            _add(kind_m, title_m, text_m)      # 顺序编号，不留 M90 这类印记
        materials = tuple(materials_list)

        out.append(SynthCase(
            case_id=case_id,
            product_type=product,
            org_level=org,
            business_date=business_date.isoformat(),
            borrower=borrower,
            materials=materials,
            facts=facts,
            rules=tuple(truth_rules),
            coverage={"judged": judged, "not_applicable": na,
                      "unresolved": unresolved, "total": len(truth_rules)},
            unresolved_reasons=tuple(unresolved_reasons),
            seed=case_seed,
            trap=trap,
        ))
    return tuple(out)