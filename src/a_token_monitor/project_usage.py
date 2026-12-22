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
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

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

_KIND_LABELS = {
    "cache": "可重新生成的缓存",
    "suspected": "疑似运行结果",
    "uncertain": "不确定",
    "protected": "受保护",
}


@dataclass(frozen=True)
class _ScanStats:
    """一次目录遍历的统计结果。"""

    bytes: int
    files: int
    last_modified: float
    complete: bool
    direct: tuple[dict[str, Any], ...]
    sensitive: bool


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

        raw: list[tuple[str, str]] = []
        if self.housekeeping is not None:
            try:
                for item in self.housekeeping.sessions():
                    project = str(getattr(item, "project", "") or "").strip()
                    if project and project != "未知项目":
                        raw.append((project, "session"))
            except (OSError, ValueError):
                pass
        for project in self._usage_projects():
            raw.append((project, "usage"))
        for project in self._manual:
            raw.append((project, "manual"))
        excluded = self._excluded_dirs()
        entries: dict[str, dict[str, Any]] = {}
        for value, source in raw:
            resolved = self._normalize_project(value, excluded)
            if resolved is None:
                continue
            key = str(resolved)
            current = entries.get(key)
            if current is None:
                entries[key] = {
                    "path": key,
                    "name": resolved.name or key,
                    "source": source,
                    "sources": [source],
                }
            elif source not in current["sources"]:
                current["sources"].append(source)
        # 中文注释：子目录归并到 Git 根后，再按路径长度去掉已经被父项目
        # 覆盖的嵌套项目，避免同一个仓库重复统计。
        ordered = sorted(entries.values(), key=lambda item: str(item["path"]))
        kept: list[dict[str, Any]] = []
        for entry in ordered:
            path = Path(str(entry["path"]))
            if any(_is_under(path, Path(str(parent["path"]))) for parent in kept):
                continue
            kept.append(entry)
        return kept

    def _usage_projects(self) -> list[str]:
        """从用量索引读取项目路径；索引不可用时返回空列表。"""

        if self.usage_index is None or not self.usage_index.is_file():
            return []
        try:
            uri = self.usage_index.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True, timeout=1.0)) as connection:
                rows = connection.execute(
                    "SELECT DISTINCT project FROM usage_delta "
                    "WHERE project IS NOT NULL AND project <> '' LIMIT 2000"
                ).fetchall()
        except (OSError, sqlite3.DatabaseError):
            return []
        return [str(row[0]) for row in rows if isinstance(row[0], str)]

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
    ) -> Path | None:
        """把来源路径规范成可扫描的项目根；不安全或不存在的路径返回 None。"""

        text = str(value).strip()
        if not text:
            return None
        path = Path(text).expanduser()
        if not path.is_absolute():
            return None
        try:
            if path.is_symlink() or not path.is_dir():
                return None
            absolute = Path(os.path.abspath(path))
        except OSError:
            return None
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
                blocked_path = Path(os.path.abspath(Path(blocked).expanduser()))
                if absolute == blocked_path or _is_under(absolute, blocked_path):
                    return None
                if _is_under(blocked_path, absolute):
                    # 项目根包含 agent 状态目录时也不能整体删除。
                    return None
            except OSError:
                continue
        git_root = self._cached_git_root(absolute)
        if git_root is not None:
            try:
                if git_root == home or git_root in home.parents:
                    return None
                if git_root == Path(git_root.anchor):
                    return None
                for blocked in excluded:
                    blocked_path = Path(os.path.abspath(Path(blocked).expanduser()))
                    if git_root == blocked_path or _is_under(
                        git_root, blocked_path
                    ):
                        return None
                    if _is_under(blocked_path, git_root):
                        return None
            except OSError:
                return None
        return git_root or absolute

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
        """返回项目的 Git 根；不是仓库或查询失败时返回 None。"""

        result = _run_git(["rev-parse", "--show-toplevel"], path)
        if result is None or result.returncode != 0:
            return None
        text = result.stdout.decode("utf-8", errors="replace").strip()
        if not text:
            return None
        root = Path(text).expanduser()
        try:
            if root.is_symlink() or not root.is_dir():
                return None
            return Path(os.path.abspath(root))
        except OSError:
            return None

    # ---------------------------------------------------------------- 扫描

    def state(self) -> dict[str, Any]:
        """返回当前扫描状态（不触发扫描）。"""

        with self._lock:
            return dict(self._state)

    def snapshot(self) -> dict[str, Any]:
        """返回最近一次扫描结果；尚未扫描时给出空结构。"""

        with self._lock:
            if self._snapshot:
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
                    }
                    for entry in projects
                ],
                "summary": {
                    "bytes": 0,
                    "files": 0,
                    "projects": len(projects),
                    "deletable_bytes": 0,
                    "deletable_entries": 0,
                },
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
        return payload

    def start_scan(self, paths: Sequence[str] | None = None) -> dict[str, Any]:
        """启动一次后台扫描；已有扫描在跑时直接返回当前状态。"""

        with self._scan_lock:
            if (
                self._thread is not None
                and self._thread.is_alive()
                and self._state.get("state") == "running"
            ):
                return self.state()
            self._stop.clear()
            self._root_cache.clear()
            projects = self._select_projects(paths)
            with self._lock:
                self._state = {
                    "state": "running",
                    "complete": False,
                    "cancelable": True,
                    "started_at": time.time(),
                    "finished_at": None,
                    "error": None,
                    "projects_total": len(projects),
                    "projects_done": 0,
                    "current": None,
                }
                initial = dict(self._state)
            self._thread = threading.Thread(
                target=self._run_scan,
                args=(projects,),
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

    def _run_scan(self, projects: Sequence[Mapping[str, Any]]) -> None:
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
                            "error": str(failure),
                            "entries": [],
                        }
                    )
                with self._lock:
                    self._state["projects_done"] = index + 1
            extra = self._extra_locations() if self.scan_extra else []
            if self._stop.is_set():
                complete = False
        except Exception as failure:  # noqa: BLE001 - 后台扫描必须正常结束
            self.logger.exception("项目占用扫描失败")
            complete = False
            error = f"{type(failure).__name__}: {failure}"
            extra = []
        summary = _summarize(scanned)
        snapshot = {
            "available": True,
            "projects": scanned,
            "summary": summary,
            "extra": extra,
            "wsl": _wsl_info(),
            "stale": False,
        }
        with self._lock:
            self._snapshot = snapshot
            cancelled = self._stop.is_set()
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
            }
            self._tokens.clear()

    def _scan_project(
        self,
        project: Mapping[str, Any],
        started: float,
    ) -> dict[str, Any]:
        root = Path(str(project["path"]))
        stats = _scan_tree(root, deadline=started + _MAX_SCAN_SECONDS, stop=self._stop)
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
                kind, reason = "suspected", "已标记为中间结果"
            if read_only:
                kind = "protected"
                reason = "Git 查询失败，整个仓库只读"
            deletable = kind in {"cache", "suspected"} and not read_only
            entries.append(
                {
                    "path": str(path),
                    "name": path.name,
                    "kind": kind,
                    "kind_label": _KIND_LABELS[kind],
                    "deletable": deletable,
                    "reason": reason,
                    "tracked": tracked,
                    "ignored": ignored,
                    "bytes": int(child["bytes"]),
                    "size": int(child["bytes"]),
                    "files": int(child["files"]),
                    "last_modified": float(child["last_modified"] or 0.0) or None,
                    "modified_at": float(child["last_modified"] or 0.0) or None,
                    "is_dir": bool(child["is_dir"]),
                    "marked": marked,
                    "location": _location(path),
                }
            )
        entries.sort(key=lambda item: (-int(item["bytes"]), str(item["name"])))
        return {
            **dict(project),
            "bytes": stats.bytes,
            "files": stats.files,
            "last_modified": stats.last_modified or None,
            "modified_at": stats.last_modified or None,
            "read_only": read_only,
            "complete": stats.complete,
            "git": {
                "ok": git.ok,
                "root": str(git.root) if git.root is not None else None,
            },
            "entries": entries,
        }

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
            if key in seen or not path.is_dir():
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
                    "complete": stats.complete,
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
        self._root_cache.pop(str(Path(os.path.abspath(path))), None)
        resolved = self._normalize_project(str(path), self._excluded_dirs())
        if resolved is None:
            raise ProjectUsageError("该项目不存在、是符号链接，或位于禁止扫描的目录")
        with self._lock:
            if str(resolved) not in self._manual:
                self._manual.append(str(resolved))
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
                    and entry.get("reason") == "已标记为中间结果"
                ):
                    entry["kind"] = "uncertain"
                    entry["kind_label"] = _KIND_LABELS["uncertain"]
                    entry["deletable"] = False
                    entry["reason"] = "未确认用途"
                self._refresh_summary_locked()
            return {"ok": True, "path": str(target), "marked": False, "entry": entry}
        entry = self._entry_for(target)
        if entry is None:
            raise ProjectUsageError("请先扫描项目，再标记目录")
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
                entry["reason"] = "已标记为中间结果"
            self._refresh_summary_locked()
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
                parent_kind_now, _ = _classify(
                    root,
                    parent,
                    is_dir=True,
                    sensitive=parent_stats.sensitive
                    or _is_sensitive_name(parent.name),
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
            target = Path(os.path.abspath(target))
        except OSError as error:
            raise ProjectUsageError("路径不可用") from error
        if target == root or target.parent != root:
            raise ProjectUsageError("只能处理项目根目录下的直接子项")
        return target

    def _entry_for(self, path: Path) -> dict[str, Any] | None:
        with self._lock:
            return self._entry_locked(path)

    def _refresh_summary_locked(self) -> None:
        """重新计算标记变化后的汇总，不触发新的扫描。"""

        projects = self._snapshot.get("projects")
        if isinstance(projects, list):
            self._snapshot["summary"] = _summarize(projects)

    def _entry_locked(self, path: Path) -> dict[str, Any] | None:
        for project in self._snapshot.get("projects", []):
            for entry in project.get("entries", []):
                if str(entry.get("path")) == str(path):
                    return entry
        return None


# ------------------------------------------------------------------ 扫描实现


def _scan_tree(root: Path, *, deadline: float, stop: threading.Event) -> _ScanStats:
    """不跟随符号链接、不跨文件系统地统计实际占盘，并对硬链接去重。"""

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
    stack: list[tuple[Path, str | None]] = [(root, None)]
    while stack:
        if stop.is_set() or time.monotonic() > deadline:
            complete = False
            break
        current, top = stack.pop()
        try:
            children = list(os.scandir(current))
        except OSError:
            complete = False
            continue
        for child in children:
            entries_seen += 1
            if entries_seen > _MAX_SCAN_ENTRIES:
                complete = False
                stack.clear()
                break
            try:
                if child.is_symlink():
                    continue
                info = child.stat(follow_symlinks=False)
            except OSError:
                complete = False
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
                }
                direct[key] = bucket
            if _is_sensitive_name(name):
                bucket["sensitive"] = True
                sensitive = True
            if stat.S_ISDIR(info.st_mode):
                if info.st_dev != device:
                    continue
                stack.append((Path(child.path), key))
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
            bucket["bytes"] += actual
            bucket["files"] += 1
            bucket["last_modified"] = max(
                float(bucket["last_modified"]), float(info.st_mtime)
            )
            last_modified = max(last_modified, float(info.st_mtime))
    return _ScanStats(
        bytes=total,
        files=files,
        last_modified=last_modified,
        complete=complete,
        direct=tuple(direct.values()),
        sensitive=sensitive,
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
    ignore_input = b"".join(
        _relative_bytes(root, path) + b"\x00" for path in candidates
    )
    ignore_result = _run_git(
        ["check-ignore", "-z", "--stdin"],
        root,
        stdin=ignore_input,
    )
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
    ignored: set[str] = set()
    if ignore_result is not None and ignore_result.returncode in {0, 1}:
        for raw in ignore_result.stdout.split(b"\x00"):
            if raw:
                ignored.add(raw.decode("utf-8", errors="replace").replace("\\", "/"))
    elif ignore_result is not None:
        # check-ignore 自身失败（超时、版本差异）时不确定忽略状态，宁可只读。
        return _GitInfo(False, None, frozenset(), frozenset(), frozenset())
    return _GitInfo(
        True,
        root,
        frozenset(tracked_files),
        frozenset(tracked_dirs),
        frozenset(ignored),
    )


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


def _summarize(projects: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    total = 0
    files = 0
    deletable = 0
    deletable_entries = 0
    incomplete = 0
    for project in projects:
        total += int(project.get("bytes") or 0)
        files += int(project.get("files") or 0)
        if not project.get("complete", True):
            incomplete += 1
        for entry in project.get("entries", []):
            if entry.get("deletable"):
                deletable += int(entry.get("bytes") or 0)
                deletable_entries += 1
    return {
        "bytes": total,
        "files": files,
        "projects": len(projects),
        "deletable_bytes": deletable,
        "deletable_entries": deletable_entries,
        "incomplete_projects": incomplete,
        "size_text": format_bytes(total),
        "deletable_text": format_bytes(deletable),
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
