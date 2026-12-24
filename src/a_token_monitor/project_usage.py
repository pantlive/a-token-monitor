"""项目目录占用：发现项目、扫描、分类、预览和按确认删除。

与 ``housekeeping`` 只处理各 agent 的会话文件不同，这里处理项目工作目录里
运行产生的中间结果。扫描必须手动触发，删除必须先预览再确认；Git 跟踪的
文件、``.git``、虚拟环境和密钥配置始终不可删除。
"""

from __future__ import annotations

import json
import logging
import os
import platform
import secrets
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import threading
import time
from contextlib import closing
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from .providers import PROVIDER_SPECS
from .traffic import format_bytes


class ProjectUsageError(RuntimeError):
    """项目占用扫描、预览或删除失败时抛出的异常。"""


# 中文注释：一次扫描最多检查的目录项，防止误把整个盘扫穿；超过后明确
# 标记为未扫完，页面不能把结果当成全集。
_MAX_SCAN_ENTRIES = 1_000_000
_MAX_SCAN_SECONDS = 120.0
# 中文注释：预览令牌有效期。一次性使用，执行删除时立即作废。
_PREVIEW_TOKEN_SECONDS = 600.0
# 中文注释：刚写入的内容不删，避免删掉正在运行的任务输出。
_RECENT_WRITE_SECONDS = 600.0
_MAX_PREVIEW_ITEMS = 2000
_MAX_MARK_ENTRIES = 5000
_MAX_FINGERPRINT_ENTRIES = 50_000
# 中文注释：嵌套候选每个项目最多保留的条数，以及跨项目「可删除分析」的条数。
_MAX_NESTED_ENTRIES = 200
_MAX_CANDIDATES = 50

_STATE_VERSION = 1
_STATE_FILE = "project-usage.json"
_GIT_TIMEOUT = 5.0

_CACHE_NAMES = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".cache",
        ".parcel-cache",
        ".turbo",
        ".tox",
        ".nox",
        ".next",
        ".nuxt",
        "node_modules",
        "coverage",
        "htmlcov",
        ".coverage",
        "bower_components",
        ".yarn",
        ".pnpm-store",
    }
)

_RESULT_NAMES = frozenset(
    {
        "output",
        "outputs",
        "out",
        "runs",
        "run",
        "logs",
        "log",
        "checkpoints",
        "checkpoint",
        "ckpt",
        "results",
        "result",
        "artifacts",
        "artifact",
        "experiments",
        "experiment",
        "wandb",
        "mlruns",
        "tmp",
        "temp",
        "generated",
        "derived",
        "dist",
        "build",
        "target",
    }
)

# 中文注释：非 Git 项目里的构建目录按任务要求归为「不确定」，即使名字
# 看起来可重建也不能自动删除。
_UNCERTAIN_BUILD_NAMES = frozenset({"build", "dist", "target"})

_SECRET_FILE_NAMES = frozenset(
    {
        ".env",
        ".env.local",
        ".npmrc",
        ".pypirc",
        ".netrc",
        "auth.json",
        "credentials",
        "credentials.json",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "secrets.json",
        "secret.json",
    }
)
_SECRET_SUFFIXES = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore")
_VENV_NAMES = frozenset({"venv", ".venv", "env", ".env", "virtualenv"})

_MARKED_REASON = "已标记为中间结果"

_KIND_LABELS = {
    "cache": "可重新生成的缓存",
    "suspected": "疑似运行结果",
    "uncertain": "不确定",
    "protected": "受保护",
}


@dataclass(frozen=True)
class _ProjectRoot:
    """规范化的项目根；属性读取失败时保留路径并标记不可读。"""

    path: Path
    readable: bool


@dataclass(frozen=True)
class _ScanStats:
    """一次目录遍历的统计结果。"""

    bytes: int
    files: int
    last_modified: float
    complete: bool
    direct: tuple[dict[str, Any], ...]
    sensitive: bool
    # 中文注释：被取消或超时打断；读取失败、条目数超限也会使 complete 为 False。
    interrupted: bool = False
    nested: tuple[dict[str, Any], ...] = ()


@dataclass(frozen=True)
class _GitInfo:
    """一个项目的 Git 状态；查询失败时 ``ok`` 为 False，全部只读。"""

    ok: bool
    root: Path | None
    tracked_files: frozenset[str]
    tracked_dirs: frozenset[str]
    ignored: frozenset[str]


@dataclass(frozen=True)
class _PreviewItem:
    path: Path
    size: int
    modified_at: float
    is_dir: bool
    fingerprint: str
    sensitive: bool = False
    latest_modified: float = 0.0


