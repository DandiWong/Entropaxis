#!/usr/bin/env python3
"""事务胶囊静态前缀包构建器（静前动后，供多角色跨棒 Prompt Cache 复用）。

按确定性字节序拼装胶囊内稳定共享事实：
  1. 胶囊核心元数据（剥离易变的 roles_manifest/worklogs/timestamps）；
  2. 项目基线 DECISIONS.md（若存在）；
  3. 胶囊内已冻结（status: completed）或显式指定的上游编号产物正文（剥离易变 Front Matter 字段）。

相同上游冻结状态下，连续多次调用输出逐字节一致，确保前缀缓存命中。
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    yaml = None  # type: ignore[assignment]

_FRONT_MATTER_RE = re.compile(r"\A---\n(.*?)\n---\n", re.DOTALL)
_VOLATILE_FM_KEYS = frozenset({"duration_s", "completed_at", "receipt_id", "carrier", "carrier_ref", "fallback_reason"})
_NUMBERED_MD_RE = re.compile(r"^0[1-7]_.*\.md$")
DEFAULT_MAX_BYTES = 32768


def _stable_capsule_meta(capsule_dir: Path) -> str:
    cap_file = capsule_dir / "capsule.yaml"
    if not cap_file.is_file() or yaml is None:
        return ""
    try:
        data = yaml.safe_load(cap_file.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return ""
    if not isinstance(data, dict):
        return ""
    stable_keys = ("id", "title", "project", "topic", "summary", "scope")
    lines = [f"- {k}: {data[k]}" for k in stable_keys if data.get(k) not in (None, "", [])]
    if not lines:
        return ""
    return "### 胶囊元信息\n" + "\n".join(lines)


def _find_decisions_file(capsule_dir: Path) -> Path | None:
    cur = capsule_dir.resolve()
    for parent in (cur, *cur.parents[:4]):
        cand = parent / "01_项目管理" / "DECISIONS.md"
        if cand.is_file():
            return cand
        cand2 = parent / "DECISIONS.md"
        if cand2.is_file():
            return cand2
    return None


def _strip_volatile_frontmatter(text: str) -> tuple[dict[str, Any], str]:
    m = _FRONT_MATTER_RE.match(text)
    if not m:
        return {}, text.strip()
    fm: dict[str, Any] = {}
    if yaml is not None:
        try:
            loaded = yaml.safe_load(m.group(1))
            if isinstance(loaded, dict):
                fm = loaded
        except yaml.YAMLError:
            fm = {}
    stable_lines = []
    for key in sorted(fm):
        if key not in _VOLATILE_FM_KEYS:
            stable_lines.append(f"{key}: {fm[key]}")
    body = text[m.end():].strip()
    if stable_lines:
        return fm, "---\n" + "\n".join(stable_lines) + "\n---\n\n" + body
    return fm, body


def build_prefix_pack(
    capsule_dir: Path,
    *,
    include_files: list[Path] | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
) -> tuple[str, str]:
    """返回 (静态前缀文本, sha256)。相同稳定输入保证逐字节一致。"""
    cap = capsule_dir.resolve()
    sections: list[str] = ["[胶囊静态前缀包]（稳定共享上下文，静前动后）"]

    meta = _stable_capsule_meta(cap)
    if meta:
        sections.append(meta)

    decisions = _find_decisions_file(cap)
    if decisions is not None:
        try:
            dec_text = decisions.read_text(encoding="utf-8", errors="replace").strip()
            if dec_text:
                sections.append(f"### 项目基线 ({decisions.name})\n{dec_text[:4096]}")
        except OSError:
            pass

    selected: list[Path] = []
    seen: set[Path] = set()
    if include_files:
        for p in sorted((x if x.is_absolute() else cap / x).resolve() for x in include_files):
            if p.is_file() and p not in seen:
                seen.add(p)
                selected.append(p)
    else:
        for p in sorted(cap.iterdir(), key=lambda x: x.name):
            if not p.is_file() or not _NUMBERED_MD_RE.match(p.name):
                continue
            try:
                raw = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            fm, _ = _strip_volatile_frontmatter(raw)
            if fm.get("status") == "completed":
                seen.add(p.resolve())
                selected.append(p.resolve())

    for p in selected:
        try:
            raw = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        _, stable_content = _strip_volatile_frontmatter(raw)
        try:
            label = str(p.relative_to(cap))
        except ValueError:
            label = p.name
        sections.append(f"### 冻结上游 ({label})\n{stable_content}")

    if len(sections) == 1:
        return "", hashlib.sha256(b"").hexdigest()

    full = "\n\n".join(sections)
    encoded = full.encode("utf-8")
    if len(encoded) > max_bytes:
        full = encoded[:max_bytes].decode("utf-8", errors="ignore") + "\n\n[前缀包已按上限截断]"
    digest = hashlib.sha256(full.encode("utf-8")).hexdigest()
    return full, digest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建事务胶囊确定性静态前缀包")
    parser.add_argument("capsule", type=Path, help="事务胶囊目录")
    parser.add_argument("--include", type=Path, action="append", help="显式纳入的上游文件（可重复）")
    parser.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES)
    parser.add_argument("--sha256-only", action="store_true", help="只输出前缀 SHA-256")
    args = parser.parse_args(argv)
    if not args.capsule.is_dir():
        print(f"❌ 胶囊目录不存在: {args.capsule}", file=sys.stderr)
        return 2
    text, digest = build_prefix_pack(args.capsule, include_files=args.include, max_bytes=args.max_bytes)
    if args.sha256_only:
        print(digest)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
