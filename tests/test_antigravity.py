"""Antigravity CLI 目录解析、账号状态和 ``agy usage`` 额度读取。"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from a_token_monitor import antigravity
from a_token_monitor.agents import identify_agent
from a_token_monitor.housekeeping import AuditTarget, HousekeepingMonitor

_SAMPLE = (
    "Fetching usage...\n"
    "Gemini Models\tWeekly Limit Remaining\t97%\t2026-01-08T09:06:53Z\n"
    "Gemini Models\t5 Hour Limit Remaining\t40%\t2026-01-02T05:00:00Z\n"
    "Claude and GPT Models\tWeekly Limit Remaining\t0%\tnot-a-time\n"
)


def _completed(returncode: int = 0, stdout: str = _SAMPLE):
    return subprocess.CompletedProcess(["agy", "usage"], returncode, stdout, "")


class HomeTests(unittest.TestCase):
    def test_default_home_honours_environment_override(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            with mock.patch.dict("os.environ", {"ANTIGRAVITY_CLI_HOME": temporary}):
                self.assertEqual(antigravity.default_antigravity_home(), Path(temporary))
                self.assertEqual(
                    antigravity.resolve_antigravity_homes(),
                    (Path(temporary).resolve(),),
                )
        with mock.patch.dict("os.environ", {"ANTIGRAVITY_CLI_HOME": ""}):
            self.assertEqual(
                antigravity.default_antigravity_home(),
                Path.home() / ".gemini" / "antigravity-cli",
            )

    def test_missing_default_home_is_skipped_and_explicit_homes_deduplicated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            missing = Path(temporary).resolve() / "missing"
            with mock.patch.dict("os.environ", {"ANTIGRAVITY_CLI_HOME": str(missing)}):
                self.assertEqual(antigravity.resolve_antigravity_homes(), ())
            self.assertEqual(
                antigravity.resolve_antigravity_homes((missing, missing)),
                (missing,),
            )

    def test_executable_falls_back_to_local_bin(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            binary = Path(temporary) / ".local" / "bin" / "agy"
            binary.parent.mkdir(parents=True)
            binary.write_text("#!/bin/sh\n", encoding="utf-8")
            binary.chmod(0o755)
            with (
                mock.patch.dict("os.environ", {"PATH": ""}),
                mock.patch.object(Path, "home", return_value=Path(temporary)),
            ):
                self.assertEqual(antigravity.resolve_agy_executable(), str(binary))


class AccountTests(unittest.TestCase):
    def test_login_state_only_checks_credential_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            home = Path(temporary)
            self.assertFalse(antigravity.read_antigravity_account(home).logged_in)
            (home / "antigravity-oauth-token").write_text("x", encoding="utf-8")
            with mock.patch.object(Path, "read_text", side_effect=AssertionError):
                account = antigravity.read_antigravity_account(home)
        self.assertTrue(account.logged_in)
        self.assertIsNone(account.account_id)
        self.assertEqual(account.display_name, "antigravity")
        self.assertEqual(account.account_key, "profile:antigravity")


class ParseTests(unittest.TestCase):
    def test_every_data_row_becomes_a_window(self) -> None:
        snapshot = antigravity.parse_antigravity_usage(_SAMPLE, 100.0)

        self.assertEqual(snapshot.source, "agy-usage")
        self.assertEqual(
            [
                (item.limit_id, item.name, item.used_percent, item.window_minutes)
                for item in snapshot.windows
            ],
            [
                ("gemini-weekly", "Gemini", 3.0, 10_080.0),
                ("gemini-5h", "Gemini", 60.0, 300.0),
                ("claude-and-gpt-weekly", "Claude and GPT", 100.0, 10_080.0),
            ],
        )
        self.assertEqual(
            snapshot.windows[0].resets_at,
            datetime(2026, 1, 8, 9, 6, 53, tzinfo=timezone.utc).timestamp(),
        )
        self.assertIsNone(snapshot.windows[2].resets_at)

    def test_unknown_label_and_out_of_range_percent(self) -> None:
        snapshot = antigravity.parse_antigravity_usage(
            "Gemini\tDaily Limit Remaining\t130%\t\n", 100.0
        )
        window = snapshot.windows[0]
        self.assertEqual(window.limit_id, "gemini-daily")
        self.assertEqual(window.used_percent, 0.0)
        self.assertIsNone(window.window_minutes)

    def test_text_without_data_rows_returns_none(self) -> None:
        for text in ("", "Fetching usage...\n", "a\tb\tc\n", "a\tb\tc\td\n"):
            with self.subTest(text=text):
                self.assertIsNone(antigravity.parse_antigravity_usage(text, 100.0))


class QuotaReadTests(unittest.TestCase):
    def setUp(self) -> None:
        antigravity._clear_quota_cache()
        self.addCleanup(antigravity._clear_quota_cache)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name).resolve()
        patcher = mock.patch.object(
            antigravity, "resolve_agy_executable", return_value="/opt/agy"
        )
        self.resolve = patcher.start()
        self.addCleanup(patcher.stop)

    def test_success_is_cached_until_ttl_or_clear(self) -> None:
        with mock.patch.object(subprocess, "run", return_value=_completed()) as run:
            first = antigravity.read_antigravity_quota(self.home, now=100.0)
            self.assertIs(
                antigravity.read_antigravity_quota(self.home, now=159.0), first
            )
            self.assertEqual(run.call_count, 1)
            antigravity.read_antigravity_quota(self.home, now=160.0)
            antigravity._clear_quota_cache()
            antigravity.read_antigravity_quota(self.home, now=161.0)

        self.assertEqual(run.call_count, 3)
        self.assertEqual(len(first.windows), 3)
        args, kwargs = run.call_args
        self.assertEqual(args[0], ["/opt/agy", "usage"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], 20.0)
        self.assertEqual(kwargs["cwd"], self.home)
        self.assertNotIn("shell", kwargs)

    def test_failures_return_none_and_are_cached(self) -> None:
        cases = (
            {"return_value": _completed(returncode=1)},
            {"side_effect": subprocess.TimeoutExpired("agy", 20)},
        )
        for case in cases:
            with self.subTest(case=case):
                antigravity._clear_quota_cache()
                with mock.patch.object(subprocess, "run", **case) as run:
                    for moment in (100.0, 159.0):
                        self.assertIsNone(
                            antigravity.read_antigravity_quota(self.home, now=moment)
                        )
                self.assertEqual(run.call_count, 1)

    def test_missing_executable_starts_no_process(self) -> None:
        self.resolve.return_value = None
        with mock.patch.object(subprocess, "run") as run:
            self.assertIsNone(antigravity.read_antigravity_quota(self.home))
        run.assert_not_called()


class IntegrationTests(unittest.TestCase):
    def test_quota_query_is_not_treated_as_an_agent_session(self) -> None:
        self.assertIsNone(identify_agent(("/opt/bin/agy", "usage")))
        self.assertEqual(identify_agent(("/opt/bin/agy",)), "antigravity")

    def test_nested_home_is_not_counted_twice_on_disk(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            gemini = Path(temporary).resolve() / ".gemini"
            nested = gemini / "antigravity-cli"
            nested.mkdir(parents=True)
            (gemini / "projects.json").write_bytes(b"x" * 3)
            (nested / "data").write_bytes(b"x" * 5)
            report = HousekeepingMonitor(
                targets=(
                    AuditTarget("Gemini CLI", "gemini", gemini),
                    AuditTarget("Antigravity", "antigravity", nested),
                )
            ).scan()

        self.assertEqual([item["bytes"] for item in report["directories"]], [3, 5])
        self.assertEqual(report["totals"]["bytes"], 8)


if __name__ == "__main__":
    unittest.main()