class ProjectUsageManager:
    """发现项目、后台扫描并管理一次性的删除确认令牌。"""

    def __init__(
        self,
        state_dir: Path,
        *,
        housekeeping: Any = None,
        usage_index: Path | None = None,
        logger: logging.Logger | None = None,
        home: Path | None = None,
        scan_extra: bool = True,
    ) -> None:
        self.state_dir = Path(state_dir).expanduser()
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.housekeeping = housekeeping
        self.usage_index = (
            Path(usage_index).expanduser() if usage_index is not None else None
        )
        self.logger = logger or logging.getLogger(__name__)
        self.home = (Path(home) if home is not None else Path.home()).expanduser()
        self.scan_extra = bool(scan_extra)
        self._path = self.state_dir / _STATE_FILE
        self._lock = threading.RLock()
        self._scan_lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._manual: list[str] = []
        self._marks: dict[str, dict[str, Any]] = {}
        self._snapshot: dict[str, Any] = {}
        self._state: dict[str, Any] = {
            "state": "idle",
            "complete": False,
            "cancelable": False,
            "started_at": None,
            "finished_at": None,
            "error": None,
            "projects_total": 0,
            "projects_done": 0,
            "current": None,
        }
        # 中文注释：扫描期间又请求重扫的项目，当前这轮结束后接着扫。
        self._pending: set[str] = set()
        self._tokens: dict[str, dict[str, Any]] = {}
        # 中文注释：Git 根解析要开子进程；项目发现会被页面轮询，按路径缓存
        # 5 分钟，扫描/手动添加时仍按最新目录复核。
        self._root_cache: dict[str, tuple[float, Path | None]] = {}
        self._load_state()

    # ------------------------------------------------------------ 状态持久化

    def _load_state(self) -> None:
        """读取手动项目和标记；损坏时从空状态开始，不影响监控。"""

        try:
            payload = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            return
        if not isinstance(payload, Mapping):
            return
        manual = payload.get("manual_projects")
        if isinstance(manual, list):
            self._manual = [
                str(item) for item in manual if isinstance(item, str) and item
            ][-_MAX_MARK_ENTRIES:]
        marks = payload.get("marks")
        if isinstance(marks, Mapping):
            for key, value in list(marks.items())[-_MAX_MARK_ENTRIES:]:
                if isinstance(key, str) and isinstance(value, Mapping):
                    self._marks[key] = dict(value)

    def _write_state(self) -> None:
        """原子写入状态文件，权限 0600。"""

        payload = {
            "version": _STATE_VERSION,
            "manual_projects": list(self._manual),
            "marks": self._marks,
            "updated_at": time.time(),
        }
        descriptor, temporary = tempfile.mkstemp(
            dir=self.state_dir,
            prefix=".project-usage.",
            suffix=".json",
        )
        temporary_path = Path(temporary)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, indent=2, sort_keys=True)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            try:
                os.chmod(temporary_path, 0o600)
            except OSError:
                pass
            os.replace(temporary_path, self._path)
        finally:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass

    # ------------------------------------------------------------ 项目发现

    def projects(self) -> list[dict[str, Any]]:
        """返回去重、归并到 Git 根的项目列表。"""

        raw: list[tuple[str, str, str]] = []
        if self.housekeeping is not None:
            try:
                for item in self.housekeeping.sessions():
                    project = str(getattr(item, "project", "") or "").strip()
                    if project and project != "未知项目":
                        product = _product_id(getattr(item, "product", None))
                        raw.append((project, "session", product))
            except (OSError, ValueError):
                pass
        for project, product in self._usage_projects():
            raw.append((project, "usage", product))
        for project in self._manual:
            raw.append((project, "manual", ""))
        excluded = self._excluded_dirs()
        entries: dict[str, dict[str, Any]] = {}
        for value, source, product in dict.fromkeys(raw):
            resolved = self._normalize_project(value, excluded)
            if resolved is None:
                continue
            key = str(resolved.path)
            current = entries.get(key)
            if current is None:
                current = entries[key] = {
                    "path": key,
                    "name": resolved.path.name or key,
                    "source": source,
                    "sources": [],
                    "agents": [],
                }
            if not resolved.readable:
                current["complete"] = False
            _merge_values(current["sources"], [source])
            _merge_values(current["agents"], [product] if product else [])
        # 中文注释：子目录归并到 Git 根后，再按路径长度去掉已经被父项目
        # 覆盖的嵌套项目，避免同一个仓库重复统计。
        ordered = sorted(entries.values(), key=lambda item: str(item["path"]))
        kept: list[dict[str, Any]] = []
        for entry in ordered:
            path = Path(str(entry["path"]))
            parent = next(
                (item for item in kept if _is_under(path, Path(str(item["path"])))),
                None,
            )
            if parent is not None:
                # 中文注释：子项目的占用算在父项目里，归属也要一起并入。
                _merge_values(parent["sources"], entry["sources"])
                _merge_values(parent["agents"], entry["agents"])
                if entry.get("complete") is False:
                    parent["complete"] = False
                continue
            kept.append(entry)
        for entry in kept:
            entry["agents"].sort()
        return kept

    def _usage_projects(self) -> list[tuple[str, str]]:
        """从用量索引读取（项目路径, 产品标识）；索引不可用时返回空列表。

        产品来自按文件落盘的账号表；旧索引没有这张表时只返回项目，产品留空。
        """

        if self.usage_index is None or not self.usage_index.is_file():
            return []
        try:
            uri = self.usage_index.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as connection:
                try:
                    rows = connection.execute(
                        "SELECT DISTINCT d.project, a.product FROM ("
                        "SELECT DISTINCT project, path FROM usage_delta "
                        "WHERE project IS NOT NULL AND project <> '') AS d "
                        "LEFT JOIN usage_file_account AS a ON a.path = d.path "
                        "LIMIT 5000"
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = connection.execute(
                        "SELECT DISTINCT project, NULL FROM usage_delta "
                        "WHERE project IS NOT NULL AND project <> '' LIMIT 2000"
                    ).fetchall()
        except (OSError, sqlite3.DatabaseError):
            return []
        return [
            (row[0], _product_id(row[1])) for row in rows if isinstance(row[0], str)
        ]

    def _excluded_dirs(self) -> tuple[Path, ...]:
        """Agent 数据目录、状态目录和归档目录都不允许当项目扫描/删除。"""

        excluded: list[Path] = [self.state_dir]
        housekeeping = self.housekeeping
        if housekeeping is not None:
            try:
                for target in housekeeping.targets:
                    excluded.append(Path(target.path))
            except (OSError, ValueError):
                pass
        return tuple(excluded)

    def _normalize_project(
        self,
        value: str,
        excluded: Sequence[Path],
    ) -> _ProjectRoot | None:
        """规范项目根；确认不存在或不安全时排除，读取失败时保留未完成状态。"""

        text = str(value).strip()
        if not text:
            return None
        path = Path(text).expanduser()
        if not path.is_absolute():
            return None
        absolute = _absolute_path(path)
        directory = _directory_status(path)
        if directory is False:
            return None
        readable = directory is True
        home = self.home
        try:
            if absolute == home or absolute in home.parents:
                return None
            if absolute == Path(absolute.anchor):
                return None
        except OSError:
            return None
        for blocked in excluded:
            try:
                blocked_path = _absolute_path(Path(blocked).expanduser())
                if absolute == blocked_path or _is_under(absolute, blocked_path):
                    return None
                if _is_under(blocked_path, absolute):
                    # 项目根包含 agent 状态目录时也不能整体删除。
                    return None
            except OSError:
                continue
        git_root = None
        if readable:
            try:
                git_root = self._cached_git_root(absolute)
            except OSError:
                readable = False
        if not readable:
            # 中文注释：来源可能是仓库子目录；无法重新解析时沿用已知根，避免
            # 把旧仓库结果丢掉或把子目录当成一个新项目重复计数。
            with self._lock:
                git_root = next(
                    (
                        Path(str(item["path"]))
                        for item in self._snapshot.get("projects", [])
                        if _is_under(absolute, Path(str(item["path"])))
                    ),
                    None,
                )
        if git_root is not None:
            try:
                if git_root == home or git_root in home.parents:
                    return None
                if git_root == Path(git_root.anchor):
                    return None
                for blocked in excluded:
                    blocked_path = _absolute_path(Path(blocked).expanduser())
                    if git_root == blocked_path or _is_under(
                        git_root, blocked_path
                    ):
                        return None
                    if _is_under(blocked_path, git_root):
                        return None
            except OSError:
                return None
        return _ProjectRoot(git_root or absolute, readable)

    def _cached_git_root(self, path: Path) -> Path | None:
        """带 TTL 的 Git 根解析，避免页面轮询反复启动 Git。"""

        now = time.monotonic()
        key = str(path)
        cached = self._root_cache.get(key)
        if cached is not None and now - cached[0] < 300.0:
            return cached[1]
        root = self._git_root(path)
        if len(self._root_cache) > 5000:
            self._root_cache.clear()
        self._root_cache[key] = (now, root)
        return root

    def _git_root(self, path: Path) -> Path | None:
        """返回 Git 根；查询失败返回 None，根目录属性读取失败向上传递。"""

        result = _run_git(["rev-parse", "--show-toplevel"], path)
        if result is None or result.returncode != 0:
            return None
        text = result.stdout.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        root = Path(text).expanduser()
        directory = _directory_status(root)
        if directory is False:
            return None
        if directory is None:
            # 中文注释：Git 已解析到根目录，属性读取失败不能退回来源子目录。
            raise OSError("Git 项目根目录属性读取失败")
        return _absolute_path(root)

    # ---------------------------------------------------------------- 扫描

    def state(self) -> dict[str, Any]:
        """返回当前扫描状态（不触发扫描）。"""

        with self._lock:
            return dict(self._state)

    def snapshot(self) -> dict[str, Any]:
        """返回最近一次扫描结果；尚未扫描时给出空结构。"""

        with self._lock:
            if self._snapshot:
                # 中文注释：「10 分钟内有写入」会随时间失效，读取时重新判断。
                self._refresh_analysis_locked()
                return self._copy_snapshot()
            projects = self.projects()
            return {
                "available": True,
                "state": dict(self._state),
                "projects": [
                    {
                        **entry,
                        "bytes": 0,
                        "files": 0,
                        "last_modified": None,
                        "read_only": False,
                        "entries": [],
                        **_empty_advice(),
                    }
                    for entry in projects
                ],
                "summary": {
                    "bytes": 0,
                    "files": 0,
                    "projects": len(projects),
                    **_empty_advice(),
                },
                "candidates": [],
                "scanned": False,
                "extra": [],
                "wsl": _wsl_info(),
                "stale": True,
            }

    def _copy_snapshot(self) -> dict[str, Any]:
        payload = dict(self._snapshot)
        payload["state"] = dict(self._state)
        payload["projects"] = [
            {**project, "entries": [dict(item) for item in project.get("entries", [])]}
            for project in self._snapshot.get("projects", [])
        ]
        payload["candidates"] = [
            dict(item) for item in self._snapshot.get("candidates", [])
        ]
        return payload

    def start_scan(self, paths: Sequence[str] | None = None) -> dict[str, Any]:
        """启动一次后台扫描；已有扫描在跑时把指定项目排到后面，不另起线程。"""

        with self._scan_lock:
            if (
                self._thread is not None
                and self._thread.is_alive()
                and self._state.get("state") == "running"
            ):
                with self._lock:
                    if paths and self._state.get("state") == "running":
                        self._pending.update(
                            str(Path(str(item)).expanduser()) for item in paths
                        )
                        return self.state()
                if not paths:
                    return self.state()
                # 中文注释：刚好在两次检查之间结束，等线程退出后重新开始。
                self._thread.join()
            self._stop.clear()
            self._root_cache.clear()
            projects = self._select_projects(paths)
            with self._lock:
                self._pending.clear()
                self._state = _running_state(len(projects), bool(paths))
                initial = dict(self._state)
            self._thread = threading.Thread(
                target=self._run_scan,
                args=(projects, bool(paths)),
                name="a-token-monitor-project-usage",
                daemon=True,
            )
            self._thread.start()
        return initial

    def scan(self, paths: Sequence[str] | None = None) -> dict[str, Any]:
        """``start_scan`` 的别名，便于调用方按「扫描」语义使用。"""

        return self.start_scan(paths)

    def cancel(self) -> dict[str, Any]:
        """请求取消正在进行的扫描；扫描线程在下一个目录项响应。"""

        with self._lock:
            if self._state.get("state") == "running":
                self._state["cancelable"] = False
                self._state["current"] = None
        self._stop.set()
        return self.state()

    def _select_projects(self, paths: Sequence[str] | None) -> list[dict[str, Any]]:
        available = self.projects()
        if not paths:
            return available
        wanted = {
            str(Path(str(item)).expanduser()) for item in paths if str(item).strip()
        }
        selected = [
            item for item in available if str(item.get("path")) in wanted
        ]
        if not selected:
            raise ProjectUsageError("指定的项目不在已发现的项目里")
        return selected

    def _run_scan(
        self,
        projects: Sequence[Mapping[str, Any]],
        partial: bool = False,
    ) -> None:
        """后台扫描，直到没有排队的项目。"""

        waiting = self._scan_round(projects, partial)
        while waiting:
            waiting = self._scan_round(waiting, True)

    def _scan_round(
        self,
        projects: Sequence[Mapping[str, Any]],
        partial: bool,
    ) -> list[dict[str, Any]]:
        """扫描一轮并返回排队等待重扫的项目。

        ``partial`` 表示只重扫指定项目，其余结果原样保留。
        """

        started = time.monotonic()
        scanned: list[dict[str, Any]] = []
        complete = True
        error: str | None = None
        try:
            for index, project in enumerate(projects):
                if self._stop.is_set():
                    complete = False
                    break
                with self._lock:
                    self._state["current"] = str(project.get("path") or "")
                try:
                    result = self._scan_project(project, started)
                    scanned.append(result)
                    if not result.get("complete", True):
                        complete = False
                except Exception as failure:  # noqa: BLE001 - 单个项目失败不中断其余项目
                    self.logger.warning("项目占用扫描失败", exc_info=True)
                    complete = False
                    error = f"{type(failure).__name__}: {failure}"
                    scanned.append(
                        {
                            **dict(project),
                            "bytes": 0,
                            "files": 0,
                            "last_modified": None,
                            "read_only": True,
                            "complete": False,
                            "failed": True,
                            "error": str(failure),
                            "entries": [],
                        }
                    )
                with self._lock:
                    self._state["projects_done"] = index + 1
            extra = (
                self._extra_locations()
                if self.scan_extra and not partial and not self._stop.is_set()
                else []
            )
            if any(not item.get("complete", True) for item in extra):
                complete = False
            if self._stop.is_set():
                complete = False
        except Exception as failure:  # noqa: BLE001 - 后台扫描必须正常结束
            self.logger.exception("项目占用扫描失败")
            complete = False
            error = f"{type(failure).__name__}: {failure}"
            extra = []
        available = self._available_projects()
        with self._lock:
            cancelled = self._stop.is_set()
            previous = self._snapshot
            if partial or cancelled:
                extra = previous.get("extra", [])
            else:
                # 中文注释：其他位置与项目共用保留规则，读不了时不能用零覆盖旧大小。
                old_extra = {
                    str(item.get("path")): item for item in previous.get("extra", [])
                }
                extra = [
                    _merge_scan_result(old_extra.get(str(item.get("path"))), item)
                    for item in extra
                ]
            merged_projects = _merge_projects(
                previous.get("projects", []),
                scanned,
                selected=projects,
                available=available,
                partial=partial,
            )
            if any(
                item.get("outdated") or item.get("complete") is False
                for item in merged_projects
            ):
                complete = False
            self._snapshot = {
                "available": True,
                "projects": merged_projects,
                "extra": extra,
                "wsl": _wsl_info(),
                "scanned": True,
                "stale": False,
            }
            self._refresh_analysis_locked()
            self._state = {
                "state": "cancelled" if cancelled else ("done" if complete else "partial"),
                "complete": bool(complete and not cancelled),
                "cancelable": False,
                "started_at": self._state.get("started_at"),
                "finished_at": time.time(),
                "error": error,
                "projects_total": len(projects),
                "projects_done": len(scanned),
                "current": None,
                "partial_scan": partial,
            }
            # 中文注释：局部重扫只作废被重扫项目的预览，其他项目的结果没有变。
            rescanned = {str(item.get("path")) for item in projects}
            for token, record in list(self._tokens.items()):
                if not partial or record.get("project") in rescanned:
                    self._tokens.pop(token, None)
            waiting = [
                item
                for item in available
                if not cancelled and str(item.get("path")) in self._pending
            ]
            self._pending.clear()
            if waiting:
                self._state = _running_state(len(waiting), True)
            return waiting

    def _available_projects(self) -> list[dict[str, Any]]:
        """扫描收尾时的项目列表；读取失败不影响已扫描的结果。"""

        try:
            return self.projects()
        except (OSError, ValueError):
            self.logger.warning("项目列表读取失败", exc_info=True)
            return []

    def _scan_project(
        self,
        project: Mapping[str, Any],
        started: float,
    ) -> dict[str, Any]:
        if project.get("complete") is False:
            # 中文注释：发现阶段已读失败，本轮必须保留旧快照；即使后续属性
            # 偶然读成功，也不能把这一轮误报为完整扫描。
            return {
                **dict(project),
                "bytes": 0,
                "files": 0,
                "last_modified": None,
                "read_only": True,
                "complete": False,
                "entries": [],
            }
        root = Path(str(project["path"]))
        nested_names = _CACHE_NAMES
        git_marker = root / ".git"
        if git_marker.exists() or git_marker.is_symlink():
            nested_names = _CACHE_NAMES | _RESULT_NAMES
        stats = _scan_tree(
            root,
            deadline=started + _MAX_SCAN_SECONDS,
            stop=self._stop,
            nested_names=nested_names,
        )
        git = _git_info(
            root,
            [Path(str(child["path"])) for child in stats.direct],
        )
        read_only = not git.ok
        marks = self._marks
        entries: list[dict[str, Any]] = []
        for child in stats.direct:
            path = Path(str(child["path"]))
            try:
                relative = path.relative_to(root).as_posix()
            except ValueError:
                relative = ""
            tracked = bool(
                relative
                and (
                    relative in git.tracked_files
                    or relative in git.tracked_dirs
                )
            )
            ignored = bool(relative and relative in git.ignored)
            kind, reason = _classify(
                root,
                path,
                is_dir=bool(child["is_dir"]),
                sensitive=bool(child.get("sensitive")),
                git=git,
            )
            marked = str(path) in marks
            if kind == "uncertain" and marked and not read_only:
                kind, reason = "suspected", _MARKED_REASON
            if read_only:
                kind = "protected"
                reason = "Git 查询失败，整个仓库只读"
            deletable = kind in {"cache", "suspected"} and not read_only
            entries.append(
                _entry_payload(
                    child,
                    relative=relative,
                    kind=kind,
                    reason=reason,
                    deletable=deletable,
                    tracked=tracked,
                    ignored=ignored,
                    marked=marked,
                    nested=False,
                )
            )
        nested, nested_total = self._nested_entries(root, stats.nested, entries, git)
        entries.extend(nested)
        entries.sort(key=lambda item: (-int(item["bytes"]), str(item["name"])))
        return {
            **dict(project),
            "bytes": stats.bytes,
            "files": stats.files,
            "last_modified": stats.last_modified or None,
            "modified_at": stats.last_modified or None,
            "read_only": read_only,
            "complete": stats.complete,
            "interrupted": stats.interrupted,
            "nested_total": nested_total,
            "nested_truncated": nested_total > len(nested),
            "git": {
                "ok": git.ok,
                "root": str(git.root) if git.root is not None else None,
            },
            "entries": entries,
        }

    def _nested_entries(
        self,
        root: Path,
        found: Sequence[Mapping[str, Any]],
        direct: Sequence[Mapping[str, Any]],
        git: _GitInfo,
    ) -> tuple[list[dict[str, Any]], int]:
        """把遍历时收集的嵌套候选分类成条目，返回（保留的条目, 总数）。

        父条目本身可删时不再列内部候选；靠标记才可删的父条目例外，取消标记后
        内部候选还要能恢复，由 ``covered`` 标出避免重复计数。
        """

        if not git.ok or not found:
            return [], 0
        covered = {
            str(entry["name"])
            for entry in direct
            if entry["deletable"] and entry["reason"] != _MARKED_REASON
        }
        candidates = [
            item
            for item in found
            if Path(str(item["path"])).relative_to(root).parts[0] not in covered
        ]
        if git.root is not None:
            ignored = _ignored_paths(
                root, [Path(str(item["path"])) for item in candidates]
            )
            if ignored is None:
                # 中文注释：忽略状态查不到时放弃嵌套候选，不影响直接子项。
                return [], 0
            git = replace(git, ignored=git.ignored | ignored)
        entries: list[dict[str, Any]] = []
        deletable_paths: set[str] = set()
        # 中文注释：父目录先于子目录处理，可删的外层候选会盖住内层候选。
        for item in sorted(candidates, key=lambda value: len(str(value["path"]))):
            path = Path(str(item["path"]))
            relative = path.relative_to(root).as_posix()
            if _has_ancestor(relative, deletable_paths):
                continue
            if _nested_blocked(root, path, git) is not None:
                continue
            kind, reason = _classify_nested(
                root, path, sensitive=bool(item["sensitive"]), git=git
            )
            deletable = kind in {"cache", "suspected"}
            if deletable:
                deletable_paths.add(relative)
            entries.append(
                _entry_payload(
                    item,
                    relative=relative,
                    kind=kind,
                    reason=reason,
                    deletable=deletable,
                    tracked=False,
                    ignored=relative in git.ignored,
                    marked=False,
                    nested=True,
                )
            )
        entries.sort(key=lambda item: (-int(item["bytes"]), str(item["path"])))
        return entries[:_MAX_NESTED_ENTRIES], len(entries)

    def _extra_locations(self) -> list[dict[str, Any]]:
        """``/tmp`` 和 ``~/.cache`` 只展示大小，不提供删除。"""

        candidates = [
            ("临时目录", Path(tempfile.gettempdir())),
            ("用户缓存", self.home / ".cache"),
        ]
        records: list[dict[str, Any]] = []
        seen: set[str] = set()
        for label, path in candidates:
            key = str(path)
            if key in seen:
                continue
            directory = _directory_status(path, follow_symlinks=True)
            if directory is False:
                continue
            seen.add(key)
            stats = _scan_tree(
                path,
                deadline=time.monotonic() + 30.0,
                stop=self._stop,
            )
            records.append(
                {
                    "label": label,
                    "path": key,
                    "bytes": stats.bytes,
                    "files": stats.files,
                    "deletable": False,
                    "reason": "只显示大小，不在此处删除",
                    "complete": stats.complete and directory is True,
                }
            )
        return records

    # ------------------------------------------------------------ 手动项目/标记

    def add_project(self, value: str) -> list[dict[str, Any]]:
        """手动添加项目；路径必须是绝对路径且存在。"""

        text = str(value or "").strip()
        if not text:
            raise ProjectUsageError("项目路径不能为空")
        path = Path(text).expanduser()
        if not path.is_absolute():
            raise ProjectUsageError("项目路径必须是绝对路径")
        self._root_cache.pop(str(_absolute_path(path)), None)
        resolved = self._normalize_project(str(path), self._excluded_dirs())
        if resolved is None or not resolved.readable:
            raise ProjectUsageError("该项目不存在、是符号链接，或位于禁止扫描的目录")
        with self._lock:
            if str(resolved.path) not in self._manual:
                self._manual.append(str(resolved.path))
                self._manual = self._manual[-_MAX_MARK_ENTRIES:]
                self._write_state()
        return self.projects()

    def remove_project(self, value: str) -> list[dict[str, Any]]:
        """移除手动添加的项目；来源项目仍会自动发现。"""

        text = str(Path(str(value)).expanduser())
        with self._lock:
            self._manual = [item for item in self._manual if item != text]
            self._write_state()
        return self.projects()

    def mark(self, project: str, path: str, *, unmark: bool = False) -> dict[str, Any]:
        """把「不确定」目录标记/取消标记为中间结果；受保护内容拒绝。"""

        root = self._known_project(project)
        target = self._direct_child(root, path)
        if unmark:
            with self._lock:
                self._marks.pop(str(target), None)
                self._write_state()
                entry = self._entry_locked(target)
                if (
                    entry is not None
                    and entry.get("kind") == "suspected"
                    and entry.get("reason") == _MARKED_REASON
                ):
                    entry["kind"] = "uncertain"
                    entry["kind_label"] = _KIND_LABELS["uncertain"]
                    entry["deletable"] = False
                    entry["reason"] = "未确认用途"
                self._refresh_analysis_locked()
            return {"ok": True, "path": str(target), "marked": False, "entry": entry}
        entry = self._entry_for(target)
        if entry is None:
            raise ProjectUsageError("请先扫描项目，再标记目录")
        if entry.get("nested"):
            raise ProjectUsageError("嵌套目录不需要标记")
        if entry["kind"] == "protected":
            raise ProjectUsageError("受保护的内容不能标记为可删除")
        with self._lock:
            self._marks[str(target)] = {
                "path": str(target),
                "marked_at": time.time(),
            }
            self._write_state()
            entry = self._entry_locked(target)
            if entry is not None and entry.get("kind") == "uncertain":
                entry["kind"] = "suspected"
                entry["kind_label"] = _KIND_LABELS["suspected"]
                entry["deletable"] = True
                entry["reason"] = _MARKED_REASON
            self._refresh_analysis_locked()
        return {"ok": True, "path": str(target), "marked": True, "entry": entry}

    # ---------------------------------------------------------------- 预览

    def preview(
        self,
        project: str,
        path: str,
        *,
        mode: str = "older_than",
        days: int = 30,
        keep: int = 5,
        whole: bool = False,
    ) -> dict[str, Any]:
        """预览一个结果目录的直接子项；不自动勾选任何一项。

        ``whole`` 为 True 时把目录本身作为唯一候选，用于整目录预览后删除。
        """

        root = self._known_project(project)
        target = self._direct_child(root, path)
        entry = self._entry_for(target)
        if entry is None:
            raise ProjectUsageError("请先扫描项目，再预览可删除内容")
        if not entry.get("deletable"):
            raise ProjectUsageError("该目录不属于可删除的缓存或运行结果")
        if mode not in {"older_than", "keep_latest"}:
            raise ProjectUsageError("未知的筛选方式")
        now = time.time()
        if whole:
            candidates = [_preview_item(target)]
        elif target.is_dir():
            candidates = _preview_children(target, mode=mode, days=days, keep=keep, now=now)
        else:
            candidates = [
                _preview_item(target)
            ] if _matches_filter(target, mode=mode, days=days, keep=keep, now=now) else []
        if not candidates:
            return {
                "ok": True,
                "project": str(root),
                "path": str(target),
                "mode": mode,
                "days": days,
                "keep": keep,
                "items": [],
                "candidates": [],
                "bytes": 0,
                "token": None,
                "expires_at": None,
            }
        items = [_preview_payload(item) for item in candidates]
        for item in items:
            item["selected"] = False
        token = secrets.token_urlsafe(24)
        expires_at = time.time() + _PREVIEW_TOKEN_SECONDS
        with self._lock:
            if len(self._tokens) >= 64:
                oldest = min(
                    self._tokens,
                    key=lambda item: float(
                        self._tokens[item].get("created_at") or 0.0
                    ),
                )
                self._tokens.pop(oldest, None)
            self._tokens[token] = {
                "project": str(root),
                "path": str(target),
                "parent_kind": str(entry.get("kind") or ""),
                "nested": bool(entry.get("nested")),
                "whole": bool(whole),
                "items": {str(item.path): item for item in candidates},
                "created_at": time.time(),
                "expires_at": expires_at,
            }
        return {
            "ok": True,
            "project": str(root),
            "path": str(target),
            "mode": mode,
            "days": days,
            "keep": keep,
            "whole": bool(whole),
            "items": items,
            "candidates": [str(item.path) for item in candidates],
            "bytes": sum(item.size for item in candidates),
            "token": token,
            "expires_at": expires_at,
        }

    def delete(
        self,
        token: str,
        *,
        items: Sequence[str] | None = None,
        confirm: bool = False,
    ) -> dict[str, Any]:
        """执行一次已预览的删除；令牌一次性使用，执行前重新校验。"""

        if confirm is not True:
            raise ProjectUsageError("删除需要显式确认")
        if items is not None and not isinstance(items, (list, tuple)):
            raise ProjectUsageError("items 必须是路径数组")
        with self._lock:
            record = self._tokens.pop(str(token or ""), None)
        if record is None:
            raise ProjectUsageError("预览令牌无效或已使用，请重新预览")
        if float(record.get("expires_at") or 0) < time.time():
            raise ProjectUsageError("预览令牌已过期，请重新预览")
        root = Path(str(record["project"]))
        parent = Path(str(record["path"]))
        parent_kind = str(record.get("parent_kind") or "")
        whole = bool(record.get("whole"))
        nested = bool(record.get("nested"))
        allowed: Mapping[str, _PreviewItem] = record["items"]
        git = _git_info(root, [parent])
        known_projects = {str(item.get("path")) for item in self.projects()}
        # 中文注释：父目录本身也要重新分类。例如预览后新增了 .env 或 Git
        # 跟踪文件，父目录会变成受保护，不能再按旧的「疑似结果」删除子项。
        if parent.is_dir():
            try:
                parent_stats = _scan_tree(
                    parent,
                    deadline=time.monotonic() + 30.0,
                    stop=threading.Event(),
                )
                parent_sensitive = parent_stats.sensitive or _is_sensitive_name(
                    parent.name
                )
                if nested:
                    parent_kind_now, _ = _classify_nested(
                        root, parent, sensitive=parent_sensitive, git=git
                    )
                else:
                    parent_kind_now, _ = _classify(
                        root,
                        parent,
                        is_dir=True,
                        sensitive=parent_sensitive,
                        git=git,
                    )
                if (
                    parent_kind_now == "uncertain"
                    and parent_kind == "suspected"
                    and str(parent) in self._marks
                ):
                    # 中文注释：用户标记过的非 Git 构建目录重新分类为疑似
                    # 运行结果；受保护内容不会被这个覆盖。
                    parent_kind_now = "suspected"
            except OSError:
                parent_kind_now = "protected"
            parent_ok = (
                parent_stats.complete
                and parent_kind_now == parent_kind
                and parent_kind in {"cache", "suspected"}
            )
        else:
            parent_ok = parent_kind in {"cache", "suspected"}
        selected = (
            [str(item) for item in items]
            if items is not None
            else list(allowed)
        )
        if not selected:
            raise ProjectUsageError("没有选择要删除的内容")
        unknown = [item for item in selected if item not in allowed]
        if unknown:
            raise ProjectUsageError("选择的路径不在本次预览范围内，请重新预览")
        now = time.time()
        open_files = _open_files() if os.name == "posix" else set()
        deleted: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        freed = 0
        for raw in selected:
            item = allowed[raw]
            path = Path(raw)
            reason = self._delete_precheck(
                root,
                parent,
                path,
                item,
                now,
                open_files,
                parent_kind,
                git,
                whole,
                known_projects,
                parent_ok,
            )
            if reason is not None:
                skipped.append({"path": raw, "reason": reason})
                continue
            try:
                if path.is_dir():
                    shutil.rmtree(path)
                else:
                    path.unlink()
            except OSError as error:
                failed.append({"path": raw, "error": str(error)})
                continue
            freed += item.size
            deleted.append({"path": raw, "bytes": item.size})
        with self._lock:
            self._snapshot["stale"] = True
        return {
            "ok": True,
            "deleted": deleted,
            "deleted_count": len(deleted),
            "count": len(deleted),
            "bytes": freed,
            "freed_bytes": freed,
            "skipped": skipped,
            "failed": failed,
        }

    def _delete_precheck(
        self,
        root: Path,
        parent: Path,
        path: Path,
        item: _PreviewItem,
        now: float,
        open_files: set[str],
        parent_kind: str,
        git: _GitInfo,
        whole: bool,
        known_projects: set[str],
        parent_ok: bool,
    ) -> str | None:
        """执行前复查归属、符号链接、分类、指纹和占用状态。"""

        if not _is_under(path, root) or path == root:
            return "路径已不属于该项目"
        try:
            if root.is_symlink() or not root.is_dir():
                return "项目路径已不可用"
            if str(root) not in known_projects:
                return "项目已不在可扫描列表"
        except OSError:
            return "项目路径已不可用"
        if path.parent != parent and not (whole and path == parent):
            return "路径已不在预览目录下"
        if _has_symlink_component(root, path):
            return "路径包含符号链接"
        try:
            info = path.lstat()
        except OSError:
            return "路径已不存在"
        if stat.S_ISLNK(info.st_mode):
            return "路径已变成符号链接"
        latest = max(float(info.st_mtime), float(item.latest_modified or 0.0))
        if time.time() - latest < _RECENT_WRITE_SECONDS:
            return "最近 10 分钟内仍在写入"
        if any(
            target == str(path) or target.startswith(str(path) + os.sep)
            for target in open_files
        ):
            return "有进程正在使用该路径"
        if _directory_fingerprint(path) != item.fingerprint:
            return "目录内容已变化，请重新预览"
        if item.is_dir and _tree_crosses_filesystem(path):
            return "目录包含其他文件系统，已跳过"
        parent_entry = self._entry_for(parent)
        if (
            parent_entry is None
            or not parent_entry.get("deletable")
            or str(parent_entry.get("kind")) != parent_kind
        ):
            return "分类已变化，当前不可删除"
        if not parent_ok:
            return "父目录分类已变化，请重新预览"
        if not git.ok:
            return "Git 查询失败，整个仓库只读"
        kind, _reason = _classify(
            root,
            path,
            is_dir=item.is_dir,
            sensitive=item.sensitive,
            git=git,
        )
        if kind == "protected":
            return "内容受保护，不可删除"
        if parent_kind not in {"cache", "suspected"}:
            return "分类已变化，当前不可删除"
        return None

    # ---------------------------------------------------------------- 辅助

    def _known_project(self, project: str) -> Path:
        text = str(Path(str(project)).expanduser())
        for entry in self.projects():
            if str(entry["path"]) == text:
                return Path(text)
        raise ProjectUsageError("项目不在已发现的列表里，请先扫描")

    def _direct_child(self, root: Path, path: str) -> Path:
        target = Path(str(path)).expanduser()
        try:
            target = _absolute_path(target)
        except OSError as error:
            raise ProjectUsageError("路径不可用") from error
        if target == root or (
            target.parent != root and not self._is_nested_entry(root, target)
        ):
            raise ProjectUsageError(
                "只能处理项目根目录下的直接子项或扫描列出的嵌套目录"
            )
        if _has_symlink_component(root, target):
            raise ProjectUsageError("路径包含符号链接")
        return target

    def _is_nested_entry(self, root: Path, target: Path) -> bool:
        """目标是否是当前快照里该项目的嵌套条目；请求里的路径不可信。"""

        with self._lock:
            return any(
                entry.get("nested") and str(entry.get("path")) == str(target)
                for project in self._snapshot.get("projects", [])
                if str(project.get("path")) == str(root)
                for entry in project.get("entries", [])
            )

    def _entry_for(self, path: Path) -> dict[str, Any] | None:
        with self._lock:
            return self._entry_locked(path)

    def _refresh_analysis_locked(self) -> None:
        """重新计算建议、汇总和跨项目候选，不触发新的扫描。"""

        projects = self._snapshot.get("projects")
        if isinstance(projects, list):
            now = time.time()
            for project in projects:
                _advise_project(project, now)
            self._snapshot["summary"] = _summarize(projects)
            self._snapshot["candidates"] = _candidates(projects)

    def _entry_locked(self, path: Path) -> dict[str, Any] | None:
        for project in self._snapshot.get("projects", []):
            for entry in project.get("entries", []):
                if str(entry.get("path")) == str(path):
                    return entry
        return None


# ------------------------------------------------------------------ 扫描实现


def _scan_tree(
    root: Path,
    *,
    deadline: float,
    stop: threading.Event,
    nested_names: frozenset[str] = frozenset(),
) -> _ScanStats:
    """不跟随符号链接、不跨文件系统地统计实际占盘，并对硬链接去重。

    ``nested_names`` 非空时顺带收集深度不小于 2 的同名目录，避免二次遍历。
    缓存目录内部不再收集；结果目录可能只是同名源码目录，内部继续收集，由
    调用方分类后再决定保留哪一层。
    """

    try:
        root_info = root.lstat()
    except OSError:
        return _ScanStats(0, 0, 0.0, False, (), False)
    if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
        return _ScanStats(0, 0, 0.0, False, (), False)
    device = root_info.st_dev
    direct: dict[str, dict[str, Any]] = {}
    seen_inodes: set[tuple[int, int]] = set()
    total = 0
    files = 0
    last_modified = 0.0
    entries_seen = 0
    complete = True
    sensitive = False
    interrupted = False
    nested: list[dict[str, Any]] = []
    # 中文注释：每项为（目录, 所属直接子项, 所在的嵌套候选链, 是否继续收集候选）。
    stack: list[tuple[Path, str | None, tuple[dict[str, Any], ...], bool]] = [
        (root, None, (), bool(nested_names))
    ]

    def mark_incomplete(top: str | None, chain: tuple[dict[str, Any], ...]) -> None:
        if top is not None:
            direct[top]["complete"] = False
        for record in chain:
            record["complete"] = False

    while stack:
        if stop.is_set() or time.monotonic() > deadline:
            complete = False
            interrupted = True
            for _, pending_top, pending_chain, _ in stack:
                mark_incomplete(pending_top, pending_chain)
            break
        current, top, chain, collect = stack.pop()
        try:
            children = list(os.scandir(current))
        except OSError:
            complete = False
            mark_incomplete(top, chain)
            continue
        if collect and top is not None:
            names = {child.name.lower() for child in children}
            if ".git" in names or "pyvenv.cfg" in names:
                # 中文注释：子仓库和虚拟环境内部不收集候选；子仓库里的路径传给
                # 外层仓库的 check-ignore 会直接报错。
                collect = False
                if chain and chain[-1]["path"] == str(current):
                    chain[-1]["boundary"] = True
        for child in children:
            entries_seen += 1
            if entries_seen > _MAX_SCAN_ENTRIES:
                complete = False
                mark_incomplete(top, chain)
                for _, pending_top, pending_chain, _ in stack:
                    mark_incomplete(pending_top, pending_chain)
                stack.clear()
                break
            try:
                if child.is_symlink():
                    continue
                info = child.stat(follow_symlinks=False)
            except OSError:
                complete = False
                mark_incomplete(top, chain)
                continue
            name = child.name
            key = top or name
            bucket = direct.get(key)
            if bucket is None:
                bucket = {
                    "path": child.path if top is None else str(root / key),
                    "name": key,
                    "is_dir": bool(top is None and stat.S_ISDIR(info.st_mode)),
                    "bytes": 0,
                    "files": 0,
                    "last_modified": (
                        float(info.st_mtime) if top is None else 0.0
                    ),
                    "sensitive": False,
                    "complete": True,
                }
                direct[key] = bucket
            if _is_sensitive_name(name):
                bucket["sensitive"] = True
                sensitive = True
                for record in chain:
                    record["sensitive"] = True
            # 中文注释：目录项的新增和删除可能只更新目录时间，空目录也算近期写入。
            last_modified = max(last_modified, float(info.st_mtime))
            for record in (bucket, *chain):
                record["last_modified"] = max(
                    float(record["last_modified"]), float(info.st_mtime)
                )
            if stat.S_ISDIR(info.st_mode):
                if info.st_dev != device:
                    continue
                lowered = name.lower()
                child_chain = chain
                child_collect = (
                    collect
                    and lowered != ".git"
                    and lowered not in _VENV_NAMES
                    and lowered not in _CACHE_NAMES
                )
                if collect and top is not None and lowered in nested_names:
                    record = {
                        "path": child.path,
                        "name": name,
                        "is_dir": True,
                        "bytes": 0,
                        "files": 0,
                        "last_modified": float(info.st_mtime),
                        "sensitive": False,
                        "complete": True,
                        "boundary": False,
                    }
                    nested.append(record)
                    child_chain = (*chain, record)
                stack.append((Path(child.path), key, child_chain, child_collect))
                continue
            if not stat.S_ISREG(info.st_mode):
                continue
            actual = _actual_size(info)
            if info.st_nlink > 1:
                inode = (info.st_dev, info.st_ino)
                if inode in seen_inodes:
                    actual = 0
                else:
                    seen_inodes.add(inode)
            total += actual
            files += 1
            for record in (bucket, *chain):
                record["bytes"] += actual
                record["files"] += 1
                record["last_modified"] = max(
                    float(record["last_modified"]), float(info.st_mtime)
                )
            last_modified = max(last_modified, float(info.st_mtime))
    return _ScanStats(
        bytes=total,
        files=files,
        last_modified=last_modified,
        complete=complete,
        direct=tuple(direct.values()),
        sensitive=sensitive,
        interrupted=interrupted,
        nested=tuple(item for item in nested if not item["boundary"]),
    )


def _actual_size(info: os.stat_result) -> int:
    """优先按实际分配块统计；Windows 没有 st_blocks 时退回标称大小。"""

    blocks = getattr(info, "st_blocks", None)
    if isinstance(blocks, int) and blocks >= 0:
        return int(blocks) * 512
    return int(info.st_size)


def _is_sensitive_name(name: str) -> bool:
    lowered = name.lower()
    if lowered in {".git", "pyvenv.cfg"}:
        return True
    if lowered in _SECRET_FILE_NAMES or lowered in _VENV_NAMES:
        return True
    if lowered.startswith(".env"):
        return True
    return lowered.endswith(_SECRET_SUFFIXES)


def _git_info(root: Path, candidates: Sequence[Path] = ()) -> _GitInfo:
    """读取 Git 跟踪和忽略状态；查询失败让项目只读，非 Git 项目照常分类。"""

    probe = _run_git(["rev-parse", "--is-inside-work-tree"], root)
    if probe is None:
        return _GitInfo(False, None, frozenset(), frozenset(), frozenset())
    if probe.returncode != 0:
        # 中文注释：只有明确「不是 Git 仓库」才按非 Git 项目继续分类；
        # 权限、所有权等查询失败仍然整仓只读，避免误删跟踪文件。
        stderr = probe.stderr.decode("utf-8", errors="replace").lower()
        if "not a git repository" in stderr:
            return _GitInfo(True, None, frozenset(), frozenset(), frozenset())
        return _GitInfo(False, None, frozenset(), frozenset(), frozenset())
    if probe.stdout.strip() not in {b"true", b"1"}:
        # 中文注释：裸仓库或无法确认工作树时不做删除，按只读处理。
        return _GitInfo(False, None, frozenset(), frozenset(), frozenset())
    tracked_result = _run_git(["ls-files", "-z"], root)
    ignored = _ignored_paths(root, candidates)
    if tracked_result is None or tracked_result.returncode != 0:
        return _GitInfo(False, None, frozenset(), frozenset(), frozenset())
    tracked_files: set[str] = set()
    tracked_dirs: set[str] = set()
    for raw in tracked_result.stdout.split(b"\x00"):
        if not raw:
            continue
        text = raw.decode("utf-8", errors="replace").replace("\\", "/")
        tracked_files.add(text)
        parts = text.split("/")
        for index in range(1, len(parts)):
            tracked_dirs.add("/".join(parts[:index]))
    if ignored is None:
        # check-ignore 自身失败（超时、版本差异）时不确定忽略状态，宁可只读。
        return _GitInfo(False, None, frozenset(), frozenset(), frozenset())
    return _GitInfo(
        True,
        root,
        frozenset(tracked_files),
        frozenset(tracked_dirs),
        ignored,
    )


def _ignored_paths(root: Path, candidates: Sequence[Path]) -> frozenset[str] | None:
    """返回被 Git 忽略的相对路径集合；查询失败返回 None。"""

    if not candidates:
        return frozenset()
    result = _run_git(
        ["check-ignore", "-z", "--stdin"],
        root,
        stdin=b"".join(_relative_bytes(root, path) + b"\x00" for path in candidates),
    )
    if result is None or result.returncode not in {0, 1}:
        return None
    return frozenset(
        raw.decode("utf-8", errors="replace").replace("\\", "/")
        for raw in result.stdout.split(b"\x00")
        if raw
    )


def _nested_blocked(root: Path, path: Path, git: _GitInfo) -> str | None:
    """嵌套目录不能当候选的原因；可以当候选时返回 None。"""

    relative = path.relative_to(root).as_posix()
    name = path.name.lower()
    if not git.ok:
        return "Git 查询失败，整个仓库只读"
    if relative in git.tracked_files or relative in git.tracked_dirs:
        return "目录包含 Git 跟踪的文件"
    if name not in _CACHE_NAMES and (git.root is None or name not in _RESULT_NAMES):
        return "未确认用途"
    if git.root is not None and relative not in git.ignored:
        return "嵌套目录未被 Git 忽略"
    current = path
    while current != root:
        if any(
            marker.exists() or marker.is_symlink()
            for marker in (current / ".git", current / "pyvenv.cfg")
        ):
            return "位于虚拟环境或子仓库内"
        current = current.parent
    return None


def _classify_nested(
    root: Path,
    path: Path,
    *,
    sensitive: bool,
    git: _GitInfo,
) -> tuple[str, str]:
    """分类一个嵌套目录；扫描和删除前复查共用同一套规则。"""

    blocked = _nested_blocked(root, path, git)
    if blocked is not None:
        return "protected", blocked
    if sensitive:
        return "protected", "包含虚拟环境或密钥配置"
    if path.name.lower() in _CACHE_NAMES:
        return "cache", "可重新生成的缓存"
    return "suspected", "疑似运行产生的中间结果"


def _classify(
    root: Path,
    path: Path,
    *,
    is_dir: bool,
    sensitive: bool,
    git: _GitInfo,
) -> tuple[str, str | None]:
    """按缓存 / 疑似结果 / 不确定 / 受保护分类一个直接子项。"""

    name = path.name.lower()
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        return "protected", "路径不在项目内"
    if name == ".git" or relative == ".git":
        return "protected", "Git 元数据不可删除"
    if not git.ok:
        return "protected", "Git 查询失败，整个仓库只读"
    if relative in git.tracked_files or relative in git.tracked_dirs:
        return "protected", "目录包含 Git 跟踪的文件"
    if sensitive:
        return "protected", "包含虚拟环境或密钥配置"
    if name in _CACHE_NAMES:
        return "cache", "可重新生成的缓存"
    if is_dir and (path / "pyvenv.cfg").is_file():
        return "protected", "包含虚拟环境"
    ignored = relative in git.ignored
    if not git.root:
        if name in _UNCERTAIN_BUILD_NAMES:
            return "uncertain", "非 Git 项目的构建目录，未确认用途"
        if name in _RESULT_NAMES:
            return "suspected", "疑似运行产生的中间结果"
        return "uncertain", "未确认用途"
    if name in _RESULT_NAMES:
        return "suspected", "疑似运行产生的中间结果"
    if ignored:
        return "suspected", "被 Git 忽略的目录"
    return "uncertain", "未被 Git 跟踪或忽略"


def _relative_bytes(root: Path, path: Path) -> bytes:
    """把项目内路径转成 Git 需要的相对路径（POSIX 分隔符）。"""

    try:
        return path.relative_to(root).as_posix().encode("utf-8", errors="replace")
    except ValueError:
        return b""


def _run_git(
    arguments: Sequence[str],
    cwd: Path,
    *,
    stdin: bytes | None = None,
) -> subprocess.CompletedProcess[bytes] | None:
    """调用 Git，设超时并禁用 fsmonitor、可选锁和交互提示。"""

    environment = dict(os.environ)
    environment.update(
        {
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_PAGER": "cat",
            "LC_ALL": "C",
        }
    )
    command = [
        "git",
        "--no-optional-locks",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "core.untrackedCache=false",
        *arguments,
    ]
    try:
        return subprocess.run(
            command,
            cwd=str(cwd),
            input=stdin,
            capture_output=True,
            timeout=_GIT_TIMEOUT,
            env=environment,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None


def _absolute_path(path: Path) -> Path:
    """用 Path 规范绝对路径中的 ``..``，保留符号链接以便后续拒绝。"""

    absolute = path.absolute()
    parts: list[str] = []
    for part in absolute.parts[1:]:
        if part == "..":
            if parts:
                parts.pop()
        else:
            parts.append(part)
    return Path(absolute.anchor).joinpath(*parts)


def _directory_status(path: Path, *, follow_symlinks: bool = False) -> bool | None:
    """返回目录是否存在；None 表示属性不可读，不能据此判定目录消失。"""

    try:
        info = path.stat() if follow_symlinks else path.lstat()
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return None
    # 中文注释：直接检查属性，避免新版 pathlib 的 is_dir() 吞掉读取异常。
    return stat.S_ISDIR(info.st_mode)


def _is_under(path: Path, root: Path) -> bool:
    try:
        return path == root or root in path.parents
    except OSError:  # pragma: no cover - 纯路径比较
        return False


def _has_symlink_component(root: Path, path: Path) -> bool:
    """检查从项目根到目标之间的每一段路径（含目标本身）。"""

    try:
        relative = path.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in relative.parts:
        current = current / part
        try:
            if current.is_symlink():
                return True
        except OSError:
            return True
    return False


def _preview_children(
    path: Path,
    *,
    mode: str,
    days: int,
    keep: int,
    now: float,
) -> list[_PreviewItem]:
    """列出结果目录的直接子项，并按条件返回候选（不自动勾选）。"""

    try:
        children = [item for item in path.iterdir() if not item.is_symlink()]
    except OSError:
        return []
    children.sort(key=lambda item: str(item))
    if mode == "keep_latest":
        limit = max(0, int(keep))
        ordered = sorted(children, key=_mtime, reverse=True)
        selected = ordered[limit:]
        return [_preview_item(item) for item in selected]
    cutoff = now - max(0, int(days)) * 86_400
    return [
        _preview_item(item)
        for item in children
        if _mtime(item) < cutoff
    ]


def _matches_filter(
    path: Path,
    *,
    mode: str,
    days: int,
    keep: int,
    now: float,
) -> bool:
    if mode == "keep_latest":
        return max(0, int(keep)) == 0
    return _mtime(path) < now - max(0, int(days)) * 86_400


def _mtime(path: Path) -> float:
    try:
        return float(path.lstat().st_mtime)
    except OSError:
        return 0.0


def _preview_item(path: Path) -> _PreviewItem:
    info = path.lstat()
    is_dir = stat.S_ISDIR(info.st_mode)
    if is_dir:
        stop = threading.Event()
        stats = _scan_tree(path, deadline=time.monotonic() + 30.0, stop=stop)
        latest = max(float(info.st_mtime), float(stats.last_modified or 0.0))
        return _PreviewItem(
            path=path,
            size=stats.bytes,
            modified_at=latest,
            is_dir=True,
            fingerprint=_directory_fingerprint(path),
            # 中文注释：没有扫完的目录可能藏着受保护内容，按受保护处理。
            sensitive=stats.sensitive or not stats.complete,
            latest_modified=latest,
        )
    return _PreviewItem(
        path=path,
        size=_actual_size(info),
        modified_at=info.st_mtime,
        is_dir=False,
        fingerprint=_file_fingerprint(info),
        sensitive=_is_sensitive_name(path.name),
        latest_modified=info.st_mtime,
    )


def _preview_payload(item: _PreviewItem) -> dict[str, Any]:
    return {
        "path": str(item.path),
        "size": item.size,
        "modified_at": item.modified_at,
        "is_dir": item.is_dir,
    }


def _file_fingerprint(info: os.stat_result) -> str:
    return f"{info.st_dev}:{info.st_ino}:{info.st_mtime_ns}:{info.st_size}"


def _directory_fingerprint(path: Path) -> str:
    """目录指纹：递归记录相对路径、大小和修改时间，限制条数。"""

    import hashlib

    digest = hashlib.sha256()
    count = 0
    try:
        info = path.lstat()
        digest.update(_file_fingerprint(info).encode("ascii"))
        if stat.S_ISDIR(info.st_mode):
            for current, directories, files in os.walk(path, followlinks=False):
                directories.sort()
                files.sort()
                for name in files + directories:
                    child = Path(current) / name
                    try:
                        child_info = child.lstat()
                    except OSError:
                        continue
                    relative = child.relative_to(path).as_posix()
                    digest.update(relative.encode("utf-8", errors="replace"))
                    digest.update(b"\x00")
                    digest.update(_file_fingerprint(child_info).encode("ascii"))
                    digest.update(b"\x00")
                    count += 1
                    if count > _MAX_FINGERPRINT_ENTRIES:
                        digest.update(b"truncated")
                        return digest.hexdigest()
    except OSError:
        return ""
    return digest.hexdigest()


def _tree_crosses_filesystem(path: Path) -> bool:
    """检查目录树里是否有挂载到其他文件系统的子目录。"""

    try:
        device = path.lstat().st_dev
    except OSError:
        return True
    try:
        for current, directories, files in os.walk(path, followlinks=False):
            for name in [*directories, *files]:
                child = Path(current) / name
                try:
                    info = child.lstat()
                except OSError:
                    return True
                if info.st_dev != device:
                    return True
    except OSError:
        return True
    return False


def _open_files() -> set[str]:
    """Linux 下扫描 /proc 中打开的文件路径，供删除前占用检查。"""

    opened: set[str] = set()
    proc = Path("/proc")
    if not proc.is_dir():
        return opened
    try:
        processes = [item for item in proc.iterdir() if item.name.isdigit()]
    except OSError:
        return opened
    for process in processes:
        try:
            descriptors = list((process / "fd").iterdir())
        except OSError:
            continue
        for descriptor in descriptors:
            try:
                target = os.readlink(descriptor)
            except OSError:
                continue
            if target.startswith("/"):
                opened.add(target)
    return opened


def _running_state(total: int, partial: bool) -> dict[str, Any]:
    """扫描开始时的状态；局部重扫时页面继续显示其他项目的结果。"""

    return {
        "state": "running",
        "complete": False,
        "cancelable": True,
        "started_at": time.time(),
        "finished_at": None,
        "error": None,
        "projects_total": total,
        "projects_done": 0,
        "current": None,
        "partial_scan": partial,
    }


def _product_id(value: Any) -> str:
    """把来源里的产品标识对齐到 ``ProviderSpec.product_id``；空值返回空串。"""

    text = str(value or "").strip()
    return _PRODUCT_IDS.get(text, text)


_PRODUCT_IDS = {spec.key: spec.product_id for spec in PROVIDER_SPECS.values()}


def _merge_values(target: list[str], values: Sequence[str]) -> None:
    target.extend(value for value in values if value not in target)


def _entry_payload(
    item: Mapping[str, Any],
    *,
    relative: str,
    kind: str,
    reason: str | None,
    deletable: bool,
    tracked: bool,
    ignored: bool,
    marked: bool,
    nested: bool,
) -> dict[str, Any]:
    """把一条遍历结果转成快照条目。"""

    path = Path(str(item["path"]))
    last_modified = float(item["last_modified"] or 0.0) or None
    return {
        "path": str(path),
        "name": path.name,
        "relative_path": relative,
        "nested": nested,
        "kind": kind,
        "kind_label": _KIND_LABELS[kind],
        "deletable": deletable,
        "reason": reason,
        "tracked": tracked,
        "ignored": ignored,
        "bytes": int(item["bytes"]),
        "size": int(item["bytes"]),
        "files": int(item["files"]),
        "last_modified": last_modified,
        "modified_at": last_modified,
        "is_dir": bool(item["is_dir"]),
        "complete": bool(item.get("complete", True)),
        "marked": marked,
        "location": _location(path),
    }


def _merge_scan_result(
    previous: Mapping[str, Any] | None,
    scanned: Mapping[str, Any],
) -> dict[str, Any]:
    """扫描未完成时保留同一路径的旧快照，成功后用新结果清除过期状态。"""

    if previous is not None and (
        not scanned.get("complete", True)
        or scanned.get("interrupted")
        or scanned.get("failed")
    ):
        # 中文注释：读取失败、超限、取消都不能代表实际大小变小；整份保留以免
        # 混合两次遍历后，大小、硬链接去重和直接／嵌套候选的统计口径不一致。
        kept = {**previous, "outdated": True}
        if scanned.get("error"):
            kept["error"] = scanned["error"]
        return kept
    return dict(scanned)


def _merge_projects(
    previous: Sequence[Mapping[str, Any]],
    scanned: Sequence[Mapping[str, Any]],
    *,
    selected: Sequence[Mapping[str, Any]],
    available: Sequence[Mapping[str, Any]],
    partial: bool,
) -> list[dict[str, Any]]:
    """把本轮结果并进旧快照，没扫到或未完成扫描的项目保留旧结果。

    全量扫描只保留仍在项目列表里的旧结果；局部重扫保留其他项目，只移除目录
    已不存在或已被归并到父项目的条目。
    """

    old = {str(item.get("path")): item for item in previous}
    current = {str(item.get("path")): item for item in available}
    merged: dict[str, dict[str, Any]] = {}
    if partial:
        for key, item in old.items():
            if key not in current and any(
                _is_under(Path(key), Path(parent)) for parent in current
            ):
                continue
            merged[key] = dict(item)
    else:
        for item in selected:
            key = str(item.get("path"))
            if key in old:
                merged[key] = {**old[key], "outdated": True}
    for item in scanned:
        key = str(item.get("path"))
        merged[key] = _merge_scan_result(old.get(key), item)
    for key in list(merged):
        directory = _directory_status(Path(key))
        if directory is False:
            del merged[key]
            continue
        if directory is None or current.get(key, {}).get("complete") is False:
            # 中文注释：收尾时也可能才读失败，包含局部重扫中未选中的项目。
            merged[key] = _merge_scan_result(
                old.get(key), {**merged[key], "complete": False}
            )
        if key in current:
            for field in ("source", "sources", "agents"):
                if field in current[key]:
                    merged[key][field] = current[key][field]
    return [merged[key] for key in sorted(merged)]


def _has_ancestor(relative: str, paths: set[str]) -> bool:
    """相对路径是否位于集合里某个目录之内（不含自身）。"""

    parts = relative.split("/")
    return any("/".join(parts[:index]) in paths for index in range(1, len(parts)))


def _advise(entry: Mapping[str, Any]) -> str:
    """给出处理建议：safe 可安全清理、review 需确认、keep 保留。"""

    if not entry.get("deletable"):
        return "keep"
    if entry.get("kind") != "cache" or not entry.get("complete", True):
        return "review"
    return "review" if entry.get("recent") else "safe"


def _empty_advice() -> dict[str, int]:
    return {
        "deletable_bytes": 0,
        "deletable_entries": 0,
        "safe_bytes": 0,
        "safe_entries": 0,
        "review_bytes": 0,
        "review_entries": 0,
    }


def _advise_project(project: dict[str, Any], now: float) -> None:
    """更新一个项目各条目的建议和分档合计；被父条目盖住的不重复计入。"""

    entries = project.get("entries", [])
    deletable = {
        str(entry.get("relative_path")) for entry in entries if entry.get("deletable")
    }
    totals = _empty_advice()
    for entry in entries:
        modified = float(entry.get("last_modified") or 0.0)
        entry["recent"] = bool(modified and now - modified < _RECENT_WRITE_SECONDS)
        entry["advice"] = _advise(entry)
        entry["covered"] = bool(entry.get("nested")) and _has_ancestor(
            str(entry.get("relative_path")), deletable
        )
        if entry["advice"] == "keep" or entry["covered"]:
            continue
        size = int(entry.get("bytes") or 0)
        for group in ("deletable", str(entry["advice"])):
            totals[f"{group}_bytes"] += size
            totals[f"{group}_entries"] += 1
    project.update(totals)


def _candidates(projects: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """跨项目的可删除条目，按体积降序取前若干条。"""

    found = [
        {
            **entry,
            "project": project.get("path"),
            "project_name": project.get("name"),
            "agents": list(project.get("agents") or []),
        }
        for project in projects
        for entry in project.get("entries", [])
        if entry.get("deletable") and not entry.get("covered")
    ]
    found.sort(key=lambda item: (-int(item.get("bytes") or 0), str(item["path"])))
    return found[:_MAX_CANDIDATES]


def _summarize(projects: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """汇总各项目；分档合计由 ``_advise_project`` 事先算好。"""

    totals = _empty_advice()
    for project in projects:
        for key in totals:
            totals[key] += int(project.get(key) or 0)
    total = sum(int(project.get("bytes") or 0) for project in projects)
    return {
        "bytes": total,
        "files": sum(int(project.get("files") or 0) for project in projects),
        "projects": len(projects),
        **totals,
        "incomplete_projects": sum(
            1 for project in projects if not project.get("complete", True)
        ),
        "size_text": format_bytes(total),
        "deletable_text": format_bytes(totals["deletable_bytes"]),
    }


def _location(path: Path, *, is_wsl: bool | None = None) -> dict[str, Any]:
    """判断项目在 Windows 盘符还是 WSL 虚拟磁盘里。"""

    wsl = _wsl_info()["is_wsl"] if is_wsl is None else bool(is_wsl)
    if wsl:
        parts = path.parts
        if len(parts) >= 3 and parts[0] == "/" and parts[1] == "mnt":
            drive = parts[2].upper()
            if len(drive) == 1 and drive.isalpha():
                return {
                    "kind": "windows_drive",
                    "drive": drive,
                    "note": "位于 Windows 盘符，删除后 C 盘等直接释放",
                }
        return {
            "kind": "wsl_vhd",
            "drive": None,
            "note": "位于 WSL 虚拟磁盘，删除后还需压缩虚拟磁盘才能释放 Windows 空间",
        }
    return {"kind": "local", "drive": None, "note": ""}


def _wsl_info() -> dict[str, Any]:
    """返回 WSL 判断与压缩虚拟磁盘的人工步骤。"""

    is_wsl = bool(
        os.environ.get("WSL_DISTRO_NAME")
        or os.environ.get("WSL_INTEROP")
        or "microsoft" in platform.release().lower()
    )
    return {
        "is_wsl": is_wsl,
        "virtual_disk": is_wsl,
        "steps": [
            "保存并关闭正在运行的任务；压缩期间会中断本工具和所有 WSL 程序。",
            "在 Windows PowerShell 中执行 wsl --shutdown 关闭 WSL。",
            "用磁盘管理或 Optimize-VHD 压缩 WSL 的虚拟磁盘（通常是 ext4.vhdx）。",
            "重新启动 WSL 和本工具；删除的文件空间此时才会回到 Windows 磁盘。",
        ],
        "notice": "删除 WSL 内文件只会腾出 Linux 空间；要释放 C 盘，需关闭 WSL 后压缩虚拟磁盘。",
    }
