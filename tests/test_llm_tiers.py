"""Tests for triage.llm_tiers using injectable fake transport only (zero live API calls)."""

import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from triage.llm_tiers import (
    ANTHROPIC_MESSAGES_URL,
    DEFAULT_AGENT_MODEL,
    DEFAULT_LARGER_MODEL,
    MODEL_PRICING_PER_1M,
    BudgetExceededError,
    BudgetGuard,
    LlmAgentTier,
    LlmLargerTier,
    compute_call_usd,
    default_budget_ledger_path,
)
from triage.threads import Thread, Turn
from triage.tiers import AgentTier, Labels, LabellingTier

T0 = datetime(2017, 10, 31, 22, 0, 0, tzinfo=timezone.utc)


def make_thread(root_id: int, text: str) -> Thread:
    turn = Turn(root_id, f"cust_{root_id}", True, T0, text)
    return Thread(root_tweet_id=root_id, brand_ids=(), turns=(turn,), brand_replied=False)


class RecordingTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, payload):
        self.calls.append(payload)
        if not self.responses:
            raise AssertionError("unexpected extra transport call")
        resp = self.responses.pop(0)
        if isinstance(resp, Exception):
            raise resp
        return resp


def tool_response(tool_input, input_tokens=1000, output_tokens=100, tool_name="emit_triage_labels"):
    return {
        "id": "msg_fake",
        "type": "message",
        "role": "assistant",
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_fake",
                "name": tool_name,
                "input": tool_input,
            }
        ],
        "usage": {
            "input_tokens": input_tokens,
            "output_tokens": output_tokens,
        },
    }


class TestPricingAndLedgerPath(unittest.TestCase):
    def test_pinned_models_and_pricing(self):
        self.assertEqual(DEFAULT_LARGER_MODEL, "claude-haiku-5-5")
        self.assertEqual(DEFAULT_AGENT_MODEL, "claude-sonnet-5-5")
        self.assertEqual(ANTHROPIC_MESSAGES_URL, "https://api.anthropic.com/v1/messages")
        self.assertIn("claude-haiku-5-5", MODEL_PRICING_PER_1M)
        self.assertIn("claude-sonnet-5-5", MODEL_PRICING_PER_1M)

        # claude-haiku-5-5 <= 100k: $0.10/1M in, $0.50/1M out
        self.assertAlmostEqual(compute_call_usd("claude-haiku-5-5", 100_000, 100_000), 0.01 + 0.05)
        # claude-haiku-5-5 > 100k: $0.50/1M in, $2.50/1M out
        self.assertAlmostEqual(compute_call_usd("claude-haiku-5-5", 200_000, 100_000), 0.10 + 0.25)
        # claude-sonnet-5-5: $2.00/1M in, $10.00/1M out
        self.assertAlmostEqual(compute_call_usd("claude-sonnet-5-5", 500_000, 100_000), 1.00 + 1.00)

    def test_unknown_model_fails_closed(self):
        with self.assertRaises(ValueError):
            compute_call_usd("claude-unknown-99", 100, 100)

    def test_default_ledger_path_is_outside_repo(self):
        repo_root = Path(__file__).resolve().parents[1]
        ledger = default_budget_ledger_path(datetime(2026, 12, 3, tzinfo=timezone.utc))
        self.assertEqual(ledger.parent, repo_root.parent)
        self.assertEqual(ledger.name, ".triage-spend-2026-12.json")


