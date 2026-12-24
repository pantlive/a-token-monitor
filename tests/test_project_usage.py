"""项目目录占用：发现、分类、预览令牌与安全删除。"""

from __future__ import annotations

import os
import shutil
import sqlite3
import stat
import subprocess
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping
from unittest import mock

from _platform_support import requires_chmod

from a_token_monitor.project_usage import (
    ProjectUsageError,
    ProjectUsageManager,
    _directory_fingerprint,
    _location,
    _wsl_info,
)


def _git(root: Path, *arguments: str) -> None:
    subprocess.run(
        ["git", "-C", str(root), *arguments],
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "test",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "test",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        },
    )


def _write(path: Path, content: str = "data") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _git_project(base: Path, name: str = "project") -> Path:
    root = base / name
    root.mkdir(parents=True)
    _write(root / "src" / "app.py", "print('x')\n")
    _write(root / ".gitignore", "node_modules/\nbuild/\noutputs/\n")
    _git(root, "init", "-q")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "init")
    return root


def _manager(base: Path, **options: object) -> ProjectUsageManager:
    return ProjectUsageManager(
        base / "state",
        home=base / "home",
        scan_extra=False,
        **options,
    )


def _scan(manager: ProjectUsageManager, project: Path) -> dict[str, object]:
    manager.add_project(str(project))
    manager.start_scan()
    deadline = time.time() + 20
    while time.time() < deadline and manager.state()["state"] == "running":
        time.sleep(0.02)
    snapshot = manager.snapshot()
    return snapshot


def _entry(project: dict[str, object], name: str) -> dict[str, object]:
    entries = project.get("entries") or []
    for item in entries:
        if item["name"] == name:
            return item
    raise AssertionError(f"entry {name} not found in {entries}")


class ProjectClassificationTests(unittest.TestCase):
    """分类和只读保护。"""

    def test_git_project_classifies_cache_results_uncertain_and_protected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = _git_project(base)
            _write(root / "node_modules" / "pkg" / "index.js")
            _write(root / "outputs" / "run1" / "result.bin")
            _write(root / "build" / "artifact.bin")
            _write(root / "scratch" / "note.txt")
            _write(root / "venv" / "pyvenv.cfg", "home = /usr\n")
            _write(root / "secrets" / ".env", "TOKEN=placeholder\n")
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]

        self.assertFalse(project["read_only"])
        self.assertEqual(_entry(project, ".git")["kind"], "protected")
        self.assertEqual(_entry(project, "src")["kind"], "protected")
        self.assertEqual(_entry(project, "node_modules")["kind"], "cache")
        self.assertTrue(_entry(project, "node_modules")["deletable"])
        self.assertEqual(_entry(project, "outputs")["kind"], "suspected")
        self.assertTrue(_entry(project, "outputs")["deletable"])
        self.assertEqual(_entry(project, "build")["kind"], "suspected")
        self.assertEqual(_entry(project, "scratch")["kind"], "uncertain")
        self.assertFalse(_entry(project, "scratch")["deletable"])
        self.assertEqual(_entry(project, "venv")["kind"], "protected")
        self.assertFalse(_entry(project, "venv")["deletable"])
        self.assertEqual(_entry(project, "secrets")["kind"], "protected")

    def test_non_git_build_dist_target_are_uncertain(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            root.mkdir()
            for name in ("build", "dist", "target", "outputs", "node_modules"):
                _write(root / name / "file.bin")
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]

        self.assertFalse(project["read_only"])
        for name in ("build", "dist", "target"):
            self.assertEqual(_entry(project, name)["kind"], "uncertain")
            self.assertFalse(_entry(project, name)["deletable"])
        self.assertEqual(_entry(project, "outputs")["kind"], "suspected")
        self.assertEqual(_entry(project, "node_modules")["kind"], "cache")

    def test_git_failure_makes_whole_repository_read_only(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = _git_project(base)
            _write(root / "outputs" / "run1" / "result.bin")
            manager = _manager(base)
            with mock.patch(
                "a_token_monitor.project_usage._run_git", return_value=None
            ):
                project = _scan(manager, root)["projects"][0]

        self.assertTrue(project["read_only"])
        for entry in project["entries"]:
            self.assertEqual(entry["kind"], "protected")
            self.assertFalse(entry["deletable"])

    @unittest.skipIf(os.name == "nt", "创建符号链接需要额外权限")
    def test_symlinks_are_not_followed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            root.mkdir()
            outside = base / "outside"
            _write(outside / "large.bin", "x" * 4096)
            os.symlink(outside, root / "linked")
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]

        self.assertEqual(project["entries"], [])
        self.assertEqual(project["files"], 0)

    def test_hard_links_are_counted_once(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            _write(root / "outputs" / "first.bin", "x" * 2048)
            os.link(root / "outputs" / "first.bin", root / "outputs" / "second.bin")
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]

        entry = _entry(project, "outputs")
        self.assertEqual(entry["bytes"], project["bytes"])
        self.assertEqual(entry["files"], 2)

    def test_nested_git_project_is_merged_into_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = _git_project(base)
            nested = root / "vendor" / "nested"
            nested.mkdir(parents=True)
            _write(nested / "file.txt")
            _git(nested, "init", "-q")
            manager = _manager(base)
            manager.add_project(str(root))
            manager.add_project(str(nested))
            projects = manager.projects()

        self.assertEqual([str(item["path"]) for item in projects], [str(root)])


def _wait(manager: ProjectUsageManager) -> dict[str, object]:
    deadline = time.time() + 20
    while time.time() < deadline and manager.state()["state"] == "running":
        time.sleep(0.02)
    return manager.snapshot()


def _age(root: Path, seconds: float = 30 * 86_400) -> None:
    """把目录树的修改时间整体调旧，避开「10 分钟内有写入」保护。"""

    stamp = time.time() - seconds
    for current, directories, files in os.walk(root, topdown=False):
        for name in files + directories:
            os.utime(Path(current) / name, (stamp, stamp))
    os.utime(root, (stamp, stamp))


def _nested(project: dict[str, object]) -> dict[str, dict[str, object]]:
    return {
        item["relative_path"]: item for item in project["entries"] if item["nested"]
    }


