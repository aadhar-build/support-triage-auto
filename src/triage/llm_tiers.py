"""Live Anthropic LLM tiers and fail-closed monthly/per-run budget guard.

All HTTP and environment-variable access is isolated in this module so that
triage.tiers, triage.cheap_tier, triage.router, triage.evaluate, and
triage.run_eval remain 100% network-free and TestNoNetwork-compliant.
"""

from __future__ import annotations

import json
import math
import os
import re
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple

from triage.tiers import (
    ACTIONABLE_ACTIONS,
    ACTIONS,
    INTENTS,
    URGENCIES,
    AgentTier,
    Labels,
    LabellingTier,
)

ANTHROPIC_MESSAGES_URL = "https://api.anthropic.com/v1/messages"
ANTHROPIC_VERSION = "2023-06-01"
DEFAULT_LARGER_MODEL = "claude-haiku-5-5"
DEFAULT_AGENT_MODEL = "claude-sonnet-5-5"
DEFAULT_TIMEOUT_S = 20.0
DEFAULT_MAX_RETRIES = 2
DEFAULT_MONTHLY_CAP_USD = 20.0
DEFAULT_MAX_RUN_USD = 5.0
TOOL_NAME = "emit_triage_labels"

# Published per-1M token pricing (USD). Unknown models fail closed with ValueError.
# Haiku 5.5 has tiered pricing at 100k input tokens.
MODEL_PRICING_PER_1M: Dict[str, Dict[str, Tuple[float, float]]] = {
    "claude-haiku-5-5": {
        "base": (0.10, 0.50),       # <= 100k input tokens
        "long": (0.50, 2.50),       # > 100k input tokens
    },
    "claude-sonnet-5-5": {
        "base": (2.00, 10.00),
        "long": (2.00, 10.00),
    },
}
_LONG_PROMPT_THRESHOLD = 100_000
_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL | re.IGNORECASE)
_EPS = 1e-12


class BudgetExceededError(RuntimeError):
    """Raised before issuing an API call when monthly or per-run cap would be exceeded."""


def default_budget_ledger_path(now: Optional[datetime] = None) -> Path:
    """Return the default monthly spend ledger path anchored outside repo/."""
    dt = now or datetime.now(timezone.utc)
    return Path(__file__).resolve().parents[3] / f".triage-spend-{dt.strftime('%Y-%m')}.json"


def compute_call_usd(model: str, input_tokens: int, output_tokens: int) -> float:
    """Compute exact USD cost for a priced model; fail closed on unknown models."""
    if model not in MODEL_PRICING_PER_1M:
        raise ValueError("unpriced/unknown model %r" % (model,))
    if isinstance(input_tokens, bool) or not isinstance(input_tokens, int) or input_tokens < 0:
        raise ValueError("input_tokens must be a non-negative int, got %r" % (input_tokens,))
    if isinstance(output_tokens, bool) or not isinstance(output_tokens, int) or output_tokens < 0:
        raise ValueError("output_tokens must be a non-negative int, got %r" % (output_tokens,))
    tier_key = "long" if input_tokens > _LONG_PROMPT_THRESHOLD else "base"
    in_rate, out_rate = MODEL_PRICING_PER_1M[model][tier_key]
    return (input_tokens * in_rate + output_tokens * out_rate) / 1_000_000.0


def _validate_cap(name: str, value: float) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise ValueError("%s must be a finite number, got %r" % (name, value))
    if not (0.0 <= value <= DEFAULT_MONTHLY_CAP_USD):
        raise ValueError("%s must be in [0, %.2f], got %r" % (name, DEFAULT_MONTHLY_CAP_USD, value))
    return float(value)


