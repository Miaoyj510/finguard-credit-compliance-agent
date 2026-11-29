#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""GATE-8 上线前提检查器（PRD 12.4 · 切片 9.4）。

把 GATE-8 的七项与评审追加项写成**可执行的检查清单**——
每条要么机器可查，要么明确标成「须人工签字」，**不许含糊过去**。

三类状态（与评测 Gate 同一套口径）：

    达标     要求已满足（机器查出来，或人工签字记录在案）
    未达标   机器查出来**不满足**——这是缺陷，不是「还没做」
    未评测   人工项未签字 / 缺外部证据（staging 演练、压测报告、法务闭环……）

**未评测不等于达标**：一票否决的口径在这里同样成立。

用法::

    python scripts/gate8_check.py                 # 打印清单与判定
    python scripts/gate8_check.py --json out.json # 存档 JSON
    python scripts/gate8_check.py --strict        # 非「通过」一律退出码 1
                                                  #（未达标与未评测都拦——
                                                  # 未评测 ≠ 达标，评审修正）
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import subprocess
import sys
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_CONFIG = os.path.join(ROOT, "config", "production_prerequisites.json")

STATUS_OK = "达标"
STATUS_FAIL = "未达标"
STATUS_PENDING = "未评测"


# ---------------------------------------------------------------- 检查器
def _read(path: str) -> str:
    full = path if os.path.isabs(path) else os.path.join(ROOT, path)
    if not os.path.exists(full):
        return ""
    with io.open(full, encoding="utf-8") as fh:
        return fh.read()


def _code_only(path: str, text: str) -> str:
    """代码文件去注释后再匹配。

    **为什么必须去注释**：评审方在 persistence.py 里留了一句
    「那需要 HMAC 链密钥（``FINGUARD_CHAIN_KEY``），属生产形态切片」——
    纯文本匹配会把这句**注释**当成「能力已实现」，判出一个假阳性。
    评审方把这类叫「永真断言」：查的是**代码**，不是**提到过**。
    """
    if not path.endswith((".py", ".yml", ".yaml")):
        return text
    # yml/yaml：整行 # 注释同样剥掉（评审补充——compose 的历史缺陷说明
    # 写在注释里，含旧模式字样，不剥会喂给「提到过」假阳性）
    # 注：这里**不剥 docstring**——正则剥三引号块会因配对错位把整个文件吞掉
    # （实测踩过）。改为「模式本身带代码级特征」：例如要求出现
    # getenv("FINGUARD_CHAIN_KEY") 而不是光出现 FINGUARD_CHAIN_KEY，
    # 这样注释与 docstring 里的「提及」都判不出达标。
    out: List[str] = []
    for raw in text.splitlines():
        stripped = raw.strip()
        if stripped.startswith("#"):
            continue
        # 去掉行尾注释（字符串里的 # 会误伤，但本清单匹配的都是标识符与短语）
        idx = raw.find("  #")
        if idx > 0:
            raw = raw[:idx]
        out.append(raw)
    return "\n".join(out)


def _is_gitignored(pattern: str) -> bool:
    """查 .gitignore 是否覆盖该路径（不用起 git 进程，快且无副作用）。"""
    text = _read(".gitignore")
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line == pattern or line.rstrip("/") == pattern.rstrip("/"):
            return True
        if line.endswith("/") and pattern.startswith(line):
            return True
    return False


def _example_has_secret(example_path: str) -> Optional[str]:
    """检查样例文件里有没有**非空**的密钥值。返回命中的键名。"""
    text = _read(example_path)
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip("\"'")
        if not value:
            continue
        if any(tag in key.upper() for tag in ("API_KEY", "SECRET", "PASSWORD", "TOKEN")):
            return key
    return None


