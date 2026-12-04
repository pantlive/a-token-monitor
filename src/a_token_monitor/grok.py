"""Grok CLI 本地用量、会话元数据和额度快照。

用量数据来自 ``GROK_HOME/logs/unified.jsonl`` 的 ``shell.turn.inference_done``。
额度优先通过官方 ``GET /v1/billing?format=credits`` 接口读取，接口失败或没有
凭据时再回溯 ``billing: fetched credits config`` 日志。只读取身份字段和 token
计数，不读取 access/refresh token，也不读取会话正文或工具输出。
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from urllib.parse import unquote

from .agents import scan_running_agents
from .activity_cache import ActivityIndexCache
from .health import sanitize_error
from .multi_models import DetectionConfidence, SessionStatus, TrackedSession
from .quota import QuotaSnapshot, QuotaWindow

_LOGGER = logging.getLogger(__name__)


_GROK_INFERENCE_DONE = b"shell.turn.inference_done"
_GROK_BILLING = b"billing: fetched credits config"
_GROK_BILLING_URL = "https://cli-chat-proxy.grok.com/v1/billing?format=credits"
_GROK_BILLING_TIMEOUT_SECONDS = 8.0
_GROK_MAX_RESPONSE_BYTES = 1024 * 1024
_GROK_USER_AGENT = "a-token-monitor"
_QUOTA_CACHE_SUCCESS_TTL_SECONDS = 60.0
_QUOTA_CACHE_FAILURE_TTL_SECONDS = 15.0
# 中文注释：billing 事件只在 Grok 启动/刷新额度时写一次，之后日志会继续追加大量
# 请求记录；固定只看尾部 256 KiB 会在日志变长后把额度整段漏掉。按块向前回溯，
# 直到找到最近一次 billing 事件；上限避免异常大日志每次都全量扫描。
_MAX_BILLING_TAIL_BYTES = 256 * 1024
_MAX_BILLING_LOOKBACK_BYTES = 16 * 1024 * 1024
_MAX_LINE_BYTES = 64 * 1024

_HttpJsonCaller = Callable[[str, Mapping[str, str], float], tuple[int, Any]]

_quota_cache: dict[Path, tuple[float, QuotaSnapshot | None]] = {}
_quota_cache_lock = threading.Lock()
_TOKEN_FIELDS = (
    "prompt_tokens",
    "cached_prompt_tokens",
    "completion_tokens",
    "reasoning_tokens",
)


@dataclass(frozen=True)
class GrokAccount:
    """一个 GROK_HOME 的安全身份信息。"""

    home: Path
    account_id: str | None
    display_name: str
    profile_name: str = "grok"

    @property
    def account_key(self) -> str:
        """返回优先使用真实用户 ID 的归组键。"""

        return self.account_id or f"profile:{self.profile_name}"


@dataclass(frozen=True)
class GrokSessionInfo:
    """从 summary.json 提取的会话模型、项目和目录。"""

    session_id: str
    model: str | None
    cwd: str | None
    directory: Path | None = None
    created_at: float | None = None
    updated_at: float | None = None


@dataclass(frozen=True)
class GrokUsageEvent:
    """一次 Grok 模型请求的 token 用量。"""

    timestamp: float
    model: str
    project: str | None
    input_tokens: int
    cached_input_tokens: int
    output_tokens: int
    reasoning_output_tokens: int
    total_tokens: int


@dataclass(frozen=True)
class GrokLogParseResult:
    """unified.jsonl 一段追加内容的解析结果。"""

    next_offset: int
    events: tuple[GrokUsageEvent, ...]
    bytes_read: int
    reached_eof: bool
    discarding_oversized_line: bool


def default_grok_home() -> Path:
    """返回 Grok 默认主目录。"""

    configured = os.environ.get("GROK_HOME")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".grok"


def resolve_grok_homes(homes: Sequence[Path] | None = None) -> tuple[Path, ...]:
    """解析要扫描的 GROK_HOME；未传入时若默认目录存在则使用它。"""

    if homes is not None:
        unique: list[Path] = []
        seen: set[Path] = set()
        for home in homes:
            normalized = _normalize_path(home)
            if normalized in seen:
                continue
            seen.add(normalized)
            unique.append(normalized)
        return tuple(unique)
    default_home = _normalize_path(default_grok_home())
    if default_home.is_dir():
        return (default_home,)
    return ()


def grok_unified_log(grok_home: Path) -> Path:
    """返回一个 GROK_HOME 的统一日志路径。"""

    return _normalize_path(grok_home) / "logs" / "unified.jsonl"


def read_grok_account(grok_home: Path) -> GrokAccount:
    """读取 Grok 用户 ID 和显示名，忽略令牌字段。"""

    home = _normalize_path(grok_home)
    auth_path = home / "auth.json"
    account_id: str | None = None
    display_name = "grok"
    try:
        payload = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        payload = None
    if isinstance(payload, Mapping):
        chosen = _choose_auth_record(payload)
        if chosen is not None:
            account_id = _text(chosen.get("user_id")) or _text(
                chosen.get("principal_id")
            )
            email = _text(chosen.get("email"))
            first_name = _text(chosen.get("first_name"))
            last_name = _text(chosen.get("last_name"))
            named = " ".join(part for part in (first_name, last_name) if part)
            display_name = email or named or account_id or "grok"
    return GrokAccount(
        home=home,
        account_id=account_id,
        display_name=display_name,
    )


def load_session_index(grok_home: Path) -> dict[str, GrokSessionInfo]:
    """扫描 summary.json，建立 session id 到模型和项目的映射。"""

    index: dict[str, GrokSessionInfo] = {}
    sessions_root = _normalize_path(grok_home) / "sessions"
    try:
        summaries = sessions_root.rglob("summary.json")
    except OSError:
        return index
    for path in summaries:
        session_id = path.parent.name
        if not session_id:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(payload, Mapping):
            continue
        info = payload.get("info")
        cwd = None
        if isinstance(info, Mapping):
            cwd = _text(info.get("cwd"))
        model = _text(payload.get("current_model_id"))
        if model is None:
            model = _model_from_signals(path.with_name("signals.json"))
        index[session_id] = GrokSessionInfo(
            session_id=session_id,
            model=model,
            cwd=cwd,
            directory=path.parent,
            created_at=_timestamp(payload.get("created_at")),
            updated_at=_timestamp(
                payload.get("updated_at") or payload.get("last_active_at")
            ),
        )
    return index


_ACTIVITY_INDEX_TTL_SECONDS = 30.0
_activity_index_cache: ActivityIndexCache[dict[str, GrokSessionInfo]] = (
    ActivityIndexCache(_ACTIVITY_INDEX_TTL_SECONDS)
)


def _clear_active_session_cache() -> None:
    """清空活动会话索引缓存（测试用）。"""

    _activity_index_cache.clear()


def _grok_activity_index(
    grok_home: Path,
    sessions_root: Path,
) -> dict[str, GrokSessionInfo]:
    """返回 Grok 活动探测用的会话索引，按目录身份与 30 秒 TTL 缓存。"""

    return _activity_index_cache.get(
        sessions_root,
        lambda: load_session_index(grok_home),
    )


def decode_grok_project(name: str) -> str | None:
    """把会话目录名（URL 编码的项目路径）还原成项目路径。"""

    text = name.strip()
    if not text:
        return None
    try:
        decoded = unquote(text)
    except (TypeError, ValueError):  # pragma: no cover - unquote 很少失败
        return None
    if not decoded.startswith("/"):
        return None
    return decoded


def list_grok_active_sessions(
    grok_home: Path,
    proc_root: Path | None = None,
    now: float | None = None,
) -> tuple[TrackedSession, ...]:
    """列出当前有 Grok CLI 进程打开会话文件的会话。

    参照 Kimi / DSH 的做法：以 ``/proc/<pid>/fd`` 里实际打开的会话文件为准，
    同一个会话被多个进程打开时合并 pids；进程退出后会话自然从列表消失。
    进程只打开被轮转或删除的旧路径时，仍按路径里的会话目录报告。
    """

    home = _normalize_path(grok_home)
    sessions_root = home / "sessions"
    agents = scan_running_agents(
        proc_root=proc_root,
        products=("grok",),
        session_roots=(sessions_root,),
    )
    # 中文注释：没有活动进程时结果必然为空，不需要重建全量会话索引。
    if not agents:
        return ()
    observed_at = time.time() if now is None else float(now)
    index = _grok_activity_index(home, sessions_root)
    grouped: dict[str, list[int]] = {}
    open_by_session: dict[str, Path] = {}
    directory_by_session: dict[str, Path] = {}
    for agent in agents:
        for path in agent.open_paths:
            located = _grok_session_from_path(path, sessions_root)
            if located is None:
                continue
            session_id, directory = located
            grouped.setdefault(session_id, [])
            if agent.pid not in grouped[session_id]:
                grouped[session_id].append(agent.pid)
            open_by_session.setdefault(session_id, path)
            directory_by_session.setdefault(session_id, directory)
        if agent.cwd is not None:
            # 中文注释：CLI 有时不持有会话文件句柄，退回按工作目录匹配。
            cwd_text = str(agent.cwd)
            for session_id, info in index.items():
                if info.cwd and _same_path(info.cwd, cwd_text):
                    grouped.setdefault(session_id, [])
                    if agent.pid not in grouped[session_id]:
                        grouped[session_id].append(agent.pid)
                    if info.directory is not None:
                        directory_by_session.setdefault(session_id, info.directory)

    sessions: list[TrackedSession] = []
    for session_id, pids in grouped.items():
        info = index.get(session_id)
        directory = directory_by_session.get(session_id)
        if directory is None and info is not None:
            directory = info.directory
        project = (
            decode_grok_project(directory.parent.name)
            if directory is not None
            else None
        )
        cwd = (info.cwd if info is not None else None) or project
        last_event_at, last_event_type = _grok_session_activity(directory)
        if last_event_at is None and info is not None:
            last_event_at = info.updated_at or info.created_at
        log_path = _grok_session_log(directory, open_by_session.get(session_id))
        sessions.append(
            TrackedSession(
                thread_id=f"grok:{session_id}",
                session_id=session_id,
                jsonl_path=str(log_path) if log_path is not None else None,
                cwd=cwd,
                source="grok-cli",
                status=SessionStatus.RUNNING,
                confidence=DetectionConfidence.OPEN_FILE,
                first_seen_at=(
                    (info.created_at if info is not None else None)
                    or last_event_at
                    or observed_at
                ),
                last_seen_at=observed_at,
                pids=tuple(sorted(pids)),
                last_event_at=last_event_at,
                last_event_type=last_event_type,
                product="grok",
                model=info.model if info is not None else None,
                project=project,
            )
        )
    sessions.sort(key=lambda item: item.last_seen_at, reverse=True)
    return tuple(sessions)


def _grok_session_from_path(
    path: Path,
    sessions_root: Path,
) -> tuple[str, Path] | None:
    """从打开的路径解析出会话 ID 和会话目录。"""

    normalized = _normalize_path(path)
    root = _normalize_path(sessions_root)
    if root not in normalized.parents:
        return None
    relative = normalized.relative_to(root)
    parts = relative.parts
    if len(parts) < 2:
        return None
    session_id = parts[1]
    if not session_id:
        return None
    return session_id, root / parts[0] / session_id


def _grok_session_activity(
    directory: Path | None,
) -> tuple[float | None, str | None]:
    """返回会话目录里最近改动的文件和它的修改时间。"""

    if directory is None or not directory.is_dir():
        return None, None
    latest_at: float | None = None
    latest_name: str | None = None
    try:
        entries = tuple(directory.iterdir())
    except OSError:
        return None, None
    for entry in entries:
        try:
            if not entry.is_file():
                continue
            modified = entry.stat().st_mtime
        except OSError:
            continue
        if latest_at is None or modified > latest_at:
            latest_at = modified
            latest_name = entry.name
    return latest_at, latest_name


def _grok_session_log(
    directory: Path | None,
    open_path: Path | None,
) -> Path | None:
    """优先展示会话的 chat_history.jsonl，其次退回进程实际打开的路径。"""

    if directory is not None:
        for name in ("chat_history.jsonl", "updates.jsonl", "events.jsonl"):
            candidate = directory / name
            if candidate.is_file():
                return candidate
    return open_path


def _same_path(left: str, right: str) -> bool:
    """比较两个路径是否指向同一位置（忽略符号链接差异）。"""

    try:
        return Path(left).expanduser().resolve() == Path(right).expanduser().resolve()
    except OSError:
        return str(left) == str(right)


def parse_grok_log_chunk(
    path: Path,
    offset: int,
    session_index: Mapping[str, GrokSessionInfo],
    default_model: str,
    discarding_oversized_line: bool = False,
    maximum_bytes: int | None = None,
) -> GrokLogParseResult:
    """从已确认偏移继续解析 unified.jsonl 中的模型请求用量。"""

    if offset < 0:
        raise ValueError("offset 不能小于 0")
    if maximum_bytes is not None and maximum_bytes <= 0:
        raise ValueError("maximum_bytes 必须大于 0")
    events: list[GrokUsageEvent] = []
    next_offset = offset
    bytes_read = 0
    reached_eof = False
    discarding = discarding_oversized_line
    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            content = (
                handle.read(maximum_bytes)
                if maximum_bytes is not None
                else handle.read()
            )
            bytes_read = len(content)
            reached_physical_eof = maximum_bytes is None or bytes_read < maximum_bytes
            content_offset = 0
            if discarding:
                first_newline = content.find(b"\n")
                if first_newline < 0:
                    return GrokLogParseResult(
                        next_offset=offset + bytes_read,
                        events=(),
                        bytes_read=bytes_read,
                        reached_eof=reached_physical_eof,
                        discarding_oversized_line=True,
                    )
                content_offset = first_newline + 1
                discarding = False
            remaining = content[content_offset:]
            last_newline = remaining.rfind(b"\n")
            if last_newline < 0:
                if reached_physical_eof:
                    next_offset = offset + content_offset
                    reached_eof = True
                    complete_content = b""
                else:
                    next_offset = offset + bytes_read
                    discarding = True
                    complete_content = b""
            else:
                complete_content = remaining[: last_newline + 1]
                next_offset = offset + content_offset + len(complete_content)
                reached_eof = reached_physical_eof
            for raw_line in complete_content.splitlines(keepends=True):
                if _GROK_INFERENCE_DONE not in raw_line:
                    continue
                if len(raw_line) > _MAX_LINE_BYTES:
                    continue
                try:
                    event = json.loads(raw_line)
                except json.JSONDecodeError:
                    continue
                parsed = _usage_event_from_log(
                    event,
                    session_index,
                    default_model,
                )
                if parsed is not None:
                    events.append(parsed)
    except (OSError, UnicodeError):
        return GrokLogParseResult(
            next_offset=offset,
            events=(),
            bytes_read=0,
            reached_eof=False,
            discarding_oversized_line=discarding_oversized_line,
        )
    return GrokLogParseResult(
        next_offset=next_offset,
        events=tuple(events),
        bytes_read=bytes_read,
        reached_eof=reached_eof,
        discarding_oversized_line=discarding,
    )


def read_grok_quota(
    grok_home: Path,
    now: float | None = None,
    *,
    http_get_json: _HttpJsonCaller | None = None,
) -> QuotaSnapshot | None:
    """优先从官方 billing 接口读取 Grok 额度，失败时回溯本地日志。

    接口在本周期一次都没用过（用量为 0）时会省略 ``creditUsagePercent`` 与
    ``productUsage``，只要还带有效的周期（``currentPeriod`` 或
    ``billingPeriodEnd``）就按已用 0% 处理，重置时间取 ``currentPeriod.end``。

    任何网络、凭据或解析问题都不会抛出。使用真实 HTTP 时结果带缓存（成功
    60 秒、失败 15 秒），避免 Dashboard 轮询反复请求接口。token 只用于鉴权，
    不会出现在返回值、日志或异常消息中。不刷新 access token，以免和 Grok CLI
    抢着轮换凭据。
    """

    home = _normalize_path(grok_home)
    moment = time.time() if now is None else now
    use_cache = http_get_json is None
    if use_cache:
        with _quota_cache_lock:
            cached = _quota_cache.get(home)
        if cached is not None:
            cached_at, cached_value = cached
            ttl = (
                _QUOTA_CACHE_SUCCESS_TTL_SECONDS
                if cached_value is not None
                else _QUOTA_CACHE_FAILURE_TTL_SECONDS
            )
            if moment - cached_at < ttl:
                return cached_value
    try:
        snapshot = _fetch_grok_quota(
            home,
            moment,
            http_get_json=http_get_json or _http_get_json,
        )
    except Exception as error:  # noqa: BLE001 - 额度是可选增强，任何意外都不能让监控崩溃
        # 中文注释：预期内的网络、凭据问题在 _fetch 内部已退回日志；走到这里
        # 说明是解析或代码缺陷，必须留痕，否则额度会无声消失。正文只记异常类型和
        # 脱敏后的信息，完整堆栈放在 debug 级别，避免把凭据相关内容写进常规日志。
        _LOGGER.warning(
            "Grok 额度读取出现意外错误，本轮改用本地日志: %s: %s",
            type(error).__name__,
            sanitize_error(error),
        )
        _LOGGER.debug("Grok 额度读取异常堆栈", exc_info=True)
        snapshot = _quota_from_unified_log(home, now=moment)
    if use_cache:
        with _quota_cache_lock:
            _quota_cache[home] = (moment, snapshot)
    return snapshot


def _clear_quota_cache() -> None:
    """清空配额缓存（测试与手动刷新用）。"""

    with _quota_cache_lock:
        _quota_cache.clear()


def _fetch_grok_quota(
    home: Path,
    now: float,
    *,
    http_get_json: _HttpJsonCaller,
) -> QuotaSnapshot | None:
    """先请求 billing 接口，失败或没有凭据时再读 unified.jsonl。"""

    snapshot = _quota_from_billing_api(home, now, http_get_json=http_get_json)
    if snapshot is not None:
        return snapshot
    return _quota_from_unified_log(home, now=now)


def _quota_from_billing_api(
    home: Path,
    now: float,
    *,
    http_get_json: _HttpJsonCaller,
) -> QuotaSnapshot | None:
    """用 auth.json 里的 key/access_token 请求官方额度接口。"""

    token = _read_grok_access_token(home)
    if token is None:
        return None
    status, payload = http_get_json(
        _GROK_BILLING_URL,
        {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
            "User-Agent": _GROK_USER_AGENT,
        },
        _GROK_BILLING_TIMEOUT_SECONDS,
    )
    if status != 200 or payload is None:
        return None
    return _quota_from_api(payload, now)


def _quota_from_unified_log(
    grok_home: Path,
    now: float | None = None,
) -> QuotaSnapshot | None:
    """从 unified.jsonl 向前回溯最近一次 Grok 额度配置。

    ``billing: fetched credits config`` 这条日志只有旧版 Grok CLI 会写；新版 CLI
    不再落盘，只能靠 billing 接口。所以这里只是接口失败时的后备。
    """

    log_path = grok_unified_log(grok_home)
    try:
        handle = log_path.open("rb")
    except OSError:
        return None
    with handle:
        try:
            size = os.fstat(handle.fileno()).st_size
        except OSError:
            return None
        latest, latest_ts = _latest_billing_event(
            handle,
            size,
            now=now,
        )
    if latest is None or latest_ts is None:
        return None
    return _quota_from_billing(latest, latest_ts)


def read_grok_billing_snapshots(
    grok_home: Path,
    *,
    offset: int = 0,
    maximum_bytes: int | None = None,
) -> tuple[tuple[QuotaSnapshot, ...], int]:
    """从 unified.jsonl 的 ``offset`` 起读取新增的 billing 额度快照。

    只消费完整行，返回 ``(快照, 下次偏移)``。半行留到文件继续追加后再解析，
    避免把写到一半的日志当成一次采样。``maximum_bytes`` 用来分块回填，
    避免一次把整份历史日志读进内存。

    中文注释：``billing: fetched credits config`` 日志只有旧版 Grok CLI 会写，
    新版 Grok CLI 不再落盘这条记录，只能靠 billing 接口取额度。
    """

    if offset < 0:
        raise ValueError("offset 不能小于 0")
    if maximum_bytes is not None and maximum_bytes <= 0:
        raise ValueError("maximum_bytes 必须大于 0")
    log_path = grok_unified_log(grok_home)
    try:
        handle = log_path.open("rb")
    except OSError:
        return (), offset
    snapshots: list[QuotaSnapshot] = []
    next_offset = offset
    with handle:
        try:
            size = os.fstat(handle.fileno()).st_size
        except OSError:
            return (), offset
        if offset > size:
            offset = 0
        try:
            handle.seek(offset)
            raw = (
                handle.read(maximum_bytes)
                if maximum_bytes is not None
                else handle.read()
            )
        except OSError:
            return (), offset
    if not raw:
        return (), offset
    usable = raw
    if not raw.endswith(b"\n"):
        last_newline = raw.rfind(b"\n")
        if last_newline < 0:
            return (), offset
        usable = raw[: last_newline + 1]
    next_offset = offset + len(usable)
    for raw_line in usable.splitlines():
        if _GROK_BILLING not in raw_line:
            continue
        try:
            event = json.loads(raw_line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, Mapping):
            continue
        if event.get("msg") != "billing: fetched credits config":
            continue
        ctx = event.get("ctx")
        if not isinstance(ctx, Mapping):
            continue
        timestamp = _event_timestamp(event)
        if timestamp is None:
            continue
        snapshot = _quota_from_billing(ctx, timestamp)
        if snapshot is not None:
            snapshots.append(snapshot)
    return tuple(snapshots), next_offset


def _latest_billing_event(
    handle: Any,
    size: int,
    *,
    now: float | None = None,
) -> tuple[Mapping[str, Any] | None, float | None]:
    """按块从文件尾部向前查找最近一次 billing 事件。

    ``handle`` 必须是二进制只读文件。返回 ``(ctx, timestamp)``；找不到或日志
    超出回溯上限时返回 ``(None, None)``。分块边界上的半行会留到下一块拼接，
    不会因为长行恰好跨块而漏掉事件。

    中文注释：``billing: fetched credits config`` 只有旧版 Grok CLI 会写，
    新版 CLI 不再写这条日志，这个后备在新版上通常读不到东西。
    """

    scan_start = max(0, size - _MAX_BILLING_LOOKBACK_BYTES)
    position = size
    remainder = b""
    latest: Mapping[str, Any] | None = None
    latest_ts: float | None = None
    while position > scan_start and latest is None:
        start = max(scan_start, position - _MAX_BILLING_TAIL_BYTES)
        try:
            handle.seek(start)
            chunk = handle.read(position - start)
        except OSError:
            return None, None
        lines = (chunk + remainder).split(b"\n")
        # 中文注释：start > 0 时第一段可能是半行，留给下一块（更靠前的内容）
        # 拼成完整行后再解析。
        remainder = lines.pop(0) if start > 0 else b""
        for raw_line in reversed(lines):
            if _GROK_BILLING not in raw_line:
                continue
            try:
                event = json.loads(raw_line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, Mapping):
                continue
            if event.get("msg") != "billing: fetched credits config":
                continue
            ctx = event.get("ctx")
            if not isinstance(ctx, Mapping):
                continue
            config = ctx.get("config")
            if not isinstance(config, Mapping):
                continue
            timestamp = _event_timestamp(event) or (
                now if now is not None else time.time()
            )
            if latest_ts is None or timestamp >= latest_ts:
                latest = ctx
                latest_ts = timestamp
        position = start
    return latest, latest_ts


def _quota_from_api(
    payload: Any,
    observed_at: float,
) -> QuotaSnapshot | None:
    """把 billing 接口响应转换成额度窗口，兼容 ``{"config": ...}`` 与直接 config。

    接口在「本周期用量为 0」时会直接省略 ``creditUsagePercent`` 与
    ``productUsage``，只留下周期信息。这种情况下按已用 0% 处理，重置时间取
    ``currentPeriod.end``；没有周期信息时才返回 ``None``，交回日志后备。
    """

    if not isinstance(payload, Mapping):
        return None
    nested = payload.get("config")
    config = nested if isinstance(nested, Mapping) else payload
    snapshot = _quota_from_config(
        config,
        observed_at=observed_at,
        subscription_tier=payload.get("subscriptionTier"),
        source="grok-billing-api",
        freshness="live billing api",
        assume_zero_when_missing=True,
        fallback_period_end=payload.get("billingPeriodEnd"),
    )
    if snapshot is None:
        return None
    window = snapshot.windows[0] if snapshot.windows else None
    if window is None or window.used_percent is None:
        return None
    return snapshot


def _quota_from_billing(
    ctx: Mapping[str, Any],
    observed_at: float,
) -> QuotaSnapshot | None:
    """把 Grok credits 日志配置转换成额度窗口。

    旧版 Grok CLI 写的日志一直带 ``creditUsagePercent``，这里不做「缺失即 0」
    的推断，保持日志后备的原有行为。
    """

    config = ctx.get("config")
    if not isinstance(config, Mapping):
        return None
    return _quota_from_config(
        config,
        observed_at=observed_at,
        subscription_tier=ctx.get("subscriptionTier"),
        source="grok-unified-log",
        freshness="latest billing: fetched credits config",
    )


def _quota_from_config(
    config: Mapping[str, Any],
    *,
    observed_at: float,
    subscription_tier: Any,
    source: str,
    freshness: str,
    assume_zero_when_missing: bool = False,
    fallback_period_end: Any = None,
) -> QuotaSnapshot | None:
    """把一份 credits config 转成额度快照；日志与接口共用。

    ``assume_zero_when_missing`` 只给接口用：Grok billing 接口在本周期用量为 0
    时会省略 ``creditUsagePercent`` 与 ``productUsage``，此时按已用 0% 处理，
    但必须能拿到有效的周期（``currentPeriod.end``、``billingPeriodEnd``），
    否则宁可返回 ``None`` 退回日志，也不凭空编一个 0%。
    ``fallback_period_end`` 用于传入外层 payload 的 ``billingPeriodEnd``。
    缺省为 False 时（日志路径）行为与原来完全一致：不推断 0%，重置时间只认
    ``currentPeriod.end``。
    """

    used_percent = _number(config.get("creditUsagePercent"))
    if used_percent is None:
        used_percent = _product_usage_percent(config.get("productUsage"))
    period = config.get("currentPeriod")
    period_end = None
    period_type = None
    if isinstance(period, Mapping):
        period_end = _timestamp(period.get("end"))
        period_type = _text(period.get("type"))
    if assume_zero_when_missing:
        # 中文注释：接口路径才做「缺失即 0」的推断。没有 currentPeriod 时依次
        # 找 config 与外层 payload 的 billingPeriodEnd 当重置时间。
        if period_end is None:
            period_end = _timestamp(config.get("billingPeriodEnd"))
        if period_end is None:
            period_end = _timestamp(fallback_period_end)
        if used_percent is None and period_end is not None:
            used_percent = 0.0
    window_minutes = 10_080.0 if period_type and "WEEKLY" in period_type else None
    plan = _text(subscription_tier) or _text(config.get("subscriptionTier"))
    window = QuotaWindow(
        limit_id="grok",
        name="weekly",
        used_percent=used_percent,
        window_minutes=window_minutes,
        resets_at=period_end,
    )
    return QuotaSnapshot(
        observed_at=observed_at,
        windows=(window,),
        plan_type=plan,
        source=source,
        raw_limit_ids=("grok",),
        metadata={"freshness": freshness},
    )


def _product_usage_percent(value: Any) -> float | None:
    """``creditUsagePercent`` 缺失时取 ``productUsage[0].usagePercent``。"""

    if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
        if not value:
            return None
        first = value[0]
        if isinstance(first, Mapping):
            return _number(first.get("usagePercent"))
    return None


def _read_grok_access_token(home: Path) -> str | None:
    """从 auth.json 读取鉴权 token；只在函数内部使用，不写入日志或返回值。"""

    auth_path = home / "auth.json"
    try:
        payload = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    chosen = _choose_auth_record(payload)
    if chosen is None:
        return None
    return _text(chosen.get("key")) or _text(chosen.get("access_token"))


def _http_get_json(
    url: str,
    headers: Mapping[str, str],
    timeout: float,
) -> tuple[int, Any]:
    """发起一次 GET 请求并解析 JSON；错误响应返回状态码与空值。"""

    request = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return int(response.status), _read_json_body(response)
    except urllib.error.HTTPError as error:
        return int(error.code), None
    except (urllib.error.URLError, OSError, ValueError):
        return 0, None


def _read_json_body(response: Any) -> Any:
    """读取受限长度的 JSON 响应体。"""

    try:
        raw = response.read(_GROK_MAX_RESPONSE_BYTES)
    except (OSError, ValueError):
        return None
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8", errors="replace"))
    except json.JSONDecodeError:
        return None


def _usage_event_from_log(
    event: Mapping[str, Any],
    session_index: Mapping[str, GrokSessionInfo],
    default_model: str,
) -> GrokUsageEvent | None:
    """从 inference_done 日志提取一次请求的 token 计数。"""

    if event.get("msg") != "shell.turn.inference_done":
        return None
    ctx = event.get("ctx")
    if not isinstance(ctx, Mapping):
        return None
    prompt_tokens = _token_int(ctx.get("prompt_tokens"))
    completion_tokens = _token_int(ctx.get("completion_tokens"))
    if prompt_tokens is None and completion_tokens is None:
        return None
    input_tokens = prompt_tokens or 0
    cached_input = _token_int(ctx.get("cached_prompt_tokens")) or 0
    output_tokens = completion_tokens or 0
    reasoning_tokens = _token_int(ctx.get("reasoning_tokens")) or 0
    if input_tokens == 0 and output_tokens == 0:
        return None
    session_id = _text(event.get("sid"))
    session = session_index.get(session_id or "")
    model = (
        _text(event.get("model"))
        or _text(ctx.get("model"))
        or _text(ctx.get("model_id"))
        or (session.model if session is not None else None)
        or default_model
    )
    project = session.cwd if session is not None else None
    timestamp = _event_timestamp(event)
    if timestamp is None:
        return None
    return GrokUsageEvent(
        timestamp=timestamp,
        model=model,
        project=project,
        input_tokens=input_tokens,
        cached_input_tokens=min(cached_input, input_tokens),
        output_tokens=output_tokens,
        reasoning_output_tokens=min(reasoning_tokens, output_tokens),
        total_tokens=input_tokens + output_tokens,
    )


def _choose_auth_record(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """选择一个用户身份记录，跳过令牌字段。"""

    chosen: Mapping[str, Any] | None = None
    chosen_time = ""
    for value in payload.values():
        if not isinstance(value, Mapping):
            continue
        if _text(value.get("principal_type")) not in {None, "User"}:
            continue
        if _text(value.get("user_id")) is None and _text(
            value.get("principal_id")
        ) is None:
            continue
        created = _text(value.get("create_time")) or ""
        if chosen is None or created >= chosen_time:
            chosen = value
            chosen_time = created
    return chosen


def _model_from_signals(path: Path) -> str | None:
    """在 summary 缺少模型时从 signals.json 读取主模型。"""

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(payload, Mapping):
        return None
    return _text(payload.get("primaryModelId")) or _text(payload.get("primary_model_id"))


def _event_timestamp(event: Mapping[str, Any]) -> float | None:
    """解析 Grok 日志时间戳。"""

    return _timestamp(event.get("ts")) or _timestamp(event.get("timestamp"))


def _timestamp(value: Any) -> float | None:
    """解析 Unix 秒或 ISO 8601 时间。"""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if number > 10_000_000_000:
            return number / 1000
        return number
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        try:
            number = float(stripped)
        except ValueError:
            try:
                parsed = datetime.fromisoformat(stripped.replace("Z", "+00:00"))
            except ValueError:
                return None
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.timestamp()
        return number / 1000 if number > 10_000_000_000 else number
    return None


def _token_int(value: Any) -> int | None:
    """把 token 字段转换为非负整数。"""

    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number < 0:
        return None
    return int(number)


def _number(value: Any) -> float | None:
    """把额度百分比转换为浮点数。"""

    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _text(value: Any) -> str | None:
    """读取非空字符串。"""

    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _normalize_path(path: Path) -> Path:
    """把路径展开为绝对路径。"""

    expanded = path.expanduser()
    try:
        return expanded.resolve()
    except (OSError, RuntimeError):
        return expanded.absolute()
