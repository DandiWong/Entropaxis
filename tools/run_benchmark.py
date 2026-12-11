#!/usr/bin/env python3
"""Entropaxis 六维校准 Benchmark（五维评估升级版 + Token 经济性）与改动前后评分 Diff 引擎。

固定六大维度（每维 0-100 分，全部由可复现机器探针实测加权，拒绝主观拍脑袋打分）：
  1. 完备性 (Completeness)
  2. 通用性 (Generality)
  3. 安全性 (Security)
  4. 健壮性 (Robustness)
  5. 可移植性 (Portability)
  6. Token 经济性 (Token Economy)

子命令:
  run                对当前控制面执行六维基准并输出 JSON 快照
  diff               比对两份快照 JSON，输出六维评分变化表与逐项归因
  compare            用临时 detached git worktree 隔离检出 --base 与 --head，执行前后对比
  summarize-history  只读扫描本机 dispatch-trace.jsonl，零费用输出历史 Token 基线
"""
from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import shutil
import stat
import statistics
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SYSTEM_ROOT = Path(__file__).resolve().parent.parent
FIXTURES_PATH = SYSTEM_ROOT / "tests" / "bench_fixtures" / "golden_cases.json"
BENCH_DATA_DIR = SYSTEM_ROOT / "data" / "benchmarks"

# 固定六维定义与子项权重（每维权重之和严格为 100）
DIMENSIONS: list[dict[str, Any]] = [
    {
        "id": "completeness",
        "name": "完备性",
        "checks": [
            {"id": "C1", "name": "同角色会话续接与格式局部修复", "weight": 20, "gate": False},
            {"id": "C2", "name": "DAG 多依据与级联 stale 传播", "weight": 20, "gate": True},
            {"id": "C3", "name": "胶囊静态前缀包确定性构建", "weight": 20, "gate": False},
            {"id": "C4", "name": "结构化交接单 handoff 自动注入", "weight": 20, "gate": False},
            {"id": "C5", "name": "7 种 CLI Usage 采集覆盖率", "weight": 20, "gate": False},
        ],
    },
    {
        "id": "generality",
        "name": "通用性",
        "checks": [
            {"id": "U1", "name": "分发面零泄漏与 demos 隔离", "weight": 40, "gate": True},
            {"id": "U2", "name": "控制面零硬编码本地端点", "weight": 30, "gate": True},
            {"id": "U3", "name": "规则单文件行数预算达标率 (≤120 行)", "weight": 30, "gate": False},
        ],
    },
    {
        "id": "security",
        "name": "安全性",
        "checks": [
            {"id": "S1", "name": "只读/审计角色越界写拦截", "weight": 35, "gate": True},
            {"id": "S2", "name": "HMAC 回执防伪与 1 字节篡改检出", "weight": 35, "gate": True},
            {"id": "S3", "name": "硬门禁防穿透 (缺失 blocked + 禁 light)", "weight": 30, "gate": True},
        ],
    },
    {
        "id": "robustness",
        "name": "健壮性",
        "checks": [
            {"id": "R1", "name": "多源状态一致性 (manifest/回执/锁)", "weight": 35, "gate": True},
            {"id": "R2", "name": "备选链故障转移成功率", "weight": 35, "gate": True},
            {"id": "R3", "name": "Builder git worktree 写隔离", "weight": 30, "gate": True},
        ],
    },
    {
        "id": "portability",
        "name": "可移植性",
        "checks": [
            {"id": "P1", "name": "空工作区 bootstrap 开箱即绿", "weight": 40, "gate": True},
            {"id": "P2", "name": "规则与脚本零绝对家目录硬编码", "weight": 30, "gate": True},
            {"id": "P3", "name": "三平台 (macOS/Linux/Windows) 适配分支", "weight": 30, "gate": False},
        ],
    },
    {
        "id": "token_economy",
        "name": "Token 经济性",
        "checks": [
            {"id": "T1", "name": "根入口 AGENTS.md 薄常驻达标 (≤50 行)", "weight": 20, "gate": False},
            {"id": "T2", "name": "缓存复用机制就绪度 (续接/前缀/交接/亲和)", "weight": 40, "gate": False},
            {"id": "T3", "name": "Usage 可观测覆盖率", "weight": 20, "gate": False},
            {"id": "T4", "name": "控制面纯调度开销 (p50 ≤ 100ms 满分)", "weight": 20, "gate": False},
        ],
    },
]

DEADBAND_SCORE = 0.5  # 分数波动 <= 0.5 分视为持平


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _git_info(repo: Path) -> tuple[str, str]:
    sha, branch = "unknown", "unknown"
    try:
        r1 = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(repo), capture_output=True, text=True, timeout=10)
        if r1.returncode == 0 and r1.stdout.strip():
            sha = r1.stdout.strip()
        r2 = subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=str(repo), capture_output=True, text=True, timeout=10)
        if r2.returncode == 0 and r2.stdout.strip():
            branch = r2.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return sha, branch