class BudgetGuard:
    """Enforces independent monthly and per-run USD caps with atomic ledger persistence."""

    def __init__(
        self,
        ledger_path: Optional[Path | str] = None,
        max_run_usd: float = DEFAULT_MAX_RUN_USD,
        monthly_cap_usd: float = DEFAULT_MONTHLY_CAP_USD,
    ):
        self.ledger_path = Path(ledger_path) if ledger_path is not None else default_budget_ledger_path()
        self.max_run_usd = _validate_cap("max_run_usd", max_run_usd)
        self.monthly_cap_usd = _validate_cap("monthly_cap_usd", monthly_cap_usd)
        self._prior_month_spent_usd = self._read_prior_month_spent()
        self.run_spent_usd: float = 0.0
        self.calls_by_tier: Dict[str, int] = {}
        self.usd_by_tier: Dict[str, float] = {}
        self.latencies_ms_by_tier: Dict[str, List[float]] = {}

    @property
    def prior_month_spent_usd(self) -> float:
        return self._prior_month_spent_usd

    @property
    def month_spent_usd(self) -> float:
        return self._prior_month_spent_usd + self.run_spent_usd

    def _read_prior_month_spent(self) -> float:
        if not self.ledger_path.exists():
            return 0.0
        try:
            raw = json.loads(self.ledger_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError("cannot read budget ledger %s: %s" % (self.ledger_path, exc)) from exc
        if not isinstance(raw, dict) or "month_spent_usd" not in raw:
            raise ValueError("malformed budget ledger %s: missing month_spent_usd" % self.ledger_path)
        val = raw["month_spent_usd"]
        if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(val) or val < 0:
            raise ValueError("malformed budget ledger %s: invalid month_spent_usd %r" % (self.ledger_path, val))
        return float(val)

    def _flush_ledger(self) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        now = datetime.now(timezone.utc)
        payload = {
            "month": now.strftime("%Y-%m"),
            "month_spent_usd": round(self.month_spent_usd, 10),
            "updated_at": now.isoformat(),
        }
        fd, tmp_path = tempfile.mkstemp(
            prefix=".triage-spend-tmp-",
            suffix=".json",
            dir=str(self.ledger_path.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, sort_keys=True, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_path, self.ledger_path)
        except Exception:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def check_before_call(self, model: str, est_input_tokens: int, max_tokens: int) -> float:
        """Fail closed if estimated worst-case call exceeds monthly or per-run cap."""
        est_call_usd = compute_call_usd(model, est_input_tokens, max_tokens)
        if self._prior_month_spent_usd + self.run_spent_usd + est_call_usd > self.monthly_cap_usd + _EPS:
            raise BudgetExceededError(
                "monthly budget cap exceeded: prior=%.4f + run=%.4f + est=%.4f > cap=%.2f"
                % (self._prior_month_spent_usd, self.run_spent_usd, est_call_usd, self.monthly_cap_usd)
            )
        if self.run_spent_usd + est_call_usd > self.max_run_usd + _EPS:
            raise BudgetExceededError(
                "per-run budget cap exceeded: run=%.4f + est=%.4f > max_run=%.2f"
                % (self.run_spent_usd, est_call_usd, self.max_run_usd)
            )
        return est_call_usd

    def record_call(
        self,
        tier_name: str,
        model: str,
        input_tokens: int,
        output_tokens: int,
        latency_ms: float,
    ) -> float:
        """Record actual token spend & latency and atomically flush the monthly ledger."""
        actual_usd = compute_call_usd(model, input_tokens, output_tokens)
        self.run_spent_usd += actual_usd
        self.calls_by_tier[tier_name] = self.calls_by_tier.get(tier_name, 0) + 1
        self.usd_by_tier[tier_name] = self.usd_by_tier.get(tier_name, 0.0) + actual_usd
        self.latencies_ms_by_tier.setdefault(tier_name, []).append(float(latency_ms))
        self._flush_ledger()
        return actual_usd

    def avg_price_per_call(self, tier_name: str) -> float:
        """Return actual average USD per call for tier_name, guarding 0 calls -> 0.0."""
        calls = self.calls_by_tier.get(tier_name, 0)
        return (self.usd_by_tier.get(tier_name, 0.0) / calls) if calls else 0.0

    def p95_latency_ms(self) -> Dict[str, Optional[float]]:
        """Return nearest-rank p95 latency in milliseconds for each cascade tier."""
        result: Dict[str, Optional[float]] = {}
        for tier in ("cheap", "larger", "agent"):
            vals = self.latencies_ms_by_tier.get(tier)
            if not vals:
                result[tier] = None
            else:
                ordered = sorted(vals)
                idx = max(0, math.ceil(0.95 * len(ordered)) - 1)
                result[tier] = round(ordered[idx], 4)
        return result


def _format_thread(thread) -> str:
    lines: List[str] = []
    for i, turn in enumerate(thread.turns, start=1):
        role = "Customer" if turn.inbound else "Support"
        lines.append(f"[{i}] {role}: {turn.text}")
    return "\n".join(lines)


def _estimate_input_tokens(system_prompt: str, user_prompt: str) -> int:
    return max(1, (len(system_prompt) + len(user_prompt)) // 3 + 256)


def _make_urllib_transport(
    api_key: str,
    *,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    max_retries: int = DEFAULT_MAX_RETRIES,
    sleep_fn: Callable[[float], None] = time.sleep,
) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    def _send(payload: Dict[str, Any]) -> Dict[str, Any]:
        body = json.dumps(payload).encode("utf-8")
        headers = {
            "x-api-key": api_key,
            "anthropic-version": ANTHROPIC_VERSION,
            "content-type": "application/json",
        }
        attempt = 0
        while True:
            req = urllib.request.Request(ANTHROPIC_MESSAGES_URL, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=timeout_s) as resp:
                    return json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                retryable = exc.code == 429 or (500 <= exc.code < 600)
                if retryable and attempt < max_retries:
                    attempt += 1
                    sleep_fn(min(2.0 ** attempt, 4.0))
                    continue
                raise RuntimeError("Anthropic API HTTP %d" % exc.code) from exc
            except urllib.error.URLError as exc:
                if attempt < max_retries:
                    attempt += 1
                    sleep_fn(min(2.0 ** attempt, 4.0))
                    continue
                raise RuntimeError("Anthropic API network error: %s" % exc.reason) from exc

    return _send


def _extract_tool_payload(response: Mapping[str, Any], tool_name: str = TOOL_NAME) -> Dict[str, Any]:
    content = response.get("content")
    if not isinstance(content, list):
        raise ValueError("malformed Anthropic response: missing content list")
    for block in content:
        if isinstance(block, Mapping) and block.get("type") == "tool_use" and block.get("name") == tool_name:
            inp = block.get("input")
            if isinstance(inp, dict):
                return inp
            raise ValueError("malformed tool_use input: expected dict")
    for block in content:
        if isinstance(block, Mapping) and block.get("type") == "text" and isinstance(block.get("text"), str):
            text = block["text"].strip()
            match = _FENCE_RE.search(text)
            candidate = match.group(1).strip() if match else text
            try:
                parsed = json.loads(candidate)
            except json.JSONDecodeError as exc:
                raise ValueError("malformed JSON fallback in Anthropic response") from exc
            if isinstance(parsed, dict):
                return parsed
            raise ValueError("JSON fallback must be an object")
    raise ValueError("Anthropic response contained neither tool_use nor JSON text block")


def _extract_usage(response: Mapping[str, Any]) -> Tuple[int, int]:
    usage = response.get("usage")
    if not isinstance(usage, Mapping):
        raise ValueError("malformed Anthropic response: missing usage")
    in_tok = usage.get("input_tokens")
    out_tok = usage.get("output_tokens")
    if isinstance(in_tok, bool) or not isinstance(in_tok, int) or in_tok < 0:
        raise ValueError("invalid usage.input_tokens: %r" % (in_tok,))
    if isinstance(out_tok, bool) or not isinstance(out_tok, int) or out_tok < 0:
        raise ValueError("invalid usage.output_tokens: %r" % (out_tok,))
    return in_tok, out_tok


def _labels_from_dict(data: Mapping[str, Any]) -> Labels:
    for key in ("intent", "urgency", "action", "confidence"):
        if key not in data:
            raise ValueError("missing required label field %r" % (key,))
    return Labels(
        intent=data["intent"],
        urgency=data["urgency"],
        action=data["action"],
        confidence=float(data["confidence"]) if isinstance(data["confidence"], (int, float))
        and not isinstance(data["confidence"], bool) else data["confidence"],
    )


def _resolve_transport(
    transport: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]],
    api_key: Optional[str],
    timeout_s: float,
    max_retries: int,
) -> Callable[[Dict[str, Any]], Dict[str, Any]]:
    if transport is not None:
        return transport
    resolved_key = api_key if api_key is not None else os.environ.get("ANTHROPIC_API_KEY", "").strip()
    if not resolved_key:
        raise ValueError("ANTHROPIC_API_KEY is required for live LLM tiers")
    return _make_urllib_transport(resolved_key, timeout_s=timeout_s, max_retries=max_retries)


_LARGER_SYSTEM_PROMPT = (
    "You are a customer-support triage classifier. Classify the customer support thread into "
    "intent, urgency, action, and confidence in [0, 1] by calling emit_triage_labels. "
    "Escalate when the customer reports account lockout, billing dispute/fraud, outage/critical bug, "
    "or severe complaint requiring human intervention."
)

_LARGER_TOOL_SCHEMA: Dict[str, Any] = {
    "name": TOOL_NAME,
    "description": "Emit validated support triage labels for a customer thread.",
    "input_schema": {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": list(INTENTS)},
            "urgency": {"type": "string", "enum": list(URGENCIES)},
            "action": {"type": "string", "enum": list(ACTIONS)},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
        },
        "required": ["intent", "urgency", "action", "confidence"],
        "additionalProperties": False,
    },
}

