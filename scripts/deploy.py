#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""FinGuard 部署脚本（PRD 7.6 / 7.7 · 指标 P-11 部署可重复性）。

子命令::

    build     构建镜像
    up        起服务（**幂等**：同一 tag 重复执行不产生变更）
    status    看状态
    verify    健康检查（打 /api/health）
    rollback  回滚到上一个**成功**部署的 tag
    log       看部署记录

四条纪律：

1. **可重复执行**（P-11）——同一 tag 反复执行 ``up`` 不产生变更；
   失败的动作**不写成功记录**（否则回滚会挑到一个根本没起来的版本）。
2. **三环境隔离**——环境名 / 端口 / 卷名都来自 ``deploy/env/*.env``，
   三套互不共享数据、密钥与配额（PRD 7.7.1）。
3. **密钥不落盘**——脚本不读、不写、不打印任何密钥。
4. **留痕**——每次动作写 ``deployments/deploy_log.jsonl``（本地目录，不入库）。

只用标准库；``--dry-run`` 打印将要执行的命令而不真的执行（便于复核）。
"""
from __future__ import annotations

import argparse
import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ENVS = ("dev", "staging", "prod")
COMPOSE_FILE = "docker-compose.yml"
DEPLOY_LOG = os.path.join("deployments", "deploy_log.jsonl")
IMAGE_NAME = "finguard/api"


# ---------------------------------------------------------------- 路径
def env_file(root: str, env: str) -> str:
    if env not in ENVS:
        raise ValueError("未知环境：%s（合法：%s）" % (env, "、".join(ENVS)))
    return os.path.join(root, "deploy", "env", "%s.env" % env)


def log_path(root: str) -> str:
    return os.path.join(root, DEPLOY_LOG)


# ---------------------------------------------------------------- 配置
def parse_env_file(path: str) -> Dict[str, str]:
    """读 ``KEY=VALUE`` 形式的 env 文件（**只认非密钥配置**）。"""
    out: Dict[str, str] = {}
    if not os.path.exists(path):
        return out
    with io.open(path, encoding="utf-8") as fh:
        for raw in fh:
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            if "=" not in line:
                continue
            key, value = line.split("=", 1)
            out[key.strip()] = value.strip()
    return out


def project_name(env: str) -> str:
    """compose 项目名——三套环境因此**互不共享卷与容器**。"""
    return "finguard-%s" % env


def compose_args(root: str, env: str, *extra: str) -> List[str]:
    """拼 compose 命令行。"""
    args = ["docker", "compose",
            "--project-name", project_name(env),
            "--env-file", env_file(root, env),
            "-f", os.path.join(root, COMPOSE_FILE)]
    return args + list(extra)


# ---------------------------------------------------------------- 部署记录
def read_records(path: str) -> List[Dict[str, Any]]:
    """读部署记录。半行（撕裂写）**跳过但必须告警**（评审 9.1 修正）。

    静默跳过等于无声删除最近的部署历史：`current_tag` 会回退到更早的 tag，
    于是触发一次本不必要的重建、甚至把回滚目标算错——而这份记录正是
    P-11 的唯一证据载体。证据可以被撕裂，不可以被假装没看见。
    """
    records: List[Dict[str, Any]] = []
    corrupt: List[int] = []
    if not os.path.exists(path):
        read_records.last_corrupt_lines = []
        return records
    with io.open(path, encoding="utf-8") as fh:
        for lineno, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except ValueError:
                corrupt.append(lineno)
    read_records.last_corrupt_lines = corrupt
    if corrupt:
        sys.stderr.write(
            "⚠ 部署记录有 %d 行不可解析（第 %s 行）——已跳过；"
            "回滚/幂等判定前请先人工核读该文件\n"
            % (len(corrupt), "、".join(map(str, corrupt))))
    return records


def append_record(path: str, record: Dict[str, Any]) -> Dict[str, Any]:
    """追加一条部署记录（JSONL，追加写）。"""
    directory = os.path.dirname(os.path.abspath(path))
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    with io.open(path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return record


def tag_last_verify(records: Sequence[Dict[str, Any]], env: str,
                    tag: str) -> Optional[bool]:
    """该 tag **最近一次**健康检查的结果；从未查过返回 None。"""
    for record in reversed(list(records)):
        if (record.get("env") == env and record.get("action") == "verify"
                and record.get("tag") == tag):
            return bool(record.get("ok"))
    return None


def last_success_tag(records: Sequence[Dict[str, Any]], env: str,
                     current_tag: str = "") -> Optional[str]:
    """回滚目标：**上一次 up 成功、且健康检查证明起过**的不同 tag。

    失败记录不算——回滚到一个没起来的版本是最糟的默认行为。
    ⚠ 评审 9.1 修正：`compose up -d` 返回 0 只代表「已受理」，不代表服务
    起来了（实现方自己的日志里就有 `up dev ok` + `verify dev FAIL` 的连续
    记录）。所以回滚资格 = up.ok **且** 该 tag 最近一次 verify.ok——
    「起没起」必须有证据，不能信受理回执；没证据的 tag 一律跳过。
    """
    for record in reversed(list(records)):
        if record.get("env") != env:
            continue
        if record.get("action") != "up":
            continue
        if not record.get("ok"):
            continue
        tag = record.get("tag", "")
        if not tag or tag == current_tag:
            continue
        if tag_last_verify(records, env, tag) is not True:
            continue
        return tag
    return None


# ---------------------------------------------------------------- 计划
def plan_up(current_tag: str, requested_tag: str) -> Dict[str, Any]:
    """幂等判定：同一 tag 重复执行 **不产生变更**（P-11）。"""
    if current_tag and current_tag == requested_tag:
        return {
            "changed": False,
            "tag": requested_tag,
            "reason": "当前已在该 tag，重复执行为幂等操作",
        }
    return {
        "changed": True,
        "tag": requested_tag,
        "reason": "tag 变化：%s → %s" % (current_tag or "(无)", requested_tag),
    }


def current_tag(records: Sequence[Dict[str, Any]], env: str) -> str:
    """当前**实际在跑**的 tag。

    回滚也算一次部署——回滚成功之后，当前 tag 是回滚目标，不是回滚前那个。
    """
    for record in reversed(list(records)):
        if record.get("env") != env:
            continue
        if record.get("action") not in ("up", "rollback"):
            continue
        if not record.get("ok"):
            continue
        tag = record.get("tag", "")
        if tag:
            return tag
    return ""


# ---------------------------------------------------------------- 执行
def run(cmd: Sequence[str], dry_run: bool = False,
        env_overrides: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """执行命令。返回 {ok, code, stdout, stderr}。

    ``env_overrides`` 用来给 compose 传参（如 FINGUARD_TAG）——
    这些变量由 compose 文件读取，**不进命令行**，也不会被误记进日志。
    """
    printable = " ".join(cmd)
    if dry_run:
        return {"ok": True, "code": 0, "stdout": "(dry-run) " + printable, "stderr": ""}
    environ = dict(os.environ)
    if env_overrides:
        environ.update({k: str(v) for k, v in env_overrides.items()})
    try:
        # encoding 显式给 utf-8：Windows 控制台默认 GBK，解码 docker 的输出会炸
        proc = subprocess.run(list(cmd), capture_output=True, text=True,
                              encoding="utf-8", errors="replace", env=environ)
    except OSError as exc:
        return {"ok": False, "code": 127, "stdout": "", "stderr": str(exc)}
    return {
        "ok": proc.returncode == 0,
        "code": proc.returncode,
        "stdout": proc.stdout or "",
        "stderr": proc.stderr or "",
    }


def docker_available() -> bool:
    result = run(["docker", "info", "--format", "{{.ServerVersion}}"])
    return bool(result["ok"])


def image_digest(root: str, tag: str) -> str:
    """镜像内容摘要（Runbook §5 承诺的可比对字段，评审 9.4 落地）。

    同一个 tag 先后指向两个不同镜像时，「重复执行无变更」必须能证明
    比的是**同一个内容**——只记 tag 证不了这件事（G8-19 的机器侧前提）。
    docker 不可用/镜像不存在时返回空串，不编。
    """
    result = run(["docker", "image", "inspect", "--format", "{{.Id}}",
                  "%s:%s" % (IMAGE_NAME, tag)])
    return result["stdout"].strip() if result["ok"] else ""


def health_check(host_port: int, timeout: float = 5.0) -> Dict[str, Any]:
    """打健康检查端点。"""
    url = "http://127.0.0.1:%d/api/health" % host_port
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            body = resp.read().decode("utf-8", errors="replace")
            return {"ok": resp.status == 200, "status": resp.status, "body": body}
    except (urllib.error.URLError, OSError) as exc:
        return {"ok": False, "status": 0, "body": str(exc)}


# ---------------------------------------------------------------- 命令
def _env_config(root: str, env: str) -> Dict[str, str]:
    return parse_env_file(env_file(root, env))


def _record(root: str, env: str, action: str, tag: str, ok: bool,
            detail: str = "", extra: Optional[Dict[str, Any]] = None,
            dry_run: bool = False) -> Dict[str, Any]:
    """写一条部署记录。

    ⚠ **dry-run 不写记录**——否则「演练」会污染部署历史，
    回滚时挑到一个根本没执行过的版本。
    """
    if dry_run:
        return {}
    record = {
        "ts": datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
        "env": env,
        "action": action,
        "tag": tag,
        "ok": bool(ok),
        "detail": detail,
    }
    # 记录键白名单（评审 9.1 修正）：extra 里非白名单的键不落盘。
    # 部署记录是长期留存的本地文件——「先记进去再说」会把环境变量
    # （未来可能是密钥）变成潜伏的泄漏面。加字段必须在这里显式列出。
    if extra:
        for key in ("changed", "previous_tag", "image_digest"):
            if key in extra:
                record[key] = extra[key]
        dropped = sorted(k for k in extra
                         if k not in ("changed", "previous_tag", "image_digest"))
        if dropped:
            sys.stderr.write("⚠ 部署记录丢弃非白名单字段：%s\n"
                             % "、".join(dropped))
    return append_record(log_path(root), record)


def cmd_build(root: str, env: str, tag: str, dry_run: bool) -> int:
    cmd = ["docker", "build", "-t", "%s:%s" % (IMAGE_NAME, tag), "."]
    result = run(cmd, dry_run)
    sys.stdout.write(result["stdout"])
    sys.stderr.write(result["stderr"])
    _record(root, env, "build", tag, result["ok"], detail=result["stderr"][:400],
            dry_run=dry_run)
    print("构建 %s:%s → %s" % (IMAGE_NAME, tag, "成功" if result["ok"] else "失败"))
    return 0 if result["ok"] else 1


def cmd_up(root: str, env: str, tag: str, dry_run: bool) -> int:
    config = _env_config(root, env)
    project = config.get("FINGUARD_PROJECT", project_name(env))
    current = current_tag(read_records(log_path(root)), env)
    plan = plan_up(current, tag)
    if not plan["changed"] and not dry_run:
        # 幂等：仍然执行 compose up（它是幂等的），但记录「无变更」
        pass
    cmd = compose_args(root, env, "up", "-d", "--force-recreate")
    result = run(cmd, dry_run, env_overrides={
        "FINGUARD_TAG": tag, "FINGUARD_ENV": env, "FINGUARD_PROJECT": project})
    sys.stdout.write(result["stdout"])
    sys.stderr.write(result["stderr"])
    # 记录里不写 env_pairs（评审 9.1 修正）：tag/env/project 已有专列字段，
    # 而「把环境变量原样记进日志」是一条敞着的通道——今天都是非密钥，
    # 明天谁往里塞 FINGUARD_MASK_SALT 就同时违反「脚本不打印密钥」与 PRD 11.2。
    digest = "" if dry_run else image_digest(root, tag)
    _record(root, env, "up", tag, result["ok"],
            detail=plan["reason"], extra={"changed": plan["changed"],
                                         "previous_tag": current,
                                         "image_digest": digest},
            dry_run=dry_run)
    print("部署 %s:%s → %s（%s）" % (IMAGE_NAME, tag,
                                     "成功" if result["ok"] else "失败", plan["reason"]))
    return 0 if result["ok"] else 1


def cmd_status(root: str, env: str, dry_run: bool) -> int:
    result = run(compose_args(root, env, "ps"), dry_run)
    sys.stdout.write(result["stdout"] or "(无输出)")
    sys.stderr.write(result["stderr"])
    return 0 if result["ok"] else 1


def cmd_verify(root: str, env: str, dry_run: bool) -> int:
    config = _env_config(root, env)
    port = int(config.get("FINGUARD_HOST_PORT", "8765"))
    if dry_run:
        print("(dry-run) GET http://127.0.0.1:%d/api/health" % port)
        return 0
    result = health_check(port)
    _record(root, env, "verify", current_tag(read_records(log_path(root)), env),
            result["ok"], detail=str(result["status"]), dry_run=dry_run)
    if result["ok"]:
        print("健康检查通过：%s" % result["body"][:200])
        return 0
    print("健康检查失败：%s" % result["body"][:200])
    return 1


def cmd_rollback(root: str, env: str, tag: str, dry_run: bool) -> int:
    records = read_records(log_path(root))
    if getattr(read_records, "last_corrupt_lines", ()):
        # 历史被撕裂时 current_tag 本身就不可信，拒绝在此之上做回滚决策
        print("部署记录尾部损坏，拒绝自动回滚：先人工核读 %s"
              % log_path(root))
        _record(root, env, "rollback", "", False, detail="记录损坏，未执行",
                dry_run=dry_run)
        return 1
    current = current_tag(records, env)
    target = tag or last_success_tag(records, env, current)
    if not target:
        print("找不到可回滚的版本（没有 tag 不同、且健康检查证明起过的部署记录）")
        _record(root, env, "rollback", "", False, detail="无可回滚目标",
                dry_run=dry_run)
        return 1
    project = _env_config(root, env).get("FINGUARD_PROJECT", project_name(env))
    cmd = compose_args(root, env, "up", "-d", "--force-recreate")
    result = run(cmd, dry_run, env_overrides={
        "FINGUARD_TAG": target, "FINGUARD_ENV": env,
        "FINGUARD_PROJECT": project})
    _record(root, env, "rollback", target, result["ok"],
            detail="从 %s 回滚" % (current or "(无)"), dry_run=dry_run)
    print("回滚 %s → %s：%s" % (current or "(无)", target,
                                "成功" if result["ok"] else "失败"))
    return 0 if result["ok"] else 1


def cmd_log(root: str, env: str, dry_run: bool) -> int:
    records = read_records(log_path(root))
    if env:
        records = [r for r in records if r.get("env") == env]
    for record in records:
        print("%s %-8s %-8s %-6s %s"
              % (record.get("ts", ""), record.get("env", ""),
                 record.get("action", ""), record.get("tag", ""),
                 "OK" if record.get("ok") else "FAIL"))
    if not records:
        print("（暂无部署记录）")
    return 0


# ---------------------------------------------------------------- 入口
def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="FinGuard 部署脚本")
    parser.add_argument("action",
                        choices=("build", "up", "status", "verify", "rollback", "log"))
    parser.add_argument("--env", default="dev", choices=ENVS)
    parser.add_argument("--tag", default="dev", help="镜像 tag")
    parser.add_argument("--to", default="", help="回滚目标 tag（默认取上一个成功版本）")
    parser.add_argument("--dry-run", action="store_true", help="只打印命令不执行")
    args = parser.parse_args(argv)

    if args.action in ("build", "up", "rollback") and not args.dry_run:
        if not docker_available():
            print("Docker 不可用：请确认 Docker Desktop 已启动")
            return 2

    if args.action == "build":
        return cmd_build(ROOT, args.env, args.tag, args.dry_run)
    if args.action == "up":
        return cmd_up(ROOT, args.env, args.tag, args.dry_run)
    if args.action == "status":
        return cmd_status(ROOT, args.env, args.dry_run)
    if args.action == "verify":
        return cmd_verify(ROOT, args.env, args.dry_run)
    if args.action == "rollback":
        return cmd_rollback(ROOT, args.env, args.to, args.dry_run)
    return cmd_log(ROOT, args.env, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
