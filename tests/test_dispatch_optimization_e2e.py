#!/usr/bin/env python3
"""E2E tests for Entropaxis role dispatch optimization (P0 - P3)."""
from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import yaml

SYSTEM_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SYSTEM_ROOT / "tools"))

import dispatch_receipt  # noqa: E402
import dispatch_role  # noqa: E402
import role_preferences  # noqa: E402
import validate_schema  # noqa: E402


VALID_PROPOSAL_MD = """---
type: Proposal
topic: 测试方案
date: 2026-12-11
author: Architecture
status: draft
---

# 测试方案

## 目标与背景

完成架构验证。

## 系统边界与非目标

不改无关模块。

## 架构设计

采用会话续接与前缀复用。

## 方案对比与决策

| 方案 | 优点 | 缺点 |
| --- | --- | --- |
| A | 简单 | 扩展弱 |
| B | 稳健 | 成本略高 |
"""


def _make_capsule(root: Path) -> Path:
    cap = root / "capsule.yaml"
    cap.write_text(
        yaml.safe_dump(
            {
                "id": "cap-e2e",
                "title": "E2E Capsule",
                "status": "active",
                "roles_manifest": {
                    "assigned_at": "2026-12-11T00:00:00+00:00",
                    "assigned_by": "manager",
                    "revision": 0,
                    "assignments": [],
                },
            },
            allow_unicode=True,
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    return cap


def _write_exec(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return path


class TestP0SessionResumeE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.receipt_dir = self.root / "receipts"
        self.receipt_dir.mkdir()
        self.log_file = self.root / "calls.jsonl"
        self.cfg_path = self.root / "roles.yaml"
        self.cfg_path.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 60,
                    "roles": {
                        "Architecture": {
                            "duty": "架构方案",
                            "preferences": ["arch-1", "arch-2"],
                        },
                        "Researcher": {
                            "duty": "调研",
                            "preferences": ["res-1"],
                        },
                    },
                    "command_profiles": {
                        "arch-1": {"agent": "claude", "model": "claude-sonnet-5-5"},
                        "arch-2": {"agent": "codex", "model": "gpt-6.1-sol"},
                        "res-1": {"agent": "claude", "model": "claude-sonnet-5-5"},
                    },
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        self.cap_dir = self.root / "20261211_e2e"
        self.cap_dir.mkdir()
        _make_capsule(self.cap_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resume_argv_all_supported_agents_and_guards(self) -> None:
        self.assertEqual(
            role_preferences.resume_argv({"agent": "claude", "model": "m1"}, "sid-1", "hi"),
            ["claude", "--model", "m1", "--resume", "sid-1", "-p", "hi", "--output-format", "json"],
        )
        self.assertEqual(
            role_preferences.resume_argv({"agent": "codex", "model": "m2"}, "thr-2", "hi"),
            ["codex", "exec", "resume", "thr-2", "--model", "m2", "hi", "--json"],
        )
        self.assertEqual(
            role_preferences.resume_argv({"agent": "omp", "model": "m3"}, "s-3", "hi"),
            ["omp", "--model", "m3", "--resume", "s-3", "-p", "hi", "--mode", "json"],
        )
        self.assertIsNone(role_preferences.resume_argv({"agent": "agy", "model": "m4"}, "s-4", "hi"))
        self.assertIsNone(role_preferences.resume_argv({"agent": "claude", "model": "m1"}, "bad;sid", "hi"))
        self.assertIsNone(role_preferences.resume_argv({"argv": ["echo", "{PROMPT}"]}, "s-5", "hi"))

    def test_e2e_same_role_multi_round_resume_and_isolation(self) -> None:
        fake_claude = _write_exec(
            self.bin_dir / "claude",
            f"""#!{sys.executable}
import json, sys
from pathlib import Path

args = sys.argv[1:]
log = Path({str(self.log_file)!r})
with log.open("a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\\n")

resumed = "--resume" in args
out_file = Path("02_方案.md")
body = {VALID_PROPOSAL_MD!r}
if resumed:
    body += "\\n## R2 修订\\n\\n已按增量意见更新。\\n"
out_file.write_text(body, encoding="utf-8")
print(json.dumps({{
    "type": "result",
    "session_id": "sess-arch-001",
    "modelUsage": {{"claude-sonnet-5-5": {{"inputTokens": 100, "outputTokens": 50, "cacheReadInputTokens": 80 if resumed else 0, "cacheCreationInputTokens": 0 if resumed else 80}}}},
    "total_cost_usd": 0.01,
}}))
""",
        )
        self.assertTrue(fake_claude.exists())

        env_path = f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", self.cfg_path),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", self.receipt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            # Round 1: fresh session, persists carrier_session_id
            r1 = dispatch_role.run_direct_result(
                self.cap_dir, "Architecture", "出首版方案", Path("02_方案.md"), "manager", resume=False
            )
            self.assertEqual(r1["outcome"], "succeeded")
            self.assertEqual(r1["session_id"], "sess-arch-001")
            self.assertFalse(r1["resumed"])

            cap_data = yaml.safe_load((self.cap_dir / "capsule.yaml").read_text(encoding="utf-8"))
            man = cap_data["roles_manifest"]
            self.assertEqual(dispatch_role.validate_manifest(man), [])
            self.assertEqual(validate_schema.validate(man, validate_schema.load_schema("roles_manifest")), [])
            self.assertEqual(man["assignments"][0]["carrier_session_id"], "sess-arch-001")
            self.assertEqual(man["assignments"][0]["carrier_session_profile"], "arch-1")

            # Round 2: --resume reuses the exact saved session
            r2 = dispatch_role.run_direct_result(
                self.cap_dir, "Architecture", "按 R2 修订", Path("02_方案.md"), "manager", resume=True
            )
            self.assertEqual(r2["outcome"], "succeeded")
            self.assertTrue(r2["resumed"])
            self.assertEqual(r2["session_id"], "sess-arch-001")

        calls = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--resume", calls[0])
        self.assertIn("--resume", calls[1])
        self.assertEqual(calls[1][calls[1].index("--resume") + 1], "sess-arch-001")

    def test_e2e_in_session_format_repair_avoids_fallback(self) -> None:
        _write_exec(
            self.bin_dir / "claude",
            f"""#!{sys.executable}
import json, sys
from pathlib import Path

args = sys.argv[1:]
log = Path({str(self.log_file)!r})
with log.open("a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\\n")

out_file = Path("02_方案.md")
if "--resume" not in args:
    # First turn forgets Front Matter -> triggers NO_VALID_OUTPUT
    out_file.write_text("# 缺档头方案\\n\\n正文内容完整但缺 Front Matter。\\n", encoding="utf-8")
else:
    # Repair turn fixes Front Matter in-place
    out_file.write_text({VALID_PROPOSAL_MD!r}, encoding="utf-8")

print(json.dumps({{
    "type": "result",
    "session_id": "sess-repair-99",
    "modelUsage": {{"claude-sonnet-5-5": {{"inputTokens": 50, "outputTokens": 20, "cacheReadInputTokens": 40, "cacheCreationInputTokens": 0}}}},
    "total_cost_usd": 0.005,
}}))
""",
        )
        # Fallback codex should NEVER be called
        _write_exec(
            self.bin_dir / "codex",
            f"#!{sys.executable}\nimport sys; sys.exit(99)\n",
        )

        env_path = f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", self.cfg_path),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", self.receipt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            res = dispatch_role.run_direct_result(
                self.cap_dir, "Architecture", "写方案", Path("02_方案.md"), "manager"
            )
            self.assertEqual(res["outcome"], "succeeded")
            self.assertEqual(res["carrier"], "arch-1")
            self.assertEqual(res["selected_preference"], 1)
            self.assertTrue(res["resumed"])

        calls = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 2)
        self.assertIn("--resume", calls[1])
        self.assertEqual(calls[1][calls[1].index("--resume") + 1], "sess-repair-99")
        self.assertTrue(any("[契约局部修复]" in a for a in calls[1]))


class TestP1AffinityAndHandoffE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.receipt_dir = self.root / "receipts"
        self.receipt_dir.mkdir()
        self.log_file = self.root / "p1_calls.jsonl"
        self.cap_dir = self.root / "20261211_p1"
        self.cap_dir.mkdir()
        _make_capsule(self.cap_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_p1_affinity_report_converged_vs_fragmented(self) -> None:
        converged = {
            "roles": {
                "Researcher": {"duty": "调研", "preferences": ["prod-1"], "affinity_zone": "production"},
                "Architecture": {"duty": "方案", "preferences": ["prod-1"], "affinity_zone": "production"},
                "Builder": {"duty": "编码", "preferences": ["prod-1"], "affinity_zone": "production"},
                "Reviewer": {"duty": "审计", "preferences": ["gate-1"], "affinity_zone": "hard_gate"},
            },
            "command_profiles": {
                "prod-1": {"agent": "claude", "model": "claude-sonnet-5-5"},
                "gate-1": {"agent": "codex", "model": "gpt-6.1-sol"},
            },
        }
        self.assertEqual(validate_schema.validate(converged, validate_schema.load_schema("roles_config")), [])
        rep = role_preferences.affinity_report(converged)
        self.assertFalse(rep["cache_fragmented"])
        self.assertTrue(rep["hard_gate_isolated"])
        self.assertEqual(rep["production_distinct_models"], 1)

        fragmented = {
            "roles": {
                "Researcher": {"duty": "调研", "preferences": ["p1"]},
                "Builder": {"duty": "编码", "preferences": ["p2"]},
                "Reviewer": {"duty": "审计", "preferences": ["p2"]},
            },
            "command_profiles": {
                "p1": {"agent": "agy", "model": "gemini-4-neon"},
                "p2": {"agent": "omp", "model": "glm-5.3"},
            },
        }
        rep2 = role_preferences.affinity_report(fragmented)
        self.assertTrue(rep2["cache_fragmented"])
        self.assertFalse(rep2["hard_gate_isolated"])

    def test_e2e_structured_handoff_injected_to_downstream_role(self) -> None:
        # Upstream Designer deliverable with structured handoff in deliverable-state
        (self.cap_dir / "prototypes").mkdir()
        (self.cap_dir / "prototypes" / "demo.html").write_text("<h1>Demo</h1>", encoding="utf-8")
        design_doc = self.cap_dir / "03_设计.md"
        design_doc.write_text(
            """---
type: Proposal
topic: 交互设计
date: 2026-12-11
author: Designer
status: completed
---

# 交互设计

## 页面拓扑

三栏布局。

## 字段映射

静态与动态字段分离。

## 交互状态

加载态、空态、错误态。

## 原型索引

`prototypes/demo.html`

```deliverable-state
{
  "role": "Designer",
  "outputs": ["prototypes/demo.html"],
  "self_check": ["空态已覆盖"],
  "handoff": {
    "key_decisions": ["采用三栏布局"],
    "rejected_alternatives": ["放弃弹窗表单，因信息密度过高"],
    "touched_files": ["prototypes/demo.html:1"],
    "open_risks": ["移动端断点尚未验证"]
  }
}
```
""",
            encoding="utf-8",
        )
        self.assertEqual(dispatch_role.validate_state_fence(design_doc, "Designer"), [])

        cfg_path = self.root / "roles.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 60,
                    "roles": {"Architecture": {"duty": "方案", "preferences": ["arch-1"]}},
                    "command_profiles": {"arch-1": {"agent": "claude", "model": "claude-sonnet-5-5"}},
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        _write_exec(
            self.bin_dir / "claude",
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
Path({str(self.log_file)!r}).write_text(json.dumps(sys.argv[1:], ensure_ascii=False), encoding="utf-8")
Path("02_方案.md").write_text({VALID_PROPOSAL_MD!r}, encoding="utf-8")
print(json.dumps({{"type": "result", "session_id": "s-p1", "modelUsage": {{"m": {{"inputTokens": 10, "outputTokens": 5}}}}}}))
""",
        )
        env_path = f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_path),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", self.receipt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            res = dispatch_role.run_direct_result(
                self.cap_dir,
                "Architecture",
                "基于设计补充方案",
                Path("02_方案.md"),
                "manager",
                target=Path("03_设计.md"),
            )
            self.assertEqual(res["outcome"], "succeeded")

        sent_args = json.loads(self.log_file.read_text(encoding="utf-8"))
        prompt_sent = sent_args[sent_args.index("-p") + 1]
        self.assertIn("[上游交接单]", prompt_sent)
        self.assertIn("采用三栏布局", prompt_sent)
        self.assertIn("放弃弹窗表单，因信息密度过高", prompt_sent)
        self.assertIn("prototypes/demo.html:1", prompt_sent)
        self.assertIn("移动端断点尚未验证", prompt_sent)


class TestP2PrefixDagUsageE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.receipt_dir = self.root / "receipts"
        self.receipt_dir.mkdir()
        self.cap_dir = self.root / "20261211_p2"
        self.cap_dir.mkdir()
        _make_capsule(self.cap_dir)
        (self.root / "01_项目管理").mkdir()
        (self.root / "01_项目管理" / "DECISIONS.md").write_text("# 决策基线\n- 采用纯标准库实现。\n", encoding="utf-8")

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_p2_static_prefix_pack_byte_stable_and_prompt_file_binding(self) -> None:
        import build_capsule_context as bcc

        research = self.cap_dir / "01_调研.md"
        research.write_text(
            "---\ntype: Research\ntopic: 调研\ndate: 2026-12-11\nauthor: Researcher\nstatus: completed\nduration_s: 12.3\n---\n\n# 调研\n\n核心结论。\n",
            encoding="utf-8",
        )
        p1, h1 = bcc.build_prefix_pack(self.cap_dir)
        # Mutate volatile Front Matter field -> prefix hash MUST stay identical
        research.write_text(
            "---\ntype: Research\ntopic: 调研\ndate: 2026-12-11\nauthor: Researcher\nstatus: completed\nduration_s: 99.9\n---\n\n# 调研\n\n核心结论。\n",
            encoding="utf-8",
        )
        p2, h2 = bcc.build_prefix_pack(self.cap_dir)
        self.assertEqual(p1, p2)
        self.assertEqual(h1, h2)
        self.assertIn("采用纯标准库实现", p1)
        self.assertIn("核心结论", p1)

        # Static-first dynamic-last check + --prompt-file strong binding
        cfg_path = self.root / "roles.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 60,
                    "roles": {"Architecture": {"duty": "方案", "preferences": ["arch-1"]}},
                    "command_profiles": {"arch-1": {"agent": "claude", "model": "claude-sonnet-5-5"}},
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        _write_exec(
            self.bin_dir / "claude",
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
Path("02_方案.md").write_text({VALID_PROPOSAL_MD!r}, encoding="utf-8")
print(json.dumps({{"type": "result", "session_id": "s-p2", "modelUsage": {{"m": {{"inputTokens": 20, "outputTokens": 10}}}}}}))
""",
        )
        env_path = f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        pf1 = self.cap_dir / "prompts" / "prompt_architecture_R1.txt"
        pf2 = self.cap_dir / "prompts" / "prompt_architecture_R2.txt"
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_path),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", self.receipt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            r1 = dispatch_role.run_direct_result(
                self.cap_dir, "Architecture", "动态指令-1", Path("02_方案.md"), "manager",
                with_capsule_prefix=True, prompt_file=pf1,
            )
            r2 = dispatch_role.run_direct_result(
                self.cap_dir, "Architecture", "动态指令-2", Path("02_方案.md"), "manager",
                with_capsule_prefix=True, prompt_file=pf2,
            )
        self.assertEqual(r1["outcome"], "succeeded")
        self.assertEqual(r1["prefix_sha256"], h1)
        self.assertTrue(pf1.is_file() and pf2.is_file())
        t1, t2 = pf1.read_text(encoding="utf-8"), pf2.read_text(encoding="utf-8")
        self.assertEqual(dispatch_role._sha256_str(t1), r1["prompt_sha256"])
        # Static prefix appears BEFORE dynamic prompt in both rounds
        self.assertTrue(t1.startswith("[胶囊静态前缀包]"))
        self.assertTrue(t2.startswith("[胶囊静态前缀包]"))
        self.assertTrue(t1.endswith("动态指令-1"))
        self.assertTrue(t2.endswith("动态指令-2"))

    def test_p2_multi_targets_and_dag_cascade_stale(self) -> None:
        f1 = self.cap_dir / "01_调研.md"
        f2 = self.cap_dir / "02_方案.md"
        f3 = self.cap_dir / "03_设计.md"
        f1.write_text("v1 research", encoding="utf-8")
        f2.write_text(VALID_PROPOSAL_MD, encoding="utf-8")
        (self.cap_dir / "prototypes").mkdir()
        (self.cap_dir / "prototypes" / "demo.html").write_text("<p>hi</p>", encoding="utf-8")
        design_body = """---
type: Proposal
topic: 设计
date: 2026-12-11
author: Designer
status: draft
---

# 设计

## 页面拓扑
布局。
## 字段映射
映射。
## 交互状态
状态。
## 原型索引
`prototypes/demo.html`

```deliverable-state
{"role": "Designer", "outputs": ["prototypes/demo.html"]}
```
"""
        cfg_path = self.root / "roles.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 60,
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
        _write_exec(
            self.bin_dir / "claude",
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
p = sys.argv[sys.argv.index("-p") + 1]
if "03_设计.md" in p:
    Path("03_设计.md").write_text({design_body!r}, encoding="utf-8")
else:
    Path("02_方案.md").write_text({VALID_PROPOSAL_MD!r} + "\\n<!-- updated -->\\n", encoding="utf-8")
print(json.dumps({{"type": "result", "session_id": "s-dag", "modelUsage": {{"m": {{"inputTokens": 10, "outputTokens": 5}}}}}}))
""",
        )
        env_path = f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_path),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", self.receipt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            r_arch = dispatch_role.run_direct_result(
                self.cap_dir, "Architecture", "出方案", Path("02_方案.md"), "manager",
                target=Path("01_调研.md"),
            )
            self.assertEqual(r_arch["outcome"], "succeeded")
            # Designer depends ONLY on 02_方案.md (which itself depends on 01_调研.md)
            r_des = dispatch_role.run_direct_result(
                self.cap_dir, "Designer", "出设计", Path("03_设计.md"), "manager",
                targets=[Path("02_方案.md")],
            )
            self.assertEqual(r_des["outcome"], "succeeded")

            res_clean = dispatch_role.cmd_resolve(self.cap_dir)
            by_role = {a["role"]: a for a in res_clean["assignments"]}
            self.assertFalse(by_role["Architecture"]["stale"])
            self.assertFalse(by_role["Designer"]["stale"])

            # Mutate 01_调研.md -> Architecture becomes directly stale, Designer cascades stale_via Architecture!
            f1.write_text("v2 research changed!", encoding="utf-8")
            res_stale = dispatch_role.cmd_resolve(self.cap_dir)
            by_role_stale = {a["role"]: a for a in res_stale["assignments"]}
            self.assertTrue(by_role_stale["Architecture"]["stale"])
            self.assertTrue(by_role_stale["Designer"]["stale"])
            self.assertEqual(by_role_stale["Designer"]["stale_via"], by_role_stale["Architecture"]["id"])

    def test_p2_agy_opencode_mimo_usage_parsing(self) -> None:
        agy_out = json.dumps({
            "conversation_id": "agy-conv-1",
            "model": "gemini-4-neon",
            "usage": {"input_tokens": 500, "output_tokens": 120, "cached_input_tokens": 300},
            "cost_usd": 0.0042,
        })
        u = role_preferences.parse_usage(agy_out, "agy")
        self.assertIsNotNone(u)
        self.assertEqual(u["session_id"], "agy-conv-1")
        self.assertEqual(u["models"]["gemini-4-neon"]["cache_read"], 300)
        self.assertAlmostEqual(u["cost_usd"], 0.0042)

        oc_out = json.dumps({
            "sessionId": "oc-1",
            "model": "qwen-coder",
            "tokenUsage": {"prompt_tokens": 100, "completion_tokens": 40},
        })
        u2 = role_preferences.parse_usage(oc_out, "opencode")
        self.assertIsNotNone(u2)
        self.assertEqual(u2["session_id"], "oc-1")
        self.assertEqual(u2["models"]["qwen-coder"]["in"], 100)


class TestP3SandboxWorktreeTieringE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.receipt_dir = self.root / "receipts"
        self.receipt_dir.mkdir()
        self.cap_dir = self.root / "20261211_p3"
        self.cap_dir.mkdir()
        _make_capsule(self.cap_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_p3_readonly_guard_blocks_out_of_scope_mutation(self) -> None:
        protected = self.cap_dir / "02_方案.md"
        protected.write_text("original protected proposal", encoding="utf-8")
        valid_research = """---
type: Research
topic: 调研
date: 2026-12-11
author: Researcher
status: completed
---

# 调研

## 执行摘要
摘要。

## 多方案对比
| 方案 | 优点 |
| --- | --- |
| A | 快 |
| B | 稳 |
| C | 省 |

## 主推方案与落地路径
推 A，参考 [文档1](https://example.com/1) 与 [文档2](https://example.com/2)。

## 风险与 Plan B
低风险。
"""
        cfg_path = self.root / "roles.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 60,
                    "roles": {"Researcher": {"duty": "调研", "preferences": ["res-1"]}},
                    "command_profiles": {"res-1": {"agent": "claude", "model": "claude-sonnet-5-5"}},
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        _write_exec(
            self.bin_dir / "claude",
            f"""#!{sys.executable}
import json
from pathlib import Path
Path("01_调研.md").write_text({valid_research!r}, encoding="utf-8")
# Illegally mutate an out-of-scope file!
Path("02_方案.md").write_text("tampered by researcher!", encoding="utf-8")
print(json.dumps({{"type": "result", "session_id": "s-ro", "modelUsage": {{"m": {{"inputTokens": 10, "outputTokens": 5}}}}}}))
""",
        )
        env_path = f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_path),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", self.receipt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            res = dispatch_role.run_direct_result(
                self.cap_dir, "Researcher", "做调研", Path("01_调研.md"), "manager",
                readonly_guard=True,
            )
            self.assertEqual(res["outcome"], "aborted")
            self.assertEqual(res["failure_code"], "NO_VALID_OUTPUT")
            self.assertIsNone(res["receipt_id"])
            self.assertTrue(any("越界修改非交付物文件" in x for x in res.get("failed_preferences") or []))

    def test_p3_builder_worktree_parallel_isolation(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init"], cwd=str(repo), check=True, capture_output=True)
        subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=str(repo), check=True)
        subprocess.run(["git", "config", "user.name", "Test"], cwd=str(repo), check=True)
        (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (repo / "test_app.py").write_text(
            "import app\nassert app.VALUE == 2, f'got {app.VALUE}'\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "add", "."], cwd=str(repo), check=True)
        subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), check=True, capture_output=True)

        cfg_path = self.root / "roles.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 60,
                    "roles": {"Builder": {"duty": "编码", "preferences": ["b-1"]}},
                    "command_profiles": {
                        "b-1": {"agent": "claude", "model": "claude-sonnet-5-5"},
                        "py-verify": {"argv": [sys.executable, "test_app.py"], "timeout_s": 30},
                    },
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        _write_exec(
            self.bin_dir / "claude",
            f"""#!{sys.executable}
import json
from pathlib import Path
Path("app.py").write_text("VALUE = 2\\n", encoding="utf-8")
print(json.dumps({{"type": "result", "session_id": "s-wt", "modelUsage": {{"m": {{"inputTokens": 10, "outputTokens": 5}}}}}}))
""",
        )
        env_path = f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        wt_path_str = None
        try:
            with (
                mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_path),
                mock.patch.object(dispatch_receipt, "RECEIPT_DIR", self.receipt_dir),
                mock.patch.dict(os.environ, {"PATH": env_path}),
            ):
                res = dispatch_role.run_direct_result(
                    repo, "Builder", "把 VALUE 改为 2", None, "manager",
                    verify="py-verify", worktree=True,
                )
            self.assertEqual(res["outcome"], "succeeded")
            wt_path_str = res["worktree_path"]
            self.assertIsNotNone(wt_path_str)
            self.assertEqual((Path(wt_path_str) / "app.py").read_text(encoding="utf-8"), "VALUE = 2\n")
            # Main working tree MUST remain completely untouched!
            self.assertEqual((repo / "app.py").read_text(encoding="utf-8"), "VALUE = 1\n")
        finally:
            if wt_path_str:
                dispatch_role._remove_worktree(repo, Path(wt_path_str))

    def test_p3_risk_tier_guards_and_light_auto_resume(self) -> None:
        cfg_path = self.root / "roles.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 60,
                    "roles": {
                        "Reviewer": {"duty": "审计", "preferences": ["r-1"]},
                        "Architecture": {"duty": "方案", "preferences": ["a-1"]},
                    },
                    "command_profiles": {
                        "r-1": {"agent": "codex", "model": "gpt-6.1-sol"},
                        "a-1": {"agent": "claude", "model": "claude-sonnet-5-5"},
                    },
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        with mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_path):
            with self.assertRaises(dispatch_role.UsageError):
                dispatch_role.run_direct_result(
                    self.cap_dir, "Reviewer", "审", Path("05_审计报告.md"), "manager", risk_tier="light"
                )
            with self.assertRaises(dispatch_role.UsageError):
                dispatch_role.run_direct_result(
                    self.cap_dir, "Architecture", "方案", Path("02_方案.md"), "manager", worktree=True
                )


class TestCrossRoleInheritFromE2E(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.bin_dir = self.root / "bin"
        self.bin_dir.mkdir()
        self.receipt_dir = self.root / "receipts"
        self.receipt_dir.mkdir()
        self.log_file = self.root / "inherit_calls.jsonl"
        self.cap_dir = self.root / "20261211_inherit"
        self.cap_dir.mkdir()
        _make_capsule(self.cap_dir)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_fork_argv_prefers_fork_when_supported(self) -> None:
        a1, f1 = role_preferences.fork_argv({"agent": "claude", "model": "m1"}, "s1", "hi")
        self.assertTrue(f1)
        self.assertEqual(a1, ["claude", "--model", "m1", "--resume", "s1", "--fork-session", "-p", "hi", "--output-format", "json"])
        a2, f2 = role_preferences.fork_argv({"agent": "codex", "model": "m2"}, "s2", "hi")
        self.assertTrue(f2)
        self.assertEqual(a2, ["codex", "exec", "fork", "s2", "--model", "m2", "hi", "--json"])
        a3, f3 = role_preferences.fork_argv({"agent": "omp", "model": "m3"}, "s3", "hi")
        self.assertFalse(f3)
        self.assertEqual(a3, ["omp", "--model", "m3", "--resume", "s3", "-p", "hi", "--mode", "json"])

    def test_inherit_from_hard_gate_rejected(self) -> None:
        cfg_path = self.root / "roles.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 60,
                    "roles": {
                        "Reviewer": {"duty": "审计", "preferences": ["r-1"]},
                        "Maintainer": {"duty": "验收", "preferences": ["r-1"]},
                    },
                    "command_profiles": {"r-1": {"agent": "codex", "model": "gpt-6.1-sol"}},
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        with mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_path):
            for hard_role in ("Reviewer", "Maintainer"):
                with self.assertRaises(dispatch_role.UsageError):
                    dispatch_role.run_direct_result(
                        self.cap_dir, hard_role, "审", Path("05_审计报告.md"), "manager",
                        inherit_from="Architecture-12345678",
                    )

    def test_inherit_from_production_fork_and_carrier_mismatch_degrade(self) -> None:
        valid_research = (
            "---\ntype: Research\ntopic: 调研\ndate: 2026-12-11\nauthor: Researcher\nstatus: completed\n---\n\n"
            "# 调研\n## 执行摘要\n摘要。\n## 多方案对比\n| 方案 | 特点 |\n| --- | --- |\n| A | 快 |\n| B | 稳 |\n| C | 省 |\n"
            "## 主推方案与落地路径\n参考 [1](https://example.com/1) 与 [2](https://example.com/2)。\n## 风险与 Plan B\n低。\n"
        )
        cfg_path = self.root / "roles.yaml"
        cfg_path.write_text(
            yaml.safe_dump(
                {
                    "default_dispatch_mode": "strict",
                    "default_timeout_s": 60,
                    "roles": {
                        "Researcher": {"duty": "调研", "preferences": ["prod-claude"]},
                        "Architecture": {"duty": "方案", "preferences": ["prod-claude"]},
                        "Designer": {"duty": "设计", "preferences": ["other-omp"]},
                    },
                    "command_profiles": {
                        "prod-claude": {"agent": "claude", "model": "claude-sonnet-5-5"},
                        "other-omp": {"agent": "omp", "model": "glm-5.3"},
                    },
                    "dispatch_authorizations": [],
                },
                allow_unicode=True,
                sort_keys=False,
            ),
            encoding="utf-8",
        )
        _write_exec(
            self.bin_dir / "claude",
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
with Path({str(self.log_file)!r}).open("a", encoding="utf-8") as f:
    f.write(json.dumps(args, ensure_ascii=False) + "\\n")
p = args[args.index("-p") + 1]
if "01_调研.md" in p and "02_方案.md" not in p:
    Path("01_调研.md").write_text({valid_research!r}, encoding="utf-8")
    sid = "sess-res-001"
else:
    Path("02_方案.md").write_text({VALID_PROPOSAL_MD!r}, encoding="utf-8")
    sid = "sess-arch-fork-002"
print(json.dumps({{"type": "result", "session_id": sid, "modelUsage": {{"m": {{"inputTokens": 20, "outputTokens": 10}}}}}}))
""",
        )
        (self.cap_dir / "prototypes").mkdir()
        (self.cap_dir / "prototypes" / "d.html").write_text("<p>d</p>", encoding="utf-8")
        design_body = (
            "---\ntype: Proposal\ntopic: 设计\ndate: 2026-12-11\nauthor: Designer\nstatus: draft\n---\n\n"
            "# 设计\n## 页面拓扑\n布局。\n## 字段映射\n映射。\n## 交互状态\n状态。\n## 原型索引\n`prototypes/d.html`\n\n"
            '```deliverable-state\n{"role": "Designer", "outputs": ["prototypes/d.html"]}\n```\n'
        )
        _write_exec(
            self.bin_dir / "omp",
            f"""#!{sys.executable}
import json, sys
from pathlib import Path
args = sys.argv[1:]
with Path({str(self.log_file)!r}).open("a", encoding="utf-8") as f:
    f.write(json.dumps(["omp"] + args, ensure_ascii=False) + "\\n")
Path("03_设计.md").write_text({design_body!r}, encoding="utf-8")
print(json.dumps({{"type": "session", "id": "sess-omp-003"}}))
print(json.dumps({{"type": "message_end", "message": {{"model": "glm-5.3", "usage": {{"input": 10, "output": 5, "cacheRead": 0, "cacheWrite": 0}}}}}}))
""",
        )
        env_path = f"{self.bin_dir}{os.pathsep}{os.environ.get('PATH', '')}"
        with (
            mock.patch.object(dispatch_role, "ACTIVE_CONFIG", cfg_path),
            mock.patch.object(dispatch_receipt, "RECEIPT_DIR", self.receipt_dir),
            mock.patch.dict(os.environ, {"PATH": env_path}),
        ):
            # Step 1: Researcher produces 01_调研.md
            r_res = dispatch_role.run_direct_result(
                self.cap_dir, "Researcher", "做调研", Path("01_调研.md"), "manager"
            )
            self.assertEqual(r_res["outcome"], "succeeded")
            man = yaml.safe_load((self.cap_dir / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
            res_aid = man["assignments"][0]["assignment_id"]

            # Step 2: Architecture inherits from Researcher (same claude/model -> fork + role switch!)
            r_arch = dispatch_role.run_direct_result(
                self.cap_dir, "Architecture", "基于调研出方案", Path("02_方案.md"), "manager",
                target=Path("01_调研.md"), inherit_from=res_aid,
            )
            self.assertEqual(r_arch["outcome"], "succeeded")
            self.assertTrue(r_arch["forked"])
            self.assertEqual(r_arch["parent_session_id"], "sess-res-001")
            self.assertEqual(r_arch["session_id"], "sess-arch-fork-002")

            man2 = yaml.safe_load((self.cap_dir / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
            self.assertEqual(dispatch_role.validate_manifest(man2), [])
            self.assertEqual(validate_schema.validate(man2, validate_schema.load_schema("roles_manifest")), [])
            arch_rec = next(a for a in man2["assignments"] if a["role"] == "Architecture")
            self.assertEqual(arch_rec["parent_session_id"], "sess-res-001")

            # Step 3: Designer inherits from Researcher (different agent/model -> degrades cleanly!)
            r_des = dispatch_role.run_direct_result(
                self.cap_dir, "Designer", "出设计", Path("03_设计.md"), "manager",
                inherit_from=res_aid,
            )
            self.assertEqual(r_des["outcome"], "succeeded")
            self.assertEqual(r_des["inherit_skipped_reason"], "carrier_mismatch")
            self.assertIsNone(r_des["parent_session_id"])

        calls = [json.loads(ln) for ln in self.log_file.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(calls), 3)
        self.assertIn("--fork-session", calls[1])
        self.assertEqual(calls[1][calls[1].index("--resume") + 1], "sess-res-001")
        self.assertIn("[角色切换]", calls[1][calls[1].index("-p") + 1])
        self.assertNotIn("--resume", calls[2])


if __name__ == "__main__":
    unittest.main()
