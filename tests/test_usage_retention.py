"""归档/清理后的用量保留：统计不归零、恢复不翻倍、移除目录仍清理。"""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from a_token_monitor.providers import home_keys
from a_token_monitor.registry import MultiSessionRegistry
from a_token_monitor.usage import UsageAggregator
from a_token_monitor.usage.store import _UsageIndexStore

_TOTAL = 1300


def _iso(timestamp: float) -> str:
    return (
        datetime.fromtimestamp(timestamp, timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _timestamp(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def _session_path(home: Path, session_id: str, when: float) -> Path:
    stamp = datetime.fromtimestamp(when, timezone.utc)
    return (
        home
        / "sessions"
        / stamp.strftime("%Y")
        / stamp.strftime("%m")
        / stamp.strftime("%d")
        / f"rollout-{stamp.strftime('%Y-%m-%dT%H-%M-%S')}-{session_id}.jsonl"
    )


def _write_session(path: Path, when: float, total: int = _TOTAL) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [
        {
            "timestamp": _iso(when - 10),
            "type": "session_meta",
            "payload": {"id": path.stem.rsplit("-", 5)[-5:], "cwd": "/workspace/demo"},
        },
        {
            "timestamp": _iso(when - 9),
            "type": "event_msg",
            "payload": {"thread_settings": {"model": "gpt-5.6-luna"}},
        },
        {
            "timestamp": _iso(when - 8),
            "type": "event_msg",
            "payload": {
                "info": {
                    "total_token_usage": {
                        "input_tokens": total - 300,
                        "cached_input_tokens": 100,
                        "output_tokens": 300,
                        "reasoning_output_tokens": 10,
                        "total_tokens": total,
                    }
                }
            },
        },
    ]
    path.write_text(
        "\n".join(json.dumps(line) for line in lines) + "\n",
        encoding="utf-8",
    )


def _homes() -> dict[str, tuple[Path, ...]]:
    return {key: () for key in home_keys()}


def _metadata(home: Path, name: str = "codex") -> dict[str, dict[str, str]]:
    return {
        name: {
            "account_id": f"account-{name}",
            "profile_name": name,
            "codex_home": str(home),
        }
    }


def _daily_tokens(snapshot: dict[str, object]) -> int:
    daily = snapshot.get("daily") or []
    return sum(int(item.get("total_tokens") or 0) for item in daily)


class UsageRetentionTests(unittest.TestCase):
    """用量统计在源文件消失后仍保留，恢复后不重复。"""

    def _aggregator(self, root: Path) -> UsageAggregator:
        return UsageAggregator(
            cache_path=root / "state" / "usage-index.sqlite3",
            homes=_homes(),
            discovery_interval=0.001,
            refresh_interval=0.001,
        )

    def test_deleted_session_keeps_usage_across_restart(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            session = _session_path(home, "11111111-1111-4111-8111-111111111111", 1_787_000_000)
            _write_session(session, 1_787_000_000)
            registry = MultiSessionRegistry(root / "registry")
            metadata = _metadata(home)
            first = self._aggregator(root)
            snapshot = first.snapshot({"codex": registry}, metadata, now=1_787_000_000)
            before = _daily_tokens(snapshot)
            session.unlink()
            second = self._aggregator(root)
            after = _daily_tokens(
                second.snapshot({"codex": registry}, metadata, now=1_787_000_000)
            )
            first.close()
            second.close()

        self.assertGreater(before, 0)
        self.assertEqual(before, after)

    def test_restored_session_is_not_double_counted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            session = _session_path(home, "22222222-2222-4222-8222-222222222222", 1_787_000_000)
            _write_session(session, 1_787_000_000)
            content = session.read_bytes()
            registry = MultiSessionRegistry(root / "registry")
            metadata = _metadata(home)
            aggregator = self._aggregator(root)
            before = _daily_tokens(
                aggregator.snapshot({"codex": registry}, metadata, now=1_787_000_000)
            )
            session.unlink()
            aggregator.snapshot({"codex": registry}, metadata, now=1_787_000_000)
            session.parent.mkdir(parents=True, exist_ok=True)
            session.write_bytes(content)
            aggregator.update_homes(_homes())
            after = _daily_tokens(
                aggregator.snapshot({"codex": registry}, metadata, now=1_787_000_000)
            )
            aggregator.close()

        self.assertEqual(before, after)

    def test_removed_scan_root_is_still_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            first_home = root / "home-a"
            second_home = root / "home-b"
            first_session = _session_path(
                first_home, "33333333-3333-4333-8333-333333333333", 1_787_000_000
            )
            second_session = _session_path(
                second_home, "44444444-4444-4444-8444-444444444444", 1_787_000_000
            )
            _write_session(first_session, 1_787_000_000)
            _write_session(second_session, 1_787_000_000)
            registry = MultiSessionRegistry(root / "registry")
            metadata = {
                "a": {
                    "account_id": "account-a",
                    "profile_name": "a",
                    "codex_home": str(first_home),
                },
                "b": {
                    "account_id": "account-b",
                    "profile_name": "b",
                    "codex_home": str(second_home),
                },
            }
            aggregator = self._aggregator(root)
            aggregator.snapshot({"a": registry}, metadata, now=1_787_000_000)
            store = _UsageIndexStore(root / "state" / "usage-index.sqlite3")
            self.assertIsNotNone(store.load(first_session))
            # 移除 home-b 的扫描范围后，它的记录应被清掉；home-a 保留。
            aggregator.snapshot(
                {"a": registry},
                {"a": metadata["a"]},
                now=1_787_000_000,
            )
            remaining_b = store.load(second_session)
            remaining_a = store.load(first_session)
            aggregator.close()

        self.assertIsNone(remaining_b)
        self.assertIsNotNone(remaining_a)

    def test_same_codex_session_id_at_new_path_replaces_old_record(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home_a = root / "home-a"
            home_b = root / "home-b"
            session_id = "55555555-5555-4555-8555-555555555555"
            old_path = _session_path(home_a, session_id, 1_787_000_000)
            _write_session(old_path, 1_787_000_000)
            registry = MultiSessionRegistry(root / "registry")
            aggregator = self._aggregator(root)
            aggregator.snapshot(
                {"a": registry}, _metadata(home_a, "a"), now=1_787_000_000
            )
            old_path.unlink()
            new_path = _session_path(home_b, session_id, 1_787_000_000)
            _write_session(new_path, 1_787_000_000)
            metadata = {
                "a": {
                    "account_id": "account-a",
                    "profile_name": "a",
                    "codex_home": str(home_a),
                },
                "b": {
                    "account_id": "account-b",
                    "profile_name": "b",
                    "codex_home": str(home_b),
                },
            }
            snapshot = aggregator.snapshot(
                {"a": registry, "b": registry}, metadata, now=1_787_000_000
            )
            store = _UsageIndexStore(root / "state" / "usage-index.sqlite3")
            old_record = store.load(old_path)
            new_record = store.load(new_path)
            tokens = _daily_tokens(snapshot)
            aggregator.close()

        self.assertIsNone(old_record)
        self.assertIsNotNone(new_record)
        self.assertEqual(tokens, _TOTAL)

    def test_retained_sources_are_loaded_once_per_source_change(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            session = _session_path(
                home, "66666666-6666-4666-8666-666666666666", 1_787_000_000
            )
            _write_session(session, 1_787_000_000)
            registry = MultiSessionRegistry(root / "registry")
            metadata = _metadata(home)
            aggregator = self._aggregator(root)
            aggregator.snapshot({"codex": registry}, metadata, now=1_787_000_000)
            session.unlink()
            with mock.patch(
                "a_token_monitor.usage.store._UsageIndexStore.missing_with_details",
                wraps=aggregator._persistent.missing_with_details,
            ) as missing:
                aggregator.snapshot({"codex": registry}, metadata, now=1_787_000_100)
                aggregator.snapshot({"codex": registry}, metadata, now=1_787_000_200)
                calls = missing.call_count
            aggregator.close()

        self.assertEqual(calls, 1)


class UsageVersionUpgradeTests(unittest.TestCase):
    """解析版本升级保留已消失文件的记录，并作废签名。"""

    def test_missing_record_keeps_invalid_checkpoint_after_upgrade(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            session = _session_path(
                home, "77777777-7777-4777-8777-777777777777", 1_787_000_000
            )
            _write_session(session, 1_787_000_000)
            index = root / "state" / "usage-index.sqlite3"
            store = _UsageIndexStore(index)
            from a_token_monitor.usage.records import (
                TokenUsage,
                UsageDelta,
                _CachedFile,
                _UsageParseState,
            )

            delta = UsageDelta(
                timestamp=1_787_000_000.0,
                model="gpt-5.6-luna",
                usage=TokenUsage(input_tokens=100, output_tokens=20, total_tokens=120),
            )
            store.save(
                session,
                _CachedFile(
                    signature=(1, 1, 1),
                    next_offset=10,
                    total_deltas=(delta,),
                    fallback_deltas=(),
                    state=_UsageParseState(has_total_usage=True),
                ),
                (delta,),
                (),
                replace_deltas=True,
            )
            session.unlink()
            with sqlite3.connect(index) as connection:
                connection.execute(
                    "UPDATE usage_meta SET value = '0' WHERE key = 'parser_version'"
                )
            upgraded = _UsageIndexStore(index)
            with sqlite3.connect(index) as connection:
                row = connection.execute(
                    "SELECT inode, next_offset FROM usage_file_state WHERE path = ?",
                    (str(session),),
                ).fetchone()
            loaded = upgraded.load(session)
            aggregator = UsageAggregator(
                cache_path=index,
                homes=_homes(),
                discovery_interval=0.001,
                refresh_interval=0.001,
            )
            snapshot = aggregator.snapshot(
                {"codex": MultiSessionRegistry(root / "registry")},
                _metadata(home),
                now=1_787_000_000,
            )
            tokens = _daily_tokens(snapshot)
            aggregator.close()

        self.assertIsNotNone(row)
        self.assertEqual(row, (0, 0))
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.signature, (0, 0, 0))
        # 文件已消失，明细保留，升级后统计不归零。
        self.assertEqual(len(loaded.total_deltas), 1)
        self.assertEqual(loaded.total_deltas[0].usage.total_tokens, 120)
        self.assertEqual(tokens, 120)


if __name__ == "__main__":
    unittest.main()
