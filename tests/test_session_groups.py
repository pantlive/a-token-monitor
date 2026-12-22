"""会话整组处理：多文件会话不会被拆成半个。"""

from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from a_token_monitor.housekeeping import (
    AuditTarget,
    CleanupCriteria,
    HousekeepingMonitor,
    default_sessions_root,
    scan_session_files,
)


def _target(product: str, home: Path) -> AuditTarget:
    return AuditTarget(
        product,
        product,
        home,
        sessions_root=default_sessions_root(product, home),
    )


def _write(path: Path, content: str = "{}") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _touch(path: Path, when: float) -> None:
    os.utime(path, (when, when))


def _monitor(root: Path, *targets: AuditTarget, **options: object) -> HousekeepingMonitor:
    return HousekeepingMonitor(
        targets=targets,
        archive_dir=root / "archives",
        **options,
    )


class KimiSessionGroupTests(unittest.TestCase):
    """Kimi 的 state.json 与 wire.jsonl 按会话目录归组。"""

    def _session(self, home: Path, session: str, when: float) -> tuple[Path, Path]:
        directory = home / "sessions" / "project" / session
        state = _write(directory / "state.json", '{"cwd": "/workspace/demo"}')
        wire = _write(directory / "agents" / "main" / "wire.jsonl")
        _touch(state, when)
        _touch(wire, when)
        return state, wire

    def test_one_new_file_keeps_whole_session(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".kimi"
            now = time.time()
            old = now - 100 * 86_400
            state, wire = self._session(home, "session-a", old)
            _touch(wire, now - 60)
            monitor = _monitor(root, _target("kimi", home))
            plan = monitor.plan(CleanupCriteria(older_than_days=30), now=now)

        self.assertEqual(plan.files, ())
        self.assertEqual(plan.skipped_recent, 2)

    def test_old_session_is_selected_as_one_group(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".kimi"
            now = time.time()
            old = now - 100 * 86_400
            state, wire = self._session(home, "session-b", old)
            monitor = _monitor(root, _target("kimi", home))
            plan = monitor.plan(CleanupCriteria(older_than_days=30), now=now)
            selected = monitor.plan(
                CleanupCriteria(paths=(str(state),), older_than_days=30),
                now=now,
            )

        self.assertEqual(plan.count, 2)
        self.assertEqual(plan.sessions, 1)
        self.assertEqual(set(item.path for item in plan.files), {state, wire})
        self.assertEqual(set(item.path for item in selected.files), {state, wire})

    def test_active_member_keeps_whole_group(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".kimi"
            now = time.time()
            old = now - 100 * 86_400
            state, wire = self._session(home, "session-c", old)
            monitor = _monitor(
                root,
                _target("kimi", home),
                active_paths=lambda: {str(wire)},
            )
            plan = monitor.plan(CleanupCriteria(older_than_days=30), now=now)
            states = monitor.session_archive_state([str(state)], now=now)

        self.assertEqual(plan.files, ())
        self.assertEqual(plan.skipped_active, 2)
        self.assertFalse(states[str(state)]["eligible"])
        self.assertEqual(states[str(state)]["reason"], "会话仍在运行")

    def test_new_file_after_plan_keeps_whole_group_when_deleting(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".kimi"
            now = time.time()
            old = now - 100 * 86_400
            state, wire = self._session(home, "session-d", old)
            monitor = _monitor(root, _target("kimi", home))
            plan = monitor.plan(CleanupCriteria(older_than_days=30), now=now)
            self.assertGreater(plan.count, 0)
            extra = _write(home / "sessions" / "project" / "session-d" / "extra.bin")
            _touch(extra, old)
            result = monitor.clean(
                CleanupCriteria(older_than_days=30),
                confirm=True,
                now=now,
            )
            state_exists = state.exists()
            wire_exists = wire.exists()

        self.assertEqual(result["deleted"], 0)
        self.assertEqual(len(result["failed"]), 2)
        self.assertTrue(state_exists)
        self.assertTrue(wire_exists)


    def test_partial_failure_keeps_remaining_members(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".kimi"
            now = time.time()
            old = now - 100 * 86_400
            state, wire = self._session(home, "session-h", old)
            monitor = _monitor(root, _target("kimi", home))
            original_unlink = Path.unlink

            def fail_wire(self: Path, *args: object, **kwargs: object) -> None:
                if self == wire:
                    raise OSError("locked by test")
                original_unlink(self, *args, **kwargs)

            with mock.patch.object(Path, "unlink", fail_wire):
                result = monitor.clean(
                    CleanupCriteria(older_than_days=30),
                    confirm=True,
                    now=now,
                )
            state_exists = state.exists()
            wire_exists = wire.exists()

        self.assertEqual(result["deleted"], 0)
        self.assertEqual(len(result["failed"]), 2)
        self.assertTrue(state_exists)
        self.assertTrue(wire_exists)


class ClaudeSessionGroupTests(unittest.TestCase):
    """Claude 主会话与 subagents 合并。"""

    def test_main_and_subagents_are_one_group(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".claude"
            now = time.time()
            old = now - 100 * 86_400
            project = home / "projects" / "-workspace-demo"
            main = _write(project / "session-e.jsonl")
            sub = _write(project / "session-e" / "subagents" / "agent-one.jsonl")
            _touch(main, old)
            _touch(sub, old)
            monitor = _monitor(root, _target("claude", home))
            plan = monitor.plan(CleanupCriteria(older_than_days=30), now=now)

        self.assertEqual(plan.count, 2)
        self.assertEqual(plan.sessions, 1)
        self.assertEqual({item.group_key for item in plan.files}, {
            str(project / "session-e")
        })


class CommandCodeGroupTests(unittest.TestCase):
    """Command Code 的主文件与同名 sidecar 归组。"""

    def test_sidecars_follow_main_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".commandcode"
            now = time.time()
            old = now - 100 * 86_400
            base = home / "projects" / "demo" / "session-f"
            main = _write(base.with_suffix(".jsonl"))
            meta = _write(base.with_name("session-f.meta.json"))
            checkpoints = _write(base.with_name("session-f.checkpoints.jsonl"))
            for path in (main, meta, checkpoints):
                _touch(path, old)
            monitor = _monitor(root, _target("command-code", home))
            plan = monitor.plan(CleanupCriteria(older_than_days=30), now=now)
            selected = monitor.plan(
                CleanupCriteria(paths=(str(meta),), older_than_days=30), now=now
            )

        self.assertEqual(plan.count, 3)
        self.assertEqual(plan.sessions, 1)
        self.assertEqual(set(item.path for item in selected.files), {
            main,
            meta,
            checkpoints,
        })


class CursorGroupTests(unittest.TestCase):
    """Cursor 同一会话目录下的转录归组。"""

    def test_transcripts_in_one_session_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".cursor"
            now = time.time()
            old = now - 100 * 86_400
            session = home / "projects" / "demo" / "agent-transcripts" / "session-g"
            first = _write(session / "one.jsonl")
            second = _write(session / "two.jsonl")
            _touch(first, old)
            _touch(second, old)
            files = scan_session_files(_target("cursor", home))
            monitor = _monitor(root, _target("cursor", home))
            plan = monitor.plan(CleanupCriteria(older_than_days=30), now=now)

        self.assertEqual({item.group_key for item in files}, {str(session)})
        self.assertEqual(plan.count, 2)
        self.assertEqual(plan.sessions, 1)


class TaskFailureTests(unittest.TestCase):
    """后台任务遇到意外异常也必须结束并标明失败。"""

    def test_unexpected_exception_marks_task_failed(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            _write(home / "sessions" / "2026" / "01" / "01" / "rollout-x.jsonl")
            monitor = _monitor(root, _target("codex", home))
            with mock.patch.object(
                monitor, "archive", side_effect=RuntimeError("意外错误")
            ):
                task = monitor.start_task(
                    "archive", CleanupCriteria(older_than_days=30)
                )
                deadline = time.time() + 10
                current = monitor.task(task["id"])
                while time.time() < deadline and current and current["state"] == "running":
                    time.sleep(0.02)
                    current = monitor.task(task["id"])

        self.assertIsNotNone(current)
        self.assertEqual(current["state"], "failed")
        self.assertIn("意外错误", current["error"])
        self.assertEqual(current["progress"]["phase"], "failed")


if __name__ == "__main__":
    unittest.main()