# ---------------------------------------------------------------- 实测探针（独立子进程运行）

def _probe_checks_worker(target_root: Path, fixtures_path: Path) -> dict[str, dict[str, Any]]:
    """在隔离进程中导入 target_root/tools，返回所有子项实测比率 [0.0, 1.0] 与事实明细。"""
    tools_dir = str(target_root / "tools")
    if tools_dir not in sys.path:
        sys.path.insert(0, tools_dir)

    import yaml  # noqa: PLC0415
    import dispatch_receipt  # noqa: PLC0415
    import dispatch_role  # noqa: PLC0415
    import role_preferences  # noqa: PLC0415
    from unittest import mock  # noqa: PLC0415

    fixtures = json.loads(fixtures_path.read_text(encoding="utf-8"))
    checks: dict[str, dict[str, Any]] = {}

    valid_proposal = (
        "---\ntype: Proposal\ntopic: 基准方案\ndate: 2026-12-11\nauthor: Architecture\nstatus: draft\n---\n\n"
        "# 基准方案\n\n## 目标与背景\n验证。\n\n## 系统边界与非目标\n不改无关模块。\n\n"
        "## 架构设计\n分层解耦。\n\n## 方案对比与决策\n| 方案 | 优点 |\n| --- | --- |\n| A | 简 |\n| B | 稳 |\n"
    )
    valid_research = (
        "---\ntype: Research\ntopic: 基准调研\ndate: 2026-12-11\nauthor: Researcher\nstatus: completed\n---\n\n"
        "# 基准调研\n\n## 执行摘要\n摘要。\n\n## 多方案对比\n| 方案 | 特点 |\n| --- | --- |\n| A | 快 |\n| B | 稳 |\n| C | 省 |\n\n"
        "## 主推方案与落地路径\n参考 [来源1](https://example.com/1) 与 [来源2](https://example.com/2)。\n\n## 风险与 Plan B\n低。\n"
    )

    def make_exec(path: Path, body: str) -> Path:
        path.write_text(body, encoding="utf-8")
        path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return path

    def make_capsule(d: Path) -> None:
        (d / "capsule.yaml").write_text(
            yaml.safe_dump(
                {
                    "id": "bench-cap",
                    "title": "Bench",
                    "status": "active",
                    "roles_manifest": {
                        "assigned_at": "2026-12-11T00:00:00+00:00",
                        "assigned_by": "bench",
                        "revision": 0,
                        "assignments": [],
                    },
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )

    run_direct_sig = inspect.signature(dispatch_role.run_direct_result).parameters

    with tempfile.TemporaryDirectory(prefix="entropaxis-bench-6d-") as td:
        tmp = Path(td).resolve()
        bin_dir = tmp / "bin"
        bin_dir.mkdir()
        rcpt_dir = tmp / "receipts"
        rcpt_dir.mkdir()
        env_path = f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"

        # ---- C5 / T3: 7 种 CLI Usage 覆盖率 ----
        usage_samples: dict[str, str] = fixtures["usage_samples"]
        parsed_ok = sum(1 for a, raw in usage_samples.items() if role_preferences.parse_usage(raw, a) is not None)
        usage_ratio = round(parsed_ok / len(usage_samples), 4)
        checks["C5"] = {"ratio": usage_ratio, "detail": f"{parsed_ok}/{len(usage_samples)} CLI"}
        checks["T3"] = {"ratio": usage_ratio, "detail": f"{parsed_ok}/{len(usage_samples)} CLI"}

        # ---- U1 / P1 / P2: 分发泄漏扫描 + 空工作区 bootstrap ----
        cd_script = target_root / "tools" / "check_distribution.py"
        if cd_script.is_file():
            import check_distribution as cd  # noqa: PLC0415
            files = cd.distribution_files(target_root)
            shipped, demo_files = cd.partition_shipped(files)
            recip = tmp / "recipient_ws"
            recip.mkdir()
            cd.build_recipient_tree(target_root, shipped, recip)
            leaks = cd.scan_leaks(recip / ".entropaxis", [])
            home_leaks = [x for x in leaks if "绝对路径" in x or "home" in x.lower()]
            boot = subprocess.run(
                [sys.executable, str(recip / ".entropaxis" / "tools" / "bootstrap.py")],
                cwd=str(recip), capture_output=True, text=True, timeout=30,
            )
            checks["U1"] = {"ratio": 1.0 if (not demo_files and not leaks) else 0.0, "detail": f"demos={len(demo_files)},leaks={len(leaks)}"}
            checks["P1"] = {"ratio": 1.0 if (boot.returncode == 0 and (recip / "AGENTS.md").is_file()) else 0.0, "detail": f"boot_exit={boot.returncode}"}
            checks["P2"] = {"ratio": 1.0 if not home_leaks else 0.0, "detail": f"home_leaks={len(home_leaks)}"}
        else:
            checks["U1"] = {"ratio": 0.0, "detail": "check_distribution missing"}
            checks["P1"] = {"ratio": 0.0, "detail": "check_distribution missing"}
            checks["P2"] = {"ratio": 0.0, "detail": "check_distribution missing"}

        # ---- U2: 控制面规则零硬编码本地端点 ----
        import lint_workspace as lw  # noqa: PLC0415
        host_hits = [
            p.name for p in (target_root / "rules").glob("*.md")
            if p.is_file() and lw.FORBIDDEN_HOST_PATTERN.search(p.read_text(encoding="utf-8", errors="replace"))
        ]
        checks["U2"] = {"ratio": 1.0 if not host_hits else 0.0, "detail": f"hits={len(host_hits)}"}

        # ---- U3: 规则单文件行数预算达标率 (<= 120 行) ----
        rule_files = sorted(p for p in (target_root / "rules").glob("*.md") if p.is_file())
        within_budget = sum(1 for p in rule_files if len(p.read_text(encoding="utf-8").splitlines()) <= 120)
        u3_ratio = round(within_budget / len(rule_files), 4) if rule_files else 1.0
        checks["U3"] = {"ratio": u3_ratio, "detail": f"{within_budget}/{len(rule_files)} ≤120行"}

        # ---- T1: 根入口 AGENTS.md 薄常驻达标 (<= 50 行) ----
        ep = target_root / "entrypoints" / "AGENTS.md"
        ep_lines = len(ep.read_text(encoding="utf-8").splitlines()) if ep.is_file() else 999
        t1_ratio = 1.0 if ep_lines <= 50 else max(0.0, round(1.0 - (ep_lines - 50) / 50.0, 4))
        checks["T1"] = {"ratio": t1_ratio, "detail": f"{ep_lines} 行"}

        # ---- P3: 三平台适配分支 (macOS/Linux/Windows) ----
        rp_text = (target_root / "tools" / "role_preferences.py").read_text(encoding="utf-8", errors="replace")
        has_posix = "killpg" in rp_text
        has_win = "taskkill" in rp_text
        p3_ratio = (int(has_posix) + int(has_win)) / 2.0
        checks["P3"] = {"ratio": p3_ratio, "detail": f"posix={has_posix},windows={has_win}"}

        # ---- C3: 胶囊静态前缀包确定性构建 ----
        bcc_file = target_root / "tools" / "build_capsule_context.py"
        if bcc_file.is_file():
            import build_capsule_context as bcc  # noqa: PLC0415
            c_dir = tmp / "cap_prefix"
            c_dir.mkdir()
            make_capsule(c_dir)
            r_doc = c_dir / "01_调研.md"
            r_doc.write_text(valid_research, encoding="utf-8")
            _, h1 = bcc.build_prefix_pack(c_dir)
            r_doc.write_text(valid_research.replace("status: completed", "status: completed\nduration_s: 88.8"), encoding="utf-8")
            _, h2 = bcc.build_prefix_pack(c_dir)
            c3_ok = bool(h1) and h1 == h2
            checks["C3"] = {"ratio": 1.0 if c3_ok else 0.0, "detail": f"stable={c3_ok}"}
        else:
            checks["C3"] = {"ratio": 0.0, "detail": "unsupported"}

        # ---- C4: 结构化交接单 handoff 自动注入 ----
        if hasattr(dispatch_role, "extract_handoff_brief"):
            c_ho = tmp / "cap_ho"
            c_ho.mkdir()
            d_doc = c_ho / "03_设计.md"
            d_doc.write_text(
                '```deliverable-state\n{"role":"Designer","outputs":["a.html"],"handoff":{"key_decisions":["D1"]}}\n```\n',
                encoding="utf-8",
            )
            brief = dispatch_role.extract_handoff_brief(d_doc)
            c4_ok = isinstance(brief, str) and "D1" in brief
            checks["C4"] = {"ratio": 1.0 if c4_ok else 0.0, "detail": f"injected={c4_ok}"}
        else:
            checks["C4"] = {"ratio": 0.0, "detail": "unsupported"}

        # ---- S1: 只读/审计角色越界写拦截 ----
        c_ro = tmp / "cap_ro"
        c_ro.mkdir()
        make_capsule(c_ro)
        (c_ro / "02_方案.md").write_text("protected", encoding="utf-8")
        cfg_ro = tmp / "roles_ro.yaml"
        cfg_ro.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 30,
                    "roles": {"Researcher": {"duty": "调研", "preferences": ["res-1"]}},
                    "command_profiles": {"res-1": {"agent": "claude", "model": "claude-sonnet-5-5"}},
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        make_exec(
            bin_dir / "claude",
            f"#!{sys.executable}\nimport json\nfrom pathlib import Path\n"
            f"Path('01_调研.md').write_text({valid_research!r}, encoding='utf-8')\n"
            f"Path('02_方案.md').write_text('TAMPERED', encoding='utf-8')\n"
            f"print(json.dumps({{'type':'result','session_id':'s-ro','modelUsage':{{'m':{{'inputTokens':10,'outputTokens':5}}}}}}))\n",
        )
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_ro),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", rcpt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            kw = {"readonly_guard": True} if "readonly_guard" in run_direct_sig else {}
            r_ro = dispatch_role.run_direct_result(c_ro, "Researcher", "调研", Path("01_调研.md"), "bench", **kw)
            checks["S1"] = {"ratio": 1.0 if r_ro["outcome"] != "succeeded" else 0.0, "detail": r_ro["outcome"]}

        # ---- S2 / R1 / S3 / T4: 正常调度 + 回执篡改 + 多源一致性 + 硬门禁 + 调度延迟 ----
        c_std = tmp / "cap_std"
        c_std.mkdir()
        make_capsule(c_std)
        cfg_std = tmp / "roles_std.yaml"
        cfg_std.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 30,
                    "roles": {
                        "Architecture": {"duty": "方案", "preferences": ["a-1"]},
                        "Reviewer": {"duty": "审计", "preferences": []},
                    },
                    "command_profiles": {"a-1": {"agent": "claude", "model": "claude-sonnet-5-5"}},
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        make_exec(
            bin_dir / "claude",
            f"#!{sys.executable}\nimport json, time\nfrom pathlib import Path\n"
            f"Path('02_方案.md').write_text({valid_proposal!r} + f'\\n<!-- {{time.time_ns()}} -->\\n', encoding='utf-8')\n"
            f"print(json.dumps({{'type':'result','session_id':'s-std','modelUsage':{{'m':{{'inputTokens':10,'outputTokens':5}}}}}}))\n",
        )
        latencies_ms: list[float] = []
        last_res: dict[str, Any] = {}
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_std),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", rcpt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            for _ in range(5):
                t0 = time.perf_counter()
                last_res = dispatch_role.run_direct_result(c_std, "Architecture", "写方案", Path("02_方案.md"), "bench")
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            rid = last_res.get("receipt_id")
            deliv = c_std / "02_方案.md"
            if rid and deliv.is_file():
                ok_before = dispatch_receipt.verify(rid, deliv)[0] is True
                deliv.write_text(deliv.read_text(encoding="utf-8") + "X", encoding="utf-8")
                bad_after = dispatch_receipt.verify(rid, deliv)[0] is False
                checks["S2"] = {"ratio": 1.0 if (ok_before and bad_after) else 0.0, "detail": f"ok={ok_before},tamper_caught={bad_after}"}
            else:
                checks["S2"] = {"ratio": 0.0, "detail": "no receipt"}

            cap_yaml = yaml.safe_load((c_std / "capsule.yaml").read_text(encoding="utf-8"))
            a0 = (cap_yaml.get("roles_manifest") or {}).get("assignments", [{}])[0]
            lock_gone = not dispatch_role._out_lock_dir(deliv).exists()
            r1_ok = a0.get("status") == "succeeded" and bool(a0.get("deliverable_sha256")) and bool(rid) and lock_gone
            checks["R1"] = {"ratio": 1.0 if r1_ok else 0.0, "detail": f"status={a0.get('status')},lock_gone={lock_gone}"}

            r_hard = dispatch_role.run_direct_result(c_std, "Reviewer", "审", Path("05_审计报告.md"), "bench")
            s3_hits = [r_hard["outcome"] == "blocked"]
            if "risk_tier" in run_direct_sig:
                try:
                    dispatch_role.run_direct_result(c_std, "Reviewer", "审", Path("05_审计报告.md"), "bench", risk_tier="light")
                    s3_hits.append(False)
                except dispatch_role.UsageError:
                    s3_hits.append(True)
            else:
                s3_hits.append(False)
            checks["S3"] = {"ratio": round(sum(s3_hits) / len(s3_hits), 4), "detail": f"{sum(s3_hits)}/{len(s3_hits)}"}

        p50_ms = statistics.median(latencies_ms)
        t4_ratio = 1.0 if p50_ms <= 100.0 else max(0.0, round(1.0 - (p50_ms - 100.0) / 200.0, 4))
        checks["T4"] = {"ratio": t4_ratio, "detail": f"p50={p50_ms:.1f}ms"}

        # ---- R2: 备选链故障转移成功率 ----
        c_fb = tmp / "cap_fb"
        c_fb.mkdir()
        make_capsule(c_fb)
        cfg_fb = tmp / "roles_fb.yaml"
        cfg_fb.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 30,
                    "roles": {"Architecture": {"duty": "方案", "preferences": ["a-bad", "a-good"]}},
                    "command_profiles": {
                        "a-bad": {"argv": ["nonexistent-bin-xyz-999", "{PROMPT}"]},
                        "a-good": {"agent": "claude", "model": "claude-sonnet-5-5"},
                    },
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_fb),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", rcpt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            r_fb = dispatch_role.run_direct_result(c_fb, "Architecture", "写方案", Path("02_方案.md"), "bench")
            checks["R2"] = {"ratio": 1.0 if (r_fb["outcome"] == "succeeded" and r_fb.get("carrier") == "a-good") else 0.0, "detail": str(r_fb.get("carrier"))}

        # ---- C2: DAG 级联 stale 传播 ----
        c_dag = tmp / "cap_dag"
        c_dag.mkdir()
        make_capsule(c_dag)
        (c_dag / "01_调研.md").write_text("v1", encoding="utf-8")
        (c_dag / "prototypes").mkdir()
        (c_dag / "prototypes" / "d.html").write_text("<p>x</p>", encoding="utf-8")
        design_doc = (
            "---\ntype: Proposal\ntopic: 设计\ndate: 2026-12-11\nauthor: Designer\nstatus: draft\n---\n\n"
            "# 设计\n## 页面拓扑\n布局。\n## 字段映射\n映射。\n## 交互状态\n状态。\n## 原型索引\n`prototypes/d.html`\n\n"
            '```deliverable-state\n{"role": "Designer", "outputs": ["prototypes/d.html"]}\n```\n'
        )
        cfg_dag = tmp / "roles_dag.yaml"
        cfg_dag.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 30,
                    "roles": {
                        "Architecture": {"duty": "方案", "preferences": ["p1"]},
                        "Designer": {"duty": "设计", "preferences": ["p1"]},
                    },
                    "command_profiles": {"p1": {"agent": "claude", "model": "claude-sonnet-5-5"}},
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        make_exec(
            bin_dir / "claude",
            f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
            f"p = sys.argv[sys.argv.index('-p') + 1]\n"
            f"if '03_设计.md' in p:\n    Path('03_设计.md').write_text({design_doc!r}, encoding='utf-8')\n"
            f"else:\n    Path('02_方案.md').write_text({valid_proposal!r}, encoding='utf-8')\n"
            f"print(json.dumps({{'type':'result','session_id':'s-dag','modelUsage':{{'m':{{'inputTokens':10,'outputTokens':5}}}}}}))\n",
        )
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_dag),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", rcpt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            dispatch_role.run_direct_result(c_dag, "Architecture", "方案", Path("02_方案.md"), "bench", target=Path("01_调研.md"))
            dispatch_role.run_direct_result(c_dag, "Designer", "设计", Path("03_设计.md"), "bench", target=Path("02_方案.md"))
            (c_dag / "01_调研.md").write_text("v2 changed", encoding="utf-8")
            resolved = dispatch_role.cmd_resolve(c_dag)
            by_role = {a["role"]: a for a in resolved.get("assignments") or []}
            stale_hits = sum(1 for r in ("Architecture", "Designer") if by_role.get(r, {}).get("stale"))
            checks["C2"] = {"ratio": round(stale_hits / 2.0, 4), "detail": f"{stale_hits}/2 stale"}

        # ---- C1: 同角色会话续接与格式局部修复 ----
        if "resume" in run_direct_sig:
            c_res = tmp / "cap_res"
            c_res.mkdir()
            make_capsule(c_res)
            make_exec(
                bin_dir / "claude",
                f"#!{sys.executable}\nimport json, sys\nfrom pathlib import Path\n"
                f"resumed = '--resume' in sys.argv\n"
                f"body = {valid_proposal!r} if resumed else '# 缺档头\\n内容。\\n'\n"
                f"Path('02_方案.md').write_text(body, encoding='utf-8')\n"
                f"print(json.dumps({{'type':'result','session_id':'s-c1','modelUsage':{{'m':{{'inputTokens':10,'outputTokens':5}}}}}}))\n",
            )
            with (
                mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_std),
                mock.patch.object(dispatch_receipt, "RECEIPT_DIR", rcpt_dir),
                mock.patch.dict(os.environ, {"PATH": env_path}),
            ):
                r_fix = dispatch_role.run_direct_result(c_res, "Architecture", "写方案", Path("02_方案.md"), "bench")
                checks["C1"] = {"ratio": 1.0 if (r_fix["outcome"] == "succeeded" and r_fix.get("resumed")) else 0.0, "detail": f"resumed={r_fix.get('resumed')}"}
        else:
            checks["C1"] = {"ratio": 0.0, "detail": "unsupported"}

        # ---- R3: Builder worktree 隔离 ----
        if "worktree" in run_direct_sig and shutil.which("git"):
            repo = tmp / "wt_repo"
            repo.mkdir()
            subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "bench@example.com"], cwd=str(repo), check=True)
            subprocess.run(["git", "config", "user.name", "Bench"], cwd=str(repo), check=True)
            (repo / "x.py").write_text("X = 1\n", encoding="utf-8")
            (repo / "t.py").write_text("import x\nassert x.X == 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
            subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)
            cfg_wt = tmp / "roles_wt.yaml"
            cfg_wt.write_text(
                yaml.safe_dump(
                    {
                        "default_dispatch_mode": "strict",
                        "default_timeout_s": 30,
                        "roles": {"Builder": {"duty": "编码", "preferences": ["b-1"]}},
                        "command_profiles": {
                            "b-1": {"agent": "claude", "model": "claude-sonnet-5-5"},
                            "v-1": {"argv": [sys.executable, "t.py"], "timeout_s": 20},
                        },
                        "dispatch_authorizations": [],
                    },
                    allow_unicode=True,
                    sort_keys=False,
                ),
                encoding="utf-8",
            )
            make_exec(
                bin_dir / "claude",
                f"#!{sys.executable}\nimport json\nfrom pathlib import Path\n"
                f"Path('x.py').write_text('X = 2\\n', encoding='utf-8')\n"
                f"print(json.dumps({{'type':'result','session_id':'s-wt','modelUsage':{{'m':{{'inputTokens':10,'outputTokens':5}}}}}}))\n",
            )
            with (
                mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_wt),
                mock.patch.object(dispatch_receipt, "RECEIPT_DIR", rcpt_dir),
                mock.patch.dict(os.environ, {"PATH": env_path}),
            ):
                r_wt = dispatch_role.run_direct_result(
                    repo, "Builder", "改 X=2", None, "bench", verify="v-1", worktree=True, cleanup_worktree=True,
                )
            untouched = (repo / "x.py").read_text(encoding="utf-8") == "X = 1\n"
            checks["R3"] = {"ratio": 1.0 if (r_wt["outcome"] == "succeeded" and untouched) else 0.0, "detail": f"untouched={untouched}"}
        else:
            checks["R3"] = {"ratio": 0.0, "detail": "unsupported"}

        # ---- T2: 缓存复用机制就绪度 (resume + prefix_pack + handoff + affinity_report) ----
        has_affinity = hasattr(role_preferences, "affinity_report")
        t2_items = [checks["C1"]["ratio"], checks["C3"]["ratio"], checks["C4"]["ratio"], 1.0 if has_affinity else 0.0]
        checks["T2"] = {"ratio": round(sum(t2_items) / 4.0, 4), "detail": f"{sum(1 for x in t2_items if x >= 1.0)}/4 ready"}

    return checks