class TestBudgetGuard(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ledger = Path(self._tmp.name) / ".triage-spend-2026-12.json"

    def _write_ledger(self, month_spent_usd: float):
        self.ledger.write_text(
            json.dumps({"month": "2026-12", "month_spent_usd": month_spent_usd}),
            encoding="utf-8",
        )

    def test_budget_guard_separates_monthly_and_per_run_caps(self):
        # Prior = $14.00, max_run = $5.00, monthly_cap = $20.00 -> allows up to $5.00 ($19.00 <= $20.00)
        self._write_ledger(14.00)
        guard = BudgetGuard(ledger_path=self.ledger, max_run_usd=5.00, monthly_cap_usd=20.00)
        self.assertAlmostEqual(guard.prior_month_spent_usd, 14.00)
        self.assertAlmostEqual(guard.run_spent_usd, 0.0)

        # 250k out on sonnet = $2.50 -> allowed
        est = guard.check_before_call("claude-sonnet-5-5", 0, 250_000)
        self.assertAlmostEqual(est, 2.50)
        guard.record_call("agent", "claude-sonnet-5-5", 0, 250_000, 42.0)
        self.assertAlmostEqual(guard.run_spent_usd, 2.50)
        self.assertAlmostEqual(guard.month_spent_usd, 16.50)
        # Flushed ledger should equal prior + run (zero double counting)
        flushed = json.loads(self.ledger.read_text(encoding="utf-8"))
        self.assertAlmostEqual(flushed["month_spent_usd"], 16.50)

        # Another $2.50 -> total run $5.00, total month $19.00 -> allowed
        guard.check_before_call("claude-sonnet-5-5", 0, 250_000)
        guard.record_call("agent", "claude-sonnet-5-5", 0, 250_000, 55.0)
        self.assertAlmostEqual(guard.run_spent_usd, 5.00)
        self.assertAlmostEqual(guard.month_spent_usd, 19.00)

        # Even $0.01 more exceeds per-run cap ($5.00)
        with self.assertRaises(BudgetExceededError):
            guard.check_before_call("claude-sonnet-5-5", 0, 1_000)

        # Prior = $16.00, max_run = $5.00, monthly_cap = $20.00 -> rejects $4.01 on monthly cap
        self._write_ledger(16.00)
        guard2 = BudgetGuard(ledger_path=self.ledger, max_run_usd=5.00, monthly_cap_usd=20.00)
        transport = RecordingTransport([])
        tier = LlmAgentTier(budget_guard=guard2, transport=transport, max_tokens=401_000)
        with self.assertRaises(BudgetExceededError):
            tier.act(make_thread(1, "hello"), Labels("delivery", "normal", "ask", 0.9))
        self.assertEqual(len(transport.calls), 0)

    def test_zero_call_division_guard_and_p95(self):
        guard = BudgetGuard(ledger_path=self.ledger, max_run_usd=5.0, monthly_cap_usd=20.0)
        self.assertEqual(guard.avg_price_per_call("larger"), 0.0)
        self.assertEqual(guard.avg_price_per_call("agent"), 0.0)
        self.assertEqual(guard.p95_latency_ms(), {"cheap": None, "larger": None, "agent": None})

        for lat in (10.0, 20.0, 30.0, 40.0, 100.0):
            guard.record_call("larger", "claude-haiku-5-5", 1000, 100, lat)
        self.assertAlmostEqual(guard.p95_latency_ms()["larger"], 100.0)
        self.assertIsNone(guard.p95_latency_ms()["agent"])


class TestLlmTiers(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.ledger = Path(self._tmp.name) / ".triage-spend-2026-12.json"
        self.guard = BudgetGuard(ledger_path=self.ledger, max_run_usd=5.0, monthly_cap_usd=20.0)

    def test_llm_larger_tier_extracts_tool_json_and_computes_usd(self):
        transport = RecordingTransport([
            tool_response(
                {"intent": "billing", "urgency": "high", "action": "escalate", "confidence": 0.92},
                input_tokens=2000,
                output_tokens=100,
            )
        ])
        tier = LlmLargerTier(budget_guard=self.guard, transport=transport)
        self.assertIsInstance(tier, LabellingTier)
        self.assertEqual(tier.name, "larger")

        got = tier.label(make_thread(10, "charged twice on my invoice"))
        self.assertEqual(got, Labels("billing", "high", "escalate", 0.92))
        self.assertEqual(len(transport.calls), 1)
        sent = transport.calls[0]
        self.assertEqual(sent["model"], "claude-haiku-5-5")
        self.assertEqual(sent["tool_choice"], {"type": "tool", "name": "emit_triage_labels"})

        expected_usd = compute_call_usd("claude-haiku-5-5", 2000, 100)
        self.assertAlmostEqual(self.guard.run_spent_usd, expected_usd)
        self.assertAlmostEqual(self.guard.avg_price_per_call("larger"), expected_usd)

    def test_llm_larger_tier_fallback_fenced_json_and_rejects_invalid(self):
        # Fenced JSON fallback
        transport = RecordingTransport([
            {
                "content": [
                    {
                        "type": "text",
                        "text": '```json\n{"intent":"delivery","urgency":"normal","action":"ask","confidence":0.8}\n```',
                    }
                ],
                "usage": {"input_tokens": 500, "output_tokens": 50},
            }
        ])
        tier = LlmLargerTier(budget_guard=self.guard, transport=transport)
        self.assertEqual(tier.label(make_thread(11, "where is my order")),
                         Labels("delivery", "normal", "ask", 0.8))

        # Invalid enum rejected
        bad_enum = RecordingTransport([
            tool_response({"intent": "weather", "urgency": "normal", "action": "ask", "confidence": 0.8})
        ])
        with self.assertRaises(ValueError):
            LlmLargerTier(budget_guard=self.guard, transport=bad_enum).label(make_thread(12, "hi"))

        # Malformed JSON rejected
        bad_json = RecordingTransport([
            {"content": [{"type": "text", "text": "not json at all"}],
             "usage": {"input_tokens": 100, "output_tokens": 20}}
        ])
        with self.assertRaises(ValueError):
            LlmLargerTier(budget_guard=self.guard, transport=bad_json).label(make_thread(13, "hi"))

    def test_llm_agent_tier_policy_and_evidence_escalation(self):
        transport = RecordingTransport([
            tool_response(
                {
                    "intent": "delivery",
                    "urgency": "normal",
                    "action": "answer",
                    "confidence": 0.9,
                    "policy_risk": True,
                    "missing_evidence": False,
                    "resolution_draft": "We can issue a refund right away.",
                },
                input_tokens=1500,
                output_tokens=200,
            ),
            tool_response(
                {
                    "intent": "delivery",
                    "urgency": "normal",
                    "action": "answer",
                    "confidence": 0.88,
                    "policy_risk": False,
                    "missing_evidence": False,
                    "resolution_draft": "Please share your order number via DM.",
                },
                input_tokens=1500,
                output_tokens=200,
            ),
        ])
        agent = LlmAgentTier(budget_guard=self.guard, transport=transport)
        self.assertIsInstance(agent, AgentTier)
        self.assertEqual(agent.name, "agent")

        # policy_risk=True forces deterministic escalation
        out1 = agent.act(make_thread(20, "refund me"), Labels("delivery", "normal", "answer", 0.9))
        self.assertEqual(out1.action, "escalate")

        # Clean answer with resolution_draft passes through
        out2 = agent.act(make_thread(21, "track order"), Labels("delivery", "normal", "answer", 0.88))
        self.assertEqual(out2.action, "answer")

    def test_requires_api_key_when_no_transport_injected(self):
        with mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                LlmLargerTier(budget_guard=self.guard)

    def test_unknown_model_rejected_at_init(self):
        with self.assertRaises(ValueError):
            LlmLargerTier(model="gpt-unknown", budget_guard=self.guard, transport=RecordingTransport([]))
        with self.assertRaises(ValueError):
            LlmAgentTier(model="gpt-unknown", budget_guard=self.guard, transport=RecordingTransport([]))


if __name__ == "__main__":
    unittest.main()
