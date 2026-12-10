"""重置卡（Banked Reset）：按账号记录额度重置次数，支持过期提醒。

Codex 0.174 起从 ``account/rateLimits/read`` 提供 ``rateLimitResetCredits``，
首页会把自动读到的张数挂到账号上。Claude 只有服务端标为 eligible 时才自动读取，
否则走手动。Grok / Kimi 的 CLI 没有对应字段，这些账号只能由用户在首页卡片
手动录入，再按到期日做提醒。

自动读取与手动录入不相加，避免同一张卡算两次。手动记录仍用于到期提醒。
存储照搬 ``subscription_pricing.py``：写进状态目录的 ``settings.json``，
使用独立的键，保留文件里已有的其它键（订阅月费、保留期配置等）。

过期时间精确到分钟：新记录写成 ``YYYY-MM-DDTHH:MM``（当前生效时区的本地时间），
纯日期（``YYYY-MM-DD``）的老记录照常读出，按当天 23:59 过期。
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime, time
from pathlib import Path
from typing import Mapping, Sequence

from .local_time import to_local
from .retention import SETTINGS_FILENAME, RetentionSettings


SETTINGS_KEY = "banked_resets"
MAX_NOTE_LENGTH = 80
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
# 中文注释：过期时间精确到分钟；分隔符允许空格（前端提交的是 T，统一存成 T）。
_DATETIME_RE = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}$")


class BankedResetError(ValueError):
    """重置卡配置不合法。"""


def _settings_path(state_dir: Path) -> Path:
    return state_dir.expanduser() / SETTINGS_FILENAME


def _read_document(path: Path) -> dict[str, object]:
    try:
        raw_payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise BankedResetError("无法读取重置卡配置") from error
    if not isinstance(raw_payload, dict):
        raise BankedResetError("无法读取重置卡配置")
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


def _validate_date(expires_at: object) -> str:
    """校验过期时间并返回规范写法。

    接受 ``YYYY-MM-DD`` 与 ``YYYY-MM-DDTHH:MM``（空格也认，存之前统一成 ``T``）。
    """

    text = str(expires_at).strip()
    if _DATE_RE.match(text):
        try:
            date.fromisoformat(text)
        except ValueError as error:
            raise BankedResetError("过期时间不合法") from error
        return text
    if _DATETIME_RE.match(text):
        normalized = text.replace(" ", "T")
        try:
            datetime.fromisoformat(normalized)
        except ValueError as error:
            raise BankedResetError("过期时间不合法") from error
        return normalized
    raise BankedResetError("过期时间格式必须是 YYYY-MM-DD HH:MM")


def _expiry_datetime(text: str) -> datetime:
    """把存储的过期时间转成不带时区的本地时刻；纯日期按当天 23:59 算。"""

    value = str(text).strip()
    if _DATETIME_RE.match(value):
        return datetime.fromisoformat(value.replace(" ", "T"))
    return datetime.combine(date.fromisoformat(value), time(23, 59))


def _reference_now(now: datetime | None, today: date) -> datetime:
    """判断过期用的参照时刻（不带时区的本地时间）。

    不传时按 ``today`` 的 00:00 算；传了带时区的时刻就换算到当前生效的时区，
    免得和存储里的墙上时间对不上。
    """

    if now is None:
        return datetime.combine(today, time.min)
    if now.tzinfo is None:
        return now
    return to_local(now.timestamp()).replace(tzinfo=None)


def _validate_note(note: object) -> str:
    text = "" if note is None else str(note).strip()
    if len(text) > MAX_NOTE_LENGTH:
        raise BankedResetError(f"备注最多 {MAX_NOTE_LENGTH} 个字")
    return text


def _account_entries(document: Mapping[str, object]) -> list[dict[str, object]]:
    raw = document.get(SETTINGS_KEY)
    if not isinstance(raw, Mapping):
        return []
    raw_accounts = raw.get("accounts")
    if not isinstance(raw_accounts, list):
        return []
    entries: list[dict[str, object]] = []
    for item in raw_accounts:
        if not isinstance(item, Mapping):
            continue
        product = item.get("product")
        account_key = item.get("account_key")
        if not isinstance(product, str) or not product.strip():
            continue
        if not isinstance(account_key, str) or not account_key.strip():
            continue
        raw_items = item.get("items")
        items: list[dict[str, object]] = []
        if isinstance(raw_items, list):
            for entry in raw_items:
                if not isinstance(entry, Mapping):
                    continue
                reset_id = entry.get("id")
                expires_at = entry.get("expires_at")
                note = entry.get("note")
                if not isinstance(reset_id, str) or not reset_id.strip():
                    continue
                if not isinstance(expires_at, str):
                    continue
                try:
                    expires_at = _validate_date(expires_at)
                except BankedResetError:
                    continue
                items.append(
                    {
                        "id": reset_id.strip(),
                        "expires_at": expires_at,
                        "note": str(note).strip() if isinstance(note, str) else "",
                    }
                )
        if not items:
            continue
        entries.append(
            {
                "product": product.strip(),
                "account_key": account_key.strip(),
                "items": items,
            }
        )
    return entries


def load_entries(
    state_dir: Path | None,
) -> dict[tuple[str, str], list[dict[str, object]]]:
    """按账号读取重置卡；文件不存在时视为没有数据。"""

    if state_dir is None:
        return {}
    document = _read_document(_settings_path(state_dir))
    found: dict[tuple[str, str], list[dict[str, object]]] = {}
    for entry in _account_entries(document):
        found[(str(entry["product"]), str(entry["account_key"]))] = list(
            entry["items"]
        )
    return found


def add_reset(
    state_dir: Path,
    *,
    product: str,
    account_key: str,
    expires_at: str,
    note: str | None = None,
) -> dict[str, object]:
    """新增一张重置卡，返回保存后的记录。"""

    product_value = str(product).strip()
    key = str(account_key).strip()
    if not product_value:
        raise BankedResetError("产品不能为空")
    if not key:
        raise BankedResetError("账号不能为空")
    expires_value = _validate_date(expires_at)
    note_value = _validate_note(note)
    path = _settings_path(state_dir)
    document = _read_document(path)
    if "schema_version" not in document:
        document["schema_version"] = RetentionSettings.SCHEMA_VERSION
    entries = _account_entries(document)
    record = {
        "id": uuid.uuid4().hex,
        "expires_at": expires_value,
        "note": note_value,
    }
    matched = False
    for entry in entries:
        if (entry["product"], entry["account_key"]) == (product_value, key):
            entry["items"] = list(entry["items"]) + [record]
            matched = True
            break
    if not matched:
        entries.append(
            {
                "product": product_value,
                "account_key": key,
                "items": [record],
            }
        )
    entries.sort(key=lambda item: (str(item["product"]), str(item["account_key"])))
    document[SETTINGS_KEY] = {"accounts": entries}
    _write_document(path, document)
    return record


def remove_reset(
    state_dir: Path,
    *,
    product: str,
    account_key: str,
    reset_id: str,
) -> None:
    """删除一张重置卡；该账号没有重置卡时整行也被删除。"""

    product_value = str(product).strip()
    key = str(account_key).strip()
    target_id = str(reset_id).strip()
    if not target_id:
        raise BankedResetError("重置卡 ID 不能为空")
    path = _settings_path(state_dir)
    document = _read_document(path)
    entries = _account_entries(document)
    new_entries: list[dict[str, object]] = []
    for entry in entries:
        if (entry["product"], entry["account_key"]) == (product_value, key):
            remaining = [
                item for item in entry["items"] if item["id"] != target_id
            ]
            if remaining:
                new_entries.append({**entry, "items": remaining})
        else:
            new_entries.append(entry)
    new_entries.sort(key=lambda item: (str(item["product"]), str(item["account_key"])))
    document[SETTINGS_KEY] = {"accounts": new_entries}
    _write_document(path, document)


def summarize(
    items: Sequence[Mapping[str, object]],
    today: date,
    warn_days: int = 3,
    now: datetime | None = None,
) -> dict[str, object]:
    """汇总可用张数、最近过期时间、剩余天数和告警级别。

    ``level``：``ok``（正常）、``warn``（``warn_days`` 天内过期，含刚好
    ``warn_days`` 天的边界）、``expired``（已过期）。

    ``now`` 是不带时区的本地时刻，用来判断「今天几点」是否已经过期；不传时按
    ``today`` 的 00:00 算，只有日期的记录按当天 23:59 过期。
    """

    count = len(items)
    if count == 0:
        return {
            "count": 0,
            "nearest_expires_at": None,
            "days_left": None,
            "level": "ok",
        }
    expiry = sorted(
        (_expiry_datetime(str(item["expires_at"])), str(item["expires_at"]))
        for item in items
    )
    nearest_dt, nearest_text = expiry[0]
    days_left = (nearest_dt.date() - today).days
    reference = _reference_now(now, today)
    if nearest_dt < reference:
        level = "expired"
    elif days_left <= warn_days:
        level = "warn"
    else:
        level = "ok"
    return {
        "count": count,
        "nearest_expires_at": nearest_text,
        "days_left": days_left,
        "level": level,
    }


def snapshot(
    state_dir: Path | None,
    accounts: Sequence[Mapping[str, object]],
    *,
    writable: bool,
) -> dict[str, object]:
    """首页账号卡片用的重置卡列表和是否允许写入。"""

    entries = load_entries(state_dir) if state_dir is not None else {}
    rows: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for account in accounts:
        product = str(account.get("product") or "")
        account_key = str(account.get("account_key") or "")
        if not product or not account_key:
            continue
        identity = (product, account_key)
        if identity in seen:
            continue
        seen.add(identity)
        items = entries.get(identity, [])
        rows.append(
            {
                "product": product,
                "account_key": account_key,
                "display_name": account.get("display_name") or account_key,
                "items": items,
            }
        )
    for identity, items in sorted(entries.items()):
        if identity in seen:
            continue
        product, account_key = identity
        rows.append(
            {
                "product": product,
                "account_key": account_key,
                "display_name": account_key,
                "items": items,
            }
        )
    rows.sort(
        key=lambda item: (
            str(item["display_name"]).lower(),
            str(item["account_key"]),
        )
    )
    return {
        "available": state_dir is not None,
        "writable": bool(writable and state_dir is not None),
        "accounts": rows,
    }
