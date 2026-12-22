"""App Server JSON-RPC 客户端测试，不启动真实 Codex。"""

from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from _platform_support import posix_only
from a_token_monitor.app_server import AppServerClient, AppServerConfig, AppServerError


class _FakeProcess:
    """满足客户端请求前置检查的假进程。"""

    def poll(self) -> None:
        """表示进程仍在运行。"""

        return None


class AppServerClientTests(unittest.TestCase):
    """验证响应匹配、分页和额度读取调用。"""

    def test_builds_environment_for_a_separate_codex_home(self) -> None:
        client = AppServerClient(AppServerConfig(codex_home=Path("~/.codex-work")))

        with patch.dict("os.environ", {"CODEX_HOME": "/old-home"}, clear=False):
            environment = client._environment()

        self.assertIsNotNone(environment)
        assert environment is not None
        self.assertEqual(environment["CODEX_HOME"], str(Path.home() / ".codex-work"))

    def test_read_rate_limits_uses_json_rpc_method(self) -> None:
        client = AppServerClient()
        client.process = _FakeProcess()  # type: ignore[assignment]
        client._messages.put(
            {
                "id": 1,
                "result": {
                    "planType": "plus",
                    "rateLimits": {
                        "limitId": "codex",
                        "primary": {
                            "usedPercent": 12,
                            "windowDurationMins": 300,
                            "resetsAt": 200,
                        },
                    },
                },
            }
        )

        with patch.object(client, "_send") as send:
            snapshot = client.read_rate_limits(now=100)

        self.assertEqual(snapshot.plan_type, "plus")
        self.assertEqual(snapshot.window("codex", "primary").resets_at, 200)
        self.assertEqual(send.call_args.args[0]["method"], "account/rateLimits/read")

    def test_list_threads_reads_all_pages_and_passes_all_source_kinds(self) -> None:
        client = AppServerClient()
        client.process = _FakeProcess()  # type: ignore[assignment]
        client._messages.put(
            {"id": 1, "result": {"data": [{"id": "one"}], "nextCursor": "next"}}
        )
        client._messages.put({"id": 2, "result": {"data": [{"id": "two"}]}})

        with patch.object(client, "_send") as send:
            threads = client.list_threads(page_size=1)

        self.assertEqual([item["id"] for item in threads], ["one", "two"])
        self.assertEqual(send.call_count, 2)
        first_params = send.call_args_list[0].args[0]["params"]
        self.assertIn("cli", first_params["sourceKinds"])
        self.assertIn("exec", first_params["sourceKinds"])
        self.assertIn("subAgent", first_params["sourceKinds"])
        self.assertEqual(send.call_args_list[1].args[0]["params"]["cursor"], "next")

    def test_read_loop_ignores_stale_generation(self) -> None:
        """旧世代的读取线程不能把消息写进当前这一轮的队列。"""

        client = AppServerClient()
        client.process = _FakeStdoutProcess(['{"id": 1, "result": {}}\n'])  # type: ignore[assignment]
        client._generation = 2

        client._read_loop(generation=1)

        self.assertTrue(client._messages.empty())

    def test_read_loop_accepts_current_generation(self) -> None:
        """当前世代的读取线程正常把消息写进队列。"""

        client = AppServerClient()
        client.process = _FakeStdoutProcess(['{"id": 1, "result": {}}\n'])  # type: ignore[assignment]
        client._generation = 1

        client._read_loop(generation=1)

        self.assertFalse(client._messages.empty())


class _FakeStdoutProcess:
    """只提供 ``stdout`` 行迭代的假进程，用于单独测试 ``_read_loop``。"""

    def __init__(self, lines: list[str]) -> None:
        self.stdout = iter(lines)


@posix_only
class AppServerRestartTests(unittest.TestCase):
    """用临时退出脚本验证快速报错、stderr 透出和重连，不启动真实 Codex。"""

    @staticmethod
    def _write_exit_script(directory: Path, message: str = "boom", code: int = 1) -> Path:
        script = directory / "fake-codex.sh"
        script.write_text(
            f"#!/bin/sh\necho '{message}' 1>&2\nexit {code}\n",
            encoding="utf-8",
        )
        script.chmod(0o755)
        return script

    def test_start_fails_fast_with_stderr_when_process_exits_immediately(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            script = self._write_exit_script(Path(temporary_directory), "codex: boom")
            client = AppServerClient(
                AppServerConfig(codex_path=str(script), request_timeout=15.0)
            )
            started = time.monotonic()
            with self.assertRaises(AppServerError) as context:
                client.start()
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 5.0)
        self.assertIn("boom", str(context.exception))

    def test_can_restart_after_previous_process_exited(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            script = self._write_exit_script(Path(temporary_directory), "codex: boom")
            client = AppServerClient(
                AppServerConfig(codex_path=str(script), request_timeout=5.0)
            )
            with self.assertRaises(AppServerError):
                client.start()
            # 旧进程已经退出：self.process 不是 None 不该让 start() 直接当成仍在运行。
            with self.assertRaises(AppServerError):
                client.start()

        self.assertIsNone(client.process)

    def test_old_queue_does_not_leak_into_new_connection(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            script = self._write_exit_script(Path(temporary_directory), "codex: boom")
            client = AppServerClient(
                AppServerConfig(codex_path=str(script), request_timeout=5.0)
            )
            with self.assertRaises(AppServerError):
                client.start()
            stale_queue = client._messages
            stale_queue.put({"id": 999, "result": {}})

            with self.assertRaises(AppServerError):
                client.start()

        self.assertIsNot(client._messages, stale_queue)
        self.assertTrue(client._messages.empty())


if __name__ == "__main__":
    unittest.main()
