"""Antigravity CLI（``agy``）的本地身份和额度读取。

额度通过本机的 ``agy usage`` 命令读取，登录与鉴权全部由 CLI 自己处理，本模块
不读取 OAuth 凭据内容，也不直接访问任何接口。输出是制表符分隔的文本，每个
数据行依次为：模型分组、窗口标签、剩余百分比、ISO 重置时间，例如::

    Gemini Models<TAB>Weekly Limit Remaining<TAB>97%<TAB>2026-01-08T09:00:00Z

会话存在 SQLite 里，暂不解析 token 用量和活动会话。
"""

from __future__ import annotations

import logging
import math
import os
import re
import shutil
import subprocess
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from .quota import QuotaSnapshot, QuotaWindow

_LOGGER = logging.getLogger(__name__)

_CREDENTIAL_FILE = "antigravity-oauth-token"
_USAGE_TIMEOUT_SECONDS = 20.0
_WEEK_MINUTES = 10_080.0
# 中文注释：启动子进程开销大，失败结果也缓存 60 秒，避免 Dashboard 轮询反复拉起。
_QUOTA_CACHE_TTL_SECONDS = 60.0

_quota_cache: dict[Path, tuple[float, QuotaSnapshot | None]] = {}
_quota_cache_lock = threading.Lock()


@dataclass(frozen=True)
class AntigravityAccount:
    """一个 Antigravity CLI 数据目录的安全身份信息。"""

    home: Path
    logged_in: bool = False
    account_id: str | None = None
    display_name: str = "antigravity"
    profile_name: str = "antigravity"

    @property
    def account_key(self) -> str:
        """CLI 不暴露账号 ID，固定按 profile 归组。"""

        return f"profile:{self.profile_name}"


def default_antigravity_home() -> Path:
    """返回 Antigravity CLI 默认数据目录。"""

    configured = os.environ.get("ANTIGRAVITY_CLI_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".gemini" / "antigravity-cli"


def resolve_antigravity_homes(
    homes: Sequence[Path] | None = None,
) -> tuple[Path, ...]:
    """解析要扫描的数据目录；未传入时若默认目录存在则使用它。"""

    if homes is not None:
        return tuple(dict.fromkeys(_normalize_path(home) for home in homes))
    default_home = _normalize_path(default_antigravity_home())
    if default_home.is_dir():
        return (default_home,)
    return ()


def resolve_agy_executable() -> str | None:
    """查找 agy；systemd 服务的 PATH 里通常没有 ``~/.local/bin``。"""

    found = shutil.which("agy")
    if found:
        return found
    return shutil.which(str(Path.home() / ".local" / "bin" / "agy"))


def read_antigravity_account(antigravity_home: Path) -> AntigravityAccount:
    """只检查凭据文件是否存在来判断登录状态，不读取内容。"""

    home = _normalize_path(antigravity_home)
    try:
        logged_in = (home / _CREDENTIAL_FILE).is_file()
    except OSError:
        logged_in = False
    return AntigravityAccount(home=home, logged_in=logged_in)


def parse_antigravity_usage(text: str, now: float) -> QuotaSnapshot | None:
    """把 ``agy usage`` 的文本输出转换成额度快照；没有数据行时返回 None。

    不足 4 段或剩余百分比无法解析的行（例如 ``Fetching usage...``）直接跳过。
    窗口的 ``limit_id`` 由分组和窗口类型组成（如 ``gemini-weekly``），``name``
    是分组展示名（如 ``Gemini``）。
    """

    windows: list[QuotaWindow] = []
    for line in text.splitlines():
        fields = [field.strip() for field in line.split("\t")]
        if len(fields) < 4:
            continue
        group, label, remaining_text, reset_text = fields[:4]
        remaining = _percent(remaining_text)
        group = re.sub(r"\s+models$", "", group, flags=re.IGNORECASE)
        if remaining is None or not _slug(group):
            continue
        kind, minutes = _window_kind(label)
        windows.append(
            QuotaWindow(
                limit_id=f"{_slug(group)}-{kind}",
                name=group,
                used_percent=round(min(100.0, max(0.0, 100.0 - remaining)), 4),
                window_minutes=minutes,
                resets_at=_iso_timestamp(reset_text),
            )
        )
    if not windows:
        return None
    return QuotaSnapshot(
        observed_at=now,
        windows=tuple(windows),
        plan_type=None,
        source="agy-usage",
        raw_limit_ids=tuple(window.limit_id for window in windows),
        metadata={"freshness": "live agy usage"},
    )


def read_antigravity_quota(
    antigravity_home: Path,
    now: float | None = None,
) -> QuotaSnapshot | None:
    """运行 ``agy usage`` 读取额度，结果（含失败）缓存 60 秒。

    没装 agy、没登录、命令失败或超时都返回 None，不抛异常。额度属于 agy 当前
    登录的账号，``antigravity_home`` 只用作工作目录和缓存键。
    """

    home = _normalize_path(antigravity_home)
    moment = time.time() if now is None else now
    with _quota_cache_lock:
        cached = _quota_cache.get(home)
    if cached is not None and moment - cached[0] < _QUOTA_CACHE_TTL_SECONDS:
        return cached[1]
    try:
        snapshot = _fetch_antigravity_quota(home, moment)
    except Exception as error:  # noqa: BLE001 - 额度是可选增强，任何意外都不能让监控崩溃
        # 中文注释：命令输出和异常消息可能带账号信息，日志里只记异常类型。
        _LOGGER.warning("Antigravity 额度读取出现意外错误: %s", type(error).__name__)
        snapshot = None
    with _quota_cache_lock:
        _quota_cache[home] = (moment, snapshot)
    return snapshot


def _clear_quota_cache() -> None:
    """清空配额缓存（测试与手动刷新用）。"""

    with _quota_cache_lock:
        _quota_cache.clear()


def _fetch_antigravity_quota(home: Path, now: float) -> QuotaSnapshot | None:
    """执行一次 ``agy usage``；找不到 agy 时不启动子进程。"""

    executable = resolve_agy_executable()
    if executable is None:
        return None
    try:
        completed = subprocess.run(
            [executable, "usage"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=_USAGE_TIMEOUT_SECONDS,
            cwd=home,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return None
    if completed.returncode != 0:
        return None
    return parse_antigravity_usage(completed.stdout, now)


def _window_kind(label: str) -> tuple[str, float | None]:
    """从窗口标签得到类型后缀和时长；认不出的标签时长为 None。"""

    lowered = label.lower()
    if "weekly" in lowered:
        return "weekly", _WEEK_MINUTES
    hours = re.search(r"(\d+)[\s-]*hour", lowered)
    if hours:
        count = int(hours.group(1))
        return f"{count}h", count * 60.0
    return _slug(lowered.replace("limit remaining", "")) or "limit", None


def _percent(text: str) -> float | None:
    """解析 ``97%`` 形式的百分比。"""

    try:
        number = float(text.removesuffix("%"))
    except ValueError:
        return None
    return number if math.isfinite(number) else None


def _iso_timestamp(text: str) -> float | None:
    """解析 ISO 8601 时间；失败返回 None。"""

    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def _slug(text: str) -> str:
    """生成只含小写字母、数字和连字符的标识。"""

    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def _normalize_path(path: Path) -> Path:
    """把路径展开为绝对路径。"""

    expanded = path.expanduser()
    try:
        return expanded.resolve()
    except (OSError, RuntimeError):
        return expanded.absolute()
