"""Codex 账户额度快照和阻塞窗口判定。

额度数据来自 Codex App Server 的 ``account/rateLimits/read`` 响应。
本模块只做纯数据解析和判定，不发起网络请求，也不启动模型任务。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Mapping

from .local_time import local_day_key, local_day_start


def _number(value: Any) -> float | None:
    """把服务端数字字段转换为浮点数。"""

    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _timestamp(value: Any) -> float | None:
    """解析服务端返回的 Unix 秒或兼容的 ISO 时间。"""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        timestamp = float(value)
        return timestamp / 1000 if timestamp > 10_000_000_000 else timestamp
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            timestamp = float(stripped)
            return timestamp / 1000 if timestamp > 10_000_000_000 else timestamp
        except ValueError:
            try:
                parsed = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
    return None


def _mapping(value: Any) -> Mapping[str, Any]:
    """只接受 JSON 对象，避免解析时把异常值当成窗口。"""

    return value if isinstance(value, Mapping) else {}


@dataclass(frozen=True)
class QuotaWindow:
    """一个账户额度窗口，例如 primary 或 secondary。"""

    limit_id: str
    name: str
    used_percent: float | None
    window_minutes: float | None
    resets_at: float | None
    reached_type: str | None = None

    @property
    def is_exhausted(self) -> bool:
        """判断窗口是否已经被服务端标记为不可用。"""

        if self.reached_type not in {None, "", "none", "null", "false"}:
            return True
        return self.used_percent is not None and self.used_percent >= 100.0


# 中文注释：重置时间的正常抖动远小于一个真实周期。60 秒同时用于
# 「窗口是否今天才开始」和「这是不是一次已经发生的重置」。
_QUOTA_DAY_RESET_TOLERANCE_SECONDS = 60.0


@dataclass(frozen=True)
class QuotaDayBaseline:
    """某个额度窗口在本地自然日内的今日消耗状态。

    ``used_percent`` 是当前这段窗口的起点，不是最新已用值。
    ``high_water_percent`` 是这段窗口里见过的最高已用值；旧数据缺这一列时
    视为起点，避免升级后凭空画出一段今日消耗。
    ``carried_percent`` 是今天在更早的窗口里已经用掉、重置后仍要计入的部分。
    """

    day_key: str
    used_percent: float
    resets_at: float | None
    observed_at: float
    high_water_percent: float | None = None
    carried_percent: float = 0.0

    def __post_init__(self) -> None:
        high_water = (
            float(self.used_percent)
            if self.high_water_percent is None
            else float(self.high_water_percent)
        )
        object.__setattr__(self, "high_water_percent", high_water)
        object.__setattr__(self, "carried_percent", float(self.carried_percent))


def _window_started_on_local_day(window: QuotaWindow, observed_at: float) -> bool:
    """窗口起点不早于本地零点（容差 60 秒）时，今天之前不可能有消耗。"""

    resets_at = window.resets_at
    window_minutes = window.window_minutes
    if resets_at is None or window_minutes is None:
        return False
    window_start = resets_at - float(window_minutes) * 60.0
    return (
        window_start
        >= local_day_start(observed_at) - _QUOTA_DAY_RESET_TOLERANCE_SECONDS
    )


def _is_real_quota_reset(
    previous_resets_at: float | None,
    resets_at: float | None,
    observed_at: float,
) -> bool:
    """重置时间前移超过 60 秒，且旧的重置时间已经到期，才算真实重置。

    还没到期就大幅改期，或只抖动几十秒，都不是新窗口，不能把今日消耗清掉。
    """

    if previous_resets_at is None or resets_at is None:
        return False
    moved_forward = (
        resets_at - previous_resets_at > _QUOTA_DAY_RESET_TOLERANCE_SECONDS
    )
    previous_was_due = (
        previous_resets_at <= observed_at + _QUOTA_DAY_RESET_TOLERANCE_SECONDS
    )
    return moved_forward and previous_was_due


def advance_quota_day_baseline(
    window: QuotaWindow,
    observed_at: float,
    previous: QuotaDayBaseline | None,
) -> QuotaDayBaseline | None:
    """根据一次新观察推进本地日的今日消耗状态。

    - 已用比例缺失：返回 ``None``，调用方保留旧状态；
    - 没有旧记录或已经跨日：窗口今天才开始时起点记 0，否则以当前值为起点，
      最高水位记当前值，已结转消耗记 0；
    - 同一天发生真实重置：把本窗口已经用掉的部分累加到已结转消耗，起点记 0，
      最高水位记当前值；
    - 同一天已用下降：起点和最高水位都保持不动；
    - 同一天已用上升：只抬高最高水位；
    - 重置时间只是抖动或尚未到期的改期：只更新 ``resets_at``。

    本地日只经 :mod:`a_token_monitor.local_time` 判定，确保跨时区、跨夏令时一致。
    内容没有变化时仍会刷新 ``observed_at``，方便调用方挡住更早的快照。
    """

    used_percent = window.used_percent
    if used_percent is None:
        return None

    day_key = local_day_key(observed_at)
    if previous is None or previous.day_key != day_key:
        start = (
            0.0
            if _window_started_on_local_day(window, observed_at)
            else used_percent
        )
        return QuotaDayBaseline(
            day_key=day_key,
            used_percent=start,
            resets_at=window.resets_at,
            observed_at=observed_at,
            high_water_percent=used_percent,
            carried_percent=0.0,
        )

    if _is_real_quota_reset(previous.resets_at, window.resets_at, observed_at):
        carried = previous.carried_percent + max(
            0.0,
            previous.high_water_percent - previous.used_percent,
        )
        return QuotaDayBaseline(
            day_key=day_key,
            used_percent=0.0,
            resets_at=window.resets_at,
            observed_at=observed_at,
            high_water_percent=used_percent,
            carried_percent=carried,
        )

    high_water = previous.high_water_percent
    if used_percent > high_water:
        high_water = used_percent
    # 中文注释：这次没带重置时间时保留旧锚点，否则下一次真实重置无法识别。
    resets_at = window.resets_at if window.resets_at is not None else previous.resets_at
    if (
        high_water == previous.high_water_percent
        and resets_at == previous.resets_at
        and previous.observed_at == observed_at
    ):
        return previous
    return QuotaDayBaseline(
        day_key=day_key,
        used_percent=previous.used_percent,
        resets_at=resets_at,
        observed_at=observed_at,
        high_water_percent=high_water,
        carried_percent=previous.carried_percent,
    )


def quota_day_baseline_changed(
    previous: QuotaDayBaseline,
    updated: QuotaDayBaseline,
) -> bool:
    """今日进度或重置锚点变了才需要写库；只刷新观察时间不算变化。"""

    return (
        previous.day_key != updated.day_key
        or previous.used_percent != updated.used_percent
        or previous.resets_at != updated.resets_at
        or previous.high_water_percent != updated.high_water_percent
        or previous.carried_percent != updated.carried_percent
    )


def quota_day_today_percent(baseline: QuotaDayBaseline) -> float:
    """返回已经计入今天的消耗，上限 100。

    回落不会减少这个值：它看的是最高水位，而不是此刻的已用比例。
    """

    consumed = baseline.carried_percent + max(
        0.0,
        baseline.high_water_percent - baseline.used_percent,
    )
    return min(100.0, max(0.0, consumed))


# 中文注释：额度周期统一口径。上游的名字五花八门（primary / secondary / weekly /
# limit_month_total / 5-hour / monthly），面板要用同一套行渲染不同订阅，所以统一按
# 「窗口时长优先、名字兜底」归类成有限几种周期。
QUOTA_PERIOD_ORDER = ("five_hours", "day", "week", "month", "other")
QUOTA_PERIOD_LABELS = {
    "five_hours": "5 小时",
    "day": "日",
    "week": "周",
    "month": "月",
    "other": "其它",
}
# 主要周期的规范顺序（5 小时 → 周 → 月）。面板不再按它固定占位：只展示上游实际返回了窗口的周期。
QUOTA_DISPLAY_PERIODS = ("five_hours", "week", "month")
_QUOTA_PERIOD_BY_MINUTES = (
    (6 * 60.0, "five_hours"),
    (36 * 60.0, "day"),
    (10 * 1440.0, "week"),
)
_QUOTA_PERIOD_NAME_HINTS = (
    ("5-hour", "five_hours"),
    ("5_hour", "five_hours"),
    ("5h", "five_hours"),
    ("hour", "five_hours"),
    ("daily", "day"),
    ("day", "day"),
    ("week", "week"),
    ("month", "month"),
)


def quota_period(window: QuotaWindow) -> str:
    """把一个额度窗口归到统一周期（``QUOTA_PERIOD_ORDER`` 之一）。

    时长可读时按分钟归类（≤6 小时算 5 小时窗口、≤36 小时算日、≤10 天算周、
    更长算月）；上游没给时长时退回窗口名字里的关键词（``monthly``、
    ``limit_month_total``、``Weekly``、``5-hour`` 等），都判不出来才落到 ``other``。
    """

    minutes = window.window_minutes
    if isinstance(minutes, (int, float)) and minutes > 0:
        for limit, period in _QUOTA_PERIOD_BY_MINUTES:
            if minutes <= limit:
                return period
        return "month"
    name = f"{window.name} {window.limit_id}".lower()
    for hint, period in _QUOTA_PERIOD_NAME_HINTS:
        if hint in name:
            return period
    return "other"


def quota_period_label(period: str) -> str:
    """返回周期的中文展示名。"""

    return QUOTA_PERIOD_LABELS.get(period, QUOTA_PERIOD_LABELS["other"])


_QUOTA_PERIOD_DURATION_TEXT = {
    "five_hours": "5 小时",
    "day": "1 天",
    "week": "7 天",
    "month": "1 个月",
    "other": "周期未知",
}


def quota_window_duration(window: QuotaWindow) -> str:
    """返回窗口时长的人话描述；上游没给时长时按周期给个默认说法。"""

    minutes = window.window_minutes
    if isinstance(minutes, (int, float)) and minutes > 0:
        if minutes < 60:
            return f"{minutes:g} 分钟"
        if minutes < 1440:
            return f"{minutes / 60:g} 小时"
        if minutes < 10 * 1440:
            return f"{minutes / 1440:g} 天"
        return f"{minutes / 43200:g} 个月"
    return _QUOTA_PERIOD_DURATION_TEXT.get(
        quota_period(window),
        _QUOTA_PERIOD_DURATION_TEXT["other"],
    )


@dataclass(frozen=True)
class QuotaProjection:
    """按本周期平均消耗速度预测额度窗口是否会在重置前用完。"""

    status: str
    projected_exhausted_at: float | None = None
    remaining_seconds: float | None = None


# 中文注释：窗口刚开始时已用百分比多半是噪声，至少观察 10 分钟再做线性预测。
_QUOTA_PROJECTION_MIN_ELAPSED_SECONDS = 600.0


def project_quota_exhaustion(
    window: QuotaWindow,
    observed_at: float,
) -> QuotaProjection:
    """预测窗口按当前速度能否撑到重置。

    只使用快照自带的 ``observed_at``，不读取系统时钟：窗口起点是
    ``resets_at - window_minutes``，用「已用百分比 / 已经过的秒数」得到本周期平均
    速率，再用剩余百分比推算耗尽时刻。``remaining_seconds`` 是预计还能使用多久。

    数据不足时返回 ``unknown``，宁可不在面板上展示预测，也不拿猜测误导用户。
    """

    used_percent = window.used_percent
    if window.is_exhausted or (
        used_percent is not None and used_percent >= 100.0
    ):
        return QuotaProjection(
            status="exhausted",
            projected_exhausted_at=observed_at,
            remaining_seconds=0.0,
        )

    resets_at = window.resets_at
    window_minutes = window.window_minutes
    if (
        used_percent is None
        or used_percent <= 0.0
        or resets_at is None
        or window_minutes is None
        or window_minutes <= 0.0
    ):
        return QuotaProjection(status="unknown")
    if resets_at <= observed_at:
        return QuotaProjection(status="unknown")

    elapsed_seconds = window_minutes * 60.0 - (resets_at - observed_at)
    if elapsed_seconds < _QUOTA_PROJECTION_MIN_ELAPSED_SECONDS:
        return QuotaProjection(status="unknown")

    rate = used_percent / elapsed_seconds
    remaining_seconds = (100.0 - used_percent) / rate
    projected_exhausted_at = observed_at + remaining_seconds
    status = (
        "after_reset" if projected_exhausted_at >= resets_at else "before_reset"
    )
    return QuotaProjection(
        status=status,
        projected_exhausted_at=projected_exhausted_at,
        remaining_seconds=remaining_seconds,
    )


@dataclass(frozen=True)
class QuotaSnapshot:
    """一次完整的账户额度快照。"""

    observed_at: float
    windows: tuple[QuotaWindow, ...] = ()
    plan_type: str | None = None
    source: str = "app-server"
    raw_limit_ids: tuple[str, ...] = ()
    metadata: dict[str, str] = field(default_factory=dict)

    @property
    def exhausted_windows(self) -> tuple[QuotaWindow, ...]:
        """返回当前快照中已经耗尽的窗口。"""

        return tuple(window for window in self.windows if window.is_exhausted)

    @property
    def latest_exhausted_reset_at(self) -> float | None:
        """返回所有耗尽窗口中最晚的重置时间。"""

        reset_times = [
            window.resets_at
            for window in self.exhausted_windows
            if window.resets_at is not None
        ]
        return max(reset_times) if reset_times else None

    def window(self, limit_id: str, name: str) -> QuotaWindow | None:
        """按额度桶和窗口名称查找窗口。"""

        for item in self.windows:
            if item.limit_id == limit_id and item.name == name:
                return item
        return None


def _parse_window(
    limit_id: str,
    name: str,
    value: Any,
    reached_type: str | None,
) -> QuotaWindow | None:
    """解析 primary/secondary 窗口。"""

    data = _mapping(value)
    if not data:
        return None
    used_percent = _number(data.get("usedPercent", data.get("used_percent")))
    window_minutes = _number(data.get("windowDurationMins", data.get("window_minutes")))
    resets_at = _timestamp(data.get("resetsAt", data.get("resets_at")))
    if used_percent is None and window_minutes is None and resets_at is None:
        return None
    return QuotaWindow(
        limit_id=limit_id,
        name=name,
        used_percent=used_percent,
        window_minutes=window_minutes,
        resets_at=resets_at,
        reached_type=reached_type,
    )


def _parse_limit_bucket(limit_id: str, value: Any) -> list[QuotaWindow]:
    """解析一个 rate-limits bucket。"""

    data = _mapping(value)
    reached_type = data.get("rateLimitReachedType")
    if not isinstance(reached_type, str):
        reached_type = None
    else:
        reached_type = reached_type.strip().lower() or None
    windows: list[QuotaWindow] = []
    for name in ("primary", "secondary"):
        window = _parse_window(
            limit_id=limit_id,
            name=name,
            value=data.get(name),
            # reached_type 指向具体窗口；不能把 primary 命中传播给
            # secondary，否则额度展示会错误等待更长的窗口。
            reached_type=reached_type if reached_type == name else None,
        )
        if window is not None:
            windows.append(window)
    return windows


_RESET_CREDITS_AVAILABLE = "reset_credits_available"
_RESET_CREDITS_EXPIRES_AT = "reset_credits_nearest_expires_at"
_RESET_CREDITS_UNAVAILABLE_REASON = "reset_credits_unavailable_reason"
# 中文注释：每批重置卡的生效时间段，值是 JSON 数组字符串（metadata 只能存 str→str）：
# [{"count": 张数, "starts_at": 秒级时间戳或 null, "ends_at": 秒级时间戳或 null}]。
_RESET_CREDITS_BATCHES = "reset_credits_batches"
_RESET_CREDIT_METADATA_KEYS = (
    _RESET_CREDITS_AVAILABLE,
    _RESET_CREDITS_EXPIRES_AT,
    _RESET_CREDITS_BATCHES,
    _RESET_CREDITS_UNAVAILABLE_REASON,
)


def _non_negative_int(value: Any) -> int | None:
    """把服务端数字转成非负整数；非法值返回 None。"""

    number = _number(value)
    if number is None or number < 0 or number != number:
        return None
    try:
        return int(number)
    except (OverflowError, ValueError):
        return None


def _reset_credit_details(data: Mapping[str, Any]) -> list[Any]:
    """取出重置卡明细列表，兼容 details / credits / items。"""

    for key in ("details", "credits", "items"):
        value = data.get(key)
        if isinstance(value, list):
            return list(value)
        nested = _mapping(value)
        if not nested:
            continue
        for nested_key in ("details", "credits", "items"):
            nested_value = nested.get(nested_key)
            if isinstance(nested_value, list):
                return list(nested_value)
    return []


def _earliest_reset_credit_expiry(items: list[Any]) -> float | None:
    """从明细里取最早到期时间；读不到就当没有。"""

    earliest: float | None = None
    for item in items:
        data = _mapping(item)
        if not data:
            continue
        stamp: float | None = None
        for key in ("expiresAt", "expires_at", "expiry", "expiresAtMs"):
            stamp = _timestamp(data.get(key))
            if stamp is not None:
                break
        if stamp is None:
            continue
        if earliest is None or stamp < earliest:
            earliest = stamp
    return earliest


def _clean_stamp(value: float | None) -> int | float | None:
    """整秒时间戳转成 int，方便 JSON 里显示。"""

    if value is None:
        return None
    return int(value) if value == int(value) else value


def serialize_reset_batches(batches: list[dict[str, Any]]) -> str:
    """把重置卡批次序列化成 metadata 字符串：按结束时间升序，没有结束时间的排最后。"""

    ordered = sorted(
        batches,
        key=lambda batch: (
            batch.get("ends_at") is None,
            batch.get("ends_at") if batch.get("ends_at") is not None else 0,
            batch.get("starts_at") if batch.get("starts_at") is not None else 0,
        ),
    )
    return json.dumps(ordered, ensure_ascii=False, sort_keys=True)


def _reset_credit_batches(items: list[Any]) -> list[dict[str, Any]]:
    """从明细提取每批重置卡的生效时间段；坏数据直接跳过。"""

    batches: list[dict[str, Any]] = []
    for item in items:
        try:
            data = _mapping(item)
            if not data:
                continue
            ends_at: float | None = None
            for key in ("expiresAt", "expires_at", "expiry", "expiresAtMs"):
                ends_at = _timestamp(data.get(key))
                if ends_at is not None:
                    break
            starts_at: float | None = None
            for key in (
                "startsAt",
                "starts_at",
                "grantedAt",
                "granted_at",
                "createdAt",
                "created_at",
                "issuedAt",
            ):
                starts_at = _timestamp(data.get(key))
                if starts_at is not None:
                    break
            if starts_at is None and ends_at is None:
                continue
            count = _non_negative_int(data.get("count", data.get("availableCount")))
            batches.append(
                {
                    "count": 1 if count is None else count,
                    "starts_at": _clean_stamp(starts_at),
                    "ends_at": _clean_stamp(ends_at),
                }
            )
        except (TypeError, ValueError, OverflowError):
            continue
    return batches


def _parse_reset_credits(result: Mapping[str, Any]) -> dict[str, str]:
    """解析 ``rateLimitResetCredits``；字段缺失或格式不对时返回空字典。"""

    try:
        raw = result.get("rateLimitResetCredits")
        if raw is None:
            raw = result.get("rate_limit_reset_credits")
        data = _mapping(raw)
        if not data:
            return {}
        metadata: dict[str, str] = {}
        count = _non_negative_int(
            data.get("availableCount", data.get("available_count"))
        )
        if count is not None:
            metadata[_RESET_CREDITS_AVAILABLE] = str(count)
        details = _reset_credit_details(data)
        earliest = _earliest_reset_credit_expiry(details)
        if earliest is not None:
            stamp = int(earliest) if earliest == int(earliest) else earliest
            metadata[_RESET_CREDITS_EXPIRES_AT] = str(stamp)
        batches = _reset_credit_batches(details)
        if batches:
            metadata[_RESET_CREDITS_BATCHES] = serialize_reset_batches(batches)
        return metadata
    except (TypeError, ValueError, OverflowError):
        return {}


def parse_rate_limits_result(
    result: Mapping[str, Any],
    observed_at: float,
    source: str = "app-server",
) -> QuotaSnapshot:
    """解析 ``account/rateLimits/read`` 的 result 对象。

    优先使用 ``rateLimitsByLimitId``，这样不会把向后兼容的单桶视图和
    多桶视图重复计入；旧版本只返回 ``rateLimits`` 时再使用单桶视图。
    """

    by_limit_id = result.get("rateLimitsByLimitId")
    windows: list[QuotaWindow] = []
    limit_ids: list[str] = []
    if isinstance(by_limit_id, Mapping) and by_limit_id:
        for raw_id, bucket in by_limit_id.items():
            limit_id = str(raw_id)
            limit_ids.append(limit_id)
            windows.extend(_parse_limit_bucket(limit_id, bucket))
    else:
        single_bucket = result.get("rateLimits")
        single_data = _mapping(single_bucket)
        limit_id_value = single_data.get("limitId", "codex")
        limit_id = str(limit_id_value or "codex")
        limit_ids.append(limit_id)
        windows.extend(_parse_limit_bucket(limit_id, single_data))

    plan_type = result.get("planType")
    if not isinstance(plan_type, str):
        plan_type = None
    return QuotaSnapshot(
        observed_at=observed_at,
        windows=tuple(windows),
        plan_type=plan_type,
        source=source,
        raw_limit_ids=tuple(limit_ids),
        metadata=_parse_reset_credits(result),
    )


def merge_sparse_update(
    previous: QuotaSnapshot | None,
    update_result: Mapping[str, Any],
    observed_at: float,
) -> QuotaSnapshot:
    """合并 ``account/rateLimits/updated`` 的稀疏更新。

    更新通知可能只带 primary，因此不能用空字段覆盖旧的 secondary。
    """

    if previous is None:
        return parse_rate_limits_result(
            update_result,
            observed_at=observed_at,
            source="app-server-notification",
        )

    update_snapshot = parse_rate_limits_result(
        update_result,
        observed_at=observed_at,
        source="app-server-notification",
    )
    merged: dict[tuple[str, str], QuotaWindow] = {
        (window.limit_id, window.name): window for window in previous.windows
    }
    for window in update_snapshot.windows:
        merged[(window.limit_id, window.name)] = window
    metadata = dict(previous.metadata)
    for key in _RESET_CREDIT_METADATA_KEYS:
        if key in update_snapshot.metadata:
            metadata[key] = update_snapshot.metadata[key]
    # 中文注释：实时通知说明连接已经恢复，清掉上一轮标记的过期提示。
    metadata.pop("stale", None)
    metadata.pop("stale_reason", None)
    return QuotaSnapshot(
        observed_at=observed_at,
        windows=tuple(merged.values()),
        plan_type=update_snapshot.plan_type or previous.plan_type,
        source="app-server-notification",
        raw_limit_ids=tuple(
            dict.fromkeys(previous.raw_limit_ids + update_snapshot.raw_limit_ids)
        ),
        metadata=metadata,
    )