_AGENT_SYSTEM_PROMPT = (
    "You are a customer-support resolution verification agent. Review the thread and proposed "
    "triage labels. Draft a concise safe response if action is answer/ask, or flag policy_risk "
    "or missing_evidence when a human must handle the case. Call emit_triage_labels."
)

_AGENT_TOOL_SCHEMA: Dict[str, Any] = {
    "name": TOOL_NAME,
    "description": "Verify actionable triage labels with policy risk and evidence checks.",
    "input_schema": {
        "type": "object",
        "properties": {
            "intent": {"type": "string", "enum": list(INTENTS)},
            "urgency": {"type": "string", "enum": list(URGENCIES)},
            "action": {"type": "string", "enum": list(ACTIONS)},
            "confidence": {"type": "number", "minimum": 0.0, "maximum": 1.0},
            "policy_risk": {"type": "boolean"},
            "missing_evidence": {"type": "boolean"},
            "resolution_draft": {"type": "string"},
        },
        "required": [
            "intent",
            "urgency",
            "action",
            "confidence",
            "policy_risk",
            "missing_evidence",
            "resolution_draft",
        ],
        "additionalProperties": False,
    },
}


class LlmLargerTier(LabellingTier):
    """Live Anthropic larger labelling tier (default: claude-haiku-5-5)."""

    name = "larger"

    def __init__(
        self,
        model: str = DEFAULT_LARGER_MODEL,
        budget_guard: Optional[BudgetGuard] = None,
        *,
        api_key: Optional[str] = None,
        transport: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        max_tokens: int = 256,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ):
        if model not in MODEL_PRICING_PER_1M:
            raise ValueError("unpriced/unknown model %r" % (model,))
        self.model = model
        self.model_id = model
        self.max_tokens = max_tokens
        self.budget_guard = budget_guard or BudgetGuard()
        self._transport = _resolve_transport(transport, api_key, timeout_s, max_retries)
        self.price_per_call = 0.0

    def label(self, thread) -> Labels:
        user_prompt = "Support thread:\n" + _format_thread(thread)
        est_in = _estimate_input_tokens(_LARGER_SYSTEM_PROMPT, user_prompt)
        self.budget_guard.check_before_call(self.model, est_in, self.max_tokens)

        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": 0.0,
            "system": _LARGER_SYSTEM_PROMPT,
            "tools": [_LARGER_TOOL_SCHEMA],
            "tool_choice": {"type": "tool", "name": TOOL_NAME},
            "messages": [{"role": "user", "content": user_prompt}],
        }
        t0 = time.perf_counter()
        response = self._transport(payload)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        in_tok, out_tok = _extract_usage(response)
        self.budget_guard.record_call(self.name, self.model, in_tok, out_tok, latency_ms)
        self.price_per_call = self.budget_guard.avg_price_per_call(self.name)

        tool_data = _extract_tool_payload(response, TOOL_NAME)
        return _labels_from_dict(tool_data)