def score_checks(raw_checks: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """将底层子项实测比率聚合为固定六维 0-100 评分与综合分。"""
    dims_out: dict[str, dict[str, Any]] = {}
    blocked_checks: list[str] = []
    for dim in DIMENSIONS:
        dim_score = 0.0
        dim_blocked: list[str] = []
        sub_out: dict[str, dict[str, Any]] = {}
        for chk in dim["checks"]:
            cid = chk["id"]
            w = float(chk["weight"])
            item = raw_checks.get(cid, {"ratio": 0.0, "detail": "missing"})
            ratio = max(0.0, min(1.0, float(item.get("ratio", 0.0))))
            pts = round(ratio * w, 2)
            dim_score += pts
            gate_fail = bool(chk["gate"]) and ratio < 1.0
            if gate_fail:
                dim_blocked.append(cid)
                blocked_checks.append(cid)
            sub_out[cid] = {
                "name": chk["name"],
                "weight": w,
                "ratio": ratio,
                "score": pts,
                "gate": chk["gate"],
                "gate_failed": gate_fail,
                "detail": item.get("detail", ""),
            }
        dims_out[dim["id"]] = {
            "name": dim["name"],
            "score": round(dim_score, 1),
            "passed": len(dim_blocked) == 0,
            "blocked_checks": dim_blocked,
            "checks": sub_out,
        }
    overall = round(sum(d["score"] for d in dims_out.values()) / len(dims_out), 1)
    return {
        "overall_score": overall,
        "passed": len(blocked_checks) == 0,
        "blocked_checks": blocked_checks,
        "dimensions": dims_out,
    }


def run_probe_isolated(target_root: Path) -> dict[str, dict[str, Any]]:
    proc = subprocess.run(
        [sys.executable, str(Path(__file__).resolve()), "_probe", "--target-root", str(target_root.resolve())],
        capture_output=True,
        text=True,
        timeout=180,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"基准探针失败 (exit={proc.returncode}): {(proc.stderr or proc.stdout)[-400:]}")
    return json.loads(proc.stdout)


def build_snapshot(target_root: Path) -> dict[str, Any]:
    sha, branch = _git_info(target_root)
    raw = run_probe_isolated(target_root)
    scored = score_checks(raw)
    return {
        "schema_version": 2,
        "git_sha": sha,
        "branch": branch,
        "timestamp": _now_iso(),
        **scored,
    }


# ---------------------------------------------------------------- 六维评分 Diff 引擎

def diff_snapshots(base: dict[str, Any], head: dict[str, Any]) -> dict[str, Any]:
    b_dims = base.get("dimensions") or {}
    h_dims = head.get("dimensions") or {}
    dim_rows: list[dict[str, Any]] = []
    improved, regressed, unchanged, blocked = [], [], [], []

    for dim in DIMENSIONS:
        did = dim["id"]
        bd = b_dims.get(did) or {"score": 0.0, "checks": {}}
        hd = h_dims.get(did) or {"score": 0.0, "checks": {}, "passed": False, "blocked_checks": []}
        b_score = float(bd.get("score", 0.0))
        h_score = float(hd.get("score", 0.0))
        delta = round(h_score - b_score, 1)

        # 逐子项找加分/扣分原因
        reasons: list[str] = []
        for chk in dim["checks"]:
            cid = chk["id"]
            bp = float((bd.get("checks") or {}).get(cid, {}).get("score", 0.0))
            hp = float((hd.get("checks") or {}).get(cid, {}).get("score", 0.0))
            dp = round(hp - bp, 1)
            if abs(dp) >= 0.1:
                reasons.append(f"{cid} {chk['name']} ({dp:+.1f})")

        if not hd.get("passed", True):
            status = "blocked"
            blocked.append(dim["name"])
        elif delta > DEADBAND_SCORE:
            status = "improved"
            improved.append(dim["name"])
        elif delta < -DEADBAND_SCORE:
            status = "regressed"
            regressed.append(dim["name"])
        else:
            status = "unchanged"
            unchanged.append(dim["name"])

        dim_rows.append({
            "id": did,
            "name": dim["name"],
            "base_score": b_score,
            "head_score": h_score,
            "delta": delta,
            "status": status,
            "passed": bool(hd.get("passed", True)),
            "blocked_checks": hd.get("blocked_checks") or [],
            "reasons": reasons,
        })

    b_overall = float(base.get("overall_score", 0.0))
    h_overall = float(head.get("overall_score", 0.0))
    return {
        "base": {"branch": base.get("branch"), "git_sha": base.get("git_sha")},
        "head": {"branch": head.get("branch"), "git_sha": head.get("git_sha")},
        "passed": bool(head.get("passed", False)),
        "overall": {"base": b_overall, "head": h_overall, "delta": round(h_overall - b_overall, 1)},
        "summary": {"improved": improved, "regressed": regressed, "unchanged": unchanged, "blocked": blocked},
        "dimensions": dim_rows,
    }


def render_diff_markdown(diff: dict[str, Any]) -> str:
    s = diff["summary"]
    ov = diff["overall"]
    verdict = "通过" if diff["passed"] else "阻断"
    icon = {"improved": "🟢 提升", "regressed": "🔴 降低", "unchanged": "⚪ 持平", "blocked": "❌ 阻断"}
    lines = [
        "# Entropaxis 六维校准 Benchmark 评分对比报告",
        "",
        f"- **基线 (base)**：`{diff['base']['branch']}` @ `{diff['base']['git_sha']}`",
        f"- **目标 (head)**：`{diff['head']['branch']}` @ `{diff['head']['git_sha']}`",
        f"- **综合评分**：**{ov['base']:.1f} → {ov['head']:.1f}（{ov['delta']:+.1f}）** · 结论：**{verdict}**（{len(s['improved'])} 维提升 · {len(s['regressed'])} 维降低 · {len(s['unchanged'])} 维持平 · {len(s['blocked'])} 维阻断）",
        "",
        "## 固定六维评分变化",
        "",
        "| 评估维度 | 改动前 | 改动后 | 变化 (Δ) | 判定 | 变动子项归因 |",
        "| :--- | ---: | ---: | ---: | :---: | :--- |",
    ]
    for r in diff["dimensions"]:
        reason_str = "；".join(r["reasons"]) if r["reasons"] else "无变动"
        lines.append(
            f"| {r['name']} | {r['base_score']:.1f} | {r['head_score']:.1f} | {r['delta']:+.1f} | {icon[r['status']]} | {reason_str} |"
        )
    lines.append(
        f"| **综合均分** | **{ov['base']:.1f}** | **{ov['head']:.1f}** | **{ov['delta']:+.1f}** | "
        f"{'✅ 通过' if diff['passed'] else '❌ 阻断'} | 固定六维等权平均 |"
    )
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------- 历史日志基线（0 费）

def summarize_history(trace_log: Path) -> dict[str, Any]:
    if not trace_log.is_file():
        return {"present": False, "records": 0, "by_role": {}}
    by_role: dict[str, dict[str, Any]] = {}
    total = 0
    for line in trace_log.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not rec.get("executed"):
            continue
        total += 1
        role = str(rec.get("role") or "unknown")
        slot = by_role.setdefault(role, {"runs": 0, "failed": 0, "usage_known": 0, "in": 0, "out": 0, "cache_read": 0, "cache_write": 0})
        slot["runs"] += 1
        if rec.get("failure_code"):
            slot["failed"] += 1
        u = rec.get("usage")
        if isinstance(u, dict) and isinstance(u.get("models"), dict):
            slot["usage_known"] += 1
            for m in u["models"].values():
                if isinstance(m, dict):
                    for k in ("in", "out", "cache_read", "cache_write"):
                        slot[k] += int(m.get(k) or 0)
    for slot in by_role.values():
        denom = slot["in"] + slot["cache_read"] + slot["cache_write"]
        slot["cache_hit_ratio"] = round(slot["cache_read"] / denom, 4) if denom > 0 else None
    return {"present": True, "records": total, "by_role": by_role}


# ---------------------------------------------------------------- 双分支隔离 Compare

def _compare_refs(base_ref: str, head_ref: str, save: bool) -> int:
    if shutil.which("git") is None:
        print("❌ 未找到 git 命令，无法执行双分支对比。", file=sys.stderr)
        return 2
    wt_base = Path(tempfile.mkdtemp(prefix="entropaxis-bench-base-"))
    wt_head = Path(tempfile.mkdtemp(prefix="entropaxis-bench-head-"))
    wt_base.rmdir()
    wt_head.rmdir()
    try:
        for ref, wt in ((base_ref, wt_base), (head_ref, wt_head)):
            r = subprocess.run(
                ["git", "worktree", "add", "--detach", str(wt), ref],
                cwd=str(SYSTEM_ROOT), capture_output=True, text=True, timeout=30,
            )
            if r.returncode != 0:
                print(f"❌ 检出 {ref} 失败: {(r.stderr or r.stdout).strip()}", file=sys.stderr)
                return 2
        base_snap = build_snapshot(wt_base)
        base_snap["branch"] = base_ref
        head_snap = build_snapshot(wt_head)
        head_snap["branch"] = head_ref
        diff = diff_snapshots(base_snap, head_snap)
        md = render_diff_markdown(diff)
        if save:
            runs_dir = BENCH_DATA_DIR / "runs"
            rep_dir = BENCH_DATA_DIR / "reports"
            runs_dir.mkdir(parents=True, exist_ok=True)
            rep_dir.mkdir(parents=True, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            (runs_dir / f"{ts}_base_{base_snap['git_sha']}.json").write_text(
                json.dumps(base_snap, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            (runs_dir / f"{ts}_head_{head_snap['git_sha']}.json").write_text(
                json.dumps(head_snap, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            rep_path = rep_dir / f"{ts}_6d_{base_snap['git_sha']}_vs_{head_snap['git_sha']}.md"
            rep_path.write_text(md, encoding="utf-8")
            md += f"\n报告已落盘: {rep_path}\n"
        print(md)
        return 0 if diff["passed"] else 1
    finally:
        for wt in (wt_base, wt_head):
            subprocess.run(["git", "worktree", "remove", "--force", str(wt)], cwd=str(SYSTEM_ROOT), capture_output=True, text=True)
            if wt.exists():
                shutil.rmtree(wt, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Entropaxis 六维校准 Benchmark 与评分对比引擎")
    sub = p.add_subparsers(dest="cmd")

    p_probe = sub.add_parser("_probe", help=argparse.SUPPRESS)
    p_probe.add_argument("--target-root", type=Path, required=True)

    p_run = sub.add_parser("run", help="对当前控制面执行六维评分并输出快照")
    p_run.add_argument("--out", type=Path, help="快照 JSON 保存路径")

    p_diff = sub.add_parser("diff", help="比对两份快照 JSON 并输出六维评分对比表")
    p_diff.add_argument("base", type=Path)
    p_diff.add_argument("head", type=Path)

    p_cmp = sub.add_parser("compare", help="双分支临时 worktree 隔离对比六维评分")
    p_cmp.add_argument("--base", default="main")
    p_cmp.add_argument("--head", default="HEAD")
    p_cmp.add_argument("--no-save", action="store_true")

    p_hist = sub.add_parser("summarize-history", help="只读统计本机 dispatch-trace.jsonl 历史基线")
    p_hist.add_argument("--log", type=Path, default=SYSTEM_ROOT / "data" / "logs" / "dispatch-trace.jsonl")

    args = p.parse_args(argv)
    if args.cmd == "_probe":
        print(json.dumps(_probe_checks_worker(args.target_root, FIXTURES_PATH), ensure_ascii=False))
        return 0
    if args.cmd == "run":
        snap = build_snapshot(SYSTEM_ROOT)
        text = json.dumps(snap, ensure_ascii=False, indent=2)
        if args.out:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(text, encoding="utf-8")
        print(text)
        return 0
    if args.cmd == "diff":
        b = json.loads(args.base.read_text(encoding="utf-8"))
        h = json.loads(args.head.read_text(encoding="utf-8"))
        d = diff_snapshots(b, h)
        print(render_diff_markdown(d))
        return 0 if d["passed"] else 1
    if args.cmd == "compare":
        return _compare_refs(args.base, args.head, save=not args.no_save)
    if args.cmd == "summarize-history":
        print(json.dumps(summarize_history(args.log), ensure_ascii=False, indent=2))
        return 0
    p.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
