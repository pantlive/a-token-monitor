"""重置卡（Banked Reset）存储与提醒计算的测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from a_token_monitor.banked_resets import (
    BankedResetError,
    add_reset,
    load_entries,
    remove_reset,
    snapshot,
    summarize,
)


class BankedResetsPersistenceTests(unittest.TestCase):
    """新增与删除重置卡的落盘行为。"""

    def test_add_and_load_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            record = add_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                expires_at="2026-12-10",
                note="周期重置",
            )
            self.assertTrue(record["id"])
            self.assertEqual(record["expires_at"], "2026-12-10")
            self.assertEqual(record["note"], "周期重置")

            entries = load_entries(state_dir)
            self.assertEqual(
                entries[("codex", "account-1")],
                [record],
            )

    def test_remove_deletes_the_row_when_the_list_becomes_empty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            record = add_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                expires_at="2026-12-10",
            )
            remove_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                reset_id=record["id"],
            )
            entries = load_entries(state_dir)
            self.assertNotIn(("codex", "account-1"), entries)

            path = state_dir / "settings.json"
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document.get("banked_resets", {}).get("accounts"), [])

    def test_remove_keeps_other_items_for_the_same_account(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            first = add_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                expires_at="2026-12-10",
            )
            second = add_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                expires_at="2026-12-20",
            )
            remove_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                reset_id=first["id"],
            )
            entries = load_entries(state_dir)
            self.assertEqual(entries[("codex", "account-1")], [second])

    def test_preserves_other_keys_already_in_settings_json(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            path = state_dir / "settings.json"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "overrides": {"usage_days": 30},
                        "subscription_prices": {
                            "accounts": [
                                {
                                    "product": "codex",
                                    "account_key": "account-1",
                                    "plan": "pro",
                                    "monthly_usd": 200.0,
                                }
                            ]
                        },
                    }
                ),
                encoding="utf-8",
            )
            add_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                expires_at="2026-12-10",
            )
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document["overrides"], {"usage_days": 30})
            self.assertEqual(
                document["subscription_prices"]["accounts"][0]["plan"], "pro"
            )
            self.assertIn("banked_resets", document)

    def test_missing_file_is_treated_as_empty(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            self.assertEqual(load_entries(state_dir), {})

    def test_minute_precision_round_trips(self) -> None:
        """带分钟的过期时间能保存，并原样读回。"""

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            record = add_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                expires_at="2026-12-10T09:15",
                note="分钟级",
            )
            self.assertEqual(record["expires_at"], "2026-12-10T09:15")
            entries = load_entries(state_dir)
            self.assertEqual(entries[("codex", "account-1")], [record])

    def test_space_separator_is_normalized_to_t(self) -> None:
        """用空格分隔的时间统一存成 T。"""

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            record = add_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                expires_at="2026-12-10 09:15",
            )
            self.assertEqual(record["expires_at"], "2026-12-10T09:15")
            entries = load_entries(state_dir)
            self.assertEqual(
                entries[("codex", "account-1")][0]["expires_at"],
                "2026-12-10T09:15",
            )

    def test_legacy_date_only_records_are_still_readable(self) -> None:
        """老数据只有日期，读出来还是日期，不会报错。"""

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            path = state_dir / "settings.json"
            path.write_text(
                json.dumps(
                    {
                        "banked_resets": {
                            "accounts": [
                                {
                                    "product": "codex",
                                    "account_key": "account-1",
                                    "items": [
                                        {
                                            "id": "old-1",
                                            "expires_at": "2026-12-10",
                                            "note": "老数据",
                                        }
                                    ],
                                }
                            ]
                        }
                    }
                ),
                encoding="utf-8",
            )
            entries = load_entries(state_dir)
            self.assertEqual(len(entries[("codex", "account-1")]), 1)
            self.assertEqual(
                entries[("codex", "account-1")][0]["expires_at"],
                "2026-12-10",
            )


class BankedResetsValidationTests(unittest.TestCase):
    """非法输入必须被拒绝。"""

    def test_invalid_date_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            with self.assertRaises(BankedResetError):
                add_reset(
                    state_dir,
                    product="codex",
                    account_key="account-1",
                    expires_at="2026-13-40",
                )
            with self.assertRaises(BankedResetError):
                add_reset(
                    state_dir,
                    product="codex",
                    account_key="account-1",
                    expires_at="not-a-date",
                )

    def test_invalid_minute_is_rejected(self) -> None:
        """分钟越界（25 点、75 分）一律拒绝。"""

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            for value in ("2026-12-10T25:00", "2026-12-10T09:75", "2026-12-10T09:60"):
                with self.subTest(value=value):
                    with self.assertRaises(BankedResetError):
                        add_reset(
                            state_dir,
                            product="codex",
                            account_key="account-1",
                            expires_at=value,
                        )

    def test_note_longer_than_80_chars_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            with self.assertRaises(BankedResetError):
                add_reset(
                    state_dir,
                    product="codex",
                    account_key="account-1",
                    expires_at="2026-12-10",
                    note="x" * 81,
                )

    def test_empty_product_or_account_key_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            with self.assertRaises(BankedResetError):
                add_reset(
                    state_dir,
                    product="",
                    account_key="account-1",
                    expires_at="2026-12-10",
                )
            with self.assertRaises(BankedResetError):
                add_reset(
                    state_dir,
                    product="codex",
                    account_key="",
                    expires_at="2026-12-10",
                )


class SummarizeTests(unittest.TestCase):
    """``summarize`` 的三种 level 和边界。"""

    def test_empty_items_is_ok_with_zero_count(self) -> None:
        result = summarize([], date(2026, 12, 4))
        self.assertEqual(result["count"], 0)
        self.assertIsNone(result["nearest_expires_at"])
        self.assertIsNone(result["days_left"])
        self.assertEqual(result["level"], "ok")

    def test_level_ok_when_outside_warn_window(self) -> None:
        items = [{"id": "a", "expires_at": "2026-12-20", "note": ""}]
        result = summarize(items, date(2026, 12, 4), warn_days=3)
        self.assertEqual(result["level"], "ok")
        self.assertEqual(result["days_left"], 16)
        self.assertEqual(result["count"], 1)

    def test_level_warn_within_window(self) -> None:
        items = [{"id": "a", "expires_at": "2026-12-06", "note": ""}]
        result = summarize(items, date(2026, 12, 4), warn_days=3)
        self.assertEqual(result["level"], "warn")
        self.assertEqual(result["days_left"], 2)

    def test_level_warn_at_exact_boundary(self) -> None:
        """刚好 warn_days 天也算 warn（边界含）。"""

        items = [{"id": "a", "expires_at": "2026-12-07", "note": ""}]
        result = summarize(items, date(2026, 12, 4), warn_days=3)
        self.assertEqual(result["days_left"], 3)
        self.assertEqual(result["level"], "warn")

    def test_level_ok_one_day_past_boundary(self) -> None:
        items = [{"id": "a", "expires_at": "2026-12-08", "note": ""}]
        result = summarize(items, date(2026, 12, 4), warn_days=3)
        self.assertEqual(result["days_left"], 4)
        self.assertEqual(result["level"], "ok")

    def test_level_expired_when_already_past(self) -> None:
        items = [{"id": "a", "expires_at": "2026-12-01", "note": ""}]
        result = summarize(items, date(2026, 12, 4), warn_days=3)
        self.assertEqual(result["level"], "expired")
        self.assertEqual(result["days_left"], -3)

    def test_uses_the_nearest_expiry_among_multiple_items(self) -> None:
        items = [
            {"id": "a", "expires_at": "2026-12-20", "note": ""},
            {"id": "b", "expires_at": "2026-12-05", "note": ""},
        ]
        result = summarize(items, date(2026, 12, 4), warn_days=3)
        self.assertEqual(result["count"], 2)
        self.assertEqual(result["nearest_expires_at"], "2026-12-05")
        self.assertEqual(result["level"], "warn")


class SummarizeMinuteTests(unittest.TestCase):
    """``summarize`` 传 now 时按时刻判断过期，而不是只看日期。"""

    def test_same_day_moment_before_now_is_expired(self) -> None:
        items = [{"id": "a", "expires_at": "2026-12-10T09:00", "note": ""}]
        result = summarize(
            items,
            date(2026, 12, 10),
            warn_days=3,
            now=datetime(2026, 12, 10, 10, 0),
        )
        self.assertEqual(result["level"], "expired")
        self.assertEqual(result["days_left"], 0)
        self.assertEqual(result["nearest_expires_at"], "2026-12-10T09:00")

    def test_same_day_moment_after_now_is_warn(self) -> None:
        items = [{"id": "a", "expires_at": "2026-12-10T11:00", "note": ""}]
        result = summarize(
            items,
            date(2026, 12, 10),
            warn_days=3,
            now=datetime(2026, 12, 10, 10, 0),
        )
        self.assertEqual(result["level"], "warn")
        self.assertEqual(result["days_left"], 0)

    def test_date_only_record_is_not_expired_before_end_of_day(self) -> None:
        """纯日期按当天 23:59 过期，23:00 时还没过期。"""

        items = [{"id": "a", "expires_at": "2026-12-10", "note": ""}]
        result = summarize(
            items,
            date(2026, 12, 10),
            warn_days=3,
            now=datetime(2026, 12, 10, 23, 0),
        )
        self.assertEqual(result["level"], "warn")
        self.assertEqual(result["nearest_expires_at"], "2026-12-10")

    def test_mixed_formats_pick_the_earliest_moment(self) -> None:
        """日期和带分钟的记录混在一起时，按真正的时刻挑最早的一张。"""

        items = [
            {"id": "a", "expires_at": "2026-12-20", "note": ""},
            {"id": "b", "expires_at": "2026-12-05T08:00", "note": ""},
        ]
        result = summarize(items, date(2026, 12, 4), warn_days=3)
        self.assertEqual(result["nearest_expires_at"], "2026-12-05T08:00")
        self.assertEqual(result["level"], "warn")

    def test_same_day_date_only_is_later_than_the_morning_moment(self) -> None:
        """同一天的纯日期（23:59）比当天的早晨时刻晚。"""

        items = [
            {"id": "a", "expires_at": "2026-12-05", "note": ""},
            {"id": "b", "expires_at": "2026-12-05T08:00", "note": ""},
        ]
        result = summarize(items, date(2026, 12, 4), warn_days=3)
        self.assertEqual(result["nearest_expires_at"], "2026-12-05T08:00")


class SnapshotTests(unittest.TestCase):
    """设置页用的汇总结构。"""

    def test_snapshot_lists_accounts_with_their_items(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            add_reset(
                state_dir,
                product="codex",
                account_key="account-1",
                expires_at="2026-12-10",
                note="备注",
            )
            payload = snapshot(
                state_dir,
                [
                    {
                        "product": "codex",
                        "account_key": "account-1",
                        "display_name": "我的账号",
                    }
                ],
                writable=True,
            )
            self.assertTrue(payload["available"])
            self.assertTrue(payload["writable"])
            self.assertEqual(len(payload["accounts"]), 1)
            row = payload["accounts"][0]
            self.assertEqual(row["display_name"], "我的账号")
            self.assertEqual(len(row["items"]), 1)

    def test_snapshot_without_state_dir_is_unavailable(self) -> None:
        payload = snapshot(None, [], writable=True)
        self.assertFalse(payload["available"])
        self.assertFalse(payload["writable"])


if __name__ == "__main__":
    unittest.main()