class LlmAgentTier(AgentTier):
    """Live Anthropic verification agent tier (default: claude-sonnet-5-5)."""

    name = "agent"

    def __init__(
        self,
        model: str = DEFAULT_AGENT_MODEL,
        budget_guard: Optional[BudgetGuard] = None,
        *,
        api_key: Optional[str] = None,
        transport: Optional[Callable[[Dict[str, Any]], Dict[str, Any]]] = None,
        max_tokens: int = 512,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_retries: int = DEFAULT_MAX_RETRIES,
    ):
        if model not in MODEL_PRICING_PER_1M:
            raise ValueError("unpriced/unknown model %r" % (model,))
        self.model = model
        self.model_id = model
        self.max_tokens = max_tokens
        self.budget_guard = budget_guard or BudgetGuard()
        self._transport = _resolve_transport(transport, api_key, timeout_s, max_retries)
        self.price_per_call = 0.0

    def act(self, thread, labels: Labels) -> Labels:
        user_prompt = (
            f"Proposed labels: intent={labels.intent}, urgency={labels.urgency}, "
            f"action={labels.action}, confidence={labels.confidence:.2f}\n\n"
            "Support thread:\n" + _format_thread(thread)
        )
        est_in = _estimate_input_tokens(_AGENT_SYSTEM_PROMPT, user_prompt)
        self.budget_guard.check_before_call(self.model, est_in, self.max_tokens)

        payload = {
            "model": self.model,
            "max_tokens": self.max_tokens,
            "temperature": 0.0,
            "system": _AGENT_SYSTEM_PROMPT,
            "tools": [_AGENT_TOOL_SCHEMA],
            "tool_choice": {"type": "tool", "name": TOOL_NAME},
            "messages": [{"role": "user", "content": user_prompt}],
        }
        t0 = time.perf_counter()
        response = self._transport(payload)
        latency_ms = (time.perf_counter() - t0) * 1000.0
        in_tok, out_tok = _extract_usage(response)
        self.budget_guard.record_call(self.name, self.model, in_tok, out_tok, latency_ms)
        self.price_per_call = self.budget_guard.avg_price_per_call(self.name)

        tool_data = _extract_tool_payload(response, TOOL_NAME)
        parsed = _labels_from_dict(tool_data)

        # Deterministic policy + resolution-draft verification for actionable actions
        if parsed.action in ACTIONABLE_ACTIONS:
            policy_risk = bool(tool_data.get("policy_risk", False))
            missing_evidence = bool(tool_data.get("missing_evidence", False))
            draft = str(tool_data.get("resolution_draft", "")).strip()
            if policy_risk or missing_evidence or (parsed.action == "answer" and not draft):
                return Labels(parsed.intent, parsed.urgency, "escalate", parsed.confidence)
        return parsed
