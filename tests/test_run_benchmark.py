#!/usr/bin/env python3
"""Tests for tools/run_benchmark.py (6-dimension calibrated scoring & diff engine)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

SYSTEM_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SYSTEM_ROOT / "tools"))

import run_benchmark as rb  # noqa: E402


class TestRunBenchmarkSixDimensions(unittest.TestCase):
    def test_each_dimension_weights_sum_to_100(self) -> None:
        self.assertEqual(len(rb.DIMENSIONS), 6)
        for dim in rb.DIMENSIONS:
            total = sum(c["weight"] for c in dim["checks"])
            self.assertEqual(total, 100, f"{dim['id']} weights sum to {total}, expected 100")

    def test_score_and_diff_classifies_improved_regressed_unchanged_and_blocked(self) -> None:
        base_raw = {
            c["id"]: {"ratio": 1.0, "detail": "ok"}
            for dim in rb.DIMENSIONS
            for c in dim["checks"]
        }
        base_raw["C1"] = {"ratio": 0.0, "detail": "unsupported"}
        base_raw["T2"] = {"ratio": 0.25, "detail": "1/4"}
        base_snap = {"branch": "main", "git_sha": "aaa1111", **rb.score_checks(base_raw)}

        head_raw = dict(base_raw)
        head_raw["C1"] = {"ratio": 1.0, "detail": "ok"}           # Completeness +20 -> improved
        head_raw["T2"] = {"ratio": 1.0, "detail": "4/4"}          # Token Economy +30 -> improved
        head_raw["S2"] = {"ratio": 0.0, "detail": "broken"}       # Security gate failed -> blocked
        head_raw["U3"] = {"ratio": 0.5, "detail": "half"}         # Generality -15 -> regressed
        head_snap = {"branch": "feat/x", "git_sha": "bbb2222", **rb.score_checks(head_raw)}

        diff = rb.diff_snapshots(base_snap, head_snap)
        self.assertFalse(diff["passed"])
        self.assertIn("完备性", diff["summary"]["improved"])
        self.assertIn("Token 经济性", diff["summary"]["improved"])
        self.assertIn("通用性", diff["summary"]["regressed"])
        self.assertIn("安全性", diff["summary"]["blocked"])

        md = rb.render_diff_markdown(diff)
        self.assertIn("固定六维评分变化", md)
        self.assertIn("🟢 提升", md)
        self.assertIn("🔴 降低", md)
        self.assertIn("❌ 阻断", md)
        self.assertIn("C1 同角色会话续接与格式局部修复 (+20.0)", md)

    def test_summarize_history_computes_cache_hit_ratio(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "trace.jsonl"
            log.write_text(
                "\n".join([
                    json.dumps({
                        "executed": True, "role": "Reviewer", "failure_code": None,
                        "usage": {"models": {"m1": {"in": 100, "out": 20, "cache_read": 400, "cache_write": 0}}},
                    }),
                    json.dumps({
                        "executed": True, "role": "Reviewer", "failure_code": "NO_VALID_OUTPUT",
                        "usage": None,
                    }),
                ]),
                encoding="utf-8",
            )
            res = rb.summarize_history(log)
            self.assertTrue(res["present"])
            self.assertEqual(res["records"], 2)
            self.assertAlmostEqual(res["by_role"]["Reviewer"]["cache_hit_ratio"], 0.8)

    def test_build_snapshot_on_current_head_passes_all_gates(self) -> None:
        snap = rb.build_snapshot(SYSTEM_ROOT)
        self.assertTrue(snap["passed"], f"blocked: {snap['blocked_checks']}")
        self.assertGreaterEqual(snap["overall_score"], 95.0)
        for dim_id in ("completeness", "generality", "security", "robustness", "portability", "token_economy"):
            self.assertIn(dim_id, snap["dimensions"])
            self.assertTrue(snap["dimensions"][dim_id]["passed"])


if __name__ == "__main__":
    unittest.main()
