#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""端到端演示：业务件 → 判定 → 审查意见 → **闸门签核（带一次性令牌）** → 落库 → 回放 → API 读第五层。

这条脚本是答辩演示的**主链**，把散在十个切片里的能力串成一条：

    切片 1 三键取版本 → 切片 2 DSL 判定 → 切片 3 事实层 → 切片 4 审查意见与引用闸门
      → 切片 5 编排与三处人审闸门 → 切片 9.3 身份与一次性签核令牌
      → 切片 6 事件日志与六层卷宗 → 切片 9.0 落库与只读 API → 切片 9.3-b 鉴权

跑法::

    python scripts/demo_sign_flow.py            # 全链跑一遍并打印证据
    python scripts/demo_sign_flow.py --json     # 额外打印落库摘要（JSON）
"""
from __future__ import annotations

import argparse
import io
import json
import os
import sys
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "src"))

from finguard.agents.auditor import Auditor                       # noqa: E402
from finguard.agents.harness.orchestrator import Harness          # noqa: E402
from finguard.api.server import ApiApp                           # noqa: E402
from finguard.domain.case import TripleKey                       # noqa: E402
from finguard.domain.case_state import CaseFile                  # noqa: E402
from finguard.facts.models import Confidence, FactField, FactSet, SourceChannel  # noqa: E402
from finguard.identity import LocalIdentityProvider, SignTokenVerifier        # noqa: E402
from finguard.rules.engine import RuleEngine                     # noqa: E402
from finguard.rules.registry import RuleStore                    # noqa: E402
from finguard.rules.seeds import RULES as CREDIT_RULES           # noqa: E402
from finguard.services.case_dossier import persist_case           # noqa: E402
from finguard.storage.factory import open_repository  # noqa: E402
from finguard.storage.persistence import Repository, SqliteEventLog  # noqa: E402

CASE_ID = "FG-DEMO-2026-000001"
NOW = "2026-11-29T10:00:00"
FACTS = {
    "monthly_revenue": 820000,
    "declared_revenue": 1000000,
    "tenor_months": 48,
    "industry": "房地产",
    "branch_count": 3,
    "approval_limit": 500000,
    "approver_authority": 300000,
}


def _factset() -> FactSet:
    return FactSet(fields={
        name: FactField(name=name, value=value, confidence=Confidence.HIGH,
                        channels=(SourceChannel.OCR, SourceChannel.API))
        for name, value in FACTS.items()
    })


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="端到端签核演示")
    parser.add_argument("--json", action="store_true", help="额外打印落库摘要")
    parser.add_argument("--db", default=os.path.join(ROOT, "data", "finguard.db"),
                        help="落库目标：SQLite 路径（界面与只读 API 才能读到）"
                             "或 postgres DSN（postgresql://…）")
    args = parser.parse_args(argv)

    print("=" * 74)
    print("FinGuard 端到端演示 · 一件业务件走完全链")
    print("=" * 74)

    # 1) 三键 + 规则绑定（切片 1）
    triple = TripleKey(date(2026, 10, 28), "小额经营贷", "二级分行")
    store = RuleStore(CREDIT_RULES)
    binding = store.bind(triple.business_date, triple.product_type, triple.org_level)
    print("\n【1】三键取版本：%s" % triple)
    for b in binding.bindings:
        print("    %s → %s" % (b.rule_id, b.version))
    for u in binding.unresolved:
        print("    %s → 须人工判定（%s）" % (u.rule_id, u.reason_code.value))

    # 2) 事实层 + 判定（切片 2 / 3）
    factset = _factset()
    engine = RuleEngine()
    # 判定链入口只有一个：``decision_ready()``（FR-FACT-03）——
    # 低置信与未裁决冲突字段从这里就被拦在外面。
    ready = factset.decision_ready()
    evaluations = []
    rules_map = {}
    for b in binding.bindings:
        rule = store.get(b.rule_id, b.version)
        rules_map["%s@%s" % (b.rule_id, b.version)] = rule
        evaluations.append(engine.evaluate(rule, ready, context=triple))
    print("\n【2】规则判定：")
    for ev in evaluations:
        print("    %s@%s → %s（%s）"
              % (ev.rule_id, ev.rule_version, ev.verdict.value, ev.reason))

    # 3) 审查意见 + 引用闸门（切片 4）
    auditor = Auditor()
    result = auditor.build(
        evaluations, factset, rules_map, case_id=CASE_ID,
        bound_rule_total=len(binding.bindings),
        unresolved_bindings=binding.unresolved)
    print("\n【3】审查意见（引用三件套齐全才进输出通道）：")
    for op in result.opinions:
        print("    %s %s@%s 严重度=%s 引用=%s"
              % (op.opinion_id, op.rule_id, op.rule_version,
                 op.severity.value, "、".join(op.fact_refs)))
    print("    覆盖度：%s" % result.coverage.to_dict())

    # 4) 闸门签核（切片 5 + 9.3：一次性令牌）
    identity = LocalIdentityProvider(":memory:")
    identity.create_account(
        "FG-U2", "Demo-GATEA-2026", display_name="合规员甲（演示）",
        role="内控合规审查岗", authorized_case_types=("corp_credit_review",))
    principal = identity.authenticate(
        "FG-U2", "Demo-GATEA-2026", device_fingerprint="dev-demo", ip="127.0.0.1").principal
    token = identity.authorize_sign(
        principal, case_id=CASE_ID, case_type="corp_credit_review",
        gate_id="GATE-A", action="签核")

    case = CaseFile(case_id=CASE_ID, triple_key=triple, case_type="corp_credit_review")
    harness = Harness(case, clock=lambda: NOW)
    stage = harness.auto_advance()
    for op in result.opinions:
        harness.record_opinion(op)
    print("\n【4】人审闸门：编排器推进到 %s" % stage.value)
    harness.sign_gate(
        "GATE-A", signer=principal.to_signer(), note="演示签核",
        sign_token=token.token, verifier=SignTokenVerifier(identity))
    gate = case.gates["GATE-A"]
    print("    签核人=%s 岗位=%s 时间=%s 设备=%s IP=%s"
          % (gate.signed_by, gate.signed_role, gate.signed_at,
             gate.device_fingerprint, gate.ip))
    print("    身份经服务端校验：%s" % gate.signed_with_identity_token)

    # 5) 落库：案件 + L4 + L5（切片 6 / 9.0 / 本切片）
    # 落库目标既可是 SQLite 路径，也可是 postgres DSN（切片 9.8 / 10.1）：
    # 换库只改这一处，其余流程一字不改。
    repository = open_repository(args.db)
    event_log = SqliteEventLog(repository)
    # 案件行先落：事件表对案件表有外键（库级约束），顺序反了写不进去
    repository.save_case(
        CASE_ID, case_type=case.case_type, product_type=triple.product_type,
        org_level=triple.org_level, business_date=triple.business_date.isoformat(),
        stage=case.stage.value, payload={"coverage": {}})
    for event in harness.events:
        event_log.append(event["case_id"], event["kind"], event.get("detail") or {})
    summary = persist_case(repository, case, stage_trail=[stage.value])
    print("\n【5】落库：%s" % summary)

    # 6) 回放（切片 6）
    from finguard.agents.replay import ReplayEngine
    verification = event_log.verify()
    print("\n【6】回放：事件 %d 条，哈希链校验 %s"
          % (len(event_log.events()), "通过" if verification.ok else "失败：%s" % verification.reason))

    # 7) 只读 API 读第五层（切片 9.0 / 9.3-b）
    app = ApiApp(repository, event_log=event_log, identity=identity, require_auth=True)
    # 只读 API 也要会话（切片 9.3-b）：未带 Cookie → 401
    status, payload = app.handle("GET", "/api/cases/%s/signatures" % CASE_ID)
    print("\n    未带会话 → %d %s" % (status, payload.get("error", "")))
    # 带上登录后的会话 Cookie 再读
    session = identity.authenticate(
        "FG-U2", "Demo-GATEA-2026", device_fingerprint="dev-demo", ip="127.0.0.1")
    status, payload = app.handle(
        "GET", "/api/cases/%s/signatures" % CASE_ID,
        headers={"cookie": "finguard_session=%s" % session.session_token})
    print("\n【7】API /api/cases/%s/signatures（带会话）→ %d" % (CASE_ID, status))
    if status == 200:
        for gate_id, g in sorted(payload["gates"].items()):
            print("    %s state=%s 签核人=%s 时间=%s 身份已核验=%s"
                  % (gate_id, g.get("state"), g.get("signed_by"),
                     g.get("signed_at"), g.get("signed_with_identity_token")))
        print("    身份已核验 %d 处 / 未核验 %d 处"
              % (payload["identity_verified"], payload["identity_unverified"]))
    else:
        print("    %s" % payload)

    if args.json:
        print("\n【落库摘要】%s" % json.dumps(summary, ensure_ascii=False))
    print("\n" + "=" * 74)
    print("落库目标：%s" % args.db)
    print("用本地 API 看界面：")
    print("  FINGUARD_IDENTITY_DB=data/identity.db")
    print("  FINGUARD_DB_PATH=%s" % args.db)
    print("  python -m finguard.api")
    print("  然后打开 http://127.0.0.1:8765/ （先在 /login.html 用演示账号登录）")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
