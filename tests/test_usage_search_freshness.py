"""用量检索 / 筛选缓存的新鲜度：首次检索启动索引、写入后失效、清理后同步。"""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from urllib.request import Request, urlopen

from a_token_monitor.dashboard import DashboardConfig, DashboardServer
from a_token_monitor.registry import MultiSessionRegistry
from a_token_monitor.retention import HistoryDataManager
from a_token_monitor.usage import UsageAggregator


_RECORDS = 100
_SESSION_NAME = (
    "rollout-2026-12-10T00-00-00-77777777-7777-4777-8777-777777777777.jsonl"
)


def _iso(timestamp: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(timestamp))


def _usage_line(timestamp: float, total: int) -> str:
    return json.dumps(
        {
            "timestamp": _iso(timestamp),
            "type": "event_msg",
            "payload": {
                "thread_settings": {"model": "gpt-5.6-luna"},
                "info": {
                    "total_token_usage": {
                        "input_tokens": total,
                        "cached_input_tokens": 0,
                        "output_tokens": 0,
                        "total_tokens": total,
                    }
                },
            },
        }
    )


class _Fixture:
    """在临时目录里放一个含 100 条用量记录的 Codex 会话（3 天前）。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.home = root / ".codex"
        self.session = self.home / "sessions" / "2026" / "12" / "10" / _SESSION_NAME
        self.session.parent.mkdir(parents=True)
        self.state_dir = root / "state"
        self.state_dir.mkdir()
        self.index_path = self.state_dir / "usage-index.sqlite3"
        self.registry = MultiSessionRegistry(root / "monitor-state")
        self.registries = {"codex": self.registry}
        self.metadata = {
            "codex": {
                "account_id": "account-personal",
                "profile_name": "codex",
                "codex_home": str(self.home),
            }
        }
        base = time.time() - 3 * 86_400
        lines = [
            json.dumps(
                {
                    "timestamp": _iso(base - 60),
                    "type": "session_meta",
                    "payload": {"cwd": "/workspace/demo"},
                }
            )
        ]
        self.total = 0
        for index in range(_RECORDS):
            self.total += 10
            lines.append(_usage_line(base + index, self.total))
        self.session.write_text("\n".join(lines) + "\n", encoding="utf-8")

    def append_recent(self) -> int:
        self.total += 10
        line = _usage_line(time.time() - 60, self.total) + "\n"
        with self.session.open("a", encoding="utf-8") as handle:
            handle.write(line)
        return len(line.encode("utf-8"))

    def manager(self, usage_days: float) -> HistoryDataManager:
        return HistoryDataManager(
            self.state_dir,
            registries=dict,
            alert_store=None,
            usage_days=usage_days,
            session_days=30.0,
            alert_days=30.0,
            usage_store_path=self.index_path,
        )


def _seven_day_tokens(snapshot: dict) -> int:
    period = next(item for item in snapshot["periods"] if item["key"] == "seven_days")
    return sum(int(account.get("total_tokens") or 0) for account in period["accounts"])


def _wait_complete(aggregator: UsageAggregator, timeout: float = 10.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        indexing = aggregator.cached_snapshot().get("indexing")
        if isinstance(indexing, dict) and indexing.get("complete"):
            return indexing
        time.sleep(0.02)
    raise AssertionError("后台索引没有在限定时间内完成")


class SearchFreshnessTests(unittest.TestCase):
    def test_first_search_starts_indexing_and_results_refresh(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _Fixture(Path(temporary))
            aggregator = UsageAggregator(
                cache_path=fixture.index_path,
                background_indexing=True,
                discovery_interval=0.01,
            )
            try:
                # 新库先检索：结果为空并被缓存。
                before = aggregator.search(group="session")
                facets_before = aggregator.usage_facets()
                self.assertEqual(before["totals"]["records"], 0)
                self.assertEqual(facets_before["records"], 0)
                self.assertIsNone(aggregator.index_health()["worker_alive"])

                aggregator.ensure_indexing(fixture.registries, fixture.metadata)
                self.assertTrue(aggregator.index_health()["worker_alive"])
                _wait_complete(aggregator)

                # 同样条件立即检索：缓存已失效，拿到 100 条；筛选项也不再是 0。
                after = aggregator.search(group="session")
                facets_after = aggregator.usage_facets()
                self.assertEqual(after["totals"]["records"], _RECORDS)
                self.assertEqual(facets_after["records"], _RECORDS)
                self.assertTrue(facets_after["available"])
                self.assertEqual(facets_after["models"], ["gpt-5.6-luna"])
            finally:
                aggregator.close()

    def test_cleanup_syncs_memory_and_keeps_checkpoints(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _Fixture(Path(temporary))
            aggregator = UsageAggregator(
                cache_path=fixture.index_path,
                discovery_interval=0.01,
                refresh_interval=3600.0,
            )
            try:
                snapshot = aggregator.snapshot(fixture.registries, fixture.metadata)
                self.assertTrue(snapshot["indexing"]["complete"])
                self.assertEqual(_seven_day_tokens(snapshot), fixture.total)
                self.assertEqual(aggregator.search()["totals"]["records"], _RECORDS)
                self.assertEqual(aggregator.usage_facets()["records"], _RECORDS)
                offset = aggregator._cache[fixture.session].next_offset

                result = fixture.manager(usage_days=1.0).cleanup()
                self.assertEqual(result["deleted"]["usage"], _RECORDS)
                aggregator.after_retention_cleanup(result["usage_cutoff"])

                # 同一实例：近 7 日、检索、筛选项都归零。
                snapshot = aggregator.snapshot(fixture.registries, fixture.metadata)
                self.assertEqual(_seven_day_tokens(snapshot), 0)
                self.assertEqual(snapshot["indexing"]["read_bytes_this_refresh"], 0)
                self.assertEqual(aggregator.search()["totals"]["records"], 0)
                self.assertEqual(aggregator.usage_facets()["records"], 0)
                # 增量解析检查点保留。
                self.assertEqual(aggregator._cache[fixture.session].next_offset, offset)

                # 之后追加的数据按偏移增量读取，只计入新的一条。
                appended = fixture.append_recent()
                snapshot = aggregator.refresh_index(fixture.registries, fixture.metadata)
                self.assertEqual(snapshot["indexing"]["read_bytes_this_refresh"], appended)
                self.assertEqual(_seven_day_tokens(snapshot), 10)
                self.assertEqual(aggregator.search()["totals"]["records"], 1)
            finally:
                aggregator.close()

    def test_cleanup_without_usage_delete_keeps_memory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _Fixture(Path(temporary))
            # 中文注释：保留 365 天时什么都不删，截止时间仍会给出且不影响数据。
            result = fixture.manager(usage_days=365.0).cleanup()
            self.assertIsInstance(result["usage_cutoff"], float)
            self.assertEqual(result["deleted"]["usage"], 0)


class DashboardFreshnessTests(unittest.TestCase):
    @staticmethod
    def _get(base_url: str, path: str) -> dict:
        with urlopen(f"{base_url}{path}", timeout=5) as response:
            return json.load(response)

    @staticmethod
    def _post(base_url: str, path: str, payload: object) -> dict:
        request = Request(
            f"{base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(request, timeout=5) as response:
            return json.load(response)

    def test_search_before_usage_and_cleanup_via_api(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            fixture = _Fixture(Path(temporary))
            aggregator = UsageAggregator(
                cache_path=fixture.index_path,
                background_indexing=True,
                discovery_interval=0.01,
            )
            server = DashboardServer(
                registries=fixture.registries,
                account_metadata=fixture.metadata,
                config=DashboardConfig(port=0),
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
                usage_aggregator=aggregator,
                history=fixture.manager(usage_days=1.0),
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                # 先访问检索：请求本身不等待读盘，但会启动后台索引。
                first = self._get(base_url, "/api/usage/search?days=0")
                self.assertIn("indexing", first)
                self.assertTrue(aggregator.index_health()["worker_alive"])
                _wait_complete(aggregator)

                ready = self._get(base_url, "/api/usage/search?days=0")
                self.assertEqual(ready["search"]["totals"]["records"], _RECORDS)
                self.assertEqual(ready["facets"]["records"], _RECORDS)
                self.assertTrue(ready["indexing"]["complete"])

                cleanup = self._post(
                    base_url,
                    "/api/history",
                    {"action": "cleanup", "confirm": True},
                )
                self.assertEqual(cleanup["result"]["deleted"]["usage"], _RECORDS)

                after = self._get(base_url, "/api/usage/search?days=0")
                self.assertEqual(after["search"]["totals"]["records"], 0)
                self.assertEqual(after["facets"]["records"], 0)
                usage = self._get(base_url, "/api/usage")["usage"]
                deadline = time.monotonic() + 10
                while not usage.get("periods") and time.monotonic() < deadline:
                    time.sleep(0.05)
                    usage = self._get(base_url, "/api/usage")["usage"]
                self.assertEqual(_seven_day_tokens(usage), 0)
            finally:
                server.close()
                aggregator.close()


if __name__ == "__main__":
    unittest.main()
