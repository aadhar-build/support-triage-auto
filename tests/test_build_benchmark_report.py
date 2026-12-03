"""Tests for scripts/build_benchmark_report.py (aggregate-only benchmark merger)."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "scripts" / "build_benchmark_report.py"


def sample_eval_report(*, baseline: bool, placeholder: bool = False):
    return {
        "action_accuracy": 0.62 if baseline else 0.84,
        "cost_per_1000_threads": 0.0 if baseline else 1.45,
        "false_escalation_rate": 0.05 if baseline else 0.04,
        "false_escalations": 12 if baseline else 9,
        "gold_rows_unmatched": 0,
        "intent_accuracy": 0.68 if baseline else 0.89,
        "missed_escalation_rate": 0.40 if baseline else 0.08,
        "missed_escalations": 20 if baseline else 4,
        "needs_person_share": 0.14 if baseline else 0.21,
        "p95_latency_ms": None if baseline else {"cheap": None, "larger": 420.5, "agent": 980.2},
        "prices": {"cheap": 0.0, "larger": 0.0, "agent": 0.0}
        if baseline
        else {"cheap": 0.0, "larger": 0.0004, "agent": 0.0042},
        "prices_are_placeholders": placeholder,
        "sample_size": 300,
        "seed": 20261117,
        "split": "eval",
        "threads_routed": 300,
        "threads_scored": 300,
        "threads_without_gold": 0,
        "threshold": 0.0 if baseline else 0.65,
        "tier_shares": {"cheap": 1.0, "larger": 0.0, "agent": 0.0}
        if baseline
        else {"cheap": 1.0, "larger": 0.45, "agent": 0.30},
        "total_usd_spent": None if baseline else 0.435,
    }


class TestBuildBenchmarkReport(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.dir = Path(self._tmp.name)

    def _run(self, baseline_obj, cascade_obj, *, out_md=None, out_json=None):
        b_path = self.dir / "baseline-eval.json"
        c_path = self.dir / "cascade-eval.json"
        b_path.write_text(json.dumps(baseline_obj), encoding="utf-8")
        c_path.write_text(json.dumps(cascade_obj), encoding="utf-8")
        out_md = out_md or (self.dir / "nested" / "benchmark-report.md")
        out_json = out_json or (self.dir / "nested" / "benchmark-report.json")
        env = dict(os.environ)
        env["PYTHONPATH"] = str(REPO_ROOT / "src")
        proc = subprocess.run(
            [
                sys.executable,
                str(SCRIPT),
                "--baseline",
                str(b_path),
                "--cascade",
                str(c_path),
                "--out-md",
                str(out_md),
                "--out-json",
                str(out_json),
            ],
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        return proc, out_md, out_json

    def test_merges_baseline_and_cascade_aggregate_only(self):
        proc, out_md, out_json = self._run(
            sample_eval_report(baseline=True),
            sample_eval_report(baseline=False),
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertTrue(out_md.exists())
        self.assertTrue(out_json.exists())

        md = out_md.read_text(encoding="utf-8")
        data = json.loads(out_json.read_text(encoding="utf-8"))

        self.assertIn("action_accuracy", md)
        self.assertIn("intent_accuracy", md)
        self.assertIn("missed_escalation_rate", md)
        self.assertIn("cost_per_1000_threads", md)
        self.assertIn("total_usd_spent", md)
        self.assertIn("p95_latency_ms", md)
        self.assertIn("CC BY-NC-SA 4.0", md)

        self.assertAlmostEqual(data["delta"]["action_accuracy"], 0.22)
        self.assertAlmostEqual(data["delta"]["intent_accuracy"], 0.21)
        self.assertEqual(data["delta"]["missed_escalations"], -16)
        self.assertEqual(data["cascade"]["prices_are_placeholders"], False)
        self.assertIn("commit_sha", data)

    def test_fails_on_placeholder_prices(self):
        proc, out_md, out_json = self._run(
            sample_eval_report(baseline=True),
            sample_eval_report(baseline=False, placeholder=True),
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("placeholder", proc.stderr.lower())
        self.assertFalse(out_md.exists())
        self.assertFalse(out_json.exists())

    def test_fails_on_text_or_id_leaks(self):
        leaked = sample_eval_report(baseline=False)
        leaked["thread_ids"] = [123456789]
        proc, out_md, out_json = self._run(sample_eval_report(baseline=True), leaked)
        self.assertNotEqual(proc.returncode, 0)
        self.assertFalse(out_md.exists())
        self.assertFalse(out_json.exists())

        leaked_text = sample_eval_report(baseline=False)
        leaked_text["sample_text"] = "SENTINEL_TWEET_TEXT"
        proc2, out_md2, out_json2 = self._run(sample_eval_report(baseline=True), leaked_text)
        self.assertNotEqual(proc2.returncode, 0)
        self.assertFalse(out_md2.exists())
        self.assertFalse(out_json2.exists())


if __name__ == "__main__":
    unittest.main()
