"""本地时区的唯一入口：时间戳与本地日历之间的换算都经过这里。

默认跟随系统时区（与 ``datetime.astimezone()`` 一致）。有两层覆盖：

* ``set_local_timezone``：进程级注入，测试用它固定时区；
  ``time.tzset`` 只在 POSIX 上可用，Windows 上改不了进程时区，注入是让
  「今天」「按天汇总」等结果在任何开发机上都可复现的唯一可靠方式。
* ``set_user_timezone``：用户在设置页手动选择的时区（出差等场景），
  优先级高于注入层，用于展示和日历切分。

日志里不带时区的墙上时间（aider / codex / events）始终按**系统时区**解析：
那是 CLI 按机器本地时间写下的，用手动时区去解析会算偏，因此这些调用点走
``system_naive_to_timestamp``，不受用户时区影响。

本地零点一律从日期重新换算成时间戳，而不是对当前时刻 ``replace(hour=0)``：
后者沿用当前的 UTC 偏移，夏令时切换当天会把日界线算偏一小时。
"""

from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


_override: tzinfo | None = None
# 中文注释：用户时区和它的原始写法放在同一个元组里，一次赋值就是原子的：
# 读线程不会看到「时区已经换了、名字还是旧的」这种半更新状态。
_user_setting: tuple[tzinfo | None, str | None] = (None, None)


def set_local_timezone(zone: tzinfo | None) -> None:
    """固定本地时区；传 ``None`` 恢复跟随系统时区。

    这是测试注入层，优先级低于用户手动设置的时区。
    """

    global _override
    _override = zone


def set_user_timezone(zone: tzinfo | None, name: str | None = None) -> None:
    """设置用户手动选择的时区；传 ``None`` 恢复跟随系统时区。

    ``name`` 是设置页里保存的原始写法（IANA 名字或固定偏移），用于回显；
    解析失败由 :func:`parse_timezone` 负责，这里只接收已解析好的对象。
    """

    global _user_setting
    _user_setting = (zone, name if zone is not None else None)


def _effective_zone() -> tzinfo | None:
    """当前用于展示和日历切分的时区：用户时区 > 注入时区 > 系统时区。"""

    zone = _user_setting[0]
    if zone is not None:
        return zone
    return _override


def to_local(timestamp: float) -> datetime:
    """把 Unix 时间戳转换为带时区的本地时间。"""

    zone = _effective_zone()
    if zone is None:
        return datetime.fromtimestamp(float(timestamp)).astimezone()
    return datetime.fromtimestamp(float(timestamp), tz=zone)


def local_naive_to_timestamp(naive: datetime) -> float:
    """把不带时区、按当前生效时区书写的时刻转换为时间戳。

    日志里的墙上时间请改用 :func:`system_naive_to_timestamp`：那是各 CLI 按
    机器本地时间写下的，不该被用户手动设置的时区带偏。
    """

    zone = _effective_zone()
    if zone is None:
        return naive.astimezone().timestamp()
    return naive.replace(tzinfo=zone).timestamp()


def system_naive_to_timestamp(naive: datetime) -> float:
    """把日志里的墙上时间按**系统时区**解析成时间戳。

    日志时间由各 CLI 按机器本地时间写下，用户手动设置的时区不应该影响它
    的解析结果（否则出差设置一次时区，历史用量就会整体偏移）。
    """

    if _override is None:
        return naive.astimezone().timestamp()
    return naive.replace(tzinfo=_override).timestamp()


def local_date_start(day: date) -> float:
    """本地某一天 0 点的时间戳。"""

    return local_naive_to_timestamp(datetime.combine(day, time.min))


def local_date_end(day: date) -> float:
    """本地某一天最后一刻的时间戳（次日 0 点前 1 微秒）。"""

    return local_date_start(day + timedelta(days=1)) - 1e-6


def local_day_start(timestamp: float, days_ago: int = 0) -> float:
    """``timestamp`` 所在本地日（再往前 ``days_ago`` 天）的 0 点时间戳。"""

    return local_date_start(to_local(timestamp).date() - timedelta(days=days_ago))


