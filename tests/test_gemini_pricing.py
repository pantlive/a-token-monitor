"""Gemini / Antigravity 模型的 API 等价单价。"""

from __future__ import annotations

import unittest

from a_token_monitor.usage import TokenUsage, pricing_metadata
from a_token_monitor.usage.pricing import _estimate_usage, _lookup_pricing


# 中文注释：2027-01-01 00:00 UTC，Gemini 3.8 / 3.6 Flash 的涨价时间点。
_FLASH_PRICE_CHANGE = 1_798_761_600.0


def _usage(input_tokens: int, cached: int = 0, output: int = 0) -> TokenUsage:
    return TokenUsage(
        input_tokens=input_tokens,
        cached_input_tokens=cached,
        output_tokens=output,
        total_tokens=input_tokens + output,
    )


def _cost(usage: TokenUsage, model: str, timestamp: float | None = None) -> float:
    return _estimate_usage(usage, model, timestamp)["estimated_cost_usd"]


class GeminiPricingTests(unittest.TestCase):
    def test_antigravity_ids_resolve_to_official_prices(self) -> None:
        cases = {
            "gemini-4-hydrogen-xhigh": (1.5, 0.075, 7.5),
            "gemini-4-hydrogen-high": (1.5, 0.075, 7.5),
            "gemini-4-hydrogen-medium": (1.5, 0.075, 7.5),
            "gemini-4-hydrogen-low": (1.5, 0.075, 7.5),
            "gemini-4-carbon": (4, 0.2, 20),
            "gemini-4-neon": (3, 0.15, 15),
            "gemini-4-argon": (4, 0.2, 20),
            "gemini-3.8-flash": (0.75, 0.075, 3.75),
            "gemini-3.6-flash": (0.75, 0.075, 3.75),
            "gemini-3.5-flash-lite": (0.3, 0.03, 2.5),
            "gemini-3.1-flash-lite": (0.25, 0.025, 1.5),
            "gemini-3.1-pro-preview": (2, 0.2, 12),
            "gemini-3-flash": (0.5, 0.05, 3),
            "gemini-3-flash-preview": (0.5, 0.05, 3),
            "gemini-2.5-flash-lite": (0.1, 0.01, 0.4),
            "models/Gemini-3-Flash": (0.5, 0.05, 3),
        }
        for model, expected in cases.items():
            with self.subTest(model=model):
                pricing = _lookup_pricing(model)
                self.assertIsNotNone(pricing)
                self.assertEqual(
                    (pricing.input_usd, pricing.cached_input_usd, pricing.output_usd),
                    expected,
                )

    def test_cached_input_uses_cache_price(self) -> None:
        usage = _usage(100_000, cached=40_000, output=10_000)
        self.assertAlmostEqual(
            _cost(usage, "gemini-4-hydrogen-high"),
            (60_000 * 1.5 + 40_000 * 0.075 + 10_000 * 7.5) / 1_000_000,
        )

    def test_pro_surcharge_starts_above_200k(self) -> None:
        self.assertAlmostEqual(
            _cost(_usage(200_000, cached=100_000, output=1_000), "gemini-3.1-pro-preview"),
            (100_000 * 2 + 100_000 * 0.2 + 1_000 * 12) / 1_000_000,
        )
        self.assertAlmostEqual(
            _cost(_usage(200_001, cached=100_000, output=1_000), "gemini-3.1-pro-preview"),
            (100_001 * 4 + 100_000 * 0.4 + 1_000 * 18) / 1_000_000,
        )

    def test_flash_has_no_long_context_surcharge(self) -> None:
        for model, price in (("gemini-3-flash", 0.5), ("gemini-4-hydrogen-low", 1.5)):
            with self.subTest(model=model):
                self.assertAlmostEqual(
                    _cost(_usage(300_000), model), 300_000 * price / 1_000_000
                )

    def test_flash_price_changes_in_2027(self) -> None:
        usage = _usage(1_000_000)
        for model in ("gemini-3.8-flash", "gemini-3.6-flash"):
            with self.subTest(model=model):
                self.assertAlmostEqual(_cost(usage, model, _FLASH_PRICE_CHANGE - 1), 0.75)
                self.assertAlmostEqual(_cost(usage, model, _FLASH_PRICE_CHANGE), 1.5)

    def test_models_without_official_price_stay_unpriced(self) -> None:
        for model in (
            "gemini-3",
            "gemini-4",
            "gemini-2.5-pro",
            "gemini-2.5-flash",
            "gemini-3.5-flash",
            "local-experimental-model-xyz",
        ):
            with self.subTest(model=model):
                self.assertIsNone(_lookup_pricing(model))

    def test_metadata_names_the_gemini_source(self) -> None:
        metadata = pricing_metadata()
        self.assertEqual(
            metadata["gemini_api_source"],
            "https://ai.google.dev/gemini-api/docs/pricing",
        )
        self.assertIn("Gemini / Antigravity", metadata["note"])


if __name__ == "__main__":
    unittest.main()
