"""共享用量索引的一致性：多实例交错写入、提交失败恢复、进程重启和版本升级。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from a_token_monitor.registry import MultiSessionRegistry
from a_token_monitor.usage import (
    UsageAggregator,
    UsageIndexCommitError,
    _UsageIndexStore,
)
from a_token_monitor.usage.store import (
    SAVE_CONFLICT,
    SAVE_FAILED,
    SAVE_SAVED,
    _USAGE_INDEX_VERSION,
)

_NOW = (
    datetime.fromisoformat("2026-08-27T12:00:00+00:00")
    .replace(tzinfo=timezone.utc)
    .timestamp()
)


def _usage_line(timestamp: str, total: int) -> str:
    return json.dumps(
        {
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {
                "thread_settings": {"model": "gpt-5.6-luna"},
                "info": {
                    "total_token_usage": {
                        "input_tokens": total,
                        "output_tokens": 0,
                        "total_tokens": total,
                    }
                },
            },
        }
    )


def _metadata(home: Path) -> dict[str, dict[str, str]]:
    return {
        "codex": {
            "account_id": "account-personal",
            "profile_name": "codex",
            "codex_home": str(home),
        }
    }


def _snapshot_tokens(snapshot: dict[str, object]) -> int:
    periods = snapshot["periods"]
    assert isinstance(periods, list)
    for period in periods:
        if period["key"] == "today":
            return sum(account["total_tokens"] for account in period["accounts"])
    raise AssertionError("缺少 today 时间窗口")


def _row_tokens(row: object) -> int:
    return int(json.loads(row.usage_json)["total_tokens"])  # type: ignore[attr-defined]


class UsageIndexConsistencyTests(unittest.TestCase):
    """原始记录、检索结果和快照合计必须一致。"""

    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.root = Path(self._temporary.name)
        self.home = self.root / ".codex"
        self.registry = MultiSessionRegistry(self.root / "state")
        self.cache_path = self.root / "state" / "usage-index.sqlite3"
        self.session = self.home / "sessions" / "session.jsonl"
        self.session.parent.mkdir(parents=True)
        self.session.write_text(
            _usage_line("2026-08-27T01:00:00Z", 100) + "\n", encoding="utf-8"
        )

    def tearDown(self) -> None:
        self._temporary.cleanup()

    def _append(self, total: int) -> None:
        with self.session.open("a", encoding="utf-8") as handle:
            handle.write(_usage_line("2026-08-27T02:00:00Z", total) + "\n")

    def _aggregator(self, prune_stale: bool = True) -> UsageAggregator:
        return UsageAggregator(
            discovery_interval=60.0,
            refresh_interval=0.01,
            cache_path=self.cache_path,
            prune_stale=prune_stale,
        )

    def _snapshot(self, aggregator: UsageAggregator) -> dict[str, object]:
        return aggregator.snapshot(
            {"codex": self.registry},
            account_metadata=_metadata(self.home),
            now=_NOW,
        )

    def _indexed(self) -> tuple[int, int]:
        """独立打开索引检索，返回（行数, token 合计）。"""

        rows = _UsageIndexStore(self.cache_path).search_deltas()
        return len(rows), sum(_row_tokens(row) for row in rows)

    def _memory_tokens(self, aggregator: UsageAggregator) -> int | None:
        cached = aggregator._cache.get(self.session)
        if cached is None:
            return None
        return sum(delta.usage.total_tokens for delta in cached.deltas)

    def test_interleaved_writers_do_not_append_twice(self) -> None:
        first = self._aggregator()
        self.assertEqual(_snapshot_tokens(self._snapshot(first)), 100)
        self._append(200)

        # 中文注释：另一个实例（一次性命令）先把追加的一行写进共享索引。
        second = self._aggregator(prune_stale=False)
        self.assertEqual(_snapshot_tokens(self._snapshot(second)), 200)
        self.assertEqual(self._indexed(), (2, 200))

        # 中文注释：原实例内存偏移已过期，刷新时必须按数据库检查点重算。
        snapshot = self._snapshot(first)

        self.assertEqual(self._indexed(), (2, 200))
        self.assertEqual(_snapshot_tokens(snapshot), 200)
        self.assertEqual(self._memory_tokens(first), 200)
        self.assertTrue(snapshot["indexing"]["complete"])
        self.assertIsNone(first.index_health()["last_error"])

        # 中文注释：之后继续追加，两个实例轮流刷新也不会重复。
        self._append(350)
        self._snapshot(second)
        third_round = self._snapshot(first)
        self.assertEqual(self._indexed(), (3, 350))
        self.assertEqual(_snapshot_tokens(third_round), 350)

    def test_commit_timeout_recovers_without_losing_or_hiding_usage(self) -> None:
        aggregator = self._aggregator()
        first = self._snapshot(aggregator)
        self.assertEqual(_snapshot_tokens(first), 100)
        self._append(200)

        # 中文注释：另一个连接占着读事务，本轮提交等不到写锁而超时。
        with closing(sqlite3.connect(self.cache_path, isolation_level=None)) as lock:
            lock.execute("BEGIN")
            lock.execute("SELECT COUNT(*) FROM usage_delta").fetchall()
            with self.assertRaises(OSError) as raised:
                self._snapshot(aggregator)
            self.assertIsInstance(raised.exception, UsageIndexCommitError)
            health = aggregator.index_health()
            self.assertIsNotNone(health["last_error"])
            self.assertEqual(health["pending_files"], 1)
            # 中文注释：失败轮次不发布快照，也不在内存里留下未落盘的增量。
            self.assertIs(aggregator.cached_snapshot(), first)
            self.assertIsNone(self._memory_tokens(aggregator))
            lock.execute("ROLLBACK")

        self.assertEqual(self._indexed(), (1, 100))
        recovered = self._snapshot(aggregator)

        self.assertEqual(self._indexed(), (2, 200))
        self.assertEqual(_snapshot_tokens(recovered), 200)
        self.assertEqual(self._memory_tokens(aggregator), 200)
        self.assertTrue(recovered["indexing"]["complete"])
        health = aggregator.index_health()
        self.assertIsNone(health["last_error"])
        self.assertEqual(health["pending_files"], 0)

    def test_failed_file_save_is_retried(self) -> None:
        aggregator = self._aggregator()
        self._snapshot(aggregator)
        self._append(200)
        store = aggregator._persistent
        assert store is not None

        with patch.object(store, "save", return_value=SAVE_FAILED):
            with self.assertRaises(UsageIndexCommitError):
                self._snapshot(aggregator)
        self.assertIsNone(self._memory_tokens(aggregator))
        self.assertEqual(aggregator.index_health()["pending_files"], 1)
        self.assertEqual(self._indexed(), (1, 100))

        recovered = self._snapshot(aggregator)
        self.assertEqual(self._indexed(), (2, 200))
        self.assertEqual(_snapshot_tokens(recovered), 200)
        self.assertEqual(aggregator.index_health()["pending_files"], 0)

    def test_restart_reads_same_totals(self) -> None:
        first = self._aggregator()
        self._snapshot(first)
        self._append(200)
        self._snapshot(self._aggregator(prune_stale=False))
        self._snapshot(first)

        restarted = self._aggregator()
        snapshot = self._snapshot(restarted)

        self.assertEqual(_snapshot_tokens(snapshot), 200)
        self.assertEqual(self._memory_tokens(restarted), 200)
        self.assertEqual(self._indexed(), (2, 200))

    def test_save_rejects_stale_checkpoint(self) -> None:
        aggregator = self._aggregator()
        self._snapshot(aggregator)
        store = _UsageIndexStore(self.cache_path)
        cached = store.load(self.session)
        assert cached is not None
        stale = ((cached.signature[0], cached.signature[1], 1), 1)

        outcome = store.save(
            self.session,
            cached,
            cached.total_deltas,
            (),
            replace_deltas=False,
            expected=stale,
        )
        self.assertEqual(outcome, SAVE_CONFLICT)
        self.assertEqual(self._indexed(), (1, 100))

        with store.transaction() as transaction:
            outcome = store.save(
                self.session,
                cached,
                (),
                (),
                replace_deltas=False,
                expected=(cached.signature, cached.next_offset),
            )
        self.assertEqual(outcome, SAVE_SAVED)
        self.assertTrue(transaction.shared)
        self.assertTrue(transaction.ok)
        self.assertEqual(self._indexed(), (1, 100))

    def test_version_upgrade_drops_duplicated_history(self) -> None:
        self._append(200)
        store = _UsageIndexStore(self.cache_path)
        del store
        # 中文注释：模拟旧版本留下的重复追加：两行一样的 100 token 增量。
        with closing(sqlite3.connect(self.cache_path)) as connection, connection:
            connection.execute(
                "INSERT INTO usage_file_state (path, inode, mtime_ns, file_size, "
                "next_offset, complete, state_json) VALUES (?, 1, 1, 1, 1, 1, '{}')",
                (str(self.session),),
            )
            for timestamp in (1.0, 2.0, 3.0):
                connection.execute(
                    "INSERT INTO usage_delta (path, kind, timestamp, model, "
                    "usage_json) VALUES (?, 'total', ?, 'gpt-5.6-luna', ?)",
                    (
                        str(self.session),
                        timestamp,
                        json.dumps({"input_tokens": 100, "total_tokens": 100}),
                    ),
                )
            connection.execute(
                "UPDATE usage_meta SET value = '6' WHERE key = 'parser_version'"
            )
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM usage_delta").fetchone()[0],
                3,
            )

        self.assertEqual(_USAGE_INDEX_VERSION, 7)
        aggregator = self._aggregator()
        with closing(sqlite3.connect(self.cache_path)) as connection:
            self.assertEqual(
                connection.execute("SELECT COUNT(*) FROM usage_delta").fetchone()[0],
                0,
            )
        snapshot = self._snapshot(aggregator)

        # 中文注释：按原始文件重建，合计等于原始记录的累计 200。
        self.assertEqual(self._indexed(), (2, 200))
        self.assertEqual(_snapshot_tokens(snapshot), 200)


if __name__ == "__main__":
    unittest.main()
