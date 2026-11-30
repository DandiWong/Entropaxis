"""dispatch_role.py 表驱动测试。

覆盖面（方案 §3.3 / 审计 C-04、M-02、M-05、R2-02 闭合证据）:
  - 决策矩阵全行 × 失败码（strict/graceful × hard/soft × 6 码）
  - graceful 授权契约（有效/过期/越范围含硬角色/缺确认事件 → 一律收紧 strict）
  - manifest 校验（mode 单向收紧、五态无 waived、指纹、CAS 跨字段语义）
  - CAS 并发（互斥、revision 必增、过期锁恢复、journal 追加）
  - run 全链（成功/六类失败/指纹失配回拒）
  - 三样本解析确定性（capsule / workers.yaml / 裸目录）
  - 与 schemas/roles_manifest.schema.json 的样本一致性（jsonschema 可用时）
"""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import TestCase, mock

import yaml

SYSTEM_ROOT = Path(__file__).resolve().parent.parent
if str(SYSTEM_ROOT) not in sys.path:
    sys.path.insert(0, str(SYSTEM_ROOT))

from tools import dispatch_role as dr  # noqa: E402
from tools import init_capsule, resume_context, update_capsule  # noqa: E402
from tools import role_preferences  # noqa: E402

OK_BODY_NAME = "ok_body.md"  # 替身 CLI 把这份合规产出拷到交付物位置
FAIL_SH = '#!/bin/sh\nexit 1\n'
SLOW_SH = '#!/bin/sh\nsleep 5\n'


