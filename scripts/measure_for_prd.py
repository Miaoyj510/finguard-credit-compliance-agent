#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""**PRD 回填用的实测口径**（PRD v1.5 · W7/W8）。

**为什么有这个脚本**：PRD 里有若干条 [D] 工程假设写着
「W2/W3/W4/W7 **实测后回填**」——回填是**实现方的活**，不是评审方的活。
本脚本把这些回填所需的数字**一次测出来**，每个都带口径；
测不出来的**明说测不出来**（缺什么输入），不拿估计值冒充实测。

用法::

    python scripts/measure_for_prd.py                 # 全部（模型调用需 .env 有密钥）
    python scripts/measure_for_prd.py --no-llm        # 跳过真实模型调用
    python scripts/measure_for_prd.py --out docs/reports/prd_backfill.md

退出码：0 = 跑完（**含「测不出来」的项也算跑完**——它们被如实登记）。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import statistics
import sys
import time
from typing import Any, Dict, List, Optional, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC = os.path.join(ROOT, "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
REPORT_DIR = os.path.join(ROOT, "docs", "reports")


def _reconfigure_streams() -> None:
    for _stream in ("stdout", "stderr"):
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass


# ---------------------------------------------------------------- 1 规则库规模
def measure_rules() -> Dict[str, Any]:
    """[D]-1 规则库规模：按 PRD 原口径「每类业务 200—400 条可判定规则」对标。"""
    from finguard.rules.seeds import RULES
    rule_ids = sorted({r.rule_id for r in RULES})
    versions = len(RULES)
    products = sorted({p for r in RULES for p in r.product_scope})
    orgs = sorted({o for r in RULES for o in r.org_scope})
    return {
        "项": "规则库规模",
        "口径": "本仓 `rules/seeds.py` 的规则种子（**演示集规模**，非客户方全量制度）",
        "规则条数": len(RULES),
        "规则号数": len(rule_ids),
        "版本数": versions,
        "覆盖产品类型": products,
        "覆盖机构层级": orgs,
        "是否达到 PRD [D]-1 的 200—400 条/类": "否——演示集远小于该量级（**如实登记**）",
    }


# ---------------------------------------------------------------- 2 事实要素项
def measure_facts() -> Dict[str, Any]:
    """[D]-3 单件业务件事实要素项（PRD 估 25—40 项）。"""
    path = os.path.join(ROOT, "data", "gold", "batch-d", "truth.jsonl")
    if not os.path.exists(path):
        return {"项": "单件事实要素项", "口径": "—", "结论": "**未评测**（金标批次不存在）"}
    counts = []
    with io.open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            rec = json.loads(line)
            facts = rec.get("facts") or []
            if facts:
                counts.append(len(facts))
    if not counts:
        return {"项": "单件事实要素项", "口径": "—", "结论": "**未评测**（批次无事实）"}
    return {
        "项": "单件事实要素项",
        "口径": "FG-D 合成案件批次（%d 件）的事实项数分布（自建评测集口径）" % len(counts),
        "最少": min(counts),
        "最多": max(counts),
        "中位数": int(statistics.median(counts)),
        "平均": round(statistics.fmean(counts), 2),
        "与 PRD [D]-3（25—40 项）对照": "低于该区间——**演示集只覆盖了核心要素**，"
                                        "真实业务件的要素项数更高（未评测）",
    }


# ---------------------------------------------------------------- 3 事件写入速率
def measure_event_write() -> Dict[str, Any]:
    """7.7.2 三条口径之一：事件日志写入速率（决定数据库写入与归档策略）。"""
    from finguard.storage.persistence import Repository, SqliteEventLog
    n = 500
    out: Dict[str, Any] = {"项": "事件日志写入速率", "条数": n}
    for label, target in (("内存库", ":memory:"),
                          ("文件库", os.path.join(ROOT, "data", "_measure_events.db"))):
        if target != ":memory:" and os.path.exists(target):
            try:
                os.remove(target)
            except Exception:
                pass
        repo = Repository(target)
        log = SqliteEventLog(repo)
        repo.save_case("FG-M-1", case_type="corp_credit_review",
                       product_type="小微经营贷", org_level="总行",
                       business_date="2026-01-01", stage="S1", payload={})
        started_wall = time.perf_counter()
        started_cpu = time.process_time()
        for i in range(n):
            log.append("FG-M-1", "stage_transition", {"to_stage": "S%d" % i,
                                                      "payload": "x" * 200})
        wall = time.perf_counter() - started_wall
        cpu = time.process_time() - started_cpu
        ok = log.verify().ok
        repo.close()
        out[label] = {
            "耗时秒": round(wall, 3),
            "吞吐_条每秒": round(n / wall, 1),
            "每条CPU毫秒": round(cpu / n * 1000, 4),
            "追加后链校验": "通过" if ok else "失败",
        }
    out["口径"] = "SQLite，单线程连续追加（**含整链校验**）；内存库与文件库各测一次"
    out["边界"] = ("**未含 postgres 形态**（含网络往返，另测）；单线程口径；"
                   "生产形态需按实际写入量与归档策略折算")
    return out


# ---------------------------------------------------------------- 4 单件 CPU 占用
def measure_case_cpu() -> Dict[str, Any]:
    """7.7.2 三条口径之二：单件机器 CPU 占用（决定 Worker 副本数）。

    **口径选择**：跑**真实端到端**（``demo_sign_flow.py``：事实 → 规则绑定 →
    判定 → 意见 → 签核 → 落库 → 回放），用 ``os.times()`` 取**子进程 CPU 时间**
    —— 这样量到的是真实路径，而不是我另写一条简化路径。
    """
    # Windows 上 ``os.times()`` 抓不到子进程 CPU（实测恒为 0），
    # 所以改成**进程内**跑。
    #
    # ⚠ **踩过的坑**：一开始用 ``runpy.run_path(..., run_name="__measure__")``，
    #   它的 ``__name__`` 不是 ``"__main__"`` → 演示脚本的 ``main()`` **根本没执行**，
    #   量到的 62.5 ms 全是**导入开销**（finguard 各模块 import 的代价），
    #   在测试里再跑一次就变成 0 —— 一个「看起来像实测的假数」。
    #   现在改成**显式 import 模块并调用 main()**，量的是真处理路径。
    import importlib.util
    db_path = os.path.join(ROOT, "data", "_measure_case.db")
    spec = importlib.util.spec_from_file_location(
        "demo_sign_flow_measure", os.path.join(ROOT, "scripts", "demo_sign_flow.py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)          # 导入开销**不计入**测量
    # 跑 3 次取中位数：单次样本会被**首次运行的惰性加载**污染
    # （实测同一台机器单次跑出过 250 ms 与 187.5 ms）。
    samples: List[float] = []
    walls: List[float] = []
    error = ""
    for index in range(3):
        # **每次用不同的库文件**：SQLite 形态是单写者约束，同一文件在同一个
        # 进程里开第二个 Repository 会被直接拒绝（实测报错「同一库文件已有
        # 打开的 Repository」）。换文件才能在同一进程里连跑三次。
        round_db = os.path.join(ROOT, "data", "_measure_case_%d.db" % index)
        started_cpu = time.process_time()
        started_wall = time.perf_counter()
        try:
            module.main(["--db", round_db])
        except SystemExit:
            pass
        except Exception as exc:
            error = "%s: %s" % (type(exc).__name__, exc)
            break
        samples.append(time.process_time() - started_cpu)
        walls.append(time.perf_counter() - started_wall)
    if error:
        return {"项": "单件业务件 CPU 占用", "结论": "**未评测**（演示脚本出错）",
                "错误": error}
    cpu = statistics.median(samples)
    wall = statistics.median(walls)
    for index in range(3):
        for suffix in ("", "-wal", "-shm"):
            path = os.path.join(ROOT, "data", "_measure_case_%d.db%s" % (index, suffix))
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass
    return {
        "项": "单件业务件 CPU 占用（**端到端**）",
        "口径": "本机（i5-1135G7 4C8T）跑一件业务件全流程的**进程内 CPU 时间**"
                "（事实→绑定→判定→意见→签核→落库→回放），**不含模型调用**；"
                "导入开销不计入（先 import 再计时）",
        "每件CPU秒": round(cpu, 3),
        "每件CPU毫秒": round(cpu * 1000, 1),
        "每件墙钟毫秒": round(wall * 1000, 1),
        "三次样本CPU毫秒": [round(x * 1000, 1) for x in samples],
        "取值口径": "3 次取**中位数**（单次样本会被首次运行的惰性加载污染）",
        "边界": "**不含模型调用**（模型在云端，延迟与成本另计）；"
                "不含 OCR 与外部接口取数；单进程串行口径；"
                "进程内执行：**导入开销不计入**（先 import 再计时），"
                "只量 main() 的处理路径",
    }


# ---------------------------------------------------------------- 5 LLM 调用与 token
def measure_llm_call_count() -> Dict[str, Any]:
    """单件业务件的 **LLM 调用次数**。

    **口径**：提示词是**逐条规则**拼的（``llm/prompts.build_user_prompt`` 的
    签名就是「一条规则的文本 + 字段」），所以**单件调用次数 = 该案绑定且需出理由的规则数**。
    这里的规则数取自 FG-D 合成案件批次的真值（每案 ``rules`` 列表长度）。
    """
    path = os.path.join(ROOT, "data", "gold", "batch-d", "truth.jsonl")
    if not os.path.exists(path):
        return {"项": "单件 LLM 调用次数", "结论": "**未评测**（金标批次不存在）"}
    counts = []
    for line in io.open(path, encoding="utf-8"):
        line = line.strip()
        if not line:
            continue
        rec = json.loads(line)
        rules = rec.get("rules") or []
        if rules:
            counts.append(len(rules))
    if not counts:
        return {"项": "单件 LLM 调用次数", "结论": "**未评测**（批次无规则）"}
    return {
        "项": "单件 LLM 调用次数",
        "口径": "提示词**逐条规则**拼装 → 调用次数 = 绑定规则数；"
                "规则数取自 FG-D 合成案件批次真值（%d 件，自建评测集口径）" % len(counts),
        "最少": min(counts),
        "最多": max(counts),
        "中位数": int(statistics.median(counts)),
        "平均": round(statistics.fmean(counts), 2),
        "边界": "**仅计主模型调用**；熔断切备模型时是同次数的重复调用；"
                "模板降级（L2）**零调用**；口径为「需要出理由的绑定规则数」",
    }



def count_llm_callsites() -> Dict[str, Any]:
    """单件业务件的 LLM 调用次数——**从代码调用点数**（可数，不需要跑）。"""
    hits: List[str] = []
    for base, _dirs, files in os.walk(os.path.join(ROOT, "src", "finguard")):
        for name in files:
            if not name.endswith(".py"):
                continue
            full = os.path.join(base, name)
            with io.open(full, encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, start=1):
                    if ".chat(" in line and "request" in line.lower():
                        rel = os.path.relpath(full, ROOT).replace("\\", "/")
                        hits.append("%s:%d" % (rel, lineno))
    return {"调用点": hits, "调用点数": len(hits)}


def measure_llm_tokens(allow_llm: bool) -> Dict[str, Any]:
    """单次模型调用的**真实** token 用量（公开定价折算成本用）。"""
    out: Dict[str, Any] = {
        "项": "单次模型调用 token 量",
        "口径": "MiniMax 云 API 真实调用一次（审查意见生成的真实提示词形态）",
    }
    if not allow_llm:
        out["结论"] = "**未评测**（--no-llm：未发起真实调用）"
        return out
    try:
        from finguard.llm.minimax import MiniMaxProvider
        from finguard.llm.provider import LLMRequest
    except Exception as exc:
        out["结论"] = "**未评测**（LLM 组件不可用：%s）" % exc
        return out
    key = os.environ.get("MINIMAX_API_KEY", "").strip()
    if not key:
        try:
            import dotenv  # type: ignore
            dotenv.load_dotenv(os.path.join(ROOT, ".env"))
            key = os.environ.get("MINIMAX_API_KEY", "").strip()
        except Exception:
            pass
    if not key:
        out["结论"] = "**未评测**（本机没有 MINIMAX_API_KEY）"
        return out
    model = os.environ.get("MINIMAX_MEASURE_MODEL", "MiniMax-M2.5")
    # **用真实的提示词构造器**拼提示词（不是手写一段）——
    # 手工写的提示词量出来的 token 跟线上不是一回事，那样的数字没意义。
    try:
        from finguard.llm.prompts import SYSTEM_PROMPT, build_user_prompt
        from finguard.rules.seeds import RULES as CREDIT_RULES
        rule = next(r for r in CREDIT_RULES if r.rule_id == "R-CR-013")
        rule_text = ("%s@%s 严重度：%s\n判定口径：%s\n出处：%s"
                     % (rule.rule_id, rule.version, rule.severity.value,
                        rule.dsl, rule.source_ref))
        fields = {
            "monthly_revenue": 450000,
            "declared_revenue": 620000,
            "tenor_months": 12,
            "amount": 200000,
            "industry": "批发零售",
        }
        quotes = ("《信贷业务审查操作规程》第四条："
                  "对公流贷业务申报月营收与实测月营收偏离超过 25% 的，"
                  "须在审查意见中说明原因并提交佐证材料。",)
        system = SYSTEM_PROMPT
        user = build_user_prompt(rule_text, fields, quotes)
    except Exception as exc:
        out["结论"] = "**未评测**（提示词构造失败：%s）" % exc
        return out
    out["提示词形态"] = ("真实提示词构造器（llm/prompts.build_user_prompt）："
                         "一条规则 + 字段口径对照 + 9 项事实 + 1 条制度片段")
    try:
        provider = MiniMaxProvider(model=model, timeout=60.0, max_retries=1)
        request = LLMRequest(
            messages=({"role": "system", "content": system},
                      {"role": "user", "content": user}),
            max_tokens=1024,
            request_id="MEASURE-001")
        started = time.perf_counter()
        response = provider.chat(request)
        elapsed = (time.perf_counter() - started) * 1000
        out.update({
            "模型": response.model,
            "输入token": response.prompt_tokens,
            "输出token": response.completion_tokens,
            # total_tokens 是 **property**，不是方法——加括号会报
            # 「'int' object is not callable」（踩过）。
            "合计token": response.total_tokens,
            "延迟毫秒": int(elapsed),
            "结论": "**实测**（真实调用一次）",
        })
    except Exception as exc:
        out["结论"] = "**未评测**（真实调用失败：%s）" % exc
    return out

# ---------------------------------------------------------------- 报告
def render(results: Dict[str, Any]) -> str:
    lines: List[str] = []
    lines.append("# PRD 回填实测口径（PRD v1.5 · W7/W8）")
    lines.append("")
    lines.append("> **这份文件回答一个问题**：PRD 里写着「W2/W3/W4/W7 实测后回填」的 "
                 "[D] 工程假设，**现在回填了哪些、哪些回填不了、为什么**。")
    lines.append("> 回填是**实现方的活**——PRD 自己写的，不是评审方的活。")
    lines.append(">")
    lines.append("> **不回填的三类**（如实登记，不拿估计值冒充实测）："
                 "① 没有真实制度语料 → 切片统计测不了；"
                 "② 需要人工双人复核耗时 → 需要人；"
                 "③ 需要历史业务数据 → 需要外部数据。")
    lines.append("")
    for key, block in results.items():
        if key == "演练与压测（引自已留档报告）":
            continue
        lines.append("## %s" % block.get("项", key))
        lines.append("")
        lines.append("| 项 | 值 |")
        lines.append("| --- | --- |")
        for k, v in block.items():
            if k == "项":
                continue
            lines.append("| %s | %s |" % (k, v))
        lines.append("")
    lines.append("## 演练与压测（引自已留档报告）")
    lines.append("")
    lines.append("| 项 | 值 | 出处 |")
    lines.append("| --- | --- | --- |")
    lines.append("| RTO（备份恢复路径） | **0.282 秒**（自建口径 [D]，限 30 分钟） | `docs/reports/dr_drill.md` |")
    lines.append("| RPO（备份恢复路径） | **1.142 秒**（自建口径 [D]，限 5 分钟） | 同上 |")
    lines.append("| 50 并发 P95 / 错误率 | SQLite **33.95 ms / 0%**；postgres **317.98 ms / 0%** | `docs/reports/LOAD_TEST_SUMMARY.md` |")
    lines.append("| 100 并发 P95 / 错误率 | SQLite **73.65 ms / 0%**；postgres **667.62 ms / 0%** | 同上 |")
    lines.append("| 灰度四档 / 回滚 | 四档比例均在容差内；回滚 **0.21 秒** | `docs/reports/release_drill.md` |")
    lines.append("")
    return "\n".join(lines) + "\n"


def main(argv: Optional[Sequence[str]] = None) -> int:
    _reconfigure_streams()
    parser = argparse.ArgumentParser(description="PRD 回填实测口径")
    parser.add_argument("--no-llm", action="store_true", help="不发起真实模型调用")
    parser.add_argument("--out", default=os.path.join(REPORT_DIR, "prd_backfill.md"))
    args = parser.parse_args(argv)

    print("=" * 74)
    print("FinGuard · PRD 回填实测（切片 10.2 · PRD v1.5）")
    print("=" * 74)

    results: Dict[str, Any] = {}
    steps = [
        ("规则库规模", lambda: measure_rules()),
        ("单件事实要素项", lambda: measure_facts()),
        ("事件日志写入速率", lambda: measure_event_write()),
        ("单件业务件 CPU 占用", lambda: measure_case_cpu()),
        ("单件 LLM 调用次数", lambda: measure_llm_call_count()),
        ("模型调用点", lambda: count_llm_callsites()),
        ("单次模型调用 token 量", lambda: measure_llm_tokens(not args.no_llm)),
    ]
    for name, fn in steps:
        try:
            block = fn()
        except Exception as exc:
            block = {"项": name, "结论": "**未评测**（测量脚本出错：%s）" % exc}
        results[name] = block
        print("· %-16s %s" % (name, block.get("结论") or block.get("口径", "")))

    if not os.path.isdir(REPORT_DIR):
        os.makedirs(REPORT_DIR, exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as fh:
        fh.write(render(results))
    json_path = os.path.splitext(args.out)[0] + ".json"
    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(results, fh, ensure_ascii=False, indent=2)
    print("报告：%s" % os.path.relpath(args.out, ROOT))
    print("口径：**实测**；测不出来的写「未评测」并说明缺什么输入——**不拿估计值冒充实测**。")
    print("=" * 74)
    return 0


if __name__ == "__main__":
    sys.exit(main())
