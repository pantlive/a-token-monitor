"""额度对比历史窗口的边界测试。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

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


class QuotaCompareLiveUsageTests(unittest.TestCase):
    """进行中的周期用当前窗口的实时用量补上 token 和美元。"""

    # 中文注释：故意让重置时间不落在整点上，周期表取整后的起点会和快照推出的
    # 起点差出几百到上千秒。
    _RESETS_AT = _NOW + 100_000.0 + 1_500.0

    def _build(
        self,
        store: QuotaCycleStore,
        *,
        account_key: str = "account-1",
    ) -> dict[str, object]:
        account = {
            "product": "codex",
            "account_key": account_key,
            "quota": {
                "observed_at": _NOW - 60.0,
                "windows": [
                    {
                        "limit_id": "codex",
                        "name": "primary",
                        "period": "week",
                        "used_percent": 40.0,
                        "window_minutes": 10080.0,
                        "resets_at": self._RESETS_AT,
                    }
                ],
            },
        }
        with patch(
            "a_token_monitor.quota_compare.sum_account_usage",
            return_value=(True, 1234, 5.5),
        ):
            return build_quota_compare(
                "week",
                accounts=[account],
                cycle_store=store,
                usage_index=Path("unused.sqlite3"),
                now=_NOW,
            )

    def test_pending_current_cycle_takes_live_usage(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = QuotaCycleStore(Path(temporary_directory))
            _observe(
                store,
                PERIOD_WEEK,
                resets_at=self._RESETS_AT - _WEEK,
                used_percent=70.0,
            )
            _observe(store, PERIOD_WEEK, resets_at=self._RESETS_AT, used_percent=40.0)

            payload = self._build(store)

        current, previous = payload["history"]
        self.assertGreater(
            abs(current["cycle_start"] - payload["rows"][0]["cycle_start"]), 60.0
        )
        self.assertEqual(current["tokens"], 1234)
        self.assertEqual(current["cost_usd"], 5.5)
        self.assertTrue(current["live_usage"])
        # 中文注释：上一周期已经结束但还没结算，不能拿当前窗口的数顶替。
        self.assertIsNone(previous["tokens"])
        self.assertIsNone(previous["cost_usd"])
        self.assertFalse(previous["live_usage"])

    def test_settled_cycle_is_not_overwritten(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = QuotaCycleStore(Path(temporary_directory))
            _observe(store, PERIOD_WEEK, resets_at=self._RESETS_AT, used_percent=40.0)
            cycle = store.recent(PERIOD_WEEK, 1)[0]
            store.settle(
                "codex",
                "account-1",
                PERIOD_WEEK,
                cycle.cycle_start,
                tokens=99,
                cost_usd=0.25,
                usage_ready=True,
            )

            payload = self._build(store)

        history = payload["history"]
        self.assertEqual(history[0]["tokens"], 99)
        self.assertEqual(history[0]["cost_usd"], 0.25)
        self.assertFalse(history[0]["live_usage"])

    def test_other_account_does_not_take_live_usage(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            store = QuotaCycleStore(Path(temporary_directory))
            _observe(store, PERIOD_WEEK, resets_at=self._RESETS_AT, used_percent=40.0)

            payload = self._build(store, account_key="account-2")

        history = payload["history"]
        self.assertIsNone(history[0]["tokens"])
        self.assertIsNone(history[0]["cost_usd"])
        self.assertFalse(history[0]["live_usage"])


if __name__ == "__main__":
    unittest.main()
