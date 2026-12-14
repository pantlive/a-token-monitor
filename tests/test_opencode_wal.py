"""OpenCode SQLite WAL 模式下的增量感知与读取失败处理。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from a_token_monitor.local_agents import read_opencode_usage
from a_token_monitor.usage import UsageAggregator


_MOMENT = 1_780_000_000.0


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.executescript(
        """
        CREATE TABLE session (
            id TEXT PRIMARY KEY,
            directory TEXT,
            time_created INTEGER,
            time_updated INTEGER
        );
        CREATE TABLE message (
            id TEXT PRIMARY KEY,
            session_id TEXT,
            time_created INTEGER,
            time_updated INTEGER,
            data TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO session VALUES (?, ?, ?, ?)",
        ("s1", "/work/app", 1, 1),
    )


def _insert_assistant(connection: sqlite3.Connection, message_id: str, offset: int) -> None:
    created = int(_MOMENT * 1000) - offset
    connection.execute(
        "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
        (
            message_id,
            "s1",
            created,
            created,
            json.dumps(
                {
                    "role": "assistant",
                    "modelID": "muse-spark",
                    "tokens": {
                        "input": 10,
                        "output": 4,
                        "reasoning": 0,
                        "cache": {"read": 0, "write": 0},
                    },
                }
            ),
        ),
    )
    connection.commit()


class OpenCodeWalTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        root = Path(self._temporary.name)
        self.home = root / "opencode"
        self.home.mkdir()
        self.database = self.home / "opencode.db"
        # 中文注释：模拟 OpenCode 长驻写连接：开启 WAL、关闭自动 checkpoint，
        # 连接一直不关，新提交只落在 -wal 文件里。
        self.writer = sqlite3.connect(self.database)
        self.writer.execute("PRAGMA journal_mode=WAL")
        self.writer.execute("PRAGMA wal_autocheckpoint=0")
        _create_schema(self.writer)
        _insert_assistant(self.writer, "assistant-1", 0)
        self.writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.aggregator = UsageAggregator(
            homes={"opencode": (self.home,)},
            cache_path=root / "usage-index.sqlite3",
        )

    def tearDown(self) -> None:
        self.aggregator.close()
        self.writer.close()
        self._temporary.cleanup()

    def _indexed_count(self) -> int:
        cached = self.aggregator._cache.get(self.database)
        return 0 if cached is None else len(cached.deltas)

    def test_uncheckpointed_wal_commit_is_indexed(self) -> None:
        snapshot = self.aggregator.refresh_index({}, now=_MOMENT)
        self.assertTrue(snapshot["indexing"]["complete"])
        self.assertEqual(self._indexed_count(), 1)

        before = self.database.stat()
        _insert_assistant(self.writer, "assistant-2", 1)
        after = self.database.stat()
        # 前提：主库签名没变，新增只在 WAL 里。
        self.assertEqual(
            (before.st_ino, before.st_mtime_ns, before.st_size),
            (after.st_ino, after.st_mtime_ns, after.st_size),
        )
        self.assertGreater(Path(f"{self.database}-wal").stat().st_size, 0)
        events = read_opencode_usage(self.database)
        assert events is not None
        self.assertEqual(len(events), 2)

        snapshot = self.aggregator.refresh_index({}, now=_MOMENT)
        self.assertTrue(snapshot["indexing"]["complete"])
        self.assertEqual(self._indexed_count(), 2)
        today = next(item for item in snapshot["periods"] if item["key"] == "today")
        self.assertEqual(today["accounts"][0]["total_tokens"], 28)

        # 重建实例后从持久索引读到的也是 2 条，且签名一致不会被重读。
        fresh = UsageAggregator(
            homes={"opencode": (self.home,)},
            cache_path=Path(self._temporary.name) / "usage-index.sqlite3",
        )
        try:
            snapshot = fresh.refresh_index({}, now=_MOMENT)
            self.assertTrue(snapshot["indexing"]["complete"])
            self.assertEqual(snapshot["indexing"]["read_bytes_this_refresh"], 0)
            self.assertEqual(len(fresh._cache[self.database].deltas), 2)
        finally:
            fresh.close()

    def test_query_failure_keeps_previous_cache(self) -> None:
        self.aggregator.refresh_index({}, now=_MOMENT)
        self.assertEqual(self._indexed_count(), 1)
        _insert_assistant(self.writer, "assistant-2", 1)

        with mock.patch(
            "a_token_monitor.usage.readers.read_opencode_usage",
            return_value=None,
        ):
            snapshot = self.aggregator.refresh_index({}, now=_MOMENT)
            # 读取失败不是空库：旧的 1 条保留，进度仍为未完成以便重试。
            self.assertEqual(self._indexed_count(), 1)
            self.assertFalse(snapshot["indexing"]["complete"])
            store = self.aggregator._persistent
            assert store is not None
            persisted = store.load(self.database)
            assert persisted is not None
            self.assertEqual(len(persisted.deltas), 1)

        snapshot = self.aggregator.refresh_index({}, now=_MOMENT)
        self.assertTrue(snapshot["indexing"]["complete"])
        self.assertEqual(self._indexed_count(), 2)

    def test_repeated_failures_eventually_complete_with_old_values(self) -> None:
        self.aggregator.refresh_index({}, now=_MOMENT)
        _insert_assistant(self.writer, "assistant-2", 1)
        with mock.patch(
            "a_token_monitor.usage.readers.read_opencode_usage",
            return_value=None,
        ):
            for _ in range(2):
                snapshot = self.aggregator.refresh_index({}, now=_MOMENT)
                self.assertFalse(snapshot["indexing"]["complete"])
            snapshot = self.aggregator.refresh_index({}, now=_MOMENT)
            self.assertTrue(snapshot["indexing"]["complete"])
            self.assertEqual(self._indexed_count(), 1)
        # 库再次变化后重新整库读取。
        _insert_assistant(self.writer, "assistant-3", 2)
        self.aggregator.refresh_index({}, now=_MOMENT)
        self.assertEqual(self._indexed_count(), 3)

    def test_database_without_tables_is_legal_empty(self) -> None:
        empty = Path(self._temporary.name) / "empty.db"
        sqlite3.connect(empty).close()
        self.assertEqual(read_opencode_usage(empty), ())


if __name__ == "__main__":
    unittest.main()
