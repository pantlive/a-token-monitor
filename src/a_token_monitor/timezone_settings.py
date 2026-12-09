"""时区设置：用户在设置页手动选择时区，出差时按当地日历显示。

存储照搬 ``banked_resets``：写进状态目录的 ``settings.json``，用独立的
``timezone`` 键，保留文件里已有的其它键（保留天数、订阅月费、重置卡等）。

时区写法有两种：

* IANA 名字（``Asia/Tokyo``）：按地区规则走夏令时；
* 固定偏移（``UTC+9`` / ``UTC-05:30``）：系统没装 tzdata（Windows 常见）
  时也能用。

空字符串表示「跟随系统时区」。
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Mapping

from .local_time import (
    TimezoneError,
    parse_timezone,
    set_user_timezone,
)
from .retention import SETTINGS_FILENAME, RetentionSettings


SETTINGS_KEY = "timezone"
AUTO_VALUE = "auto"

logger = logging.getLogger(__name__)


class TimezoneSettingsError(ValueError):
    """时区设置不合法。"""


def _settings_path(state_dir: Path) -> Path:
    return state_dir.expanduser() / SETTINGS_FILENAME


def _read_document(path: Path) -> dict[str, object]:
    try:
        raw_payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise TimezoneSettingsError("无法读取时区设置") from error
    if not isinstance(raw_payload, dict):
        raise TimezoneSettingsError("无法读取时区设置")
    return dict(raw_payload)


def _write_document(path: Path, document: Mapping[str, object]) -> None:
    """原子写入并限制为当前用户可读写，保留调用方已经放进 document 的键。"""

    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    payload = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=True)
    temporary_path = path.with_suffix(".json.tmp")
    temporary_path.write_text(f"{payload}\n", encoding="utf-8")
    temporary_path.chmod(0o600)
    temporary_path.replace(path)
    path.chmod(0o600)


def load_timezone(state_dir: Path | None) -> str | None:
    """读取保存的时区写法；没有设置或文件不存在时返回 ``None``。"""

    if state_dir is None:
        return None
    document = _read_document(_settings_path(state_dir))
    raw = document.get(SETTINGS_KEY)
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def save_timezone(state_dir: Path, text: str | None) -> str:
    """保存时区设置，返回实际写入的写法。

    空字符串（或 ``auto``）表示恢复跟随系统时区；写入前用
    :func:`a_token_monitor.local_time.parse_timezone` 校验，非法写法不落盘。

    ``settings.json`` 是保留期、订阅月费、重置卡和时区共用的文件：保留期的
    读取要求文件里有 ``schema_version``，缺了就直接报错、daemon 起不来。
    所以这里和另外两个模块一样，写入前补上版本号（必要时补空的 ``overrides``）。
    """

    value = (text or "").strip()
    if value.lower() == AUTO_VALUE:
        value = ""
    try:
        parse_timezone(value)
    except TimezoneError as error:
        raise TimezoneSettingsError(str(error)) from error
    path = _settings_path(state_dir)
    document = _read_document(path)
    if "schema_version" not in document:
        document["schema_version"] = RetentionSettings.SCHEMA_VERSION
    if "overrides" not in document:
        document["overrides"] = {}
    if value:
        document[SETTINGS_KEY] = value
    else:
        document.pop(SETTINGS_KEY, None)
    try:
        _write_document(path, document)
    except OSError as error:
        raise TimezoneSettingsError(f"无法保存时区设置: {error}") from error
    return value


def apply_saved_timezone(state_dir: Path | None) -> str | None:
    """按保存的设置切换用户时区，返回生效的写法。

    没有设置时按跟随系统时区处理；读取或解析失败只记日志并回退到系统时区，
    不能因为设置文件损坏就让整个程序起不来。
    """

    if state_dir is None:
        set_user_timezone(None)
        return None
    try:
        text = load_timezone(state_dir)
    except TimezoneSettingsError:
        logger.exception("读取时区设置失败，回退到系统时区")
        set_user_timezone(None)
        return None
    if not text:
        set_user_timezone(None)
        return None
    try:
        zone = parse_timezone(text)
    except TimezoneError:
        logger.exception("时区设置无法识别，回退到系统时区")
        set_user_timezone(None)
        return None
    set_user_timezone(zone, text)
    return text
