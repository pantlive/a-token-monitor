"""单轮读取预算与单行长度上限的回归测试。"""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from a_token_monitor.registry import MultiSessionRegistry
from a_token_monitor.usage import UsageAggregator, parsing
from a_token_monitor.usage.records import _UsageParseResult, _UsageParseState

_NOW = datetime.fromisoformat("2026-08-27T12:00:00+00:00").timestamp()


def _record(total: int = 100) -> bytes:
    """一条带换行的紧凑用量记录。"""

    event = {
        "timestamp": "2026-08-27T01:00:00Z",
        "type": "event_msg",
        "payload": {
            "info": {
                "total_token_usage": {
                    "input_tokens": total,
                    "output_tokens": 0,
                    "total_tokens": total,
                }
            }
        },
    }
    return json.dumps(event, separators=(",", ":")).encode("utf-8") + b"\n"


def _filler(size: int) -> bytes:
    """长度恰好为 ``size``（含换行）、不带任何解析线索的填充行。"""

    return b"x" * (size - 1) + b"\n"


def _tokens(result: _UsageParseResult) -> int:
    return sum(delta.usage.total_tokens for delta in result.total_deltas)


class ParseUsageChunkBudgetTests(unittest.TestCase):
    def setUp(self) -> None:
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.path = Path(self._temporary.name) / "session.jsonl"

    def _parse(
        self,
        offset: int = 0,
        maximum_bytes: int | None = None,
        state: _UsageParseState | None = None,
    ) -> _UsageParseResult:
        return parsing._parse_usage_chunk(
            self.path,
            offset=offset,
            state=state or _UsageParseState(previous_timestamp=_NOW),
            maximum_bytes=maximum_bytes,
        )

    def test_budget_around_line_length_keeps_the_record(self) -> None:
        line = _record()
        self.path.write_bytes(line)
        for budget in (64, len(line) - 1, len(line), len(line) + 1):
            with self.subTest(budget=budget):
                result = self._parse(maximum_bytes=budget)

                self.assertEqual(_tokens(result), 100)
                self.assertEqual(result.next_offset, len(line))
                self.assertFalse(result.state.discarding_oversized_line)
                self.assertEqual(result.bytes_read, len(line))

    def test_budget_ending_inside_second_line_resumes_at_its_start(self) -> None:
        first, second = _record(100), _record(250)
        self.path.write_bytes(first + second)

        head = self._parse(maximum_bytes=len(first) + 10)
        self.assertEqual(_tokens(head), 100)
        self.assertEqual(head.next_offset, len(first))
        self.assertFalse(head.state.discarding_oversized_line)

        tail = self._parse(head.next_offset, maximum_bytes=10, state=head.state)
        self.assertEqual(_tokens(tail), 150)
        self.assertEqual(tail.next_offset, len(first) + len(second))
        self.assertFalse(tail.state.discarding_oversized_line)

    def test_truly_oversized_line_is_skipped_in_bounded_rounds(self) -> None:
        limit, chunk, line = 1024, 128, _record()
        oversized = _filler(8 * limit)
        self.path.write_bytes(oversized + line)
        size = len(oversized) + len(line)
        for budget in (64, limit, 2 * limit):
            with self.subTest(budget=budget), patch.object(
                parsing, "_MAX_USAGE_LINE_BYTES", limit
            ), patch.object(parsing, "_USAGE_LINE_READ_CHUNK_BYTES", chunk):
                offset, tokens = 0, 0
                state = _UsageParseState(previous_timestamp=_NOW)
                # 中文注释：末行恰好读完时还要再读一轮才能确认到达文件末尾。
                for _ in range(size // budget + 3):
                    result = self._parse(offset, maximum_bytes=budget, state=state)
                    self.assertTrue(
                        result.reached_eof or result.next_offset > offset
                    )
                    self.assertLessEqual(result.bytes_read, budget + limit + chunk)
                    offset, state = result.next_offset, result.state
                    tokens += _tokens(result)
                    if result.reached_eof:
                        break

                self.assertTrue(result.reached_eof)
                self.assertEqual(offset, size)
                self.assertEqual(tokens, 100)
                self.assertFalse(state.discarding_oversized_line)

    def test_oversized_line_ending_in_extension_keeps_next_line(self) -> None:
        line = _record()
        oversized = _filler(200)
        self.path.write_bytes(oversized + line)
        with patch.object(parsing, "_MAX_USAGE_LINE_BYTES", 180):
            skipped = self._parse(maximum_bytes=64)

        self.assertEqual(skipped.next_offset, len(oversized))
        self.assertFalse(skipped.state.discarding_oversized_line)
        result = self._parse(skipped.next_offset, state=skipped.state)
        self.assertEqual(_tokens(result), 100)

    def test_skip_ending_at_budget_boundary_keeps_next_line(self) -> None:
        tail, line = b"xxxxxxx\n", _record()
        self.path.write_bytes(tail + line)
        state = _UsageParseState(
            previous_timestamp=_NOW, discarding_oversized_line=True
        )

        skipped = self._parse(maximum_bytes=len(tail), state=state)

        self.assertEqual(skipped.next_offset, len(tail))
        self.assertFalse(skipped.state.discarding_oversized_line)
        result = self._parse(skipped.next_offset, state=skipped.state)
        self.assertEqual(_tokens(result), 100)

    def test_unfinished_line_is_read_again_after_completion(self) -> None:
        line = _record()
        half = line[:-20]
        self.path.write_bytes(half)
        for budget in (64, len(half), len(line)):
            with self.subTest(budget=budget):
                pending = self._parse(maximum_bytes=budget)

                self.assertEqual(pending.next_offset, 0)
                self.assertTrue(pending.reached_eof)
                self.assertFalse(pending.state.discarding_oversized_line)

        with self.path.open("ab") as handle:
            handle.write(line[len(half) :])
        completed = self._parse(maximum_bytes=64, state=pending.state)
        self.assertEqual(_tokens(completed), 100)
        self.assertEqual(completed.next_offset, len(line))


class AggregatorBudgetTests(unittest.TestCase):
    def test_nearly_exhausted_budget_does_not_drop_records(self) -> None:
        per_file = 4096
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            sessions = home / "sessions"
            sessions.mkdir(parents=True)
            (sessions / "a.jsonl").write_bytes(_filler(per_file - 32))
            (sessions / "b.jsonl").write_bytes(_filler(per_file - 32))
            (sessions / "c.jsonl").write_bytes(_record())
            registry = MultiSessionRegistry(root / "state")
            metadata = {
                "codex": {
                    "account_id": "account-personal",
                    "profile_name": "codex",
                    "codex_home": str(home),
                }
            }
            with patch.object(UsageAggregator, "_PER_FILE_READ_BUDGET", per_file):
                aggregator = UsageAggregator(
                    discovery_interval=60.0,
                    refresh_interval=0.01,
                    read_budget_bytes=2 * per_file,
                )
                for _ in range(6):
                    snapshot = aggregator.snapshot(
                        {"codex": registry},
                        account_metadata=metadata,
                        now=_NOW,
                    )
                    if snapshot["indexing"]["complete"]:
                        break

        self.assertTrue(snapshot["indexing"]["complete"])
        today = next(item for item in snapshot["periods"] if item["key"] == "today")
        self.assertEqual(
            sum(account["total_tokens"] for account in today["accounts"]), 100
        )


if __name__ == "__main__":
    unittest.main()