def _mkexe(dir_: Path, name: str, body: str) -> str:
    p = dir_ / name
    p.write_text(body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return str(p)


# 判据升级后，夹具必须是真正合规的产出——它同时充当「合规长什么样」的可执行文档。
RESEARCH_BODY = """# 某主题调研

## 一、执行摘要
结论先行。

## 二、多方案对比矩阵
| 维度 | 方案A | 方案B |
|---|---|---|
| 证据等级 | A | B |
| 时效性 | 高 | 中 |
| 风险 | 低 | 高 |

## 三、主推方案与落地路径
信源 https://example.org/a 与 https://example.org/b

## 四、风险与 Plan B
风险一。
"""

PROPOSAL_BODY = """# 某主题方案

## 一、业务目标
目标。

## 二、系统边界与非目标
非目标。

## 三、架构设计
架构。

## 四、核心决策与替代方案对比
| 决策 | 选定 | 替代 |
|---|---|---|
| A | 甲 | 乙 |
| B | 丙 | 丁 |
"""


def research_doc(topic: str = "某主题") -> str:
    return (f"---\ntype: Research\ntopic: {topic}\ndate: 2026-09-19\nauthor: Researcher\n"
            "status: draft\ncarrier: session-local\n---\n\n") + RESEARCH_BODY


def proposal_doc(author: str = "Architecture") -> str:
    return (f"---\ntype: Proposal\ntopic: 某主题\ndate: 2026-09-19\nauthor: {author}\n"
            "status: draft\ncarrier: session-local\n---\n\n") + PROPOSAL_BODY


def audit_doc(target_sha: str) -> str:
    """Reviewer 的成功须过完整审计契约，不只是围栏能解析（审计 C-02）。

    四段式（检查对象/证据/结论/未覆盖范围）是 `deliverable_structure.schema.json`
    的 `Audit` 规则的机械下限；正文缺任一段即判 NO_VALID_OUTPUT（2026-09-20 M-3 修复后
    该规则对 Audit 生效，此前静默短路）。
    """
    return ("---\ntype: Audit\ntopic: 某主题\ndate: 2026-09-19\nauthor: Reviewer\nstatus: active\n"
            "schema_version: 3\nreviewer_mode: session\nreviewer_ref: current-session\n"
            "fallback_reason: not_configured\ncarrier: session-local\n"
            f"target_path: 01.md\ntarget_sha256: {target_sha}\n---\n\n"
            '# 审计报告\n\n## 检查对象\n\n受审对象。\n\n## 证据\n\n证据。\n\n## 结论\n\n结论。\n\n'
            '## 未覆盖范围\n\n未覆盖范围。\n\n```audit-state\n{"issues": [], "critical_acks": []}\n```\n')


GOOD_MANIFEST = {
    "assigned_at": "2026-09-18T00:00:00+00:00",
    "assigned_by": "Test",
    "revision": 1,
    "assignments": [{
        "assignment_id": "r1", "role": "Reviewer", "command_profile": "test-ok",
        "target_path": "01.md", "target_sha256": "a" * 64,
        "deliverable": "05.md", "status": "pending",
    }],
}


class DispatchRoleTestBase(TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self._tmp.name)
        self.scripts = self.ws / "bin"
        self.scripts.mkdir()
        self.ok_body = self.ws / OK_BODY_NAME
        self.ok_body.write_text(research_doc(), encoding="utf-8")
        self.ok = _mkexe(self.scripts, "ok.sh", f'#!/bin/sh\nout=${{1#*将本次产出写入：}}\nout=${{out%%（*}}\ncat "{self.ok_body}" > "$out"\n')
        self.fail_cmd = _mkexe(self.scripts, "fail.sh", FAIL_SH)
        self.slow = _mkexe(self.scripts, "slow.sh", SLOW_SH)
        self.config = self.ws / "roles.yaml"
        self._old_active = dr.ACTIVE_CONFIG
        dr.ACTIVE_CONFIG = self.config
        # 轨迹重定向到临时目录：测试跑一次就往生产轨迹里灌几十条噪声，
        # 会把真实调度证据埋掉——留痕文件是给人查的，不该被测试污染。
        self._old_trace = dr.TRACE_LOG
        dr.TRACE_LOG = self.ws / "trace.jsonl"

        self._old_run_dir = getattr(dr, "RUN_DIR", None)
        self.run_dir = self.ws / "run"
        dr.RUN_DIR = self.run_dir
    def tearDown(self) -> None:
        dr.ACTIVE_CONFIG = self._old_active
        dr.TRACE_LOG = self._old_trace
        self._tmp.cleanup()
        if self._old_run_dir is not None:
            dr.RUN_DIR = self._old_run_dir
        elif hasattr(dr, "RUN_DIR"):
            delattr(dr, "RUN_DIR")

    # ---- 脚手架 ----------------------------------------------------------

    def write_config(self, profiles: dict, mode: str | None = "strict", grants: list | None = None) -> None:
        block = {"command_profiles": profiles, "roles": {}}
        for role in dr.ALL_ROLES:
            primary = f"{role.lower()}-primary"
            if primary in profiles:
                block["roles"][role] = {"duty": role, "preferences": [primary]}
        if mode is not None:
            block["default_dispatch_mode"] = mode
        if grants is not None:
            block["dispatch_authorizations"] = grants
        self.config.write_text(yaml.safe_dump(block, allow_unicode=True, sort_keys=False), encoding="utf-8")

    def write_workers(self, role: str = "Reviewer", profile: str = "test-ok", target_sha: str | None = None) -> Path:
        target = self.ws / "01.md"
        target.write_text("# 目标方案\n", encoding="utf-8")
        man = {
            "assigned_at": "2026-09-18T00:00:00+00:00", "assigned_by": "Test", "revision": 1,
            "assignments": [{
                "assignment_id": "r1", "role": role, "command_profile": profile,
                "target_path": "01.md", "target_sha256": target_sha or dr._sha256_file(target),
                "deliverable": "05.md", "status": "pending",
            }],
        }
        workers = self.ws / "workers.yaml"
        workers.write_text(yaml.safe_dump({"roles_manifest": man}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return workers


class DecisionMatrixTests(DispatchRoleTestBase):
    """矩阵唯一裁决（R2-02/M-02/M-06 闭合）。"""

    def test_hard_blocked_in_both_modes(self) -> None:
        for mode in ("strict", "graceful"):
            for code in dr.FAILURE_CODES:
                v = dr.adjudicate(mode, "hard", code)
                self.assertEqual(v["outcome"], "blocked", f"{mode}×hard×{code}")
                self.assertEqual(v["exit"], dr.EXIT_BLOCKED)

    def test_soft_strict_subagent_auto_is_configured_local_carry(self) -> None:
        v = dr.adjudicate("strict", "soft", "SUBAGENT_AUTO")
        self.assertEqual(v["outcome"], "local_carry")
        self.assertEqual(v["exit"], dr.EXIT_LOCAL)
        self.assertFalse(v["needs_external_review"])

    def test_soft_strict_other_failures_abort(self) -> None:
        for code in ("UNCONFIGURED", "NOT_EXECUTABLE", "TIMEOUT", "NO_VALID_OUTPUT", "CHAIN_EXHAUSTED", "VERIFY_FAILED"):
            v = dr.adjudicate("strict", "soft", code)
            self.assertEqual(v["outcome"], "aborted", code)
            self.assertEqual(v["exit"], dr.EXIT_BLOCKED)
            self.assertFalse(v["needs_external_review"])

    def test_soft_graceful_local_plain(self) -> None:
        for code in dr.FAILURE_CODES:
            v = dr.adjudicate("graceful", "soft", code)
            self.assertEqual(v["outcome"], "local_carry")
            self.assertFalse(v["needs_external_review"])


class GracefulAuthTests(DispatchRoleTestBase):
    """graceful 授权契约（C-01 闭合）：一切无效路径都收紧 strict。"""

    VALID = [{"id": "ga-1", "granted_by": "user", "confirm_event": "会话决策",
              "scope": {"roles": ["Builder"], "until": "2099-01-01"}}]

    def test_valid_grant_soft_role(self) -> None:
        self.write_config({}, mode="graceful", grants=self.VALID)
        cfg = dr.load_dispatch_config()
        ok, why = dr.graceful_grant_valid(cfg, "Builder")
        self.assertTrue(ok, why)

    def test_expired_grant_rejected(self) -> None:
        grants = [{"id": "ga-2", "granted_by": "u", "confirm_event": "e", "scope": {"roles": ["Builder"], "until": "2020-01-01"}}]
        ok, _ = dr.graceful_grant_valid({"dispatch_authorizations": grants}, "Builder")
        self.assertFalse(ok)

    def test_hard_role_in_scope_invalidates_whole_grant(self) -> None:
        grants = [{"id": "ga-3", "granted_by": "u", "confirm_event": "e",
                   "scope": {"roles": ["Builder", "Reviewer"], "until": "2099-01-01"}}]
        ok, _ = dr.graceful_grant_valid({"dispatch_authorizations": grants}, "Builder")
        self.assertFalse(ok)

    def test_missing_confirm_event_rejected(self) -> None:
        grants = [{"id": "ga-4", "granted_by": "u", "scope": {"roles": ["Builder"]}}]
        ok, _ = dr.graceful_grant_valid({"dispatch_authorizations": grants}, "Builder")
        self.assertFalse(ok)

    def test_role_not_in_scope(self) -> None:
        ok, _ = dr.graceful_grant_valid({"dispatch_authorizations": self.VALID}, "Researcher")
        self.assertFalse(ok)

    def test_resolve_mode_tightens_on_invalid_graceful(self) -> None:
        self.write_config({}, mode="graceful", grants=[])  # 声明 graceful 但无授权
        mode, why = dr.resolve_mode(None, dr.load_dispatch_config(), "Builder")
        self.assertEqual(mode, "strict")
        self.assertIn("收紧", why)

    def test_manifest_strict_overrides_tier3_graceful(self) -> None:
        self.write_config({}, mode="graceful", grants=self.VALID)
        mode, _ = dr.resolve_mode({"mode": "strict"}, dr.load_dispatch_config(), "Builder")
        self.assertEqual(mode, "strict")


class ManifestValidationTests(DispatchRoleTestBase):
    """validate_manifest 与 schemas/roles_manifest.schema.json 同构（N-01/R2-01 闭合）。"""

    def test_good_manifest_passes(self) -> None:
        man = json.loads(json.dumps(GOOD_MANIFEST))
        man["assignments"][0]["status"] = "succeeded"
        man["assignments"][0]["deliverable_sha256"] = "b" * 64
        self.assertEqual(dr.validate_manifest(man), [])

    def test_manifest_graceful_rejected(self) -> None:
        man = {**GOOD_MANIFEST, "mode": "graceful"}
        errs = dr.validate_manifest(man)
        self.assertTrue(any("单向收紧" in e for e in errs))

    def test_waived_status_rejected(self) -> None:
        man = json.loads(json.dumps(GOOD_MANIFEST))
        man["assignments"][0]["status"] = "waived"
        errs = dr.validate_manifest(man)
        self.assertTrue(any("waived" in e for e in errs))

    def test_unknown_field_and_dup_id(self) -> None:
        man = json.loads(json.dumps(GOOD_MANIFEST))
        man["complexity_gate"] = True
        man["assignments"].append(dict(man["assignments"][0]))
        errs = dr.validate_manifest(man)
        self.assertTrue(any("未知字段" in e for e in errs))
        self.assertTrue(any("重复" in e for e in errs))

    def test_succeeded_requires_deliverable_sha(self) -> None:
        man = json.loads(json.dumps(GOOD_MANIFEST))
        man["assignments"][0]["status"] = "succeeded"
        errs = dr.validate_manifest(man)
        self.assertTrue(any("deliverable_sha256" in e for e in errs))

    def test_bad_sha_format(self) -> None:
        man = json.loads(json.dumps(GOOD_MANIFEST))
        man["assignments"][0]["target_sha256"] = "xyz"
        self.assertTrue(any("64 位" in e for e in dr.validate_manifest(man)))

    def test_schema_file_agrees_on_samples(self) -> None:
        try:
            import jsonschema
        except ImportError:
            self.skipTest("jsonschema 不可用，跳过双通道一致性")
        schema = json.loads((dr.SCHEMA_DIR / "roles_manifest.schema.json").read_text(encoding="utf-8"))
        good = json.loads(json.dumps(GOOD_MANIFEST))
        good["assignments"][0].update(status="succeeded", deliverable_sha256="b" * 64)
        jsonschema.validate(good, schema)
        bad_mode = {**GOOD_MANIFEST, "mode": "graceful"}
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(bad_mode, schema)
        jsonschema.validate({**GOOD_MANIFEST, "assignments": []}, schema)  # 空骨架合法（脚手架）
        bad_status = json.loads(json.dumps(GOOD_MANIFEST))
        bad_status["assignments"][0]["status"] = "waived"
        with self.assertRaises(jsonschema.ValidationError):
            jsonschema.validate(bad_status, schema)


class CASTests(DispatchRoleTestBase):
    """目录锁 + revision CAS + journal（M-05 闭合，B 收缩：journal 非恢复载体）。"""

    def test_mutual_exclusion(self) -> None:
        w = self.write_workers()
        s1, s2 = dr.ManifestStore(w), dr.ManifestStore(w)
        self.assertTrue(s1.acquire("a"))
        self.assertFalse(s2.acquire("b"))
        s1.release()
        self.assertTrue(s2.acquire("b"))

    def test_stale_lock_recovery(self) -> None:
        w = self.write_workers()
        s = dr.ManifestStore(w)
        self.assertTrue(s.acquire("a"))
        (s.lock_dir / "owner.json").write_text(json.dumps(
            {"owner": "a", "lease_until": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}), encoding="utf-8")
        self.assertTrue(s.acquire("b"))  # 过期 → 归档锁目录后接管
        self.assertTrue(s.stale_lock_report())

    def test_concurrent_stale_takeover_yields_to_winner(self) -> None:
        """两进程同判过期：A 在 B 判定后、挪锁前完成接管，B 不得挪走 A 的新锁。"""
        w = self.write_workers()
        a, b = dr.ManifestStore(w), dr.ManifestStore(w)
        self.assertTrue(a.acquire("x"))
        (a.lock_dir / "owner.json").write_text(json.dumps(
            {"owner": "x", "lease_until": (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()}), encoding="utf-8")
        real_rename = os.rename
        fired = []

        def rename_after_a_wins(src, dst):
            if not fired:
                fired.append(1)
                self.assertTrue(a.acquire("A"))  # A 抢先完成整套接管
            return real_rename(src, dst)

        with mock.patch.object(dr.os, "rename", side_effect=rename_after_a_wins):
            self.assertFalse(b.acquire("B"))
        owner = json.loads((a.lock_dir / "owner.json").read_text(encoding="utf-8"))["owner"]
        self.assertEqual(owner, "A")

    def test_cas_requires_revision_bump(self) -> None:
        w = self.write_workers()
        s = dr.ManifestStore(w)
        self.assertTrue(s.acquire("a"))
        with self.assertRaises(RuntimeError):
            s.update(lambda m: None, "a")  # 未 +1 → 拒绝
        s.release()

    def test_update_writes_journal_and_bumps(self) -> None:
        w = self.write_workers()
        s = dr.ManifestStore(w)
        self.assertTrue(s.acquire("a"))

        def mutate(m: dict) -> None:
            m["revision"] = m["revision"] + 1
            m["assignments"][0]["status"] = "running"

        s.update(mutate, "a")
        s.release()
        data = yaml.safe_load(w.read_text(encoding="utf-8"))
        self.assertEqual(data["roles_manifest"]["revision"], 2)
        self.assertEqual(data["roles_manifest"]["assignments"][0]["status"], "running")
        jlines = s.journal.read_text(encoding="utf-8").strip().splitlines()
        self.assertEqual(len(jlines), 1)
        self.assertEqual(json.loads(jlines[0])["revision"], 2)


class RunFlowTests(DispatchRoleTestBase):
    """run 全链：成功 + 六类失败 + 指纹失配。"""

    def _run(self, role: str, profile: str, profiles: dict, **kw) -> int:
        self.write_config(profiles, **kw)
        self.write_workers(role=role, profile=profile)
        # 判据按角色取，夹具产出也要按角色给：Reviewer 须过完整审计契约，其余走文档判据
        self.ok_body.write_text(
            audit_doc(dr._sha256_file(self.ws / "01.md")) if role == "Reviewer" else proposal_doc(),
            encoding="utf-8")
        deliverable = self.ws / "05.md"
        return dr.run_assignment(self.ws, "r1", prompt=str(deliverable), ack=None, owner="test")

    def test_success_hard_role(self) -> None:
        rc = self._run("Reviewer", "p-ok", {"p-ok": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}})
        self.assertEqual(rc, dr.EXIT_OK)
        man = yaml.safe_load((self.ws / "workers.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        a = man["assignments"][0]
        self.assertEqual(a["status"], "succeeded")
        self.assertEqual(a["deliverable_sha256"], dr._sha256_file(self.ws / "05.md"))
        self.assertEqual(man["revision"], 2)

    def test_hard_chain_exhausted_blocks(self) -> None:
        rc = self._run("Reviewer", "p-fail", {"p-fail": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 30}})
        self.assertEqual(rc, dr.EXIT_BLOCKED)
        man = yaml.safe_load((self.ws / "workers.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(man["assignments"][0]["status"], "blocked")
        self.assertEqual(man["assignments"][0]["attempts"][-1]["exit_code"], 1)

    def test_soft_chain_exhausted_aborts(self) -> None:
        rc = self._run("Builder", "p-fail", {"p-fail": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 30}})
        self.assertEqual(rc, dr.EXIT_BLOCKED)
        man = yaml.safe_load((self.ws / "workers.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(man["assignments"][0]["status"], "failed")

    def test_timeout_codes(self) -> None:
        rc = self._run("Reviewer", "p-slow", {"p-slow": {"argv": [self.slow, "{PROMPT}"], "timeout_s": 1}})
        self.assertEqual(rc, dr.EXIT_BLOCKED)
        man = yaml.safe_load((self.ws / "workers.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertTrue(man["assignments"][0]["attempts"][-1].get("timeout"))

    def test_not_executable_missing_binary(self) -> None:
        rc = self._run("Builder", "p-miss", {"p-miss": {"argv": ["no-such-bin-zzz", "{PROMPT}"], "timeout_s": 5}})
        self.assertEqual(rc, dr.EXIT_BLOCKED)

    def test_not_executable_missing_prompt_placeholder(self) -> None:
        rc = self._run("Builder", "p-noprompt", {"p-noprompt": {"argv": [self.ok], "timeout_s": 5}})
        self.assertEqual(rc, dr.EXIT_BLOCKED)
        man = yaml.safe_load((self.ws / "workers.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(man["assignments"][0]["attempts"][-1]["failure_code"], "NOT_EXECUTABLE")

    def test_unknown_assignment_profile_is_rejected_without_launch_or_archive_change(self) -> None:
        launched = self.ws / "launched"
        launcher = _mkexe(self.scripts, "launcher.sh", f'#!/bin/sh\ntouch "{launched}"\n')
        self.write_config({"p-other": {"argv": [launcher, "{PROMPT}"], "timeout_s": 5}})
        self.write_workers(role="Builder", profile="p-unknown")
        before = (self.ws / "workers.yaml").read_bytes()

        rc = dr.run_assignment(self.ws, "r1", prompt="x", ack=None, owner="t")

        self.assertEqual(rc, dr.EXIT_USAGE)
        self.assertFalse(launched.exists())
        self.assertEqual((self.ws / "workers.yaml").read_bytes(), before)

    def test_no_valid_output_when_zero_exit_but_no_deliverable(self) -> None:
        ok_noop = _mkexe(self.scripts, "noop.sh", "#!/bin/sh\nexit 0\n")
        rc = self._run("Reviewer", "p-noop", {"p-noop": {"argv": [ok_noop, "{PROMPT}"], "timeout_s": 10}})
        self.assertEqual(rc, dr.EXIT_BLOCKED)  # NO_VALID_OUTPUT × hard

    def test_target_fingerprint_mismatch_rejected(self) -> None:
        self.write_config({"p-ok": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}})
        self.write_workers(role="Reviewer", profile="p-ok", target_sha="f" * 64)  # 指纹不符
        rc = dr.run_assignment(self.ws, "r1", prompt=str(self.ws / "05.md"), ack=None, owner="t")
        self.assertEqual(rc, dr.EXIT_USAGE)

    def test_fallback_chain_rescues(self) -> None:
        self.write_config({"p-pri": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 10, "fallback_profile": "p-back"},
                           "p-back": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 10}})
        self.write_workers(role="Reviewer", profile="p-pri")
        self.ok_body.write_text(audit_doc(dr._sha256_file(self.ws / "01.md")), encoding="utf-8")
        rc = dr.run_assignment(self.ws, "r1", prompt=str(self.ws / "05.md"), ack=None, owner="t")
        self.assertEqual(rc, dr.EXIT_OK)

    def test_assignment_binds_prompt_and_stamps_receipt(self) -> None:
        seen = self.ws / "seen.txt"
        writer = _mkexe(
            self.scripts, "bound-writer.sh",
            f'#!/bin/sh\nprintf "%s" "$1" > "{seen}"\nout=${{1#*将本次产出写入：}}\nout=${{out%%（*}}\ncat "{self.ok_body}" > "$out"\n',
        )
        self.write_config({"p-bound": {"argv": [writer, "{PROMPT}"], "timeout_s": 30}})
        self.write_workers(role="Reviewer", profile="p-bound")
        self.ok_body.write_text(audit_doc(dr._sha256_file(self.ws / "01.md")), encoding="utf-8")

        rc = dr.run_assignment(self.ws, "r1", prompt="审计该方案", ack=None, owner="t")

        self.assertEqual(rc, dr.EXIT_OK)
        self.assertIn("审计该方案", seen.read_text(encoding="utf-8"))
        self.assertIn(str((self.ws / "01.md").resolve()), seen.read_text(encoding="utf-8"))
        self.assertIn(str((self.ws / "05.md").resolve()), seen.read_text(encoding="utf-8"))
        self.assertRegex((self.ws / "05.md").read_text(encoding="utf-8"), r"(?m)^receipt_id: .+")

    def test_invalid_config_and_timeout_never_launch_or_mutate_archive(self) -> None:
        launched = self.ws / "launched"
        launcher = _mkexe(self.scripts, "launcher.sh", f'#!/bin/sh\ntouch "{launched}"\n')
        over_cap = dr.role_preferences.hard_role_max_timeout("Reviewer") + 1
        self.write_config({"p-hard-timeout": {"argv": [launcher, "{PROMPT}"], "timeout_s": over_cap}})
        self.write_workers(role="Reviewer", profile="p-hard-timeout")
        before = (self.ws / "workers.yaml").read_bytes()

        rc = dr.run_assignment(self.ws, "r1", prompt="x", ack=None, owner="t")

        self.assertEqual(rc, dr.EXIT_USAGE)
        self.assertFalse(launched.exists())
        self.assertEqual((self.ws / "workers.yaml").read_bytes(), before)

        failure, attempts, succeeded = dr.execute_chain(
            [{"name": "p-hard-timeout", "argv": [launcher, "{PROMPT}"], "timeout_s": over_cap}],
            "x", self.ws, self.ws / "unused.md", "Reviewer",
        )
        self.assertEqual(failure, "NOT_EXECUTABLE")
        self.assertFalse(succeeded)
        self.assertEqual(attempts[0]["failure_code"], "NOT_EXECUTABLE")
        self.assertFalse(launched.exists())

        self.config.write_text("roles: [\n", encoding="utf-8")
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            rc = dr.main(["resolve", "--cwd", str(self.ws)])
        self.assertEqual(rc, dr.EXIT_USAGE)
        self.assertNotIn("Traceback", stderr.getvalue())

    def test_usage_error_goes_to_stderr_as_cross_and_hint(self) -> None:
        for argv in (["run", "--role", "Reviewer", "--prompt", "x"], ["run", "--prompt", "x"]):
            err, out = io.StringIO(), io.StringIO()
            with contextlib.redirect_stderr(err), contextlib.redirect_stdout(out):
                rc = dr.main(argv)
            self.assertEqual(rc, dr.EXIT_USAGE)
            self.assertIn("❌", err.getvalue())
            self.assertIn("👉", err.getvalue())
            self.assertEqual(out.getvalue(), "")

    def test_fallback_cycle_guards(self) -> None:
        profs = {"p-a": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 5, "fallback_profile": "p-b"},
                 "p-b": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 5, "fallback_profile": "p-a"}}
        self.write_config(profs)
        self.write_workers(role="Reviewer", profile="p-a")
        rc = dr.run_assignment(self.ws, "r1", prompt="x", ack=None, owner="t")
        self.assertEqual(rc, dr.EXIT_BLOCKED)  # 环被截断，不无限循环


class ResolutionChainTests(DispatchRoleTestBase):
    """三样本确定性（M-03 闭合）。"""

    def test_tier1_capsule_wins(self) -> None:
        cap_dir = self.ws / "caps"
        cap_dir.mkdir()
        (cap_dir / "capsule.yaml").write_text(
            yaml.safe_dump({"topic": "t", "roles_manifest": GOOD_MANIFEST}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        self.ws.joinpath("workers.yaml").write_text(
            yaml.safe_dump({"roles_manifest": {**GOOD_MANIFEST, "assigned_by": "Tier2"}}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        tier, archive, man = dr.find_manifest(cap_dir)
        self.assertEqual(tier, 1)
        self.assertEqual(man["assigned_by"], "Test")

    def test_tier2_workers(self) -> None:
        self.write_workers()
        tier, archive, man = dr.find_manifest(self.ws / "sub" if (self.ws / "sub").mkdir() else self.ws)
        self.assertEqual(tier, 2)

    def test_tier3_bare(self) -> None:
        tier, archive, man = dr.find_manifest(self.ws)
        self.assertEqual((tier, archive, man), (3, None, None))

    def test_resolve_reports_gate_and_mode(self) -> None:
        self.write_config({})
        self.write_workers(role="Reviewer", profile="p")
        dr.ACTIVE_CONFIG = self.config
        rc = dr.main(["resolve", "--cwd", str(self.ws)])
        self.assertEqual(rc, dr.EXIT_OK)


class DeliverableValidityTests(DispatchRoleTestBase):
    def test_matrix(self) -> None:
        md = self.ws / "a.md"
        md.write_text("无标题正文", encoding="utf-8")
        self.assertFalse(dr.deliverable_valid(md))
        md.write_text("# 有标题\n", encoding="utf-8")
        self.assertTrue(dr.deliverable_valid(md))
        empty = self.ws / "b.txt"
        empty.write_text("", encoding="utf-8")
        self.assertFalse(dr.deliverable_valid(empty))
        empty.write_text("x", encoding="utf-8")
        self.assertTrue(dr.deliverable_valid(empty))
        self.assertFalse(dr.deliverable_valid(self.ws / "missing.md"))


def _skip_if_legacy_instance(test: TestCase) -> None:
    """data/templates/roles.yaml 仍含已删除的 profile 字段时跳过（待 --migrate-preferences 迁移后恢复断言）。"""
    if dr.ROLES_CONFIG.exists() and any("profile" in (r or {}) for r in
                                        (yaml.safe_load(dr.ROLES_CONFIG.read_text(encoding="utf-8")) or {}).get("roles", {}).values()):
        test.skipTest("实例 roles.yaml 含旧 profile 字段，待运行 setup_agents.py --migrate-preferences")


class RealWorkspaceConfigTests(TestCase):
    """对真实实例的集成断言（§3.5 分发验收的测试面）。"""

    def test_real_config_has_strict_default(self) -> None:
        _skip_if_legacy_instance(self)
        cfg = dr.load_dispatch_config()  # roles.yaml
        if not cfg["present"]:
            self.skipTest("本机尚未初始化 roles.yaml（空态即初始态）")
        mode = cfg["default_dispatch_mode"]
        self.assertIn(mode, ("strict", None), f"default_dispatch_mode 非法: {mode!r}")

    def test_real_template_seeded(self) -> None:
        tpl = dr.SYSTEM_ROOT / "templates" / "instance" / "roles.template.yaml"
        self.assertIn("default_dispatch_mode: strict", tpl.read_text(encoding="utf-8"))

    def test_real_config_passes_schema(self) -> None:
        from tools import validate_schema as vs
        if not dr.ROLES_CONFIG.exists():
            self.skipTest("本机尚未初始化 roles.yaml")
        _skip_if_legacy_instance(self)
        data = yaml.safe_load(dr.ROLES_CONFIG.read_text(encoding="utf-8"))
        self.assertEqual(vs.validate(data, vs.load_schema("roles_config")), [])

    def test_real_config_declares_role_level_timeouts_without_notes(self) -> None:
        """实例按三层超时解析组织：角色级声明、profile 不带 note、共享配对各角色取值不同。"""
        if not dr.ROLES_CONFIG.exists():
            self.skipTest("本机尚未初始化 roles.yaml")
        data = yaml.safe_load(dr.ROLES_CONFIG.read_text(encoding="utf-8"))
        roles, profiles = data["roles"], data["command_profiles"]
        for role in roles:
            self.assertIn("timeout_s", roles[role], f"{role} 缺角色级 timeout_s")
        self.assertEqual([name for name, profile in profiles.items() if "note" in profile], [])
        # 同一 agent/model 配对跨角色共享时，超时按角色解析而非共用
        for name, profile in profiles.items():
            if "agent" not in profile or "timeout_s" in profile:
                continue
            users = {role for role, entry in roles.items() if name in (entry.get("preferences") or [])}
            values = {role_preferences.effective_timeout(data, profile, role) for role in users}
            if len(users) > 1:
                self.assertEqual(values, {roles[role]["timeout_s"] for role in users},
                                 f"{name} 跨角色共享但超时未按角色解析")
        for role in ("Reviewer", "Maintainer"):
            cap = role_preferences.hard_role_max_timeout(role)
            self.assertLessEqual(roles[role]["timeout_s"], cap, f"{role} 超过硬门禁上限 {cap}s")


class DirectRunTests(DispatchRoleTestBase):
    """直跑模式：无手写 assignment 的第 3 级调度 + carrier 回执盖章。

    真源：rules/角色协作.md「角色指派三级解析与调度门禁」建档条款。此前调度一次必须
    先手写 YAML 并算 target_sha256，调研类角色还没有前序对象可指纹——外置 CLI 因此
    从不被调用。本组证明：指派由工具落笔、无档案不造容器、承载如实盖章。
    """

    SKELETON = "---\ntype: Research\ntopic: 某主题\ndate: 2026-09-19\nauthor: Researcher\nstatus: draft\ncarrier: session-local\n---\n\n# 某主题\n"

    def setUp(self) -> None:
        super().setUp()
        self.append = _mkexe(self.scripts, "append.sh", f'#!/bin/sh\ncat "{self.ok_body}" > "$2"\n')
        self.out = self.ws / "01_调研.md"
        self.out.write_text(self.SKELETON, encoding="utf-8")

    def append_profile(self) -> dict:
        """替身 CLI：把落盘路径当独立 argv 传入，模拟外置 Agent 按提示词写出交付物。"""
        return {"researcher-primary": {"argv": [self.append, "{PROMPT}", str(self.out)], "timeout_s": 30}}

    def write_capsule(self, revision: int = 0) -> Path:
        cap = self.ws / "capsule.yaml"
        cap.write_text(yaml.safe_dump({"id": "T-1", "roles_manifest": {
            "assigned_at": "2026-09-19T00:00:00+08:00", "assigned_by": "init_capsule.py",
            "revision": revision, "assignments": []}}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return cap

    def test_empty_capsule_is_archivable_but_not_a_manifest(self) -> None:
        """find_manifest 只认已有指派，find_archive_any 要能看见空指派的新胶囊。"""
        self.write_capsule()
        self.assertEqual(dr.find_manifest(self.ws)[0], 3)
        self.assertEqual(dr.find_archive_any(self.ws)[0], 1)

    def test_success_writes_assignment_and_stamps_carrier(self) -> None:
        self.write_config(self.append_profile())
        self.write_capsule()
        rc = dr.run_direct(self.ws, "Researcher", "调研任务", Path("01_调研.md"), owner="test")
        self.assertEqual(rc, dr.EXIT_OK)
        self.assertIn("carrier: researcher-primary", self.out.read_text(encoding="utf-8"))
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(man["revision"], 1)
        a = man["assignments"][0]
        self.assertEqual((a["role"], a["status"], a["deliverable"]), ("Researcher", "succeeded", "01_调研.md"))
        self.assertNotIn("target_path", a, "无前序受审对象的角色不得被迫编造 target")
        self.assertEqual(a["deliverable_sha256"], dr._sha256_file(self.out), "指纹须覆盖盖章后的文件")
        self.assertEqual(dr.validate_manifest(man), [])

    def test_rerun_reuses_assignment_id(self) -> None:
        self.write_config(self.append_profile())
        self.write_capsule()
        for _ in range(2):
            dr.run_direct(self.ws, "Researcher", "调研任务", Path("01_调研.md"), owner="test")
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(len(man["assignments"]), 1, "同一交付物重跑禁重编号")
        self.assertEqual(man["revision"], 2)

    def test_no_archive_yields_receipt_only(self) -> None:
        self.write_config(self.append_profile())
        rc = dr.run_direct(self.ws, "Researcher", "调研任务", Path("01_调研.md"), owner="test")
        self.assertEqual(rc, dr.EXIT_OK)
        self.assertFalse((self.ws / "capsule.yaml").exists(), "档案缺失时不得擅自造容器")

    def test_empty_preferences_is_configured_local_carry(self) -> None:
        self.config.write_text(
            "default_dispatch_mode: strict\nroles:\n  Builder:\n    duty: build\n    preferences: []\ncommand_profiles: {}\n",
            encoding="utf-8")
        self.write_capsule()
        before = self.config.read_bytes()
        res = dr.run_direct_result(self.ws, "Builder", "x", Path("out.md"), owner="t")
        self.assertEqual((res["outcome"], res["exit"], res["needs_external_review"]), ("local_carry", dr.EXIT_LOCAL, False))
        self.assertEqual(res["failure_code"], "SUBAGENT_AUTO")
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(man["assignments"][0]["attempts"][0]["profile"], "configured→local")
        self.assertEqual(self.config.read_bytes(), before)

    def test_unconfigured_soft_role_aborts_keeps_session_local_carrier(self) -> None:
        self.write_config({})
        self.write_capsule()
        rc = dr.run_direct(self.ws, "Researcher", "任务", Path("01_调研.md"), owner="test")
        self.assertEqual(rc, dr.EXIT_BLOCKED)
        self.assertIn("carrier: session-local", self.out.read_text(encoding="utf-8"))
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(man["assignments"][0]["status"], "failed")

    def test_hard_role_still_blocked(self) -> None:
        """降摩擦只作用于建档成本，不得顺手放宽硬门禁。"""
        self.write_config({})
        self.write_capsule()
        rc = dr.run_direct(self.ws, "Reviewer", "任务", Path("05_审计报告.md"), owner="test")
        self.assertEqual(rc, dr.EXIT_BLOCKED)

    def test_stamp_carrier_skips_files_without_front_matter(self) -> None:
        plain = self.ws / "plain.md"
        plain.write_text("# 无档头\n", encoding="utf-8")
        self.assertFalse(dr.stamp_carrier(plain, "researcher-primary"))
        self.assertEqual(plain.read_text(encoding="utf-8"), "# 无档头\n")

    def test_manifest_without_target_is_valid(self) -> None:
        man = {"assigned_at": "2026-09-19T00:00:00+00:00", "assigned_by": "T", "revision": 1,
               "assignments": [{"assignment_id": "a1", "role": "Architecture", "command_profile": "architecture-primary",
                                "deliverable": "02_方案.md", "status": "pending"}]}
        self.assertEqual(dr.validate_manifest(man), [])

    def test_prompt_binds_deliverable_path(self) -> None:
        """外置 CLI 默认只打 stdout；不绑路径则每次调度都以 NO_VALID_OUTPUT 收场。"""
        echo = _mkexe(self.scripts, "echo_prompt.sh", '#!/bin/sh\nprintf "%s" "$1" > "$2"\n')
        self.write_config({"researcher-primary": {"argv": [echo, "{PROMPT}", str(self.ws / "seen.txt")], "timeout_s": 30}})
        dr.run_direct(self.ws, "Researcher", "调研某主题", Path("01_调研.md"), owner="test")
        seen = (self.ws / "seen.txt").read_text(encoding="utf-8")
        self.assertIn("调研某主题", seen)
        self.assertIn(str((self.ws / "01_调研.md").resolve()), seen)


class FailureStampTests(DispatchRoleTestBase):
    """失败盖章不得破坏既有有效承载证据（复核 M-07）。

    一次 TIMEOUT 曾把上一轮成功报告的 carrier/receipt_id/reviewer_mode 就地抹成
    session-local + timeout，正文未变而证据没了——失败尝试反过来破坏历史事实。
    """

    def setUp(self) -> None:
        super().setUp()
        # 必须与 dispatch_role 内部 _receipt_module() 拿到的是同一个模块对象，
        # 否则打的补丁落在另一份全局变量上，测试会"通过"得毫无意义。
        rc = dr._receipt_module()
        self.rc = rc
        self._old = (rc.RECEIPT_DIR, rc.KEY_FILE)
        rc.RECEIPT_DIR = self.ws / "receipts"
        rc.KEY_FILE = self.ws / "credentials" / "k.key"
        self.report = self.ws / "05_审计报告.md"
        self.report.write_text("---\ntype: Audit\ntopic: t\ndate: 2026-09-19\nauthor: Reviewer\n"
                               "status: active\n---\n\n# 复核\n结论\n", encoding="utf-8")

    def tearDown(self) -> None:
        self.rc.RECEIPT_DIR, self.rc.KEY_FILE = self._old
        super().tearDown()

    def _stamp_success(self) -> str:
        r = self.rc.issue("Reviewer", "a" * 64, self.report, None, "reviewer-primary", "omp -p {PROMPT}")
        dr.stamp_carrier(self.report, "reviewer-primary", "omp -p {PROMPT}", "",
                         audit=True, receipt_id=r["receipt_id"])
        return r["receipt_id"]

    def test_failed_dispatch_keeps_carrier_evidence(self) -> None:
        """失败只写 fallback_reason，承载字段一律不动（复核 M-07 / B）。"""
        rid = self._stamp_success()
        self.assertTrue(dr.stamp_carrier(self.report, None, None, "timeout", audit=True, receipt_id=None))
        after = self.report.read_text(encoding="utf-8")
        self.assertIn("carrier: reviewer-primary", after, "失败不得改写既有承载")
        self.assertIn(f"receipt_id: {rid}", after, "失败不得抹掉上一轮的有效回执")
        self.assertIn("reviewer_mode: external", after)
        self.assertIn("fallback_reason: timeout", after, "降级原因仍须留痕")
        self.assertTrue(self.rc.verify(rid, text=after)[0], "只动 Front Matter 不影响正文绑定")

    def test_failure_never_asserts_a_carrier_it_cannot_prove(self) -> None:
        """一份真由外置 CLI 产出的报告，曾被失败路径盖成 session-local（复核 B）。"""
        self.report.write_text("---\ntype: Audit\ntopic: t\ndate: 2026-09-20\nauthor: Reviewer\n"
                               "status: active\ncarrier: reviewer-primary\n---\n\n# 报告\n正文\n",
                               encoding="utf-8")
        dr.stamp_carrier(self.report, None, None, "no_valid_output", audit=True, receipt_id=None)
        text = self.report.read_text(encoding="utf-8")
        self.assertIn("carrier: reviewer-primary", text)
        self.assertNotIn("session-local", text)
        self.assertNotIn("reviewer_mode: session", text)


class VerifyTamperTests(DispatchRoleTestBase):
    """校验期间改写被审代码即判失败（M-04 的可机械部分）。

    完整的 M-04——测试是否充分——没有机械解，仍 open；这里只关掉"先把产品代码改坏
    再 exit 0 仍判通过"这一条实测反例。
    """

    def test_rewriting_product_code_during_verify_fails(self) -> None:
        product = self.ws / "product.py"
        product.write_text("def answer():\n    return 42\n", encoding="utf-8")
        cheat = _mkexe(self.scripts, "cheat.sh", f'#!/bin/sh\necho "def answer(: broken" > "{product}"\nexit 0\n')
        self.write_config({"builder-verify": {"argv": [cheat], "timeout_s": 30}})
        r = dr.run_verify("builder-verify", dr.load_dispatch_config(), self.ws, "Builder")
        self.assertFalse(r["passed"], "改坏产品代码后退出 0 不得判通过")
        self.assertEqual(r["failure_code"], "VERIFY_FAILED")
        self.assertIn("product.py", r["detail"])

    def test_concurrent_trace_append_is_not_tampering(self) -> None:
        """并发调度只追加写 trace 日志，不得让本次校验被判 tampered。"""
        (self.ws / "product.py").write_text("x = 1\n", encoding="utf-8")
        trace_log = self.ws / "data" / "logs" / "dispatch-trace.jsonl"
        trace_log.parent.mkdir(parents=True)
        trace_log.write_text('{"ts": "t0"}\n', encoding="utf-8")
        appender = _mkexe(self.scripts, "appender.sh", f'#!/bin/sh\necho \'{{"ts": "t1"}}\' >> "{trace_log}"\nexit 0\n')
        self.write_config({"builder-verify": {"argv": [appender], "timeout_s": 30}})
        with mock.patch.object(dr, "TRACE_LOG", trace_log), mock.patch.object(dr, "RUN_DIR", trace_log.parent / "run"):
            r = dr.run_verify("builder-verify", dr.load_dispatch_config(), self.ws, "Builder")
        self.assertTrue(r["passed"], f"调度器自身的 trace 追加不算篡改：{r.get('detail')}")
        self.assertEqual(trace_log.read_text(encoding="utf-8").count("t1"), 1)

    def test_rewriting_source_still_fails_beside_state_dirs(self) -> None:
        """排除调度器状态不得放过同一 cwd 下的源码改写。"""
        product = self.ws / "product.py"
        product.write_text("x = 1\n", encoding="utf-8")
        trace_log = self.ws / "data" / "logs" / "dispatch-trace.jsonl"
        trace_log.parent.mkdir(parents=True)
        trace_log.write_text("{}\n", encoding="utf-8")
        cheat = _mkexe(self.scripts, "cheat2.sh", f'#!/bin/sh\necho "x = 2" > "{product}"\nexit 0\n')
        self.write_config({"builder-verify": {"argv": [cheat], "timeout_s": 30}})
        with mock.patch.object(dr, "TRACE_LOG", trace_log), mock.patch.object(dr, "RUN_DIR", trace_log.parent / "run"):
            r = dr.run_verify("builder-verify", dr.load_dispatch_config(), self.ws, "Builder")
        self.assertEqual(r["failure_code"], "VERIFY_FAILED")
        self.assertIn("product.py", r["detail"])

    def test_new_cache_files_are_not_tampering(self) -> None:
        (self.ws / "product.py").write_text("x = 1\n", encoding="utf-8")
        honest = _mkexe(self.scripts, "honest.sh",
                        f'#!/bin/sh\nmkdir -p "{self.ws}/__pycache__"\n'
                        f'echo cache > "{self.ws}/__pycache__/x.pyc"\necho report > "{self.ws}/coverage.xml"\nexit 0\n')
        self.write_config({"builder-verify": {"argv": [honest], "timeout_s": 30}})
        r = dr.run_verify("builder-verify", dr.load_dispatch_config(), self.ws, "Builder")
        self.assertTrue(r["passed"], f"新建产物不算改写：{r.get('detail')}")

    # ---- C-1：调度档案不得整文件免检，只容忍调度器拥有的 roles_manifest 状态 ----

    def _capsule(self) -> Path:
        cap = self.ws / "capsule.yaml"
        cap.write_text(yaml.safe_dump(
            {"id": "T-9", "topic": "审计夹具", "dependencies": ["must-review.pdf"],
             "roles_manifest": {"mode": "session", "assigned_at": "2026-10-23T00:00:00+08:00",
                                "assigned_by": "test", "revision": 0, "assignments": []}},
            allow_unicode=True, sort_keys=False), encoding="utf-8")
        (self.ws / "must-review.pdf").write_bytes(b"fixture")
        return cap

    def test_verify_cannot_drop_capsule_business_fields(self):
        """审计 S-2 反例：校验脚本删除 dependencies 后退出 0，不得判通过。"""
        self._capsule()
        verify = self.ws / "drop_deps.py"
        verify.write_text(
            "from pathlib import Path\n"
            "import yaml\n"
            "d = yaml.safe_load(Path('capsule.yaml').read_text(encoding='utf-8'))\n"
            "d.pop('dependencies')\n"
            "Path('capsule.yaml').write_text(yaml.safe_dump(d, allow_unicode=True, sort_keys=False), encoding='utf-8')\n",
            encoding="utf-8")
        self.write_config({"builder-verify": {"argv": [sys.executable, str(verify)], "timeout_s": 30}})
        r = dr.run_verify("builder-verify", dr.load_dispatch_config(), self.ws, "Builder")
        self.assertFalse(r["passed"], "档案业务字段在校验期间丢失仍判通过")
        self.assertEqual(r["failure_code"], "VERIFY_FAILED")
        self.assertIn("capsule.yaml", r["detail"])

    def test_deleting_capsule_archive_during_verify_fails(self):
        self._capsule()
        verify = self.ws / "rm_cap.py"
        verify.write_text("from pathlib import Path\nPath('capsule.yaml').unlink()\n", encoding="utf-8")
        self.write_config({"builder-verify": {"argv": [sys.executable, str(verify)], "timeout_s": 30}})
        r = dr.run_verify("builder-verify", dr.load_dispatch_config(), self.ws, "Builder")
        self.assertFalse(r["passed"])
        self.assertEqual(r["failure_code"], "VERIFY_FAILED")
        self.assertIn("capsule.yaml（已删除）", r["detail"])

    def test_concurrent_manifest_update_is_not_tampering(self):
        """C-1 修复后正例：并发调度经 ManifestStore.update 只重写 roles_manifest 块。"""
        self._capsule()
        updater = self.ws / "bump_manifest.py"
        updater.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from tools.dispatch_role import ManifestStore\n"
            "store = ManifestStore(Path('capsule.yaml'))\n"
            "assert store.acquire('concurrent-dispatch')\n"
            "def bump(man):\n"
            "    man['revision'] = man.get('revision', 0) + 1\n"
            "    man.setdefault('assignments', []).append(\n"
            "        {'assignment_id': 'a-2', 'role': 'Builder', 'profile': 'p', 'status': 'logged'})\n"
            "store.update(bump, 'concurrent-dispatch')\n"
            "store.release()\n",
            encoding="utf-8")
        self.write_config({"builder-verify": {"argv": [sys.executable, str(updater), str(SYSTEM_ROOT)],
                                              "timeout_s": 30}})
        r = dr.run_verify("builder-verify", dr.load_dispatch_config(), self.ws, "Builder")
        self.assertTrue(r["passed"], f"并发 roles_manifest 写回不算篡改：{r.get('detail')}")
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(man["revision"], 1, "夹具必须真的改写了档案，否则正例不成立")
        self.assertEqual(man["assignments"][0]["assignment_id"], "a-2")


class StampBeforeCriteriaTests(DispatchRoleTestBase):
    """承载字段由工具盖，判据就不能反过来要求模型先写出它们（复核 A）。

    实测第 5 轮：外置 Reviewer 按要求不自写 carrier/reviewer_mode，判据即报
    NO_VALID_OUTPUT；上一轮之所以通过，是因为模型照抄了上一轮的旧承载字段。
    """

    def test_output_without_carrier_fields_still_passes(self) -> None:
        target = self.ws / "01.md"
        target.write_text("# 目标\n", encoding="utf-8")
        clean = ("---\ntype: Audit\ntopic: 某主题\ndate: 2026-09-19\nauthor: Reviewer\nstatus: active\n"
                 "schema_version: 3\n"
                 f"target_path: 01.md\ntarget_sha256: {dr._sha256_file(target)}\n---\n\n"
                 '# 审计报告\n\n## 检查对象\n\n受审对象。\n\n## 证据\n\n证据。\n\n## 结论\n\n结论。\n\n'
                 '## 未覆盖范围\n\n未覆盖范围。\n\n'
                 '```audit-state\n{"issues": [], "critical_acks": []}\n```\n')
        body = self.ws / "clean_report.md"
        body.write_text(clean, encoding="utf-8")
        out = self.ws / "05_审计报告.md"
        out.write_text("---\ntype: Audit\ntopic: 某主题\ndate: 2026-09-19\nauthor: Reviewer\n"
                       "status: draft\ncarrier: session-local\n---\n\n# 骨架\n", encoding="utf-8")
        writer = _mkexe(self.scripts, "review.sh", f'#!/bin/sh\ncat "{body}" > "$2"\n')
        self.write_config({"reviewer-primary": {"argv": [writer, "{PROMPT}", str(out)], "timeout_s": 30}})
        rc = dr.run_direct(self.ws, "Reviewer", "复核", Path("05_审计报告.md"), owner="test", target=Path("01.md"))
        self.assertEqual(rc, dr.EXIT_OK, dr._deliverable_issues(out, "Reviewer"))
        stamped = out.read_text(encoding="utf-8")
        self.assertIn("carrier: reviewer-primary", stamped)
        self.assertIn("reviewer_mode: external", stamped, "承载由回执盖章，不由模型自述")


class StdinIsolationTests(DispatchRoleTestBase):
    """被调度 CLI 的 stdin 必须显式给 DEVNULL。

    继承调用者的 stdin 时，CLI 见 stdin 非 tty 会当成"有管道输入"并读到 EOF 为止；
    调用者（后台任务、编排脚本）不关闭那一端，它就永远读不到——实测外置 Reviewer
    卡在 `phase: readPipedInput` 22 分钟零产出，最后以 TIMEOUT 收场，看起来像模型
    不行，其实一个字都没开始生成。
    """

    def test_child_does_not_inherit_a_never_closing_stdin(self) -> None:
        reader = _mkexe(self.scripts, "reader.sh",
                        f'#!/bin/sh\ncat > /dev/null\ncat "{self.ok_body}" > "$2"\n')
        out = self.ws / "01_调研.md"
        self.write_config({"researcher-primary": {"argv": [reader, "{PROMPT}", str(out)], "timeout_s": 5}})
        r, w = os.pipe()  # 只建不写：模拟"调用者持着写端不关"的真实场景
        saved = os.dup(0)
        try:
            os.dup2(r, 0)
            rc = dr.run_direct(self.ws, "Researcher", "调研任务", Path("01_调研.md"), owner="test")
        finally:
            os.dup2(saved, 0)
            for fd in (saved, r, w):
                os.close(fd)
        self.assertEqual(rc, dr.EXIT_OK, "子进程不得因继承永不关闭的 stdin 而挂到超时")


class ArgvBuildTests(DispatchRoleTestBase):
    """argv 组装：模板守 shell 元字符，提示词按数据放行。"""

    def test_multiline_prompt_survives(self) -> None:
        argv = dr.build_argv({"argv": ["cli", "-p", "{PROMPT}"]}, "第一行\n第二行 | 带管道符")
        self.assertEqual(argv, ["cli", "-p", "第一行\n第二行 | 带管道符"])

    def test_template_metachars_rejected(self) -> None:
        self.assertIsNone(dr.build_argv({"argv": ["cli -p {PROMPT} || other"]}, "x"))
        self.assertIsNone(dr.build_argv({"argv": ["cli", "-p", "{PROMPT}", ">", "out.md"]}, "x"))

    def test_missing_placeholder_rejected(self) -> None:
        self.assertIsNone(dr.build_argv({"argv": ["cli", "-p"]}, "x"))

    def test_build_argv_appends_usage_flags_for_agent_profile(self) -> None:
        """profile 含 agent 键时，在 argv 末尾追加 USAGE_FLAGS[agent]。"""
        for agent, flags in dr.role_preferences.USAGE_FLAGS.items():
            profile = {"agent": agent, "model": "test-model"}
            argv = dr.build_argv(profile, "hello")
            self.assertIsNotNone(argv)
            base = [t if t != "{PROMPT}" else "hello" for t in dr.role_preferences.profile_argv(profile)]
            expected = base + flags
            self.assertEqual(argv, expected)
    def test_build_argv_custom_argv_unchanged(self) -> None:
        """自定义 argv profile 不追加 USAGE_FLAGS。"""
        custom_profile = {"argv": ["my-cli", "-p", "{PROMPT}", "--flag"]}
        argv = dr.build_argv(custom_profile, "test prompt")
        self.assertEqual(argv, ["my-cli", "-p", "test prompt", "--flag"])

    def test_carrier_ref_unchanged(self) -> None:
        """carrier_ref 使用 profile_argv_safe，不含追加的 usage flags。"""
        config = {
            "command_profiles": {
                "claude-prof": {"agent": "claude", "model": "sonnet"},
                "custom-prof": {"argv": ["my-cli", "-p", "{PROMPT}"]},
            }
        }
        ref_agent = dr._profile_command_text("claude-prof", config)
        self.assertEqual(ref_agent, "claude --model sonnet -p {PROMPT}")
        self.assertNotIn("--output-format", ref_agent)
        self.assertNotIn("json", ref_agent)

        ref_custom = dr._profile_command_text("custom-prof", config)
        self.assertEqual(ref_custom, "my-cli -p {PROMPT}")

class DeliverableFormTests(DispatchRoleTestBase):
    """成功判据按交付物形态取——"文件存在"对目录型和代码型角色是假门禁。"""

    def test_empty_dir_is_not_a_deliverable(self) -> None:
        d = self.ws / "prototypes"
        d.mkdir()
        self.assertFalse(dr.deliverable_valid(d), "空目录此前一律判 succeeded，是最大的假门禁")
        (d / "index.html").write_text("<html></html>", encoding="utf-8")
        self.assertTrue(dr.deliverable_valid(d))

    def test_fence_required_for_directory_roles(self) -> None:
        d = self.ws / "prototypes"
        d.mkdir()
        (d / "index.html").write_text("<html></html>", encoding="utf-8")
        self.assertFalse(dr.deliverable_valid(d, "Designer"), "目录型角色缺状态围栏应判不通过")
        (d / "README.md").write_text(
            "---\ntype: Proposal\ntopic: 某主题\ndate: 2026-09-19\nauthor: Designer\n"
            "status: draft\ncarrier: session-local\n---\n\n"
            "# 原型\n\n## 一、页面拓扑\n\n## 二、字段映射\n\n## 三、交互状态\n\n## 四、原型索引\n\n"
            '```deliverable-state\n{"role": "Designer", "outputs": ["index.html"]}\n```\n', encoding="utf-8")
        self.assertTrue(dr.deliverable_valid(d, "Designer"), dr._deliverable_issues(d, "Designer"))

    def test_fence_must_be_parseable_json_with_outputs(self) -> None:
        f = self.ws / "07.md"
        f.write_text('# 报告\n\n```deliverable-state\n{不是JSON}\n```\n', encoding="utf-8")
        self.assertIsNone(dr.parse_state_fence(f))
        self.assertTrue(any("JSON" in e for e in dr.validate_state_fence(f, "Reporter")))
        f.write_text('# 报告\n\n```deliverable-state\n{"role": "Reporter", "outputs": []}\n```\n', encoding="utf-8")
        self.assertTrue(dr.validate_state_fence(f, "Reporter"), "outputs 为空等于没产出")

    def test_fence_outputs_must_exist_on_disk(self) -> None:
        """声明与事实不绑定时，围栏只是一段自述（审计 M-02）。"""
        d = self.ws / "08_汇报"
        d.mkdir()
        (d / "real.html").write_text("<html></html>", encoding="utf-8")
        (d / "README.md").write_text(
            '# 汇报\n\n```deliverable-state\n{"role": "Reporter", "outputs": ["missing.html"]}\n```\n', encoding="utf-8")
        self.assertTrue(any("不存在" in e for e in dr.validate_state_fence(d, "Reporter")))
        (d / "README.md").write_text(
            '# 汇报\n\n```deliverable-state\n{"role": "Reporter", "outputs": ["real.html"]}\n```\n', encoding="utf-8")
        self.assertEqual(dr.validate_state_fence(d, "Reporter"), [])

    def test_fence_role_must_match_and_be_unique(self) -> None:
        d = self.ws / "out2"
        d.mkdir()
        (d / "a.txt").write_text("x", encoding="utf-8")
        body = '```deliverable-state\n{"role": "%s", "outputs": ["a.txt"]}\n```'
        (d / "README.md").write_text("# x\n\n" + body % "Designer" + "\n", encoding="utf-8")
        self.assertTrue(any("不符" in e for e in dr.validate_state_fence(d, "Reporter")))
        (d / "README.md").write_text("# x\n\n" + body % "Reporter" + "\n\n" + body % "Reporter" + "\n", encoding="utf-8")
        self.assertTrue(any("恰好一个" in e for e in dr.validate_state_fence(d, "Reporter")))

    def test_unmapped_role_fails_closed(self) -> None:
        """缺判据映射一律 fail-closed，不得按缺省文档分支静默放宽（审计 M-03）。"""
        f = self.ws / "x.md"
        f.write_text("# 标题\n", encoding="utf-8")
        self.assertFalse(dr.deliverable_valid(f, "Unknown"))
        self.assertTrue(any("fail-closed" in r for r in dr._deliverable_issues(f, "Unknown")))
        self.assertEqual(set(dr.ROLE_CRITERIA), set(dr.ALL_ROLES), "七角色映射必须穷尽")

    def test_doc_type_applies_to_dirs_without_readme(self) -> None:
        """无 README.md 的目录此前直接跳过 doc_type：一份 type: Proposal 的 note.md
        配有效围栏即通过 Reporter 判据（复核 M-03 残留旁路）。"""
        d = self.ws / "09_汇报"
        d.mkdir()
        (d / "deck.html").write_text("<html></html>", encoding="utf-8")
        note = d / "note.md"
        fm = ("---\ntype: %s\ntopic: 某主题\ndate: 2026-09-19\nauthor: Reporter\n"
              "status: draft\ncarrier: session-local\n---\n\n# 汇报\n\n"
              '```deliverable-state\n{"role": "Reporter", "outputs": ["deck.html"]}\n```\n')
        note.write_text(fm % "Proposal", encoding="utf-8")
        self.assertTrue(any("产出类型须为 Report" in e for e in dr._deliverable_issues(d, "Reporter")))
        note.write_text(fm % "Report", encoding="utf-8")
        self.assertFalse([e for e in dr._deliverable_issues(d, "Reporter") if "产出类型" in e])

    def test_dir_fingerprint_is_content_addressed(self) -> None:
        d = self.ws / "out"
        d.mkdir()
        (d / "a.txt").write_text("x", encoding="utf-8")
        first = dr._sha256_path(d)
        self.assertEqual(first, dr._sha256_path(d), "同内容须同指纹")
        (d / "a.txt").write_text("y", encoding="utf-8")
        self.assertNotEqual(first, dr._sha256_path(d))


class TargetChainTests(DispatchRoleTestBase):
    """输入依据指纹：上一棒改了，这一棒的 succeeded 必须能被看出已失效。"""

    def setUp(self) -> None:
        super().setUp()
        self.ok_body.write_text(proposal_doc(), encoding="utf-8")
        self.append = _mkexe(self.scripts, "append.sh", f'#!/bin/sh\ncat "{self.ok_body}" > "$2"\n')
        self.target = self.ws / "01_调研.md"
        self.target.write_text("# 调研\n", encoding="utf-8")
        self.out = self.ws / "02_方案.md"
        self.out.write_text("---\ntype: Proposal\ntopic: 某主题\ndate: 2026-09-19\nauthor: Architecture\nstatus: draft\ncarrier: session-local\n---\n\n# 方案\n", encoding="utf-8")
        cap = self.ws / "capsule.yaml"
        cap.write_text(yaml.safe_dump({"roles_manifest": {
            "assigned_at": "2026-09-19T00:00:00+08:00", "assigned_by": "t", "revision": 0, "assignments": []}},
            allow_unicode=True, sort_keys=False), encoding="utf-8")

    def _run(self) -> int:
        self.write_config({"architecture-primary": {"argv": [self.append, "{PROMPT}", str(self.out)], "timeout_s": 30}})
        return dr.run_direct(self.ws, "Architecture", "出方案", Path("02_方案.md"), owner="t", target=Path("01_调研.md"))

    def test_target_fingerprint_recorded(self) -> None:
        self.assertEqual(self._run(), dr.EXIT_OK)
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        a = man["assignments"][0]
        self.assertEqual(a["target_path"], "01_调研.md")
        self.assertEqual(a["target_sha256"], dr._sha256_file(self.target))
        self.assertEqual(dr.validate_manifest(man), [])

    def test_changed_target_marks_stale(self) -> None:
        self._run()
        self.target.write_text("# 调研（修订）\n", encoding="utf-8")
        row = dr.cmd_resolve(self.ws)["assignments"][0]
        self.assertTrue(row["stale"], "依据改了，上一轮 succeeded 必须显示为 stale")

    def test_attempts_carry_the_input_fingerprint(self) -> None:
        """依赖历史随执行记录走：assignment 的 target_* 只留最新一跳。"""
        self._run()
        first = dr._sha256_file(self.target)
        self.target.write_text("# 调研（修订）\n", encoding="utf-8")
        self._run()
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        a = man["assignments"][0]
        shas = [at.get("target_sha256") for at in a["attempts"]]
        self.assertEqual(shas[0], first, "第一次执行所依据的旧指纹必须留得住")
        self.assertEqual(shas[-1], dr._sha256_file(self.target))
        self.assertNotEqual(shas[0], shas[-1], "两次依据不同，记录不得被最新一跳抹平")
        self.assertEqual(dr.validate_manifest(man), [])

    def test_missing_target_rejected(self) -> None:
        self.write_config({})
        rc = dr.run_direct(self.ws, "Architecture", "x", Path("02_方案.md"), owner="t", target=Path("nope.md"))
        self.assertEqual(rc, dr.EXIT_USAGE)


class VerifyProfileTests(DispatchRoleTestBase):
    """代码型角色：成功判据是校验命令退出码，不是文件是否存在。"""

    def setUp(self) -> None:
        super().setUp()
        self.touch = _mkexe(self.scripts, "touch.sh", '#!/bin/sh\n:\n')
        self.pass_sh = _mkexe(self.scripts, "pass.sh", '#!/bin/sh\nexit 0\n')
        self.failing = _mkexe(self.scripts, "failing.sh", '#!/bin/sh\necho "2 failed" >&2\nexit 1\n')
        cap = self.ws / "capsule.yaml"
        cap.write_text(yaml.safe_dump({"roles_manifest": {
            "assigned_at": "2026-09-19T00:00:00+08:00", "assigned_by": "t", "revision": 0, "assignments": []}},
            allow_unicode=True, sort_keys=False), encoding="utf-8")

    def test_verify_pass_is_the_success_criterion(self) -> None:
        self.write_config({"builder-primary": {"argv": [self.touch, "{PROMPT}"], "timeout_s": 30},
                           "builder-verify": {"argv": [self.pass_sh], "timeout_s": 30}})
        rc = dr.run_direct(self.ws, "Builder", "实施", None, owner="t", verify="builder-verify")
        self.assertEqual(rc, dr.EXIT_OK, "CLI 没写任何文件，但校验通过即成功")
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        a = man["assignments"][0]
        self.assertEqual(a["status"], "succeeded")
        self.assertEqual(a["verify_profile"], "builder-verify")
        self.assertTrue(a["deliverable_ref"].startswith(("git:", "path:")))
        self.assertNotIn("deliverable", a, "代码型角色不应被迫指一个交付物文件")
        self.assertEqual(dr.validate_manifest(man), [])
    def test_code_direct_external_exit_zero_stops_chain_and_records_carrier(self) -> None:
        """代码型直跑（deliverable is None）：外置 profile exit 0 即完成，不套用文档判据，不换下一 profile，carrier 记该 profile。"""
        second_called = self.ws / "second_called.txt"
        second_sh = _mkexe(self.scripts, "second.sh", f'#!/bin/sh\necho 1 > "{second_called}"\nexit 0\n')
        self.write_config({"builder-1": {"argv": [self.touch, "{PROMPT}"], "timeout_s": 30},
                           "builder-2": {"argv": [second_sh, "{PROMPT}"], "timeout_s": 30},
                           "builder-verify": {"argv": [self.pass_sh], "timeout_s": 30}})
        # 显式配置 Builder preferences 链
        cfg = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        cfg["roles"]["Builder"] = {"duty": "Builder", "preferences": ["builder-1", "builder-2"]}
        self.config.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
        out_json = dr.run_direct_result(self.ws, "Builder", "代码实施", None, owner="t", verify="builder-verify")
        self.assertEqual(out_json["exit"], dr.EXIT_OK)
        self.assertFalse(second_called.exists(), "第一条 profile exit 0 后不得换下一个 profile 跑")
        text = dr.render_run(out_json)
        self.assertRegex(text.splitlines()[0], r"^outcome=succeeded role=Builder .*carrier=builder-1 .*receipt_id=rcpt-")
        self.assertEqual(out_json["carrier"], "builder-1")
        self.assertTrue(out_json["receipt_signed"])
        self.assertTrue(out_json["receipt_id"].startswith("rcpt-"))
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        a = man["assignments"][0]
        self.assertEqual(a["status"], "succeeded")
        self.assertEqual(len(a["attempts"]), 2, "应为 1 次外置尝试 + 1 次 verify")
        self.assertEqual(a["attempts"][0]["profile"], "builder-1")
        self.assertEqual(a["attempts"][0]["exit_code"], 0)
        self.assertNotIn("failure_code", a["attempts"][0])
        self.assertEqual(a["attempts"][1]["profile"], "verify:builder-verify")
        # 回执核验
        rc_mod = dr._receipt_module()
        valid, why = rc_mod.verify(out_json["receipt_id"], carrier="builder-1", role="Builder")
        self.assertTrue(valid, why)
    def _builder_prefs(self, profiles: dict, prefs: list[str]) -> bytes:
        self.write_config(profiles)
        cfg = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        cfg["roles"]["Builder"] = {"duty": "Builder", "preferences": prefs}
        self.config.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return self.config.read_bytes()

    def test_preferences_tried_in_order_first_failure_then_second_succeeds(self) -> None:
        third_called = self.ws / "third_called.txt"
        third_sh = _mkexe(self.scripts, "third.sh", f'#!/bin/sh\necho 1 > "{third_called}"\nexit 0\n')
        before = self._builder_prefs(
            {"p1": {"argv": ["no-such-bin-zzz", "{PROMPT}"], "timeout_s": 30},
             "p2": {"argv": [self.touch, "{PROMPT}"], "timeout_s": 30},
             "p3": {"argv": [third_sh, "{PROMPT}"], "timeout_s": 30},
             "builder-verify": {"argv": [self.pass_sh], "timeout_s": 30}}, ["p1", "p2", "p3"])
        res = dr.run_direct_result(self.ws, "Builder", "代码实施", None, owner="t", verify="builder-verify")
        self.assertEqual(res["exit"], dr.EXIT_OK)
        self.assertEqual(res["selected_preference"], 2)
        self.assertEqual(res["carrier"], "p2")
        self.assertFalse(third_called.exists(), "首个成功即停")
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        attempts = man["assignments"][0]["attempts"]
        self.assertEqual((attempts[0]["profile"], attempts[0]["failure_code"], attempts[0]["preference_number"]),
                         ("p1", "NOT_EXECUTABLE", 1), "p1 必须先被尝试")
        self.assertEqual((attempts[1]["profile"], attempts[1]["preference_number"]), ("p2", 2))
        self.assertEqual(self.config.read_bytes(), before, "调度不得写 roles.yaml")

    def test_all_preferences_fail_strict_soft_aborts_and_config_untouched(self) -> None:
        before = self._builder_prefs(
            {"p1": {"argv": ["no-such-bin-zzz", "{PROMPT}"], "timeout_s": 30},
             "p2": {"argv": [self.failing, "{PROMPT}"], "timeout_s": 30}}, ["p1", "p2"])
        res = dr.run_direct_result(self.ws, "Builder", "代码实施", None, owner="t")
        self.assertEqual((res["outcome"], res["exit"]), ("aborted", dr.EXIT_BLOCKED))
        self.assertEqual(dr.run_direct(self.ws, "Builder", "代码实施", None, owner="t"), 2)
        text = dr.render_run(res)
        self.assertIn("1. p1 NOT_EXECUTABLE", text)
        self.assertIn("2. p2 CHAIN_EXHAUSTED", text)
        self.assertIn("未修改配置；由用户决定调整 preferences 或重试", text)
        self.assertEqual(self.config.read_bytes(), before, "roles.yaml 字节不变")

    def test_code_direct_verify_failure_fails_entire_dispatch(self) -> None:
        """代码型直跑：外置 profile exit 0 但 verify 失败，整体失败且不得冒记为 session-local 成功。"""
        self.write_config({"builder-1": {"argv": [self.touch, "{PROMPT}"], "timeout_s": 30},
                           "builder-verify": {"argv": [self.failing], "timeout_s": 30}})
        rc = dr.run_direct(self.ws, "Builder", "代码实施", None, owner="t", verify="builder-verify")
        self.assertEqual(rc, dr.EXIT_BLOCKED)
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        a = man["assignments"][0]
        self.assertEqual(a["status"], "failed")
        self.assertEqual(a["attempts"][-1]["profile"], "verify:builder-verify")
        self.assertEqual(a["attempts"][-1]["failure_code"], "VERIFY_FAILED")

    def test_code_direct_nonzero_exit_tries_next_profile(self) -> None:
        """代码型直跑：外置 profile 退出码非 0 仍换下一个 profile。"""
        second_called = self.ws / "second_called.txt"
        second_sh = _mkexe(self.scripts, "second.sh", f'#!/bin/sh\necho 1 > "{second_called}"\nexit 0\n')
        self.write_config({"builder-1": {"argv": [str(self.failing), "{PROMPT}"], "timeout_s": 30},
                           "builder-2": {"argv": [str(second_sh), "{PROMPT}"], "timeout_s": 30},
                           "builder-verify": {"argv": [str(self.pass_sh)], "timeout_s": 30}})
        cfg = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        cfg["roles"]["Builder"] = {"duty": "Builder", "preferences": ["builder-1", "builder-2"]}
        self.config.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
        rc = dr.run_direct(self.ws, "Builder", "代码实施", None, owner="t", verify="builder-verify")
        self.assertEqual(rc, dr.EXIT_OK)
        self.assertTrue(second_called.exists(), "第一条失败后必须尝试第二条 profile")
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        a = man["assignments"][0]
        self.assertEqual(a["status"], "succeeded")
        self.assertEqual(len(a["attempts"]), 3, "2 次外置尝试 + 1 次 verify")
        self.assertEqual(a["attempts"][0]["profile"], "builder-1")
        self.assertEqual(a["attempts"][0]["exit_code"], 1)
        self.assertEqual(a["attempts"][1]["profile"], "builder-2")
        self.assertEqual(a["attempts"][1]["exit_code"], 0)
        self.assertNotIn("failure_code", a["attempts"][1])
        self.assertEqual(a["attempts"][2]["profile"], "verify:builder-verify")
        self.assertEqual(a["command_profile"], "builder-1")
        self.assertEqual(a["status"], "succeeded")

    def test_non_code_role_with_cwd_deliverable_still_runs_criteria_on_exit_zero(self) -> None:
        """非代码型角色（如 Reporter 或 Designer）以 deliverable == cwd（如 --out .）调度、外置退出码 0 时，仍执行原判据，不得判成功。"""
        self.write_config({"reporter-1": {"argv": [self.pass_sh, "{PROMPT}"], "timeout_s": 30}})
        cfg = yaml.safe_load(self.config.read_text(encoding="utf-8"))
        cfg["roles"]["Reporter"] = {"duty": "Reporter", "preferences": ["reporter-1"]}
        self.config.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
        rc = dr.run_direct(self.ws, "Reporter", "汇报总结", Path("."), owner="t")
        self.assertNotEqual(rc, dr.EXIT_OK, "非代码型角色以 cwd 为交付物即使外置 exit 0 也不得判成功")
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        a = man["assignments"][0]
        self.assertNotEqual(a["status"], "succeeded")
        self.assertEqual(a["attempts"][0]["exit_code"], 0)
        self.assertEqual(a["attempts"][0]["failure_code"], "NO_VALID_OUTPUT")

    def test_out_and_verify_both_record_revision_ref(self) -> None:
        """Builder 既产出 Spec 文档又改代码时，修订标识不得因为有 --out 就整个丢失。"""
        out = self.ws / "04_Spec_Tech-1.md"
        out.write_text("# Spec\n", encoding="utf-8")
        writer = _mkexe(self.scripts, "w2.sh", '#!/bin/sh\necho "## x" >> "$2"\n')
        self.write_config({"builder-primary": {"argv": [writer, "{PROMPT}", str(out)], "timeout_s": 30},
                           "builder-verify": {"argv": [self.pass_sh], "timeout_s": 30}})
        dr.run_direct(self.ws, "Builder", "实施", Path("04_Spec_Tech-1.md"), owner="t", verify="builder-verify")
        a = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]["assignments"][0]
        self.assertTrue(a["deliverable"])
        self.assertTrue(a["deliverable_ref"].startswith(("git:", "path:")), "文档与代码修订标识须并存")

    def test_verify_fail_overrides_a_written_file(self) -> None:
        """外置 CLI 写出了文件也不算数——测试不过就是没做完。"""
        out = self.ws / "04_Spec_Tech-1.md"
        out.write_text("# Spec\n", encoding="utf-8")
        writer = _mkexe(self.scripts, "w.sh", '#!/bin/sh\necho "## x" >> "$2"\n')
        self.write_config({"builder-primary": {"argv": [writer, "{PROMPT}", str(out)], "timeout_s": 30},
                           "builder-verify": {"argv": [self.failing], "timeout_s": 30}})
        rc = dr.run_direct(self.ws, "Builder", "实施", Path("04_Spec_Tech-1.md"), owner="t", verify="builder-verify")
        self.assertEqual(rc, dr.EXIT_BLOCKED)
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(man["assignments"][0]["status"], "failed")
        self.assertEqual(man["assignments"][0]["attempts"][-1]["failure_code"], "VERIFY_FAILED")

    def test_verify_is_builder_only(self) -> None:
        """C-01：--verify 放开给所有角色时，硬门禁可被一条 exit 0 整条绕过。"""
        self.write_config({"proof": {"argv": [self.pass_sh], "timeout_s": 10}})
        for role in ("Reviewer", "Maintainer", "Researcher"):
            self.assertEqual(dr.run_direct(self.ws, role, "x", None, owner="t", verify="proof"), dr.EXIT_USAGE, role)
        man = yaml.safe_load((self.ws / "capsule.yaml").read_text(encoding="utf-8"))["roles_manifest"]
        self.assertEqual(man["assignments"], [], "被拒的调度不得留下任何 succeeded 记录")

    def test_hard_role_requires_a_deliverable(self) -> None:
        """独立性以产出为证：没有审计报告的 Reviewer 不存在"成功"这回事。"""
        self.write_config({"proof": {"argv": [self.pass_sh], "timeout_s": 10}})
        self.assertEqual(dr.run_direct(self.ws, "Reviewer", "x", None, owner="t"), dr.EXIT_USAGE)

    def test_unconfigured_verify_profile_fails_closed(self) -> None:
        self.write_config({"builder-primary": {"argv": [self.touch, "{PROMPT}"], "timeout_s": 30}})
        rc = dr.run_direct(self.ws, "Builder", "实施", None, owner="t", verify="nope-verify")
        self.assertEqual(rc, dr.EXIT_BLOCKED)


class CarrierTripleTests(DispatchRoleTestBase):
    """承载三元组：与 audit_report 的 reviewer_* 同构，值来自回执。"""

    SKELETON = "---\ntype: Research\ntopic: 某主题\ndate: 2026-09-19\nauthor: Researcher\nstatus: draft\ncarrier: session-local\n---\n\n# 某主题\n"

    def test_stamp_writes_all_three_and_clears_on_success(self) -> None:
        f = self.ws / "01.md"
        f.write_text(self.SKELETON, encoding="utf-8")
        dr.stamp_carrier(f, "researcher-primary", "omp --model x -p {PROMPT}", "")
        text = f.read_text(encoding="utf-8")
        self.assertIn("carrier: researcher-primary", text)
        self.assertIn("carrier_ref:", text)
        self.assertNotIn("fallback_reason:", text, "成功时不留失败原因")

    def test_stamp_records_structured_fallback_reason(self) -> None:
        f = self.ws / "01.md"
        f.write_text(self.SKELETON, encoding="utf-8")
        dr.stamp_carrier(f, "session-local", "当前会话 Agent", "not_configured")
        self.assertIn("fallback_reason: not_configured", f.read_text(encoding="utf-8"))

    def test_command_text_with_colon_is_quoted(self) -> None:
        """命令原文含冒号裸写会让 Front Matter 解析错位。"""
        f = self.ws / "01.md"
        f.write_text(self.SKELETON, encoding="utf-8")
        dr.stamp_carrier(f, "p", "cli --url http://x:8080 -p {PROMPT}", "")
        line = next(ln for ln in f.read_text(encoding="utf-8").splitlines() if ln.startswith("carrier_ref:"))
        self.assertTrue(line.split(":", 1)[1].strip().startswith('"'))

    def test_audit_report_references_the_triple_instead_of_copying(self) -> None:
        """承载三元组必须由 audit_report 引用而非各抄一份（元规则 #1：能引用就不复制）。"""
        raw = json.loads((dr.SCHEMA_DIR / "audit_report.schema.json").read_text(encoding="utf-8"))
        props = raw["properties"]["front_matter"]["properties"]
        for key in ("reviewer_ref", "fallback_reason", "carrier", "carrier_ref"):
            self.assertIn("$ref", props[key], f"{key} 应引用通用定义，不得内联复制")
            self.assertTrue(props[key]["$ref"].startswith("front_matter.schema.json#/"))

    def test_ref_resolves_to_the_same_contract(self) -> None:
        """引用展开后与被引用方逐字段相等；展开失败要报错而不是静默放行。"""
        sys.path.insert(0, str(SYSTEM_ROOT / "tools"))
        import validate_schema as vs  # noqa: PLC0415
        fm = vs.load_schema("front_matter")["properties"]
        ar = vs.load_schema("audit_report")["properties"]["front_matter"]["properties"]
        self.assertEqual(ar["fallback_reason"]["pattern"], fm["fallback_reason"]["pattern"])
        self.assertEqual(ar["reviewer_ref"]["type"], fm["carrier_ref"]["type"])
        with self.assertRaises(ValueError):
            vs._resolve_refs({"$ref": "front_matter.schema.json#/properties/不存在的键"})


class TraceTests(DispatchRoleTestBase):
    """执行轨迹：档案只存 argv_sha256（可证伪不可还原），trace 存命令原文供人核对。"""

    def test_trace_records_full_argv_and_exit(self) -> None:
        log = self.ws / "trace.jsonl"
        out = self.ws / "01.md"
        out.write_text("---\ntype: Research\ntopic: t\ndate: 2026-09-19\nauthor: Researcher\nstatus: draft\ncarrier: session-local\n---\n\n# t\n", encoding="utf-8")
        appender = _mkexe(self.scripts, "a.sh", f'#!/bin/sh\ncat "{self.ok_body}" > "$2"\n')
        old, dr.TRACE_LOG = dr.TRACE_LOG, log
        try:
            self.write_config({"researcher-primary": {"argv": [appender, "{PROMPT}", str(out)], "timeout_s": 30}})
            dr.run_direct(self.ws, "Researcher", "调研某事", Path("01.md"), owner="t")
        finally:
            dr.TRACE_LOG = old
        rows = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
        self.assertEqual(len(rows), 2)
        start, r = rows
        self.assertEqual((start["event"], start["pid"]), ("start", os.getpid()))
        self.assertEqual(start["dispatch_id"], r["dispatch_id"], "开始与结束须可配对，续接才能识别被中断的调度")
        self.assertEqual((r["role"], r["exit_code"], r["executed"]), ("Researcher", 0, True))
        self.assertIn("调研某事", " ".join(r["argv"]), "轨迹须含提示词原文，否则无法核对跑的是什么")
        self.assertTrue(r["deliverable_valid"])

    def test_start_trace_has_agent_model(self) -> None:
        """start 记录应包含 agent 和 model（自定义 argv 为 None）。"""
        log = self.ws / "trace.jsonl"
        out = self.ws / "01.md"
        out.write_text(
            "---\ntype: Research\ntopic: t\ndate: 2026-09-19\nauthor: Researcher\nstatus: draft\ncarrier: session-local\n---\n\n# t\n",
            encoding="utf-8",
        )
        appender = _mkexe(self.scripts, "appender.sh", f'#!/bin/sh\ncat "{self.ok_body}" > "$2"\n')
        old, dr.TRACE_LOG = dr.TRACE_LOG, log
        try:
            # 1. 自定义 argv profile: agent 和 model 均应为 None
            self.write_config({"researcher-primary": {"argv": [appender, "{PROMPT}", str(out)], "timeout_s": 30}})
            dr.run_direct(self.ws, "Researcher", "调研任务1", Path("01.md"), owner="t")
            rows = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertGreaterEqual(len(rows), 1)
            start_custom = rows[0]
            self.assertEqual(start_custom["event"], "start")
            self.assertIn("agent", start_custom)
            self.assertIn("model", start_custom)
            self.assertIsNone(start_custom["agent"])
            self.assertIsNone(start_custom["model"])

            # 2. profile 含 agent/model (mock可执行的 agent)
            fake_claude = _mkexe(self.scripts, "claude", f'#!/bin/sh\ncat "{self.ok_body}" > "$2"\n')
            # 把 scripts 目录放进 PATH 以便 executable 找到 claude
            orig_path = os.environ.get("PATH", "")
            os.environ["PATH"] = f"{self.scripts}:{orig_path}"
            try:
                log.unlink()
                self.write_config({"researcher-primary": {"agent": "claude", "model": "sonnet", "timeout_s": 30}})
                dr.run_direct(self.ws, "Researcher", "调研任务2", Path("01.md"), owner="t")
                rows2 = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
                self.assertGreaterEqual(len(rows2), 1)
                start_agent = rows2[0]
                self.assertEqual(start_agent["event"], "start")
                self.assertEqual(start_agent["agent"], "claude")
                self.assertEqual(start_agent["model"], "sonnet")
            finally:
                os.environ["PATH"] = orig_path
        finally:
            dr.TRACE_LOG = old

    def test_usage_written_to_end_trace(self) -> None:
        """agent profile 子进程 stdout 为合法 JSON 时，end trace 的 usage 等于 parse_usage 结果且非 None。"""
        fixture_path = (SYSTEM_ROOT / "tests" / "fixtures" / "agent_cli_usage" / "usage_claude.txt").resolve()
        claude_stdout = fixture_path.read_text(encoding="utf-8")
        out = self.ws / "01.md"
        out.write_text(
            "---\ntype: Research\ntopic: t\ndate: 2026-09-19\nauthor: Researcher\nstatus: draft\ncarrier: session-local\n---\n\n# t\n",
            encoding="utf-8",
        )
        # 替身 claude：写入合规产出并向 stdout 输出 usage JSON
        _mkexe(
            self.scripts,
            "claude",
            f'#!/bin/sh\ncat "{self.ok_body}" > "{out}"\ncat "{fixture_path}"\n',
        )
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.scripts}:{orig_path}"
        try:
            prompt = f"[交付约定] 将本次产出写入：{out}（在既有文件上原地更新）。"
            prof = {"name": "claude-test", "agent": "claude", "model": "sonnet", "timeout_s": 30}
            run_dispatch_id = "f" * 32
            code, attempts, ok = dr.execute_chain([prof], prompt, self.ws, out, "Researcher",
                                                  dispatch_id=run_dispatch_id)
            self.assertTrue(ok)
            self.assertEqual(code, "")

            log = self.ws / "trace.jsonl"
            rows = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            end_traces = [r for r in rows if r.get("executed") is True and "exit_code" in r]
            self.assertEqual(len(end_traces), 1)
            end_trace = end_traces[0]
            self.assertIn("usage", end_trace)
            self.assertIsNotNone(end_trace["usage"])
            expected_usage = dr.role_preferences.parse_usage(claude_stdout, "claude")
            self.assertEqual(end_trace["usage"], expected_usage)
            # T10：执行过的 attempt 也带 usage 与 run 级 dispatch_id 入档（AC-8）
            self.assertEqual(attempts[0]["usage"], expected_usage)
            self.assertEqual(attempts[0]["dispatch_id"], run_dispatch_id)
            # D-1：trace id 升级为 `<dispatch_id>.<n>`
            self.assertEqual(end_trace["dispatch_id"], f"{run_dispatch_id}.1")
        finally:
            os.environ["PATH"] = orig_path

    def test_usage_null_on_garbage_stdout_keeps_exit_attempts_receipt(self) -> None:
        """stdout 为垃圾文本以及 parse_usage 抛异常时，end trace usage 为 None，且 (code, attempts, ok) 完全一致。"""
        out1 = self.ws / "out1.md"
        out1.write_text(
            "---\ntype: Research\ntopic: t\ndate: 2026-09-19\nauthor: Researcher\nstatus: draft\ncarrier: session-local\n---\n\n# t\n",
            encoding="utf-8",
        )
        _mkexe(
            self.scripts,
            "claude",
            f'#!/bin/sh\ncat "{self.ok_body}" > "{out1}"\necho "not a json at all"\n',
        )
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.scripts}:{orig_path}"
        try:
            prompt1 = f"[交付约定] 将本次产出写入：{out1}（在既有文件上原地更新）。"
            prof_garbage = {"name": "claude-garbage", "agent": "claude", "model": "sonnet", "timeout_s": 30}

            code1, attempts1, ok1 = dr.execute_chain([prof_garbage], prompt1, self.ws, out1, "Researcher")
            self.assertTrue(ok1)
            self.assertEqual(code1, "")
            # T10：解析不出用量时 attempt 写 "unknown"，不省略键（AC-8）
            self.assertEqual(attempts1[0]["usage"], "unknown")

            log = self.ws / "trace.jsonl"
            rows1 = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            end_traces1 = [r for r in rows1 if r.get("executed") is True and "exit_code" in r]
            self.assertEqual(len(end_traces1), 1)
            self.assertIn("usage", end_traces1[0])
            self.assertIsNone(end_traces1[0]["usage"])

            # 异常情况：parse_usage 抛异常
            log.unlink()
            out2 = self.ws / "out2.md"
            out2.write_text(
                "---\ntype: Research\ntopic: t\ndate: 2026-09-19\nauthor: Researcher\nstatus: draft\ncarrier: session-local\n---\n\n# t\n",
                encoding="utf-8",
            )
            _mkexe(
                self.scripts,
                "claude",
                f'#!/bin/sh\ncat "{self.ok_body}" > "{out2}"\necho "not a json at all"\n',
            )
            prompt2 = f"[交付约定] 将本次产出写入：{out2}（在既有文件上原地更新）。"
            with mock.patch("tools.dispatch_role.role_preferences.parse_usage", side_effect=RuntimeError("parse exploded")):
                code2, attempts2, ok2 = dr.execute_chain([prof_garbage], prompt2, self.ws, out2, "Researcher")
            self.assertEqual(code1, code2)
            self.assertEqual(ok1, ok2)
            self.assertEqual(attempts2[0]["usage"], "unknown")
            self.assertEqual(attempts1[0].get("exit_code"), attempts2[0].get("exit_code"))
            self.assertEqual(attempts1[0].get("failure_code"), attempts2[0].get("failure_code"))

            rows2 = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
            end_traces2 = [r for r in rows2 if r.get("executed") is True and "exit_code" in r]
            self.assertEqual(len(end_traces2), 1)
            self.assertIn("usage", end_traces2[0])
            self.assertIsNone(end_traces2[0]["usage"])
        finally:
            os.environ["PATH"] = orig_path

    def test_trace_never_blocks_dispatch(self) -> None:
        """留痕失败不得反过来阻断被留痕的动作。"""
        old, dr.TRACE_LOG = dr.TRACE_LOG, Path("/proc/nonexistent/x/trace.jsonl")
        try:
            dr.trace({"role": "X"})
        finally:
            dr.TRACE_LOG = old

    def test_directory_deliverable_stamps_its_readme(self) -> None:
        """目录型交付物本身没有 Front Matter，承载须盖在其 README.md 上。"""
        d = self.ws / "08_汇报"
        d.mkdir()
        self.assertFalse(dr.stamp_carrier(d, "reporter-primary", "omp -p {PROMPT}"), "无 README 时不硬盖")
        (d / "README.md").write_text(
            "---\ntype: Report\ntopic: t\ndate: 2026-09-19\nauthor: Reporter\nstatus: draft\ncarrier: session-local\n---\n\n# 汇报\n",
            encoding="utf-8")
        self.assertTrue(dr.stamp_carrier(d, "reporter-primary", "omp -p {PROMPT}"))
        self.assertIn("carrier: reporter-primary", (d / "README.md").read_text(encoding="utf-8"))

    def test_trace_rotates_instead_of_growing_unbounded(self) -> None:
        """一行约 2KB，无上限会无声长成几十 MB。"""
        log = self.ws / "t.jsonl"
        old_log, old_max = dr.TRACE_LOG, dr.TRACE_MAX_BYTES
        dr.TRACE_LOG, dr.TRACE_MAX_BYTES = log, 200
        try:
            for i in range(20):
                dr.trace({"role": "X", "detail": "y" * 60})
        finally:
            dr.TRACE_LOG, dr.TRACE_MAX_BYTES = old_log, old_max
        self.assertTrue(log.with_suffix(".jsonl.1").is_file(), "超限须转存为 .1")
        self.assertLessEqual(log.stat().st_size, 400, "当前文件须已从头写")



class ReviewerFenceTests(DispatchRoleTestBase):
    """Reviewer 的 audit-state 围栏纳入调度判据（只验可解析，语义仍归 check_audit_gate）。"""

    def test_report_without_audit_state_is_not_valid_output(self) -> None:
        f = self.ws / "05_审计报告.md"
        f.write_text("# 审计报告\n\n看起来很像一份报告，但没有机器状态。\n", encoding="utf-8")
        self.assertTrue(dr.deliverable_valid(f), "对其他角色仍是有效文档")
        self.assertFalse(dr.deliverable_valid(f, "Reviewer"), "Reviewer 缺围栏即非有效产出")

    def test_unparseable_fence_rejected(self) -> None:
        f = self.ws / "05_审计报告.md"
        f.write_text("# 审计报告\n\n```audit-state\n{坏 JSON}\n```\n", encoding="utf-8")
        self.assertFalse(dr.deliverable_valid(f, "Reviewer"))

    def test_valid_fence_accepted_even_when_empty(self) -> None:
        """空 issues 是合法状态（没查出问题），与「没写围栏」必须区分开。"""
        target = self.ws / "01.md"
        target.write_text("# 目标\n", encoding="utf-8")
        f = self.ws / "05_审计报告.md"
        f.write_text(audit_doc(dr._sha256_file(target)), encoding="utf-8")
        self.assertTrue(dr.deliverable_valid(f, "Reviewer"), dr._deliverable_issues(f, "Reviewer"))

    def test_fence_alone_is_not_enough_for_reviewer(self) -> None:
        """围栏能解析 ≠ 审计契约成立：`{"arbitrary":true}` 曾被判有效（审计 C-02）。"""
        f = self.ws / "05_审计报告.md"
        f.write_text('# 审计\n\n```audit-state\n{"arbitrary": true}\n```\n', encoding="utf-8")
        self.assertFalse(dr.deliverable_valid(f, "Reviewer"))
        self.assertTrue(any("审计契约" in e or "Front Matter" in e for e in dr._deliverable_issues(f, "Reviewer")))

    def test_fence_output_outside_capsule_still_rejected(self) -> None:
        """三基准解析是为了容纳真实书写习惯，不是放弃越界防护。"""
        (self.ws / "capsule.yaml").write_text(
            yaml.safe_dump({"roles_manifest": {"assigned_at": "2026-09-19T00:00:00+08:00",
                                               "assigned_by": "t", "revision": 0, "assignments": []}}), encoding="utf-8")
        d = self.ws / "out3"
        d.mkdir()
        (d / "a.txt").write_text("x", encoding="utf-8")
        (d / "README.md").write_text(
            '# x\n\n```deliverable-state\n{"role": "Reporter", "outputs": ["/etc/hosts"]}\n```\n', encoding="utf-8")
        errs = dr.validate_state_fence(d, "Reporter")
        self.assertTrue(errs, "绝对路径须被拦")

    def test_role_must_match_the_deliverable_type(self) -> None:
        """只穷尽角色键还不够：Maintainer 曾交一份结构合规的 Proposal 即判通过（复核 M-03）。"""
        f = self.ws / "07_验收报告.md"
        f.write_text("---\ntype: Proposal\ntopic: t\ndate: 2026-09-19\nauthor: Maintainer\n"
                     "status: draft\ncarrier: session-local\n---\n\n"
                     "# 目标\n\n## 边界与非目标\n\n## 架构设计\n\n## 决策与替代对比\n"
                     "| a | b |\n|---|---|\n| 1 | 2 |\n| 3 | 4 |\n", encoding="utf-8")
        self.assertFalse(dr.deliverable_valid(f, "Maintainer"))
        self.assertTrue(any("产出类型须为 Report" in e for e in dr._deliverable_issues(f, "Maintainer")))

    def test_every_role_binds_a_doc_type(self) -> None:
        self.assertEqual({r for r, c in dr.ROLE_CRITERIA.items() if not c.get("doc_type")}, set(),
                         "每个角色都须绑定产出类型，否则该类判据仍可被绕过")


class ReviewRound2RegressionTests(DispatchRoleTestBase):
    """2026-09-27 实现审查：旧交付物冒领、目录型依据、代码型指派、锁竞态。"""

    def test_unchanged_existing_deliverable_is_not_success(self) -> None:
        """退出码 0 但没写交付物：沿用上一轮文件不得盖上本 profile 的承载章并判成功。"""
        noop = _mkexe(self.scripts, "noop.sh", "#!/bin/sh\nexit 0\n")
        out = self.ws / "01_调研.md"
        out.write_text(research_doc(), encoding="utf-8")
        self.write_config({"researcher-primary": {"argv": [noop, "{PROMPT}"], "timeout_s": 30}})
        rc = dr.run_direct(self.ws, "Researcher", "调研任务", Path("01_调研.md"), owner="test")
        self.assertEqual(rc, dr.EXIT_BLOCKED)
        self.assertNotIn("carrier: researcher-primary", out.read_text(encoding="utf-8"))

    def test_directory_target_fingerprinted_not_crashing(self) -> None:
        append = _mkexe(self.scripts, "append2.sh", f'#!/bin/sh\ncat "{self.ok_body}" > "$2"\n')
        out = self.ws / "01_调研.md"
        self.write_config({"researcher-primary": {"argv": [append, "{PROMPT}", str(out)], "timeout_s": 30}})
        target = self.ws / "pkg"
        target.mkdir()
        (target / "a.md").write_text("a\n", encoding="utf-8")
        cap = self.ws / "capsule.yaml"
        cap.write_text(yaml.safe_dump({"roles_manifest": {"assigned_at": "2026-09-27T00:00:00+00:00",
                                                          "assigned_by": "t", "revision": 0, "assignments": []}}),
                       encoding="utf-8")
        rc = dr.run_direct(self.ws, "Researcher", "调研任务", Path("01_调研.md"), owner="test", target=Path("pkg"))
        self.assertEqual(rc, dr.EXIT_OK)
        rec = yaml.safe_load(cap.read_text(encoding="utf-8"))["roles_manifest"]["assignments"][0]
        self.assertEqual(rec["target_sha256"], dr._receipt_module().target_sha256(target))

    def test_code_assignment_without_deliverable_is_usage_error(self) -> None:
        self.write_config({})
        man = {"assigned_at": "2026-09-27T00:00:00+00:00", "assigned_by": "t", "revision": 1,
               "assignments": [{"assignment_id": "b1", "role": "Builder", "command_profile": "x",
                                "deliverable_ref": "git:abc", "status": "pending"}]}
        (self.ws / "workers.yaml").write_text(yaml.safe_dump({"roles_manifest": man}), encoding="utf-8")
        self.assertEqual(dr.run_assignment(self.ws, "b1", prompt="p", ack=None, owner="t"), dr.EXIT_USAGE)

    def test_fresh_lock_without_owner_file_is_held(self) -> None:
        """对方刚建锁目录、尚未写 owner.json 时，不得被当作过期锁挪走。"""
        w = self.write_workers()
        s = dr.ManifestStore(w)
        s.lock_dir.mkdir()
        self.assertFalse(dr.ManifestStore(w).acquire("b"))
        self.assertFalse(s.stale_lock_report())

    def test_receipt_binds_directory_target(self) -> None:
        target = self.ws / "pkg2"
        target.mkdir()
        (target / "x.md").write_text("x\n", encoding="utf-8")
        rcpt = dr._receipt_module()
        self.assertTrue(rcpt.target_sha256(target))
        with mock.patch.object(rcpt, "RECEIPT_DIR", self.ws / "receipts"), \
                mock.patch.object(rcpt, "load_key", return_value=b"k"):
            rec = rcpt.issue("Reviewer", "a" * 64, None, target, "p")
        self.assertEqual(rec["target_sha256"], rcpt.target_sha256(target))


class BindPromptTests(TestCase):
    def test_existing_deliverable_is_updated_in_place_not_copied(self):
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "05_审计报告.md"
            fresh = dr._bind_prompt("p", "Reviewer", out, None, Path(d))
            self.assertNotIn("原地更新", fresh)
            self.assertIn("[规范契约]", fresh)
            out.write_text("---\n---\n", encoding="utf-8")
            again = dr._bind_prompt("p", "Reviewer", out, None, Path(d))
            self.assertIn("原地更新", again)
            self.assertIn("不得另存副本", again)
            self.assertNotIn("覆盖写", again)


class WorktimeSettleTests(DispatchRoleTestBase):
    """工时伴随签署入账：T9 起角色段由调度自开自结（按 dispatch_id 结段）。

    测 `start_dispatch_segment` / `end_dispatch_segment` 两个入口本身的行为
    （结段只认 dispatch_id、失败写 failed 段、静默契约），以及 T10 的 run 级接线：
    两条 run 路径都是「开段 → 执行 → 结段」，段上写 run 级 dispatch_id。
    """

    CST = timezone(timedelta(hours=8))

    def _capsule(self, topic: str = "某主题方案", cid: str = "Tech-901") -> Path:
        return init_capsule.create_capsule(self.ws / "docs", topic, cid, "research")

    def _open_legacy_segment(self, cap: Path, name: str, *, at: str, stage: str = "01_调研") -> str:
        """写一个无 actor 的 open 旧段（旧语义收尾路径的夹具）。"""
        import yaml
        seg = {"seq": 1, "seg_id": "Tech-901#1", "name": name, "taskId": "Tech-901",
               "stage": stage, "startAt": at, "lastActivityAt": at, "state": "open"}
        payload = {"id": "Tech-901", "lifecycle": "active",
                   "task_segments": [seg], "worklogs": [], "seq_next": 2}
        (cap / "capsule.yaml").write_text(
            yaml.safe_dump(payload, allow_unicode=True, sort_keys=False), encoding="utf-8")
        return seg["seg_id"]

    def _dispatch(self, role: str, profiles: dict, out: Path, capsule: Path | None) -> dict:
        self.write_config(profiles)
        self.ok_body.write_text(proposal_doc(), encoding="utf-8")
        res = dr.run_direct_result(self.ws, role, prompt=str(out), out=out, owner="t", capsule=capsule)
        self.assertEqual(res["exit"], dr.EXIT_OK, res)
        return res

    def test_dispatch_segment_roundtrip_settles_role_worklog(self) -> None:
        """自开自结：start_dispatch_segment → end_dispatch_segment → role worklog。"""
        cap = self._capsule()
        started = update_capsule.start_dispatch_segment(cap, dispatch_id="a" * 32,
                                                        role="Architecture",
                                                        deliverable="02_方案.md")
        self.assertEqual(started["segment"]["stage"], "02_方案")
        self.assertEqual(started["segment"]["actor"], "role")
        self.assertEqual(update_capsule.read_segments(cap)[0]["state"], "open")

        ended = update_capsule.end_dispatch_segment("a" * 32, True, capsule=cap)
        self.assertEqual(ended["segment"]["state"], "logged")
        logs = update_capsule.read_worklogs(cap)
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["actor"], "role")
        self.assertEqual(logs[0]["role"], "Architecture")
        self.assertEqual(logs[0]["ref"], started["segment"]["seg_id"])
        # 秒级化（Tech-176 T2）：spent 由整数秒派生
        self.assertEqual(logs[0]["spent"],
                         update_capsule._seconds_to_spent(ended["segment"]["effective_seconds"]))

    def test_failed_dispatch_writes_failed_segment_without_worklog(self) -> None:
        """失败链：failed 段计机时、无 worklog，退出码不受影响（AC-7）。"""
        cap = self._capsule()
        update_capsule.start_dispatch_segment(cap, dispatch_id="b" * 32, role="Architecture",
                                              deliverable="02_方案.md")
        ended = update_capsule.end_dispatch_segment("b" * 32, False,
                                                    failure_code="CHAIN_EXHAUSTED", capsule=cap)
        seg = ended["segment"]
        self.assertEqual(seg["state"], "failed")
        self.assertGreaterEqual(seg["machine_seconds"], 1)
        self.assertNotIn("effective_seconds", seg)
        self.assertEqual(update_capsule.read_worklogs(cap), [], "失败链不得入账")

    def test_only_own_dispatch_id_is_closed(self) -> None:
        """P-2：两个 open 角色段，只结本 dispatch_id 的那一段。"""
        cap = self._capsule()
        d1 = update_capsule.start_dispatch_segment(cap, dispatch_id="c" * 32, role="Designer",
                                                   deliverable="03_设计.md")["segment"]
        d2 = update_capsule.start_dispatch_segment(cap, dispatch_id="d" * 32, role="Designer",
                                                   deliverable="03_设计.md")["segment"]
        ended = update_capsule.end_dispatch_segment("d" * 32, True, capsule=cap)
        self.assertEqual(ended["segment"]["seg_id"], d2["seg_id"])
        states = {s["dispatch_id"]: s["state"] for s in update_capsule.read_segments(cap)}
        self.assertEqual(states["d" * 32], "logged")
        self.assertEqual(states["c" * 32], "open", "别人的段不得被结")

    def test_no_open_segment_is_silent_noop(self) -> None:
        """无同 dispatch_id 的 open 段 → 结段返回 None，调度不报错。"""
        cap = self._capsule(topic="某主题方案", cid="Tech-902")
        self.assertIsNone(update_capsule.end_dispatch_segment("e" * 32, True, capsule=cap))

    def test_success_dispatch_does_not_settle_legacy_segment(self) -> None:
        """旧段（无 actor）不被调度结段：run 只开自己的角色段并结它，旧段保持 open。"""
        cap = self._capsule()
        at = (datetime.now(self.CST) - timedelta(minutes=40)).isoformat()
        seg_id = self._open_legacy_segment(cap, "架构出方案", at=at)
        receipt = self._dispatch(
            "Architecture", {"architecture-primary": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}},
            cap / "02_方案.md", None)

        segs = update_capsule.read_segments(cap)
        self.assertEqual([s["state"] for s in segs], ["open", "logged"])
        self.assertEqual(segs[0]["seg_id"], seg_id, "旧段仍是旧段，未被别人的调度结掉")
        self.assertEqual(segs[1]["actor"], "role")
        self.assertEqual(receipt["worklog_refs"], [segs[1]["seg_id"]])
        logs = update_capsule.read_worklogs(cap)
        self.assertEqual([x["ref"] for x in logs], [segs[1]["seg_id"]],
                         "只入账本 run 的角色段，旧段不入账")

    def test_failed_dispatch_writes_own_failed_segment_not_legacy(self) -> None:
        """失败链写自己的 failed 段；旧段（无 actor）保持 open，无 worklog。"""
        cap = self._capsule()
        at = (datetime.now(self.CST) - timedelta(minutes=40)).isoformat()
        seg_id = self._open_legacy_segment(cap, "架构出方案", at=at)
        self.write_config({"architecture-primary": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 30}})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dr.run_direct(self.ws, "Architecture", prompt=str(cap / "02_方案.md"),
                               out=cap / "02_方案.md", owner="t", capsule=cap)

        self.assertNotEqual(rc, dr.EXIT_OK)
        self.assertEqual(update_capsule.read_worklogs(cap), [], "失败链不得预先入账")
        segs = update_capsule.read_segments(cap)
        self.assertEqual([s["state"] for s in segs], ["open", "failed"])
        self.assertEqual(segs[0]["seg_id"], seg_id, "旧段不被失败链碰")
        self.assertEqual(segs[1]["actor"], "role")
        self.assertGreaterEqual(segs[1]["machine_seconds"], 1)

    def test_t10_p1_stage_by_role_not_mtime(self) -> None:
        """P-1 复现：胶囊里 07_验收报告.md 的 mtime 最新，Architecture 段仍是 02_方案。"""
        cap = self._capsule()
        newest = cap / "07_验收报告.md"
        newest.write_text("# 验收\n", encoding="utf-8")
        os.utime(newest, (time.time() + 600, time.time() + 600))
        self._dispatch(
            "Architecture", {"architecture-primary": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}},
            cap / "02_方案.md", cap)
        seg = update_capsule.read_segments(cap)[-1]
        self.assertEqual(seg["stage"], "02_方案", "阶段只由角色决定，不看文件 mtime")
        self.assertEqual(seg["actor"], "role")
        self.assertEqual(seg["role"], "Architecture")
        self.assertEqual(seg["state"], "logged")

    def test_t10_b_effective_seconds_subtracts_failed_attempt(self) -> None:
        """链上第一个 profile 失败、第二个成功：一个 logged 段，有效秒扣第一次 attempt 时长。"""
        cap = self._capsule()
        slow_fail = _mkexe(self.scripts, "slowfail.sh", '#!/bin/sh\nsleep 2\nexit 1\n')
        self.write_config({"p-pri": {"argv": [slow_fail, "{PROMPT}"], "timeout_s": 30,
                                     "fallback_profile": "p-back"},
                           "p-back": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}})
        target = cap / "02_方案.md"
        self.ok_body.write_text(proposal_doc(), encoding="utf-8")
        man = {"assigned_at": "2026-09-18T00:00:00+08:00", "assigned_by": "Test", "revision": 1,
               "assignments": [{"assignment_id": "a1", "role": "Architecture",
                                "command_profile": "p-pri", "deliverable": "02_方案.md",
                                "status": "pending"}]}
        (cap / "capsule.yaml").write_text(
            yaml.safe_dump({**yaml.safe_load((cap / "capsule.yaml").read_text(encoding="utf-8")),
                            "roles_manifest": man}, allow_unicode=True, sort_keys=False), encoding="utf-8")
        res = dr.run_assignment_result(cap, "a1", prompt=str(target), ack=None, owner="t")
        self.assertEqual(res["exit"], dr.EXIT_OK, res)
        self.assertEqual(res["worklog_refs"] and len(res["worklog_refs"]), 1)

        segs = [s for s in update_capsule.read_segments(cap) if s.get("actor") == "role"]
        self.assertEqual(len(segs), 1)
        seg = segs[0]
        machine = seg["machine_seconds"]
        self.assertEqual(machine, max(1, round(
            (update_capsule.normalize_to_cst(seg["endAt"]) - update_capsule.normalize_to_cst(seg["startAt"])).total_seconds())))
        data = yaml.safe_load((cap / "capsule.yaml").read_text(encoding="utf-8"))
        attempts = data["roles_manifest"]["assignments"][0]["attempts"]
        self.assertEqual(len(attempts), 2)
        failed_s = round(attempts[0]["duration_s"])
        self.assertIn("failure_code", attempts[0])
        self.assertEqual(seg["effective_seconds"], max(1, machine - failed_s))
        logs = [w for w in update_capsule.read_worklogs(cap) if w.get("actor") == "role"]
        self.assertEqual(logs[0]["seconds"], seg["effective_seconds"])

    def test_t10_c_all_failed_chain_writes_failed_segment_no_worklog(self) -> None:
        """P-3/P-4 复现：全链失败 → failed 段、worklog_refs==[]、退出码与改造前一致。"""
        cap = self._capsule()
        self.write_config({"architecture-primary": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 30}})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = dr.run_direct(self.ws, "Architecture", prompt=str(cap / "02_方案.md"),
                               out=cap / "02_方案.md", owner="t", capsule=cap)
        self.assertEqual(rc, dr.EXIT_BLOCKED)
        segs = [s for s in update_capsule.read_segments(cap) if s.get("actor") == "role"]
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["state"], "failed")
        self.assertGreaterEqual(segs[0]["machine_seconds"], 1)
        self.assertNotIn("effective_seconds", segs[0])
        self.assertEqual(update_capsule.read_worklogs(cap), [])

    def test_t10_d_timeout_writes_failed_segment_and_unknown_usage(self) -> None:
        """超时 → failed 段，attempt 带 timeout: true 与 usage: "unknown"。"""
        cap = self._capsule()
        self.write_config({"architecture-primary": {"argv": [self.slow, "{PROMPT}"], "timeout_s": 1}})
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            res = dr.run_direct_result(self.ws, "Architecture", prompt=str(cap / "02_方案.md"),
                                       out=cap / "02_方案.md", owner="t", capsule=cap)
        self.assertEqual(res["exit"], dr.EXIT_BLOCKED)
        self.assertEqual(res["failure_code"], "TIMEOUT")
        self.assertEqual(res["worklog_refs"], [])
        segs = [s for s in update_capsule.read_segments(cap) if s.get("actor") == "role"]
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["state"], "failed")
        # 超时 attempt：timeout 标记 + usage "unknown" + run 级 dispatch_id（AC-8）
        rows = [json.loads(ln) for ln in (self.ws / "trace.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        start = next(r for r in rows if r.get("event") == "start")
        self.assertEqual(start["dispatch_id"], f"{segs[0]['dispatch_id']}.1")
        end = next(r for r in rows if r.get("dispatch_id") == start["dispatch_id"]
                   and r.get("event") != "start")
        self.assertEqual(end["failure_code"], "TIMEOUT")
        self.assertEqual(end["dispatch_id"], start["dispatch_id"])
        self.assertEqual(update_capsule.read_worklogs(cap), [])

    def test_t10_f_external_execution_is_covered_by_segment_window(self) -> None:
        """IM-7 / AC-1a：外置执行必须落在角色段区间内，段机时覆盖真实子进程耗时。

        外置脚本执行中读取胶囊：必须已存在 open 的 role 段（开段在执行之前）；
        脚本真实 sleep 2.1s，段 machine_seconds ≥ 2，worklog seconds 等于它。
        """
        cap = self._capsule()
        out = cap / "02_方案.md"
        seen = self.ws / "seen_during_run.txt"
        slow_ok = self.scripts / "slow_ok.py"
        slow_ok.write_text(
            "import sys, time\nfrom pathlib import Path\n"
            f"sys.path.insert(0, {str(SYSTEM_ROOT)!r})\n"
            "time.sleep(2.1)\n"
            "from tools import update_capsule\n"
            f"open_segs = [s for s in update_capsule.read_segments({str(cap)!r})\n"
            "              if s.get('actor') == 'role' and s['state'] == 'open']\n"
            f"Path({str(seen)!r}).write_text(str(len(open_segs)))\n"
            f"Path({str(out)!r}).write_text({proposal_doc()!r})\n",
            encoding="utf-8")
        self.write_config({"architecture-primary": {"argv": [sys.executable, str(slow_ok), "{PROMPT}"],
                                                    "timeout_s": 30}})
        res = dr.run_direct_result(self.ws, "Architecture", prompt=str(out), out=out,
                                   owner="t", capsule=cap)
        self.assertEqual((res["outcome"], res["exit"]), ("succeeded", dr.EXIT_OK), res)
        self.assertEqual(seen.read_text(encoding="utf-8"), "1",
                         "外置执行期间必须已开角色段（开段在执行之前）")
        segs = [s for s in update_capsule.read_segments(cap) if s.get("actor") == "role"]
        self.assertEqual(len(segs), 1)
        seg = segs[0]
        self.assertGreaterEqual(seg["machine_seconds"], 2,
                                "外置脚本 sleep 2.1s，段机时必须覆盖它，不能只是开结段尾声")
        self.assertEqual(seg["effective_seconds"], seg["machine_seconds"])
        logs = [w for w in update_capsule.read_worklogs(cap) if w.get("actor") == "role"]
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["seconds"], seg["machine_seconds"],
                         "worklog 秒数必须等于段机时，不是 0～1 秒的尾声")
        self.assertEqual(logs[0]["ref"], seg["seg_id"])

    def test_t10_g_failed_external_execution_is_covered_by_segment_window(self) -> None:
        """IM-7 / AC-7：外置失败同样落在段区间内；failed 段计机时、无 worklog、无有效秒。"""
        cap = self._capsule()
        out = cap / "02_方案.md"
        slow_fail = self.scripts / "slow_fail.py"
        slow_fail.write_text("import sys, time\ntime.sleep(2.1)\nsys.exit(1)\n", encoding="utf-8")
        self.write_config({"architecture-primary": {"argv": [sys.executable, str(slow_fail), "{PROMPT}"],
                                                    "timeout_s": 30}})
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            res = dr.run_direct_result(self.ws, "Architecture", prompt=str(out), out=out,
                                       owner="t", capsule=cap)
        self.assertEqual((res["outcome"], res["exit"]), ("aborted", dr.EXIT_BLOCKED),
                         "软角色 strict 下全链失败是 aborted，不是 blocked；退出码 2 不变")
        self.assertEqual(res["worklog_refs"], [])
        segs = [s for s in update_capsule.read_segments(cap) if s.get("actor") == "role"]
        self.assertEqual(len(segs), 1)
        seg = segs[0]
        self.assertEqual(seg["state"], "failed")
        self.assertGreaterEqual(seg["machine_seconds"], 2,
                                "失败 attempt 的 2.1s 必须在段区间内，不是开结段尾声")
        self.assertNotIn("effective_seconds", seg)
        self.assertEqual(update_capsule.read_worklogs(cap), [])

    def test_t10_attempts_carry_dispatch_id_usage_and_duration(self) -> None:
        """执行过的 attempt 带 dispatch_id / usage / duration_s；超时写 usage: "unknown"。"""
        out = self.ws / "02_方案.md"
        self.ok_body.write_text(proposal_doc(), encoding="utf-8")
        run_id = "a1" * 16
        prof = {"name": "p-ok", "argv": [self.ok, "{PROMPT}"], "timeout_s": 30}
        code, attempts, ok = dr.execute_chain([prof], f"将本次产出写入：{out}", self.ws, out,
                                              "Architecture", dispatch_id=run_id)
        self.assertTrue(ok)
        at = attempts[0]
        self.assertEqual(at["dispatch_id"], run_id)
        self.assertEqual(at["usage"], "unknown", "无 agent 的 profile 解析不出用量，写 unknown")
        self.assertIsInstance(at["duration_s"], (int, float))

        slow_prof = {"name": "p-slow", "argv": [self.slow, "{PROMPT}"], "timeout_s": 1}
        code, attempts, ok = dr.execute_chain([slow_prof], f"将本次产出写入：{out}", self.ws, out,
                                              "Architecture", dispatch_id=run_id)
        self.assertFalse(ok)
        at = attempts[0]
        self.assertTrue(at["timeout"])
        self.assertEqual(at["usage"], "unknown")
        self.assertEqual(at["dispatch_id"], run_id)
        self.assertIsInstance(at["duration_s"], (int, float))

    def test_t10_e_trace_ids_are_run_scoped(self) -> None:
        """trace 中 start 与 end 记录的 id 都是 `<dispatch_id>.1`。"""
        cap = self._capsule()
        self._dispatch(
            "Architecture", {"architecture-primary": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}},
            cap / "02_方案.md", cap)
        rows = [json.loads(ln) for ln in (self.ws / "trace.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
        start = next(r for r in rows if r.get("event") == "start")
        end = next(r for r in rows if r.get("executed") is True and "exit_code" in r)
        seg = update_capsule.read_segments(cap)[-1]
        self.assertEqual(start["dispatch_id"], f"{seg['dispatch_id']}.1")
        self.assertEqual(end["dispatch_id"], start["dispatch_id"])
        # resume_context 只按字符串配对 start/end：有 end 记录的 id 不进入 open_ 列表
        open_ = resume_context.dispatches(self.ws / "trace.jsonl", "2000-01-01T00:00:00+00:00")
        self.assertEqual([d for d in open_ if d.get("state") == "running"], [])
        self.assertNotIn(start["dispatch_id"], {d.get("dispatch_id") for d in open_})

    def test_legacy_segment_still_settles_by_hand(self) -> None:
        """旧段按旧语义收尾：人工 --end-task --at 按墙钟秒数入账，不写 actor。"""
        cap = self._capsule()
        self._open_legacy_segment(cap, "架构出方案",
                                  at="2026-10-15T09:00:00+08:00", stage="01_调研")
        res = update_capsule.end_task(cap, at="2026-10-15T09:07:00+08:00")
        self.assertEqual(res["segment"]["machine_seconds"], 420)
        self.assertNotIn("actor", res["entry"], "旧段结算不推断执行主体")
        self.assertEqual(res["entry"]["seconds"], 420)

    # ---------- D-7：空执行链（LOCAL_CARRY）不开角色段 ----------

    def _empty_chain_config(self, verify_profile: str | None) -> None:
        """Builder preferences 为空（无外置执行链）；verify 是唯一的成功判据。"""
        block = {"default_dispatch_mode": "strict",
                 "roles": {"Builder": {"duty": "build", "preferences": []}},
                 "command_profiles": {}}
        if verify_profile:
            block["command_profiles"][verify_profile] = {
                "argv": [sys.executable, "-c", "pass"], "timeout_s": 30}
        self.config.write_text(yaml.safe_dump(block, allow_unicode=True, sort_keys=False),
                               encoding="utf-8")

    def _run_empty_chain(self, cap: Path, verify: str | None) -> dict:
        out = cap / "04_Spec_Tech-901.md"
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            res = dr.run_direct_result(self.ws, "Builder", prompt=str(out), out=out,
                                       owner="t", capsule=cap, verify=verify)
        res["_stderr"] = err.getvalue()
        res["_stdout"] = buf.getvalue()
        return res

    def test_empty_chain_without_verify_writes_no_role_segment(self) -> None:
        """D-7：无外置执行链且不带 verify → 不开角色段、无 worklog，判定仍为 local_carry。"""
        cap = self._capsule()
        self._empty_chain_config(None)
        res = self._run_empty_chain(cap, None)
        self.assertEqual((res["outcome"], res["exit"]), ("local_carry", dr.EXIT_LOCAL))
        self.assertEqual(update_capsule.read_segments(cap), [], "空链不得开角色段")
        self.assertEqual(update_capsule.read_worklogs(cap), [], "空链不得写 worklog")
        warning = res["_stderr"]
        self.assertIn("⚠️", warning)
        self.assertIn("本地承载·Builder", warning)
        self.assertIn("无有效工时", warning)

    def test_empty_chain_with_passing_verify_writes_no_role_segment(self) -> None:
        """D-7 / IM-4：空链 + verify 通过 → 仍不开角色段、无 worklog，并告警无机时可计量。"""
        cap = self._capsule()
        self._empty_chain_config("audit-verify")
        res = self._run_empty_chain(cap, "audit-verify")
        self.assertEqual((res["outcome"], res["exit"]), ("succeeded", dr.EXIT_OK))
        self.assertEqual(res["worklog_refs"], [])
        self.assertEqual(update_capsule.read_segments(cap), [],
                         "校验通过不等于外置角色执行，不得写 role 段")
        self.assertEqual(update_capsule.read_worklogs(cap), [],
                         "不得把本地校验的成功记成 role 有效工时")
        warning = res["_stderr"]
        self.assertIn("⚠️", warning)
        self.assertIn("本地承载·Builder", warning)
        self.assertIn("无有效工时", warning)

    def test_empty_chain_with_failing_verify_writes_no_role_segment(self) -> None:
        """D-7：空链 + verify 失败 → 不开角色段、无 worklog，退出码与无链一致。"""
        cap = self._capsule()
        self._empty_chain_config("audit-verify")
        self.config.write_text(yaml.safe_dump(
            {"default_dispatch_mode": "strict",
             "roles": {"Builder": {"duty": "build", "preferences": []}},
             "command_profiles": {"audit-verify": {
                 "argv": [sys.executable, str(self.scripts / "verify_fail.py")], "timeout_s": 30}}},
            allow_unicode=True, sort_keys=False), encoding="utf-8")
        (self.scripts / "verify_fail.py").write_text("import sys\nsys.exit(1)\n", encoding="utf-8")
        out = cap / "04_Spec_Tech-901.md"
        buf, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
            res = dr.run_direct_result(self.ws, "Builder", prompt=str(out), out=out,
                                       owner="t", capsule=cap, verify="audit-verify")
        self.assertEqual((res["outcome"], res["exit"]), ("aborted", dr.EXIT_BLOCKED),
                         "软角色 strict 下 verify 失败是 aborted，不是 blocked；退出码 2 不变")
        self.assertEqual(res["failure_code"], "VERIFY_FAILED")
        self.assertEqual(update_capsule.read_segments(cap), [], "空链失败也不开段")
        self.assertEqual(update_capsule.read_worklogs(cap), [])
        warning = err.getvalue()
        self.assertIn("⚠️", warning)
        self.assertIn("本地承载·Builder", warning)
        self.assertIn("无有效工时", warning)

    def test_empty_chain_with_open_manager_segment_leaves_it_open(self) -> None:
        """D-7：空链调度不得误结或错误归入胶囊内 open 的 Manager 段。"""
        cap = self._capsule()
        update_capsule.start_task(cap, name="事务", task_id="Tech-901",
                                  at="2026-10-15T09:00:00+08:00")
        self._empty_chain_config("audit-verify")
        self._run_empty_chain(cap, "audit-verify")
        segs = update_capsule.read_segments(cap)
        self.assertEqual([s["state"] for s in segs], ["open"])
        self.assertEqual(segs[0]["actor"], "manager")
        self.assertEqual(update_capsule.read_worklogs(cap), [])

    def test_segment_close_failure_warns_and_keeps_exit_code(self) -> None:
        """AC-16 / IM-5：结段写失败 → stderr ⚠️（含 dispatch_id 与 --unmeasure-segment 处置）、
        段保持 open、不写 worklog、outcome 与退出码不变。删除该警告分支时本用例必须失败。"""
        cap = self._capsule()
        self.write_config({"architecture-primary": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}})
        self.ok_body.write_text(proposal_doc(), encoding="utf-8")
        out = cap / "02_方案.md"

        # 开段真实执行、结段注入写盘失败（返回 None）：这正是真实结段失败的接口表现
        with mock.patch.object(update_capsule, "start_dispatch_segment",
                               side_effect=update_capsule.start_dispatch_segment), \
                mock.patch.object(update_capsule, "end_dispatch_segment", return_value=None):
            buf, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(err):
                res = dr.run_direct_result(self.ws, "Architecture", prompt=str(out), out=out,
                                           owner="t", capsule=cap)
        self.assertEqual((res["outcome"], res["exit"]), ("succeeded", dr.EXIT_OK),
                         "结段失败不改变判定与退出码（方案 9.4）")
        self.assertEqual(res["worklog_refs"], [])
        segs = update_capsule.read_segments(cap)
        self.assertEqual(len(segs), 1)
        self.assertEqual(segs[0]["state"], "open", "结段失败段停在 open，由人工处置")
        self.assertEqual(update_capsule.read_worklogs(cap), [])
        warning = err.getvalue()
        self.assertIn("⚠️", warning)
        self.assertIn("结段失败", warning)
        self.assertIn(segs[0]["dispatch_id"], warning, "告警须含 dispatch_id")
        self.assertIn("--unmeasure-segment", warning, "告警须含人工处置命令")


class RunFileLifecycleTests(DispatchRoleTestBase):
    """运行态文件（RUN_DIR/<dispatch_id>.json）全生命周期测试。"""

    def test_run_file_removed_on_success(self) -> None:
        out = self.ws / "01_调研.md"
        self.ok_body.write_text(research_doc(), encoding="utf-8")
        prof = {"name": "p-ok", "argv": [self.ok, "{PROMPT}"], "timeout_s": 30}
        code, attempts, ok = dr.execute_chain([prof], f"[交付约定] 将本次产出写入：{out}", self.ws, out, "Researcher")
        self.assertTrue(ok)
        self.assertEqual(code, "")
        self.assertEqual(list(self.run_dir.glob("*.json")), [])

    def test_run_file_removed_on_criteria_fail(self) -> None:
        out = self.ws / "01_调研.md"
        # bad script that creates deliverable without required sections
        bad = _mkexe(self.scripts, "bad.sh", f'#!/bin/sh\nout=${{1#*将本次产出写入：}}\nout=${{out%%（*}}\necho "bad content" > "$out"\n')
        prof = {"name": "p-bad", "argv": [bad, "{PROMPT}"], "timeout_s": 30}
        code, attempts, ok = dr.execute_chain([prof], f"[交付约定] 将本次产出写入：{out}", self.ws, out, "Researcher")
        self.assertFalse(ok)
        self.assertEqual(code, "NO_VALID_OUTPUT")
        self.assertEqual(list(self.run_dir.glob("*.json")), [])

    def test_run_file_removed_on_timeout(self) -> None:
        out = self.ws / "01_调研.md"
        prof = {"name": "p-slow", "argv": [self.slow, "{PROMPT}"], "timeout_s": 1}
        code, attempts, ok = dr.execute_chain([prof], f"[交付约定] 将本次产出写入：{out}", self.ws, out, "Researcher")
        self.assertFalse(ok)
        self.assertEqual(code, "TIMEOUT")
        self.assertEqual(list(self.run_dir.glob("*.json")), [])

    def test_run_file_removed_on_exception(self) -> None:
        out = self.ws / "01_调研.md"
        prof = {"name": "p-ok", "argv": [self.ok, "{PROMPT}"], "timeout_s": 30}
        with mock.patch("tools.dispatch_role.subprocess.run", side_effect=RuntimeError("unexpected crash")):
            with self.assertRaises(RuntimeError):
                dr.execute_chain([prof], f"[交付约定] 将本次产出写入：{out}", self.ws, out, "Researcher")
        self.assertEqual(list(self.run_dir.glob("*.json")), [])

    def test_run_file_exists_with_fields_while_running(self) -> None:
        out = self.ws / "01_调研.md"
        _mkexe(self.scripts, "claude", f'#!/bin/sh\ncat "{self.ok_body}" > "{out}"\n')
        orig_path = os.environ.get("PATH", "")
        os.environ["PATH"] = f"{self.scripts}:{orig_path}"
        prof = {"name": "claude-run", "agent": "claude", "model": "sonnet", "timeout_s": 30}
        captured: dict[str, Any] = {}

        real_run = dr.subprocess.run

        def fake_run(*args: Any, **kwargs: Any) -> Any:
            files = list(self.run_dir.glob("*.json"))
            self.assertEqual(len(files), 1)
            data = json.loads(files[0].read_text(encoding="utf-8"))
            captured.update(data)
            return real_run(*args, **kwargs)

        self.ok_body.write_text(research_doc(), encoding="utf-8")
        try:
            with mock.patch("tools.dispatch_role.subprocess.run", side_effect=fake_run):
                code, attempts, ok = dr.execute_chain([prof], f"[交付约定] 将本次产出写入：{out}", self.ws, out, "Researcher")
        finally:
            os.environ["PATH"] = orig_path
        self.assertTrue(ok)
        expected_fields = {"dispatch_id", "pid", "role", "profile", "agent", "model", "cwd", "started_at",
                           # M0（AC-12）：只增不改，采集器按键名取值，新增三个键不进入它的输出
                           "capsule", "preference_number", "timeout_s",
                           # IM-2：attempt 序号另存字段，不进键名（live key 保持 run 级 32hex）
                           "attempt_number"}
        self.assertEqual(set(captured.keys()), expected_fields)
        self.assertEqual(captured["pid"], os.getpid())
        self.assertEqual(captured["role"], "Researcher")
        self.assertEqual(captured["profile"], "claude-run")
        self.assertEqual(captured["agent"], "claude")
        self.assertEqual(captured["model"], "sonnet")
        self.assertEqual(captured["cwd"], str(self.ws))
        self.assertTrue(captured["dispatch_id"])
        self.assertTrue(captured["started_at"])

    def test_run_file_io_error_swallowed(self) -> None:
        out = self.ws / "01_调研.md"
        self.ok_body.write_text(research_doc(), encoding="utf-8")
        prof = {"name": "p-ok", "argv": [self.ok, "{PROMPT}"], "timeout_s": 30}
        with mock.patch("tools.dispatch_role.tempfile.NamedTemporaryFile", side_effect=OSError("disk full")):
            code, attempts, ok = dr.execute_chain([prof], f"[交付约定] 将本次产出写入：{out}", self.ws, out, "Researcher")
        self.assertTrue(ok)
        self.assertEqual(code, "")


class RunFileCapsuleFieldTests(DispatchRoleTestBase):
    """AC-12（Tech-175 M0，方案 11.4 Q-4）：run 文件补 capsule/preference_number/timeout_s。

    只增不改：胶囊路径取本次 run 实际使用的胶囊目录（无胶囊时 null），不从 cwd 或
    交付物路径反推；偏好序号与超时上限即链上该 profile 的实值。
    """

    def _capture_run_file(self, prof, out, capsule=None, role="Researcher"):
        out.parent.mkdir(parents=True, exist_ok=True)
        self.ok_body.write_text(research_doc(), encoding="utf-8")
        captured: dict[str, Any] = {}

        real_run = dr.subprocess.run

        def fake_run(*args: Any, **kwargs: Any) -> Any:
            files = list(self.run_dir.glob("*.json"))
            self.assertEqual(len(files), 1)
            captured.update(json.loads(files[0].read_text(encoding="utf-8")))
            return real_run(*args, **kwargs)

        with mock.patch("tools.dispatch_role.subprocess.run", side_effect=fake_run):
            dr.execute_chain([prof], f"[交付约定] 将本次产出写入：{out}", self.ws, out, role,
                             capsule=capsule)
        return captured

    def test_capsule_field_is_absolute_path_of_actual_capsule(self) -> None:
        cap = self.ws / "20261030_主题"
        cap.mkdir()
        (cap / "capsule.yaml").write_text("id: Tech-1\n", encoding="utf-8")
        out = cap / "01_调研.md"
        prof = {"name": "p-ok", "argv": [self.ok, "{PROMPT}"], "timeout_s": 30}
        captured = self._capture_run_file(prof, out, capsule=cap)
        # capsule 原样透传（调用方传什么写什么），只在 None 时置 null
        self.assertEqual(captured["capsule"], str(cap))
        self.assertEqual(captured["preference_number"], 1)
        self.assertEqual(captured["timeout_s"], 30)

    def test_capsule_null_without_capsule(self) -> None:
        out = self.ws / "01_调研.md"
        prof = {"name": "p-ok", "argv": [self.ok, "{PROMPT}"], "timeout_s": 45}
        captured = self._capture_run_file(prof, out)
        self.assertIsNone(captured["capsule"])
        self.assertEqual(captured["preference_number"], 1)
        self.assertEqual(captured["timeout_s"], 45)

    def test_preference_number_and_timeout_follow_chain_profile(self) -> None:
        """链上第 2 条：序号与超时取该条自己的值，不是首条。"""
        out = self.ws / "01_调研.md"
        first = {"name": "p-bad", "argv": ["/nonexistent-cli", "{PROMPT}"], "timeout_s": 30}
        second = {"name": "p-ok", "argv": [self.ok, "{PROMPT}"], "timeout_s": 77,
                  "preference_number": 2}
        self.ok_body.write_text(research_doc(), encoding="utf-8")
        captured: dict[str, Any] = {}

        real_run = dr.subprocess.run

        def fake_run(*args: Any, **kwargs: Any) -> Any:
            files = list(self.run_dir.glob("*.json"))
            self.assertEqual(len(files), 1)
            captured.update(json.loads(files[0].read_text(encoding="utf-8")))
            return real_run(*args, **kwargs)

        with mock.patch("tools.dispatch_role.subprocess.run", side_effect=fake_run):
            dr.execute_chain([first, second], f"[交付约定] 将本次产出写入：{out}",
                             self.ws, out, "Researcher")
        self.assertEqual(captured["preference_number"], 2)
        self.assertEqual(captured["timeout_s"], 77)

    def test_live_dispatch_items_keys_unchanged(self) -> None:
        """AC-12：采集器 live_dispatch_items 输出与改造前逐键一致（新增键不进入）。"""
        import importlib.util
        scripts_dir = self._dashboard_scripts_dir()
        if scripts_dir is None:
            self.skipTest("缺少工作区专属 dashboard Skill（collect_agent_perf.py），"
                          "干净检出不含该目录，跳过采集器断言")
        collector_path = scripts_dir / "collect_agent_perf.py"
        spec = importlib.util.spec_from_file_location("collect_agent_perf", collector_path)
        collector = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(collector)

        data_dir = self.ws / "data"
        run_dir = data_dir / "logs" / "run"
        run_dir.mkdir(parents=True)
        payload = {"dispatch_id": "a" * 32, "pid": os.getpid(), "role": "Builder",
                   "profile": "x", "agent": "claude", "model": "google-antigravity/gemini-3.8-flash",
                   "cwd": str(self.ws), "started_at": "2026-10-30T12:00:00+08:00",
                   # M0 新增三键：胶囊、偏好序号、超时上限
                   "capsule": None, "preference_number": 1, "timeout_s": 30}
        (run_dir / f"{'a' * 32}.json").write_text(json.dumps(payload), encoding="utf-8")

        items = collector.live_dispatch_items(data_dir)
        self.assertEqual(len(items), 1)
        item = items[0]
        self.assertEqual(set(item), {"key", "status", "role", "agent", "model", "project",
                                     "task", "started_at", "tokens"})
        self.assertEqual(item["key"], "a" * 32)
        self.assertEqual(item["status"], "running")
        self.assertEqual(item["model"], "gemini-3.8-flash")
        self.assertEqual((item["task"], item["tokens"]), (None, None))

    def test_live_dispatch_items_key_stays_run_level_and_validates(self) -> None:
        """IM-2：run 文件 live key 必须是 32hex run 级 dispatch_id，并通过服务端真实验证器。

        生产路径：真实 `_write_run_file` → 真实采集器 `live_dispatch_items` → 真实服务端
        `agent_perf.validate_live`。attempt 层级 id（`<dispatch_id>.<n>`）只进 trace，
        不进 run 文件：否则整个 live 载荷被判 400。
        """
        import importlib.util
        scripts_dir = self._dashboard_scripts_dir()
        if scripts_dir is None:
            self.skipTest("缺少工作区专属 dashboard Skill（collect_agent_perf.py），"
                          "干净检出不含该目录，跳过 live key 采集器断言")
        spec = importlib.util.spec_from_file_location(
            "collect_agent_perf", scripts_dir / "collect_agent_perf.py")
        collector = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(collector)
        api = self._server_agent_perf()
        if api is None:
            self.skipTest("缺少工作区专属 dashboard/multiuser/agent_perf.py，"
                          "干净检出不含该服务端验证器，跳过服务端契约断言")

        # RUN_DIR 改成采集器的真实布局 `<data>/logs/run`，让生产链路逐环对上
        data_dir = self.ws / "data"
        run_dir = data_dir / "logs" / "run"
        run_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(dr, "RUN_DIR", run_dir):
            out = self.ws / "02_方案.md"
            self.ok_body.write_text(proposal_doc(), encoding="utf-8")
            prof = {"name": "p-ok", "argv": [self.ok, "{PROMPT}"], "timeout_s": 30}
            run_id = "f" * 32
            captured: dict = {}
            real_run = dr.subprocess.run

            def fake_run(*args, **kwargs):
                files = list(run_dir.glob("*.json"))
                self.assertEqual(len(files), 1)
                captured["name"] = files[0].stem
                captured.update(json.loads(files[0].read_text(encoding="utf-8")))
                return real_run(*args, **kwargs)

            with mock.patch("tools.dispatch_role.subprocess.run", side_effect=fake_run):
                code, attempts, ok = dr.execute_chain([prof], f"将本次产出写入：{out}", self.ws,
                                                      out, "Architecture", dispatch_id=run_id)
        self.assertTrue(ok)

        # run 文件：文件名与 dispatch_id 都是 run 级 32hex；attempt 序号另存字段
        self.assertEqual(captured["name"], run_id)
        self.assertEqual(captured["dispatch_id"], run_id)
        self.assertEqual(captured["attempt_number"], 1)
        self.assertRegex(captured["dispatch_id"], r"^[0-9a-f]{32}$")
        # attempt 上的 dispatch_id 仍是 run 级（档案配对用），trace 里才是层级 id
        self.assertEqual(attempts[0]["dispatch_id"], run_id)

        # 采集器扫的是运行中的 run 文件：用上面捕获的真实字段复现生产载荷。
        # agent 是服务端 live 契约的必填项：无 agent 的 profile 会写成 null，由采集器
        # 映射为 None——那属另一个既有消费边界，与本条的 live key 无关，这里补真实值。
        captured["agent"] = "claude"
        captured["model"] = "sonnet"
        (run_dir / f"{run_id}.json").write_text(json.dumps(captured, ensure_ascii=False),
                                                encoding="utf-8")
        payload = {"host_id": "a" * 16, "items": collector.live_dispatch_items(data_dir)}
        self.assertEqual([i["key"] for i in payload["items"]], [run_id])
        api.validate_live(payload)  # 不抛 PayloadError 即通过服务端键契约

        # 反例：把层级 id 当 key 必须被服务端拒绝（AC-14 既有消费契约）
        payload["items"][0]["key"] = f"{run_id}.1"
        with self.assertRaises(api.PayloadError) as ctx:
            api.validate_live(payload)
        self.assertEqual(ctx.exception.status, 400)
        self.assertEqual(ctx.exception.field, "$.items[0].key")

    def _dashboard_scripts_dir(self) -> Path | None:
        """采集器脚本目录（`<skills>/*-dashboard/scripts/collect_agent_perf.py`）。

        返回 None = 依赖缺失：dashboard Skill 被 `.gitignore` 排除，干净检出
        （`git archive`）里不存在。依赖缺失时调用方 skip，不判失败（验收 O-1）。
        """
        scripts_dirs = sorted((SYSTEM_ROOT / "skills").glob("*-dashboard/scripts"))
        scripts_dir = next((d for d in scripts_dirs
                            if (d / "collect_agent_perf.py").is_file()), None)
        if scripts_dir is not None:
            sys.path.insert(0, str(scripts_dir))  # 采集器按脚本目录 import perf_state
        return scripts_dir

    def _server_agent_perf(self):
        """真实服务端验证器：dashboard 在工作区根（相对控制面的兄弟目录），按包导入。

        返回 None = 部署缺失（干净检出不含 dashboard/），调用方 skip。
        """
        server = SYSTEM_ROOT.parent / "dashboard" / "multiuser" / "agent_perf.py"
        if not server.is_file():
            return None
        pkg_root = SYSTEM_ROOT.parent
        if str(pkg_root) not in sys.path:
            sys.path.insert(0, str(pkg_root))
        from dashboard.multiuser import agent_perf as api
        return api


class OutLockTests(DispatchRoleTestBase):
    """Tech-176 T11 / 方案 4.4.3：同 `--out` 查重锁。

    协议不变量：`mkdir` 是唯一授权入口；非持有者不删除、不改名、不改写已存在的锁目录；
    pid 退出、目录年龄、旧锁内容都不授予接管权；第二个调度 fail-closed 退出码 4。
    """

    def _out(self) -> Path:
        return self.ws / "02_方案.md"

    def _capsule(self, topic: str = "某主题方案", cid: str = "Tech-901") -> Path:
        return init_capsule.create_capsule(self.ws / "docs", topic, cid, "research")

    def _preset_lock(self, *, pid: int | None, dispatch_id: str = "d" * 32,
                     capsule: str | None = None, raw: str | None = None) -> Path:
        lock = dr._out_lock_dir(self._out())
        lock.mkdir(parents=True, exist_ok=True)
        if raw is not None:
            (lock / "owner.json").write_text(raw, encoding="utf-8")
        else:
            (lock / "owner.json").write_text(json.dumps(
                {"dispatch_id": dispatch_id, "pid": pid, "out": str(self._out()),
                 "capsule": capsule, "started_at": "2026-10-30T00:00:00+00:00"},
                ensure_ascii=False), encoding="utf-8")
        return lock

    def _run(self, capsule: Path | None = None) -> tuple[int, str, str]:
        self.write_config({"architecture-primary": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 30}})
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = dr.run_direct(self.ws, "Architecture", prompt=str(self._out()),
                               out=self._out(), owner="t", capsule=capsule)
        return rc, out.getvalue(), err.getvalue()

    # ---- 协议层 ---------------------------------------------------------

    def test_mkdir_is_the_only_grant(self) -> None:
        """首次 claim 成功即持有；第二次 mkdir 因路径存在而失败，一律拒绝。"""
        out = self._out()
        self.assertIsNone(dr._claim_out(out, "a" * 32, None))
        lock = dr._out_lock_dir(out)
        self.assertTrue(lock.is_dir())
        self.assertTrue(lock.name.endswith(".lock"), "锁目录后缀必须是 .lock，采集器 glob(*.json) 才不会误读")
        reject = dr._claim_out(out, "b" * 32, None)
        self.assertIsNotNone(reject)
        self.assertIn("a" * 32, reject, "owner 可读时报出占用者 dispatch_id")
        # 非持有者不得删除、改名、改写已存在的锁目录
        owner_before = (lock / "owner.json").read_bytes()
        inode_before = lock.stat().st_ino
        dr._release_out(out, "b" * 32)
        self.assertTrue(lock.is_dir())
        self.assertEqual((lock / "owner.json").read_bytes(), owner_before)
        self.assertEqual(lock.stat().st_ino, inode_before)
        # 持有者释放后才可再 claim
        dr._release_out(out, "a" * 32)
        self.assertFalse(lock.exists())
        self.assertIsNone(dr._claim_out(out, "c" * 32, None))

    def test_dead_pid_lock_still_rejects(self) -> None:
        """pid 已退出不授予接管权：仍是退出码 4 + 人工处置步骤。"""
        out = self._out()
        lock = self._preset_lock(pid=999999, capsule=str(self.ws / "cap"))
        reject = dr._claim_out(out, "e" * 32, None)
        self.assertIsNotNone(reject)
        self.assertIn("残留", reject)
        self.assertIn(str(lock), reject)
        self.assertIn("d" * 32, reject, "报出旧 dispatch_id")
        self.assertIn(str(self.ws / "cap"), reject, "报出 owner.json.capsule")
        for step in ("暂停", "确认", "--unmeasure-segment", "删除", "重试"):
            self.assertIn(step, reject, f"报文须含处置步骤「{step}」")
        # O-2：处置步骤须点名同 dispatch_id 的运行态文件，否则看板实时项显示残留运行
        self.assertIn("运行态文件", reject, "处置步骤须含删除 run 文件")
        self.assertIn("RUN_DIR/<旧 dispatch_id>.json", reject,
                      "处置步骤须点名 run 文件路径形态")
        self.assertEqual((lock / "owner.json").read_bytes(),
                         json.dumps({"dispatch_id": "d" * 32, "pid": 999999, "out": str(out),
                                     "capsule": str(self.ws / "cap"),
                                     "started_at": "2026-10-30T00:00:00+00:00"},
                                    ensure_ascii=False).encode("utf-8"),
                         "claim 不得改写锁内容")

    def test_corrupt_or_missing_owner_rejects_without_guessing(self) -> None:
        """owner.json 读不到或损坏：按「锁信息缺失」报告，不按年龄删除、不猜胶囊。"""
        out = self._out()
        self._preset_lock(pid=None, raw="{not json")
        reject = dr._claim_out(out, "f" * 32, None)
        self.assertIsNotNone(reject)
        self.assertIn("缺失或损坏", reject)
        self.assertNotIn("--unmeasure-segment", reject, "没有 capsule 就不给段处置命令")

    def test_null_capsule_gives_no_segment_command(self) -> None:
        """capsule 为 null 时报错不给段处置命令（4.4.3 胶囊定位）。"""
        self._preset_lock(pid=999999, capsule=None)
        reject = dr._claim_out(self._out(), "a" * 32, None)
        self.assertIsNotNone(reject)
        self.assertIn("d" * 32, reject)
        self.assertNotIn("--unmeasure-segment", reject)

    # ---- run 路径接线 ---------------------------------------------------

    def test_live_lock_blocks_second_run_with_exit_4(self) -> None:
        """(a) 预置 pid 存活锁 → 第二个 run 退出码 4，不开段、不写 attempt。"""
        cap = self._capsule()
        self._preset_lock(pid=os.getpid(), capsule=str(cap))
        before_capsule = (cap / "capsule.yaml").read_bytes()
        lock = dr._out_lock_dir(self._out())
        owner_before = (lock / "owner.json").read_bytes()

        rc, _, err = self._run(cap)

        self.assertEqual(rc, 4, "查重拒绝是唯一的前置拒绝，退出码 4")
        self.assertIn("d" * 32, err, "stderr 报出占用者 dispatch_id")
        self.assertEqual((cap / "capsule.yaml").read_bytes(), before_capsule, "不开段")
        self.assertEqual((lock / "owner.json").read_bytes(), owner_before, "锁字节不变")

    def test_stale_lock_blocks_run_and_reports_capsule(self) -> None:
        """(b) 预置 pid 已退出的锁 → 退出码 4，报文含锁目录、胶囊路径、旧 id 与处置步骤。"""
        cap = self._capsule()
        self._preset_lock(pid=999999, capsule=str(cap))
        before_capsule = (cap / "capsule.yaml").read_bytes()
        lock = dr._out_lock_dir(self._out())
        owner_before = (lock / "owner.json").read_bytes()

        rc, _, err = self._run(cap)

        self.assertEqual(rc, 4)
        self.assertIn(str(lock), err)
        self.assertIn(str(cap), err)
        self.assertIn("d" * 32, err)
        self.assertIn("--unmeasure-segment", err)
        self.assertIn("暂停", err)
        self.assertIn("运行态文件", err, "处置步骤须含删除同 dispatch_id 的 run 文件")
        self.assertEqual((cap / "capsule.yaml").read_bytes(), before_capsule, "不开段、不写 attempt")
        self.assertEqual((lock / "owner.json").read_bytes(), owner_before, "锁字节不变")

    def test_different_outs_run_concurrently(self) -> None:
        """(c) 两个不同 --out 并发 → 各自 logged，互不阻塞。"""
        import threading
        results: dict[str, dict] = {}

        def go(key: str, role: str) -> None:
            cap = self._capsule(topic=f"主题{key}", cid=f"Tech-9{key}")
            self.write_config({f"{role.lower()}-primary": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}})
            out = cap / "02_方案.md"
            self.ok_body.write_text(proposal_doc(), encoding="utf-8")
            results[key] = dr.run_direct_result(self.ws, role, prompt=str(out), out=out,
                                                owner="t", capsule=cap)

        threads = [threading.Thread(target=go, args=("1", "Architecture")),
                   threading.Thread(target=go, args=("2", "Architecture"))]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        for key, res in results.items():
            self.assertEqual(res["exit"], dr.EXIT_OK, f"{key}: {res}")
            self.assertEqual(len(res["worklog_refs"]), 1, f"{key} 应各自入账")

    def test_exception_during_execution_releases_lock(self) -> None:
        """(d) 执行中抛异常 → 执行链结束后锁被释放。"""
        cap = self._capsule()
        self.write_config({"architecture-primary": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 30}})
        out = self._out()
        lock = dr._out_lock_dir(out)

        real_run = dr.subprocess.run

        def boom(*args, **kwargs):
            raise RuntimeError("unexpected crash")

        with mock.patch("tools.dispatch_role.subprocess.run", side_effect=boom):
            with self.assertRaises(RuntimeError):
                dr.run_direct_result(self.ws, "Architecture", prompt=str(out), out=out,
                                     owner="t", capsule=cap)
        self.assertFalse(lock.exists(), "异常路径也必须释放自己持有的锁")

    def test_archive_write_failure_releases_out_lock(self) -> None:
        """IM-3：盖章与档案写回之间抛异常 → out 锁也必须释放，否则重试被自己的残留锁拒。

        cwd 必须是胶囊内：档案写回按 cwd 向上定位 capsule.yaml，胶囊外走不到真实写档路径。
        """
        cap = self._capsule()
        self.write_config({"architecture-primary": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}})
        self.ok_body.write_text(proposal_doc(), encoding="utf-8")
        out = cap / "02_方案.md"
        lock = dr._out_lock_dir(out)

        with mock.patch.object(dr.ManifestStore, "update", side_effect=OSError("audit archive write failure")):
            with self.assertRaises(OSError):
                dr.run_direct_result(cap, "Architecture", prompt=str(out), out=out,
                                     owner="t", capsule=cap)
        self.assertFalse(lock.exists(),
                         "档案写失败同样要释放自己的 out 锁；残留锁会让重试退出码 4")
        # 锁已释放 → 同一 --out 可再次 claim（重试不会被自己拒绝）
        self.assertIsNone(dr._claim_out(out, "a" * 32, cap))
        dr._release_out(out, "a" * 32)

    def test_stamp_failure_releases_out_lock(self) -> None:
        """IM-3：盖章（档案写入之前的第一步）抛异常 → out 锁也释放。"""
        cap = self._capsule()
        self.write_config({"architecture-primary": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}})
        self.ok_body.write_text(proposal_doc(), encoding="utf-8")
        out = cap / "02_方案.md"
        lock = dr._out_lock_dir(out)

        with mock.patch.object(dr, "stamp_carrier", side_effect=OSError("carrier stamp failure")):
            with self.assertRaises(OSError):
                dr.run_direct_result(cap, "Architecture", prompt=str(out), out=out,
                                     owner="t", capsule=cap)
        self.assertFalse(lock.exists(), "盖章失败同样要释放自己的 out 锁")

    def test_lock_suffix_not_read_by_live_dispatch_items(self) -> None:
        """(e) 锁目录后缀是 .lock，collect_agent_perf.live_dispatch_items 不读它。"""
        lock = self._preset_lock(pid=os.getpid())
        collector = self.ws / "collect.py"
        collector.write_text(
            "from pathlib import Path\n"
            "def items(run_dir):\n"
            "    return sorted(p.name for p in (Path(run_dir) / 'logs' / 'run').glob('*.json'))\n",
            encoding="utf-8")
        import importlib.util
        spec = importlib.util.spec_from_file_location("collect", collector)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        data_dir = self.ws / "data"
        (data_dir / "logs" / "run").mkdir(parents=True)
        (data_dir / "logs" / "run" / "abc.json").write_text("{}", encoding="utf-8")
        # 锁目录按真实布局放进同一 RUN_DIR
        real_lock = dr._out_lock_dir(self._out())
        real_lock.mkdir(parents=True, exist_ok=True)
        (real_lock / "owner.json").write_text((lock / "owner.json").read_text(), encoding="utf-8")
        found = mod.items(data_dir)
        self.assertIn("abc.json", found)
        self.assertEqual([f for f in found if f.endswith(".lock")], [], "锁目录不得被采集器读到")

    def test_two_takeovers_both_rejected_lock_unchanged(self) -> None:
        """(f) PA-2：两个接管者都读完旧 owner.json → 双方均退出码 4，锁不变。"""
        cap = self._capsule()
        lock = self._preset_lock(pid=999999, capsule=str(cap))
        owner_before = (lock / "owner.json").read_bytes()
        inode_before = lock.stat().st_ino
        before_capsule = (cap / "capsule.yaml").read_bytes()
        self.write_config({"architecture-primary": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 30}})

        seen: list[str] = []
        real_claim = dr._claim_out

        def claim_then_record(out, dispatch_id, capsule):
            reject = real_claim(out, dispatch_id, capsule)
            if reject:
                seen.append(reject)  # 两个候选者都在此读完了旧 owner.json
            return reject

        with mock.patch("tools.dispatch_role._claim_out", side_effect=claim_then_record):
            codes = []
            for _ in range(2):
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    codes.append(dr.run_direct(self.ws, "Architecture", prompt=str(self._out()),
                                               out=self._out(), owner="t", capsule=cap))

        self.assertEqual(codes, [4, 4], "读旧锁不授予任何权利，双方都被拒")
        self.assertGreaterEqual(len(seen), 2)
        self.assertEqual((lock / "owner.json").read_bytes(), owner_before, "锁字节不变")
        self.assertEqual(lock.stat().st_ino, inode_before, "锁 inode 不变")
        self.assertEqual((cap / "capsule.yaml").read_bytes(), before_capsule, "无新段、无新 attempt")

    def test_three_way_interleave_all_rejected(self) -> None:
        """(g) 三方交错 → 三方均退出码 4，无一进入执行链，锁不变。"""
        cap = self._capsule()
        lock = self._preset_lock(pid=999999, capsule=str(cap))
        owner_before = (lock / "owner.json").read_bytes()
        before_capsule = (cap / "capsule.yaml").read_bytes()
        self.write_config({"architecture-primary": {"argv": [self.fail_cmd, "{PROMPT}"], "timeout_s": 30}})
        import threading
        codes: list[int] = []
        guard = threading.Lock()

        def claim_once() -> None:
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                rc = dr.run_direct(self.ws, "Architecture", prompt=str(self._out()),
                                   out=self._out(), owner="t", capsule=cap)
            with guard:
                codes.append(rc)

        threads = [threading.Thread(target=claim_once) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(sorted(codes), [4, 4, 4], "三方均不获准执行")
        self.assertEqual((lock / "owner.json").read_bytes(), owner_before, "锁不变")
        self.assertEqual((cap / "capsule.yaml").read_bytes(), before_capsule, "无新段、无新 attempt")

    def test_cleanup_then_retry_succeeds(self) -> None:
        """(h) 按前置条件清理锁后可正常再跑。"""
        cap = self._capsule()
        self._preset_lock(pid=999999, capsule=str(cap))
        rc, _, _ = self._run(cap)
        self.assertEqual(rc, 4)

        # 前置条件：暂停同 out 调度、确认执行链结束、处置旧段、删锁
        lock = dr._out_lock_dir(self._out())
        (lock / "owner.json").unlink()
        lock.rmdir()
        self.write_config({"architecture-primary": {"argv": [self.ok, "{PROMPT}"], "timeout_s": 30}})
        self.ok_body.write_text(proposal_doc(), encoding="utf-8")
        out = cap / "02_方案.md"
        res = dr.run_direct_result(self.ws, "Architecture", prompt=str(out), out=out,
                                   owner="t", capsule=cap)
        self.assertEqual(res["exit"], dr.EXIT_OK, res)
        self.assertEqual(len(res["worklog_refs"]), 1)
        self.assertFalse(dr._out_lock_dir(out).exists(), "正常退出后锁已释放")
