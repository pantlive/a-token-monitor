"""额度对比历史窗口的边界测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from a_token_monitor.quota import QuotaSnapshot, QuotaWindow
from a_token_monitor.quota_compare import build_quota_compare
from a_token_monitor.quota_cycles import (
    PERIOD_FIVE_HOURS,
    PERIOD_WEEK,
    QuotaCycleStore,
)

_NOW = 1_800_000_000.0
_FIVE_HOURS = 5 * 3600.0
_WEEK = 7 * 86400.0


def _observe(
    store: QuotaCycleStore,
    period: str,
    *,
    resets_at: float,
    used_percent: float,
) -> None:
    """按重置时间写入一个额度周期，周期长度由窗口时长决定。"""

    minutes = 300.0 if period == PERIOD_FIVE_HOURS else 10080.0
    store.observe(
        "codex",
        "account-1",
        QuotaSnapshot(
            observed_at=resets_at - 60.0,
            windows=(
                QuotaWindow(
                    limit_id="codex",
                    name="primary",
                    used_percent=used_percent,
                    window_minutes=minutes,
                    resets_at=resets_at,
                ),
            ),
        ),
    )


class QuotaCompareHistoryWindowTests(unittest.TestCase):
    """确认历史只保留最近 8 周 / 12 个 5 小时周期。"""

    def test_week_history_drops_cycles_older_than_eight_weeks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = QuotaCycleStore(Path(temporary_directory))
            _observe(store, PERIOD_WEEK, resets_at=_NOW - 9 * _WEEK, used_percent=42.0)
            _observe(store, PERIOD_WEEK, resets_at=_NOW, used_percent=73.0)

            payload = build_quota_compare(
                "week",
                accounts=[],
                cycle_store=store,
                now=_NOW,
            )

        expected_since = _NOW - 8 * _WEEK
        self.assertEqual(payload["history_since"], expected_since)
        history = payload["history"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["cycle_start"], _NOW - _WEEK)
        self.assertEqual(history[0]["max_used_percent"], 73.0)

    def test_five_hour_history_drops_cycles_older_than_twelve_windows(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = QuotaCycleStore(Path(temporary_directory))
            _observe(
                store,
                PERIOD_FIVE_HOURS,
                resets_at=_NOW - 12 * _FIVE_HOURS,
                used_percent=15.0,
            )
            _observe(
                store,
                PERIOD_FIVE_HOURS,
                resets_at=_NOW,
                used_percent=64.0,
            )

            payload = build_quota_compare(
                "5h",
                accounts=[],
                cycle_store=store,
                now=_NOW,
            )

        expected_since = _NOW - 12 * _FIVE_HOURS
        self.assertEqual(payload["history_since"], expected_since)
        history = payload["history"]
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["cycle_start"], _NOW - _FIVE_HOURS)
        self.assertEqual(history[0]["max_used_percent"], 64.0)


if __name__ == "__main__":
    unittest.main()
