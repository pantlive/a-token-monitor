"""后台提问索引：限速读取各 agent 会话，只把用户提问写入本地库。"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from ..alert_context.common import (
    AlertContextRoots,
    _Candidate,
    _header_cwd,
    capture_full_user_text,
)
from ..alert_context.grok import _grok_session_cwd
from ..alert_context.lookup import _SOURCES
from ..alert_context.opencode import _opencode_connect
from ..commandcode import read_commandcode_session_info
from ..discovery import JsonlSessionReader
from .search import search_prompts
from .store import PromptStore


_LOGGER = logging.getLogger(__name__)


class PromptIndexer:
    """懒启动的后台索引。搜索只读库，不在请求线程里扫会话文件。"""

    _DEFAULT_READ_BUDGET = 8 * 1024 * 1024
    _DEFAULT_INDEX_BYTES_PER_SEC = 16 * 1024 * 1024
    _INDEX_DUTY_CYCLE = 0.5
    _INDEX_IDLE_RETRY_SECONDS = 1.0
    # 中文注释：同一文件（签名不变）读取或写库失败的最多尝试次数，用完后跳过，
    # 文件再变化时重新计数。
    _MAX_ATTEMPTS = 3

    def __init__(
        self,
        path: Path,
        roots: AlertContextRoots | Callable[[], AlertContextRoots],
        *,
        read_budget_bytes: int = _DEFAULT_READ_BUDGET,
        index_bytes_per_sec: int = _DEFAULT_INDEX_BYTES_PER_SEC,
        refresh_interval: float = 300.0,
        lookback_days: float = 90.0,
        prune: bool = True,
    ) -> None:
        """``prune`` 控制完整扫描后是否删除不再出现的路径。

        索引库由 daemon 与一次性命令共享；一次性命令的扫描范围可能比 daemon
        小，清理会误删其他目录建好的索引，所以只有范围完整的 daemon 才开启。
        """

        if read_budget_bytes <= 0:
            raise ValueError("read_budget_bytes 必须大于 0")
        if index_bytes_per_sec <= 0:
            raise ValueError("index_bytes_per_sec 必须大于 0")
        if refresh_interval <= 0:
            raise ValueError("refresh_interval 必须大于 0")
        self._store = PromptStore(path)
        self._roots = roots
        self.read_budget_bytes = int(read_budget_bytes)
        self.index_bytes_per_sec = int(index_bytes_per_sec)
        self.refresh_interval = float(refresh_interval)
        self.lookback_days = float(lookback_days)
        self.prune = bool(prune)
        # 中文注释：(product, path) → (文件签名, 连续失败次数)。只在内存里。
        self._failures: dict[
            tuple[str, str], tuple[frozenset[tuple[str, tuple[int, int]]], int]
        ] = {}
        self._lock = threading.Lock()
        self._worker_lock = threading.Lock()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._indexing = False
        self._progress: dict[str, Any] = {
            "complete": False,
            "files_seen": 0,
            "files_done": 0,
            "files_total": 0,
            "files_failed": 0,
            "mode": self._store.mode,
            "read_bytes": 0,
            "last_error": None,
        }

    def ensure(self) -> None:
        """启动后台线程。重复调用不会再开一条。"""

        self._ensure_worker()

    def search(
        self,
        *,
        keyword: str | None = None,
        product: str | None = None,
        days: float | int | None = 90,
        cwd: str | None = None,
        limit: int = 50,
        offset: int = 0,
        start_worker: bool = True,
    ) -> dict[str, Any]:
        """返回检索结果。默认只唤醒后台线程，不在调用方线程里建索引。"""

        if start_worker:
            self.ensure()
        return search_prompts(
            self._store,
            keyword=keyword,
            product=product,
            days=days,
            cwd=cwd,
            limit=limit,
            offset=offset,
            indexing=self.progress(),
        )

    def progress(self) -> dict[str, Any]:
        """索引进度的副本。"""

        with self._lock:
            return dict(self._progress)

    def index_once(self) -> dict[str, Any]:
        """扫一轮。已有一轮在跑时直接返回当前进度，避免重叠读盘。"""

        with self._lock:
            if self._indexing:
                return dict(self._progress)
            self._indexing = True
        try:
            return self._index_cycle()
        except Exception as error:  # noqa: BLE001 - 索引失败不能拖垮调用方
            _LOGGER.warning("提问索引失败", exc_info=error)
            return self._fail(error)
        finally:
            with self._lock:
                self._indexing = False

    def close(self) -> None:
        """通知后台线程退出并最多等 2 秒。"""

        self._stop.set()
        with self._worker_lock:
            worker = self._worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2)

    def idle_delay(self, snapshot: Mapping[str, Any], elapsed: float) -> float:
        """按读速上限和占空比计算下一轮等待。完成一轮后改为刷新间隔。"""

        return self._background_delay(
            bool(snapshot.get("complete")),
            int(snapshot.get("read_bytes") or 0),
            elapsed,
            elapsed,
        )

    def _ensure_worker(self) -> None:
        with self._worker_lock:
            self._start_worker()

    def _start_worker(self) -> None:
        if self._worker is not None and self._worker.is_alive():
            return
        self._stop.clear()
        self._worker = threading.Thread(
            target=self._run_background,
            name="prompt-indexer",
            daemon=True,
        )
        self._worker.start()

    def _run_background(self) -> None:
        while not self._stop.is_set():
            started = time.monotonic()
            read_bytes = 0
            complete = True
            try:
                snapshot = self.index_once()
            except Exception:  # noqa: BLE001 - 后台线程不能因一轮失败退出
                _LOGGER.warning("提问索引后台一轮失败", exc_info=True)
                complete = True
            else:
                complete = bool(snapshot.get("complete", True))
                read_bytes = int(snapshot.get("read_bytes") or 0)
            elapsed = max(0.0, time.monotonic() - started)
            delay = self._background_delay(complete, read_bytes, elapsed, elapsed)
            if self._stop.wait(timeout=delay):
                return

    def _background_delay(
        self,
        complete: bool,
        read_bytes: int,
        elapsed: float,
        busy: float,
    ) -> float:
        if complete:
            return self.refresh_interval
        duty = self._INDEX_DUTY_CYCLE
        work = max(0.0, float(elapsed))
        total = max(work, float(busy))
        delay = max(
            0.05,
            read_bytes / self.index_bytes_per_sec - total,
            work * (1.0 - duty) / duty,
        )
        if read_bytes <= 0:
            delay = max(delay, self._INDEX_IDLE_RETRY_SECONDS)
        return delay

    def _index_cycle(self) -> dict[str, Any]:
        roots = self._resolve_roots()
        now = time.time()
        start = 0.0 if self.lookback_days <= 0 else now - self.lookback_days * 86400
        end = now + 60.0
        groups: dict[tuple[str, str], list[_Candidate]] = {}
        listing_failed = False
        for product, source in _SOURCES.items():
            try:
                found = source.candidates(roots, None, start, end)
            except OSError:
                # 中文注释：这一轮看不到该产品的文件。不能把它当成已删除，否则
                # prune 会清掉全部历史提问。
                _LOGGER.warning("提问索引列举 %s 会话失败", product, exc_info=True)
                listing_failed = True
                continue
            for candidate in found:
                key = (product, str(candidate.path))
                groups.setdefault(key, []).append(candidate)
        order = sorted(groups)
        seen = set(order)
        live_sessions = {
            (key[0], _session_key(key[0], candidate))
            for key, group in groups.items()
            for candidate in group
        }
        changed: list[tuple[tuple[str, str], list[_Candidate]]] = []
        unchanged = 0
        # 中文注释：一次连接分批取回全部签名；查询失败时全部当作有变化。
        stored_states: dict[tuple[str, str], dict[str, tuple[int, float]]] | None
        try:
            stored_states = self._store.file_states(order)
        except sqlite3.DatabaseError:
            _LOGGER.warning("提问索引读取文件签名失败", exc_info=True)
            stored_states = None
        for key in order:
            group = groups[key]
            if stored_states is not None and self._unchanged(
                key[0], group, stored_states.get(key, {})
            ):
                unchanged += 1
            else:
                changed.append((key, group))
        files_total = len(order)
        files_done = unchanged
        files_failed = 0
        read_bytes = 0
        complete = not listing_failed
        group_error: str | None = None
        self._failures = {
            key: value for key, value in self._failures.items() if key in seen
        }
        self._publish(
            complete=False,
            files_seen=files_total,
            files_done=files_done,
            files_total=files_total,
            files_failed=0,
            mode=self._store.mode,
            read_bytes=0,
        )
        for key, group in changed:
            if self._stop.is_set():
                complete = False
                break
            if read_bytes > 0 and read_bytes >= self.read_budget_bytes:
                complete = False
                break
            signature = _group_signature(key[0], group)
            previous = self._failures.get(key)
            attempts = previous[1] if previous and previous[0] == signature else 0
            if attempts >= self._MAX_ATTEMPTS:
                # 中文注释：重试次数用完，跳过但仍算作失败；文件变化后再试。
                files_failed += 1
                self._publish(files_failed=files_failed)
                continue
            size = max((int(candidate.size) for candidate in group), default=0)
            error = self._index_group(key[0], key[1], group, start, end)
            read_bytes += size
            if error is None:
                self._failures.pop(key, None)
                files_done += 1
            else:
                attempts += 1
                self._failures[key] = (signature, attempts)
                files_failed += 1
                group_error = error
                if attempts < self._MAX_ATTEMPTS:
                    # 中文注释：还能重试时本轮不算完成，后台按未完成节奏再试。
                    complete = False
            self._publish(
                files_done=files_done,
                files_failed=files_failed,
                read_bytes=read_bytes,
            )
        # 中文注释：只有完整扫描才清理；重试用完的失败路径仍在 seen 里，不会被删。
        if self.prune and complete and not self._stop.is_set():
            try:
                self._store.prune_absent(
                    seen,
                    roots=_prompt_roots(roots),
                    cutoff=start if self.lookback_days > 0 else None,
                    live_sessions=live_sessions,
                )
            except sqlite3.DatabaseError:
                _LOGGER.warning("提问索引清理过期路径失败", exc_info=True)
                complete = False
        if listing_failed:
            last_error: str | None = "OSError"
        elif group_error is not None:
            last_error = group_error
        elif files_failed > 0:
            # 中文注释：本轮只有已用完重试次数的文件，沿用上次记下的错误。
            stored_error = self.progress().get("last_error")
            last_error = stored_error if isinstance(stored_error, str) else "Error"
        elif complete:
            last_error = None
        else:
            stored_error = self.progress().get("last_error")
            last_error = stored_error if isinstance(stored_error, str) else None
        return self._publish(
            complete=complete,
            files_seen=files_total,
            files_done=files_done,
            files_total=files_total,
            files_failed=files_failed,
            mode=self._store.mode,
            read_bytes=read_bytes,
            last_error=last_error,
        )

    def _index_group(
        self,
        product: str,
        path: str,
        group: Sequence[_Candidate],
        start: float,
        end: float,
    ) -> str | None:
        """索引一个路径；成功返回 None，失败返回异常类名（不含路径和内容）。"""

        source = _SOURCES[product]
        sessions: list[tuple[str, int, float]] = []
        prompts: list[tuple[str, str, float, str]] = []
        error: str | None = None
        for candidate in group:
            session_id = _session_key(product, candidate)
            sessions.append((session_id, int(candidate.size), float(candidate.mtime)))
            token = capture_full_user_text.set(True)
            try:
                # 中文注释：直接 extract，不走 _cached_extract，避免全文进 LRU。
                extraction = source.extract(candidate, start, end)
            except OSError as read_error:
                _LOGGER.warning("提问索引读取会话失败", exc_info=True)
                error = type(read_error).__name__
                continue
            finally:
                capture_full_user_text.reset(token)
            if extraction.events is None:
                error = error or "ReadError"
                continue
            if extraction.fallback:
                continue
            cwd = _prompt_cwd(product, candidate)
            for event in extraction.events:
                if event.get("kind") != "user":
                    continue
                text = event.get("text")
                if not isinstance(text, str) or not text.strip():
                    continue
                try:
                    ts = float(event.get("t") or 0.0)
                except (TypeError, ValueError):
                    ts = 0.0
                prompts.append((session_id, cwd, ts, text))
        if error is not None:
            return error
        try:
            self._store.replace_path(product, path, sessions, prompts)
        except sqlite3.DatabaseError as write_error:
            _LOGGER.warning("提问索引写入失败", exc_info=True)
            return type(write_error).__name__
        return None

    def _unchanged(
        self,
        product: str,
        group: Sequence[_Candidate],
        stored: Mapping[str, tuple[int, float]],
    ) -> bool:
        current = dict(_group_signature(product, group))
        stored_signature = {
            session_id: _signature(size, mtime)
            for session_id, (size, mtime) in stored.items()
        }
        return current == stored_signature

    def _resolve_roots(self) -> AlertContextRoots:
        roots = self._roots
        if callable(roots):
            return roots()
        return roots

    def _publish(self, **values: Any) -> dict[str, Any]:
        with self._lock:
            self._progress.update(values)
            return dict(self._progress)

    def _fail(self, error: BaseException) -> dict[str, Any]:
        return self._publish(
            complete=True,
            read_bytes=0,
            last_error=type(error).__name__,
            mode=self._store.mode,
        )


def _prompt_roots(roots: AlertContextRoots) -> tuple[Path, ...]:
    """展开提问索引的扫描根，供 prune 判断路径是否仍属于当前范围。"""

    collected: list[Path] = []
    for value in (
        roots.codex_sessions,
        roots.claude_projects,
        roots.kimi_sessions,
        roots.commandcode_projects,
        roots.grok_sessions,
        roots.dsh_sessions,
        roots.opencode_dbs,
        roots.cursor_projects,
        roots.gemini_homes,
        roots.qwen_homes,
        roots.aider_homes,
    ):
        collected.extend(Path(path).expanduser() for path in value)
    unique: list[Path] = []
    seen: set[str] = set()
    for path in collected:
        key = str(path)
        if key not in seen:
            seen.add(key)
            unique.append(path)
    return tuple(unique)


def _signature(size: int, mtime: float) -> tuple[int, int]:
    """大小用字节，时间用微秒，避免 SQLite REAL 来回之后对不上。"""

    return int(size), int(round(float(mtime) * 1_000_000))


def _group_signature(
    product: str, group: Sequence[_Candidate]
) -> frozenset[tuple[str, tuple[int, int]]]:
    """一个路径下全部会话的 (会话键, 签名)，用于判断是否变化。"""

    return frozenset(
        (
            _session_key(product, candidate),
            _signature(int(candidate.size), float(candidate.mtime)),
        )
        for candidate in group
    )


def _session_key(product: str, candidate: _Candidate) -> str:
    if candidate.session_id:
        return candidate.session_id
    ident = _SOURCES[product].session_id(candidate.path)
    return ident or candidate.path.stem or str(candidate.path)


def _prompt_cwd(product: str, candidate: _Candidate) -> str:
    """事件本身不带项目目录，按各 agent 的会话头补回来。"""

    path = candidate.path
    try:
        if product == "codex":
            metadata = JsonlSessionReader().read_metadata(path)
            if metadata is not None and metadata.cwd:
                return str(metadata.cwd)
        elif product == "command-code":
            info = read_commandcode_session_info(path)
            if info is not None and info.cwd:
                return info.cwd
        elif product == "grok":
            found = _grok_session_cwd(path.parent, path.parent.parent.name)
            if found:
                return found
        elif product == "kimi":
            return _kimi_cwd(path)
        elif product == "opencode":
            return _opencode_cwd(path, candidate.session_id or "")
    except OSError:
        return ""
    return _header_cwd(path) or ""


def _kimi_cwd(path: Path) -> str:
    state_file = path / "state.json" if path.is_dir() else path.parent / "state.json"
    try:
        payload = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return ""
    if not isinstance(payload, Mapping):
        return ""
    cwd = payload.get("cwd")
    return cwd if isinstance(cwd, str) else ""


def _opencode_cwd(path: Path, session_id: str) -> str:
    if not session_id:
        return ""
    try:
        connection = _opencode_connect(path)
    except sqlite3.Error:
        return ""
    try:
        row = connection.execute(
            "SELECT directory FROM session WHERE id = ?",
            (session_id,),
        ).fetchone()
    except sqlite3.Error:
        return ""
    finally:
        connection.close()
    if row is None:
        return ""
    directory = row["directory"]
    return directory if isinstance(directory, str) else ""