def local_day_key(timestamp: float) -> str:
    """把时间戳格式化为本地自然日 ``YYYY-MM-DD``。"""

    return to_local(timestamp).strftime("%Y-%m-%d")


# 中文注释：固定偏移写法。优先匹配 ``UTC+9`` / ``UTC-05:30``，再匹配 ``+09:00``。
_FIXED_OFFSET_RE = re.compile(
    r"^(?:UTC)?(?P<sign>[+-])(?P<hours>\d{1,2})(?::?(?P<minutes>\d{2}))?$",
    re.IGNORECASE,
)


class TimezoneError(ValueError):
    """时区写法无法识别。"""


def _parse_fixed_offset(text: str) -> tzinfo | None:
    """把 ``UTC+9`` / ``-05:30`` 这类固定偏移解析成时区；不匹配返回 ``None``。"""

    match = _FIXED_OFFSET_RE.match(text.strip())
    if match is None:
        return None
    hours = int(match.group("hours"))
    minutes = int(match.group("minutes") or 0)
    if hours > 23 or minutes > 59:
        raise TimezoneError(f"时区偏移超出范围: {text}")
    delta = timedelta(hours=hours, minutes=minutes)
    if match.group("sign") == "-":
        delta = -delta
    return timezone(delta)


def parse_timezone(text: str | None) -> tzinfo | None:
    """解析时区写法。

    * 空字符串或 ``auto`` 表示跟随系统时区，返回 ``None``；
    * IANA 名字（``Asia/Tokyo``）用 :mod:`zoneinfo` 解析；
    * 固定偏移（``UTC+9``、``UTC-05:30``、``+09:00``）用固定偏移时区。

    其它写法抛 :class:`TimezoneError`。
    """

    raw = (text or "").strip()
    if not raw or raw.lower() == "auto":
        return None
    fixed = _parse_fixed_offset(raw)
    if fixed is not None:
        return fixed
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError, OSError) as error:
        raise TimezoneError(f"无法识别的时区: {raw}") from error


def _intl_zone_for(zone: tzinfo | None) -> str | None:
    """给浏览器用的 IANA 时区名；固定偏移能整小时换算时给出 Etc/GMT 名字。"""

    if zone is None:
        return None
    name = getattr(zone, "key", None)
    if isinstance(name, str) and name:
        return name
    # 中文注释：ZoneInfo.utcoffset(None) 恒为 None，只能问「此刻在这个时区里
    # 是几点」，由它给出含夏令时的当前偏移。
    offset = datetime.now(zone).utcoffset()
    if offset is None:
        return None
    minutes = int(offset.total_seconds() // 60)
    if minutes % 60 != 0:
        return None
    hours = minutes // 60
    # 中文注释：Etc/GMT 的符号与 UTC 偏移相反（Etc/GMT+8 是 UTC-8）。
    return f"Etc/GMT{-hours}" if hours else "Etc/GMT"


def current_timezone_info() -> dict[str, object]:
    """返回当前生效的时区信息，供接口和界面展示。

    字段：

    * ``setting``：用户保存的原始写法（没有设置时是 ``None``）；
    * ``name``：当前生效的时区名（IANA 名字或固定偏移写法）；
    * ``offset_minutes``：当前 UTC 偏移分钟数；
    * ``source``：``user``（用户设置）或 ``system``（跟随系统）；
    * ``intl_zone``：给浏览器 ``Intl.DateTimeFormat`` 用的时区名，
      没有对应 IANA 名字时是 ``None``（前端退回浏览器时区）。
    """

    user_zone, user_name = _user_setting
    zone = _effective_zone()
    offset = datetime.now(zone).utcoffset() if zone is not None else None
    if offset is None:
        offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    source = "user" if user_zone is not None else "system"
    if user_zone is not None and user_name:
        name = user_name
    elif zone is not None:
        name = str(getattr(zone, "key", None) or zone)
    else:
        name = str(datetime.now().astimezone().tzinfo)
    return {
        "setting": user_name,
        "name": name,
        "offset_minutes": int(offset.total_seconds() // 60),
        "source": source,
        "intl_zone": _intl_zone_for(zone),
    }
