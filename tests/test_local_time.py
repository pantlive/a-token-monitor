"""本地时区入口：注入时区与夏令时切换日的日界线。"""

from __future__ import annotations

import unittest
from datetime import date, datetime, timedelta, timezone

from a_token_monitor import local_time
from a_token_monitor.local_time import (
    current_timezone_info,
    local_date_end,
    local_date_start,
    local_day_key,
    local_day_start,
    local_naive_to_timestamp,
    parse_timezone,
    set_local_timezone,
    set_user_timezone,
    system_naive_to_timestamp,
    to_local,
)

try:
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
except ImportError:  # pragma: no cover - Python 3.10 以上都有 zoneinfo
    ZoneInfo = None  # type: ignore[assignment]


def _los_angeles():
    """美西时区；Windows 没装 tzdata 时拿不到 IANA 时区，用例跳过。"""

    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo("America/Los_Angeles")
    except ZoneInfoNotFoundError:
        return None


def _new_york():
    """美东时区；Windows 没装 tzdata 时拿不到 IANA 时区，用例跳过。"""

    if ZoneInfo is None:
        return None
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        return None


class LocalTimeTests(unittest.TestCase):
    def setUp(self) -> None:
        previous = local_time._override
        self.addCleanup(set_local_timezone, previous)
        self.addCleanup(set_user_timezone, None)

    def test_injected_timezone_drives_day_boundaries(self) -> None:
        set_local_timezone(timezone(timedelta(hours=8)))
        moment = datetime(2026, 8, 26, 17, 0, tzinfo=timezone.utc).timestamp()

        self.assertEqual(local_day_key(moment), "2026-08-27")
        self.assertEqual(
            local_day_start(moment),
            datetime(2026, 8, 26, 16, 0, tzinfo=timezone.utc).timestamp(),
        )
        self.assertEqual(to_local(moment).utcoffset(), timedelta(hours=8))

        set_local_timezone(timezone(timedelta(hours=-7)))
        self.assertEqual(local_day_key(moment), "2026-08-26")

    def test_naive_wall_clock_is_read_in_local_timezone(self) -> None:
        set_local_timezone(timezone(timedelta(hours=8)))

        self.assertEqual(
            local_naive_to_timestamp(datetime(2026, 8, 27, 1, 0)),
            datetime(2026, 8, 26, 17, 0, tzinfo=timezone.utc).timestamp(),
        )

    def test_dst_day_boundaries_follow_the_zone_not_the_current_offset(self) -> None:
        zone = _los_angeles()
        if zone is None:
            self.skipTest("系统缺少 IANA 时区数据")
        set_local_timezone(zone)
        # 中文注释：2026-03-08 美西进入夏令时，当天只有 23 小时；若沿用当前时刻的
        # UTC 偏移去 replace(hour=0)，零点会偏一小时。
        spring = date(2026, 3, 8)
        self.assertEqual(local_date_end(spring) + 1e-6 - local_date_start(spring), 23 * 3600)
        evening = datetime(2026, 3, 8, 20, 0, tzinfo=zone).timestamp()
        self.assertEqual(
            local_day_start(evening),
            datetime(2026, 3, 8, 8, 0, tzinfo=timezone.utc).timestamp(),
        )
        self.assertEqual(
            local_day_start(evening, days_ago=1),
            datetime(2026, 3, 7, 8, 0, tzinfo=timezone.utc).timestamp(),
        )

    def test_none_restores_system_timezone(self) -> None:
        set_local_timezone(None)
        moment = 1_788_000_000.0

        self.assertEqual(to_local(moment), datetime.fromtimestamp(moment).astimezone())


