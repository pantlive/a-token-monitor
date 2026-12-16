"""内容开关：状态文件、来源优先级、运行中热切换与非本机只读。"""

from __future__ import annotations

import json
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from _platform_support import requires_chmod
from a_token_monitor.alerts import StoredAlert
from a_token_monitor.content_access import (
    CONTENT_ACCESS_FILENAME,
    ContentAccessController,
    ContentAccessError,
)
from a_token_monitor.dashboard import DashboardConfig, DashboardServer
from a_token_monitor.providers import home_keys
from a_token_monitor.registry import MultiSessionRegistry


def _homes() -> dict[str, tuple[Path, ...]]:
    return {key: () for key in home_keys()}


def _alert() -> StoredAlert:
    now = time.time()
    return StoredAlert(
        id=1,
        level="danger",
        kind="burst",
        product="codex",
        pid=1,
        process_key="test",
        command="codex",
        cwd="/workspace/demo",
        remote=None,
        bytes=100,
        peak_bytes=100,
        window_seconds=15,
        message="test",
        first_seen_at=now,
        last_seen_at=now,
        count=1,
        acknowledged_at=None,
    )


class ContentAccessControllerTests(unittest.TestCase):
    """读写 content-access.json、损坏文件、来源优先级与非本机约束。"""

    def _controller(self, root: Path, **kwargs: object) -> ContentAccessController:
        state = root / "state"
        state.mkdir(parents=True, exist_ok=True)
        return ContentAccessController(state, **kwargs)  # type: ignore[arg-type]

    def test_set_round_trip_and_web_overrides_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            controller = self._controller(root, cli_enabled=False)
            self.assertEqual(controller.effective(), (False, "cli"))
            snapshot = controller.apply({"action": "set", "enabled": True})
            self.assertTrue(snapshot["ok"])
            self.assertTrue(snapshot["enabled"])
            self.assertEqual(snapshot["source"], "web")
            self.assertFalse(snapshot["cli_value"])
            saved = json.loads((root / "state" / CONTENT_ACCESS_FILENAME).read_text())
            self.assertEqual(saved, {"enabled": True})
            again = self._controller(root, cli_enabled=False)
            self.assertEqual(again.effective(), (True, "web"))

    def test_cli_true_can_be_turned_off_by_web(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            controller = self._controller(Path(temporary), cli_enabled=True)
            self.assertEqual(controller.effective(), (True, "cli"))
            controller.apply({"action": "set", "enabled": False})
            self.assertEqual(controller.effective(), (False, "web"))

    def test_reset_deletes_file_and_returns_to_cli(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            controller = self._controller(root, cli_enabled=True)
            controller.apply({"action": "set", "enabled": False})
            path = root / "state" / CONTENT_ACCESS_FILENAME
            self.assertTrue(path.is_file())
            snapshot = controller.apply({"action": "reset"})
            self.assertFalse(path.exists())
            self.assertEqual(snapshot["source"], "cli")
            self.assertTrue(snapshot["enabled"])
            self.assertEqual(controller.effective(), (True, "cli"))

    def test_corrupt_file_is_ignored(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            controller = self._controller(root, cli_enabled=True)
            path = root / "state" / CONTENT_ACCESS_FILENAME
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(controller.effective(), (True, "cli"))
            path.write_text("[]\n", encoding="utf-8")
            self.assertEqual(controller.effective(), (True, "cli"))
            path.write_text(json.dumps({"enabled": 1}), encoding="utf-8")
            self.assertEqual(controller.effective(), (True, "cli"))

    def test_set_requires_boolean_enabled(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            controller = self._controller(Path(temporary))
            with self.assertRaises(ContentAccessError):
                controller.apply({"action": "set", "enabled": 1})
            with self.assertRaises(ContentAccessError):
                controller.apply({"action": "set"})
            with self.assertRaises(ContentAccessError):
                controller.apply({"action": "explode"})

    def test_non_loopback_forces_off_and_rejects_writes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            writable = self._controller(root, cli_enabled=False, writable=True)
            writable.apply({"action": "set", "enabled": True})
            locked = self._controller(root, cli_enabled=True, writable=False)
            self.assertEqual(locked.effective(), (False, "web"))
            snapshot = locked.snapshot()
            self.assertFalse(snapshot["enabled"])
            self.assertFalse(snapshot["writable"])
            self.assertEqual(snapshot["source"], "web")
            with self.assertRaises(ContentAccessError):
                locked.apply({"action": "set", "enabled": True})
            with self.assertRaises(ContentAccessError):
                locked.apply({"action": "reset"})
            self.assertTrue((root / "state" / CONTENT_ACCESS_FILENAME).is_file())

    def test_on_change_receives_effective_value(self) -> None:
        seen: list[bool] = []
        with tempfile.TemporaryDirectory() as temporary:
            controller = self._controller(
                Path(temporary),
                cli_enabled=False,
                on_change=seen.append,
            )
            controller.apply({"action": "set", "enabled": True})
            controller.apply({"action": "set", "enabled": False})
            controller.apply({"action": "reset"})
        self.assertEqual(seen, [True, False, False])

    @requires_chmod
    def test_web_file_mode_is_private(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            controller = self._controller(root)
            controller.apply({"action": "set", "enabled": True})
            path = root / "state" / CONTENT_ACCESS_FILENAME
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)


class ContentAccessDashboardTests(unittest.TestCase):
    """运行中开关立即生效；关闭保留 sqlite；再打开重建索引器。"""

    @staticmethod
    def _json(
        url: str,
        payload: object | None = None,
        method: str | None = None,
    ) -> tuple[int, dict]:
        if payload is None:
            request = Request(url, method=method or "GET")
        else:
            request = Request(
                url,
                data=json.dumps(payload).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method=method or "POST",
            )
        try:
            with urlopen(request, timeout=8) as response:
                raw = response.read()
                parsed = json.loads(raw.decode("utf-8")) if raw else {}
                return response.status, parsed
        except HTTPError as error:
            raw = error.read()
            parsed = json.loads(raw.decode("utf-8")) if raw else {}
            return error.code, parsed

    def _server(
        self,
        root: Path,
        **kwargs: object,
    ) -> DashboardServer:
        config_kwargs = dict(kwargs.pop("config_kwargs", {}))  # type: ignore[arg-type]
        config = DashboardConfig(
            port=0,
            update_check=False,
            **config_kwargs,
        )
        server = DashboardServer(
            registry=MultiSessionRegistry(root / "monitor"),
            config=config,
            homes=_homes(),
            state_dir=root / "state",
            **kwargs,  # type: ignore[arg-type]
        )
        server.start()
        return server

    def _base(self, server: DashboardServer) -> str:
        host, port = server.address
        if host in {"0.0.0.0", "::", "[::]"}:
            host = "127.0.0.1"
        return f"http://{host}:{port}"

    def test_cli_enabled_creates_indexer_without_web_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            state.mkdir()
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(
                    port=0,
                    alert_context_content=True,
                    update_check=False,
                ),
                homes=_homes(),
                state_dir=state,
            )
            try:
                self.assertTrue(server.content_enabled())
                self.assertIsNotNone(server.current_prompt_indexer())
            finally:
                server.close()

    def test_runtime_toggle_search_and_alert_context(self) -> None:
        store = Mock()
        store.get.return_value = _alert()
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = self._server(root, alert_store=store)
            base = self._base(server)
            sqlite_path = root / "state" / "prompts.sqlite3"
            try:
                status, payload = self._json(base + "/api/prompts/search")
                self.assertEqual(status, 200)
                self.assertEqual(payload["reason"], "content_disabled")
                status, context = self._json(base + "/api/alerts/context?id=1")
                self.assertEqual(status, 200)
                self.assertFalse(context["context"]["content_enabled"])
                status, snapshot = self._json(
                    base + "/api/content-access",
                    {"action": "set", "enabled": True},
                )
                self.assertEqual(status, 200)
                self.assertTrue(snapshot["enabled"])
                self.assertEqual(snapshot["source"], "web")
                self.assertTrue(sqlite_path.is_file())
                first = server.current_prompt_indexer()
                self.assertIsNotNone(first)
                status, payload = self._json(base + "/api/prompts/search")
                self.assertEqual(status, 200)
                self.assertTrue(payload["available"])
                self.assertNotEqual(payload.get("reason"), "content_disabled")
                status, context = self._json(base + "/api/alerts/context?id=1")
                self.assertTrue(context["context"]["content_enabled"])
                status, snapshot = self._json(
                    base + "/api/content-access",
                    {"action": "set", "enabled": False},
                )
                self.assertEqual(status, 200)
                self.assertFalse(snapshot["enabled"])
                self.assertIsNone(server.current_prompt_indexer())
                worker = getattr(first, "_worker", None)
                self.assertTrue(worker is None or not worker.is_alive())
                self.assertTrue(sqlite_path.is_file())
                status, payload = self._json(base + "/api/prompts/search")
                self.assertEqual(payload["reason"], "content_disabled")
                status, context = self._json(base + "/api/alerts/context?id=1")
                self.assertFalse(context["context"]["content_enabled"])

                status, snapshot = self._json(
                    base + "/api/content-access",
                    {"action": "set", "enabled": True},
                )
                self.assertEqual(status, 200)
                second = server.current_prompt_indexer()
                self.assertIsNotNone(second)
                self.assertIsNot(second, first)
                status, payload = self._json(base + "/api/prompts/search")
                self.assertNotEqual(payload.get("reason"), "content_disabled")
            finally:
                server.close()

    def test_get_snapshot_includes_expected_fields(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = self._server(root)
            base = self._base(server)
            try:
                status, payload = self._json(base + "/api/content-access")
                self.assertEqual(status, 200)
                self.assertTrue(payload["available"])
                self.assertFalse(payload["enabled"])
                self.assertEqual(payload["source"], "cli")
                self.assertFalse(payload["cli_value"])
                self.assertTrue(payload["writable"])
                self.assertIn("indexing", payload)
                head = Request(base + "/api/content-access", method="HEAD")
                with urlopen(head, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"")
            finally:
                server.close()

    def test_post_without_state_dir_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0, update_check=False),
                homes=_homes(),
            )
            server.start()
            base = self._base(server)
            try:
                status, payload = self._json(
                    base + "/api/content-access",
                    {"action": "set", "enabled": True},
                )
                self.assertEqual(status, 503)
                self.assertEqual(payload["error"], "content_access_unavailable")
            finally:
                server.close()

    def test_invalid_action_returns_400(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = self._server(root)
            base = self._base(server)
            try:
                status, payload = self._json(
                    base + "/api/content-access",
                    {"action": "explode"},
                )
                self.assertEqual(status, 400)
                self.assertEqual(payload["error"], "invalid_content_access_action")
                status, payload = self._json(
                    base + "/api/content-access",
                    {"action": "set", "enabled": "yes"},
                )
                self.assertEqual(status, 400)
            finally:
                server.close()

    def test_non_loopback_switch_is_read_only_and_inert(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            state = root / "state"
            state.mkdir()
            (state / CONTENT_ACCESS_FILENAME).write_text(
                json.dumps({"enabled": True}) + "\n",
                encoding="utf-8",
            )
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(
                    host="0.0.0.0",
                    port=0,
                    update_check=False,
                ),
                homes=_homes(),
                state_dir=state,
            )
            server.start()
            base = self._base(server)
            try:
                self.assertFalse(server.content_enabled())
                self.assertIsNone(server.current_prompt_indexer())
                status, payload = self._json(base + "/api/content-access")
                self.assertEqual(status, 200)
                self.assertFalse(payload["enabled"])
                self.assertFalse(payload["writable"])
                status, search = self._json(base + "/api/prompts/search")
                self.assertEqual(search["reason"], "content_disabled")
                status, payload = self._json(
                    base + "/api/content-access",
                    {"action": "set", "enabled": True},
                )
                self.assertEqual(status, 403)
            finally:
                server.close()

    def test_concurrent_search_and_toggle(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = self._server(root)
            base = self._base(server)
            errors: list[BaseException] = []
            stop = threading.Event()

            def search_loop() -> None:
                while not stop.wait(0.01):
                    try:
                        status, payload = self._json(base + "/api/prompts/search")
                        if status != 200:
                            errors.append(AssertionError(f"search status {status}"))
                            return
                        if "results" not in payload:
                            errors.append(AssertionError(f"missing results: {payload}"))
                            return
                    except BaseException as error:  # noqa: BLE001
                        errors.append(error)
                        return

            def toggle_loop() -> None:
                enabled = True
                try:
                    for _ in range(6):
                        status, payload = self._json(
                            base + "/api/content-access",
                            {"action": "set", "enabled": enabled},
                        )
                        if status != 200:
                            errors.append(
                                AssertionError(f"toggle status {status}: {payload}")
                            )
                            return
                        enabled = not enabled
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)
                finally:
                    stop.set()

            threads = [
                threading.Thread(target=search_loop, name="content-search")
                for _ in range(4)
            ]
            threads.append(threading.Thread(target=toggle_loop, name="content-toggle"))
            try:
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=30)
                self.assertEqual(errors, [])
            finally:
                stop.set()
                server.close()
