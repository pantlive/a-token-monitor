"""提问检索：按时间倒序返回摘要和高亮，不把会话文件路径交出去。"""

from __future__ import annotations

import os
import re
import time
from typing import Any

from ..agents import product_label
from .store import PromptRow, PromptStore


_EXCERPT_CHARS = 180
_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200
_MAX_OFFSET = 1_000_000
_MAX_KEYWORD = 200
_DEFAULT_DAYS = 90


def content_disabled_payload() -> dict[str, Any]:
    """内容开关关闭时的固定响应。不含任何提问原文。"""

    return {
        "available": False,
        "reason": "content_disabled",
        "total": 0,
        "limit": 0,
        "offset": 0,
        "results": [],
        "indexing": None,
    }


def indexer_unavailable_payload() -> dict[str, Any]:
    """索引建不起来时同样不返回原文。"""

    payload = content_disabled_payload()
    payload["reason"] = "indexer_unavailable"
    return payload


def search_prompts(
    store: PromptStore,
    *,
    keyword: str | None,
    product: str | None,
    days: float | int | None,
    cwd: str | None,
    limit: int,
    offset: int,
    indexing: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """检索已索引的提问。``days <= 0`` 表示不设下界。"""

    bounded_limit = _clamp_limit(limit)
    bounded_offset = _clamp_offset(offset)
    text = (keyword or "").strip()[:_MAX_KEYWORD]
    product_filter = (product or "").strip() or None
    cwd_filter = (cwd or "").strip() or None
    window = _DEFAULT_DAYS if days is None else days
    try:
        window_days = float(window)
    except (TypeError, ValueError):
        window_days = float(_DEFAULT_DAYS)
    since = None if window_days <= 0 else time.time() - window_days * 86400
    rows, total = store.search_rows(
        keyword=text,
        product=product_filter,
        since=since,
        cwd=cwd_filter,
        limit=bounded_limit,
        offset=bounded_offset,
    )
    return {
        "available": True,
        "reason": None,
        "total": total,
        "limit": bounded_limit,
        "offset": bounded_offset,
        "results": [_result(row, text) for row in rows],
        "indexing": dict(indexing) if indexing is not None else None,
    }


def _result(row: PromptRow, keyword: str) -> dict[str, Any]:
    excerpt, highlights = _excerpt_and_highlights(row.text, keyword)
    return {
        "product": row.product,
        "product_label": product_label(row.product),
        "session_id": row.session_id,
        "cwd": row.cwd,
        "ts": row.ts,
        # 中文注释：只告诉页面原会话还在不在，不发送本机路径本身。
        "source_missing": bool(row.path) and not os.path.exists(row.path),
        # 中文注释：text 给 CLI 打原文；HTTP 层发送前会删掉，页面只看 excerpt。
        "text": row.text,
        "excerpt": excerpt,
        "highlights": highlights,
    }


def _excerpt_and_highlights(
    text: str, keyword: str
) -> tuple[str, list[list[int]]]:
    """取关键词附近的一段摘要。高亮下标相对这段摘要。"""

    if not keyword:
        return text[:_EXCERPT_CHARS], []
    match = re.search(re.escape(keyword), text, re.IGNORECASE)
    if match is None:
        return text[:_EXCERPT_CHARS], []
    start, end = match.span()
    if end - start >= _EXCERPT_CHARS:
        excerpt = text[start : start + _EXCERPT_CHARS]
        return excerpt, [[0, len(excerpt)]]
    left = max(0, start - (_EXCERPT_CHARS - (end - start)) // 2)
    right = left + _EXCERPT_CHARS
    if right > len(text):
        right = len(text)
        left = max(0, right - _EXCERPT_CHARS)
    excerpt = text[left:right]
    highlights = [
        [found.start(), found.end()]
        for found in re.finditer(re.escape(keyword), excerpt, re.IGNORECASE)
    ]
    return excerpt, highlights


def _clamp_limit(value: object) -> int:
    parsed = _parse_int(value)
    if parsed is None or parsed < 1:
        return _DEFAULT_LIMIT
    return min(parsed, _MAX_LIMIT)


def _clamp_offset(value: object) -> int:
    parsed = _parse_int(value)
    if parsed is None or parsed < 0:
        return 0
    return min(parsed, _MAX_OFFSET)


def _parse_int(value: object) -> int | None:
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return None
    if isinstance(value, str):
        try:
            return int(value)
        except ValueError:
            return None
    return None
