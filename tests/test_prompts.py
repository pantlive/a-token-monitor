"""提问索引：多 agent 历史提问、增量更新、脱敏、权限和检索开关。"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import stat
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

from _platform_support import requires_chmod

from a_token_monitor.alert_context import AlertContextRoots, load_alert_context
from a_token_monitor.alert_context.common import _copy_event, capture_full_user_text
from a_token_monitor.alerts import StoredAlert
from a_token_monitor.cli.main import main
from a_token_monitor.local_time import to_local
from a_token_monitor.prompts import PromptIndexer, search_prompts
from a_token_monitor.prompts.store import PromptStore
from a_token_monitor.providers import PROVIDER_SPECS


_KEYWORD = "配额看板"
_SUFFIX = "UNIQUE-PROMPT-SUFFIX-9f3a"


def _iso(timestamp: float) -> str:
    return (
        datetime.fromtimestamp(timestamp, timezone.utc)
        .isoformat()
        .replace("+00:00", "Z")
    )


def _touch(path: Path, mtime: float) -> None:
    os.utime(path, (mtime, mtime))


def _write(path: Path, lines: list[dict[str, object]], mtime: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n",
        encoding="utf-8",
    )
    _touch(path, mtime)


def _codex_session(
    root: Path,
    *,
    cwd: str,
    session_id: str,
    message: str,
    when: float,
    mtime: float | None = None,
) -> Path:
    stamp = to_local(when)
    path = (
        root
        / stamp.strftime("%Y")
        / stamp.strftime("%m")
        / stamp.strftime("%d")
        / f"rollout-{stamp.strftime('%Y-%m-%dT%H-%M-%S')}-{session_id}.jsonl"
    )
    _write(
        path,
        [
            {
                "timestamp": _iso(when - 1),
                "type": "session_meta",
                "payload": {"id": session_id, "cwd": cwd},
            },
            {
                "timestamp": _iso(when),
                "type": "event_msg",
                "payload": {"type": "user_message", "message": message},
            },
        ],
        mtime if mtime is not None else when,
    )
    return path


def _claude_session(
    projects: Path,
    *,
    cwd: str,
    session_id: str,
    message: str,
    when: float,
) -> Path:
    path = projects / "-home-dev-claude" / f"{session_id}.jsonl"
    _write(
        path,
        [
            {
                "type": "user",
                "timestamp": _iso(when),
                "cwd": cwd,
                "message": {"role": "user", "content": message},
            }
        ],
        when,
    )
    return path


def _command_session(
    projects: Path,
    *,
    cwd: str,
    session_id: str,
    message: str,
    when: float,
) -> Path:
    path = projects / "home-dev-command" / f"{session_id}.jsonl"
    _write(
        path,
        [
            {
                "type": "session",
                "id": session_id,
                "cwd": cwd,
                "timestamp": _iso(when - 1),
            },
            {
                "type": "message",
                "timestamp": _iso(when),
                "message": {
                    "role": "user",
                    "content": [{"type": "text", "text": message}],
                },
            },
        ],
        when,
    )
    return path


def _grok_session(
    sessions: Path,
    *,
    cwd: str,
    session_id: str,
    message: str,
    when: float,
) -> Path:
    session_dir = sessions / "encoded-project" / session_id
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "summary.json").write_text(
        json.dumps({"info": {"cwd": cwd, "id": session_id}}),
        encoding="utf-8",
    )
    path = session_dir / "updates.jsonl"
    _write(
        path,
        [
            {
                "timestamp": when,
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "user_message_chunk",
                        "content": {"type": "text", "text": message},
                    },
                },
            }
        ],
        when,
    )
    return path


def _alert(product: str, cwd: str, when: float) -> StoredAlert:
    return StoredAlert(
        id=1,
        level="danger",
        kind="burst",
        product=product,
        pid=11,
        process_key=f"{product}:11:10",
        command=product,
        cwd=cwd,
        remote="203.0.113.10:443",
        bytes=1024,
        peak_bytes=1024,
        window_seconds=15.0,
        message="突发外发",
        first_seen_at=when,
        last_seen_at=when,
        count=1,
        acknowledged_at=None,
    )


class PromptIndexTests(unittest.TestCase):
    def test_one_keyword_hits_every_agent(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            claude = root / "claude" / "projects"
            command = root / "command" / "projects"
            grok = root / "grok" / "sessions"
            sessions = {
                "codex": (
                    "019ed409-4ff8-7083-98a5-2502125735ce",
                    "/home/dev/codex-app",
                ),
                "claude": (
                    "11111111-1111-4111-8111-111111111111",
                    "/home/dev/claude-app",
                ),
                "command-code": (
                    "22222222-2222-4222-8222-222222222222",
                    "/home/dev/command-app",
                ),
                "grok": ("grok-sess-1", "/home/dev/grok-app"),
            }
            _codex_session(
                codex,
                cwd=sessions["codex"][1],
                session_id=sessions["codex"][0],
                message=f"codex 里问{_KEYWORD}",
                when=now - 10,
            )
            _claude_session(
                claude,
                cwd=sessions["claude"][1],
                session_id=sessions["claude"][0],
                message=f"claude 里问{_KEYWORD}",
                when=now - 20,
            )
            _command_session(
                command,
                cwd=sessions["command-code"][1],
                session_id=sessions["command-code"][0],
                message=f"command 里问{_KEYWORD}",
                when=now - 30,
            )
            _grok_session(
                grok,
                cwd=sessions["grok"][1],
                session_id=sessions["grok"][0],
                message=f"grok 里问{_KEYWORD}",
                when=now - 40,
            )
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(
                    codex_sessions=(codex,),
                    claude_projects=(claude,),
                    commandcode_projects=(command,),
                    grok_sessions=(grok,),
                ),
            )
            self.addCleanup(indexer.close)
            progress = indexer.index_once()
            self.assertTrue(progress["complete"])
            self.assertGreater(progress["read_bytes"], 0)
            found = indexer.search(
                keyword=_KEYWORD,
                days=90,
                limit=20,
                offset=0,
                start_worker=False,
            )
            self.assertTrue(found["available"])
            self.assertEqual(found["total"], 4)
            by_product = {item["product"]: item for item in found["results"]}
            self.assertEqual(set(by_product), set(sessions))
            for product, (session_id, cwd) in sessions.items():
                item = by_product[product]
                self.assertEqual(item["session_id"], session_id)
                self.assertEqual(item["cwd"], cwd)
                self.assertIsInstance(item["ts"], float)
                self.assertIn(_KEYWORD, item["excerpt"])
                self.assertIn(_KEYWORD, item["text"])
                self.assertTrue(item["product_label"])
                self.assertTrue(item["highlights"])

    def test_append_updates_and_unchanged_file_is_not_reread(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            path = _codex_session(
                codex,
                cwd="/home/dev/codex-app",
                session_id="019ed409-4ff8-7083-98a5-2502125735ce",
                message=f"最初的{_KEYWORD}",
                when=now - 10,
                mtime=now - 5,
            )
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(codex_sessions=(codex,)),
            )
            self.addCleanup(indexer.close)
            indexer.index_once()
            with path.open("a", encoding="utf-8") as handle:
                handle.write(
                    json.dumps(
                        {
                            "timestamp": _iso(now - 1),
                            "type": "event_msg",
                            "payload": {
                                "type": "user_message",
                                "message": f"追加的{_KEYWORD}后续",
                            },
                        },
                        ensure_ascii=False,
                    )
                    + "\n"
                )
            _touch(path, now)
            indexer.index_once()
            found = indexer.search(
                keyword=_KEYWORD, days=90, start_worker=False
            )
            texts = {item["text"] for item in found["results"]}
            self.assertIn(f"最初的{_KEYWORD}", texts)
            self.assertIn(f"追加的{_KEYWORD}后续", texts)
            again = indexer.index_once()
            self.assertTrue(again["complete"])
            self.assertEqual(again["read_bytes"], 0)

    def test_hot_scan_of_unchanged_files_uses_few_connections(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            for index in range(300):
                _codex_session(
                    codex,
                    cwd="/home/dev/codex-app",
                    session_id=f"019ed409-4ff8-7083-98a5-{index:012x}",
                    message=f"第 {index} 个{_KEYWORD}",
                    when=now - 600 - index,
                    mtime=now - 60,
                )
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(codex_sessions=(codex,)),
            )
            self.addCleanup(indexer.close)
            first = indexer.index_once()
            self.assertTrue(first["complete"])
            self.assertEqual(first["files_total"], 300)
            store = indexer._store
            with mock.patch.object(
                store, "_connect", wraps=store._connect
            ) as connect, mock.patch.object(
                store, "replace_path", wraps=store.replace_path
            ) as replace:
                again = indexer.index_once()
            self.assertTrue(again["complete"])
            self.assertEqual(again["read_bytes"], 0)
            self.assertEqual(again["files_done"], 300)
            replace.assert_not_called()
            self.assertLessEqual(connect.call_count, 3)

    def test_signature_lookup_failure_treats_every_file_as_changed(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            for index in range(3):
                _codex_session(
                    codex,
                    cwd="/home/dev/codex-app",
                    session_id=f"019ed409-4ff8-7083-98a5-{index:012x}",
                    message=f"第 {index} 个{_KEYWORD}",
                    when=now - 600 - index,
                    mtime=now - 60,
                )
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(codex_sessions=(codex,)),
            )
            self.addCleanup(indexer.close)
            indexer.index_once()
            with mock.patch.object(
                indexer._store,
                "file_states",
                side_effect=sqlite3.DatabaseError("database disk image is malformed"),
            ):
                again = indexer.index_once()
            self.assertGreater(again["read_bytes"], 0)
            self.assertEqual(again["files_done"], 3)
            found = indexer.search(keyword=_KEYWORD, days=90, start_worker=False)
            self.assertEqual(found["total"], 3)

    def test_file_states_batches_many_paths(self) -> None:
        with TemporaryDirectory() as temporary:
            store = PromptStore(Path(temporary) / "prompts.sqlite3")
            keys = [("codex", f"/sessions/{index}.jsonl") for index in range(1203)]
            for index, (product, path) in enumerate(keys):
                if index % 2:
                    continue
                store.replace_path(
                    product, path, [(f"s{index}", index, float(index))], []
                )
            store.replace_path(
                "claude", "/sessions/0.jsonl", [("other", 7, 7.0)], []
            )
            with mock.patch.object(
                store, "_connect", wraps=store._connect
            ) as connect:
                states = store.file_states([*keys, ("claude", "/sessions/0.jsonl")])
            self.assertEqual(connect.call_count, 1)
            self.assertEqual(len(states), 603)
            self.assertEqual(
                states[("codex", "/sessions/4.jsonl")], {"s4": (4, 4.0)}
            )
            self.assertNotIn(("codex", "/sessions/5.jsonl"), states)
            self.assertEqual(
                states[("claude", "/sessions/0.jsonl")], {"other": (7, 7.0)}
            )
            self.assertEqual(store.file_states([]), {})

    def test_replaced_file_drops_the_old_question(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            session_id = "019ed409-4ff8-7083-98a5-2502125735ce"
            when = now - 10
            path = _codex_session(
                codex,
                cwd="/home/dev/codex-app",
                session_id=session_id,
                message=f"旧的{_KEYWORD}问题",
                when=when,
            )
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(codex_sessions=(codex,)),
            )
            self.addCleanup(indexer.close)
            indexer.index_once()
            # 文件名带开始时间。同一个会话被替换时路径不变，只改内容和 mtime。
            replaced = _codex_session(
                codex,
                cwd="/home/dev/codex-app",
                session_id=session_id,
                message=f"新的{_KEYWORD}问题",
                when=when,
                mtime=now,
            )
            self.assertEqual(replaced, path)
            self.assertTrue(path.is_file())
            indexer.index_once()
            found = indexer.search(
                keyword=_KEYWORD, days=90, start_worker=False
            )
            texts = [item["text"] for item in found["results"]]
            self.assertEqual(texts, [f"新的{_KEYWORD}问题"])

    def test_redaction_and_text_cap(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            huge = f"{_KEYWORD} 发给 user@example.com " + ("x" * 8000)
            _codex_session(
                codex,
                cwd="/home/dev/codex-app",
                session_id="019ed409-4ff8-7083-98a5-2502125735ce",
                message=huge,
                when=now - 5,
            )
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(codex_sessions=(codex,)),
            )
            self.addCleanup(indexer.close)
            indexer.index_once()
            found = indexer.search(
                keyword=_KEYWORD, days=90, start_worker=False
            )
            self.assertEqual(found["total"], 1)
            text = found["results"][0]["text"]
            self.assertNotIn("user@example.com", text)
            self.assertIn("[REDACTED]", text)
            self.assertLessEqual(len(text.encode("utf-8")), 4096)
            self.assertIn(_KEYWORD, text)
            # 截断落在末尾的 x 上，所以仍以 x 结尾，但不会保留全部 8000 个。
            self.assertLess(text.count("x"), 8000)
            self.assertGreater(text.count("x"), 20)

    @requires_chmod
    def test_database_mode_is_owner_only(self) -> None:
        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "nested" / "prompts.sqlite3"
            PromptStore(path)
            mode = stat.S_IMODE(path.stat().st_mode)
            self.assertEqual(mode, 0o600)

    def test_pagination_is_newest_first(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            store = PromptStore(Path(temporary) / "prompts.sqlite3")
            prompts = [
                ("sess", "/home/dev/project", now, f"{_KEYWORD} same-old"),
                ("sess", "/home/dev/project", now, f"{_KEYWORD} same-new"),
                ("sess", "/home/dev/project", now - 10, f"{_KEYWORD} older-a"),
                ("sess", "/home/dev/project", now - 20, f"{_KEYWORD} older-b"),
                ("sess", "/home/dev/project", now - 30, f"{_KEYWORD} older-c"),
            ]
            store.replace_path(
                "codex",
                "/tmp/session.jsonl",
                [("sess", 10, now)],
                prompts,
            )
            first = search_prompts(
                store,
                keyword=_KEYWORD,
                product=None,
                days=90,
                cwd=None,
                limit=2,
                offset=0,
            )
            second = search_prompts(
                store,
                keyword=_KEYWORD,
                product=None,
                days=90,
                cwd=None,
                limit=2,
                offset=2,
            )
            self.assertEqual(first["total"], 5)
            self.assertEqual(second["total"], 5)
            self.assertEqual(
                [item["text"] for item in first["results"]],
                [f"{_KEYWORD} same-new", f"{_KEYWORD} same-old"],
            )
            self.assertEqual(
                [item["text"] for item in second["results"]],
                [f"{_KEYWORD} older-a", f"{_KEYWORD} older-b"],
            )
            self.assertGreaterEqual(
                first["results"][0]["ts"], second["results"][0]["ts"]
            )
            clamped = search_prompts(
                store,
                keyword="",
                product="missing-agent",
                days=0,
                cwd=None,
                limit=500,
                offset=0,
            )
            self.assertEqual(clamped["limit"], 200)
            self.assertEqual(clamped["total"], 0)

    def test_fts_failure_falls_back_to_like(self) -> None:
        real_connect = sqlite3.connect

        class _Guarded:
            """Python 3.13 的 Connection.execute 不能被 patch，改包一层 connect。"""

            def __init__(self, inner: sqlite3.Connection) -> None:
                self._inner = inner

            def execute(self, sql, *args, **kwargs):
                if isinstance(sql, str) and "fts5" in sql.lower():
                    raise sqlite3.OperationalError("fts5 disabled")
                return self._inner.execute(sql, *args, **kwargs)

            def __enter__(self):
                self._inner.__enter__()
                return self

            def __exit__(self, exc_type, exc, traceback):
                return self._inner.__exit__(exc_type, exc, traceback)

            def __getattr__(self, name: str):
                return getattr(self._inner, name)

        def connect(*args, **kwargs):
            return _Guarded(real_connect(*args, **kwargs))

        with TemporaryDirectory() as temporary:
            path = Path(temporary) / "prompts.sqlite3"
            with mock.patch(
                "a_token_monitor.prompts.store.sqlite3.connect", connect
            ):
                store = PromptStore(path)
            self.assertEqual(store.mode, "like")
            now = time.time()
            store.replace_path(
                "claude",
                "/tmp/claude.jsonl",
                [("sess", 8, now)],
                [("sess", "/home/dev/claude-app", now, f"请看{_KEYWORD}")],
            )
            found = search_prompts(
                store,
                keyword=_KEYWORD,
                product="claude",
                days=90,
                cwd="/home/dev/claude-app",
                limit=10,
                offset=0,
            )
            self.assertEqual(found["total"], 1)
            self.assertIn(_KEYWORD, found["results"][0]["text"])
            self.assertEqual(found["indexing"], None)

    def test_alert_payload_never_includes_full_text(self) -> None:
        now = time.time()
        message = f"{_KEYWORD} " + ("甲" * 180) + _SUFFIX
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            _codex_session(
                codex,
                cwd="/home/dev/codex-app",
                session_id="019ed409-4ff8-7083-98a5-2502125735ce",
                message=message,
                when=now - 5,
            )
            roots = AlertContextRoots(codex_sessions=(codex,))
            token = capture_full_user_text.set(True)
            try:
                context = load_alert_context(
                    _alert("codex", "/home/dev/codex-app", now - 5),
                    roots,
                    include_content=True,
                )
            finally:
                capture_full_user_text.reset(token)
            events = context["events"]
            self.assertTrue(events)
            for event in events:
                self.assertNotIn("text", event)
            rendered = json.dumps(events, ensure_ascii=False)
            self.assertNotIn(_SUFFIX, rendered)
            copied = _copy_event(
                {"kind": "user", "detail": "short", "text": message}
            )
            self.assertNotIn("text", copied)
            self.assertEqual(copied["detail"], "short")
            indexer = PromptIndexer(root / "prompts.sqlite3", roots)
            self.addCleanup(indexer.close)
            indexer.index_once()
            found = indexer.search(
                keyword=_KEYWORD, days=90, start_worker=False
            )
            self.assertEqual(found["total"], 1)
            self.assertIn(_SUFFIX, found["results"][0]["text"])

    def test_read_budget_indexes_one_file_per_cycle(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            _codex_session(
                codex,
                cwd="/home/dev/one",
                session_id="019ed409-4ff8-7083-98a5-2502125735ce",
                message=f"第一份{_KEYWORD}",
                when=now - 10,
            )
            _codex_session(
                codex,
                cwd="/home/dev/two",
                session_id="019ed409-4ff8-7083-98a5-2502125735cf",
                message=f"第二份{_KEYWORD}",
                when=now - 20,
            )
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(codex_sessions=(codex,)),
                read_budget_bytes=1,
            )
            self.addCleanup(indexer.close)
            first = indexer.index_once()
            self.assertFalse(first["complete"])
            self.assertEqual(first["files_done"], 1)
            self.assertEqual(first["files_total"], 2)
            self.assertGreater(first["read_bytes"], 0)
            partial = indexer.search(
                keyword=_KEYWORD, days=90, start_worker=False
            )
            self.assertEqual(partial["total"], 1)
            second = indexer.index_once()
            self.assertTrue(second["complete"])
            done = indexer.search(
                keyword=_KEYWORD, days=90, start_worker=False
            )
            self.assertEqual(done["total"], 2)

    def test_search_does_not_wait_for_the_indexer(self) -> None:
        with TemporaryDirectory() as temporary:
            entered = time.monotonic()

            def roots() -> AlertContextRoots:
                time.sleep(0.8)
                return AlertContextRoots()

            indexer = PromptIndexer(Path(temporary) / "prompts.sqlite3", roots)
            self.addCleanup(indexer.close)
            started = time.monotonic()
            found = indexer.search(keyword=_KEYWORD, days=90)
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 0.3)
            self.assertEqual(found["results"], [])
            self.assertGreater(time.monotonic() - entered, 0)

    def test_listing_oserror_does_not_drop_indexed_prompts(self) -> None:
        from a_token_monitor.alert_context.lookup import _AlertSource, _SOURCES

        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            claude = root / "claude"
            _codex_session(
                codex,
                cwd="/home/dev/codex-app",
                session_id="019ed409-4ff8-7083-98a5-2502125735ce",
                message=f"codex {_KEYWORD}",
                when=now - 10,
            )
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(
                    codex_sessions=(codex,),
                    claude_projects=(claude,),
                ),
            )
            self.addCleanup(indexer.close)
            first = indexer.index_once()
            self.assertTrue(first["complete"])
            _claude_session(
                claude,
                cwd="/home/dev/claude-app",
                session_id="11111111-1111-4111-8111-111111111111",
                message=f"claude {_KEYWORD}",
                when=now - 20,
            )
            original = _SOURCES["codex"]

            def fail(*_args, **_kwargs):
                raise OSError("unreadable")

            _SOURCES["codex"] = _AlertSource(
                candidates=fail,
                extract=original.extract,
                session_id=original.session_id,
            )
            try:
                progress = indexer.index_once()
            finally:
                _SOURCES["codex"] = original
            self.assertFalse(progress["complete"])
            self.assertEqual(progress["last_error"], "OSError")
            found = indexer.search(
                keyword=_KEYWORD, days=90, start_worker=False
            )
            texts = {item["text"] for item in found["results"]}
            self.assertIn(f"codex {_KEYWORD}", texts)
            self.assertIn(f"claude {_KEYWORD}", texts)


class PromptIndexPartialScanTests(unittest.TestCase):
    def test_partial_scan_without_prune_keeps_other_directories(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            first = root / "codex-a"
            second = root / "codex-b"
            _codex_session(
                first,
                cwd="/home/dev/app-a",
                session_id="019ed409-4ff8-7083-98a5-2502125735ca",
                message=f"A {_KEYWORD}",
                when=now - 10,
            )
            _codex_session(
                second,
                cwd="/home/dev/app-b",
                session_id="019ed409-4ff8-7083-98a5-2502125735cb",
                message=f"B {_KEYWORD}",
                when=now - 20,
            )
            database = root / "prompts.sqlite3"
            full = PromptIndexer(
                database, AlertContextRoots(codex_sessions=(first, second))
            )
            self.addCleanup(full.close)
            self.assertTrue(full.index_once()["complete"])
            self.assertEqual(
                full.search(keyword=_KEYWORD, start_worker=False)["total"], 2
            )

            # 只扫 A 的一次性实例复用同库：不能删掉 B 的索引。
            partial = PromptIndexer(
                database, AlertContextRoots(codex_sessions=(first,)), prune=False
            )
            self.addCleanup(partial.close)
            self.assertTrue(partial.index_once()["complete"])
            found = partial.search(keyword=_KEYWORD, start_worker=False)
            self.assertEqual(found["total"], 2)
            self.assertEqual(
                {item["text"] for item in found["results"]},
                {f"A {_KEYWORD}", f"B {_KEYWORD}"},
            )

            # 对照：默认允许清理的实例只扫 A 时会删 B（daemon 的完整扫描语义）。
            pruning = PromptIndexer(
                database, AlertContextRoots(codex_sessions=(first,))
            )
            self.addCleanup(pruning.close)
            pruning.index_once()
            self.assertEqual(
                pruning.search(keyword=_KEYWORD, start_worker=False)["total"], 1
            )

    def test_write_failure_is_reported_and_retried_with_limit(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            _codex_session(
                codex,
                cwd="/home/dev/codex-app",
                session_id="019ed409-4ff8-7083-98a5-2502125735ce",
                message=f"写入失败的{_KEYWORD}",
                when=now - 10,
            )
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(codex_sessions=(codex,)),
            )
            self.addCleanup(indexer.close)
            with mock.patch.object(
                PromptStore,
                "replace_path",
                side_effect=sqlite3.DatabaseError("disk I/O error"),
            ) as replace_path:
                progress = indexer.index_once()
                self.assertFalse(progress["complete"])
                self.assertEqual(progress["files_total"], 1)
                self.assertEqual(progress["files_done"], 0)
                self.assertEqual(progress["files_failed"], 1)
                self.assertEqual(progress["last_error"], "DatabaseError")

                second = indexer.index_once()
                self.assertFalse(second["complete"])
                # 第三次仍失败后重试用完：不再算未完成，但失败和错误保留。
                third = indexer.index_once()
                self.assertTrue(third["complete"])
                self.assertEqual(third["files_failed"], 1)
                self.assertEqual(third["files_done"], 0)
                self.assertEqual(third["last_error"], "DatabaseError")
                self.assertEqual(replace_path.call_count, 3)
                # 之后的轮次跳过这个文件，不再尝试写库。
                fourth = indexer.index_once()
                self.assertEqual(replace_path.call_count, 3)
                self.assertEqual(fourth["files_failed"], 1)
                self.assertEqual(fourth["last_error"], "DatabaseError")

            # 写库恢复、文件发生变化后重新计数并成功写入。
            _codex_session(
                codex,
                cwd="/home/dev/codex-app",
                session_id="019ed409-4ff8-7083-98a5-2502125735ce",
                message=f"写入失败的{_KEYWORD}",
                when=now - 10,
                mtime=now,
            )
            recovered = indexer.index_once()
            self.assertTrue(recovered["complete"])
            self.assertEqual(recovered["files_done"], 1)
            self.assertEqual(recovered["files_failed"], 0)
            self.assertIsNone(recovered["last_error"])
            self.assertEqual(
                indexer.search(keyword=_KEYWORD, start_worker=False)["total"], 1
            )


class PromptCliTests(unittest.TestCase):
    def test_without_flag_prints_no_question_text(self) -> None:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            buffer = __import__("io").StringIO()
            with __import__("contextlib").redirect_stdout(buffer):
                code = main(
                    [
                        "--state-dir",
                        str(state),
                        "--lang",
                        "zh",
                        "--no-update-check",
                        "prompts",
                        "search",
                        "--query",
                        _KEYWORD,
                        "--json",
                    ]
                )
            payload = json.loads(buffer.getvalue())
            self.assertEqual(code, 0)
            self.assertFalse(payload["available"])
            self.assertEqual(payload["reason"], "content_disabled")
            self.assertEqual(payload["results"], [])
            self.assertNotIn(_KEYWORD, buffer.getvalue())
            self.assertFalse((state / "prompts.sqlite3").exists())

    def test_with_flag_prints_redacted_questions(self) -> None:
        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            codex = root / "codex-sessions"
            claude_home = root / "claude-home"
            command_home = root / "command-home"
            grok_home = root / "grok-home"
            empty = root / "empty-home"
            empty.mkdir()
            _codex_session(
                codex,
                cwd="/home/dev/codex-app",
                session_id="019ed409-4ff8-7083-98a5-2502125735ce",
                message=f"codex {_KEYWORD}",
                when=now - 10,
            )
            _claude_session(
                claude_home / "projects",
                cwd="/home/dev/claude-app",
                session_id="11111111-1111-4111-8111-111111111111",
                message=f"claude {_KEYWORD}",
                when=now - 20,
            )
            _command_session(
                command_home / "projects",
                cwd="/home/dev/command-app",
                session_id="22222222-2222-4222-8222-222222222222",
                message=f"command {_KEYWORD}",
                when=now - 30,
            )
            _grok_session(
                grok_home / "sessions",
                cwd="/home/dev/grok-app",
                session_id="grok-sess-1",
                message=f"grok {_KEYWORD}",
                when=now - 40,
            )
            homes = {
                "claude": claude_home,
                "commandcode": command_home,
                "grok": grok_home,
            }
            argv = [
                "--state-dir",
                str(state),
                "--session-root",
                str(codex),
                "--lang",
                "zh",
                "--no-update-check",
            ]
            for spec in PROVIDER_SPECS.values():
                argv.extend(
                    [spec.cli_option, str(homes.get(spec.key, empty))]
                )
            argv.extend(
                [
                    "prompts",
                    "search",
                    "--query",
                    _KEYWORD,
                    "--days",
                    "90",
                    "--json",
                    "--alert-context-content",
                ]
            )
            buffer = __import__("io").StringIO()
            with __import__("contextlib").redirect_stdout(buffer):
                code = main(argv)
            payload = json.loads(buffer.getvalue())
            self.assertEqual(code, 0)
            self.assertTrue(payload["available"])
            self.assertEqual(payload["total"], 4)
            products = {item["product"] for item in payload["results"]}
            self.assertEqual(
                products, {"codex", "claude", "command-code", "grok"}
            )
            self.assertTrue(
                all(_KEYWORD in item["text"] for item in payload["results"])
            )
            self.assertEqual(
                stat.S_IMODE((state / "prompts.sqlite3").stat().st_mode) & 0o077,
                0,
            )

    def test_web_codex_home_beats_default_and_duplicate_homes(self) -> None:
        from a_token_monitor.cli.prompts import _prompt_roots
        from a_token_monitor.scan_dirs import ScanDirsConfig, default_scan_dirs_path

        now = time.time()
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            custom = root / "custom-codex"
            decoy = root / "decoy-sessions"
            chosen = root / "session-root"
            empty = root / "empty-home"
            empty.mkdir()
            _codex_session(
                custom / "sessions",
                cwd="/home/dev/web-codex",
                session_id="019ed409-4ff8-7083-98a5-2502125735ce",
                message=f"web {_KEYWORD}",
                when=now - 10,
            )
            _codex_session(
                decoy,
                cwd="/home/dev/decoy-codex",
                session_id="019ed409-4ff8-7083-98a5-2502125735cf",
                message=f"decoy {_KEYWORD}",
                when=now - 12,
            )
            ScanDirsConfig(overrides={"codex": (custom, custom)}).save(
                default_scan_dirs_path(state)
            )
            args = argparse.Namespace(state_dir=state, session_root=None)
            with mock.patch(
                "a_token_monitor.cli.prompts.default_session_root",
                return_value=decoy,
            ):
                roots = _prompt_roots(args)
            self.assertEqual(
                tuple(path.resolve() for path in roots.codex_sessions),
                ((custom / "sessions").resolve(),),
            )
            args.session_root = chosen
            with mock.patch(
                "a_token_monitor.cli.prompts.default_session_root",
                return_value=decoy,
            ):
                overridden = _prompt_roots(args)
            self.assertEqual(
                tuple(path.resolve() for path in overridden.codex_sessions),
                (chosen.resolve(),),
            )
            ScanDirsConfig(overrides={"codex": ()}).save(
                default_scan_dirs_path(state)
            )
            args.session_root = None
            with mock.patch(
                "a_token_monitor.cli.prompts.default_session_root",
                return_value=decoy,
            ):
                fallback = _prompt_roots(args)
            self.assertEqual(
                tuple(path.resolve() for path in fallback.codex_sessions),
                (decoy.resolve(),),
            )
            argv = [
                "--state-dir",
                str(state),
                "--lang",
                "zh",
                "--no-update-check",
            ]
            ScanDirsConfig(overrides={"codex": (custom, custom)}).save(
                default_scan_dirs_path(state)
            )
            for spec in PROVIDER_SPECS.values():
                if spec.key == "codex":
                    continue
                argv.extend([spec.cli_option, str(empty)])
            argv.extend(
                [
                    "prompts",
                    "search",
                    "--query",
                    _KEYWORD,
                    "--json",
                    "--alert-context-content",
                ]
            )
            buffer = __import__("io").StringIO()
            with mock.patch(
                "a_token_monitor.cli.prompts.default_session_root",
                return_value=decoy,
            ):
                with __import__("contextlib").redirect_stdout(buffer):
                    code = main(argv)
            payload = json.loads(buffer.getvalue())
            self.assertEqual(code, 0)
            self.assertEqual(payload["total"], 1)
            self.assertIn("web ", payload["results"][0]["text"])
            self.assertNotIn("decoy", payload["results"][0]["text"])


if __name__ == "__main__":
    unittest.main()