class ProjectAgentTests(unittest.TestCase):
    """项目的 Agent 归属。"""

    @staticmethod
    def _sessions(*items: tuple[Path, str]) -> SimpleNamespace:
        return SimpleNamespace(
            targets=(),
            sessions=lambda: [
                SimpleNamespace(project=str(path), product=product)
                for path, product in items
            ],
        )

    def test_agents_are_merged_into_git_root_and_parent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = _git_project(base)
            nested = root / "vendor" / "nested"
            _write(nested / "file.txt")
            _git(nested, "init", "-q")
            manager = _manager(
                base,
                housekeeping=self._sessions(
                    (root, "dsh"),
                    (root / "src", "codex"),
                    (root, "codex"),
                    (nested, "commandcode"),
                ),
            )
            manager.add_project(str(nested))
            projects = manager.projects()

        self.assertEqual(len(projects), 1)
        self.assertEqual(projects[0]["agents"], ["codex", "command-code", "dsh"])
        self.assertEqual(sorted(projects[0]["sources"]), ["manual", "session"])

    def test_usage_index_product_and_missing_account_table(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            known, unknown = base / "known", base / "unknown"
            known.mkdir()
            unknown.mkdir()
            index = base / "usage.sqlite3"
            with closing(sqlite3.connect(index)) as connection:
                connection.execute("CREATE TABLE usage_delta (path TEXT, project TEXT)")
                connection.executemany(
                    "INSERT INTO usage_delta VALUES (?, ?)",
                    [("a", str(known)), ("b", str(known)), ("c", str(unknown))],
                )
                connection.commit()
            manager = _manager(base, usage_index=index)
            without_table = {
                item["name"]: item["agents"] for item in manager.projects()
            }
            with closing(sqlite3.connect(index)) as connection:
                connection.execute(
                    "CREATE TABLE usage_file_account (path TEXT PRIMARY KEY, product TEXT)"
                )
                connection.executemany(
                    "INSERT INTO usage_file_account VALUES (?, ?)",
                    [("a", "kimi"), ("b", "claude"), ("c", None)],
                )
                connection.commit()
            with_table = {item["name"]: item["agents"] for item in manager.projects()}

        self.assertEqual(without_table, {"known": [], "unknown": []})
        self.assertEqual(with_table, {"known": ["claude", "kimi"], "unknown": []})


class ProjectNestedTests(unittest.TestCase):
    """深层目录里的候选：分类、预览、删除和汇总。"""

    def _frontend(self, base: Path) -> Path:
        root = _git_project(base)
        _write(root / "frontend" / "app.js")
        _git(root, "add", "frontend/app.js")
        _git(root, "commit", "-qm", "frontend")
        _write(root / "frontend" / "node_modules" / "pkg" / "index.js", "x" * 9000)
        _write(root / "frontend" / "node_modules" / "pkg" / "dist" / "a.js")
        return root

    def test_ignored_cache_in_tracked_directory_can_be_deleted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = self._frontend(base)
            _age(root / "frontend")
            manager = _manager(base)
            snapshot = _scan(manager, root)
            project = snapshot["projects"][0]
            nested = _nested(project)
            entry = nested["frontend/node_modules"]
            preview = manager.preview(str(root), entry["path"], whole=True)
            result = manager.delete(preview["token"], confirm=True)
            removed = not Path(entry["path"]).exists()
            source_kept = (root / "frontend" / "app.js").exists()

        self.assertEqual(list(nested), ["frontend/node_modules"])
        self.assertEqual(entry["kind"], "cache")
        self.assertEqual(entry["advice"], "safe")
        self.assertEqual(_entry(project, "frontend")["kind"], "protected")
        self.assertEqual(snapshot["summary"]["safe_bytes"], entry["bytes"])
        self.assertEqual(snapshot["candidates"][0]["path"], entry["path"])
        self.assertEqual(snapshot["candidates"][0]["project"], str(root))
        self.assertEqual(result["deleted_count"], 1, result)
        self.assertTrue(removed)
        self.assertTrue(source_kept)

    def test_unignored_tracked_and_sensitive_nested_are_not_deletable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = self._frontend(base)
            _write(root / "frontend" / "logs" / "a.log")
            _write(root / "src" / "build" / "keep.py")
            _git(root, "add", "-f", "src/build/keep.py")
            _write(root / "src" / "build" / "node_modules" / "inner.js")
            _write(root / "frontend" / "node_modules" / "pkg" / "cert.pem")
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]
            nested = _nested(project)
            secret = nested["frontend/node_modules"]
            with self.assertRaises(ProjectUsageError):
                manager.preview(str(root), secret["path"], whole=True)

        # 被跟踪的同名源码目录不列出，但不能挡住里面真正的缓存。
        self.assertEqual(
            sorted(nested), ["frontend/node_modules", "src/build/node_modules"]
        )
        self.assertEqual(secret["kind"], "protected")
        self.assertIn("密钥", secret["reason"])
        self.assertEqual(secret["advice"], "keep")

    def test_nested_repository_and_venv_are_not_searched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = self._frontend(base)
            sub = root / "vendor" / "sub"
            _write(sub / "node_modules" / "a.js")
            _git(sub, "init", "-q")
            _write(sub / "file.txt")
            _git(sub, "add", "file.txt")
            _git(sub, "commit", "-qm", "sub")
            _git(root, "add", "vendor/sub")
            _write(root / "tools" / "py" / "pyvenv.cfg")
            _write(root / "tools" / "py" / "lib" / "node_modules" / "a.js")
            project = _scan(_manager(base), root)["projects"][0]

        self.assertFalse(project["read_only"])
        self.assertEqual(list(_nested(project)), ["frontend/node_modules"])

    def test_nested_cache_with_tracked_files_cannot_be_previewed(self) -> None:
        """缓存同名目录中只要含跟踪文件，就不能提供嵌套删除入口。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = self._frontend(base)
            cache = root / "frontend" / "node_modules"
            _git(root, "add", "-f", "frontend/node_modules/pkg/index.js")
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]
            self.assertNotIn("frontend/node_modules", _nested(project))
            with self.assertRaises(ProjectUsageError):
                manager.preview(str(root), str(cache), whole=True)

    def test_non_git_project_lists_only_nested_caches(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            _write(root / "app" / "outputs" / "a.bin")
            _write(root / "app" / "node_modules" / "a.js")
            project = _scan(_manager(base), root)["projects"][0]

        self.assertEqual(list(_nested(project)), ["app/node_modules"])

    def test_forged_nested_paths_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = self._frontend(base)
            other = base / "other"
            _write(other / "app" / "node_modules" / "a.js")
            manager = _manager(base)
            manager.add_project(str(other))
            _scan(manager, root)
            for path in (
                root / "frontend" / "app.js",
                root / "frontend" / "node_modules" / "pkg",
                other / "app" / "node_modules",
                root / "frontend" / "node_modules" / ".." / "app.js",
            ):
                with self.subTest(path=path), self.assertRaises(ProjectUsageError):
                    manager.preview(str(root), str(path), whole=True)

    def test_delete_rechecks_nested_classification(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = self._frontend(base)
            _age(root / "frontend")
            manager = _manager(base)
            entry = _nested(_scan(manager, root)["projects"][0])[
                "frontend/node_modules"
            ]
            preview = manager.preview(str(root), entry["path"], whole=True)
            _write(root / ".gitignore", "outputs/\n")
            result = manager.delete(preview["token"], confirm=True)
            kept = Path(entry["path"]).exists()

        self.assertEqual(result["deleted_count"], 0)
        self.assertTrue(kept)

    def test_marked_parent_does_not_double_count_nested(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            _write(root / "scratch" / "node_modules" / "a.js", "x" * 9000)
            _write(root / "scratch" / "note.txt", "x" * 5000)
            _age(root)
            manager = _manager(base)
            before = _scan(manager, root)
            parent = _entry(before["projects"][0], "scratch")
            manager.mark(str(root), parent["path"])
            marked = manager.snapshot()
            rescanned = _scan(manager, root)
            manager.mark(str(root), parent["path"], unmark=True)
            restored = manager.snapshot()

        nested_bytes = _nested(before["projects"][0])["scratch/node_modules"]["bytes"]
        self.assertEqual(before["summary"]["deletable_bytes"], nested_bytes)
        for snapshot in (marked, rescanned):
            self.assertEqual(snapshot["summary"]["deletable_bytes"], parent["bytes"])
            self.assertEqual(snapshot["summary"]["safe_bytes"], 0)
            self.assertEqual(len(snapshot["candidates"]), 1)
        self.assertEqual(restored["summary"]["safe_bytes"], nested_bytes)
        self.assertEqual(restored["summary"]["review_bytes"], 0)

    def test_recent_cache_needs_review_until_it_ages(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            _write(root / "node_modules" / "a.js")
            manager = _manager(base)
            recent = _entry(_scan(manager, root)["projects"][0], "node_modules")
            with mock.patch(
                "a_token_monitor.project_usage.time.time",
                return_value=time.time() + 3600,
            ):
                later = _entry(manager.snapshot()["projects"][0], "node_modules")

        self.assertEqual((recent["advice"], later["advice"]), ("review", "safe"))

    def test_recent_empty_directory_changes_need_review(self) -> None:
        """深层空目录的新增或删除也属于近期写入，不能计为安全可释放。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            cache = root / "app" / "node_modules"
            _write(cache / "pkg" / "a.js")
            empty = cache / "pkg" / "empty"
            empty.mkdir()
            _age(root)
            os.utime(empty, None)
            manager = _manager(base)
            snapshot = _scan(manager, root)
            entry = _nested(snapshot["projects"][0])["app/node_modules"]
            preview = manager.preview(str(root), str(cache), whole=True)
            deleted = manager.delete(preview["token"], confirm=True)
            kept = cache.exists()

        self.assertTrue(entry["recent"])
        self.assertEqual(entry["advice"], "review")
        self.assertEqual(snapshot["summary"]["safe_bytes"], 0)
        self.assertEqual(deleted["deleted_count"], 0)
        self.assertIn("10 分钟", deleted["skipped"][0]["reason"])
        self.assertTrue(kept)

    def test_nested_entries_are_capped_by_size(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            for index in range(1, 5):
                _write(root / "app" / f"m{index}" / "node_modules" / "a", "x" * 9000 * index)
            with mock.patch("a_token_monitor.project_usage._MAX_NESTED_ENTRIES", 2):
                project = _scan(_manager(base), root)["projects"][0]

        self.assertEqual(
            list(_nested(project)), ["app/m4/node_modules", "app/m3/node_modules"]
        )
        self.assertTrue(project["nested_truncated"])
        self.assertEqual(project["nested_total"], 4)


class ProjectRescanTests(unittest.TestCase):
    """局部重扫、取消和失败都不能丢掉其他项目的结果。"""

    def _two(self, base: Path) -> tuple[ProjectUsageManager, Path, Path]:
        first, second = base / "first", base / "second"
        for root in (first, second):
            _write(root / "node_modules" / "a.js", "x" * 9000)
            _age(root)
        manager = _manager(base)
        manager.add_project(str(second))
        _scan(manager, first)
        return manager, first, second

    def test_partial_rescan_keeps_other_projects_and_extra(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, first, second = self._two(base)
            manager._snapshot["extra"] = [{"path": "/example", "bytes": 1}]
            manager.scan_extra = True
            kept = manager.preview(
                str(second), str(second / "node_modules"), whole=True
            )
            shutil.rmtree(first / "node_modules")
            with mock.patch.object(manager, "_extra_locations") as extra:
                manager.start_scan([str(first)])
                snapshot = _wait(manager)
            deleted = manager.delete(kept["token"], confirm=True)

        projects = {item["name"]: item for item in snapshot["projects"]}
        self.assertEqual(sorted(projects), ["first", "second"])
        self.assertEqual(projects["first"]["entries"], [])
        self.assertGreater(projects["second"]["bytes"], 0)
        self.assertEqual(snapshot["summary"]["bytes"], projects["second"]["bytes"])
        self.assertEqual(snapshot["extra"], [{"path": "/example", "bytes": 1}])
        extra.assert_not_called()
        self.assertEqual(deleted["deleted_count"], 1)

    def test_rescan_requested_during_a_scan_is_queued(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, first, second = self._two(base)
            original = manager._scan_project
            order: list[str] = []

            def scan(project: Mapping[str, Any], started: float) -> dict[str, Any]:
                result = original(project, started)
                order.append(str(project["name"]))
                if len(order) == 1:
                    # 第一轮还没结束时，另一个项目删除后请求重扫。
                    shutil.rmtree(second / "node_modules")
                    self.assertEqual(
                        manager.start_scan([str(second)])["state"], "running"
                    )
                return result

            with mock.patch.object(manager, "_scan_project", scan):
                manager.start_scan([str(first)])
                snapshot = _wait(manager)

        self.assertEqual(order, ["first", "second"])
        projects = {item["name"]: item for item in snapshot["projects"]}
        self.assertEqual(projects["second"]["entries"], [])
        self.assertGreater(projects["first"]["bytes"], 0)
        self.assertEqual(snapshot["state"]["state"], "done")

    def test_partial_rescan_drops_missing_projects(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, first, second = self._two(base)
            shutil.rmtree(second)
            manager.start_scan([str(first)])
            snapshot = _wait(manager)

        self.assertEqual([item["name"] for item in snapshot["projects"]], ["first"])

    def _assert_discovery_failure_keeps_previous_results(
        self, *, partial: bool, attribute: str, transient: bool = False
    ) -> None:
        """从扫描入口注入根目录属性故障，覆盖项目发现及收尾阶段。"""

        with tempfile.TemporaryDirectory() as temporary:
            manager, first, second = self._two(Path(temporary))
            before = manager.snapshot()
            old = {item["path"]: item for item in before["projects"]}
            _write(second / "node_modules" / "a.js", "x" * 32768)
            original = getattr(Path, attribute)
            failed_reads: list[Path] = []

            def read(path: Path, *args: Any, **kwargs: Any) -> os.stat_result:
                if path == first and (not transient or not failed_reads):
                    failed_reads.append(path)
                    raise PermissionError("模拟项目发现阶段属性读取失败")
                return original(path, *args, **kwargs)

            # 中文注释：故障从 start_scan 前开始，不能只在 _scan_project 内打桩。
            with mock.patch.object(Path, attribute, read):
                manager.start_scan([str(first)] if partial else None)
                failed = _wait(manager)
            self.assertTrue(failed_reads)
            self.assertEqual(failed["state"]["state"], "partial")
            self.assertFalse(failed["state"]["complete"])
            projects = {item["path"]: item for item in failed["projects"]}
            self.assertEqual(
                projects[str(first)], {**old[str(first)], "outdated": True}
            )
            self.assertEqual(
                [
                    item
                    for item in failed["candidates"]
                    if item["project"] == str(first)
                ],
                [
                    item
                    for item in before["candidates"]
                    if item["project"] == str(first)
                ],
            )
            if partial:
                self.assertEqual(projects[str(second)], old[str(second)])
            else:
                self.assertGreater(
                    projects[str(second)]["bytes"], old[str(second)]["bytes"]
                )
            self.assertEqual(
                failed["summary"]["bytes"],
                sum(item["bytes"] for item in projects.values()),
            )
            # 中文注释：读取恢复后重新扫描空目录，应清掉旧大小、候选及过期标记。
            shutil.rmtree(first / "node_modules")
            manager.start_scan([str(first)] if partial else None)
            recovered = _wait(manager)
            project = next(
                item
                for item in recovered["projects"]
                if item["path"] == str(first)
            )
            self.assertEqual(project["bytes"], 0)
            self.assertEqual(project["entries"], [])
            self.assertNotIn("outdated", project)
            self.assertTrue(recovered["state"]["complete"])
            self.assertFalse(
                any(
                    item["project"] == str(first)
                    for item in recovered["candidates"]
                )
            )

    def test_full_rescan_discovery_failure_keeps_old_snapshot(self) -> None:
        for attribute in ("lstat", "stat"):
            with self.subTest(attribute=attribute):
                self._assert_discovery_failure_keeps_previous_results(
                    partial=False, attribute=attribute
                )

    def test_partial_rescan_discovery_failure_keeps_old_snapshot(self) -> None:
        for attribute in ("lstat", "stat"):
            with self.subTest(attribute=attribute):
                self._assert_discovery_failure_keeps_previous_results(
                    partial=True, attribute=attribute
                )

    def test_transient_discovery_failure_keeps_old_snapshot(self) -> None:
        self._assert_discovery_failure_keeps_previous_results(
            partial=False, attribute="lstat", transient=True
        )

    def test_full_rescan_drops_confirmed_missing_projects(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            manager, first, second = self._two(Path(temporary))
            shutil.rmtree(first)
            manager.start_scan()
            snapshot = _wait(manager)

        self.assertEqual(
            [item["path"] for item in snapshot["projects"]], [str(second)]
        )
        self.assertTrue(snapshot["state"]["complete"])

    def test_discovery_failure_for_git_subdirectory_keeps_known_root(self) -> None:
        for target in ("root", "source"):
            with (
                self.subTest(target=target),
                tempfile.TemporaryDirectory() as temporary,
            ):
                base = Path(temporary)
                root = _git_project(base)
                _write(root / "node_modules" / "a.js", "x" * 8192)
                _age(root)
                source = root / "src"
                manager = _manager(
                    base,
                    housekeeping=ProjectAgentTests._sessions((source, "codex")),
                )
                manager.start_scan()
                before = _wait(manager)
                original_lstat = Path.lstat
                failed_path = root if target == "root" else source

                def lstat(path: Path) -> os.stat_result:
                    if path == failed_path:
                        raise PermissionError("模拟子目录来源的属性读取失败")
                    return original_lstat(path)

                with mock.patch.object(Path, "lstat", lstat):
                    manager.start_scan()
                    failed = _wait(manager)

                self.assertEqual(
                    failed["projects"],
                    [{**before["projects"][0], "outdated": True}],
                )
                self.assertEqual(failed["candidates"], before["candidates"])
                self.assertFalse(failed["state"]["complete"])
                self.assertEqual(failed["state"]["state"], "partial")
                manager.start_scan()
                recovered = _wait(manager)
                self.assertEqual(recovered["projects"], before["projects"])
                self.assertTrue(recovered["state"]["complete"])

    def test_attribute_failure_only_during_merge_keeps_old_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            manager, first, _second = self._two(Path(temporary))
            before = manager.snapshot()
            old = next(
                item for item in before["projects"] if item["path"] == str(first)
            )
            _write(first / "node_modules" / "a.js", "x" * 32768)
            original_available = manager._available_projects
            original_lstat = Path.lstat
            merging = False

            def available() -> list[dict[str, Any]]:
                nonlocal merging
                result = original_available()
                merging = True
                return result

            def lstat(path: Path) -> os.stat_result:
                if merging and path == first:
                    raise PermissionError("模拟合并阶段的属性读取失败")
                return original_lstat(path)

            with (
                mock.patch.object(manager, "_available_projects", available),
                mock.patch.object(Path, "lstat", lstat),
            ):
                manager.start_scan()
                failed = _wait(manager)
            project = next(
                item for item in failed["projects"] if item["path"] == str(first)
            )
            self.assertEqual(project, {**old, "outdated": True})
            self.assertEqual(failed["state"]["state"], "partial")
            self.assertFalse(failed["state"]["complete"])

    def test_partial_rescan_marks_unreadable_unselected_project(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            manager, first, second = self._two(Path(temporary))
            old = next(
                item
                for item in manager.snapshot()["projects"]
                if item["path"] == str(first)
            )
            original_lstat = Path.lstat

            def lstat(path: Path) -> os.stat_result:
                if path == first:
                    raise PermissionError("模拟未选中项目的属性读取失败")
                return original_lstat(path)

            with mock.patch.object(Path, "lstat", lstat):
                manager.start_scan([str(second)])
                failed = _wait(manager)
            project = next(
                item for item in failed["projects"] if item["path"] == str(first)
            )
            self.assertEqual(project, {**old, "outdated": True})
            self.assertFalse(failed["state"]["complete"])

    def test_first_scan_discovery_failure_without_old_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            root = base / "first"
            _write(root / "node_modules" / "a.js", "x" * 8192)
            manager = _manager(base)
            manager.add_project(str(root))
            original_lstat = Path.lstat

            def lstat(path: Path) -> os.stat_result:
                if path == root:
                    raise PermissionError("模拟首次发现的属性读取失败")
                return original_lstat(path)

            with mock.patch.object(Path, "lstat", lstat):
                manager.start_scan()
                failed = _wait(manager)
            project = failed["projects"][0]
            self.assertEqual(project["path"], str(root))
            self.assertEqual(project["bytes"], 0)
            self.assertEqual(project["entries"], [])
            self.assertFalse(project["complete"])
            self.assertNotIn("outdated", project)
            self.assertEqual(failed["candidates"], [])
            self.assertEqual(failed["state"]["state"], "partial")

    def _assert_read_failures_keep_previous_results(self, partial: bool) -> None:
        """真实遍历在不同层级读取失败时，不能覆盖已有大小和直接、嵌套候选。"""

        for failure in (
            "root_scandir",
            "nested_scandir",
            "directory_stat",
            "file_stat",
            "root_lstat",
        ):
            with (
                self.subTest(failure=failure),
                tempfile.TemporaryDirectory() as temporary,
            ):
                base = Path(temporary)
                manager, first, second = self._two(base)
                _write(
                    first / "app" / "node_modules" / "cache.bin", "x" * 8192
                )
                _age(first)
                before = _scan(manager, first)
                old = {item["path"]: item for item in before["projects"]}
                self.assertIn("app/node_modules", _nested(old[str(first)]))
                _write(second / "node_modules" / "a.js", "x" * 32768)
                original_scan = manager._scan_project
                original_scandir = os.scandir
                original_lstat = Path.lstat
                failed_reads: list[Path] = []

                def scandir(path: Path) -> list[Any]:
                    # 中文注释：只模拟目标读取失败，其余目录仍然执行实际扫描。
                    if (
                        failure == "root_scandir"
                        and path == first
                        or failure == "nested_scandir"
                        and path == first / "app" / "node_modules"
                    ):
                        failed_reads.append(path)
                        raise PermissionError("模拟目录读取失败")
                    with original_scandir(path) as iterator:
                        children = list(iterator)
                    for index, child in enumerate(children):
                        target = (
                            first / "node_modules"
                            if failure == "directory_stat"
                            else first / "node_modules" / "a.js"
                        )
                        if (
                            failure in {"directory_stat", "file_stat"}
                            and Path(child.path) == target
                        ):
                            failed_reads.append(target)
                            unreadable = mock.Mock(wraps=child)
                            unreadable.stat.side_effect = PermissionError(
                                "模拟属性读取失败"
                            )
                            children[index] = unreadable
                    return children

                def lstat(path: Path) -> os.stat_result:
                    if path == first:
                        failed_reads.append(path)
                        raise PermissionError("模拟根目录属性读取失败")
                    return original_lstat(path)

                def scan(
                    project: Mapping[str, Any], started: float
                ) -> dict[str, Any]:
                    if project["path"] != str(first):
                        return original_scan(project, started)
                    if failure == "root_lstat":
                        with mock.patch.object(Path, "lstat", lstat):
                            return original_scan(project, started)
                    with mock.patch(
                        "a_token_monitor.project_usage.os.scandir", scandir
                    ):
                        return original_scan(project, started)

                with mock.patch.object(manager, "_scan_project", scan):
                    manager.start_scan([str(first)] if partial else None)
                    failed = _wait(manager)
                self.assertTrue(failed_reads)
                self.assertEqual(failed["state"]["state"], "partial")
                self.assertFalse(failed["state"]["complete"])
                projects = {item["path"]: item for item in failed["projects"]}
                self.assertEqual(
                    projects[str(first)], {**old[str(first)], "outdated": True}
                )
                self.assertNotIn("outdated", projects[str(second)])
                self.assertEqual(
                    [
                        item
                        for item in failed["candidates"]
                        if item["project"] == str(first)
                    ],
                    [
                        item
                        for item in before["candidates"]
                        if item["project"] == str(first)
                    ],
                )
                if partial:
                    self.assertEqual(projects[str(second)], old[str(second)])
                else:
                    self.assertGreater(
                        projects[str(second)]["bytes"],
                        old[str(second)]["bytes"],
                    )
                self.assertEqual(
                    failed["summary"]["bytes"],
                    sum(item["bytes"] for item in projects.values()),
                )
                # 中文注释：读取恢复且目录已清空时，旧大小和候选必须正常消失。
                shutil.rmtree(first / "node_modules")
                shutil.rmtree(first / "app")
                manager.start_scan([str(first)] if partial else None)
                recovered = _wait(manager)
                project = next(
                    item
                    for item in recovered["projects"]
                    if item["path"] == str(first)
                )
                self.assertEqual(project["bytes"], 0)
                self.assertEqual(project["entries"], [])
                self.assertNotIn("outdated", project)
                self.assertTrue(project["complete"])
                self.assertFalse(
                    any(
                        item["project"] == str(first)
                        for item in recovered["candidates"]
                    )
                )

    def test_full_rescan_read_failures_keep_previous_results(self) -> None:
        self._assert_read_failures_keep_previous_results(partial=False)

    def test_partial_rescan_read_failures_keep_previous_results(self) -> None:
        self._assert_read_failures_keep_previous_results(partial=True)

    def test_scan_limit_keeps_previous_results(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            manager, first, _second = self._two(Path(temporary))
            before = next(
                item
                for item in manager.snapshot()["projects"]
                if item["path"] == str(first)
            )
            with mock.patch(
                "a_token_monitor.project_usage._MAX_SCAN_ENTRIES", 0
            ):
                manager.start_scan([str(first)])
                failed = _wait(manager)
            project = next(
                item
                for item in failed["projects"]
                if item["path"] == str(first)
            )
            self.assertEqual(project, {**before, "outdated": True})
            self.assertEqual(failed["state"]["state"], "partial")

    def test_first_scan_read_failure_has_no_old_result_to_restore(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            first = base / "first"
            _write(first / "node_modules" / "a.js", "x" * 8192)
            manager = _manager(base)
            manager.add_project(str(first))
            original_scandir = os.scandir

            def scandir(path: Path) -> Any:
                if path == first:
                    raise PermissionError("模拟首次读取失败")
                return original_scandir(path)

            with mock.patch(
                "a_token_monitor.project_usage.os.scandir", scandir
            ):
                manager.start_scan()
                failed = _wait(manager)
            project = failed["projects"][0]
            self.assertFalse(project["complete"])
            self.assertNotIn("outdated", project)
            self.assertEqual(project["bytes"], 0)
            self.assertEqual(failed["candidates"], [])
            self.assertEqual(failed["state"]["state"], "partial")

    def _assert_extra_read_failure_keeps_previous_result(
        self, *, attribute_failure: bool
    ) -> None:
        """其他位置在发现或遍历阶段读取失败时，都要保留旧快照。"""

        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            manager, first, _second = self._two(base)
            manager.scan_extra = True
            cache = manager.home / ".cache"
            temporary_path = base / "tmp"
            _write(cache / "a.bin", "x" * 8192)
            _write(temporary_path / "b.bin", "x" * 8192)
            with mock.patch(
                "a_token_monitor.project_usage.tempfile.gettempdir",
                return_value=str(temporary_path),
            ):
                before = _scan(manager, first)
                old = {item["path"]: item for item in before["extra"]}
                _write(temporary_path / "b.bin", "x" * 32768)
                original_scandir = os.scandir
                original_stat = Path.stat

                def scandir(path: Path) -> Any:
                    if path == cache and not attribute_failure:
                        raise PermissionError("模拟缓存目录读取失败")
                    return original_scandir(path)

                def read_stat(
                    path: Path, *args: Any, **kwargs: Any
                ) -> os.stat_result:
                    if path == cache and attribute_failure:
                        raise PermissionError("模拟缓存目录属性读取失败")
                    return original_stat(path, *args, **kwargs)

                with (
                    mock.patch(
                        "a_token_monitor.project_usage.os.scandir", scandir
                    ),
                    mock.patch.object(Path, "stat", read_stat),
                ):
                    manager.start_scan()
                    failed = _wait(manager)
                extra = {item["path"]: item for item in failed["extra"]}
                self.assertEqual(
                    extra[str(cache)], {**old[str(cache)], "outdated": True}
                )
                self.assertGreater(
                    extra[str(temporary_path)]["bytes"],
                    old[str(temporary_path)]["bytes"],
                )
                self.assertEqual(failed["state"]["state"], "partial")
                manager.start_scan()
                recovered = _wait(manager)
                self.assertTrue(
                    all(item["complete"] for item in recovered["extra"])
                )
                self.assertTrue(
                    all("outdated" not in item for item in recovered["extra"])
                )
                self.assertEqual(recovered["state"]["state"], "done")

    def test_extra_read_failure_keeps_previous_result(self) -> None:
        self._assert_extra_read_failure_keeps_previous_result(
            attribute_failure=False
        )

    def test_extra_discovery_attribute_failure_keeps_previous_result(self) -> None:
        self._assert_extra_read_failure_keeps_previous_result(
            attribute_failure=True
        )

    def test_cancel_and_failure_keep_previous_results(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, _first, _second = self._two(base)
            original = manager._scan_project

            def cancel_midway(
                project: Mapping[str, Any], started: float
            ) -> dict[str, Any]:
                manager.cancel()
                return original(project, started)

            with mock.patch.object(manager, "_scan_project", cancel_midway):
                manager.start_scan()
                cancelled = _wait(manager)
            with mock.patch.object(
                manager, "_scan_project", side_effect=OSError("boom")
            ), self.assertLogs("a_token_monitor.project_usage", "WARNING"):
                manager.start_scan()
                failed = _wait(manager)
            manager.start_scan()
            recovered = _wait(manager)

        self.assertEqual(cancelled["state"]["state"], "cancelled")
        for snapshot in (cancelled, failed):
            self.assertEqual(len(snapshot["projects"]), 2)
            for project in snapshot["projects"]:
                self.assertGreater(project["bytes"], 0)
                self.assertTrue(project["outdated"])
        for project in recovered["projects"]:
            self.assertNotIn("outdated", project)
            self.assertNotIn("error", project)


class ProjectPreviewTests(unittest.TestCase):
    """预览筛选和一次性令牌。"""

    def _prepared(self, base: Path) -> tuple[ProjectUsageManager, str, str]:
        root = base / "plain"
        root.mkdir()
        for index, age in enumerate((100, 40, 1)):
            child = root / "outputs" / f"run{index}"
            result = _write(child / "result.bin", "x" * 512)
            stamp = time.time() - age * 86_400
            os.utime(result, (stamp, stamp))
            os.utime(child, (stamp, stamp))
        old = time.time() - 200 * 86_400
        os.utime(root / "outputs", (old, old))
        manager = _manager(base)
        project = _scan(manager, root)["projects"][0]
        return manager, str(project["path"]), str(_entry(project, "outputs")["path"])

    def test_older_than_filter_returns_only_old_children_and_none_selected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, project, target = self._prepared(base)
            preview = manager.preview(project, target, mode="older_than", days=30)

        self.assertEqual(
            sorted(Path(item).name for item in preview["candidates"]),
            ["run0", "run1"],
        )
        self.assertTrue(all(item["selected"] is False for item in preview["items"]))
        self.assertGreater(preview["bytes"], 0)

    def test_keep_latest_filter_selects_older_runs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, project, target = self._prepared(base)
            preview = manager.preview(project, target, mode="keep_latest", keep=1)

        self.assertEqual(
            sorted(Path(item).name for item in preview["candidates"]),
            ["run0", "run1"],
        )

    def test_whole_directory_preview_can_delete_the_entry(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, project, target = self._prepared(base)
            preview = manager.preview(project, target, whole=True)
            result = manager.delete(preview["token"], confirm=True)

        self.assertEqual(preview["candidates"], [target])
        self.assertEqual(result["deleted_count"], 1)
        self.assertFalse(Path(target).exists())

    def test_token_is_one_time_and_unknown_token_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, project, target = self._prepared(base)
            with self.assertRaises(ProjectUsageError):
                manager.delete("not-a-token", confirm=True)
            preview = manager.preview(project, target, whole=True)
            manager.delete(preview["token"], confirm=True)
            with self.assertRaises(ProjectUsageError):
                manager.delete(preview["token"], confirm=True)

    def test_expired_token_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, project, target = self._prepared(base)
            preview = manager.preview(project, target, whole=True)
            with manager._lock:
                manager._tokens[preview["token"]]["expires_at"] = 0.0
            with self.assertRaises(ProjectUsageError):
                manager.delete(preview["token"], confirm=True)
            self.assertTrue(Path(target).exists())

    def test_delete_rechecks_fingerprint_and_keeps_changed_content(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, project, target = self._prepared(base)
            preview = manager.preview(project, target, mode="older_than", days=30)
            changed = Path(preview["candidates"][0])
            _write(changed / "extra.bin", "changed")
            old = time.time() - 200 * 86_400
            os.utime(changed, (old, old))
            result = manager.delete(preview["token"], confirm=True)

            self.assertEqual(result["deleted_count"], 1)
            self.assertTrue(
                any("变化" in item["reason"] for item in result["skipped"])
            )
            self.assertTrue(changed.exists())

    def test_recent_writes_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            _write(root / "outputs" / "run" / "fresh.bin")
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]
            target = _entry(project, "outputs")["path"]
            preview = manager.preview(
                str(project["path"]), str(target), whole=True
            )
            result = manager.delete(preview["token"], confirm=True)

            self.assertEqual(result["deleted_count"], 0)
            self.assertTrue(
                any("10 分钟" in item["reason"] for item in result["skipped"])
            )
            self.assertTrue((root / "outputs").exists())

    def test_protected_content_cannot_be_marked_or_previewed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = _git_project(base)
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]
            protected = _entry(project, "src")["path"]
            with self.assertRaises(ProjectUsageError):
                manager.mark(str(project["path"]), str(protected))
            with self.assertRaises(ProjectUsageError):
                manager.preview(str(project["path"]), str(protected))

    def test_marking_uncertain_directory_updates_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            _write(root / "scratch" / "note.txt")
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]
            target = _entry(project, "scratch")["path"]
            result = manager.mark(str(project["path"]), str(target))
            snapshot = manager.snapshot()
            entry = _entry(snapshot["projects"][0], "scratch")
            manager.mark(str(project["path"]), str(target), unmark=True)
            restored = _entry(manager.snapshot()["projects"][0], "scratch")

        self.assertTrue(result["marked"])
        self.assertEqual(entry["kind"], "suspected")
        self.assertTrue(entry["deletable"])
        self.assertEqual(restored["kind"], "uncertain")
        self.assertFalse(restored["deletable"])

    def test_marked_uncertain_directory_can_be_deleted_after_preview(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            artifact = _write(root / "build" / "artifact.bin")
            old = time.time() - 100 * 86_400
            os.utime(artifact, (old, old))
            os.utime(root / "build", (old, old))
            manager = _manager(base)
            project = _scan(manager, root)["projects"][0]
            target = _entry(project, "build")["path"]
            manager.mark(str(project["path"]), str(target))
            preview = manager.preview(str(project["path"]), str(target), whole=True)
            result = manager.delete(preview["token"], confirm=True)
            removed = not Path(target).exists()

        self.assertEqual(result["deleted_count"], 1)
        self.assertTrue(removed)

    def test_delete_reports_actual_freed_bytes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager, project, target = self._prepared(base)
            before = _directory_fingerprint(Path(target))
            preview = manager.preview(project, target, mode="older_than", days=30)
            expected = sum(item["size"] for item in preview["items"])
            result = manager.delete(preview["token"], confirm=True)

        self.assertEqual(result["freed_bytes"], expected)
        self.assertEqual(result["deleted_count"], 2)
        self.assertNotEqual(before, _directory_fingerprint(Path(target)))


class ProjectStateTests(unittest.TestCase):
    """状态文件、手动项目与 WSL/位置提示。"""

    @requires_chmod
    def test_state_file_is_private_and_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            root.mkdir()
            manager = _manager(base)
            manager.add_project(str(root))
            state_file = base / "state" / "project-usage.json"

            mode = stat.S_IMODE(state_file.stat().st_mode)
            payload = state_file.read_text(encoding="utf-8")

        self.assertEqual(mode, 0o600)
        self.assertIn("manual_projects", payload)

    def test_manual_projects_and_marks_survive_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            _write(root / "scratch" / "note.txt")
            first = _manager(base)
            first.add_project(str(root))
            project = _scan(first, root)["projects"][0]
            target = _entry(project, "scratch")["path"]
            first.mark(str(project["path"]), str(target))
            second = _manager(base)
            project_after = _scan(second, root)["projects"][0]
            entry = _entry(project_after, "scratch")

        self.assertEqual(entry["kind"], "suspected")
        self.assertTrue(entry["marked"])

    def test_manual_project_rejects_relative_and_missing_paths(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            manager = _manager(base)
            with self.assertRaises(ProjectUsageError):
                manager.add_project("relative/path")
            with self.assertRaises(ProjectUsageError):
                manager.add_project(str(base / "missing"))

    def test_wsl_locations_distinguish_windows_drive_and_virtual_disk(self) -> None:
        windows = _location(Path("/mnt/c/Users/example/project"), is_wsl=True)
        virtual = _location(Path("/home/example/project"), is_wsl=True)
        native = _location(Path("/home/example/project"), is_wsl=False)
        info = _wsl_info()

        self.assertEqual(windows["kind"], "windows_drive")
        self.assertEqual(windows["drive"], "C")
        self.assertEqual(virtual["kind"], "wsl_vhd")
        self.assertEqual(native["kind"], "local")
        self.assertIn("steps", info)


class ProjectUsageApiTests(unittest.TestCase):
    """HTTP 接口：只读 GET、Host 校验和删除确认。"""

    def _server(self, base: Path):
        from a_token_monitor.dashboard import DashboardConfig, DashboardServer

        server = DashboardServer(
            config=DashboardConfig(port=0),
            state_dir=base / "state",
            homes={
                "grok": (),
                "kimi": (),
                "dsh": (),
                "commandcode": (),
                "claude": (),
                "opencode": (),
                "cursor": (),
                "gemini": (),
                "qwen": (),
                "aider": (),
            },
        )
        server.project_usage.scan_extra = False
        server.start()
        return server

    @staticmethod
    def _post(url: str, payload: object, headers: dict[str, str] | None = None):
        from urllib.request import Request, urlopen

        request = Request(
            url,
            data=__import__("json").dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json", **(headers or {})},
            method="POST",
        )
        return urlopen(request, timeout=5)

    def test_get_head_and_host_header_rejection(self) -> None:
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            _write(root / "outputs" / "run" / "result.bin")
            server = self._server(base)
            url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{url}/api/project-usage", timeout=5) as response:
                    payload = __import__("json").load(response)
                with urlopen(
                    Request(f"{url}/api/project-usage", method="HEAD"), timeout=5
                ) as response:
                    head = dict(response.headers)
                with self.assertRaises(HTTPError) as rejected:
                    self._post(
                        f"{url}/api/project-usage",
                        {"action": "add", "path": str(root)},
                        headers={"Host": "evil.example"},
                    )
            finally:
                server.close()

        self.assertTrue(payload["available"])
        self.assertEqual(head["Content-Type"], "application/json; charset=utf-8")
        self.assertEqual(rejected.exception.code, 403)


    def test_non_loopback_server_rejects_writes(self) -> None:
        import json
        from urllib.error import HTTPError
        from urllib.request import Request, urlopen

        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            root.mkdir()
            from a_token_monitor.dashboard import DashboardConfig, DashboardServer

            server = DashboardServer(
                config=DashboardConfig(host="0.0.0.0", port=0),
                state_dir=base / "state",
            )
            server.start()
            port = server.address[1]
            try:
                request = Request(
                    f"http://127.0.0.1:{port}/api/project-usage",
                    data=json.dumps({"action": "add", "path": str(root)}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as rejected:
                    urlopen(request, timeout=5)
                housekeeping = Request(
                    f"http://127.0.0.1:{port}/api/housekeeping",
                    data=json.dumps({"action": "clean", "confirm": True}).encode(),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(HTTPError) as second:
                    urlopen(housekeeping, timeout=5)
            finally:
                server.close()

        self.assertEqual(rejected.exception.code, 403)
        self.assertEqual(second.exception.code, 403)

    def test_add_scan_preview_and_delete_through_the_api(self) -> None:
        import json

        from urllib.request import urlopen

        with tempfile.TemporaryDirectory() as temporary_directory:
            base = Path(temporary_directory)
            root = base / "plain"
            result = _write(root / "outputs" / "run" / "result.bin")
            old = time.time() - 100 * 86_400
            os.utime(result, (old, old))
            os.utime(root / "outputs" / "run", (old, old))
            os.utime(root / "outputs", (old, old))
            server = self._server(base)
            url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                self._post(
                    f"{url}/api/project-usage",
                    {"action": "add", "path": str(root)},
                ).close()
                self._post(f"{url}/api/project-usage", {"action": "scan"}).close()
                deadline = time.time() + 20
                payload = {}
                while time.time() < deadline:
                    with urlopen(f"{url}/api/project-usage", timeout=5) as response:
                        payload = json.load(response)
                    if payload["state"]["state"] != "running":
                        break
                    time.sleep(0.05)
                project = payload["projects"][0]
                target = [item for item in project["entries"] if item["name"] == "outputs"][0]
                with self._post(
                    f"{url}/api/project-usage",
                    {
                        "action": "preview",
                        "project": project["path"],
                        "path": target["path"],
                        "mode": "older_than",
                        "days": 30,
                    },
                ) as response:
                    preview = json.load(response)
                assert preview["candidates"]
                assert payload["scanned"] is True
                assert payload["candidates"][0]["path"] == target["path"]
                assert payload["candidates"][0]["advice"] == "review"
                assert payload["projects"][0]["agents"] == []
                with self._post(
                    f"{url}/api/project-usage",
                    {
                        "action": "delete",
                        "token": preview["token"],
                        "items": preview["candidates"],
                        "confirm": True,
                    },
                ) as response:
                    result = json.load(response)
            finally:
                server.close()

        self.assertEqual(result["deleted_count"], 1)
        self.assertGreater(result["freed_bytes"], 0)
        self.assertFalse((root / "outputs" / "run").exists())


if __name__ == "__main__":
    unittest.main()
