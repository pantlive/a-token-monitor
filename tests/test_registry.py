"""多会话 SQLite 注册表测试。"""

from __future__ import annotations

import sqlite3
import stat
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from a_token_monitor import registry as registry_module
from a_token_monitor.dashboard.state import _visible_sessions
from a_token_monitor.local_time import local_day_key, local_day_start
from a_token_monitor.multi_models import (
    DetectionConfidence,
    SessionStatus,
    TrackedSession,
)
from a_token_monitor.quota import (
    QuotaSnapshot,
    QuotaWindow,
    quota_day_today_percent,
)
from a_token_monitor.registry import MultiSessionRegistry

from _platform_support import requires_chmod


class RegistryTests(unittest.TestCase):
    """验证会话、额度和原子队列领取。"""

    def test_round_trip_and_claim_due_session(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            session = TrackedSession(
                thread_id="thread-1",
                session_id="session-1",
                jsonl_path="/tmp/session.jsonl",
                cwd="/tmp",
                source="cli",
                status=SessionStatus.QUEUED,
                confidence=DetectionConfidence.PERSISTED,
                first_seen_at=10,
                last_seen_at=20,
                next_attempt_at=100,
                quota_reset_at=80,
                account_id="account-1",
                quota_blocked_at=70,
                last_resume_started_at=80,
                last_resume_finished_at=90,
                last_resume_result="success",
            )
            registry.upsert_session(session)
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=20,
                    plan_type="plus",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=100,
                            window_minutes=300,
                            resets_at=80,
                            reached_type="primary",
                        ),
                    ),
                )
            )

            restored = registry.get_session("thread-1")
            claimed = registry.claim_due_session(100)
            quota = registry.load_quota()
            second_claim = registry.claim_due_session(100)
            recoveries = registry.list_recovery_sessions()

        self.assertEqual(restored.session_id, "session-1")
        self.assertEqual(restored.account_id, "account-1")
        self.assertEqual(restored.quota_blocked_at, 70)
        self.assertEqual(restored.last_resume_result, "success")
        self.assertEqual(claimed.status, SessionStatus.RESUMING)
        self.assertEqual(claimed.resume_attempts, 1)
        self.assertEqual([item.thread_id for item in recoveries], ["thread-1"])
        self.assertEqual(quota.latest_exhausted_reset_at, 80)
        self.assertIsNone(second_claim)

    def test_cancels_waiting_resume_without_removing_history_or_process(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-cancel",
                    session_id="session-cancel",
                    jsonl_path="/tmp/session.jsonl",
                    cwd="/tmp",
                    source="cli",
                    status=SessionStatus.QUEUED,
                    confidence=DetectionConfidence.OPEN_FILE,
                    first_seen_at=10,
                    last_seen_at=20,
                    pids=(123,),
                    next_attempt_at=200,
                    auto_resume=True,
                    quota_blocked_at=100,
                    last_resume_result="waiting_for_reset",
                    metadata={"quota_blocked": "1"},
                )
            )

            result = registry.cancel_queued_resume("thread-cancel", now=110)
            cancelled = registry.get_session("thread-cancel")
            claim = registry.claim_due_session(300)
            second_result = registry.cancel_queued_resume(
                "thread-cancel",
                now=120,
            )
            recoveries = registry.list_recovery_sessions()

        self.assertEqual(result, "cancelled")
        self.assertIsNotNone(cancelled)
        assert cancelled is not None
        self.assertEqual(cancelled.status, SessionStatus.RUNNING)
        self.assertFalse(cancelled.auto_resume)
        self.assertIsNone(cancelled.next_attempt_at)
        self.assertEqual(cancelled.pids, (123,))
        self.assertEqual(cancelled.last_resume_result, "cancelled")
        self.assertEqual(
            cancelled.metadata["auto_resume_disabled_reason"],
            "user_cancelled",
        )
        self.assertIsNone(claim)
        self.assertEqual(second_result, "not_waiting")
        self.assertEqual([item.thread_id for item in recoveries], ["thread-cancel"])

    def test_cancel_marker_blocks_a_stale_queue_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            stale_session = TrackedSession(
                thread_id="thread-race",
                session_id="session-race",
                jsonl_path="/tmp/session.jsonl",
                cwd="/tmp",
                source="cli",
                status=SessionStatus.QUEUED,
                confidence=DetectionConfidence.OPEN_FILE,
                first_seen_at=10,
                last_seen_at=20,
                next_attempt_at=100,
                auto_resume=True,
                quota_blocked_at=80,
                last_resume_result="waiting_for_reset",
            )
            registry.upsert_session(stale_session)
            registry.cancel_queued_resume("thread-race", now=90)

            # 中文注释：模拟监控线程用点击前读到的旧对象覆盖 sessions 行。
            registry.upsert_session(stale_session)
            due = registry.has_due_session(200)
            claimed = registry.claim_due_session(200)
            cancellation_exists = registry.is_resume_cancelled("thread-race")

        self.assertTrue(cancellation_exists)
        self.assertFalse(due)
        self.assertIsNone(claimed)

    def test_marks_a_failed_resume_as_manually_cancelled(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-failed",
                    session_id="session-failed",
                    jsonl_path="/tmp/session.jsonl",
                    cwd="/tmp",
                    source="cli",
                    status=SessionStatus.FAILED,
                    confidence=DetectionConfidence.PERSISTED,
                    first_seen_at=10,
                    last_seen_at=20,
                    auto_resume=False,
                    quota_blocked_at=15,
                    last_error="resume 退出码为 -15",
                    last_resume_result="failed",
                )
            )

            result = registry.cancel_queued_resume("thread-failed", now=30)
            cancelled = registry.get_session("thread-failed")

        self.assertEqual(result, "cancelled")
        self.assertIsNotNone(cancelled)
        assert cancelled is not None
        self.assertEqual(cancelled.status, SessionStatus.FAILED)
        self.assertEqual(cancelled.last_resume_result, "cancelled")
        self.assertFalse(cancelled.auto_resume)
        self.assertIn("退出码为 -15", cancelled.last_error)

    def test_cancel_queued_resume_without_process_marks_orphaned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-cancel-dead",
                    session_id="session-cancel-dead",
                    jsonl_path="/tmp/session.jsonl",
                    cwd="/tmp",
                    source="cli",
                    status=SessionStatus.QUEUED,
                    confidence=DetectionConfidence.PERSISTED,
                    first_seen_at=10,
                    last_seen_at=20,
                    next_attempt_at=200,
                    auto_resume=True,
                    quota_blocked_at=100,
                    last_resume_result="waiting_for_reset",
                    last_error="Codex 额度限制事件（turn.failed）",
                    metadata={"quota_blocked": "1"},
                )
            )

            result = registry.cancel_queued_resume("thread-cancel-dead", now=110)
            cancelled = registry.get_session("thread-cancel-dead")

        self.assertEqual(result, "cancelled")
        self.assertIsNotNone(cancelled)
        assert cancelled is not None
        self.assertEqual(cancelled.status, SessionStatus.ORPHANED)
        self.assertFalse(cancelled.auto_resume)
        self.assertIsNone(cancelled.next_attempt_at)
        self.assertEqual(cancelled.last_resume_result, "cancelled")
        self.assertEqual(cancelled.quota_blocked_at, 100)

    def test_migrates_limit_blocked_rows_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_dir = Path(temporary_directory) / "state"
            MultiSessionRegistry(state_dir)
            database_file = state_dir / "monitor.sqlite3"
            connection = sqlite3.connect(database_file)
            try:
                connection.execute(
                    """
                    INSERT INTO sessions (
                        thread_id, session_id, source, status, confidence,
                        first_seen_at, last_seen_at, pids_json,
                        process_start_tokens_json, last_offset, last_error,
                        quota_blocked_at, blocked_limit_ids_json,
                        next_attempt_at, auto_resume, resume_attempts,
                        terminal, metadata_json, updated_at
                    ) VALUES
                    (
                        'thread-empty', 'session-empty', 'cli', 'limit_blocked',
                        'persisted', 10, 20, '[]', '[]', 0, '额度限制事件',
                        15, '[]', 99, 1, 0, 0, '{}', 20
                    ),
                    (
                        'thread-live', 'session-live', 'cli', 'limit_blocked',
                        'persisted', 10, 20, '[11]', '[]', 0,
                        'Codex 额度限制事件（turn.failed）', 15, '[]', 99, 1, 0,
                        0, '{}', 20
                    )
                    """
                )
                connection.commit()
            finally:
                connection.close()

            first = MultiSessionRegistry(state_dir)
            empty = first.get_session("thread-empty")
            live = first.get_session("thread-live")
            second = MultiSessionRegistry(state_dir)
            empty_again = second.get_session("thread-empty")
            live_again = second.get_session("thread-live")
            leftover = sqlite3.connect(database_file)
            try:
                remaining = leftover.execute(
                    "SELECT COUNT(*) FROM sessions WHERE status = 'limit_blocked'"
                ).fetchone()[0]
            finally:
                leftover.close()

        self.assertIsNotNone(empty)
        assert empty is not None
        self.assertEqual(empty.status, SessionStatus.ORPHANED)
        self.assertFalse(empty.auto_resume)
        self.assertIsNone(empty.next_attempt_at)
        self.assertEqual(empty.last_error, "额度限制事件")
        self.assertEqual(empty.quota_blocked_at, 15)
        self.assertIsNotNone(live)
        assert live is not None
        self.assertEqual(live.status, SessionStatus.RUNNING)
        self.assertTrue(live.auto_resume)
        self.assertIsNone(live.next_attempt_at)
        self.assertEqual(live.pids, (11,))
        self.assertEqual(live.last_error, "Codex 额度限制事件（turn.failed）")
        self.assertEqual(live.quota_blocked_at, 15)
        self.assertEqual(empty_again.status, empty.status)
        self.assertEqual(empty_again.auto_resume, empty.auto_resume)
        self.assertEqual(live_again.status, live.status)
        self.assertEqual(live_again.pids, live.pids)
        self.assertEqual(remaining, 0)

    def test_migrates_existing_database_before_saving_recovery_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_dir = Path(temporary_directory) / "state"
            state_dir.mkdir()
            database_file = state_dir / "monitor.sqlite3"
            connection = sqlite3.connect(database_file)
            try:
                connection.execute(
                    """
                    CREATE TABLE sessions (
                        thread_id TEXT PRIMARY KEY,
                        session_id TEXT NOT NULL,
                        jsonl_path TEXT,
                        cwd TEXT,
                        source TEXT NOT NULL,
                        status TEXT NOT NULL,
                        confidence TEXT NOT NULL,
                        first_seen_at REAL NOT NULL,
                        last_seen_at REAL NOT NULL,
                        pids_json TEXT NOT NULL,
                        process_start_tokens_json TEXT NOT NULL,
                        last_offset INTEGER NOT NULL,
                        last_event_at REAL,
                        last_event_type TEXT,
                        last_error TEXT,
                        quota_reset_at REAL,
                        blocked_limit_ids_json TEXT NOT NULL,
                        next_attempt_at REAL,
                        auto_resume INTEGER NOT NULL,
                        resume_attempts INTEGER NOT NULL,
                        parent_thread_id TEXT,
                        root_thread_id TEXT,
                        last_exit_code INTEGER,
                        terminal INTEGER NOT NULL,
                        metadata_json TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    )
                    """
                )
                connection.commit()
            finally:
                connection.close()

            registry = MultiSessionRegistry(state_dir)
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-migrated",
                    session_id="session-migrated",
                    jsonl_path=None,
                    cwd=None,
                    source="cli",
                    status=SessionStatus.COMPLETED,
                    confidence=DetectionConfidence.PERSISTED,
                    first_seen_at=1,
                    last_seen_at=2,
                    terminal=True,
                    quota_blocked_at=1.5,
                    last_resume_started_at=2,
                    last_resume_finished_at=3,
                    last_resume_result="success",
                )
            )
            restored = registry.get_session("thread-migrated")

        self.assertEqual(restored.last_resume_result, "success")
        self.assertEqual(restored.quota_blocked_at, 1.5)

    def test_backfills_success_from_previous_resume_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            state_dir = Path(temporary_directory) / "state"
            registry = MultiSessionRegistry(state_dir)
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-previous",
                    session_id="session-previous",
                    jsonl_path=None,
                    cwd=None,
                    source="cli",
                    status=SessionStatus.COMPLETED,
                    confidence=DetectionConfidence.PERSISTED,
                    first_seen_at=1,
                    last_seen_at=3,
                    resume_attempts=1,
                    terminal=True,
                )
            )
            connection = sqlite3.connect(registry.database_file)
            try:
                connection.execute(
                    """
                    INSERT INTO resume_attempts (
                        thread_id, started_at, finished_at, returncode, error
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    ("thread-previous", 2, 3, 0, None),
                )
                connection.commit()
            finally:
                connection.close()

            reloaded = MultiSessionRegistry(state_dir)
            recoveries = reloaded.list_recovery_sessions()

        self.assertEqual(len(recoveries), 1)
        self.assertEqual(recoveries[0].last_resume_result, "success")
        self.assertEqual(recoveries[0].last_resume_started_at, 2)
        self.assertEqual(recoveries[0].last_resume_finished_at, 3)


class RetentionCleanupTests(unittest.TestCase):
    """验证会话历史清理只删已结束且无恢复历史的旧会话。"""

    @staticmethod
    def _session(
        thread_id: str,
        status: SessionStatus,
        last_seen_at: float,
        **kwargs: object,
    ) -> TrackedSession:
        """构造一条最小会话记录。"""

        return TrackedSession(
            thread_id=thread_id,
            session_id=f"session-{thread_id}",
            jsonl_path=f"/tmp/{thread_id}.jsonl",
            cwd="/tmp",
            source="cli",
            status=status,
            confidence=DetectionConfidence.PERSISTED,
            first_seen_at=last_seen_at,
            last_seen_at=last_seen_at,
            **kwargs,  # type: ignore[arg-type]
        )

    def test_delete_finished_sessions_before_only_removes_old_finished(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.upsert_session(
                self._session("thread-active", SessionStatus.RUNNING, 10)
            )
            registry.upsert_session(
                self._session(
                    "thread-blocked",
                    SessionStatus.COMPLETED,
                    10,
                    quota_blocked_at=50,
                )
            )
            registry.upsert_session(
                self._session(
                    "thread-resumed",
                    SessionStatus.COMPLETED,
                    10,
                    resume_attempts=1,
                )
            )
            registry.upsert_session(
                self._session(
                    "thread-old",
                    SessionStatus.COMPLETED,
                    10,
                    last_event_at=20,
                )
            )
            registry.upsert_session(
                self._session(
                    "thread-recent",
                    SessionStatus.COMPLETED,
                    200,
                    last_event_at=150,
                )
            )
            registry.upsert_session(
                self._session(
                    "thread-edge",
                    SessionStatus.COMPLETED,
                    100,
                    last_event_at=100,
                )
            )
            # thread-old 的恢复历史没有外键约束,必须随会话行一起级联删除。
            registry.record_resume_attempt("thread-old", 5, 6, 0, None)

            total = registry.count_sessions()
            expired = registry.count_finished_sessions_before(100)
            deleted = registry.delete_finished_sessions_before(100)
            remaining = registry.count_sessions()
            with closing(sqlite3.connect(registry.db_path)) as connection:
                orphan_attempts = connection.execute(
                    "SELECT COUNT(*) FROM resume_attempts WHERE thread_id = ?",
                    ("thread-old",),
                ).fetchone()[0]
                kept_attempts = connection.execute(
                    "SELECT COUNT(*) FROM resume_attempts"
                ).fetchone()[0]
            kept_ids = [
                session.thread_id for session in registry.list_sessions()
            ]

        self.assertEqual(total, 6)
        self.assertEqual(expired, 1)
        self.assertEqual(deleted, 1)
        self.assertEqual(remaining, 5)
        # 活动会话、有额度阻塞/恢复历史的会话、边界和新会话都保留。
        self.assertEqual(
            sorted(kept_ids),
            [
                "thread-active",
                "thread-blocked",
                "thread-edge",
                "thread-recent",
                "thread-resumed",
            ],
        )
        self.assertEqual(orphan_attempts, 0)
        self.assertEqual(kept_attempts, 0)

    def test_vacuum_keeps_database_readable_and_writable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.upsert_session(
                self._session("thread-old", SessionStatus.COMPLETED, 10)
            )

            registry.delete_finished_sessions_before(100)
            registry.vacuum()
            registry.upsert_session(
                self._session("thread-new", SessionStatus.RUNNING, 200)
            )
            restored = registry.get_session("thread-new")

        self.assertIsNotNone(restored)
        assert restored is not None
        self.assertEqual(restored.thread_id, "thread-new")


class QuotaDayBaselineRegistryTests(unittest.TestCase):
    """验证额度日基线的持久化、跨日覆盖和旧快照保护。"""

    OBSERVED_AT = local_day_start(1_800_000_000.0) + 3600.0
    RESETS_AT = OBSERVED_AT + 3600.0

    def snapshot(
        self,
        observed_at: float,
        used_percent: float = 22.0,
        resets_at: float | None = None,
    ) -> QuotaSnapshot:
        return QuotaSnapshot(
            observed_at=observed_at,
            windows=(
                QuotaWindow(
                    limit_id="codex",
                    name="primary",
                    used_percent=used_percent,
                    window_minutes=300.0,
                    resets_at=self.RESETS_AT if resets_at is None else resets_at,
                ),
            ),
        )

    def test_round_trip_keeps_the_first_baseline_of_the_day(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.save_quota(self.snapshot(self.OBSERVED_AT, used_percent=10.0))
            registry.save_quota(
                self.snapshot(self.OBSERVED_AT + 60.0, used_percent=22.0)
            )
            baselines = registry.load_quota_day_baseline(
                local_day_key(self.OBSERVED_AT)
            )

        baseline = baselines[("codex", "primary")]
        self.assertEqual(baseline.used_percent, 10.0)
        self.assertEqual(baseline.resets_at, self.RESETS_AT)
        self.assertEqual(baseline.observed_at, self.OBSERVED_AT + 60.0)

    def test_cross_day_snapshot_overwrites_the_old_row(self) -> None:
        first_day = self.OBSERVED_AT
        second_day = self.OBSERVED_AT + 86400.0
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.save_quota(self.snapshot(first_day, used_percent=10.0))
            registry.save_quota(self.snapshot(second_day, used_percent=5.0))
            first = registry.load_quota_day_baseline(local_day_key(first_day))
            second = registry.load_quota_day_baseline(local_day_key(second_day))

        self.assertEqual(first, {})
        self.assertEqual(second[("codex", "primary")].used_percent, 5.0)

    def test_late_old_snapshot_does_not_downgrade_the_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.save_quota(self.snapshot(self.OBSERVED_AT, used_percent=10.0))
            registry.save_quota(
                self.snapshot(self.OBSERVED_AT + 120.0, used_percent=22.0)
            )
            # 同一自然日里迟到的旧快照：不能把基线改回 99% 或更早的观察时间。
            registry.save_quota(
                self.snapshot(self.OBSERVED_AT + 60.0, used_percent=99.0)
            )
            baseline = registry.load_quota_day_baseline(
                local_day_key(self.OBSERVED_AT)
            )[("codex", "primary")]

        self.assertEqual(baseline.used_percent, 10.0)
        self.assertEqual(baseline.observed_at, self.OBSERVED_AT + 120.0)

    def test_future_reset_shift_does_not_zero_the_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.save_quota(self.snapshot(self.OBSERVED_AT, used_percent=10.0))
            registry.save_quota(
                self.snapshot(
                    self.OBSERVED_AT + 60.0,
                    used_percent=20.0,
                    resets_at=self.RESETS_AT + 3600.0,
                )
            )
            baseline = registry.load_quota_day_baseline(
                local_day_key(self.OBSERVED_AT)
            )[("codex", "primary")]

        self.assertEqual(baseline.used_percent, 10.0)
        self.assertEqual(baseline.high_water_percent, 20.0)
        self.assertEqual(baseline.carried_percent, 0.0)
        self.assertEqual(baseline.resets_at, self.RESETS_AT + 3600.0)

    def test_usage_dip_does_not_shrink_today(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.save_quota(self.snapshot(self.OBSERVED_AT, used_percent=10.0))
            registry.save_quota(
                self.snapshot(self.OBSERVED_AT + 60.0, used_percent=22.0)
            )
            registry.save_quota(
                self.snapshot(self.OBSERVED_AT + 120.0, used_percent=15.0)
            )
            baseline = registry.load_quota_day_baseline(
                local_day_key(self.OBSERVED_AT)
            )[("codex", "primary")]

        self.assertEqual(baseline.used_percent, 10.0)
        self.assertEqual(baseline.high_water_percent, 22.0)
        self.assertEqual(quota_day_today_percent(baseline), 12.0)

    def test_real_reset_keeps_prior_consumption(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.save_quota(self.snapshot(self.OBSERVED_AT, used_percent=10.0))
            registry.save_quota(
                self.snapshot(self.OBSERVED_AT + 60.0, used_percent=22.0)
            )
            observed_at = self.RESETS_AT
            registry.save_quota(
                self.snapshot(
                    observed_at,
                    used_percent=3.0,
                    resets_at=observed_at + 18000.0,
                )
            )
            baseline = registry.load_quota_day_baseline(
                local_day_key(self.OBSERVED_AT)
            )[("codex", "primary")]

        self.assertEqual(baseline.used_percent, 0.0)
        self.assertEqual(baseline.carried_percent, 12.0)
        self.assertEqual(baseline.high_water_percent, 3.0)
        self.assertEqual(quota_day_today_percent(baseline), 15.0)

    def test_legacy_schema_migrates_and_reread_matches(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            state = Path(temporary_directory) / "state"
            state.mkdir()
            database = state / "monitor.sqlite3"
            day_key = local_day_key(self.OBSERVED_AT)
            # 中文注释：sqlite3 的 with 只提交事务，不关闭连接。Windows 不能删除
            # 仍被打开的数据库文件，临时目录清理会因此失败。
            connection = sqlite3.connect(database)
            try:
                connection.execute(
                    """
                    CREATE TABLE quota_day_baseline (
                        limit_id TEXT NOT NULL,
                        name TEXT NOT NULL,
                        day_key TEXT NOT NULL,
                        used_percent REAL NOT NULL,
                        resets_at REAL,
                        observed_at REAL NOT NULL,
                        PRIMARY KEY (limit_id, name)
                    )
                    """
                )
                connection.execute(
                    """
                    INSERT INTO quota_day_baseline (
                        limit_id, name, day_key, used_percent, resets_at, observed_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (
                        "codex",
                        "primary",
                        day_key,
                        10.0,
                        self.RESETS_AT,
                        self.OBSERVED_AT,
                    ),
                )
                connection.commit()
            finally:
                connection.close()
            registry = MultiSessionRegistry(state)
            migrated = registry.load_quota_day_baseline(day_key)[("codex", "primary")]
            self.assertEqual(migrated.high_water_percent, 10.0)
            self.assertEqual(migrated.carried_percent, 0.0)
            registry.save_quota(
                self.snapshot(self.OBSERVED_AT + 30.0, used_percent=22.0)
            )
            today = quota_day_today_percent(
                registry.load_quota_day_baseline(day_key)[("codex", "primary")]
            )
            reopened = MultiSessionRegistry(state)
            again = quota_day_today_percent(
                reopened.load_quota_day_baseline(day_key)[("codex", "primary")]
            )

        self.assertGreater(today, 0.0)
        self.assertEqual(again, today)


class VisibleSessionsTests(unittest.TestCase):
    """验证 Dashboard 可见会话在 SQL 层过滤。"""

    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.registry = MultiSessionRegistry(
            Path(temporary_directory.name) / "state"
        )
        self.now = time.time()
        self.since = self.now - 24 * 3600.0

    def add(
        self,
        thread_id: str,
        status: SessionStatus,
        age_hours: float,
        jsonl_path: str | None = "/tmp/session.jsonl",
    ) -> None:
        last_seen_at = self.now - age_hours * 3600.0
        self.registry.upsert_session(
            TrackedSession(
                thread_id=thread_id,
                session_id=thread_id,
                jsonl_path=jsonl_path,
                cwd="/tmp",
                source="cli",
                status=status,
                confidence=DetectionConfidence.PERSISTED,
                first_seen_at=last_seen_at,
                last_seen_at=last_seen_at,
            )
        )

    def visible_ids(self) -> list[str]:
        return [
            item.thread_id
            for item in self.registry.list_visible_sessions(self.since)
        ]

    def test_returns_active_sessions_however_old(self) -> None:
        active = [status for status in SessionStatus if _is_active(status)]
        for status in active:
            self.add(status.value, status, age_hours=24 * 30, jsonl_path=None)

        self.assertCountEqual(
            self.visible_ids(), [status.value for status in active]
        )

    def test_filters_finished_sessions_by_age_and_log_file(self) -> None:
        self.add("recent", SessionStatus.COMPLETED, age_hours=1)
        self.add("expired", SessionStatus.COMPLETED, age_hours=25)
        self.add("no-path", SessionStatus.FAILED, age_hours=1, jsonl_path=None)
        self.add("empty-path", SessionStatus.FAILED, age_hours=1, jsonl_path="")

        self.assertEqual(self.visible_ids(), ["recent"])

    def test_orders_by_last_seen_and_matches_python_filter(self) -> None:
        self.add("old-active", SessionStatus.RUNNING, age_hours=48)
        self.add("tie-b", SessionStatus.COMPLETED, age_hours=2)
        self.add("tie-a", SessionStatus.RUNNING, age_hours=2)
        self.add("newest", SessionStatus.ORPHANED, age_hours=1)
        self.add("expired", SessionStatus.UNKNOWN, age_hours=30)

        expected = [
            item.thread_id
            for item in _visible_sessions(self.registry.list_sessions())
        ]

        visible = self.visible_ids()
        self.assertEqual(visible, expected)
        self.assertEqual(visible, ["newest", "tie-b", "tie-a", "old-active"])


class ProtectDatabaseFilesTests(unittest.TestCase):
    """验证数据库文件权限检查的节流。"""

    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.state_dir = Path(temporary_directory.name) / "state"

    def test_checks_at_most_once_per_interval(self) -> None:
        with (
            mock.patch.object(
                registry_module.time, "monotonic", return_value=1000.0
            ) as monotonic,
            mock.patch.object(
                MultiSessionRegistry, "_protect_database_files"
            ) as protect,
        ):
            registry = MultiSessionRegistry(self.state_dir)
            for _ in range(5):
                registry.get_session("missing")
            self.assertEqual(protect.call_count, 1)

            monotonic.return_value = 1061.0
            registry.get_session("missing")
            registry.get_session("missing")
            self.assertEqual(protect.call_count, 2)

    @requires_chmod
    def test_new_database_is_private(self) -> None:
        registry = MultiSessionRegistry(self.state_dir)

        self.assertEqual(
            stat.S_IMODE(registry.database_file.stat().st_mode), 0o600
        )


def _is_active(status: SessionStatus) -> bool:
    return TrackedSession(
        thread_id="probe",
        session_id="probe",
        jsonl_path=None,
        cwd=None,
        source="cli",
        status=status,
        confidence=DetectionConfidence.PERSISTED,
        first_seen_at=0,
        last_seen_at=0,
    ).is_active


if __name__ == "__main__":
    unittest.main()
