#!/usr/bin/env python3
"""角色指派三级解析与强约束调度 · 唯一执行入口。

真源定义: rules/角色协作.md「角色指派三级解析与调度门禁」「调度优先序与降级契约」
机器契约: schemas/roles_manifest.schema.json + roles_config.schema.json（含 command_profile）
实施方案: data/docs/20260918_角色指派三级解析与强约束调度方案/01_方案.md (approved, revision 4)

设计不变量（违反任何一条即 fail-closed）:
  1. mode 单向收紧——档案级只允许 strict；graceful 仅第 3 级有效授权，越权/过期/含硬门禁角色一律按 strict;
  2. 档案零命令——命令本体只存第 3 级 command_profiles，档案只存 profile 标识；
  3. 调度五态与审计终态分离——无 waived，豁免仅问题级（经 check_audit_gate.py 校验）;
  4. 并发安全——目录锁 + revision CAS + os.replace 原子写；journal 仅追加审计轨迹，不作恢复载体
     （恢复源是档案自身，见方案 §2.5 人工仲裁 B 收缩）;
  5. 成功判据随产出形态——文档型看交付物写出、目录型另需状态围栏、代码型看 verify 退出码。
     一刀切的"文件存在"对后两类是假门禁（空目录曾一律判 succeeded）。

子命令:
  resolve  解析三级链与生效指派（含依据失效 stale 标记）
  run      执行指派：--assignment <既有ID> | --role <角色> --out <交付物>|--verify <校验profile>
  trace    人读执行轨迹（命令原文、退出码、耗时、输出尾部）
  validate 校验 manifest 档案

退出码: 0=成功 / 2=BLOCKED(硬门禁穷尽须问题级豁免；或 strict×软门禁 aborted：偏好用尽，未改配置，由用户决定) / 3=LOCAL_CARRY(软门禁本地承载：配置 preferences 为空或 graceful 授权) / 4=用法或校验错误
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:  # pragma: no cover - 环境缺 PyYAML 时给出可行动错误
    print("❌ dispatch_role.py 需要 PyYAML 解析 YAML 档案: pip install pyyaml", file=sys.stderr)
    raise

try:
    from . import paths, setup_agents, update_capsule, role_preferences
except ImportError:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import paths  # type: ignore
    import setup_agents  # type: ignore
    import update_capsule  # type: ignore
    import role_preferences  # type: ignore
try:
    from . import resume_context
except ImportError:  # 脚本方式运行：按路径加载，只读复用 _pid_alive（不参与互斥判定）
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import resume_context  # type: ignore

SYSTEM_ROOT = Path(__file__).resolve().parent.parent
ROLES_CONFIG = SYSTEM_ROOT / "data" / "templates" / "roles.yaml"
ACTIVE_CONFIG: Path | None = None  # 测试注入点；生产环境留空用 ROLES_CONFIG
SCHEMA_DIR = SYSTEM_ROOT / "schemas"

HARD_ROLES = role_preferences.HARD_ROLES
READONLY_ROLES = frozenset(("Researcher", "Reviewer", "Maintainer"))
RISK_TIERS = ("light", "standard", "hard_gate")
ALL_ROLES = ("Architecture", "Researcher", "Designer", "Builder", "Reviewer", "Maintainer", "Reporter")
SCHED_STATES = ("pending", "running", "succeeded", "failed", "blocked")
FAILURE_CODES = ("UNCONFIGURED", "SUBAGENT_AUTO", "NOT_EXECUTABLE", "TIMEOUT", "NO_VALID_OUTPUT", "CHAIN_EXHAUSTED", "VERIFY_FAILED")
# 聚合失败码优先级：最能说明「为什么没跑成」的排前
_FAILURE_PRIORITY = {"UNCONFIGURED": 0, "SUBAGENT_AUTO": 1, "NO_VALID_OUTPUT": 2, "TIMEOUT": 3, "NOT_EXECUTABLE": 4, "CHAIN_EXHAUSTED": 5, "VERIFY_FAILED": 6}
SHELL_METACHARS = set(';&|`$><\n')
PROMPT_PLACEHOLDER = "{PROMPT}"
LEASE_SECONDS = 600

EXIT_OK, EXIT_BLOCKED, EXIT_LOCAL, EXIT_USAGE = 0, 2, 3, 4


class UsageError(Exception):
    """参数/档案类错误：main 统一渲染成 stderr「❌ 原因 / 👉 修复建议」，退出码 EXIT_USAGE。"""

    def __init__(self, reason: str, fix: str) -> None:
        super().__init__(reason)
        self.reason, self.fix = reason, fix


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _sha256_str(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8")).hexdigest()


def _sha256_path(path: Path) -> str:
    """文件取内容指纹；目录取"相对路径 + 各文件指纹"的有序摘要。

    实现真源在 dispatch_receipt.content_sha256：档案指纹与回执指纹必须是同一个算法，
    各留一份只会漂移（方案 §4「能引用就不该复制」）。
    """
    return _receipt_module().content_sha256(path)


def _receipt_module():
    """按脚本/包两种运行方式加载 dispatch_receipt。"""
    try:
        from . import dispatch_receipt as mod  # type: ignore # noqa: PLC0415
    except ImportError:
        sys.path.insert(0, str(SYSTEM_ROOT / "tools"))
        import dispatch_receipt as mod  # noqa: PLC0415
    return mod


# ---------------------------------------------------------------- 第 3 级配置

def load_dispatch_config(config_path: Path | None = None) -> dict[str, Any]:
    """读并完整校验第 3 级 roles.yaml；缺失配置仍表示未配置。"""
    if config_path is None:
        config_path = ACTIVE_CONFIG or ROLES_CONFIG
    empty = {"default_dispatch_mode": None, "default_timeout_s": role_preferences.FALLBACK_TIMEOUT_S,
             "roles": {}, "command_profiles": {}, "dispatch_authorizations": [],
             "path": str(config_path), "present": False}
    if not config_path.exists():
        return empty
    try:
        data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise setup_agents.ConfigError(f"无法读取 roles.yaml {config_path}: {exc}") from exc
    if not isinstance(data, dict):
        raise setup_agents.ConfigError(f"roles.yaml 必须是对象: {config_path}")
    errors = setup_agents.schema_errors(data)
    if not errors:
        errors = role_preferences.semantic_errors(data)
    if errors:
        raise setup_agents.ConfigError("roles.yaml 未通过校验：" + "；".join(errors[:3]))
    return {**data, "path": str(config_path), "present": True}


def graceful_grant_valid(config: dict[str, Any], role: str, now: datetime | None = None) -> tuple[bool, str]:
    """校验 graceful 授权记录（§2.8）：缺确认事件/过期/越范围/含硬门禁角色 → 整条无效。"""
    now = now or datetime.now(timezone.utc)
    for grant in config.get("dispatch_authorizations") or []:
        gid = grant.get("id", "?")
        scope = grant.get("scope") or {}
        roles = scope.get("roles") or []
        if role in HARD_ROLES or any(r in HARD_ROLES for r in roles):
            return False, f"授权 {gid} 范围含硬门禁角色，整条无效"
        if role not in roles:
            continue
        if not grant.get("granted_by") or not grant.get("confirm_event"):
            return False, f"授权 {gid} 缺 granted_by/confirm_event，无效"
        until = grant.get("scope", {}).get("until")
        if until:
            try:
                exp = datetime.fromisoformat(until)
                if exp.tzinfo is None:
                    exp = exp.replace(tzinfo=timezone.utc)
                if now > exp:
                    return False, f"授权 {gid} 已于 {until} 过期"
            except ValueError:
                return False, f"授权 {gid} 的 until 非法: {until!r}"
        return True, f"授权 {gid} 有效"
    return False, "无覆盖该角色的授权记录"


# ---------------------------------------------------------------- 档案定位与校验

def find_manifest(cwd: Path) -> tuple[int, Path | None, dict[str, Any] | None]:
    """三级就近定位：1 capsule.yaml::roles_manifest（向上遍历）→ 2 workers.yaml（向上遍历）→ 3 None。"""
    for d in [cwd, *cwd.resolve().parents]:
        cap = d / "capsule.yaml"
        if cap.exists():
            data = yaml.safe_load(cap.read_text(encoding="utf-8")) or {}
            man = data.get("roles_manifest")
            if isinstance(man, dict) and man.get("assignments"):
                return 1, cap, man
    for d in [cwd, *cwd.resolve().parents]:
        w = d / "workers.yaml"
        if w.exists():
            data = yaml.safe_load(w.read_text(encoding="utf-8")) or {}
            man = data.get("roles_manifest")
            if isinstance(man, dict) and man.get("assignments"):
                return 2, w, man
    return 3, None, None


def find_archive_any(cwd: Path) -> tuple[int, Path | None]:
    """定位可建档的档案文件（含 assignments 仍为空的新建胶囊）。

    find_manifest 只认已有指派，新建胶囊的 `assignments: []` 会被判为第 3 级——直跑模式
    要往里写第一条指派，需要的正是这个"档案在、但还没指派"的状态。
    """
    for tier, name in ((1, "capsule.yaml"), (2, "workers.yaml")):
        for d in [cwd, *cwd.resolve().parents]:
            f = d / name
            if not f.exists():
                continue
            try:
                man = (yaml.safe_load(f.read_text(encoding="utf-8")) or {}).get("roles_manifest")
            except yaml.YAMLError:
                continue
            if isinstance(man, dict) and isinstance(man.get("revision"), int):
                return tier, f
    return 3, None


def validate_manifest(man: dict[str, Any]) -> list[str]:
    """结构校验（与 schemas/roles_manifest.schema.json 同构；一致性由 tests 样本集证明）。"""
    errs: list[str] = []
    if not isinstance(man, dict):
        return ["manifest 非对象"]
    allowed = {"mode", "assigned_at", "assigned_by", "revision", "assignments"}
    for k in man:
        if k not in allowed:
            errs.append(f"未知字段: {k}")
    if man.get("mode") not in (None, "strict"):
        errs.append(f"mode 只允许 strict 或省略（单向收紧）: {man.get('mode')!r}")
    for req in ("assigned_at", "assigned_by", "revision", "assignments"):
        if req not in man:
            errs.append(f"缺必填字段: {req}")
    if not isinstance(man.get("revision"), int) or isinstance(man.get("revision"), bool) or man.get("revision", -1) < 0:
        errs.append("revision 须为非负整数")
    if not isinstance(man.get("assignments"), list):
        errs.append("assignments 须为列表")
        return errs
    ids: set[str] = set()
    for i, a in enumerate(man.get("assignments") or []):
        where = f"assignments[{i}]"
        if not isinstance(a, dict):
            errs.append(f"{where} 非对象")
            continue
        a_allowed = {"assignment_id", "role", "command_profile", "target_path", "target_sha256", "deliverable",
                     "deliverable_ref", "verify_profile", "status", "attempts", "deliverable_sha256",
                     "carrier_session_id", "carrier_session_profile", "parent_session_id", "target_digests", "depends_on"}
        for k in a:
            if k not in a_allowed:
                errs.append(f"{where} 未知字段: {k}")
        # target_* 可缺省：调研/方案等无前序受审对象的角色，第一步就是凭空产出，没有可指纹的目标
        for req in ("assignment_id", "role", "command_profile", "status"):
            if req not in a:
                errs.append(f"{where} 缺必填字段: {req}")
        # 代码型角色的产出是一次修订而非一个文件，用 deliverable_ref 代替 deliverable
        if not a.get("deliverable") and not a.get("deliverable_ref"):
            errs.append(f"{where} 缺 deliverable 或 deliverable_ref（二者必居其一）")
        if a.get("role") not in ALL_ROLES:
            errs.append(f"{where} role 非法: {a.get('role')!r}")
        if a.get("status") not in SCHED_STATES:
            errs.append(f"{where} status 非法（无 waived，豁免仅问题级）: {a.get('status')!r}")
        aid = a.get("assignment_id")
        if aid in ids:
            errs.append(f"{where} assignment_id 重复: {aid!r}")
        ids.add(aid)
        if a.get("target_sha256") and not re.fullmatch(r"[0-9a-f]{64}", str(a["target_sha256"])):
            errs.append(f"{where} target_sha256 非 64 位十六进制")
        if a.get("target_digests") is not None:
            if not isinstance(a["target_digests"], dict):
                errs.append(f"{where} target_digests 须为对象")
            else:
                for tk, tv in a["target_digests"].items():
                    if not re.fullmatch(r"[0-9a-f]{64}", str(tv)):
                        errs.append(f"{where} target_digests[{tk!r}] 非 64 位十六进制")
        if a.get("status") == "succeeded" and a.get("deliverable") and not a.get("deliverable_sha256"):
            errs.append(f"{where} succeeded 必须携带 deliverable_sha256")
        for j, att in enumerate(a.get("attempts") or []):
            for req in ("profile", "argv_sha256", "started_at", "ended_at"):
                if req not in att:
                    errs.append(f"{where}.attempts[{j}] 缺必填字段: {req}")
            if att.get("failure_code") and att["failure_code"] not in FAILURE_CODES:
                errs.append(f"{where}.attempts[{j}] failure_code 非法: {att['failure_code']!r}")
    return errs


# ---------------------------------------------------------------- CAS 档案存储

class ManifestStore:
    """目录锁 + revision CAS + os.replace 原子写。journal 仅追加审计轨迹，不作恢复载体。"""

    def __init__(self, archive: Path):
        self.archive = archive
        self.lock_dir = archive.parent / f".{archive.name}.lock"
        self.journal = archive.parent / f".{archive.name}.journal.jsonl"

    def _read_raw(self) -> tuple[dict[str, Any], dict[str, Any]]:
        data = yaml.safe_load(self.archive.read_text(encoding="utf-8")) or {}
        return data, data.get("roles_manifest") or {}

    def acquire(self, owner: str, lease_s: int = LEASE_SECONDS) -> bool:
        try:
            self.lock_dir.mkdir()
        except FileExistsError:
            try:
                seen_ino = self.lock_dir.stat().st_ino
            except OSError:
                return False  # 对方刚释放，本轮让出由调用方重试
            try:
                meta = json.loads((self.lock_dir / "owner.json").read_text(encoding="utf-8"))
                lease = datetime.fromisoformat(meta["lease_until"])
                if lease.tzinfo is None:
                    lease = lease.replace(tzinfo=timezone.utc)
                if datetime.now(timezone.utc) <= lease:
                    return False
            except (OSError, ValueError, KeyError):
                # owner.json 读不到：可能是对方刚 mkdir、尚未写入。按锁目录年龄判，未满租期即视为占用——
                # 此前一律当过期锁挪走，两个进程会同时自认持锁。
                try:
                    if time.time() - self.lock_dir.stat().st_mtime <= lease_s:
                        return False
                except OSError:
                    return False
            # 过期锁恢复：归档锁目录（永不静默删除），档案自身即最后一致态
            stale = self.archive.parent / f".{self.archive.name}.lock.stale-{time.time_ns()}"
            try:
                os.rename(self.lock_dir, stale)
            except OSError:
                return False  # 另一进程已先一步接管
            if stale.stat().st_ino != seen_ino:
                # 判过期到挪走之间，另一进程已接管并新建了锁：挪走的是活锁，原样还回。
                # ponytail: 还回时若又被第三方抢建则放弃还回，三方同时接管才会触发
                try:
                    os.rename(stale, self.lock_dir)
                except OSError:
                    pass
                return False
            try:
                self.lock_dir.mkdir()
            except FileExistsError:
                return False
        (self.lock_dir / "owner.json").write_text(
            json.dumps({"owner": owner, "lease_until": (datetime.now(timezone.utc) + timedelta(seconds=lease_s)).isoformat()}, ensure_ascii=False),
            encoding="utf-8",
        )
        return True

    def release(self) -> None:
        shutil.rmtree(self.lock_dir, ignore_errors=True)

    def update(self, mutator, owner: str) -> dict[str, Any]:
        """持锁 + revision 匹配的原子更新。mutator(manifest) 就地修改；返回更新后 manifest。"""
        data, man = self._read_raw()
        rev = man.get("revision")
        mutator(man)
        if man.get("revision") != rev + 1:
            raise RuntimeError(f"CAS 失败: revision 未按 +1 递增（读 {rev}，写 {man.get('revision')}）——请重读合并重试")
        new_block = yaml.safe_dump({"roles_manifest": man}, allow_unicode=True, sort_keys=False, default_flow_style=False).strip()
        text = self.archive.read_text(encoding="utf-8")
        if re.search(r"^roles_manifest:", text, re.MULTILINE):
            text = re.sub(r"^roles_manifest:.*?(?=^\S|\Z)", lambda _: new_block + "\n\n", text, flags=re.DOTALL | re.MULTILINE)
        else:
            text = text.rstrip() + "\n\n" + new_block + "\n"
        fd, tmp = tempfile.mkstemp(dir=self.archive.parent, prefix=f".{self.archive.name}.tmp-")
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, self.archive)  # 原子替换
        with open(self.journal, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": _now_iso(), "owner": owner, "revision": man["revision"],
                                "assignments": [{"id": a.get("assignment_id"), "status": a.get("status")} for a in man.get("assignments", [])]},
                               ensure_ascii=False) + "\n")
        return man

    def stale_lock_report(self) -> list[Path]:
        return sorted(self.archive.parent.glob(f".{self.archive.name}.lock.stale-*"))


# ---------------------------------------------------------------- profile 解析与执行

def _argv_ok(argv: list[str]) -> bool:
    return bool(argv) and all(isinstance(t, str) and t and not (set(t) & SHELL_METACHARS) for t in argv)


def resolve_profile_chain(profile_name: str, config: dict[str, Any], role: str | None = None) -> list[dict[str, Any]]:
    """解析角色偏好后缀或独立 custom argv 的 fallback 链。

    每条都带上解析后的 `timeout_s`：执行器只认这一个字段，而它按
    profile → 角色级 → default_timeout_s 三级取值（同一 profile 可被多个角色共享，
    超时却按角色定）。在此处物化，执行侧就不必知道三层规则。
    """
    profiles = config.get("command_profiles") or {}
    entry = (config.get("roles") or {}).get(role, {}) if role else {}
    names = entry.get("preferences")
    if names is not None and (not isinstance(names, list) or any(name not in profiles for name in names)):
        return []
    if names is not None and profile_name in names:
        start = names.index(profile_name)
        return [{"name": name, **profiles[name], "preference_number": i + 1,
                 "timeout_s": role_preferences.effective_timeout(config, profiles[name], role)}
                for i, name in enumerate(names) if i >= start]

    chain, seen = [], set()
    name = profile_name
    while name and name not in seen:
        seen.add(name)
        profile = profiles.get(name)
        if not isinstance(profile, dict):
            break
        chain.append({"name": name, **profile,
                      "timeout_s": role_preferences.effective_timeout(config, profile, role)})
        name = profile.get("fallback_profile")
    return chain


def _tier3_default_chain(role: str, config: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """调度总从 preferences[0] 起，失败顺延；preferences 为空即配置声明会话内承载。只读配置。"""
    names = ((config.get("roles") or {}).get(role) or {}).get("preferences")
    if not isinstance(names, list):
        return "UNCONFIGURED", []
    if not names:
        return "SUBAGENT_AUTO", []
    chain = resolve_profile_chain(names[0], config, role)
    return (names[0], chain) if chain else ("UNCONFIGURED", [])


def build_argv(profile: dict[str, Any], prompt: str, resume_session_id: str | None = None,
               prefer_fork: bool = False) -> list[str] | None:
    if resume_session_id:
        if prefer_fork:
            argv, _ = role_preferences.fork_argv(profile, resume_session_id, prompt)
            return argv
        return role_preferences.resume_argv(profile, resume_session_id, prompt)
    try:
        argv = role_preferences.profile_argv(profile)
    except (ValueError, TypeError):
        return None
    if PROMPT_PLACEHOLDER not in argv:
        return None  # 无占位符 → 无法注入任务文本，按不可用处理
    # 元字符只校验 argv 模板本身（禁 shell 字符串与 || 内联）。提示词是数据不是命令——
    # 全程 execvp 传参、无 shell，换行与引号无从注入；对它套同一张表会让任何多行提示词
    # 一律 NOT_EXECUTABLE，即"写了真实调研提示词就必定调度失败"。
    if not _argv_ok(argv):
        return None
    res = [prompt if t == PROMPT_PLACEHOLDER else t for t in argv]
    if "agent" in profile:
        agent = profile["agent"]
        flags = role_preferences.USAGE_FLAGS.get(agent, [])
        res.extend(flags)
    return res


def _executable(argv0: str) -> str | None:
    if os.sep in argv0 or (os.altsep and os.altsep in argv0):
        p = Path(argv0)
        return str(p) if p.is_file() and os.access(p, os.X_OK) else None
    return shutil.which(argv0)


STATE_FENCE = "deliverable-state"
_FENCE_RE = re.compile(r"```" + STATE_FENCE + r"\n(.*?)\n```", re.DOTALL)
FENCE_TEMPLATE = (
    '```' + STATE_FENCE + '\n{\n  "role": "<角色>",\n  "outputs": ["<本次产出的文件相对路径>"],\n'
    '  "self_check": ["<已自检项>"],\n'
    '  "handoff": {\n'
    '    "key_decisions": ["<已定决策>"],\n'
    '    "rejected_alternatives": ["<已排除方案及原因>"],\n'
    '    "touched_files": ["<关键文件:行号>"],\n'
    '    "open_risks": ["<未决风险>"]\n'
    '  }\n}\n```'
)

# 七角色 × 成功判据的穷尽映射。缺映射即 fail-closed——此前 Maintainer 未被任何形态
# 覆盖，运行时只要求「有个标题行」，硬门禁角色实质无判据（审计 M-03）。
#   form:   doc=单文档 / any=文档或目录 / code=无交付物文件，判据交给 verify
#   schema: 交付物须通过 validate_schema（Front Matter + 正文结构判据）
#   fence:  须含该标签的机器状态围栏，且声明的产出经文件系统核验
#   gate:   须通过 check_audit_gate 的完整报告契约
#   doc_type: 交付物的 Front Matter type 必须等于该值。只穷尽角色键还不够——Maintainer
#            曾只有 {form, schema}，交一份结构合规的 Proposal 即判通过，硬门禁角色实
#            质仍无专属判据（复核 M-03）。绑定产出类型把这一类整体关掉，不止 Maintainer。
ROLE_CRITERIA: dict[str, dict[str, Any]] = {
    "Researcher":   {"form": "doc", "schema": True, "doc_type": ("Research", "Report")},
    "Architecture": {"form": "doc", "schema": True, "doc_type": "Proposal"},
    "Designer":     {"form": "any", "schema": True, "fence": STATE_FENCE, "doc_type": "Proposal", "structure": "Design"},
    "Builder":      {"form": "code", "schema": True, "doc_type": "Spec"},
    "Reviewer":     {"form": "doc", "schema": True, "fence": "audit-state", "gate": True, "doc_type": "Audit"},
    "Maintainer":   {"form": "doc", "schema": True, "doc_type": "Report"},
    "Reporter":     {"form": "any", "schema": True, "fence": STATE_FENCE, "doc_type": "Report"},
}
FENCE_REQUIRED_ROLES = {r for r, c in ROLE_CRITERIA.items() if c.get("fence") == STATE_FENCE}
# 校验判据只归代码型角色。放开给所有角色时，`--role Reviewer --verify <任一 exit 0>`
# 能在无任何交付物的情况下写下 status: succeeded——硬门禁被整条绕过（审计 C-01）。
VERIFY_ROLES = {r for r, c in ROLE_CRITERIA.items() if c.get("form") == "code"}


def _fence_body(text: str, label: str) -> tuple[str | None, int]:
    """返回（围栏内容, 出现次数）。多于一个即歧义，调用方按不合规处理。"""
    pattern = _FENCE_RE if label == STATE_FENCE else re.compile(r"```" + re.escape(label) + r"\n(.*?)\n```", re.DOTALL)
    found = pattern.findall(text)
    return (found[0] if found else None), len(found)


def _fence_carrier_file(path: Path) -> Path | None:
    """围栏住在哪个文件里：单文件即自身；目录优先 README.md，否则首个 .md。"""
    if path.is_file():
        return path
    readme = path / "README.md"
    if readme.is_file():
        return readme
    return next((p for p in sorted(path.rglob("*.md")) if p.is_file()), None)


def parse_state_fence(path: Path, label: str = STATE_FENCE) -> dict[str, Any] | None:
    """读取机器状态围栏。机器可判字段与人读叙事物理分离——这条是 audit_report 第 12 轮
    重构的结论（散文解析的格式变体攻击面无界），此处把同一形态推广到其他角色。"""
    target = _fence_carrier_file(path)
    if target is None:
        return None
    body, count = _fence_body(target.read_text(encoding="utf-8", errors="replace"), label)
    if body is None or count != 1:
        return None
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def validate_state_fence(path: Path, role: str) -> list[str]:
    """校验 deliverable-state 围栏并把声明的产出绑到文件系统事实上。

    只检查「是个对象且 outputs 非空」时，`{"outputs":["missing.html"]}` 配任一文件即
    判有效——声明与事实之间没有绑定，围栏就只是一段自述（审计 M-02）。
    """
    container = path if path.is_dir() else path.parent
    carrier = _fence_carrier_file(path)
    if carrier is None:
        return [f"未找到承载围栏的 Markdown 文件（目录型交付物需 README.md）: {path}"]
    body, count = _fence_body(carrier.read_text(encoding="utf-8", errors="replace"), STATE_FENCE)
    if count == 0:
        return [f"缺少 ```{STATE_FENCE}``` 机器状态围栏: {carrier.name}"]
    if count > 1:
        return [f"{carrier.name} 含 {count} 个 {STATE_FENCE} 围栏；须恰好一个，多个即状态歧义"]
    try:
        state = json.loads(body or "")
    except json.JSONDecodeError as exc:
        return [f"{carrier.name} 的围栏不是合法 JSON: {exc}"]
    try:
        from . import validate_schema as vs  # type: ignore # noqa: PLC0415
    except ImportError:
        sys.path.insert(0, str(SYSTEM_ROOT / "tools"))
        import validate_schema as vs  # noqa: PLC0415
    errs = [f"围栏 {e}" for e in vs.validate(state, vs.load_schema("deliverable_state"))]
    if errs:
        return errs
    if state.get("role") != role:
        return [f"围栏 role={state.get('role')!r} 与调度角色 {role!r} 不符"]
    # 不变量是「声明的产出确实是胶囊内一个真实非空文件」，不是「写对了某个基准」。
    # 实测三种基准都有人写：容器相对、胶囊相对、工作区相对——只认一种会把合规产出
    # 判成造假。故按三个基准尝试解析，但最终路径一律必须落在胶囊内，越界照拦。
    capsule = next((d for d in [container, *container.parents] if (d / "capsule.yaml").is_file()), container)
    for rel in state["outputs"]:
        candidates = [(container / rel).resolve(), (capsule / rel).resolve(), (paths.WORKSPACE_ROOT / rel).resolve()]
        inside = [c for c in candidates if _within(c, capsule)]
        if not inside:
            return [f"围栏声明的产出越出胶囊目录: {rel}"]
        if not any(c.is_file() and c.stat().st_size > 0 for c in inside):
            return [f"围栏声明的产出不存在或为空: {rel}（相对 {container} 或 {capsule}）"]
    return []


def _within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _doc_type_issues(path: Path, role: str, expected: str | tuple[str, ...]) -> list[str]:
    """角色的产出类型必须对得上：验收报告不能是一份方案，审计报告不能是一份调研。"""
    try:
        from . import validate_schema as vs  # type: ignore # noqa: PLC0415
    except ImportError:
        sys.path.insert(0, str(SYSTEM_ROOT / "tools"))
        import validate_schema as vs  # noqa: PLC0415
    doc = path if path.is_file() else _fence_carrier_file(path)
    if doc is None or not doc.is_file() or doc.suffix != ".md":
        return []  # 目录内无任何 Markdown：无处判定类型，由围栏/form 判据拦
    fm = vs.parse_front_matter(doc.read_text(encoding="utf-8", errors="replace"))
    if fm is None:
        return [f"{doc.name} 缺 Front Matter，无法判定产出类型"]
    actual = fm.get("type")
    allowed = expected if isinstance(expected, tuple) else (expected,)
    if actual not in allowed:
        exp_str = " 或 ".join(allowed)
        return [f"{role} 的产出类型须为 {exp_str}，实得 {actual!r}（{doc.name}）"]
    return []


def _schema_issues(path: Path, rule_key: str | None = None) -> list[str]:
    """交付物须通过 Front Matter 与正文结构判据。

    结构 schema 此前是离线校验器的死路径——调度只看标题行，方案承诺的「合规写出」
    从未在成功状态转换处求值（审计 M-01）。
    """
    try:
        from . import validate_schema as vs  # type: ignore # noqa: PLC0415
    except ImportError:
        sys.path.insert(0, str(SYSTEM_ROOT / "tools"))
        import validate_schema as vs  # noqa: PLC0415
    targets = [path] if path.is_file() else [p for p in sorted(path.rglob("*.md")) if p.is_file()]
    issues: list[str] = []
    for t in targets:
        if vs.parse_front_matter(t.read_text(encoding="utf-8", errors="replace")) is None:
            continue  # 容器内的附属说明可以没有档头；主交付物缺档头由 form 检查拦
        issues += vs.check_markdown(t, rule_key=rule_key)
    return issues


def _audit_gate_issues(path: Path) -> list[str]:
    """Reviewer 的成功须通过完整审计报告契约，不只是「围栏能解析」。

    围栏存在性与 audit-state schema、外置特权、目标指纹的语义校验此前被拆开，
    却没有在成功状态转换处汇合——`{"arbitrary":true}` 即判有效（审计 C-02）。
    """
    try:
        from . import check_audit_gate as gate  # type: ignore # noqa: PLC0415
    except ImportError:
        sys.path.insert(0, str(SYSTEM_ROOT / "tools"))
        import check_audit_gate as gate  # noqa: PLC0415
    # 签发前不查回执：回执待交付物过判据后才签发，此刻要求 receipt_id 是循环依赖。
    # 受审指纹绑定则必须在此刻查——过期指纹意味着复核的是旧版对象。
    return gate.check_report_file(path, receipt_check=False)


def deliverable_valid(path: Path, role: str | None = None) -> bool:
    """成功判据按角色取。要拿不合格原因用 _deliverable_issues——返回类型不随入参变，
    否则 `assertFalse(deliverable_valid(...))` 这类调用会在元组上静默取真。"""
    return not _deliverable_issues(path, role)


def _deliverable_issues(path: Path, role: str | None) -> list[str]:
    if not path.exists():
        return [f"交付物不存在: {path}"]
    if role is not None and role not in ROLE_CRITERIA:
        return [f"角色 {role!r} 无成功判据映射；缺映射一律 fail-closed，不得按缺省文档分支放宽"]
    crit = ROLE_CRITERIA.get(role or "", {})
    form = crit.get("form", "any")

    if path.is_dir():
        if form == "doc":
            return [f"{role} 的交付物须为单个文档，实得目录: {path}"]
        if not any(p.is_file() for p in path.rglob("*")):
            return [f"目录为空，不构成产出: {path}"]
    else:
        if path.stat().st_size == 0:
            return [f"交付物为空文件: {path}"]
        if path.suffix == ".md" and not any(
            re.match(r"^#{1,6} ", ln) for ln in path.read_text(encoding="utf-8", errors="replace").splitlines()
        ):
            return [f"Markdown 无任何标题行: {path.name}"]

    issues: list[str] = []
    if crit.get("doc_type"):
        issues += _doc_type_issues(path, role or "", crit["doc_type"])
    if crit.get("schema"):
        issues += _schema_issues(path, crit.get("structure"))
    if crit.get("fence") == STATE_FENCE:
        issues += validate_state_fence(path, role or "")
    elif crit.get("fence"):
        if parse_state_fence(path, crit["fence"]) is None:
            issues.append(f"缺少可解析的 ```{crit['fence']}``` 围栏（须恰好一个、内为合法 JSON 对象）")
    if crit.get("gate") and path.is_file():
        issues += [f"审计契约: {e}" for e in _audit_gate_issues(path)]
    return issues


_FRONT_MATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)


def stamp_carrier(path: Path, carrier: str | None, carrier_ref: str | None = "",
                  fallback_reason: str | None = "", audit: bool = False,
                  receipt_id: str | None = "",
                  duration_s: float | None = None) -> bool:
    """把实际承载三元组写回 .md 交付物 Front Matter。

    与 audit_report.schema.json 的 reviewer_mode/reviewer_ref/fallback_reason 同构（该文件
    是本三元组的 Audit 特化形态，两者结构由 tests 机械钉死防漂移）。值来自调度回执而非模型
    自述。

    三种取值语义：非空=写入，`""`=删除该字段，**`None`=不动该字段**。`None` 供失败路径使用：
    没有回执就没有承载事实，不能断言它是谁产出的。此前失败一律盖 `session-local`，把一份
    真由外置 CLI 产出的报告标成会话内自评（复核 B），更早一版还会连带抹掉上一轮的有效回执
    （复核 M-07）——失败只写 `fallback_reason`，承载归承载，两件事不混。
    """
    if path.is_dir():
        # 目录型交付物（Reporter 的汇报容器）本身没有 Front Matter，盖在其 README.md 上；
        # 没有就不盖——档案里仍有承载记录，但产物自身无处可标，如实返回 False。
        readme = path / "README.md"
        return stamp_carrier(readme, carrier, carrier_ref, fallback_reason, audit, receipt_id) if readme.is_file() else False
    if path.suffix != ".md" or not path.exists():
        return False
    text = path.read_text(encoding="utf-8")
    m = _FRONT_MATTER_RE.match(text)
    if not m:
        return False
    block = m.group(1)
    fields: list[tuple[str, Any]] = [("carrier", carrier), ("carrier_ref", carrier_ref), ("fallback_reason", fallback_reason),
                                     ("receipt_id", receipt_id)]
    if duration_s is not None and duration_s > 0:
        fields.append(("duration_s", round(duration_s, 2)))
    if re.search(r"^status:\s*completed\b", block, re.MULTILINE) and not re.search(r"^completed_at:", block, re.MULTILINE):
        fields.append(("completed_at", _now_iso()))
    if audit:
        # 承载信息一并接管 Audit 的特化字段：模型无从知道自己是不是被外置派发的——
        # 实测外置 Reviewer 自述 `reviewer_mode: session`（从它自己看就是个会话）。
        # 让模型写承载等于让它猜，猜错还会触发独立性冲突告警。
        fields += [("reviewer_mode", None if carrier is None else ("external" if carrier != "session-local" else "session")),
                   ("reviewer_ref", carrier_ref)]
    for key, value in fields:
        if value is None:
            continue  # 不动：本次调度对该字段没有可断言的事实
        if not value:
            block = re.sub(rf"^{key}:.*\n?", "", block, flags=re.MULTILINE).rstrip()
            continue
        line = f"{key}: {_yaml_inline(value)}"
        block = (re.sub(rf"^{key}:.*$", line, block, count=1, flags=re.MULTILINE)
                 if re.search(rf"^{key}:", block, re.MULTILINE) else block + "\n" + line)
    path.write_text(f"---\n{block}\n---\n{text[m.end():]}", encoding="utf-8")
    return True


def _yaml_inline(value: Any) -> str:
    """单行 YAML 标量：命令原文含冒号/引号，裸写会让 Front Matter 解析错位。"""
    if isinstance(value, (int, float)):
        return str(value)
    s = str(value)
    return json.dumps(s, ensure_ascii=False) if re.search(r'[:#\'"\n{}\[\]]', s) else s


TRACE_LOG = SYSTEM_ROOT / "data" / "logs" / "dispatch-trace.jsonl"
RUN_DIR = TRACE_LOG.parent / "run"
TRACE_MAX_BYTES = 4 * 1024 * 1024


def trace(record: dict[str, Any], path: Path | None = None) -> None:
    """追加一条可读执行轨迹（argv 原文 + 输出尾部）。

    档案只存 argv_sha256——可证伪，不可还原。人要回答"这条命令到底跑没跑、跑的是什么"，
    需要命令原文。原文含提示词全文，故只落在 data/（不随版本库分发），不进胶囊档案。
    失败一律吞掉：留痕不得反过来阻断被留痕的动作。
    """
    log = path or TRACE_LOG
    try:
        log.parent.mkdir(parents=True, exist_ok=True)
        # 一行约 2KB（提示词 + 输出尾部），无上限会无声长成几十 MB；满了就整体转存
        # 为单个 .1 备份再从头写，不做多代归档——轨迹是排查用的近期证据，不是台账。
        if log.is_file() and log.stat().st_size > TRACE_MAX_BYTES:
            os.replace(log, log.with_suffix(log.suffix + ".1"))
        with open(log, "a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": _now_iso(), **record}, ensure_ascii=False) + "\n")
    except OSError:
        pass

def _write_run_file(dispatch_id: str, info: dict[str, Any]) -> None:
    """原子写入 RUN_DIR/<dispatch_id>.json，记录运行态信息。

    失败一律吞掉：运行态留痕不得反过来阻断主流程调度。
    """
    try:
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(info, ensure_ascii=False, indent=2).encode("utf-8")
        with tempfile.NamedTemporaryFile("wb", dir=str(RUN_DIR), delete=False) as tf:
            tmp_path = Path(tf.name)
            tf.write(payload)
        target_path = RUN_DIR / f"{dispatch_id}.json"
        os.replace(tmp_path, target_path)
    except Exception:
        pass


def _remove_run_file(dispatch_id: str) -> None:
    """删除 RUN_DIR/<dispatch_id>.json，不存在或任何异常都吞掉。"""
    try:
        target_path = RUN_DIR / f"{dispatch_id}.json"
        target_path.unlink(missing_ok=True)
    except Exception:
        pass

# ---------------------------------------------------------------- 同 --out 查重锁（T11）

# 锁目录固定以 .lock 结尾：看板采集器按 glob("*.json") 扫 RUN_DIR
# （collect_agent_perf.py:862），owner.json 在锁目录内，不会被误读成 live item。
OUT_LOCK_SUFFIX = ".lock"
# 人工清理步骤（方案 4.4.3「人工清理前置条件与顺序」）：报告里逐条给出，不自动执行。
# 残留锁（owner 可读）才有 capsule 与旧 dispatch_id，才谈得上「处置段再清锁」；
# 锁信息缺失时只给到「暂停、确认、删锁、重试」，不猜胶囊、不给段处置命令。
_OUT_CLEANUP_STEPS = (
    "① 暂停同一 --out 的新调度；② 确认可能持有该锁的调度及其执行链均已结束"
    "（无法确认就保留锁，不清理）；③ 重新读取 owner.json，若与上面报告的旧 dispatch_id "
    "不同则停止本次清理；④ 按 owner.json 的 capsule 找到同 dispatch_id 的 open 段，执行 "
    "update_capsule.py <capsule> --unmeasure-segment <段 id> --reason \"调度进程中断\"；"
    "⑤ 删除同 dispatch_id 的运行态文件（RUN_DIR/<旧 dispatch_id>.json，即占用者那一份），"
    "否则看板实时项会把它显示为残留运行；⑥ 删除已确认的残留锁目录；⑦ 重试调度。"
)
_OUT_CLEANUP_NO_OWNER = (
    "① 暂停同一 --out 的新调度；② 确认可能持有该锁的调度及其执行链均已结束"
    "（无法确认就保留锁，不清理）；③ 人工确认没有同一 --out 的运行者后，删除该锁目录；"
    "④ 重试调度。不得按目录年龄或锁信息缺失推断可接管。"
)


def _out_lock_dir(out: Path) -> Path:
    """锁目录路径：RUN_DIR/out-<sha256(交付物绝对路径)[:16]>.lock（方案 4.4 判定 6）。"""
    digest = hashlib.sha256(str(Path(out).resolve()).encode("utf-8")).hexdigest()[:16]
    return RUN_DIR / f"out-{digest}{OUT_LOCK_SUFFIX}"


def _read_out_owner(lock_dir: Path) -> dict[str, Any] | None:
    """读锁目录里的 owner.json；缺失、损坏或任何异常一律 None（只用于报错文案）。"""
    try:
        payload = json.loads((lock_dir / "owner.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _claim_out(out: Path, dispatch_id: str, capsule: Path | None) -> str | None:
    """按 4.4.3 声明同一 `--out` 的执行权；返回 None 表示已持有，否则给出拒绝原因。

    `mkdir` 是唯一授权入口：成功才写 owner.json 并进入执行链。写 owner 失败同样拒绝
    （留下的初始化目录按「锁信息缺失」报告，不自动回收）。`mkdir` 因目录已存在而失败时，
    pid 存活与否、目录年龄、旧锁内容都只决定报错文案，不授予接管权。其他 OSError
    （磁盘只读等）按 fail-closed 拒绝。
    """
    lock_dir = _out_lock_dir(out)
    owner_info = {"dispatch_id": dispatch_id, "pid": os.getpid(),
                  "out": str(Path(out).resolve()),
                  "capsule": str(capsule) if capsule is not None else None,
                  "started_at": _now_iso()}
    try:
        lock_dir.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        owner = _read_out_owner(lock_dir)
        holder = (owner or {}).get("dispatch_id") or "<锁信息缺失或正在初始化>"
        if owner is None:
            return (f"❌ 同一 --out 的调度锁已存在且 owner.json 缺失或损坏（无法确认占用者）: {lock_dir}\n"
                    f"👉 处置步骤: {_OUT_CLEANUP_NO_OWNER}")
        pid = owner.get("pid")
        if os.name == "nt":
            state = "占用中或残留（Windows 不探测 pid）"
        else:
            state = "占用中" if resume_context._pid_alive(pid) else "疑似残留锁，须人工确认"
        holder_capsule = owner.get("capsule")
        if holder_capsule:
            extra = f"占用者胶囊: {holder_capsule}\n"
            steps = _OUT_CLEANUP_STEPS
        else:
            extra = "占用者未记录胶囊（无段处置命令）。\n"
            steps = _OUT_CLEANUP_NO_OWNER
        return (f"❌ 同一 --out 已有运行中的调度（{state}），拒绝执行: {lock_dir}\n"
                f"   占用者 dispatch_id: {holder}\n{extra}"
                f"👉 处置步骤: {steps}")
    except OSError as exc:
        return f"❌ 无法创建调度锁 {lock_dir}: {exc}\n👉 修复建议: 检查 {RUN_DIR} 是否可写后重试。"
    try:
        (lock_dir / "owner.json").write_text(json.dumps(owner_info, ensure_ascii=False, indent=2),
                                             encoding="utf-8")
    except OSError as exc:
        return f"❌ 调度锁 owner.json 写入失败（{exc}）: {lock_dir}\n👉 修复建议: 检查 {RUN_DIR} 是否可写后重试。"
    return None


def _out_reject_error(reject: str) -> UsageError:
    """查重拒绝文案 → UsageError：reason 与 fix 分工，避免 CLI 把同一段提示打两遍。"""
    reason, _, fix = reject.partition("\n👉 ")
    return UsageError(reason.removeprefix("❌ ").strip(),
                      fix.removeprefix("处置步骤: ").removeprefix("修复建议: ").strip()
                      or "暂停同一 --out 的新调度，确认执行链结束后人工清理锁目录再重试。")


def _release_out(out: Path, dispatch_id: str) -> None:
    """释放自己持有的锁（方案 4.4.3 release）。

    只在自己的执行链、结段与档案写入都结束后调用；读 owner.json，dispatch_id 是自己的
    才删该文件并 rmdir 锁目录。不是自己的、信息缺失或释放失败都不删其他内容，保留目录
    供人工确认——非持有者不删除、不改名、不改写已存在的锁目录。
    """
    lock_dir = _out_lock_dir(out)
    owner = _read_out_owner(lock_dir)
    if owner is None or owner.get("dispatch_id") != dispatch_id:
        return
    try:
        (lock_dir / "owner.json").unlink(missing_ok=True)
        lock_dir.rmdir()
    except OSError:
        pass


def _attempt_usage(attempt: dict[str, Any]) -> Any:
    """attempt 的 usage：对象或 "unknown"；未执行的 attempt 没有 usage。"""
    usage = attempt.get("usage", "unknown")
    return usage if usage is not None else "unknown"


def _failed_attempt_seconds(attempts: list[dict[str, Any]]) -> int:
    """执行过且未成功的 attempt 时长之和（方案 4.4.2 failed_s）。"""
    return int(round(sum(float(a.get("duration_s") or 0) for a in attempts
                         if "failure_code" in a and a.get("duration_s") is not None)))


def _run_with_segment(cwd: Path, role: str, deliverable: Path | None, capsule: Path | None,
                      execute: Any, dispatch_id: str = "",
                      lock_out: Path | None = None,
                      release_deferred: bool = False,
                      has_external_chain: bool = True) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """两条 run 路径共用的「开段 → 执行 → 结段」接线（Tech-176 T10，方案 4.2）。

    调度自己开自己的段、自己结自己的段，段上写 run 级 dispatch_id。chain 为空
    （LOCAL_CARRY）不开段（D-7）：`has_external_chain=False` 表示本次 run 没有外置执行链
    （`preferences: []` / `configured→local`），没有外置角色劳动可计量——即使 `--verify`
    通过也不开段、不写 worklog，只向 stderr 告警「本地承载·<角色>，无有效工时」，由
    Manager 段计量（方案 D-7）。有链路径严格「开段 → 执行（含 verify）→ 结段」：段的区间
    必须覆盖外置执行时间（IM-7 / AC-1a、AC-1b），`machine_seconds = round(endAt − startAt)`，
    `effective_seconds = machine_seconds − 失败 attempt 秒`（最少 1 秒）。结段失败只向
    stderr 打 ⚠️，不改 outcome 与退出码（方案 4.2 第 7 步、第六节）。工时写入的任何失败都
    不阻断调度（9.4）。
    `dispatch_id` 由调用方给定时与 `--out` 查重锁共用同一个 ID（T11）。
    `lock_out` 给定时本函数持有该 `--out` 的查重锁：异常路径必定释放（否则残留锁
    会让同一 `--out` 一直被拒，须人工清理）；`release_deferred=True` 表示调用方还要
    在档案写回之后自己释放（方案 4.4.3：release 只在自己的执行链、结段与档案写入
    都结束后调用），此时正常路径不在这里释放。
    返回 (execute 的结果, 结段结果)；未开段或结段失败时第二项为 None。
    """
    run_dispatch_id = dispatch_id or uuid.uuid4().hex

    def _release_if_mine(failed: bool) -> None:
        # release_deferred 只推迟正常路径的释放（调用方要在档案写回之后自己释放）；
        # 异常路径必须在这里释放：调用方的释放语句根本执行不到。
        if lock_out is not None and (failed or not release_deferred):
            _release_out(lock_out, run_dispatch_id)

    try:
        if not has_external_chain:
            # D-7：没有外置执行就没有机时。先执行、后判定，但不开段（IM-7）——
            # 分支判断放在执行之前只是为了让「空链」走「不开段」这条路，不是把
            # 执行整体提前；有链路径仍是「开段 → 执行 → 结段」。
            result, attempts = execute(run_dispatch_id)
            # 校验通过只是本地判据，不构成外置角色劳动。
            print(f"⚠️ 本地承载·{role}，无有效工时：本次调度无外置执行链（preferences 为空），"
                  f"未开角色段、未写 worklog；如需计量请由 Manager 段记录（dispatch_id="
                  f"{run_dispatch_id}）。", file=sys.stderr)
            return result, None
        opened = update_capsule.start_dispatch_segment(
            capsule, path=deliverable, dispatch_id=run_dispatch_id, role=role, deliverable=deliverable)
        if opened is None:
            # 开段失败（无胶囊、终态、锁超时、数据异常）：静默，不影响判定
            return execute(run_dispatch_id)[0], None
        # 段的区间必须覆盖真实外置执行（含 verify）：先开段、再执行、再结段。
        result, attempts = execute(run_dispatch_id)
        ended = update_capsule.end_dispatch_segment(
            run_dispatch_id, bool(result.get("succeeded")),
            failed_attempt_seconds=_failed_attempt_seconds(attempts),
            failure_code=result.get("failure_code") or "",
            capsule=opened.get("capsule"))
        if ended is None:
            print(f"⚠️ 角色段结段失败，段停在 open：dispatch_id={run_dispatch_id}，"
                  f"胶囊 {opened.get('capsule')}。请人工执行 "
                  f"update_capsule.py {opened.get('capsule')} --unmeasure-segment <段 id> "
                  f"--reason \"结段失败\" 处置。", file=sys.stderr)
        return result, ended
    except BaseException:
        _release_if_mine(failed=True)
        raise
    else:
        _release_if_mine(failed=False)

def _timeout_error(profile: dict[str, Any], role: str | None) -> str | None:
    """链上每条都已由 resolve_profile_chain 物化 timeout_s；这里只做最终防御。

    校验器（semantic_errors）已在写入前拦过非法值，此处的意义是：绕过校验器的
    调用方（测试注入、手工改档）也不会把非法超时送进 subprocess.run。
    """
    timeout = profile.get("timeout_s")
    if isinstance(timeout, bool) or not isinstance(timeout, int) or not 1 <= timeout <= 7200:
        return "timeout_s 必须为 1..7200 的整数"
    if role in HARD_ROLES and timeout > role_preferences.hard_role_max_timeout(role):
        return f"{role} 的 timeout_s 不得超过 {role_preferences.hard_role_max_timeout(role)}"
    return None


def _format_repair_prompt(deliverable: Path, reasons: list[str]) -> str:
    """构造同会话格式修复增量提示词：只修契约问题，不重写正文。"""
    issues_text = "\n".join(f"- {r}" for r in reasons[:8])
    return (
        f"[契约局部修复] 你刚才产出的交付物 {deliverable} 未通过格式/围栏校验：\n"
        f"{issues_text}\n\n"
        "请仅在既有文件上原地补齐/修正上述结构或围栏问题，保留已有分析与正文内容，不要重写全文或另存副本。"
    )


def _find_saved_session(cwd: Path, role: str, assignment_id: str) -> tuple[str, str] | None:
    """从当前胶囊/workers.yaml 读取同角色、同 assignment_id 的已存 (session_id, profile)。"""
    _, archive, man = find_manifest(cwd)
    if archive is None or not isinstance(man, dict):
        return None
    for item in man.get("assignments") or []:
        if item.get("assignment_id") == assignment_id and item.get("role") == role:
            sid = item.get("carrier_session_id")
            prof = item.get("carrier_session_profile")
            if isinstance(sid, str) and sid and isinstance(prof, str) and prof:
                return sid, prof
    return None


def _find_upstream_session(cwd: Path, assignment_id: str, config: dict[str, Any]) -> dict[str, Any]:
    """按上游 assignment_id 读取其角色、会话 ID 与 (agent, model) 载体对，供 --inherit-from 核验。"""
    _, archive, man = find_manifest(cwd)
    if archive is None or not isinstance(man, dict):
        raise UsageError(f"--inherit-from 未找到活跃指派档案: {assignment_id}", "确认当前目录存在含 roles_manifest 的 capsule.yaml 或 workers.yaml")
    item = next((a for a in (man.get("assignments") or []) if a.get("assignment_id") == assignment_id), None)
    if item is None:
        raise UsageError(f"--inherit-from 指定的上游 assignment_id 不存在: {assignment_id}", "先运行 dispatch_role.py resolve 查看可用 assignment_id")
    sid = item.get("carrier_session_id")
    prof_name = item.get("carrier_session_profile")
    prof = (config.get("command_profiles") or {}).get(prof_name or "") or {}
    pair = (prof.get("agent"), prof.get("model")) if "agent" in prof else None
    return {
        "assignment_id": assignment_id,
        "role": item.get("role") or "",
        "session_id": sid if isinstance(sid, str) and sid else None,
        "profile": prof_name if isinstance(prof_name, str) and prof_name else None,
        "carrier_pair": pair,
    }


def _readonly_tampered(before: dict[str, str], cwd: Path, deliverable: Path) -> list[str]:
    """只读/审计角色执行后检测是否越界改写或删除了非交付物文件。"""
    deliv_res = deliverable.resolve()
    changed = _tampered_paths(before, cwd)
    violations: list[str] = []
    for entry in changed:
        rel = entry.removesuffix("（已删除）")
        p = (cwd / rel).resolve()
        if p == deliv_res or (deliv_res.is_dir() and _within(p, deliv_res)):
            continue
        violations.append(entry)
    return violations


def _create_worktree(cwd: Path, dispatch_id: str) -> tuple[Path, Path, Path]:
    """为代码型角色创建隔离的 detached git worktree，返回 (repo_root, wt_root, exec_cwd)。"""
    if shutil.which("git") is None:
        raise UsageError("未找到 git 命令，无法创建隔离 worktree", "先安装 git（macOS: xcode-select --install）后重试")
    top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=str(cwd), capture_output=True, text=True, timeout=15)
    if top.returncode != 0 or not top.stdout.strip():
        raise UsageError(f"--worktree 需要位于 git 仓库内: {cwd}", "在 git 仓库目录下使用 --worktree，或去掉该参数")
    repo_root = Path(top.stdout.strip()).resolve()
    try:
        rel_cwd = cwd.resolve().relative_to(repo_root)
    except ValueError:
        rel_cwd = Path(".")
    wt_root = Path(tempfile.gettempdir()).resolve() / f"entropaxis-wt-{dispatch_id[:12]}"
    add = subprocess.run(
        ["git", "worktree", "add", "--detach", str(wt_root), "HEAD"],
        cwd=str(repo_root), capture_output=True, text=True, timeout=30,
    )
    if add.returncode != 0:
        raise UsageError(f"创建 git worktree 失败: {(add.stderr or add.stdout).strip()[:200]}",
                         "确认仓库至少有一次提交且 worktree 路径未冲突")
    return repo_root, wt_root, (wt_root / rel_cwd).resolve()


def _remove_worktree(repo_root: Path, wt_root: Path) -> None:
    """尽力清理隔离 worktree；失败不掩盖主流程结果。"""
    try:
        subprocess.run(
            ["git", "worktree", "remove", "--force", str(wt_root)],
            cwd=str(repo_root), capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        pass
    if wt_root.exists():
        shutil.rmtree(wt_root, ignore_errors=True)


def execute_chain(chain: list[dict[str, Any]], prompt: str, cwd: Path, deliverable: Path,
                  role: str | None = None,
                  dispatch_id: str = "",
                  capsule: Path | None = None,
                  resume_session: tuple[str, str] | None = None,
                  readonly_guard: bool = False,
                  inherit_session: dict[str, Any] | None = None) -> tuple[str, list[dict[str, Any]], bool]:
    """执行备选链，返回 (聚合失败码, attempts, succeeded)。

    `dispatch_id` 是 run 级调度 ID（Tech-176 T10）：一次 run 的所有 attempt 共用它，
    trace 记录的 id 升级为 `<dispatch_id>.<n>`（D-1），按前缀即可从轨迹关联到胶囊任务段。
    缺省时自取 uuid4——直接调用 `execute_chain` 的调用方（测试、脚本）不因此失去唯一性。
    `capsule` 是本次 run 实际使用的胶囊目录（Tech-175 M0，Q-4）：只作 run 文件的
    `capsule` 字段，不参与交付物判据，也不从 cwd 或路径反推；为 None 时写 null。
    `resume_session` 为 `(session_id, profile_name)`：仅当当前链条条目的 profile 名与
    之精确匹配且该 agent 支持续接时，以 `--resume` 方式复用该会话（同角色多轮 Cache 复用）。
    """
    run_id = dispatch_id or uuid.uuid4().hex
    invalid = [(prof, _timeout_error(prof, role)) for prof in chain]
    invalid = [(prof, reason) for prof, reason in invalid if reason]
    if invalid:
        attempts = []
        for prof, reason in invalid:
            ordinal = {"preference_number": prof["preference_number"]} if "preference_number" in prof else {}
            attempts.append({**ordinal, "profile": prof.get("name", "<unknown>"),
                             "argv_sha256": _sha256_str(json.dumps(prof)), "started_at": _now_iso(),
                             "ended_at": _now_iso(), "failure_code": "NOT_EXECUTABLE", "detail": reason})
            trace({"role": role, "profile": prof.get("name"), "argv": prof.get("argv"), "executed": False,
                   "failure_code": "NOT_EXECUTABLE", "detail": reason})
        return "NOT_EXECUTABLE", attempts, False
    attempts: list[dict[str, Any]] = []
    codes: set[str] = set()
    for ordinal_no, prof in enumerate(chain, start=1):
        started = _now_iso()
        ordinal = {"preference_number": prof["preference_number"]} if "preference_number" in prof else {}
        resumed_sid: str | None = None
        forked = False
        inherited_parent_sid: str | None = None
        argv: list[str] | None = None
        if resume_session and resume_session[1] == prof["name"]:
            argv = build_argv(prof, prompt, resume_session_id=resume_session[0])
            if argv is not None:
                resumed_sid = resume_session[0]
        elif inherit_session and inherit_session.get("session_id"):
            prof_pair = (prof.get("agent"), prof.get("model")) if "agent" in prof else None
            if prof_pair is not None and prof_pair == inherit_session.get("carrier_pair"):
                f_argv, is_forked = role_preferences.fork_argv(prof, inherit_session["session_id"], prompt)
                if f_argv is not None:
                    argv = f_argv
                    resumed_sid = inherit_session["session_id"]
                    inherited_parent_sid = inherit_session["session_id"]
                    forked = is_forked
        if argv is None:
            argv = build_argv(prof, prompt)
        if argv is None:
            attempts.append({**ordinal, "profile": prof["name"], "argv_sha256": _sha256_str(json.dumps(prof)), "started_at": started,
                             "ended_at": _now_iso(), "failure_code": "NOT_EXECUTABLE", "detail": "argv 缺 {PROMPT} 占位符或含 shell 元字符"})
            trace({"role": role, "profile": prof["name"], "argv": prof.get("argv"), "executed": False,
                   "failure_code": "NOT_EXECUTABLE", "detail": "argv 缺 {PROMPT} 占位符或含 shell 元字符"})
            codes.add("NOT_EXECUTABLE")
            continue
        exe = _executable(argv[0])
        if exe is None:
            attempts.append({**ordinal, "profile": prof["name"], "argv_sha256": _sha256_str(json.dumps(argv)), "started_at": started,
                             "ended_at": _now_iso(), "failure_code": "NOT_EXECUTABLE", "detail": f"{argv[0]!r} 不可执行"})
            trace({"role": role, "profile": prof["name"], "argv": argv, "executed": False,
                   "failure_code": "NOT_EXECUTABLE", "detail": f"{argv[0]!r} 不可执行"})
            codes.add("NOT_EXECUTABLE")
            continue
        t0 = time.time()
        # 开始记录：子进程跑到一半时会话断掉，只有结束记录的话分不清"没跑/在跑/被杀"；
        # resume_context.py 按 dispatch_id 配对，无结束记录时再看 pid 是否存活。
        # 两套 id 各有契约：trace 的 id 是 `<run dispatch_id>.<链上序号>`（D-1 配对/关联）；
        # run 文件的文件名与 dispatch_id 保持 run 级 32hex——看板采集器把它原样当 live key，
        # 服务端验证器只收 32hex/12hex（IM-2：层级 id 会让整个 live 载荷被 400 拒掉）。
        # attempt 序号另存 `attempt_number` 字段，不进键名。
        attempt_id = f"{run_id}.{ordinal_no}"
        trace({"event": "start", "dispatch_id": attempt_id, "pid": os.getpid(), "role": role,
               "profile": prof["name"], "agent": prof.get("agent"), "model": prof.get("model"),
               "cwd": str(cwd), "deliverable": str(deliverable)})
        produces_file = deliverable != cwd
        before = _sha256_path(deliverable) if produces_file and deliverable.exists() else None
        ro_before = (
            _source_fingerprints(cwd)
            if (produces_file and role in READONLY_ROLES and (readonly_guard or (cwd / "capsule.yaml").is_file()))
            else None
        )
        _write_run_file(run_id, {
            "dispatch_id": run_id,
            "attempt_number": ordinal_no,
            "pid": os.getpid(),
            "role": role,
            "profile": prof["name"],
            "agent": prof.get("agent"),
            "model": prof.get("model"),
            "cwd": str(cwd),
            "started_at": started,
            # M0（AC-12，方案 11.4 Q-4）：只增不改。胶囊取本次 run 实际使用的目录
            # （调用方传入，不从 cwd/交付物路径反推）；偏好序号与超时即链上该条实值。
            # 采集器 live_dispatch_items 按键名取值，新增键不影响它的输出。
            "capsule": str(capsule) if capsule is not None else None,
            "preference_number": prof.get("preference_number", ordinal_no),
            "timeout_s": prof["timeout_s"],
        })
        try:
            # stdin 必须显式给 DEVNULL：不给就继承调用者的 stdin，而被调度的 CLI 见 stdin
            # 非 tty 会当成"有管道输入"并读到 EOF 为止——调用者不关闭就永远读不到。实测
            # 外置 Reviewer 卡在 `phase: readPipedInput` 22 分钟零产出，最后以 TIMEOUT 收场，
            # 看起来像模型不行，其实一个字都没开始生成。
            proc = subprocess.run([exe, *argv[1:]], cwd=str(cwd), capture_output=True, text=True,
                                  stdin=subprocess.DEVNULL, timeout=prof["timeout_s"])
            ended = _now_iso()
            # 交付物须由本次调用写出或改写：沿用上一轮的既有文件而退出码 0，会被盖上本 profile 的
            # 承载章并判成功——外置 Reviewer 什么都没做也能记成独立复核。比对须在盖章之前。
            unchanged = produces_file and proc.returncode == 0 and (
                not deliverable.exists() or _sha256_path(deliverable) == before)
            if proc.returncode == 0 and produces_file and not unchanged:
                # 判据要求的承载四字段只有盖章能提供，而盖章此前排在判据之后——被调度的
                # 模型要么猜（方案 §3.3 明说不该让它猜），要么照抄上一轮的旧承载字段才能
                # 过判据；实测第 5 轮 Reviewer 按要求不写这些字段，反被判 NO_VALID_OUTPUT
                # （复核 A）。退出码为 0 时承载事实已经确定——就是这条 profile 产出的——
                # 先盖上，判据于是只评角色自己该产出的内容。receipt_id 清空，等判据过了再签。
                stamp_carrier(deliverable, prof["name"],
                              " ".join(role_preferences.profile_argv_safe(prof)) or prof["name"],
                              "", audit=(role == "Reviewer"), receipt_id="")
            # 代码型无独立交付物文件（deliverable == cwd）时不套文档判据，以子进程退出码为准，最终由 verify 裁定；非代码型角色调度依然执行原交付物判据
            skip_criteria = not produces_file and ROLE_CRITERIA.get(role, {}).get("form") == "code"
            reasons = [] if skip_criteria else (
                ["交付物未被本次调用写出或改写（沿用既有文件不构成本轮产出）"] if unchanged
                else _deliverable_issues(deliverable, role))
            ro_violations: list[str] = []
            if proc.returncode == 0 and ro_before is not None:
                ro_violations = _readonly_tampered(ro_before, cwd, deliverable)
                if ro_violations:
                    reasons.insert(0, f"只读/审计角色越界修改非交付物文件: {', '.join(ro_violations[:8])}")
            ok = proc.returncode == 0 and not reasons
            code = "" if ok else ("NO_VALID_OUTPUT" if proc.returncode == 0 else "CHAIN_EXHAUSTED")
            usage = None
            if "agent" in prof:
                try:
                    usage = role_preferences.parse_usage(proc.stdout or "", prof.get("agent"))
                except Exception:
                    usage = None
            trace({**ordinal, "dispatch_id": attempt_id, "role": role, "profile": prof["name"], "argv": argv,
                   "cwd": str(cwd), "executed": True, "exit_code": proc.returncode, "duration_s": round(time.time() - t0, 1),
                   "deliverable": str(deliverable), "deliverable_valid": not reasons,
                   # 判据不合格要说出是哪一条：只报 NO_VALID_OUTPUT 会让人以为是模型不行
                   "criteria_issues": reasons[:8] or None,
                   "resumed_session_id": resumed_sid,
                   "failure_code": code or None, "usage": usage, "stdout_tail": (proc.stdout or "")[-600:],
                   "stderr_tail": (proc.stderr or "")[-600:]})
            if ok:
                if role == "Reviewer" and produces_file:
                    # 新一轮审计结论可能让方案过审：推进所在胶囊的 lifecycle
                    update_capsule.sync_for(deliverable)
                # T10：执行过的 attempt 入档 run 级 dispatch_id、usage（对象或 "unknown"）
                # 与 duration_s（4.4.3 判定 5 / AC-8）。未执行的 attempt 不写这三项。
                attempts.append({**ordinal, "dispatch_id": run_id, "profile": prof["name"], "argv_sha256": _sha256_str(json.dumps(argv)), "started_at": started,
                                 "ended_at": ended, "exit_code": 0, "duration_s": round(time.time() - t0, 1), "report_sha256": _sha256_path(deliverable),
                                 **({"resumed_session_id": resumed_sid} if resumed_sid else {}),
                                 **({"parent_session_id": inherited_parent_sid, "forked": forked} if inherited_parent_sid else {}),
                                 "usage": usage if usage is not None else "unknown"})
                return "", attempts, True
            attempts.append({**ordinal, "dispatch_id": run_id, "profile": prof["name"], "argv_sha256": _sha256_str(json.dumps(argv)), "started_at": started,
                             "ended_at": ended, "exit_code": proc.returncode, "failure_code": code,
                             "duration_s": round(time.time() - t0, 1),
                             "detail": ("；".join(reasons) or (proc.stderr or ""))[-400:],
                             **({"resumed_session_id": resumed_sid} if resumed_sid else {}),
                             "usage": usage if usage is not None else "unknown"})
            # P0：同会话契约局部修复——进程正常退出、交付物已改写、仅因格式/围栏未过判据，
            # 且拿到了有效 session_id 时，在原会话追加 1 轮增量修复，避免整段推理重做或降级次优模型。
            repair_sid = usage.get("session_id") if isinstance(usage, dict) else None
            if (code == "NO_VALID_OUTPUT" and produces_file and not unchanged and reasons and not ro_violations
                    and isinstance(repair_sid, str) and repair_sid):
                repair_prompt = _format_repair_prompt(deliverable, reasons)
                repair_argv = build_argv(prof, repair_prompt, resume_session_id=repair_sid)
                if repair_argv is not None:
                    r_started = _now_iso()
                    r_t0 = time.time()
                    r_before = _sha256_path(deliverable) if deliverable.exists() else None
                    try:
                        r_proc = subprocess.run([exe, *repair_argv[1:]], cwd=str(cwd), capture_output=True, text=True,
                                                stdin=subprocess.DEVNULL, timeout=prof["timeout_s"])
                        r_ended = _now_iso()
                        r_unchanged = r_proc.returncode == 0 and (not deliverable.exists() or _sha256_path(deliverable) == r_before)
                        if r_proc.returncode == 0 and not r_unchanged:
                            stamp_carrier(deliverable, prof["name"],
                                          " ".join(role_preferences.profile_argv_safe(prof)) or prof["name"],
                                          "", audit=(role == "Reviewer"), receipt_id="")
                        r_reasons = (["交付物未被本次修复改写"] if r_unchanged
                                     else _deliverable_issues(deliverable, role))
                        r_ok = r_proc.returncode == 0 and not r_reasons
                        r_code = "" if r_ok else ("NO_VALID_OUTPUT" if r_proc.returncode == 0 else "CHAIN_EXHAUSTED")
                        r_usage = None
                        if "agent" in prof:
                            try:
                                r_usage = role_preferences.parse_usage(r_proc.stdout or "", prof.get("agent"))
                            except Exception:
                                r_usage = None
                        trace({**ordinal, "dispatch_id": f"{attempt_id}.repair", "role": role, "profile": prof["name"],
                               "argv": repair_argv, "cwd": str(cwd), "executed": True, "exit_code": r_proc.returncode,
                               "duration_s": round(time.time() - r_t0, 1), "deliverable": str(deliverable),
                               "deliverable_valid": not r_reasons, "criteria_issues": r_reasons[:8] or None,
                               "resumed_session_id": repair_sid, "repair": True,
                               "failure_code": r_code or None, "usage": r_usage})
                        if r_ok:
                            if role == "Reviewer":
                                update_capsule.sync_for(deliverable)
                            attempts.append({**ordinal, "dispatch_id": run_id, "profile": prof["name"],
                                             "argv_sha256": _sha256_str(json.dumps(repair_argv)), "started_at": r_started,
                                             "ended_at": r_ended, "exit_code": 0, "duration_s": round(time.time() - r_t0, 1),
                                             "report_sha256": _sha256_path(deliverable),
                                             "resumed_session_id": repair_sid, "repair": True,
                                             "usage": r_usage if r_usage is not None else usage})
                            return "", attempts, True
                        attempts.append({**ordinal, "dispatch_id": run_id, "profile": prof["name"],
                                         "argv_sha256": _sha256_str(json.dumps(repair_argv)), "started_at": r_started,
                                         "ended_at": r_ended, "exit_code": r_proc.returncode, "failure_code": r_code,
                                         "duration_s": round(time.time() - r_t0, 1),
                                         "detail": ("；".join(r_reasons) or (r_proc.stderr or ""))[-400:],
                                         "resumed_session_id": repair_sid, "repair": True,
                                         "usage": r_usage if r_usage is not None else "unknown"})
                    except subprocess.TimeoutExpired:
                        attempts.append({**ordinal, "dispatch_id": run_id, "profile": prof["name"],
                                         "argv_sha256": _sha256_str(json.dumps(repair_argv)), "started_at": r_started,
                                         "ended_at": _now_iso(), "failure_code": "TIMEOUT", "timeout": True,
                                         "duration_s": round(time.time() - r_t0, 1),
                                         "resumed_session_id": repair_sid, "repair": True, "usage": "unknown"})
            codes.add(code)
        except subprocess.TimeoutExpired:
            # 超时拿不到用量：写 "unknown"（AC-8），时长照记——failed 段的机时由它构成。
            attempts.append({**ordinal, "dispatch_id": run_id, "profile": prof["name"], "argv_sha256": _sha256_str(json.dumps(argv)), "started_at": started,
                             "ended_at": _now_iso(), "failure_code": "TIMEOUT", "timeout": True,
                             "duration_s": round(time.time() - t0, 1), "usage": "unknown"})
            trace({"dispatch_id": attempt_id, "role": role, "profile": prof["name"], "argv": argv,
                   "cwd": str(cwd), "executed": True, "failure_code": "TIMEOUT", "duration_s": round(time.time() - t0, 1)})
            codes.add("TIMEOUT")
        finally:
            _remove_run_file(run_id)
    if not codes:
        codes.add("CHAIN_EXHAUSTED")
    aggregate = min(codes, key=lambda c: _FAILURE_PRIORITY[c])
    return aggregate, attempts, False


# ---------------------------------------------------------------- 矩阵裁决

def adjudicate(mode: str, gate: str, failure_code: str) -> dict[str, Any]:
    """调度决策矩阵唯一实现（角色协作.md「角色指派三级解析与调度门禁」）。"""
    if gate == "hard":
        return {"outcome": "blocked", "exit": EXIT_BLOCKED,
                "reason": f"{mode} × 硬门禁 × {failure_code} → blocked；仅问题级 waived_by_user（经 check_audit_gate.py 校验）可解锁会话内承载"}
    if mode == "strict" and failure_code == "SUBAGENT_AUTO":
        return {"outcome": "local_carry", "exit": EXIT_LOCAL, "needs_external_review": False,
                "reason": "strict × 软门禁 × SUBAGENT_AUTO → 按配置会话内承载（preferences 为空）+ attempts 记 configured→local"}
    if mode == "strict":
        return {"outcome": "aborted", "exit": EXIT_BLOCKED, "needs_external_review": False,
                "reason": f"strict × 软门禁 × {failure_code} → aborted：不本地承载；未修改配置；由用户决定调整 preferences 或重试"}
    return {"outcome": "local_carry", "exit": EXIT_LOCAL, "needs_external_review": False,
            "reason": f"graceful × 软门禁 × {failure_code} → 本地承载 + 留痕"}


def _failed_preferences(attempts: list[dict[str, Any]]) -> list[str]:
    """aborted 输出用：每个失败偏好一行「序号 profile 失败码: 原因」。"""
    lines = []
    for a in attempts:
        if not a.get("failure_code"):
            continue
        detail = " ".join(str(a.get("detail") or ("超时" if a.get("timeout") else "")).split())[:160]
        no = a.get("preference_number")
        lines.append(f"{f'{no}. ' if no else ''}{a['profile']} {a['failure_code']}" + (f": {detail}" if detail else ""))
    return lines


def resolve_mode(man: dict[str, Any] | None, config: dict[str, Any], role: str) -> tuple[str, str]:
    if man and man.get("mode") == "strict":
        return "strict", "档案级显式 strict"
    dflt = config.get("default_dispatch_mode")
    if dflt == "graceful":
        ok, why = graceful_grant_valid(config, role)
        return ("graceful", why) if ok else ("strict", f"第 3 级声明 graceful 但{why} → 收紧为 strict")
    if dflt not in ("strict", None):
        return "strict", f"default_dispatch_mode 非法值 {dflt!r} → 硬默认 strict"
    return "strict", "第 3 级缺省/strict → 硬默认 strict"


# ---------------------------------------------------------------- 主流程

def run_assignment_result(cwd: Path, assignment_id: str, prompt: str, ack: str | None, owner: str,
                          resume: bool = False) -> dict[str, Any]:
    cwd = cwd.resolve()
    tier, archive, man = find_manifest(cwd)
    if archive is None or man is None:
        raise UsageError("无第 1/2 级指派档案（三级解析落到第 3 级默认）",
                         "run --assignment 需要档案内既有指派（方案 §2.2-4 建档条件）；无档案请用 run --role <角色> --out <交付物> 直跑")
    config = load_dispatch_config()
    target = [a for a in man.get("assignments", []) if a.get("assignment_id") == assignment_id]
    if not target:
        raise UsageError(f"assignment_id 不存在: {assignment_id}",
                         f"改用已有 ID: {[a.get('assignment_id') for a in man.get('assignments', [])]}")
    a = target[0]
    errs = validate_manifest(man)
    if errs:
        raise UsageError("manifest 校验失败: " + "；".join(errs[:3]) + (f"（共 {len(errs)} 条）" if len(errs) > 3 else ""),
                         f"先运行 dispatch_role.py validate --manifest {archive} 查看全部问题并修正")
    role = a["role"]
    profile_name = a["command_profile"]
    chain = resolve_profile_chain(profile_name, config, role)
    if not chain:
        raise UsageError(f"指派 {assignment_id} 引用的 command_profile 不存在或无效: {profile_name}",
                         "在 roles.yaml 补全该 profile，或改指派的 command_profile（显式 profile 不得回退到角色默认偏好）")
    timeout_errors = [reason for profile in chain if (reason := _timeout_error(profile, role))]
    if timeout_errors:
        raise UsageError(f"指派 {assignment_id} 的 command_profile timeout 无效: " + "；".join(timeout_errors),
                         "修正 roles.yaml 中对应 profile 的 timeout_s")
    mode, mode_why = resolve_mode(man, config, role)
    gate = "hard" if role in HARD_ROLES else "soft"
    target_file: Path | None = None
    if a.get("target_path"):
        target_file = (archive.parent / a["target_path"]).resolve()
        if not target_file.exists():
            raise UsageError(f"target_path 不存在: {target_file}", "恢复该文件，或更新指派的 target_path")
        actual = _receipt_module().target_sha256(target_file)
        if actual != a["target_sha256"]:
            raise UsageError(f"target_sha256 与当前对象不符（档案 {a['target_sha256'][:12]}，实际 {actual[:12]}）",
                             "依据已变更，succeeded 失效回 pending（方案 §2.5）；更新指纹后重跑")
    if not a.get("deliverable"):
        raise UsageError(f"指派 {assignment_id} 只有 deliverable_ref（代码型），无交付物文件可判",
                         "代码型角色用 run --role Builder --verify <校验profile> 直跑")
    deliverable = (archive.parent / a["deliverable"]).resolve()

    # T11：同 --out 查重（4.4.3）。占用/残留/信息缺失一律 fail-closed 拒绝执行，
    # 退出码 4；不开段、不写 attempts、不改锁与胶囊。
    run_dispatch_id = uuid.uuid4().hex
    seg_capsule = update_capsule._find_capsule_for_dispatch(None, deliverable)
    if (reject := _claim_out(deliverable, run_dispatch_id, seg_capsule)) is not None:
        raise _out_reject_error(reject)

    source = "profile"
    bound = _bind_prompt(prompt, role, deliverable, target_file, cwd)
    saved_session: tuple[str, str] | None = None
    if resume and a.get("carrier_session_id") and a.get("carrier_session_profile"):
        saved_session = (str(a["carrier_session_id"]), str(a["carrier_session_profile"]))
    # T10：角色段由调度自开自结（方案 4.2）。开段在验证前、结段在档案写入后，
    # 中间整段执行链都算在本 dispatch_id 的段里。
    def run_chain(chain_dispatch_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        failure, chain_attempts, chain_ok = execute_chain(
            chain, bound, cwd, deliverable, role, dispatch_id=chain_dispatch_id,
            capsule=seg_capsule, resume_session=saved_session)
        return ({"succeeded": chain_ok, "failure_code": failure, "attempts": chain_attempts}, chain_attempts)

    chain_result, ended = _run_with_segment(cwd, role, deliverable, seg_capsule, run_chain,
                                            dispatch_id=run_dispatch_id, lock_out=deliverable,
                                            release_deferred=True, has_external_chain=bool(chain))
    attempts = chain_result.get("attempts") or []
    failure, succeeded = chain_result["failure_code"], chain_result["succeeded"]

    ok_attempt = next((x for x in reversed(attempts) if "failure_code" not in x), None) if succeeded else None
    carrier = ok_attempt["profile"] if ok_attempt else "session-local"
    session_id = (ok_attempt.get("usage") or {}).get("session_id") if (ok_attempt and isinstance(ok_attempt.get("usage"), dict)) else None
    resumed = bool(ok_attempt and ok_attempt.get("resumed_session_id"))
    carrier_ref = _profile_command_text(carrier, config) if carrier != "session-local" else "当前会话 Agent"
    # 档案声明了 target_path 就必须把它绑进回执，否则同一份报告走 run 与 run_direct
    # 两条路径会得到"绑定/未绑定受审对象"两种回执，门禁的 C-03 校验随入口而变。
    # T11：`--out` 查重锁从这里起由本函数负责释放。盖章、档案 acquire/update 任何一步
    # 抛异常，都必须先释放自己的锁再向上抛——否则残留锁会让同一 --out 的重试被自己
    # 拒绝（IM-3，方案 4.4.3 release finally）。manifest 锁不代替 out 锁。
    try:
        receipt = _issue_receipt(role, attempts, deliverable, target_file, carrier, carrier_ref) if succeeded else {}
        # 先盖章再取指纹。失败时承载三项一律传 None（不动）：没有回执就没有承载事实。
        stamped = stamp_carrier(deliverable,
                                carrier if succeeded else None,
                                carrier_ref if succeeded else None,
                                "" if succeeded else _FAILURE_TO_REASON.get(failure, ""),
                                audit=(role == "Reviewer"),
                                receipt_id=receipt.get("receipt_id", "") if succeeded else None)

        store = ManifestStore(archive)
        if not store.acquire(owner):
            raise UsageError(f"档案被有效锁占用: {store.lock_dir}", "等锁持有者结束，或确认租约过期后重试")

        def mutate(m: dict[str, Any]) -> None:
            m["revision"] = int(m.get("revision", 0)) + 1
            for item in m.get("assignments", []):
                if item.get("assignment_id") == assignment_id:
                    item.setdefault("attempts", [])
                    if ack:
                        item["attempts"].append({"profile": f"ack:{ack}", "argv_sha256": _sha256_str(ack or ""), "started_at": _now_iso(), "ended_at": _now_iso(),
                                                 "detail": "问题级豁免引用（有效性由 check_audit_gate.py 校验）"})
                    item["attempts"].extend(attempts)
                    if succeeded:
                        item["status"] = "succeeded"
                        item["deliverable_sha256"] = _sha256_path(deliverable)
                        if session_id and carrier != "session-local":
                            item["carrier_session_id"] = session_id
                            item["carrier_session_profile"] = carrier
                    else:
                        item["status"] = "blocked" if adjudicate(mode, gate, failure)["outcome"] == "blocked" else "failed"

        try:
            updated = store.update(mutate, owner)
        finally:
            store.release()
    finally:
        # T11：release 只在自己的执行链、结段与档案写入都结束后调用（方案 4.4.3）。
        _release_out(deliverable, run_dispatch_id)

    # T10：角色段已由上面的「开段→执行→结段」结掉，`worklog_refs` 取结段结果。
    worktime: dict[str, Any] | None = ended

    if succeeded:
        return {"outcome": "succeeded", "tier": tier, "role": role, "gate": gate, "mode": mode, "source": source,
                "selected_preference": next((x.get("preference_number") for x in reversed(attempts) if "failure_code" not in x), None),
                "carrier": carrier, "carrier_ref": carrier_ref, "carrier_stamped": stamped,
                "receipt_id": receipt.get("receipt_id") or None, "receipt_signed": receipt.get("mac", "") not in ("", "unsigned"),
                "session_id": session_id, "resumed": resumed,
                "deliverable": str(deliverable), "deliverable_sha256": _sha256_path(deliverable), "revision": updated["revision"],
                "worklog_refs": (worktime or {}).get("worklog_refs") or [], "exit": EXIT_OK}
    verdict = adjudicate(mode, gate, failure)
    return {"outcome": verdict["outcome"], "tier": tier, "role": role, "mode": f"{mode}（{mode_why}）", "gate": gate,
            "failure_code": failure, "reason": verdict["reason"], "needs_external_review": verdict.get("needs_external_review", False),
            "attempts": len(attempts), "exit": verdict["exit"],
            "worklog_refs": (ended or {}).get("worklog_refs") or [],
            **({"failed_preferences": _failed_preferences(attempts)} if verdict["outcome"] == "aborted" else {})}


def run_direct_result(cwd: Path, role: str, prompt: str, out: Path | None, owner: str,
                      target: Path | None = None, verify: str | None = None,
                      capsule: Path | None = None, resume: bool = False,
                      targets: list[Path] | None = None,
                      depends_on: list[str] | None = None,
                      with_capsule_prefix: bool = False,
                      prompt_file: Path | None = None,
                      risk_tier: str = "standard",
                      worktree: bool = False,
                      cleanup_worktree: bool = False,
                      readonly_guard: bool = False,
                      inherit_from: str | None = None) -> dict[str, Any]:
    """直跑模式：第 3 级解析 → 执行 → 判据裁定 → 指派记录由工具落笔。

    此前调度一次必须先手写 assignment YAML 并算 target_sha256，而调研/方案类角色根本
    没有前序受审对象——建档成本高到规则拧不过摩擦力，外置 CLI 事实上从不被调用。建档
    要求不取消，改由工具写（capsule.yaml 注释早已声明 assignments "由 dispatch_role.py
    写入/更新"）；档案不存在时只打回执，不擅自造容器。

    成功判据按角色产出形态取：文档型看交付物是否合规写出；目录型另需机器状态围栏；
    代码型（verify）以校验命令退出码为准——"文件存在"对 Builder 毫无意义。
    """
    cwd = cwd.resolve()
    if risk_tier not in RISK_TIERS:
        raise UsageError(f"非法 --risk-tier: {risk_tier!r}", f"仅允许 {RISK_TIERS}")
    if risk_tier == "light" and role in HARD_ROLES:
        raise UsageError(f"硬门禁角色 {role} 不允许 light 风险分级", "改用 standard 或 hard_gate")
    if inherit_from and role in HARD_ROLES:
        raise UsageError(f"硬门禁角色 {role} 严禁跨角色继承上游会话", "去掉 --inherit-from，硬门禁角色仅允许经 --resume 复用自身会话")
    if inherit_from and resume:
        raise UsageError("--resume 与 --inherit-from 二选一", "同角色续接用 --resume，跨角色继承用 --inherit-from")
    if worktree and role not in VERIFY_ROLES:
        raise UsageError(f"--worktree 只适用于代码型角色 {sorted(VERIFY_ROLES)}，实得 {role}", "去掉 --worktree")
    if risk_tier == "light":
        resume = True
    if risk_tier == "hard_gate":
        readonly_guard = True
    if verify and role not in VERIFY_ROLES:
        raise UsageError(f"--verify 只适用于 {sorted(VERIFY_ROLES)}，实得 {role}", "去掉 --verify，或改用代码型角色")
    if out is None and role in HARD_ROLES:
        raise UsageError(f"硬门禁角色 {role} 无交付物不得调度", "加 --out <交付物路径>")
    deliverable = (out if out is None or out.is_absolute() else cwd / out)
    deliverable = deliverable.resolve() if deliverable is not None else None
    target_file = (target if target is None or target.is_absolute() else cwd / target)
    target_file = target_file.resolve() if target_file is not None else None
    if target_file is not None and not target_file.exists():
        raise UsageError(f"--target 不存在: {target_file}", "核对 --target 路径（相对 --cwd）")
    extra_targets: list[Path] = []
    for raw_t in targets or []:
        tp = (raw_t if raw_t.is_absolute() else cwd / raw_t).resolve()
        if not tp.exists():
            raise UsageError(f"--targets 中文件不存在: {tp}", "核对 --targets 路径（相对 --cwd）")
        if tp != target_file and tp not in extra_targets:
            extra_targets.append(tp)
    all_targets: list[Path] = ([target_file] if target_file is not None else []) + extra_targets
    if target_file is None and all_targets:
        target_file = all_targets[0]
        extra_targets = all_targets[1:]
    config = load_dispatch_config()
    mode, mode_why = resolve_mode(None, config, role)
    if risk_tier == "hard_gate":
        mode, mode_why = "strict", "risk_tier=hard_gate 强制 strict"
    gate = "hard" if role in HARD_ROLES else "soft"
    source, chain = _tier3_default_chain(role, config)

    # T11：同 --out 查重（4.4.3）。只有带 `--out` 的调度设锁；占用/残留/信息缺失
    # 一律 fail-closed 拒绝执行（退出码 4），不开段、不写 attempts、不改锁与胶囊。
    seg_capsule = capsule or update_capsule._find_capsule_for_dispatch(None, deliverable)
    run_dispatch_id = uuid.uuid4().hex
    if deliverable is not None:
        if (reject := _claim_out(deliverable, run_dispatch_id, seg_capsule)) is not None:
            raise _out_reject_error(reject)

    # T10：角色段由调度自开自结（方案 4.2 第 4–7 步）。开段 → 执行链 + verify → 结段
    # 全在同一个 run 级 dispatch_id 内：verify 失败即整次调度失败，写 failed 段。
    # chain 为空（LOCAL_CARRY）不开段（D-7）。

    key = str(deliverable) if deliverable is not None else f"{role}:{verify or ''}:{target_file}"
    aid = f"{role}-{_sha256_str(key)[:8]}"  # 同一交付物重跑复用同一 ID，禁重编号
    saved_session = _find_saved_session(cwd, role, aid) if resume else None
    upstream_session: dict[str, Any] | None = None
    inherit_skipped_reason: str | None = None
    effective_prompt = prompt
    if inherit_from:
        upstream_session = _find_upstream_session(cwd, inherit_from, config)
        if not upstream_session.get("session_id"):
            inherit_skipped_reason = "no_upstream_session"
            upstream_session = None
        else:
            chain_pairs = {(p.get("agent"), p.get("model")) for p in chain if "agent" in p}
            if upstream_session.get("carrier_pair") not in chain_pairs:
                inherit_skipped_reason = "carrier_mismatch"
                upstream_session = None
            else:
                up_role = upstream_session.get("role") or "上游角色"
                effective_prompt = (
                    f"[角色切换] 上游 {up_role}（{inherit_from}）阶段已冻结，你现在是 {role}，"
                    f"禁止沿用上一角色动作惯性，严格执行 {role} 职责。\n\n" + prompt
                )

    capsule_prefix_text = ""
    prefix_sha256: str | None = None
    if with_capsule_prefix and seg_capsule is not None and seg_capsule.is_dir():
        try:
            from . import build_capsule_context as bcc  # type: ignore # noqa: PLC0415
        except ImportError:
            sys.path.insert(0, str(SYSTEM_ROOT / "tools"))
            import build_capsule_context as bcc  # noqa: PLC0415
        capsule_prefix_text, prefix_sha256 = bcc.build_prefix_pack(seg_capsule)
        if not capsule_prefix_text:
            prefix_sha256 = None

    bound_prompt_sha256: str | None = None
    wt_repo: Path | None = None
    wt_root: Path | None = None
    exec_cwd = cwd
    if worktree:
        wt_repo, wt_root, exec_cwd = _create_worktree(cwd, run_dispatch_id)

    def run_chain(chain_dispatch_id: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        nonlocal bound_prompt_sha256
        chain_attempts: list[dict[str, Any]] = []
        if chain:
            bound = _bind_prompt(
                effective_prompt, role, deliverable, target_file, exec_cwd,
                extra_targets=extra_targets,
                capsule_prefix=capsule_prefix_text or None,
            )
            bound_prompt_sha256 = _sha256_str(bound)
            if prompt_file is not None:
                pf = prompt_file if prompt_file.is_absolute() else (cwd / prompt_file)
                pf.parent.mkdir(parents=True, exist_ok=True)
                pf.write_text(bound, encoding="utf-8")
            # 无交付物文件（代码型）：先让外置 CLI 跑完，判据交给 verify
            chain_target = exec_cwd if deliverable is None else deliverable
            failure, chain_attempts, succeeded = execute_chain(chain, bound, exec_cwd, chain_target, role,
                                                              dispatch_id=chain_dispatch_id,
                                                              capsule=seg_capsule,
                                                              resume_session=saved_session,
                                                              readonly_guard=readonly_guard,
                                                              inherit_session=upstream_session)
        else:
            # preferences 为空：配置声明会话内承载，没有外部执行（D-7 不开段）
            failure, succeeded = source, False
            if source == "SUBAGENT_AUTO":
                now = _now_iso()
                chain_attempts.append({"profile": "configured→local", "argv_sha256": _sha256_str("configured→local"),
                                       "started_at": now, "ended_at": now, "failure_code": "SUBAGENT_AUTO",
                                       "detail": "roles.preferences 为空：配置声明会话内承载"})
        # verify 与链是否为空无关：没有外置执行时校验命令仍是唯一的成功判据
        verify_res: dict[str, Any] | None = None
        if verify:
            verify_res = run_verify(verify, config, exec_cwd, role)
            succeeded = bool(verify_res["passed"])
            failure = "" if succeeded else verify_res["failure_code"]
            chain_attempts.append({"profile": f"verify:{verify}", "argv_sha256": verify_res["argv_sha256"],
                                   "started_at": verify_res["started_at"], "ended_at": verify_res["ended_at"],
                                   "exit_code": verify_res.get("exit_code"),
                                   **({} if succeeded else {"failure_code": failure,
                                                            "detail": verify_res.get("detail", "")[-400:]})})
        return ({"succeeded": succeeded, "failure_code": failure,
                 "attempts": chain_attempts, "verify_result": verify_res}, chain_attempts)

    chain_result, ended = _run_with_segment(cwd, role, deliverable, seg_capsule, run_chain,
                                            dispatch_id=run_dispatch_id, lock_out=deliverable,
                                            release_deferred=True, has_external_chain=bool(chain))
    failure, attempts, succeeded = chain_result["failure_code"], chain_result["attempts"], chain_result["succeeded"]
    verify_result = chain_result["verify_result"]

    ok_attempt = next((a for a in reversed(attempts) if "failure_code" not in a and not a["profile"].startswith("verify:")), None)
    carrier = ok_attempt["profile"] if (succeeded and ok_attempt) else "session-local"
    session_id = (ok_attempt.get("usage") or {}).get("session_id") if (succeeded and ok_attempt and isinstance(ok_attempt.get("usage"), dict)) else None
    resumed = bool(ok_attempt and ok_attempt.get("resumed_session_id"))
    parent_session_id = ok_attempt.get("parent_session_id") if (succeeded and ok_attempt) else None
    forked = bool(ok_attempt and ok_attempt.get("forked"))
    carrier_ref = _profile_command_text(carrier, config) if carrier != "session-local" else "当前会话 Agent"
    fallback_reason = "" if succeeded else _FAILURE_TO_REASON.get(failure, "")
    verdict = {"outcome": "succeeded", "exit": EXIT_OK} if succeeded else adjudicate(mode, gate, failure)
    status = "succeeded" if succeeded else ("blocked" if verdict["outcome"] == "blocked" else "failed")
    # T10：角色段已由上面的「开段→执行→结段」结掉，`worklog_refs` 取结段结果。
    worktime: dict[str, Any] | None = ended
    # T11：`--out` 查重锁从这里起由本函数负责释放。盖章、回执签发、档案 acquire/update
    # 任何一步抛异常，都必须先释放自己的锁再向上抛——否则残留锁会让同一 --out 的重试
    # 被自己拒绝（退出码 4），只能人工清锁（IM-3，方案 4.4.3 release finally）。
    # manifest 锁（`store.release()`）只管档案目录锁，不代替 out 锁。
    try:
        receipt = _issue_receipt(role, attempts, deliverable, target_file, carrier, carrier_ref) if succeeded else {}
        duration_s = ok_attempt.get("duration_s") if (succeeded and ok_attempt) else None
        stamped = (stamp_carrier(deliverable,
                                 carrier if succeeded else None,
                                 carrier_ref if succeeded else None,
                                 fallback_reason,
                                 audit=(role == "Reviewer"),
                                 receipt_id=receipt.get("receipt_id", "") if succeeded else None,
                                 duration_s=duration_s)
                   if deliverable is not None else False)

        tier, archive = find_archive_any(cwd)
        archived = False
        archive_error = None
        if archive is not None:
            store = ManifestStore(archive)
            if store.acquire(owner):
                def mutate(m: dict[str, Any]) -> None:
                    m["revision"] = int(m.get("revision", 0)) + 1
                    m.setdefault("assignments", [])
                    rec = next((x for x in m["assignments"] if x.get("assignment_id") == aid), None)
                    if rec is None:
                        rec = {"assignment_id": aid, "role": role,
                               "command_profile": source if chain else f"{role.lower()}-1",
                               "status": status, "attempts": []}
                        m["assignments"].append(rec)
                    else:
                        rec["status"] = status
                        rec.setdefault("attempts", [])
                    if deliverable is not None:
                        rec["deliverable"] = os.path.relpath(deliverable, archive.parent)
                    if verify:
                        # 代码型产出散在多文件，修订标识与文档交付物并存而非二选一
                        rec["verify_profile"] = verify
                        rec["deliverable_ref"] = _workspace_ref(cwd)
                    elif deliverable is None:
                        rec["deliverable_ref"] = _workspace_ref(cwd)
                    if target_file is not None:
                        # 依据指纹：依据变了，既有 succeeded 即失效（resolve 会标 stale）
                        rec["target_path"] = os.path.relpath(target_file, archive.parent)
                        rec["target_sha256"] = _receipt_module().target_sha256(target_file)
                    if all_targets:
                        rec["target_digests"] = {
                            os.path.relpath(tp, archive.parent): _receipt_module().target_sha256(tp)
                            for tp in all_targets
                        }
                    # P2 DAG 依赖：显式 --depends-on 与按 deliverable 路径自动推断的上游 assignment_id 合并
                    inferred_deps: list[str] = list(depends_on or [])
                    target_rels = {os.path.relpath(tp, archive.parent) for tp in all_targets}
                    for other in m.get("assignments") or []:
                        oid = other.get("assignment_id")
                        if oid and oid != aid and other.get("deliverable") in target_rels and oid not in inferred_deps:
                            inferred_deps.append(oid)
                    if inferred_deps:
                        rec["depends_on"] = inferred_deps
                    if target_file is not None:
                        # 依据指纹随每次执行留痕：assignment 上的 target_* 只反映最新一跳，
                        # 「这版方案当初基于哪份调研」必须在执行记录里查得到。
                        for at in attempts:
                            at.setdefault("target_sha256", _receipt_module().target_sha256(target_file))
                    rec["attempts"].extend(attempts)
                    if succeeded and deliverable is not None:
                        rec["deliverable_sha256"] = _sha256_path(deliverable)
                    if succeeded and session_id and carrier != "session-local":
                        rec["carrier_session_id"] = session_id
                        rec["carrier_session_profile"] = carrier
                    if succeeded and parent_session_id:
                        rec["parent_session_id"] = parent_session_id
                try:
                    store.update(mutate, owner)
                    archived = True
                finally:
                    store.release()
            else:
                archive_error = f"档案被有效锁占用，本次指派未落笔: {store.lock_dir}"

        receipt = {"outcome": verdict["outcome"], "role": role, "gate": gate, "mode": f"{mode}（{mode_why}）",
                   "carrier": None if verdict["outcome"] == "aborted" else carrier, "carrier_ref": carrier_ref, "carrier_stamped": stamped,
                   "selected_preference": ok_attempt.get("preference_number") if succeeded and ok_attempt else None,
                   "receipt_id": receipt.get("receipt_id") or None, "receipt_signed": receipt.get("mac", "") not in ("", "unsigned"),
                   "session_id": session_id, "resumed": resumed,
                   "parent_session_id": parent_session_id, "forked": forked,
                   "inherit_skipped_reason": inherit_skipped_reason,
                   "prefix_sha256": prefix_sha256, "prompt_sha256": bound_prompt_sha256,
                   "risk_tier": risk_tier,
                   "worktree_path": str(wt_root) if (wt_root is not None and succeeded and not cleanup_worktree) else None,
                   "deliverable": str(deliverable) if deliverable else None,
                   "target": str(target_file) if target_file else None,
                   "archived": archived, "archive_error": archive_error, "tier": tier, "failure_code": failure or None,
                   "fallback_reason": fallback_reason or None, "reason": verdict.get("reason", ""),
                   "needs_external_review": verdict.get("needs_external_review", False), "attempts": len(attempts)}
        if verdict["outcome"] == "aborted":
            receipt["failed_preferences"] = _failed_preferences(attempts)
        receipt["worklog_refs"] = (worktime or {}).get("worklog_refs") or []
        if verify_result is not None:
            receipt["verify"] = {"profile": verify, "passed": verify_result["passed"], "exit_code": verify_result.get("exit_code")}
        receipt["exit"] = verdict["exit"]
    finally:
        # T11：释放自己的锁（release 只在自己的执行链、结段与档案写入都结束后调用）。
        if deliverable is not None:
            _release_out(deliverable, run_dispatch_id)
        if wt_repo is not None and wt_root is not None and (not succeeded or cleanup_worktree):
            _remove_worktree(wt_repo, wt_root)
    return receipt



def _fmt(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (list, tuple)):
        return ",".join(_fmt(x) for x in v)
    s = str(v)
    return json.dumps(s, ensure_ascii=False) if (not s or re.search(r"\s", s)) else s


def _kv(d: dict[str, Any], keys: tuple[str, ...]) -> str:
    """key=value 空格分隔；None/空串/空列表省略（False 保留，needs_external_review 等要看见）。"""
    return " ".join(f"{k}={_fmt(d[k])}" for k in keys if d.get(k) not in (None, "", [], ()))


def render_run(r: dict[str, Any]) -> str:
    """run 结果 → 文本。首行是结论；次行是交付与失败事实；其余为明细。"""
    d = {**r, "mode": str(r.get("mode", "")).split("（")[0]}
    if d.get("deliverable_sha256"):
        d["deliverable_sha256"] = d["deliverable_sha256"][:12]
    v = d.get("verify")
    if v:
        d["verify"] = f"{v['profile']}:{'pass' if v['passed'] else 'fail'}(exit={v.get('exit_code')})"
    lines = [_kv(d, ("outcome", "role", "gate", "mode", "carrier", "selected_preference", "receipt_id")),
             _kv(d, ("deliverable", "failure_code", "fallback_reason", "needs_external_review", "verify", "worklog_refs"))]
    rest = _kv(d, ("tier", "source", "carrier_stamped", "receipt_signed", "archived", "attempts", "revision", "deliverable_sha256", "target", "session_id", "resumed", "parent_session_id", "forked", "inherit_skipped_reason"))
    lines += [x for x in (rest,) if x]
    for k in ("reason", "archive_error"):
        if d.get(k):
            lines.append(f"{k}: {d[k]}")
    if d.get("outcome") == "aborted":
        lines += ["❌ 各偏好失败原因:"] + [f"  {x}" for x in d.get("failed_preferences") or ["（无可执行偏好）"]]
        lines.append("👉 未修改配置；由用户决定调整 preferences 或重试")
    return "\n".join(x for x in lines if x)


def _emit(fn: Any, render: Any, *args: Any, **kw: Any) -> int:
    """计算与打印分离的唯一出口：fn 返回结果字典，这里渲染并取退出码；UsageError 走 stderr。"""
    try:
        res = fn(*args, **kw)
    except UsageError as exc:
        print(f"❌ {exc.reason}\n👉 修复建议: {exc.fix}", file=sys.stderr)
        return EXIT_USAGE
    print(render(res))
    return res.get("exit", EXIT_OK)


def run_assignment(*args: Any, **kw: Any) -> int:
    return _emit(run_assignment_result, render_run, *args, **kw)


def run_direct(*args: Any, **kw: Any) -> int:
    return _emit(run_direct_result, render_run, *args, **kw)


def _issue_receipt(role: str, attempts: list[dict[str, Any]], deliverable: Path | None,
                   target: Path | None, carrier: str, carrier_ref: str) -> dict[str, Any]:
    """成功后签发调度回执（信任根在工作目录之外，被调度角色的 --cwd 够不着）。

    交付物 Front Matter 与模型同权限可编辑，盖在里面的承载字段不构成第三方可核验的证据
    （审计 C-03）。回执由签发者用本机密钥做 MAC，绑定角色 + argv + 交付物 + 依据四项指纹；
    交付物改一个字节即失配。签发失败不阻断调度，但也不伪装成已验证。
    """
    dr_receipt = _receipt_module()
    ok_attempt = next((a for a in reversed(attempts) if "failure_code" not in a), None)
    argv_sha = ok_attempt.get("argv_sha256", "") if ok_attempt else ""
    try:
        return dr_receipt.issue(role, argv_sha, deliverable, target, carrier, carrier_ref)
    except OSError:
        return {}

def _workspace_ref(cwd: Path) -> str:
    """代码型交付物的标识：git 修订号；非 git 目录退回路径。"""
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(cwd), capture_output=True, text=True, timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return f"git:{r.stdout.strip()}"
    except (OSError, subprocess.SubprocessError):
        pass
    return f"path:{cwd}"


def _profile_command_text(profile_name: str, config: dict[str, Any]) -> str:
    """profile 名 → 命令原文（档案零命令：原文只在第 3 级，这里仅用于回执与盖章）。"""
    prof = (config.get("command_profiles") or {}).get(profile_name) or {}
    argv = role_preferences.profile_argv_safe(prof)
    return " ".join(argv) if argv else profile_name


def extract_handoff_brief(target: Path | None) -> str | None:
    """从上游交付物的 deliverable-state 围栏提取结构化交接单，供下游冷启动直接消费。"""
    if target is None or not target.exists():
        return None
    state = parse_state_fence(target, STATE_FENCE)
    if not isinstance(state, dict):
        return None
    handoff = state.get("handoff")
    if not isinstance(handoff, dict) or not handoff:
        return None
    labels = (
        ("key_decisions", "核心决策"),
        ("rejected_alternatives", "已排除方案"),
        ("touched_files", "关键文件"),
        ("open_risks", "未决风险"),
    )
    lines: list[str] = []
    for key, label in labels:
        items = handoff.get(key)
        if isinstance(items, list) and items:
            lines.append(f"- {label}: " + "；".join(str(x) for x in items))
    if not lines:
        return None
    return "[上游交接单]（自动提取自上游 deliverable-state，避免重复探索）：\n" + "\n".join(lines)


def _bind_prompt(prompt: str, role: str, deliverable: Path | None, target: Path | None, cwd: Path,
                 extra_targets: list[Path] | None = None,
                 capsule_prefix: str | None = None) -> str:
    """按「静前动后」把静态上下文与交付约定绑进提示词，最大化前缀 Prompt Cache 命中。

    Layer 1（跨棒/跨轮稳定静态前缀）：胶囊静态前缀包 + 规范契约 + 结构判据 + 状态围栏；
    Layer 2（本棒目标与交付约定）：输入依据（单/多 target）+ 上游结构化交接单 + 落盘约定；
    Layer 3（动态任务文本）：本次具体任务指令置尾。
    """
    parts: list[str] = []
    # Layer 1: static shared prefix
    if capsule_prefix:
        parts.append(capsule_prefix)
    parts.append("[规范契约] 遵循工作区简明表达准则：严禁生硬机翻（如夹具/载荷）、时髦黑话与臆想过度兜底；先结论后依据，直陈核心事实与动作。")
    if ROLE_CRITERIA.get(role, {}).get("schema"):
        parts.append("[结构判据] 交付物须通过 validate_schema.py：Front Matter 字段合规，且正文含本类型"
                     "要求的章节（调研四段式并标注带链接的一手信源；方案含边界与替代方案对比；报告含"
                     "检查对象/证据/结论/未覆盖范围）。")
    fence = ROLE_CRITERIA.get(role, {}).get("fence")
    if fence == STATE_FENCE:
        base = deliverable if deliverable and deliverable.is_dir() else (deliverable.parent if deliverable else cwd)
        parts.append(f"[状态围栏] 交付物中必须恰好包含一个机器可读围栏，role 与本角色一致，outputs 逐项为"
                     f"真实存在的文件路径（相对 {base}，会被逐一核验，写不存在的文件即判不合规）：\n" + FENCE_TEMPLATE)
    elif fence:
        parts.append(f"[状态围栏] 交付物中必须恰好包含一个 ```{fence}``` 围栏，内为合法 JSON "
                     '（如 {"issues": [{"id": "C-1", "level": "Critical", "status": "open", "gate": "plan", '
                     '"basis": "AC-1", "evidence": "traced"}], "critical_acks": []}）；'
                     "散文清单不被解析器读取。新报告 Front Matter 用 schema_version: 4 并声明 audit_phase（plan|impl），"
                     "open 问题须带 gate/basis/evidence，evidence=inferred 只能定 Minor，实施主审的 Critical/Major 另带 repro。")
    # Layer 2: target & delivery contract
    targets_all: list[Path] = ([target] if target is not None else []) + [
        t for t in (extra_targets or []) if t != target
    ]
    for tp in targets_all:
        parts.append(f"[输入依据] 先读取并严格依据该文件：{tp}")
        brief = extract_handoff_brief(tp)
        if brief:
            parts.append(brief)
    if deliverable is not None and deliverable.is_file():
        # 曾写"覆盖写"：外置 Reviewer 为保历史先 cp 出 `_首轮/_二轮` 副本再覆盖，同一事件裂成多份报告
        parts.append(f"[交付约定] 将本次产出写入：{deliverable}（在既有文件上原地更新，保留原 Front Matter 字段与"
                     "历史内容，审计报告在轮次记录末尾追加本轮；不得另存副本或归档件，如 _首轮、_二轮、_v2）。")
    elif deliverable is not None:
        parts.append(f"[交付约定] 将本次产出写入：{deliverable}（新建文件）。")
    else:
        parts.append(f"[交付约定] 在工作目录 {cwd} 内直接改写代码与测试文件；不要只输出到终端。")
    # Layer 3: dynamic task instruction last
    parts.append(prompt)
    return "\n\n".join(parts)


_FAILURE_TO_REASON = {
    "UNCONFIGURED": "not_configured", "SUBAGENT_AUTO": "not_configured",
    "NOT_EXECUTABLE": "not_executable", "TIMEOUT": "timeout",
    "NO_VALID_OUTPUT": "no_valid_output", "CHAIN_EXHAUSTED": "launch_failed",
    "VERIFY_FAILED": "no_valid_output",
}


# 校验期间必然变动、与被审代码无关的噪声目录。
# ponytail: 固定排除表，够用即止；真出现别的构建缓存再加，不为此引入 .gitignore 解析。
_VERIFY_NOISE_DIRS = {".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
                      "node_modules", ".venv", "venv", ".tox", "htmlcov", ".coverage"}

# 调度档案里归调度器独有的块：ManifestStore.update 经正则只替换该块文本，块外内容逐字保留
# （见 ManifestStore.update）。校验指纹剥离该块后计算——业务字段（id、dependencies、
# deliverables 等）的任何改写或删除仍会改变指纹，并发调度写回不再误报（审计 C-1）。
_ROLES_MANIFEST_BLOCK = re.compile(r"^roles_manifest:.*?(?=^\S|\Z)", re.DOTALL | re.MULTILINE)


def _archive_fingerprint(path: Path) -> str:
    """调度档案指纹：剥掉调度器独占的 roles_manifest 块后哈希，其余内容逐字节受检。"""
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return _sha256_file(path)  # 读不成文本（含被改写成二进制垃圾）即整文件哈希，fail-closed
    return _sha256_str(_ROLES_MANIFEST_BLOCK.sub("", text))


def _dispatcher_state_paths(root: Path) -> tuple[set[Path], set[Path]]:
    """调度器自身状态位置（解析后的绝对路径）。

    返回 (整路径排除, 过滤指纹的档案)。前者（trace/run/回执/凭据/锁/journal）由调度器
    整体拥有，任何变动不算篡改；后者是 capsule.yaml/workers.yaml——调度器只拥有其中
    roles_manifest 块，指纹走 _archive_fingerprint（C-1：不得整文件免检）。
    只按绝对路径落点判定，不按文件名/目录名匹配；这些位置不在 root 之下时自然无影响。
    """
    rec = _receipt_module()
    excluded = [TRACE_LOG, TRACE_LOG.with_suffix(TRACE_LOG.suffix + ".1"), RUN_DIR, rec.RECEIPT_DIR, rec.KEY_FILE.parent]
    archives: list[Path] = []
    archive = find_archive_any(root)[1]
    if archive is not None:
        store = ManifestStore(archive)
        excluded += [store.lock_dir, store.journal]
        archives.append(archive)
    return ({q.resolve() for q in excluded}, {q.resolve() for q in archives})


def _source_fingerprints(root: Path) -> dict[str, str]:
    """校验前的既有文件指纹表（排除噪声目录与调度器独占状态）。"""
    out: dict[str, str] = {}
    excluded, archives = _dispatcher_state_paths(root)
    for p in root.rglob("*"):
        if not p.is_file() or _VERIFY_NOISE_DIRS & set(p.relative_to(root).parts):
            continue
        resolved = p.resolve()
        if any(resolved.is_relative_to(q) for q in excluded):
            continue
        if resolved in archives:
            out[str(p.relative_to(root))] = _archive_fingerprint(p)
            continue
        try:
            out[str(p.relative_to(root))] = _sha256_file(p)
        except OSError:
            continue
    return out


def _tampered_paths(before: dict[str, str], root: Path) -> list[str]:
    """校验后被改写或删除的既有文件；新建文件不算（缓存、报告属正常产物）。"""
    _, archives = _dispatcher_state_paths(root)
    changed = []
    for rel, sha in before.items():
        p = root / rel
        if not p.is_file():
            changed.append(f"{rel}（已删除）")
            continue
        current = _archive_fingerprint(p) if p.resolve() in archives else _sha256_file(p)
        if current != sha:
            changed.append(rel)
    return sorted(changed)


def run_verify(profile_name: str, config: dict[str, Any], cwd: Path, role: str) -> dict[str, Any]:
    """执行校验 profile：Builder 的成功判据是校验命令退出码，不是文件是否存在。

    这是全角色里唯一机器可判的客观信号——它得真让测试绿。但退出码只证明"这条命令通过了
    被审方自带的测试"，不证明测试充分：测试与被审代码同源，弱测试照样绿（审计 M-04，仍
    open）。校验 profile 复用同一套
    command_profiles 结构，不引入第二种命令载体；不含 {PROMPT} 占位符（校验不接受任务文本）。
    """
    started = _now_iso()
    prof = (config.get("command_profiles") or {}).get(profile_name)
    if not isinstance(prof, dict) or not _argv_ok(list(prof.get("argv") or [])):
        trace({"role": role, "profile": f"verify:{profile_name}", "executed": False, "failure_code": "UNCONFIGURED"})
        return {"passed": False, "failure_code": "UNCONFIGURED", "started_at": started, "ended_at": _now_iso(),
                "argv_sha256": _sha256_str(profile_name), "detail": f"校验 profile 未配置或含 shell 元字符: {profile_name}"}
    argv = list(prof["argv"])
    exe = _executable(argv[0])
    if exe is None:
        trace({"role": role, "profile": f"verify:{profile_name}", "argv": argv, "executed": False, "failure_code": "NOT_EXECUTABLE"})
        return {"passed": False, "failure_code": "NOT_EXECUTABLE", "started_at": started, "ended_at": _now_iso(),
                "argv_sha256": _sha256_str(json.dumps(argv)), "detail": f"{argv[0]!r} 不可执行"}
    t0 = time.time()
    before = _source_fingerprints(cwd)
    try:
        proc = subprocess.run([exe, *argv[1:]], cwd=str(cwd), capture_output=True, text=True,
                              stdin=subprocess.DEVNULL,
                              timeout=role_preferences.effective_timeout(config, prof, role))
    except subprocess.TimeoutExpired:
        trace({"role": role, "profile": f"verify:{profile_name}", "argv": argv, "cwd": str(cwd), "executed": True,
               "failure_code": "TIMEOUT", "duration_s": round(time.time() - t0, 1)})
        return {"passed": False, "failure_code": "TIMEOUT", "started_at": started, "ended_at": _now_iso(),
                "argv_sha256": _sha256_str(json.dumps(argv)), "detail": "校验命令超时"}
    tampered = _tampered_paths(before, cwd)
    if tampered:
        # 校验跑在可写 cwd 里，被审方连产品代码带测试都能在验收阶段改——实测 profile 先把
        # product.py 改成语法错误再 exit 0，仍判通过（审计 M-04 反例）。既有文件在校验期间
        # 被改写或删除即判失败：这挡住的是"先改坏再退出 0"，**不解决测试是否充分**（M-04
        # 的本体是设计边界，见方案第六节）。新建文件（缓存、覆盖率报告）不算改写。
        trace({"role": role, "profile": f"verify:{profile_name}", "argv": argv, "cwd": str(cwd), "executed": True,
               "exit_code": proc.returncode, "failure_code": "VERIFY_FAILED", "tampered": tampered[:8]})
        return {"passed": False, "failure_code": "VERIFY_FAILED", "started_at": started, "ended_at": _now_iso(),
                "exit_code": proc.returncode, "argv_sha256": _sha256_str(json.dumps(argv)),
                "detail": f"校验期间既有文件被改写或删除，退出码不作数：{', '.join(tampered[:8])}"}
    trace({"role": role, "profile": f"verify:{profile_name}", "argv": argv, "cwd": str(cwd), "executed": True,
           "exit_code": proc.returncode, "duration_s": round(time.time() - t0, 1),
           "stdout_tail": (proc.stdout or "")[-600:], "stderr_tail": (proc.stderr or "")[-600:]})
    return {"passed": proc.returncode == 0, "failure_code": "" if proc.returncode == 0 else "VERIFY_FAILED",
            "started_at": started, "ended_at": _now_iso(), "exit_code": proc.returncode,
            "argv_sha256": _sha256_str(json.dumps(argv)),
            "detail": ((proc.stderr or "") + (proc.stdout or ""))[-400:]}


def cmd_trace(log: Path, n: int, full: bool) -> int:
    """人读执行轨迹：一行一次真实调用，答"这条命令到底跑没跑、跑的是什么"。"""
    if not log.is_file():
        print(f"暂无轨迹：{log}（尚未发生过外置调度）")
        return EXIT_OK
    rows = [json.loads(ln) for ln in log.read_text(encoding="utf-8").splitlines() if ln.strip()]
    for r in rows[-n:]:
        head = "✅" if r.get("exit_code") == 0 and r.get("failure_code") in (None, "") else "❌"
        argv = r.get("argv") or []
        shown = " ".join(argv[:4]) + (f" …(+{len(argv) - 4} 参数)" if len(argv) > 4 else "")
        print(f"{head} {r['ts']} [{r.get('role') or '-'}] {r.get('profile')} "
              f"exit={r.get('exit_code')} {r.get('duration_s', '-')}s {r.get('failure_code') or ''}")
        print(f"   $ {shown}")
        if full:
            print(f"   argv: {json.dumps(argv, ensure_ascii=False)}")
            for k in ("cwd", "deliverable", "deliverable_valid", "stdout_tail", "stderr_tail", "detail"):
                if r.get(k) not in (None, ""):
                    print(f"   {k}: {r[k]}")
    print(f"—— 共 {len(rows)} 条，显示最近 {min(n, len(rows))} 条 · {log}"
          + (f" · 加 -n {len(rows)} 放宽" if len(rows) > n else ""))
    return EXIT_OK


def cmd_resolve(cwd: Path) -> dict[str, Any]:
    cwd = cwd.resolve()
    tier, archive, man = find_manifest(cwd)
    config = load_dispatch_config()
    out: dict[str, Any] = {"tier": tier, "archive": str(archive) if archive else None,
                           "config_present": config["present"], "default_dispatch_mode": config["default_dispatch_mode"] or "strict(硬默认)"}
    if man:
        errs = validate_manifest(man)
        out["manifest_errors"] = errs
        out["assignments"] = []
        for a in man.get("assignments", []):
            mode, why = resolve_mode(man, config, a["role"])
            row = {"id": a.get("assignment_id"), "role": a.get("role"), "status": a.get("status"),
                   "gate": "hard" if a.get("role") in HARD_ROLES else "soft", "mode": f"{mode}（{why}）",
                   "profile": a.get("command_profile")}
            # 依据指纹变了 ⇒ 既有 succeeded 失效：上一棒被改写，这一棒的产出不再对得上
            direct_stale = False
            if a.get("target_path"):
                tp = (archive.parent / a["target_path"]).resolve()
                row["target"] = a["target_path"]
                direct_stale = (not tp.exists()) or _receipt_module().target_sha256(tp) != a.get("target_sha256")
            if isinstance(a.get("target_digests"), dict) and a["target_digests"]:
                row.setdefault("target", next(iter(a["target_digests"])))
                for rel_p, expected_sha in a["target_digests"].items():
                    tp = (archive.parent / rel_p).resolve()
                    if (not tp.exists()) or _receipt_module().target_sha256(tp) != expected_sha:
                        direct_stale = True
                        break
            if "target" in row:
                row["stale"] = direct_stale
            if a.get("depends_on"):
                row["depends_on"] = list(a["depends_on"])
            if a.get("verify_profile"):
                row["verify_profile"] = a["verify_profile"]
            out["assignments"].append(row)
        # P2 DAG 级联 stale 传播：上游节点 stale ⇒ 下游节点自动标 stale 并记 stale_via
        rows_by_id = {r["id"]: r for r in out["assignments"] if r.get("id")}
        deliverable_owner = {
            a.get("deliverable"): a.get("assignment_id")
            for a in man.get("assignments", [])
            if a.get("deliverable") and a.get("assignment_id")
        }
        changed = True
        while changed:
            changed = False
            for r in out["assignments"]:
                if r.get("stale"):
                    continue
                deps = list(r.get("depends_on") or [])
                t_path = r.get("target")
                if t_path and t_path in deliverable_owner and deliverable_owner[t_path] not in deps:
                    deps.append(deliverable_owner[t_path])
                for dep_id in deps:
                    upstream = rows_by_id.get(dep_id)
                    if upstream and upstream.get("stale"):
                        r["stale"] = True
                        r["stale_via"] = dep_id
                        changed = True
                        break
    else:
        # 区分"没有档案"与"档案在、只是还没指派"：直跑能往后者写，前者只出回执
        arch_tier, arch = find_archive_any(cwd)
        out["archivable"] = str(arch) if arch else None
        out["note"] = ("无指派记录；直跑 `run --role <角色> --out <交付物>` 会写入上述档案（第 %d 级）" % arch_tier
                       if arch else "无第 1/2 级档案；直跑只出回执不建档，第 3 级 roles.yaml 生效")
    return out


def _more(total: int, n: int, flag: str = "-n") -> str:
    return f"…还有 {total - n} 条，加 {flag} {total} 放宽" if total > n else ""


def render_resolve(out: dict[str, Any], n: int = 20) -> str:
    rows = out.get("assignments")
    errs = out.get("manifest_errors") or []
    head = {"tier": out["tier"], "archive": out["archive"], "mode": out["default_dispatch_mode"],
            "config_present": out["config_present"], "archivable": out.get("archivable"),
            "assignments": len(rows) if rows is not None else None,
            "stale": sum(1 for r in rows or [] if r.get("stale")) or None, "manifest_errors": len(errs) or None}
    lines = [_kv(head, tuple(head))]
    for r in (rows or [])[:n]:
        r = {**r, "mode": r["mode"].split("（")[0]}
        lines.append(_kv(r, ("id", "role", "status", "gate", "mode", "profile", "target", "stale", "stale_via", "verify_profile")))
    lines += [f"error: {e}" for e in errs[:n]]
    lines += [m for m in (_more(len(rows or []), n), _more(len(errs), n)) if m]
    if out.get("note"):
        lines.append(out["note"])
    return "\n".join(lines)


def render_validate(res: dict[str, Any], n: int) -> str:
    errs = res["issues"]
    lines = [_kv({**res, "issues": len(errs) or None}, ("valid", "file", "issues"))]
    lines += [f"error: {e}" for e in errs[:n]]
    lines += [m for m in (_more(len(errs), n),) if m]
    return "\n".join(lines)


def _main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")
    pr = sub.add_parser("resolve", help="解析三级链，打印生效指派")
    pr.add_argument("--cwd", type=Path, default=Path.cwd())
    pr.add_argument("-n", type=int, default=20, help="最多显示 N 条指派/问题")
    pu = sub.add_parser("run", help="执行指派（矩阵裁决 + CAS 写回）")
    pu.add_argument("--cwd", type=Path, default=Path.cwd())
    pu.add_argument("--assignment", help="档案内既有指派 ID；与 --role 二选一")
    pu.add_argument("--role", choices=ALL_ROLES, help="直跑：按第 3 级解析该角色，指派记录由本工具落笔（需 --out 或 --verify）")
    pu.add_argument("--out", type=Path, help="直跑模式的交付物路径或目录（相对 --cwd）")
    pu.add_argument("--target", type=Path, help="输入依据（上一棒产出）；记录指纹，依据变更后 resolve 标 stale")
    pu.add_argument("--targets", type=Path, action="append", help="额外输入依据（可重复），写入 target_digests 并参与 stale 检测")
    pu.add_argument("--depends-on", action="append", help="上游 assignment_id（可重复），供 resolve 沿 DAG 级联传播 stale")
    pu.add_argument("--with-capsule-prefix", action="store_true", help="注入胶囊静态前缀包（静前动后，提升跨棒 Prompt Cache 命中）")
    pu.add_argument("--prompt-file", type=Path, help="将实际发送给外部角色的完整 bound prompt 强绑定落盘到该路径")
    pu.add_argument("--risk-tier", choices=RISK_TIERS, default="standard", help="风险分级：light（轻量增量，自动续接，禁硬门禁）/ standard / hard_gate（强制 strict 与只读守门）")
    pu.add_argument("--worktree", action="store_true", help="代码型角色在独立 detached git worktree 内并行隔离执行")
    pu.add_argument("--cleanup-worktree", action="store_true", help="配合 --worktree：执行完成后自动清理临时 worktree")
    pu.add_argument("--readonly-guard", action="store_true", help="强制对只读/审计角色启用非交付物越界写检测")
    pu.add_argument("--verify", help="校验 profile 名；给定后成功判据为该命令退出码 0（代码型角色）")
    pu.add_argument("--prompt", help="任务提示词；缺省读 stdin")
    pu.add_argument("--ack", help="问题级豁免引用（hard blocked 时记录；有效性由 check_audit_gate.py 校验）")
    pu.add_argument("--capsule", type=Path, help="活跃胶囊目录：调度成功后自动结算其 open 任务段（工时伴随签署入账）")
    pu.add_argument("--resume", action="store_true", help="同角色多轮复核/续接：复用档案中已存的 carrier_session_id（仅同角色+同 profile 生效）")
    pu.add_argument("--inherit-from", help="生产链跨角色会话继承：传入上游 assignment_id（同 agent+model 优先 fork，硬门禁角色禁止）")
    pu.add_argument("--owner", default=os.environ.get("USER", "manager"))
    pt = sub.add_parser("trace", help="查看执行轨迹（命令原文、退出码、耗时）")
    pt.add_argument("-n", type=int, default=20, help="显示最近 N 条")
    pt.add_argument("--full", action="store_true", help="展开完整 argv 与输出尾部")
    pt.add_argument("--log", type=Path, default=TRACE_LOG)
    pv = sub.add_parser("validate", help="校验 manifest 档案")
    pv.add_argument("--manifest", type=Path, required=True, help="capsule.yaml 或 workers.yaml")
    pv.add_argument("-n", type=int, default=10, help="最多显示 N 条问题")
    args = p.parse_args(argv)

    if args.cmd == "resolve":
        print(render_resolve(cmd_resolve(args.cwd), args.n))
        return EXIT_OK
    if args.cmd == "trace":
        return cmd_trace(args.log, args.n, args.full)
    if args.cmd == "validate":
        try:
            data = yaml.safe_load(args.manifest.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError) as exc:
            raise UsageError(f"无法读取 manifest {args.manifest}: {exc}", "核对 --manifest 路径与 YAML 语法") from exc
        man = data.get("roles_manifest", data)
        errs = validate_manifest(man) if isinstance(man, dict) else ["manifest 非对象"]
        print(render_validate({"file": str(args.manifest), "valid": not errs, "issues": errs}, args.n))
        return EXIT_OK if not errs else EXIT_USAGE
    if args.cmd == "run":
        prompt = args.prompt or (sys.stdin.read() if not sys.stdin.isatty() else "")
        if not prompt.strip():
            raise UsageError("缺任务提示词", "加 --prompt <文本>，或经 stdin 传入")
        if bool(args.assignment) == bool(args.role):
            raise UsageError("--assignment 与 --role 二选一", "只保留其一")
        if args.role:
            if not args.out and not args.verify:
                raise UsageError("--role 直跑须给 --out 交付物路径，或给 --verify 校验判据", "加 --out <交付物路径> 或 --verify <校验profile>")
            if args.verify and args.role not in VERIFY_ROLES:
                raise UsageError(f"--verify 只适用于代码型角色 {sorted(VERIFY_ROLES)}，实得 {args.role}",
                                 "去掉 --verify 并给 --out（判据是角色属性；硬门禁角色无交付物即 blocked）")
            if not args.out and args.role in HARD_ROLES:
                raise UsageError(f"硬门禁角色 {args.role} 必须给 --out 交付物路径", "加 --out <交付物路径>（独立性以产出为证）")
            return run_direct(
                args.cwd, args.role, prompt, args.out, args.owner,
                args.target, args.verify, args.capsule, args.resume,
                args.targets, args.depends_on, args.with_capsule_prefix, args.prompt_file,
                args.risk_tier, args.worktree, args.cleanup_worktree, args.readonly_guard,
                args.inherit_from,
            )
        return run_assignment(args.cwd, args.assignment, prompt, args.ack, args.owner, args.resume)
    p.print_help()
    return EXIT_USAGE


def main(argv: list[str] | None = None) -> int:
    try:
        return _main(argv)
    except UsageError as exc:
        print(f"❌ {exc.reason}\n👉 修复建议: {exc.fix}", file=sys.stderr)
        return EXIT_USAGE
    except setup_agents.ConfigError as exc:
        print(f"❌ {exc}\n👉 修复建议: 修正 roles.yaml（data/templates/roles.yaml）后重试", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    sys.exit(main())
