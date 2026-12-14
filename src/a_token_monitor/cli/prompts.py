"""prompts 子命令：搜索以前向各个 agent 提过的问题。"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Sequence

from ..alert_context import configured_alert_context_roots
from ..discovery import default_session_root
from ..i18n import TranslatedStream
from ..prompts import PromptIndexer, content_disabled_payload
from .common import (
    _effective_scan_dirs,
    _format_alert_time,
)


_DISABLED = "提问原文已关闭。加上 --alert-context-content 后才在本机显示脱敏后的提问。"


def _show_prompts(args: argparse.Namespace) -> int:
    """搜索已索引的历史提问。没开内容开关时不读会话、不打开索引。"""

    if getattr(args, "prompts_command", None) != "search":
        print("未知的 prompts 子命令", file=sys.stderr)
        return 2
    if not getattr(args, "alert_context_content", False):
        if getattr(args, "json", False):
            _write_raw(json.dumps(content_disabled_payload(), ensure_ascii=False, indent=2))
        else:
            print(_DISABLED)
        return 0
    # 中文注释：一次性命令的扫描范围可能比 daemon 小，共享同一个索引库时
    # 不能清理本次没扫到的路径，否则会删掉其他目录建好的提问索引。
    indexer = PromptIndexer(
        Path(args.state_dir).expanduser() / "prompts.sqlite3",
        _prompt_roots(args),
        prune=False,
    )
    try:
        while True:
            started = time.monotonic()
            snapshot = indexer.index_once()
            # 列举失败会把本轮标成未完成，避免误删索引。一次性命令不能因此空转。
            if snapshot.get("complete") or snapshot.get("last_error"):
                break
            time.sleep(
                indexer.idle_delay(snapshot, time.monotonic() - started)
            )
        result = indexer.search(
            keyword=getattr(args, "query", None),
            product=getattr(args, "product", None),
            days=getattr(args, "days", 90),
            cwd=getattr(args, "project", None),
            limit=int(getattr(args, "limit", 50) or 50),
            offset=int(getattr(args, "offset", 0) or 0),
            start_worker=False,
        )
    finally:
        indexer.close()
    if getattr(args, "json", False):
        _write_raw(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    _write_text(result)
    return 0


def _prompt_roots(args: argparse.Namespace):
    """一次性命令的会话根。

    Codex 优先用 ``--session-root``。否则跟告警一样取生效目录
    （Web 配置 > 命令行 > 自动探测）下的 ``sessions``。两边都空才回落默认根。
    """

    effective = _effective_scan_dirs(args)
    session_root = getattr(args, "session_root", None)
    if session_root is not None:
        codex_sessions = _unique_paths((Path(session_root),))
    else:
        derived = [
            Path(home) / "sessions" for home in effective.homes("codex")
        ]
        codex_sessions = _unique_paths(derived)
        if not codex_sessions:
            codex_sessions = (default_session_root(),)
    return configured_alert_context_roots(
        codex_sessions=codex_sessions,
        homes=effective.provider_homes(),
    )


def _unique_paths(paths: Sequence[Path]) -> tuple[Path, ...]:
    """按解析后的路径去重，保留第一次出现的顺序。"""

    ordered: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        expanded = Path(path).expanduser()
        try:
            key = os.path.normcase(str(expanded.resolve()))
        except OSError:
            key = os.path.normcase(str(expanded.absolute()))
        if key in seen:
            continue
        seen.add(key)
        ordered.append(expanded)
    return tuple(ordered)


def _write_text(result: dict[str, object]) -> None:
    results = result.get("results")
    rows = results if isinstance(results, list) else []
    if not rows:
        print("没有符合条件的提问")
        return
    for item in rows:
        if not isinstance(item, dict):
            continue
        header = "  ".join(
            part
            for part in (
                str(item.get("product_label") or item.get("product") or ""),
                _format_alert_time(float(item.get("ts") or 0)),
                str(item.get("cwd") or ""),
                str(item.get("session_id") or ""),
            )
            if part
        )
        print(header)
        _write_raw(str(item.get("text") or item.get("excerpt") or ""))


def _write_raw(text: str) -> None:
    """提问原文写到原始 stdout，避免英文模式按目录表改写用户的句子。"""

    stream: object = sys.stdout
    raw = stream
    if isinstance(stream, TranslatedStream):
        stream.flush()
        raw = stream._stream  # noqa: SLF001 - 翻译包装没有公开的原文出口
    write = getattr(raw, "write", None)
    if write is None:
        return
    write(text)
    if not text.endswith("\n"):
        write("\n")
    flush = getattr(raw, "flush", None)
    if flush is not None:
        flush()
