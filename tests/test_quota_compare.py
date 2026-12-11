"""额度对比的产品接入、订阅月费与历史窗口测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch
from urllib.request import Request, urlopen

from _provider_patch import patch_provider
from a_token_monitor.dashboard import DashboardConfig, DashboardServer
from a_token_monitor.providers import home_keys
from a_token_monitor.quota import QuotaSnapshot, QuotaWindow
from a_token_monitor.quota_compare import (
    NOTE_NO_WINDOW,
    NOTE_UNKNOWN_PLAN,
    build_quota_compare,
)
from a_token_monitor.quota_cycles import (
    COMPARE_PRODUCTS as CYCLE_PRODUCTS,
    PERIOD_FIVE_HOURS,
    PERIOD_WEEK,
    QuotaCycleStore,
    QuotaSampler,
)
from a_token_monitor.subscription_pricing import COMPARE_PRODUCTS as PRICED_PRODUCTS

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


def _provider_snapshot(product: str, *, weekly: bool) -> QuotaSnapshot:
    """构造带 5 小时窗口及可选周窗口的快照。"""

    windows = [QuotaWindow(product, "5-hour", 18.0, 300.0, _NOW + 60.0)]
    if weekly:
        windows.append(QuotaWindow(product, "Weekly", 40.0, 10080.0, _NOW + _WEEK / 2))
    return QuotaSnapshot(
        observed_at=_NOW,
        windows=tuple(windows),
        plan_type="GOAT" if product == "command-code" else None,
    )


def _compare_rows(base: str, period: str) -> dict[str, dict[str, Any]]:
    """调用 HTTP 端点并按产品索引当前窗口。"""

    with urlopen(f"{base}/api/quota-compare?period={period}", timeout=5) as response:
        return {row["product"]: row for row in json.load(response)["rows"]}


class QuotaCompareProductTests(unittest.TestCase):
    """验证新增产品在采样、额度对比和月费设置里使用同一套标识。"""

    def test_cycle_and_subscription_products_match(self) -> None:
        self.assertEqual(CYCLE_PRODUCTS, PRICED_PRODUCTS)

    def test_sampler_records_new_products_and_samples_before_reset(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            store = QuotaCycleStore(root)
            kimi_home = root / "kimi"
            commandcode_home = root / "commandcode"
            kimi = Mock(return_value=_provider_snapshot("kimi", weekly=False))
            commandcode = Mock(return_value=_provider_snapshot("command-code", weekly=True))
            sampler = QuotaSampler(
                root,
                lambda: {"kimi": (kimi_home,), "commandcode": (commandcode_home,)},
                cycle_store=store,
                read_kimi=kimi,
                read_commandcode=commandcode,
            )
            sampler.run_once(_NOW)

            # 中文注释：用配置键找目录，周期历史必须写入用量索引使用的产品 ID。
            kimi.assert_called_once_with(kimi_home, now=_NOW)
            commandcode.assert_called_once_with(commandcode_home, now=_NOW)
            history = build_quota_compare(
                "5h", accounts=[], cycle_store=store, now=_NOW
            )["history"]
            self.assertEqual(
                {(row["product"], row["account_key"]) for row in history},
                {("kimi", "profile:kimi"), ("command-code", "profile:command-code")},
            )
            self.assertEqual(
                [
                    (cycle.product, cycle.account_key)
                    for cycle in store.recent(PERIOD_WEEK, 1)
                ],
                [("command-code", "profile:command-code")],
            )

            # 中文注释：距离重置只剩一分钟，同一周期的额外采样只触发一次。
            sampler._sample_pre_reset(_NOW + 1)
            sampler._sample_pre_reset(_NOW + 2)
            for reader, home in ((kimi, kimi_home), (commandcode, commandcode_home)):
                self.assertEqual(reader.call_count, 2)
                reader.assert_called_with(home, now=_NOW + 1)

    def test_dashboard_compares_windows_and_saves_monthly_fees_without_plans(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            homes: dict[str, tuple[Path, ...]] = dict.fromkeys(home_keys(), ())
            for key in ("kimi", "commandcode"):
                home = root / key
                home.mkdir()
                homes[key] = (home,)
            server = DashboardServer(
                config=DashboardConfig(port=0, update_check=False),
                homes=homes,
                state_dir=root / "state",
            )
            server.start()
            host, port = server.address
            base = f"http://{host}:{port}"
            try:
                with (
                    patch_provider(
                        "kimi", "read_quota",
                        return_value=_provider_snapshot("kimi", weekly=False),
                    ),
                    patch_provider(
                        "commandcode", "read_quota",
                        return_value=_provider_snapshot("command-code", weekly=True),
                    ),
                    patch(
                        "a_token_monitor.quota_compare.sum_account_usage",
                        return_value=(True, 1234, 12.0),
                    ),
                ):
                    five_hour = _compare_rows(base, "5h")
                    weekly = _compare_rows(base, "week")

                    self.assertEqual(set(five_hour), {"kimi", "command-code"})
                    self.assertEqual(set(weekly), set(five_hour))
                    self.assertEqual(five_hour["kimi"]["used_percent"], 18.0)
                    self.assertEqual(five_hour["command-code"]["used_percent"], 18.0)
                    self.assertEqual(weekly["command-code"]["used_percent"], 40.0)
                    self.assertEqual(weekly["command-code"]["plan_label"], "GOAT")
                    self.assertIn(NOTE_UNKNOWN_PLAN, weekly["command-code"]["notes"])
                    self.assertTrue(weekly["kimi"]["no_window"])
                    self.assertFalse(weekly["kimi"]["missing_snapshot"])
                    self.assertIn(NOTE_NO_WINDOW, weekly["kimi"]["notes"])

                    # 中文注释：模拟设置页选中默认空套餐后只提交月费。
                    for product, row in weekly.items():
                        request = Request(
                            f"{base}/api/subscription-prices",
                            data=json.dumps(
                                {
                                    "product": product,
                                    "account_key": row["account_key"],
                                    "plan": None,
                                    "monthly_usd": 26.0,
                                }
                            ).encode("utf-8"),
                            headers={"Content-Type": "application/json"},
                            method="POST",
                        )
                        with urlopen(request, timeout=5) as response:
                            settings = json.load(response)
                        self.assertEqual(settings["plans"][product], [])
                        saved = next(
                            item for item in settings["accounts"]
                            if item["product"] == product
                        )
                        self.assertIsNone(saved["override_plan"])
                        self.assertEqual(saved["monthly_usd"], 26.0)
                        self.assertFalse(saved["unknown_plan"])

                    priced = _compare_rows(base, "week")
                    self.assertIsNone(priced["kimi"]["payback_multiple"])
                    self.assertEqual(priced["command-code"]["payback_multiple"], 2.0)
            finally:
                server.close()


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