class UserTimezoneTests(unittest.TestCase):
    """手动设置的时区：优先级、日志时间不受影响、写法解析。"""

    def setUp(self) -> None:
        previous = local_time._override
        self.addCleanup(set_local_timezone, previous)
        self.addCleanup(set_user_timezone, None)

    def test_user_timezone_wins_over_the_injected_one(self) -> None:
        set_local_timezone(timezone(timedelta(hours=8)))
        set_user_timezone(timezone(timedelta(hours=9)), "UTC+9")
        moment = datetime(2026, 8, 26, 17, 0, tzinfo=timezone.utc).timestamp()

        self.assertEqual(to_local(moment).utcoffset(), timedelta(hours=9))
        self.assertEqual(local_day_key(moment), "2026-08-27")

    def test_user_timezone_none_falls_back_to_the_injected_one(self) -> None:
        set_local_timezone(timezone(timedelta(hours=8)))
        set_user_timezone(None)
        moment = datetime(2026, 8, 26, 17, 0, tzinfo=timezone.utc).timestamp()

        self.assertEqual(to_local(moment).utcoffset(), timedelta(hours=8))

    def test_log_wall_clock_keeps_using_the_system_timezone(self) -> None:
        """日志里的墙上时间按机器时区解析，不受手动时区影响。"""

        set_local_timezone(timezone(timedelta(hours=8)))
        set_user_timezone(timezone(timedelta(hours=9)), "UTC+9")
        naive = datetime(2026, 8, 27, 1, 0)

        expected = datetime(2026, 8, 26, 17, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(system_naive_to_timestamp(naive), expected)
        # 中文注释：按用户时区解析会整整差一小时，正是出差时最容易被算错的地方。
        self.assertNotEqual(local_naive_to_timestamp(naive), expected)

    def test_user_timezone_and_its_name_are_updated_together(self) -> None:
        """时区和它的原始写法要一起换，读线程不能看到半更新状态。"""

        set_user_timezone(timezone(timedelta(hours=9)), "UTC+9")
        info = current_timezone_info()
        self.assertEqual(info["setting"], "UTC+9")
        self.assertEqual(info["source"], "user")

        set_user_timezone(timezone(timedelta(hours=8)), "UTC+8")
        info = current_timezone_info()
        self.assertEqual(info["setting"], "UTC+8")
        self.assertEqual(info["offset_minutes"], 8 * 60)

        # 中文注释：清空时区时名字也要一起清掉，不能留下上一次的写法。
        set_user_timezone(None)
        info = current_timezone_info()
        self.assertIsNone(info["setting"])
        self.assertEqual(info["source"], "system")

    def test_parse_timezone_accepts_iana_names_and_fixed_offsets(self) -> None:
        tokyo = parse_timezone("Asia/Tokyo")
        if tokyo is None:
            self.skipTest("系统缺少 IANA 时区数据")
        self.assertEqual(tokyo.utcoffset(datetime(2026, 1, 1)), timedelta(hours=9))

        plus_nine = parse_timezone("UTC+9")
        assert plus_nine is not None
        self.assertEqual(
            plus_nine.utcoffset(datetime(2026, 1, 1)), timedelta(hours=9)
        )

        minus_half = parse_timezone("UTC-05:30")
        assert minus_half is not None
        self.assertEqual(
            minus_half.utcoffset(datetime(2026, 1, 1)),
            -timedelta(hours=5, minutes=30),
        )

        colon = parse_timezone("+09:00")
        assert colon is not None
        self.assertEqual(
            colon.utcoffset(datetime(2026, 1, 1)), timedelta(hours=9)
        )

    def test_parse_timezone_treats_blank_and_auto_as_the_system(self) -> None:
        self.assertIsNone(parse_timezone(""))
        self.assertIsNone(parse_timezone("   "))
        self.assertIsNone(parse_timezone(None))
        self.assertIsNone(parse_timezone("auto"))
        self.assertIsNone(parse_timezone("AUTO"))

    def test_parse_timezone_rejects_unknown_writing(self) -> None:
        with self.assertRaises(local_time.TimezoneError):
            parse_timezone("Not/AZone")
        with self.assertRaises(local_time.TimezoneError):
            parse_timezone("UTC+99")
        with self.assertRaises(local_time.TimezoneError):
            parse_timezone("UTC+9:99")

    def test_user_timezone_drives_the_day_boundary(self) -> None:
        """用户时区决定「今天」是哪一天。"""

        tokyo = parse_timezone("Asia/Tokyo")
        if tokyo is None:
            self.skipTest("系统缺少 IANA 时区数据")
        set_user_timezone(tokyo, "Asia/Tokyo")
        # 2026-08-26 17:00 UTC 在东京是 8 月 27 日 02:00。
        moment = datetime(2026, 8, 26, 17, 0, tzinfo=timezone.utc).timestamp()

        self.assertEqual(local_day_key(moment), "2026-08-27")
        self.assertEqual(
            local_day_start(moment),
            datetime(2026, 8, 26, 15, 0, tzinfo=timezone.utc).timestamp(),
        )

    def test_dst_day_boundary_follows_the_user_zone(self) -> None:
        """夏令时切换日按用户时区的规则算日界线。"""

        zone = _new_york()
        if zone is None:
            self.skipTest("系统缺少 IANA 时区数据")
        set_user_timezone(zone, "America/New_York")
        spring = date(2026, 3, 8)
        self.assertEqual(local_date_end(spring) + 1e-6 - local_date_start(spring), 23 * 3600)

    def test_timezone_info_reports_the_effective_zone(self) -> None:
        tokyo = parse_timezone("Asia/Tokyo")
        if tokyo is None:
            self.skipTest("系统缺少 IANA 时区数据")
        set_user_timezone(tokyo, "Asia/Tokyo")
        info = current_timezone_info()

        self.assertEqual(info["setting"], "Asia/Tokyo")
        self.assertEqual(info["name"], "Asia/Tokyo")
        self.assertEqual(info["source"], "user")
        self.assertEqual(info["intl_zone"], "Asia/Tokyo")
        self.assertEqual(info["offset_minutes"], 9 * 60)

    def test_timezone_info_uses_etc_gmt_for_whole_hour_offsets(self) -> None:
        set_user_timezone(timezone(timedelta(hours=9)), "UTC+9")
        info = current_timezone_info()

        self.assertEqual(info["intl_zone"], "Etc/GMT-9")
        self.assertEqual(info["offset_minutes"], 9 * 60)

    def test_timezone_info_has_no_intl_zone_for_half_hour_offsets(self) -> None:
        set_user_timezone(timezone(timedelta(hours=5, minutes=30)), "UTC+5:30")
        info = current_timezone_info()

        self.assertIsNone(info["intl_zone"])
        self.assertEqual(info["offset_minutes"], 5 * 60 + 30)


if __name__ == "__main__":
    unittest.main()
