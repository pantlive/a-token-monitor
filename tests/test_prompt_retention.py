"""提问索引保留：清理/归档后仍可检索，原路径标记与移走去重。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path

from a_token_monitor.prompts.search import search_prompts
from a_token_monitor.prompts.store import PromptStore


def _store(root: Path) -> PromptStore:
    return PromptStore(root / "state" / "prompts.sqlite3")


def _add(store: PromptStore, path: Path, session_id: str, text: str, when: float) -> None:
    store.replace_path(
        "codex",
        str(path),
        [(session_id, 10, when)],
        [(session_id, "/workspace/demo", when, text)],
    )


class PromptRetentionTests(unittest.TestCase):
    """``prune_absent`` 的保留与清理规则。"""

    def test_missing_file_within_root_and_window_is_retained(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            sessions = root / "sessions"
            sessions.mkdir()
            path = sessions / "deleted.jsonl"
            store = _store(root)
            now = time.time()
            _add(store, path, "session-1", "保留这条提问", now)
            store.prune_absent(
                set(),
                roots=(sessions,),
                cutoff=now - 90 * 86_400,
            )
            results = search_prompts(
                store,
                keyword="保留这条提问",
                product=None,
                days=0,
                cwd=None,
                limit=10,
                offset=0,
            )

        self.assertEqual(results["total"], 1)
        self.assertTrue(results["results"][0]["source_missing"])

    def test_expired_prompt_is_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            sessions = root / "sessions"
            sessions.mkdir()
            path = sessions / "deleted.jsonl"
            store = _store(root)
            now = time.time()
            _add(store, path, "session-old", "过期提问", now - 100 * 86_400)
            store.prune_absent(
                set(),
                roots=(sessions,),
                cutoff=now - 90 * 86_400,
            )
            results = search_prompts(
                store,
                keyword="过期提问",
                product=None,
                days=0,
                cwd=None,
                limit=10,
                offset=0,
            )

        self.assertEqual(results["total"], 0)

    def test_missing_file_outside_scan_root_is_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            sessions = root / "sessions"
            sessions.mkdir()
            path = root / "old-home" / "deleted.jsonl"
            store = _store(root)
            now = time.time()
            _add(store, path, "session-outside", "不在扫描根", now)
            store.prune_absent(
                set(),
                roots=(sessions,),
                cutoff=now - 90 * 86_400,
            )
            results = search_prompts(
                store,
                keyword="不在扫描根",
                product=None,
                days=0,
                cwd=None,
                limit=10,
                offset=0,
            )

        self.assertEqual(results["total"], 0)

    def test_existing_but_unseen_file_is_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            sessions = root / "sessions"
            sessions.mkdir()
            path = sessions / "still-here.jsonl"
            path.write_text("{}\n", encoding="utf-8")
            store = _store(root)
            now = time.time()
            _add(store, path, "session-here", "文件还在但被排除", now)
            store.prune_absent(
                set(),
                roots=(sessions,),
                cutoff=now - 90 * 86_400,
            )
            results = search_prompts(
                store,
                keyword="文件还在但被排除",
                product=None,
                days=0,
                cwd=None,
                limit=10,
                offset=0,
            )

        self.assertEqual(results["total"], 0)

    def test_same_session_moved_elsewhere_drops_old_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            sessions = root / "sessions"
            sessions.mkdir()
            old = sessions / "old.jsonl"
            store = _store(root)
            now = time.time()
            _add(store, old, "shared-session", "旧路径提问", now)
            store.prune_absent(
                set(),
                roots=(sessions,),
                cutoff=now - 90 * 86_400,
                live_sessions={("codex", "shared-session")},
            )
            results = search_prompts(
                store,
                keyword="旧路径提问",
                product=None,
                days=0,
                cwd=None,
                limit=10,
                offset=0,
            )

        self.assertEqual(results["total"], 0)

    def test_present_source_is_not_marked_as_missing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            sessions = root / "sessions"
            sessions.mkdir()
            path = sessions / "present.jsonl"
            path.write_text("{}\n", encoding="utf-8")
            store = _store(root)
            now = time.time()
            _add(store, path, "session-present", "原会话还在", now)
            results = search_prompts(
                store,
                keyword="原会话还在",
                product=None,
                days=0,
                cwd=None,
                limit=10,
                offset=0,
            )

        self.assertFalse(results["results"][0]["source_missing"])


if __name__ == "__main__":
    unittest.main()