def check_item(item: Dict[str, Any]) -> Dict[str, Any]:
    """执行一条检查，返回状态与说明。"""
    kind = item.get("check", "manual")
    params = item.get("params") or {}
    if kind == "manual":
        return {"status": STATUS_PENDING, "detail": "人工项：须签字或外部证据，框架不代签"}
    if kind == "file_contains":
        path = params.get("file", "")
        text = _code_only(path, _read(path))
        pattern = params.get("pattern", "")
        if not text:
            return {"status": STATUS_FAIL, "detail": "文件不存在：%s" % params.get("file")}
        if re.search(pattern, text):
            return {"status": STATUS_OK,
                    "detail": "命中 %s（已排除注释）" % params.get("file")}
        return {"status": STATUS_FAIL,
                "detail": "未在 %s 中找到 /%s/" % (params.get("file"), pattern)}
    if kind == "file_missing_pattern":
        path = params.get("file", "")
        text = _code_only(path, _read(path))
        pattern = params.get("pattern", "")
        if not text:
            # 文件不存在不是「不含」——是检查前提坏了（评审修正）。
            # 缺文件判「达标」正是本检查器反对的永真路径：
            # 目标被删/改名后，这一项会永远绿灯，而且没人知道。
            return {"status": STATUS_FAIL, "detail": "文件不存在：%s（无法判定）"
                    % params.get("file")}
        if re.search(pattern, text):
            return {"status": STATUS_FAIL,
                    "detail": "%s 中出现了不该出现的内容 /%s/" % (params.get("file"), pattern)}
        return {"status": STATUS_OK, "detail": "未出现不该有的内容"}
    if kind == "file_sections":
        text = _read(params.get("file", ""))
        if not text:
            return {"status": STATUS_FAIL, "detail": "文件不存在：%s" % params.get("file")}
        missing = [s for s in params.get("sections", ()) if s not in text]
        if missing:
            return {"status": STATUS_FAIL, "detail": "缺章节：%s" % "、".join(missing)}
        return {"status": STATUS_OK, "detail": "章节齐备（%d 节）" % len(params.get("sections", ()))}
    if kind == "env_clean":
        problems: List[str] = []
        if not _is_gitignored(params.get("gitignore", ".env")):
            problems.append("%s 未被 .gitignore 覆盖" % params.get("gitignore"))
        hit = _example_has_secret(params.get("example", ".env.example"))
        if hit:
            problems.append("%s 里 %s 有非空值" % (params.get("example"), hit))
        if problems:
            return {"status": STATUS_FAIL, "detail": "；".join(problems)}
        return {"status": STATUS_OK, "detail": "密钥不入库"}
    return {"status": STATUS_PENDING, "detail": "未知检查方式：%s" % kind}


# ---------------------------------------------------------------- 主流程
def run_check(config_path: Optional[str] = None) -> Dict[str, Any]:
    target = config_path or DEFAULT_CONFIG
    with io.open(target, encoding="utf-8") as fh:
        config = json.load(fh)
    results: List[Dict[str, Any]] = []
    for item in config.get("items", ()):
        outcome = check_item(item)
        results.append({
            "id": item.get("id", ""),
            "group": item.get("group", ""),
            "requirement": item.get("requirement", ""),
            "basis": item.get("basis", ""),
            "note": item.get("note", ""),
            "status": outcome["status"],
            "detail": outcome["detail"],
        })
    ok = [r for r in results if r["status"] == STATUS_OK]
    fail = [r for r in results if r["status"] == STATUS_FAIL]
    pending = [r for r in results if r["status"] == STATUS_PENDING]
    if fail:
        overall = "未通过"
    elif pending:
        overall = "待补齐"
    else:
        overall = "通过"
    return {
        "gate": config.get("gate", "GATE-8"),
        "version": config.get("version", ""),
        "generated_at": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "overall": overall,
        "counts": {"达标": len(ok), "未达标": len(fail), "未评测": len(pending)},
        "items": results,
        "note": config.get("note", ""),
    }


def _print(report: Dict[str, Any]) -> None:
    print("FinGuard · GATE-8 上线前提检查")
    print("清单版本：%s   生成时间：%s" % (report["version"], report["generated_at"]))
    print("-" * 92)
    for item in report["items"]:
        mark = {STATUS_OK: "✓", STATUS_FAIL: "✗", STATUS_PENDING: "—"}[item["status"]]
        print("%s %-7s %-16s %s" % (mark, item["id"], item["group"][:14], item["requirement"]))
        print("        → %s｜%s" % (item["status"], item["detail"]))
        if item.get("note"):
            print("        备注：%s" % item["note"])
    print("-" * 92)
    counts = report["counts"]
    print("达标 %d ／ 未达标 %d ／ 未评测 %d　→　**GATE-8 %s**"
          % (counts["达标"], counts["未达标"], counts["未评测"], report["overall"]))
    if report["overall"] != "通过":
        print("未评测 ≠ 达标：缺证据的项在补齐前，不得对外表述为「生产就绪」。")


def main(argv: Optional[Sequence[str]] = None) -> int:
    for _stream in ("stdout", "stderr"):   # Windows GBK 控制台打 ✓/— 会炸（同 run_eval.py）
        try:
            getattr(sys, _stream).reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    parser = argparse.ArgumentParser(description="GATE-8 上线前提检查")
    parser.add_argument("--config", default=None, help="前提清单路径")
    parser.add_argument("--json", default=None, help="把结果写成 JSON")
    parser.add_argument("--strict", action="store_true",
                        help="非「通过」即退出码 1（未达标与未评测都拦）")
    args = parser.parse_args(argv)

    report = run_check(args.config)
    _print(report)
    if args.json:
        path = args.json if os.path.isabs(args.json) else os.path.join(ROOT, args.json)
        directory = os.path.dirname(os.path.abspath(path))
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        with io.open(path, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
        print("已存档：%s" % os.path.relpath(path, ROOT))
    # --strict 语义（评审修正）：GATE-8 是上线闸门，不是缺陷看板——
    # 「未达标」和「未评测」都不得放行。只拦「未通过」的话，等 G8-15/16
    # 落地后 CI 会在 10 项外部证据仍欠着的情况下变绿，正是本检查器自己
    # 反对的「未评测当达标」。
    if args.strict and report["overall"] != "通过":
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
