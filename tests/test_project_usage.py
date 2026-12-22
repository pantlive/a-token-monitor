"""项目目录占用：发现、分类、预览令牌与安全删除。"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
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
