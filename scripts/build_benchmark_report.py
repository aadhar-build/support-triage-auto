#!/usr/bin/env python3
"""Merge baseline-eval.json and cascade-eval.json into an aggregate-only benchmark report.

Enforces CC BY-NC-SA 4.0 aggregate-only hygiene (rejects placeholder prices and any
unexpected text/ID fields) and writes benchmark-report.{md,json}.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, Mapping, Optional

ALLOWED_REPORT_KEYS = frozenset({
    "threads_routed",
    "threads_scored",
    "threads_without_gold",
    "gold_rows_unmatched",
    "action_accuracy",
    "action_accuracy_ci",
    "intent_accuracy",
    "intent_accuracy_ci",
    "missed_escalations",
    "missed_escalation_rate",
    "missed_escalation_rate_ci",
    "false_escalations",
    "false_escalation_rate",
    "false_escalation_rate_ci",
    "needs_person_share",
    "needs_person_share_ci",
    "tier_shares",
    "tier_shares_ci",
    "cost_per_1000_threads",
    "prices",
    "prices_are_placeholders",
    "sample_size",
    "seed",
    "split",
    "threshold",
    "total_usd_spent",
    "p95_latency_ms",
    "larger_mode",
    "larger_model",
    "larger_prompt_version",
    "larger_post_merge_eval",
    "larger_input_tokens",
    "larger_output_tokens",
    "larger_cache_write_tokens",
    "larger_cache_read_tokens",
    "larger_confirmed_usd",
    "larger_unconfirmed_usd",
    "max_spend_usd",
    "monthly_cap_usd",
    "month_to_date_usd",
    "larger_stopped_by",
    "larger_answered",
    "larger_reservation_exceeded",
    "larger_fallbacks",
})

REQUIRED_REPORT_KEYS = frozenset({
    "threads_routed",
    "threads_scored",
    "action_accuracy",
    "intent_accuracy",
    "missed_escalations",
    "missed_escalation_rate",
    "false_escalations",
    "false_escalation_rate",
    "tier_shares",
    "cost_per_1000_threads",
    "prices",
    "prices_are_placeholders",
})

ALLOWED_SPLITS = frozenset({"dev", "eval", "full"})
ALLOWED_TIERS = frozenset({"cheap", "larger", "agent"})


class BenchmarkReportError(ValueError):
    """Raised when input eval reports violate aggregate-only or pricing invariants."""


def _validate_numeric_map(name: str, val: Any, *, allow_none: bool) -> None:
    if val is None and allow_none:
        return
    if not isinstance(val, dict):
        raise BenchmarkReportError("%s must be an object" % name)
    for k, v in val.items():
        if k not in ALLOWED_TIERS:
            raise BenchmarkReportError("unexpected tier key %r in %s" % (k, name))
        if v is None:
            if not allow_none:
                raise BenchmarkReportError("null value for %s.%s" % (name, k))
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise BenchmarkReportError("non-numeric value for %s.%s" % (name, k))


def _load_and_validate_report(path: Path, label: str) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchmarkReportError("cannot load %s report %s: %s" % (label, path, exc)) from exc
    if not isinstance(data, dict):
        raise BenchmarkReportError("%s report must be a JSON object" % label)

    unknown = sorted(set(data.keys()) - ALLOWED_REPORT_KEYS)
    if unknown:
        raise BenchmarkReportError(
            "%s report contains disallowed key(s) (aggregate-only violation): %s"
            % (label, ", ".join(unknown))
        )
    missing = sorted(REQUIRED_REPORT_KEYS - set(data.keys()))
    if missing:
        raise BenchmarkReportError("%s report missing required key(s): %s" % (label, ", ".join(missing)))

    if data["prices_are_placeholders"] is not False:
        raise BenchmarkReportError(
            "%s report uses placeholder prices (prices_are_placeholders=%r); refusing to export"
            % (label, data["prices_are_placeholders"])
        )

    split = data.get("split")
    if split is not None and split not in ALLOWED_SPLITS:
        raise BenchmarkReportError("%s report has invalid split %r" % (label, split))

    _validate_numeric_map("tier_shares", data["tier_shares"], allow_none=True)
    _validate_numeric_map("prices", data["prices"], allow_none=False)
    _validate_numeric_map("p95_latency_ms", data.get("p95_latency_ms"), allow_none=True)

    _ci_list_keys = {
        "action_accuracy_ci",
        "intent_accuracy_ci",
        "missed_escalation_rate_ci",
        "false_escalation_rate_ci",
        "needs_person_share_ci",
    }
    _meta_str_keys = {"split", "larger_mode", "larger_model", "larger_prompt_version", "larger_stopped_by"}

    # Ensure every remaining top-level value is strictly aggregate-only (no leaked text/IDs)
    for k, v in data.items():
        if k in ("tier_shares", "prices", "p95_latency_ms"):
            continue
        if k in _meta_str_keys:
            if v is not None and (not isinstance(v, str) or len(v) > 64):
                raise BenchmarkReportError("%s report field %r has invalid metadata value" % (label, k))
            continue
        if k in _ci_list_keys:
            if v is not None and (
                not isinstance(v, list)
                or len(v) != 2
                or any(isinstance(x, bool) or not isinstance(x, (int, float)) for x in v)
            ):
                raise BenchmarkReportError("%s report field %r must be a 2-float CI list" % (label, k))
            continue
        if k == "tier_shares_ci":
            if v is not None and not isinstance(v, dict):
                raise BenchmarkReportError("%s report field tier_shares_ci must be an object" % label)
            continue
        if k == "larger_fallbacks":
            if v is not None and (
                not isinstance(v, dict)
                or any(isinstance(fv, bool) or not isinstance(fv, int) for fv in v.values())
            ):
                raise BenchmarkReportError("%s report field larger_fallbacks must be int counts" % label)
            continue
        if v is not None and not isinstance(v, (int, float, bool)):
            raise BenchmarkReportError(
                "%s report field %r has non-aggregate value type %s" % (label, k, type(v).__name__)
            )

    return data


def _delta(cascade_val: Optional[float], baseline_val: Optional[float]) -> Optional[float]:
    if cascade_val is None or baseline_val is None:
        return None
    if isinstance(cascade_val, int) and isinstance(baseline_val, int):
        return cascade_val - baseline_val
    return round(float(cascade_val) - float(baseline_val), 6)


def _git_sha(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except OSError:
        pass
    return "unknown"


def _fmt(val: Any) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, bool):
        return "yes" if val else "no"
    if isinstance(val, int):
        return str(val)
    if isinstance(val, float):
        return "%.4f" % val
    return str(val)


def _fmt_delta(val: Any) -> str:
    if val is None:
        return "n/a"
    if isinstance(val, int):
        return "%+d" % val
    if isinstance(val, float):
        return "%+.4f" % val
    return str(val)


def build_report_data(
    baseline: Mapping[str, Any],
    cascade: Mapping[str, Any],
    *,
    commit_sha: str,
) -> Dict[str, Any]:
    split = cascade.get("split") or baseline.get("split") or "eval"
    sample_size = cascade.get("sample_size") or baseline.get("sample_size") or 300
    seed = cascade.get("seed") if cascade.get("seed") is not None else baseline.get("seed")
    threshold = cascade.get("threshold")

    delta = {
        "action_accuracy": _delta(cascade["action_accuracy"], baseline["action_accuracy"]),
        "intent_accuracy": _delta(cascade["intent_accuracy"], baseline["intent_accuracy"]),
        "missed_escalations": _delta(cascade["missed_escalations"], baseline["missed_escalations"]),
        "missed_escalation_rate": _delta(cascade["missed_escalation_rate"], baseline["missed_escalation_rate"]),
        "false_escalations": _delta(cascade["false_escalations"], baseline["false_escalations"]),
        "false_escalation_rate": _delta(cascade["false_escalation_rate"], baseline["false_escalation_rate"]),
        "cost_per_1000_threads": _delta(cascade["cost_per_1000_threads"], baseline["cost_per_1000_threads"]),
    }

    reproducible_commands = {
        "baseline": (
            f"PYTHONPATH=src python3 -m triage.run_eval --data ../raw/twcs.csv --gold ../gold.csv "
            f"--split {split} --sample-size {sample_size} --seed {seed} "
            f"--tier-mode fake --baseline-only --threshold 0.0 "
            f"--price-cheap 0 --price-larger 0 --price-agent 0 "
            f"--format json --out ../reports/baseline-eval.json"
        ),
        "cascade": (
            f"PYTHONPATH=src python3 -m triage.run_eval --data ../raw/twcs.csv --gold ../gold.csv "
            f"--split {split} --sample-size {sample_size} --seed {seed} "
            f"--tier-mode live --threshold {threshold} --max-run-usd 5.0 "
            f"--format json --out ../reports/cascade-eval.json"
        ),
    }

    return {
        "commit_sha": commit_sha,
        "split": split,
        "sample_size": sample_size,
        "seed": seed,
        "baseline": dict(baseline),
        "cascade": dict(cascade),
        "delta": delta,
        "reproducible_commands": reproducible_commands,
    }


def render_markdown(report: Mapping[str, Any]) -> str:
    b = report["baseline"]
    c = report["cascade"]
    d = report["delta"]
    b_p95 = b.get("p95_latency_ms") or {}
    c_p95 = c.get("p95_latency_ms") or {}

    rows = [
        ("threads_scored", _fmt(b["threads_scored"]), _fmt(c["threads_scored"]), "n/a"),
        ("action_accuracy", _fmt(b["action_accuracy"]), _fmt(c["action_accuracy"]), _fmt_delta(d["action_accuracy"])),
        ("intent_accuracy", _fmt(b["intent_accuracy"]), _fmt(c["intent_accuracy"]), _fmt_delta(d["intent_accuracy"])),
        ("missed_escalations", _fmt(b["missed_escalations"]), _fmt(c["missed_escalations"]), _fmt_delta(d["missed_escalations"])),
        ("missed_escalation_rate", _fmt(b["missed_escalation_rate"]), _fmt(c["missed_escalation_rate"]), _fmt_delta(d["missed_escalation_rate"])),
        ("false_escalations", _fmt(b["false_escalations"]), _fmt(c["false_escalations"]), _fmt_delta(d["false_escalations"])),
        ("false_escalation_rate", _fmt(b["false_escalation_rate"]), _fmt(c["false_escalation_rate"]), _fmt_delta(d["false_escalation_rate"])),
        ("tier_share.cheap", _fmt(b["tier_shares"].get("cheap")), _fmt(c["tier_shares"].get("cheap")), "n/a"),
        ("tier_share.larger", _fmt(b["tier_shares"].get("larger")), _fmt(c["tier_shares"].get("larger")), "n/a"),
        ("tier_share.agent", _fmt(b["tier_shares"].get("agent")), _fmt(c["tier_shares"].get("agent")), "n/a"),
        ("cost_per_1000_threads (USD)", _fmt(b["cost_per_1000_threads"]), _fmt(c["cost_per_1000_threads"]), _fmt_delta(d["cost_per_1000_threads"])),
        ("total_usd_spent", _fmt(b.get("total_usd_spent")), _fmt(c.get("total_usd_spent")), "n/a"),
        ("p95_latency_ms.larger", _fmt(b_p95.get("larger")), _fmt(c_p95.get("larger")), "n/a"),
        ("p95_latency_ms.agent", _fmt(b_p95.get("agent")), _fmt(c_p95.get("agent")), "n/a"),
        ("prices_are_placeholders", _fmt(b["prices_are_placeholders"]), _fmt(c["prices_are_placeholders"]), "n/a"),
    ]

    lines = [
        "# Support Triage Cascade Benchmark Report",
        "",
        f"- **Commit SHA:** `{report['commit_sha']}`",
        f"- **Split / Sample / Seed:** `{report['split']}` / `{report['sample_size']}` / `{report['seed']}`",
        "- **Data Hygiene:** Aggregate-only metrics (zero tweet text, zero author/brand IDs, zero thread IDs; CC BY-NC-SA 4.0 compliant).",
        "",
        "| metric | baseline (cheap-only) | cascade (live) | delta |",
        "| --- | --- | --- | --- |",
    ]
    for metric, bv, cv, dv in rows:
        lines.append(f"| {metric} | {bv} | {cv} | {dv} |")

    lines += [
        "",
        "## Reproducible Commands",
        "",
        "```bash",
        report["reproducible_commands"]["baseline"],
        report["reproducible_commands"]["cascade"],
        "```",
        "",
    ]
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--cascade", required=True)
    parser.add_argument("--out-md", required=True)
    parser.add_argument("--out-json", required=True)
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parents[1]
    try:
        baseline = _load_and_validate_report(Path(args.baseline), "baseline")
        cascade = _load_and_validate_report(Path(args.cascade), "cascade")
        report_data = build_report_data(baseline, cascade, commit_sha=_git_sha(repo_root))
        md_text = render_markdown(report_data)
        json_text = json.dumps(report_data, sort_keys=True, indent=2) + "\n"
    except BenchmarkReportError as exc:
        print("error: %s" % exc, file=sys.stderr)
        return 2

    out_md = Path(args.out_md)
    out_json = Path(args.out_json)
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(md_text, encoding="utf-8")
    out_json.write_text(json_text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
