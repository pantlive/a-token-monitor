"""时区设置的落盘与生效：settings.json 的读写、恢复跟随系统与损坏回退。"""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from a_token_monitor import timezone_settings
from a_token_monitor.local_time import current_timezone_info, set_user_timezone
from a_token_monitor.retention import RetentionSettings
from a_token_monitor.timezone_settings import (
    TimezoneSettingsError,
    apply_saved_timezone,
    load_timezone,
    save_timezone,
)


class TimezoneSettingsPersistenceTests(unittest.TestCase):
    """时区设置的读写行为。"""

    def setUp(self) -> None:
        self.addCleanup(set_user_timezone, None)

    def test_save_and_load_round_trips(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)

            self.assertEqual(save_timezone(state_dir, "Asia/Tokyo"), "Asia/Tokyo")
            self.assertEqual(load_timezone(state_dir), "Asia/Tokyo")

    def test_save_preserves_other_keys_in_settings_json(self) -> None:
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
                        "banked_resets": {"accounts": []},
                    }
                ),
                encoding="utf-8",
            )

            save_timezone(state_dir, "Asia/Tokyo")

            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document["timezone"], "Asia/Tokyo")
            self.assertEqual(document["overrides"], {"usage_days": 30})
            self.assertEqual(document["schema_version"], 1)
            self.assertIn("subscription_prices", document)
            self.assertIn("banked_resets", document)

    def test_empty_value_restores_following_the_system(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            save_timezone(state_dir, "Asia/Tokyo")

            self.assertEqual(save_timezone(state_dir, ""), "")
            self.assertIsNone(load_timezone(state_dir))
            document = json.loads(
                (state_dir / "settings.json").read_text(encoding="utf-8")
            )
            self.assertNotIn("timezone", document)

    def test_saving_keeps_the_retention_config_readable(self) -> None:
        """settings.json 是共用的：写入时区不能把保留期配置弄坏。

        保留期的读取要求文件里有 ``schema_version``；缺了会直接抛错，
        daemon 启动时创建保留期控制器就会失败，整个监控起不来。
        """

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            path = state_dir / "settings.json"
            self.assertFalse(path.exists())

            save_timezone(state_dir, "Asia/Tokyo")
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document["schema_version"], RetentionSettings.SCHEMA_VERSION)
            # 中文注释：保留期的读取不能因此报错，否则 daemon 起不来。
            self.assertEqual(RetentionSettings.load(path).overrides, {})

            save_timezone(state_dir, "")
            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document["schema_version"], RetentionSettings.SCHEMA_VERSION)
            self.assertEqual(RetentionSettings.load(path).overrides, {})

    def test_saving_keeps_existing_retention_overrides(self) -> None:
        """已经有保留期覆盖时，写时区不能动 overrides。"""

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            path = state_dir / "settings.json"
            path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "overrides": {"usage_days": 30},
                    }
                ),
                encoding="utf-8",
            )

            save_timezone(state_dir, "Asia/Tokyo")

            document = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(document["overrides"], {"usage_days": 30})
            self.assertEqual(
                RetentionSettings.load(path).overrides,
                {"usage_days": 30.0},
            )

    def test_auto_value_is_treated_as_following_the_system(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            save_timezone(state_dir, "auto")

            self.assertIsNone(load_timezone(state_dir))

    def test_invalid_value_is_rejected_and_not_written(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            save_timezone(state_dir, "Asia/Tokyo")

            with self.assertRaises(TimezoneSettingsError):
                save_timezone(state_dir, "Not/AZone")
            self.assertEqual(load_timezone(state_dir), "Asia/Tokyo")

    def test_load_returns_none_without_a_state_directory(self) -> None:
        self.assertIsNone(load_timezone(None))

    def test_unwritable_state_dir_reports_an_error(self) -> None:
        """磁盘写不进去时要报错，不能静默丢掉设置。"""

        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            (state_dir / "settings.json").write_text("{}", encoding="utf-8")
            with mock.patch.object(
                timezone_settings,
                "_write_document",
                side_effect=OSError("磁盘满了"),
            ):
                with self.assertRaises(TimezoneSettingsError):
                    save_timezone(state_dir, "Asia/Tokyo")


class TimezoneSettingsApplyTests(unittest.TestCase):
    """把保存的设置应用到当前进程。"""

    def setUp(self) -> None:
        self.addCleanup(set_user_timezone, None)

    def test_apply_saved_timezone_switches_the_effective_zone(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            save_timezone(state_dir, "Asia/Tokyo")

            self.assertEqual(apply_saved_timezone(state_dir), "Asia/Tokyo")
            info = current_timezone_info()
            self.assertEqual(info["source"], "user")
            self.assertEqual(info["setting"], "Asia/Tokyo")

    def test_apply_saved_timezone_without_a_setting_uses_the_system(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            self.assertIsNone(apply_saved_timezone(Path(directory)))
            self.assertEqual(current_timezone_info()["source"], "system")

    def test_apply_saved_timezone_without_a_state_directory(self) -> None:
        self.assertIsNone(apply_saved_timezone(None))
        self.assertEqual(current_timezone_info()["source"], "system")

    def test_broken_settings_file_falls_back_to_the_system(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            (state_dir / "settings.json").write_text("{not json", encoding="utf-8")

            self.assertIsNone(apply_saved_timezone(state_dir))
            self.assertEqual(current_timezone_info()["source"], "system")

    def test_unparsable_timezone_falls_back_to_the_system(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            state_dir = Path(directory)
            (state_dir / "settings.json").write_text(
                json.dumps({"timezone": "Not/AZone"}), encoding="utf-8"
            )

            self.assertIsNone(apply_saved_timezone(state_dir))
            self.assertEqual(current_timezone_info()["source"], "system")


if __name__ == "__main__":
    unittest.main()
