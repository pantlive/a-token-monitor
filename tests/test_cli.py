"""命令行多账号参数测试。"""

from __future__ import annotations

import contextlib
import io
import argparse
import json
import os
import socket
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from _platform_support import requires_proc
from _provider_patch import patch_provider
from a_token_monitor.accounts import build_account_specs
from a_token_monitor.alerts import TrafficAlertStore
from a_token_monitor.cli import build_parser, main
from a_token_monitor.cli.daemon import _monitor
from a_token_monitor.cli.disk import _active_session_paths, _resolve_session_paths
from a_token_monitor.cli.parser import default_state_dir
from a_token_monitor.cli.service import _service_config
from a_token_monitor.cli.sessions import _session_usage_note
from a_token_monitor.housekeeping import (
    DEFAULT_TOTAL_WARN_GIB,
    HousekeepingError,
    HousekeepingMonitor,
)
from a_token_monitor.local_time import to_local
from a_token_monitor.monitor import MonitorConfig
from a_token_monitor.multi_account import MultiAccountMonitor
from a_token_monitor.providers import home_keys
from a_token_monitor.retention import (
    DEFAULT_SESSION_RETENTION_DAYS,
    DEFAULT_USAGE_RETENTION_DAYS,
    RetentionSettings,
)
from a_token_monitor.scan_dirs import ScanDirsConfig, ScanDirsController
from a_token_monitor.service import ServiceConfig
from a_token_monitor.usage import (
    DEFAULT_SESSION_TURN_WARN,
    UsageAggregator,
    _UsageIndexStore,
)
from a_token_monitor.quota import QuotaSnapshot, QuotaWindow
from a_token_monitor.registry import MultiSessionRegistry
from a_token_monitor.traffic import TrafficAlert, format_bytes


def _sample_alert(observed_at: float | None = None) -> TrafficAlert:
    """构造一条用于命令行测试的历史告警。"""

    return TrafficAlert(
        level="danger",
        product="codex",
        pid=9,
        kind="burst",
        bytes=40 * 1024 * 1024,
        window_seconds=15.0,
        message="codex pid 9 在 15 秒内向外发送 40.0 MiB",
        observed_at=time.time() if observed_at is None else observed_at,
        remote="203.0.113.10:443",
        process_key="codex:9:99",
        command="codex",
        cwd="/home/dev/project",
    )


def _missing_provider_env(root: Path) -> dict[str, str]:
    """把所有 provider 的默认目录指向不存在的路径，隔离自动探测。"""

    return {
        "CODEX_HOME": str(root / "missing-codex"),
        "GROK_HOME": str(root / "missing-grok"),
        "KIMI_CODE_HOME": str(root / "missing-kimi"),
        "DSH_HOME": str(root / "missing-dsh"),
        "COMMANDCODE_HOME": str(root / "missing-commandcode"),
        "CLAUDE_CONFIG_DIR": str(root / "missing-claude"),
        "OPENCODE_DB": str(root / "missing-opencode" / "opencode.db"),
        "CURSOR_CONFIG_DIR": str(root / "missing-cursor"),
        "GEMINI_CLI_HOME": str(root / "missing-gemini"),
        "QWEN_HOME": str(root / "missing-qwen"),
        "AIDER_HOME": str(root / "missing-aider"),
        "ANTIGRAVITY_CLI_HOME": str(root / "missing-antigravity"),
    }


class CliTests(unittest.TestCase):
    """验证多个账号参数能被重复传入并保持顺序。"""

    def test_parser_accepts_repeated_grok_home(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "--grok-home",
                "~/.grok",
                "--grok-home",
                "~/.grok-work",
                "daemon",
            ]
        )

        self.assertEqual(
            args.grok_homes,
            [Path("~/.grok"), Path("~/.grok-work")],
        )

    def test_parser_accepts_repeated_kimi_home(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "--kimi-home",
                "~/.kimi-code",
                "--kimi-home",
                "~/.kimi-code-work",
                "daemon",
            ]
        )

        self.assertEqual(
            args.kimi_homes,
            [Path("~/.kimi-code"), Path("~/.kimi-code-work")],
        )

    def test_parser_accepts_repeated_dsh_home(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "--dsh-home",
                "~/.dsh",
                "--dsh-home",
                "~/.dsh-work",
                "daemon",
            ]
        )

        self.assertEqual(
            args.dsh_homes,
            [Path("~/.dsh"), Path("~/.dsh-work")],
        )

    def test_parser_accepts_repeated_codex_home(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "--codex-home",
                "~/.codex",
                "--codex-home",
                "~/.codex-work",
                "daemon",
            ]
        )

        self.assertEqual(
            args.codex_homes,
            [Path("~/.codex"), Path("~/.codex-work")],
        )

    def test_session_root_cannot_be_shared_by_multiple_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            with self.assertRaisesRegex(ValueError, "session-root"):
                build_account_specs(
                    homes=(root / ".codex", root / ".codex-work"),
                    state_dir=root / "state",
                    session_root=root / "one-session-root",
                )

    def test_service_install_accepts_daemon_options(self) -> None:
        """后台安装命令应复用 daemon 的多账号和 Dashboard 参数。"""

        parser = build_parser()
        args = parser.parse_args(
            [
                "--state-dir",
                "~/.a-token-monitor",
                "--codex-home",
                "~/.codex",
                "--codex-home",
                "~/.codex-work",
                "service",
                "install",
                "--dashboard",
                "--dashboard-host",
                "0.0.0.0",
            ]
        )

        self.assertEqual(args.command, "service")
        self.assertEqual(args.service_action, "install")
        self.assertEqual(
            args.codex_homes,
            [Path("~/.codex"), Path("~/.codex-work")],
        )
        self.assertTrue(args.dashboard)
        self.assertEqual(args.dashboard_host, "0.0.0.0")

    def test_recovery_commands_and_options_are_removed(self) -> None:
        """命令行不再提供额度中断后的恢复入口。"""

        parser = build_parser()
        for command in ("run", "watch", "resume"):
            with self.assertRaises(SystemExit):
                parser.parse_args([command])
        with self.assertRaises(SystemExit):
            parser.parse_args(["daemon", "--no-auto-resume"])

        daemon_args = parser.parse_args(["daemon"])
        self.assertFalse(hasattr(daemon_args, "auto_resume"))

    def test_parser_accepts_traffic_command_and_upload_thresholds(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "traffic",
                "--json",
                "--upload-warn-mb",
                "4",
                "--upload-alert-mb",
                "16",
            ]
        )

        self.assertEqual(args.command, "traffic")
        self.assertTrue(args.json)
        self.assertEqual(args.upload_warn_mb, 4.0)
        self.assertEqual(args.upload_alert_mb, 16.0)

        daemon_args = parser.parse_args(
            ["daemon", "--upload-window-warn-mb", "40"]
        )
        self.assertEqual(daemon_args.upload_window_warn_mb, 40.0)

    def test_daemon_and_service_install_accept_budget_usd(self) -> None:
        """daemon 和 service install 都应接受可选的月度预算参数。"""

        parser = build_parser()
        args = parser.parse_args(["daemon", "--budget-usd", "25.5"])
        self.assertEqual(args.budget_usd, 25.5)

        install_args = parser.parse_args(["service", "install"])
        self.assertIsNone(install_args.budget_usd)

        for invalid in ("0", "-3"):
            with self.assertRaises(SystemExit):
                parser.parse_args(["daemon", "--budget-usd", invalid])

    def test_parser_accepts_retention_days_options(self) -> None:
        """daemon 和 service install 应接受用量与会话历史保留天数参数。"""

        parser = build_parser()
        daemon_args = parser.parse_args(["daemon"])
        self.assertEqual(
            daemon_args.usage_retention_days,
            DEFAULT_USAGE_RETENTION_DAYS,
        )
        self.assertEqual(
            daemon_args.session_retention_days,
            DEFAULT_SESSION_RETENTION_DAYS,
        )

        explicit = parser.parse_args(
            [
                "daemon",
                "--usage-retention-days",
                "45",
                "--session-retention-days",
                "7.5",
            ]
        )
        self.assertEqual(explicit.usage_retention_days, 45.0)
        self.assertEqual(explicit.session_retention_days, 7.5)

        install_args = parser.parse_args(
            ["service", "install", "--usage-retention-days", "120"]
        )
        self.assertEqual(install_args.usage_retention_days, 120.0)
        self.assertEqual(
            install_args.session_retention_days,
            DEFAULT_SESSION_RETENTION_DAYS,
        )

        for invalid in ("0", "-3"):
            with self.assertRaises(SystemExit):
                parser.parse_args(
                    ["daemon", "--usage-retention-days", invalid]
                )
            with self.assertRaises(SystemExit):
                parser.parse_args(
                    ["daemon", "--session-retention-days", invalid]
                )

    def test_service_config_passes_retention_days(self) -> None:
        """service install 参数中的保留天数应透传到持久化配置。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            args = build_parser().parse_args(
                [
                    "--state-dir",
                    str(root / "state"),
                    "service",
                    "install",
                    "--usage-retention-days",
                    "45",
                    "--session-retention-days",
                    "7.5",
                ]
            )
            with mock.patch.dict(os.environ, _missing_provider_env(root)):
                config = _service_config(args)

        self.assertEqual(config.usage_retention_days, 45.0)
        self.assertEqual(config.session_retention_days, 7.5)

    def test_default_state_dir_reuses_legacy_directory(self) -> None:
        """改名后旧状态目录存在时应继续使用，避免升级丢失历史。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory)
            legacy = home / ".codex-reset-monitor"
            legacy.mkdir()
            with mock.patch("a_token_monitor.cli.parser.Path.home", return_value=home):
                reused = default_state_dir()

            self.assertEqual(reused, legacy)

            # 新建目录后自动切换到新位置。
            (home / ".a-token-monitor").mkdir()
            with mock.patch("a_token_monitor.cli.parser.Path.home", return_value=home):
                switched = default_state_dir()

            self.assertEqual(switched, home / ".a-token-monitor")

    def test_default_state_dir_reuses_intermediate_directory(self) -> None:
        """上一代 ~/.token-monitor 同样回退，且优先于更早的 codex-reset-monitor。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory)
            intermediate = home / ".token-monitor"
            intermediate.mkdir()
            with mock.patch("a_token_monitor.cli.parser.Path.home", return_value=home):
                reused = default_state_dir()

            self.assertEqual(reused, intermediate)

            (home / ".codex-reset-monitor").mkdir()
            with mock.patch("a_token_monitor.cli.parser.Path.home", return_value=home):
                still_intermediate = default_state_dir()

            self.assertEqual(still_intermediate, intermediate)

    def test_default_state_dir_uses_new_name_by_default(self) -> None:
        """没有任何历史目录时使用新的 ~/.a-token-monitor。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory)
            with mock.patch("a_token_monitor.cli.parser.Path.home", return_value=home):
                resolved = default_state_dir()

            self.assertEqual(resolved, home / ".a-token-monitor")

    def test_quota_command_prints_kimi_windows(self) -> None:
        """quota 子命令应展示 Kimi /usages 返回的窗口。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            kimi_home = root / ".kimi-code"
            credentials = kimi_home / "credentials"
            credentials.mkdir(parents=True)
            (credentials / "kimi-code.json").write_text(
                json.dumps({"access_token": "SECRET-TOKEN"}),
                encoding="utf-8",
            )
            snapshot = QuotaSnapshot(
                observed_at=1_789_700_000.0,
                windows=(
                    QuotaWindow(
                        limit_id="kimi",
                        name="limit_5h",
                        used_percent=25.0,
                        window_minutes=300.0,
                        resets_at=1_789_730_000.0,
                    ),
                ),
                source="kimi-api",
                raw_limit_ids=("kimi",),
            )
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                mock.patch("a_token_monitor.cli.quota._accounts", return_value=()),
                patch_provider(
                    "kimi",
                    "read_quota",
                    return_value=snapshot,
                ),
            ):
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    exit_code = main(
                        [
                            "--state-dir",
                            str(root / "state"),
                            "--kimi-home",
                            str(kimi_home),
                            "quota",
                        ]
                    )

            self.assertEqual(exit_code, 0)
            output = buffer.getvalue()
            self.assertIn("kimi/limit_5h", output)
            self.assertIn("25%", output)
            self.assertIn("已登录", output)
            # 命令行也用统一周期口径，不再吐上游原始窗口名当标题。
            self.assertIn("5 小时窗口（kimi/limit_5h）", output)
            self.assertNotIn("SECRET-TOKEN", output)

    def test_quota_command_labels_month_windows_without_duration(self) -> None:
        """上游没给时长的月窗口也要显示成「月窗口」而不是未知。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            kimi_home = root / ".kimi-code"
            credentials = kimi_home / "credentials"
            credentials.mkdir(parents=True)
            (credentials / "kimi-code.json").write_text(
                json.dumps({"access_token": "SECRET-TOKEN"}),
                encoding="utf-8",
            )
            snapshot = QuotaSnapshot(
                observed_at=1_789_700_000.0,
                windows=(
                    QuotaWindow(
                        limit_id="kimi",
                        name="limit_month_total",
                        used_percent=17.9,
                        window_minutes=None,
                        resets_at=None,
                    ),
                ),
                source="kimi-api",
                raw_limit_ids=("kimi",),
            )
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                mock.patch("a_token_monitor.cli.quota._accounts", return_value=()),
                patch_provider(
                    "kimi",
                    "read_quota",
                    return_value=snapshot,
                ),
            ):
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    exit_code = main(
                        [
                            "--state-dir",
                            str(root / "state"),
                            "--kimi-home",
                            str(kimi_home),
                            "quota",
                        ]
                    )

        self.assertEqual(exit_code, 0)
        output = buffer.getvalue()
        self.assertIn("月窗口（kimi/limit_month_total）", output)
        self.assertIn("1 个月", output)

    def test_quota_command_notes_kimi_quota_failure(self) -> None:
        """Kimi 配额读取失败时应提示但不影响退出码。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            kimi_home = root / ".kimi-code"
            credentials = kimi_home / "credentials"
            credentials.mkdir(parents=True)
            (credentials / "kimi-code.json").write_text(
                json.dumps({"access_token": "SECRET-TOKEN"}),
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                mock.patch("a_token_monitor.cli.quota._accounts", return_value=()),
                patch_provider(
                    "kimi",
                    "read_quota",
                    return_value=None,
                ),
            ):
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    exit_code = main(
                        [
                            "--state-dir",
                            str(root / "state"),
                            "--kimi-home",
                            str(kimi_home),
                            "quota",
                        ]
                    )

            self.assertEqual(exit_code, 0)
            self.assertIn("配额暂不可读", buffer.getvalue())
            self.assertNotIn("SECRET-TOKEN", buffer.getvalue())

    def test_parser_accepts_repeated_commandcode_home(self) -> None:
        parser = build_parser()
        args = parser.parse_args(
            [
                "--commandcode-home",
                "~/.commandcode",
                "--commandcode-home",
                "~/.commandcode-work",
                "daemon",
            ]
        )

        self.assertEqual(
            args.commandcode_homes,
            [Path("~/.commandcode"), Path("~/.commandcode-work")],
        )

    def test_quota_command_prints_commandcode_windows(self) -> None:
        """quota 子命令应展示 Command Code 订阅额度窗口和本月扣费。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".commandcode"
            home.mkdir(parents=True)
            (home / "auth.json").write_text(
                json.dumps(
                    {
                        "apiKey": "SECRET-API-KEY",
                        "userId": "a8f7ddce-358a-4441-9d10-de053e64c79f",
                        "userName": "tester",
                    }
                ),
                encoding="utf-8",
            )
            snapshot = QuotaSnapshot(
                observed_at=1_789_490_000.0,
                windows=(
                    QuotaWindow(
                        limit_id="command-code",
                        name="5-hour",
                        used_percent=3.85,
                        window_minutes=300.0,
                        resets_at=1_789_493_000.0,
                    ),
                ),
                plan_type="GOAT",
                source="command-code-api",
                raw_limit_ids=("command-code",),
                metadata={
                    "period_credits_spent": "28.69",
                    "monthly_credits_remaining": "41.63",
                    "days_left": "17",
                    "period_requests": "5095",
                },
            )
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                mock.patch("a_token_monitor.cli.quota._accounts", return_value=()),
                patch_provider(
                    "commandcode",
                    "read_quota",
                    return_value=snapshot,
                ),
            ):
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    exit_code = main(
                        [
                            "--state-dir",
                            str(root / "state"),
                            "--commandcode-home",
                            str(home),
                            "quota",
                        ]
                    )

            self.assertEqual(exit_code, 0)
            output = buffer.getvalue()
            self.assertIn("command-code/5-hour", output)
            self.assertIn("3.85%", output)
            self.assertIn("套餐: GOAT", output)
            self.assertIn("已登录", output)
            self.assertIn("28.69", output)
            self.assertNotIn("SECRET-API-KEY", output)

    def test_quota_command_notes_commandcode_quota_failure(self) -> None:
        """Command Code 配额读取失败时应提示但不影响退出码。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".commandcode"
            home.mkdir(parents=True)
            (home / "auth.json").write_text(
                json.dumps({"apiKey": "SECRET-API-KEY", "userName": "tester"}),
                encoding="utf-8",
            )
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                mock.patch("a_token_monitor.cli.quota._accounts", return_value=()),
                patch_provider(
                    "commandcode",
                    "read_quota",
                    return_value=None,
                ),
            ):
                buffer = io.StringIO()
                with contextlib.redirect_stdout(buffer):
                    exit_code = main(
                        [
                            "--state-dir",
                            str(root / "state"),
                            "--commandcode-home",
                            str(home),
                            "quota",
                        ]
                    )

            output = buffer.getvalue()
            self.assertEqual(exit_code, 0)
            self.assertIn("配额暂不可读", output)
            self.assertNotIn("SECRET-API-KEY", output)

    def test_parser_accepts_alerts_command_filters(self) -> None:
        """alerts 子命令应接受历史和已读相关筛选参数。"""

        parser = build_parser()
        args = parser.parse_args(
            [
                "alerts",
                "--days",
                "7",
                "--level",
                "danger",
                "--kind",
                "burst",
                "--product",
                "codex",
                "--unread",
                "--query",
                "上传",
                "--limit",
                "20",
                "--json",
            ]
        )

        self.assertEqual(args.command, "alerts")
        self.assertEqual(args.days, 7.0)
        self.assertEqual(args.level, "danger")
        self.assertEqual(args.kind, "burst")
        self.assertEqual(args.product, "codex")
        self.assertTrue(args.unread)
        self.assertEqual(args.query, "上传")
        self.assertEqual(args.limit, 20)
        self.assertTrue(args.json)

        daemon_args = parser.parse_args(
            ["daemon", "--alert-retention-days", "14"]
        )
        self.assertEqual(daemon_args.alert_retention_days, 14.0)
        install_args = parser.parse_args(["service", "install"])
        self.assertEqual(install_args.alert_retention_days, 30.0)

    def test_alerts_command_reads_persisted_history(self) -> None:
        """alerts 命令应读取落盘告警，并支持标记已读和清理预览。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            state_dir = Path(temporary_directory)
            store = TrafficAlertStore(state_dir)
            store.record([_sample_alert(time.time() - 3 * 86400)], now=time.time())
            isolated = _missing_provider_env(state_dir)
            isolated.update(
                {
                    "OPENCODE_DB": str(state_dir / "missing-opencode.db"),
                    "CURSOR_CONFIG_DIR": str(state_dir / "missing-cursor"),
                    "GEMINI_CLI_HOME": str(state_dir / "missing-gemini"),
                    "QWEN_HOME": str(state_dir / "missing-qwen"),
                    "AIDER_HOME": str(state_dir / "missing-aider"),
                    "XDG_DATA_HOME": str(state_dir / "missing-xdg"),
                    "XDG_CONFIG_HOME": str(state_dir / "missing-xdg-config"),
                }
            )

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, isolated, clear=False),
                contextlib.redirect_stdout(buffer),
            ):
                listed = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "alerts",
                        "--json",
                    ]
                )
            payload = json.loads(buffer.getvalue())

            self.assertEqual(listed, 1)
            self.assertEqual(payload["stats"]["total"], 1)
            self.assertEqual(payload["stats"]["unread"], 1)
            self.assertEqual(payload["alerts"][0]["process_key"], "codex:9:99")
            self.assertNotIn("SECRET", buffer.getvalue())

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, isolated, clear=False),
                contextlib.redirect_stdout(buffer),
            ):
                acked = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "alerts",
                        "--ack-all",
                    ]
                )
            self.assertEqual(acked, 0)
            self.assertIn("标记为已读", buffer.getvalue())
            self.assertEqual(store.stats()["unread"], 0)

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, isolated, clear=False),
                contextlib.redirect_stdout(buffer),
            ):
                quiet = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "alerts",
                        "--unread",
                        "--quiet",
                    ]
                )
            self.assertEqual(quiet, 0)
            self.assertEqual(buffer.getvalue(), "")

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, isolated, clear=False),
                contextlib.redirect_stdout(buffer),
            ):
                preview = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "alerts",
                        "--clear-before",
                        "1",
                        "--dry-run",
                    ]
                )
            self.assertEqual(preview, 0)
            self.assertIn("预览", buffer.getvalue())
            self.assertEqual(store.stats()["total"], 1)

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, isolated, clear=False),
                contextlib.redirect_stdout(buffer),
            ):
                cleared = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "alerts",
                        "--clear-before",
                        "1",
                    ]
                )
            self.assertEqual(cleared, 0)
            self.assertEqual(store.stats()["total"], 0)

    def test_alerts_command_requires_confirmation_for_clear_all(self) -> None:
        """--clear-all 必须显式带上 --yes。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            state_dir = Path(temporary_directory)
            store = TrafficAlertStore(state_dir)
            store.record([_sample_alert()], now=time.time())

            failed = main(["--state-dir", str(state_dir), "alerts", "--clear-all"])
            self.assertEqual(failed, 2)
            self.assertEqual(store.stats()["total"], 1)

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                confirmed = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "alerts",
                        "--clear-all",
                        "--yes",
                    ]
                )
            self.assertEqual(confirmed, 0)
            self.assertEqual(store.stats()["total"], 0)

    def test_alerts_command_prints_session_activity(self) -> None:
        """alerts 默认只展示行为摘要，内容摘要要显式打开。"""

        moment = 1_789_000_000.0
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_dir = root / "state"
            codex = root / "codex"
            started = to_local(moment - 60)
            session = (
                codex
                / "sessions"
                / started.strftime("%Y")
                / started.strftime("%m")
                / started.strftime("%d")
                / (
                    "rollout-"
                    f"{started.strftime('%Y-%m-%dT%H-%M-%S')}-"
                    "019ed409-4ff8-7083-98a5-2502125735ce.jsonl"
                )
            )
            session.parent.mkdir(parents=True)
            inside = datetime.fromtimestamp(moment - 10, tz=timezone.utc).isoformat()
            inside = inside.replace("+00:00", "Z")
            meta_time = datetime.fromtimestamp(moment - 80, tz=timezone.utc).isoformat()
            lines = [
                {
                    "timestamp": meta_time.replace("+00:00", "Z"),
                    "type": "session_meta",
                    "payload": {
                        "id": "019ed409-4ff8-7083-98a5-2502125735ce",
                        "cwd": "/home/dev/project",
                    },
                },
                {
                    "timestamp": inside,
                    "type": "event_msg",
                    "payload": {"type": "user_message", "message": "机密正文"},
                },
                {
                    "timestamp": inside,
                    "type": "response_item",
                    "payload": {
                        "type": "function_call",
                        "name": "exec_command",
                        "arguments": json.dumps({"cmd": "cat /tmp/main.py"}),
                        "call_id": "c1",
                    },
                },
            ]
            session.write_text(
                "\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n",
                encoding="utf-8",
            )
            os.utime(session, (moment, moment))
            store = TrafficAlertStore(state_dir)
            alert = _sample_alert(moment)
            store.record([alert], now=moment)
            isolated = _missing_provider_env(root)
            isolated["CODEX_HOME"] = str(codex)
            isolated.update(
                {
                    "OPENCODE_DB": str(root / "missing-opencode.db"),
                    "CURSOR_CONFIG_DIR": str(root / "missing-cursor"),
                    "GEMINI_CLI_HOME": str(root / "missing-gemini"),
                    "QWEN_HOME": str(root / "missing-qwen"),
                    "AIDER_HOME": str(root / "missing-aider"),
                }
            )

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, isolated, clear=False),
                contextlib.redirect_stdout(buffer),
            ):
                listed = main(["--state-dir", str(state_dir), "alerts"])
            text = buffer.getvalue()
            self.assertEqual(listed, 1)
            self.assertIn("行为：", text)
            self.assertIn("读取代码", text)
            self.assertNotIn("机密正文", text)

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, isolated, clear=False),
                contextlib.redirect_stdout(buffer),
            ):
                main(["--state-dir", str(state_dir), "alerts", "--json"])
            payload = json.loads(buffer.getvalue())
            context = payload["alerts"][0]["context"]
            self.assertTrue(context["found"])
            self.assertIn("读取代码", context["activity_summary"])
            self.assertNotIn("events", context)
            self.assertNotIn("机密正文", buffer.getvalue())

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, isolated, clear=False),
                contextlib.redirect_stdout(buffer),
            ):
                main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "alerts",
                        "--json",
                        "--alert-context-content",
                    ]
                )
            revealed = json.loads(buffer.getvalue())
            events = revealed["alerts"][0]["context"]["events"]
            self.assertTrue(
                any("机密正文" in str(event.get("detail") or "") for event in events)
            )


    def test_usage_command_searches_token_history(self) -> None:
        """usage 子命令应按日期、模型和会话检索用量索引。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_dir = root / "state"
            _write_usage_index(root)
            aggregator = UsageAggregator(
                discovery_interval=0.01,
                refresh_interval=0.01,
                cache_path=state_dir / "usage-index.sqlite3",
            )
            aggregator.snapshot(
                {"codex": MultiSessionRegistry(state_dir)},
                account_metadata={
                    "codex": {
                        "account_id": "account-personal",
                        "profile_name": "codex",
                        "codex_home": str(root / ".codex"),
                    }
                },
                now=time.time(),
            )

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                listed = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "usage",
                        "--days",
                        "0",
                        "--json",
                    ]
                )
            payload = json.loads(buffer.getvalue())

            self.assertEqual(listed, 0)
            self.assertTrue(payload["search"]["available"])
            self.assertEqual(payload["search"]["totals"]["records"], 2)
            self.assertEqual(payload["search"]["totals"]["total_tokens"], 9_000)
            self.assertEqual(payload["facets"]["models"], ["gpt-5.6-luna"])

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                filtered = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "usage",
                        "--days",
                        "0",
                        "--session",
                        "44444444",
                        "--limit",
                        "5",
                    ]
                )
            self.assertEqual(filtered, 0)
            self.assertIn("44444444", buffer.getvalue())
            self.assertIn("9.0K", buffer.getvalue())

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                by_model = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "usage",
                        "--days",
                        "0",
                        "--group",
                        "model",
                    ]
                )
            self.assertEqual(by_model, 0)
            self.assertIn("gpt-5.6-luna", buffer.getvalue())

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                by_account = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "usage",
                        "--days",
                        "0",
                        "--group",
                        "account",
                        "--json",
                    ]
                )
            account_payload = json.loads(buffer.getvalue())

            self.assertEqual(by_account, 0)
            self.assertEqual(account_payload["search"]["group"], "account")
            self.assertEqual(
                [row["account"] for row in account_payload["search"]["rows"]],
                ["account-personal"],
            )
            self.assertEqual(
                account_payload["search"]["rows"][0]["products"],
                ["Codex CLI"],
            )
            self.assertEqual(
                account_payload["facets"]["accounts"],
                ["account-personal"],
            )

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                filtered_by_account = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "usage",
                        "--days",
                        "0",
                        "--group",
                        "account",
                        "--account",
                        "account-personal",
                    ]
                )
            self.assertEqual(filtered_by_account, 0)
            self.assertIn("account-personal", buffer.getvalue())
            self.assertIn("Codex CLI", buffer.getvalue())

            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                missing_account = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "usage",
                        "--days",
                        "0",
                        "--account",
                        "nobody",
                    ]
                )
            self.assertEqual(missing_account, 0)
            self.assertIn("没有符合条件的用量记录", buffer.getvalue())

    def test_usage_command_without_index_is_empty(self) -> None:
        """用量索引不存在时给出提示而不是报错。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            buffer = io.StringIO()
            with contextlib.redirect_stdout(buffer):
                code = main(
                    [
                        "--state-dir",
                        str(Path(temporary_directory) / "state"),
                        "usage",
                    ]
                )

        self.assertEqual(code, 0)
        self.assertIn("没有可检索的用量索引", buffer.getvalue())


    def test_parser_accepts_disk_and_session_cleanup_options(self) -> None:
        """disk 与 sessions 的归档/清理参数应被解析。"""

        parser = build_parser()
        disk_args = parser.parse_args(
            ["disk", "--days", "14", "--disk-warn-gb", "2.5", "--json"]
        )
        self.assertEqual(disk_args.command, "disk")
        self.assertEqual(disk_args.days, 14)
        self.assertEqual(disk_args.disk_warn_gb, 2.5)
        self.assertTrue(disk_args.json)
        self.assertEqual(
            disk_args.disk_total_warn_gb,
            DEFAULT_TOTAL_WARN_GIB,
        )

        session_args = parser.parse_args(
            [
                "sessions",
                "--archive",
                "--older-than",
                "7",
                "--min-size-mb",
                "1",
                "--yes",
            ]
        )
        self.assertTrue(session_args.archive)
        self.assertFalse(session_args.clean)
        self.assertEqual(session_args.older_than, 7)
        self.assertEqual(session_args.min_size_mb, 1.0)
        self.assertTrue(session_args.yes)
        self.assertEqual(
            session_args.session_turn_warn,
            DEFAULT_SESSION_TURN_WARN,
        )

        restore_args = parser.parse_args(
            ["sessions", "--restore", "/tmp/a.tar.gz", "--to", "/tmp/out"]
        )
        self.assertEqual(restore_args.restore, Path("/tmp/a.tar.gz"))
        self.assertEqual(restore_args.to, Path("/tmp/out"))

        daemon_args = parser.parse_args(
            [
                "daemon",
                "--session-turn-warn",
                "50",
                "--session-context-warn-tokens",
                "100000",
                "--disk-warn-gb",
                "1",
                "--disk-total-warn-gb",
                "3",
            ]
        )
        self.assertEqual(daemon_args.session_turn_warn, 50)
        self.assertEqual(daemon_args.session_context_warn_tokens, 100_000)
        self.assertEqual(daemon_args.disk_warn_gb, 1.0)
        self.assertEqual(daemon_args.disk_total_warn_gb, 3.0)

    def test_disk_command_reports_usage_and_preview(self) -> None:
        """disk 命令应输出目录占用、提醒和清理预览。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            _write_stale_session(home, 100)

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                code = main(
                    [
                        "--state-dir",
                        str(root / "state"),
                        "--codex-home",
                        str(home),
                        "disk",
                        "--days",
                        "30",
                        "--disk-warn-gb",
                        "0.000001",
                        "--disk-total-warn-gb",
                        "0.000001",
                    ]
                )

        output = buffer.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("Codex (codex)", output)
        self.assertIn("超过单目录", output)
        self.assertIn("预览", output)
        self.assertIn("1 个超过 30 天", output)

    def test_sessions_archive_and_restore_round_trip(self) -> None:
        """sessions --archive 先预览，带 --yes 才归档，并支持恢复。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            session = _write_stale_session(home, 100)
            state_dir = root / "state"

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                previewed = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--archive",
                        "--older-than",
                        "30",
                    ]
                )
            self.assertEqual(previewed, 0)
            self.assertIn("加上 --yes", buffer.getvalue())
            self.assertTrue(session.exists())

            # 文本输出要报告实际减少的磁盘占用；用另一份副本跑，不影响下面的 JSON 流程。
            other_home = root / "text" / ".codex"
            _write_stale_session(other_home, 100)
            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                main(
                    [
                        "--state-dir",
                        str(root / "text" / "state"),
                        "--codex-home",
                        str(other_home),
                        "sessions",
                        "--archive",
                        "--older-than",
                        "30",
                        "--yes",
                    ]
                )
            self.assertIn("减少磁盘占用", buffer.getvalue())

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                archived = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--archive",
                        "--older-than",
                        "30",
                        "--yes",
                        "--json",
                    ]
                )
            result = json.loads(buffer.getvalue())
            self.assertEqual(archived, 0)
            self.assertEqual(result["count"], 1)
            self.assertFalse(session.exists())
            archive = Path(result["archive"])
            self.assertTrue(archive.is_file())

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                restored = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--restore",
                        str(archive),
                        "--to",
                        str(root / "restore"),
                        "--json",
                    ]
                )
            payload = json.loads(buffer.getvalue())
            self.assertEqual(restored, 0)
            self.assertEqual(payload["restored"], 1)
            self.assertEqual(payload["total"], 1)
            self.assertEqual(payload["skipped"], [])
            self.assertEqual(
                len(list((root / "restore").glob("**/rollout-*.jsonl"))),
                1,
            )

            # 重复恢复到同一目录时全部跳过，不再覆盖已有文件，文本输出要报告冲突。
            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                repeated = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--restore",
                        str(archive),
                        "--to",
                        str(root / "restore"),
                    ]
                )
            repeated_output = buffer.getvalue()
            self.assertEqual(repeated, 0)
            self.assertIn("恢复 0 个会话文件", repeated_output)
            self.assertIn("跳过 1 个（已存在 1 / 活动 0）", repeated_output)

    def test_sessions_clean_requires_yes(self) -> None:
        """没有 --yes 时 sessions --clean 只预览，不删除文件。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            session = _write_stale_session(home, 100)

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                code = main(
                    [
                        "--state-dir",
                        str(root / "state"),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--clean",
                        "--older-than",
                        "30",
                        "--json",
                    ]
                )
            still_there = session.exists()

        self.assertEqual(code, 0)
        self.assertEqual(json.loads(buffer.getvalue())["count"], 1)
        self.assertTrue(still_there)


    def test_sessions_clean_reports_actual_deleted_bytes(self) -> None:
        """--yes 清理后显示实际删除数和实际释放量，而不是计划值。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            session = _write_stale_session(home, 100)
            expected = session.stat().st_size

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                code = main(
                    [
                        "--state-dir",
                        str(root / "state"),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--clean",
                        "--older-than",
                        "30",
                        "--yes",
                    ]
                )
            output = buffer.getvalue()
            removed = not session.exists()

        self.assertEqual(code, 0)
        self.assertTrue(removed)
        self.assertIn("实际删除 1 个会话文件", output)
        self.assertIn("实际释放", output)
        self.assertIn(format_bytes(expected), output)

    def test_sessions_archive_single_session_by_id(self) -> None:
        """--session 支持按会话 ID 或路径单独归档，缺省只预览。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            target = _write_stale_session(home, 100)
            other = _write_stale_session(
                home,
                100,
                session_id="77777777-7777-4777-8777-777777777777",
                day="02",
            )
            session_id = target.name.split("-", 6)[-1].removesuffix(".jsonl")

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                previewed = main(
                    [
                        "--state-dir",
                        str(root / "state"),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--archive",
                        "--session",
                        session_id,
                        "--json",
                    ]
                )
            preview = json.loads(buffer.getvalue())

            self.assertEqual(previewed, 0)
            self.assertEqual(preview["count"], 1)
            self.assertEqual(preview["files"][0]["path"], str(target))
            self.assertTrue(target.exists())
            self.assertTrue(other.exists())

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                archived = main(
                    [
                        "--state-dir",
                        str(root / "state"),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--archive",
                        "--session",
                        str(target),
                        "--yes",
                        "--json",
                    ]
                )
            result = json.loads(buffer.getvalue())
            target_exists = target.exists()
            other_exists = other.exists()

        self.assertEqual(archived, 0)
        self.assertEqual(result["count"], 1)
        self.assertFalse(target_exists)
        self.assertTrue(other_exists)

    def test_sessions_archive_unknown_session_is_rejected(self) -> None:
        """未知会话 ID 应给出提示并以退出码 2 结束。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            _write_stale_session(home, 100)

            with mock.patch.dict(os.environ, _missing_provider_env(root)):
                code = main(
                    [
                        "--state-dir",
                        str(root / "state"),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--archive",
                        "--session",
                        "not-a-real-session",
                    ]
                )

        self.assertEqual(code, 2)

    def test_active_session_paths_reuses_monitor_but_requeries(self) -> None:
        """回调只构造一次监控器，每次调用仍重新查询注册表和外部进程。"""

        registry = mock.Mock()
        registry.list_sessions.side_effect = [
            [mock.Mock(pids=(1,), jsonl_path="/sessions/a.jsonl")],
            [
                mock.Mock(pids=(1,), jsonl_path="/sessions/a.jsonl"),
                mock.Mock(pids=(2,), jsonl_path="/sessions/b.jsonl"),
                mock.Mock(pids=(), jsonl_path="/sessions/c.jsonl"),
            ],
        ]
        monitor = mock.Mock(account_monitors=[mock.Mock(registry=registry)])
        dirs = mock.Mock()
        dirs.provider_homes.return_value = {}
        args = argparse.Namespace(state_dir=Path("/state"))
        with mock.patch(
            "a_token_monitor.cli.disk.MultiAccountMonitor", return_value=monitor
        ) as factory, mock.patch(
            "a_token_monitor.cli.disk._effective_scan_dirs", return_value=dirs
        ) as effective, mock.patch(
            "a_token_monitor.cli.disk._accounts", return_value=()
        ), mock.patch(
            "a_token_monitor.cli.disk.external_active_session_paths",
            side_effect=[set(), {"/sessions/x.jsonl"}],
        ) as external:
            collect = _active_session_paths(args)
            first = collect()
            second = collect()

        self.assertEqual(factory.call_count, 1)
        self.assertEqual(effective.call_count, 1)
        self.assertEqual(registry.list_sessions.call_count, 2)
        registry.list_sessions.assert_called_with(active_only=True)
        self.assertEqual(external.call_count, 2)
        self.assertEqual(first, {str(Path("/sessions/a.jsonl"))})
        self.assertEqual(
            second,
            {
                str(Path("/sessions/a.jsonl")),
                str(Path("/sessions/b.jsonl")),
                "/sessions/x.jsonl",
            },
        )

    def test_resolve_session_paths_none_allows_age_filter(self) -> None:
        """没传 --session 时返回空元组，后续才能按天数批量选取。"""

        monitor = mock.Mock()
        self.assertEqual(_resolve_session_paths(monitor, None), ())
        monitor.sessions.assert_not_called()

    def test_resolve_session_paths_empty_list_is_rejected(self) -> None:
        """显式空列表不能当成没传 --session。"""

        monitor = mock.Mock()
        with self.assertRaises(HousekeepingError) as raised:
            _resolve_session_paths(monitor, [])
        self.assertIn("--session 不能为空", str(raised.exception))
        monitor.sessions.assert_not_called()

    def test_sessions_blank_session_key_is_rejected(self) -> None:
        """空串或纯空格 --session 不能退化为按天数批量清理。"""

        for blank in ("", "   "):
            with tempfile.TemporaryDirectory() as temporary_directory:
                root = Path(temporary_directory)
                home = root / ".codex"
                first = _write_stale_session(home, 90)
                second = _write_stale_session(
                    home,
                    90,
                    session_id="88888888-8888-4888-8888-888888888888",
                    day="02",
                )
                self._assert_session_cleanup_rejected(
                    root,
                    (home,),
                    session_values=(blank,),
                    message_parts=(
                        "第 1 个 --session 是空值",
                        "扩大清理范围",
                    ),
                    remaining=(first, second),
                )

    def test_sessions_mixed_blank_session_key_is_rejected(self) -> None:
        """有效 ID 和空串混用时整体拒绝，不能跳过空值后继续。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            first = _write_stale_session(home, 90)
            second = _write_stale_session(
                home,
                90,
                session_id="88888888-8888-4888-8888-888888888888",
                day="02",
            )
            self._assert_session_cleanup_rejected(
                root,
                (home,),
                session_values=(
                    "99999999-9999-4999-8999-999999999999",
                    "",
                ),
                message_parts=(
                    "第 2 个 --session 是空值",
                    "扩大清理范围",
                ),
                remaining=(first, second),
            )

    def test_sessions_unknown_session_does_not_delete(self) -> None:
        """找不到匹配会话时拒绝操作，且不调用预览、归档或删除。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            first = _write_stale_session(home, 90)
            second = _write_stale_session(
                home,
                90,
                session_id="88888888-8888-4888-8888-888888888888",
                day="02",
            )
            self._assert_session_cleanup_rejected(
                root,
                (home,),
                session_values=("not-a-real-session",),
                message_parts=("找不到会话 not-a-real-session",),
                remaining=(first, second),
            )

    def test_sessions_duplicate_id_across_homes_is_rejected(self) -> None:
        """跨账号同一会话 ID 必须改用完整路径，不能静默选中其中一个。"""

        session_id = "77777777-7777-4777-8777-777777777777"
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home_a = root / "home_a"
            home_b = root / "home_b"
            first = _write_stale_session(home_a, 90, session_id=session_id)
            second = _write_stale_session(home_b, 90, session_id=session_id)
            self._assert_session_cleanup_rejected(
                root,
                (home_a, home_b),
                session_values=(session_id,),
                message_parts=(
                    f"会话 ID {session_id} 匹配到 2 个会话",
                    str(first),
                    str(second),
                    "请改用完整 JSONL 路径",
                ),
                remaining=(first, second),
            )

            with mock.patch.dict(os.environ, _missing_provider_env(root)):
                code = main(
                    [
                        "--state-dir",
                        str(root / "state"),
                        "--codex-home",
                        str(home_a),
                        "--codex-home",
                        str(home_b),
                        "sessions",
                        "--clean",
                        "--session",
                        str(first),
                        "--yes",
                    ]
                )

            self.assertEqual(code, 0)
            self.assertFalse(first.exists())
            self.assertTrue(second.exists())

    def test_sessions_preview_without_session_still_selects_by_age(self) -> None:
        """不传 --session 时预览仍按天数选中过期会话。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            first = _write_stale_session(home, 90)
            second = _write_stale_session(
                home,
                90,
                session_id="88888888-8888-4888-8888-888888888888",
                day="02",
            )
            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                code = main(
                    [
                        "--state-dir",
                        str(root / "state"),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--clean",
                        "--json",
                    ]
                )
            first_exists = first.exists()
            second_exists = second.exists()

        preview = json.loads(buffer.getvalue())
        self.assertEqual(code, 0)
        self.assertEqual(preview["count"], 2)
        self.assertTrue(first_exists)
        self.assertTrue(second_exists)

    def _assert_session_cleanup_rejected(
        self,
        root: Path,
        homes: tuple[Path, ...],
        session_values: tuple[str, ...],
        message_parts: tuple[str, ...],
        remaining: tuple[Path, ...],
    ) -> None:
        """确认 --clean/--archive --yes 在非法 --session 下都不执行。"""

        for action in ("--clean", "--archive"):
            argv = ["--state-dir", str(root / "state")]
            for home in homes:
                argv.extend(["--codex-home", str(home)])
            argv.extend(["sessions", action, "--yes"])
            for value in session_values:
                argv.extend(["--session", value])
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                mock.patch.object(HousekeepingMonitor, "clean") as clean,
                mock.patch.object(HousekeepingMonitor, "archive") as archive,
                mock.patch.object(HousekeepingMonitor, "preview") as preview,
                self.assertLogs(
                    "a_token_monitor.cli.main",
                    level="ERROR",
                ) as captured,
            ):
                code = main(argv)
            self.assertEqual(code, 2)
            clean.assert_not_called()
            archive.assert_not_called()
            preview.assert_not_called()
            log_text = "\n".join(captured.output)
            for part in message_parts:
                self.assertIn(part, log_text)
            for path in remaining:
                self.assertTrue(path.exists())


    def test_service_plist_prints_systemd_unit(self) -> None:
        """service plist 在 Linux 打印 systemd 单元。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            buffer = io.StringIO()
            with (
                mock.patch("a_token_monitor.service.sys.platform", "linux"),
                contextlib.redirect_stdout(buffer),
            ):
                code = main(
                    ["--state-dir", str(root / "state"), "service", "plist"]
                )

        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("[Unit]", output)
        self.assertIn("ExecStart=", output)
        # systemd 单元里每个参数单独加引号
        self.assertIn('"service" "run"', output)

    def test_service_plist_prints_launchd_plist_on_macos(self) -> None:
        """service plist 在 macOS 打印 LaunchAgent plist。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            buffer = io.StringIO()
            with (
                mock.patch("a_token_monitor.service.sys.platform", "darwin"),
                contextlib.redirect_stdout(buffer),
            ):
                code = main(
                    ["--state-dir", str(root / "state"), "service", "plist"]
                )

        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("<key>Label</key>", output)
        self.assertIn("com.a-token-monitor.daemon", output)
        self.assertIn("<key>RunAtLoad</key>", output)
        self.assertIn("<string>service</string>", output)
        self.assertIn("<string>run</string>", output)
        self.assertIn(str(root / "state" / "launchd.log"), output)

    @requires_proc
    def test_traffic_without_netlink_degrades_instead_of_crashing(self) -> None:
        """没有 AF_NETLINK 时 traffic 命令给平台说明而不是抛异常。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            buffer = io.StringIO()
            saved = socket.AF_NETLINK
            del socket.AF_NETLINK
            try:
                with (
                    mock.patch("a_token_monitor.cli.traffic.time.sleep"),
                    mock.patch("a_token_monitor.traffic.time.sleep"),
                    contextlib.redirect_stdout(buffer),
                ):
                    code = main(
                        [
                            "--state-dir",
                            str(root / "state"),
                            "traffic",
                            "--sample-seconds",
                            "1",
                        ]
                    )
            finally:
                socket.AF_NETLINK = saved

        self.assertEqual(code, 0)
        output = buffer.getvalue()
        self.assertIn("netlink", output)

    def test_session_usage_note_reads_unified_view(self) -> None:
        """会话行尾的轮数说明统一从视图 usage 字段读取。"""

        view = {
            "usage": {
                "turns": 120,
                "context_tokens": 300_000,
                "total_tokens": 1_000_000,
                "model": "claude-sonnet-4-5",
                "reminder": {"message": "会话建议切换"},
            }
        }

        note = _session_usage_note(view)
        self.assertIn("120 轮", note)
        # 中文注释：token 数量按 K/M/B 压缩显示（长数字不再一位位去数）。
        self.assertIn("300.0K token", note)
        self.assertIn("1.00M token", note)
        self.assertIn("claude-sonnet-4-5", note)
        self.assertIn("建议开新会话", note)

        quiet = {"usage": {**view["usage"], "reminder": None}}
        self.assertNotIn("建议开新会话", _session_usage_note(quiet))
        self.assertEqual(_session_usage_note({}), "")
        self.assertEqual(_session_usage_note(None), "")

    def test_session_context_warn_default_is_compact(self) -> None:
        """帮助里的 token 默认值也按 K/M/B 显示，不写六位整数。"""

        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            with self.assertRaises(SystemExit):
                main(["sessions", "--help"])
        output = buffer.getvalue()
        self.assertIn("200.0K", output)
        self.assertNotIn("200000", output)

    def test_service_install_config_without_codex(self) -> None:
        """没有 Codex CLI/CODEX_HOME 也能生成后台服务配置。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            args = build_parser().parse_args(
                ["--state-dir", str(root / "state"), "service", "install"]
            )
            with mock.patch.dict(os.environ, {"CODEX_HOME": str(root / "missing")}):
                config = _service_config(args)
            config.save()
            loaded = ServiceConfig.load(config.config_path)

        self.assertEqual(config.codex_homes, ())
        # 没有 Codex 账号时不解析可执行文件，保留原始命令名
        self.assertEqual(config.codex_path, "codex")
        self.assertEqual(loaded.codex_homes, ())

    def test_sessions_command_keeps_shared_usage_index_of_other_providers(self) -> None:
        """一次性 sessions 命令不能按自己的扫描范围清理 daemon 共享的用量索引。

        这里的 Grok 目录不在默认位置、也没传给命令，命令的扫描范围里没有它；
        之前 sessions 刷新索引时会把 daemon 建好的这部分索引整行删掉。
        """

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            grok = root / "elsewhere" / ".grok"
            (grok / "logs").mkdir(parents=True)
            (grok / "sessions").mkdir()
            (grok / "logs" / "unified.jsonl").write_text(
                json.dumps(
                    {
                        "ts": "2026-10-08T01:00:01Z",
                        "msg": "shell.turn.inference_done",
                        "sid": "session-1",
                        "ctx": {
                            "loop_index": 0,
                            "prompt_tokens": 1000,
                            "cached_prompt_tokens": 0,
                            "completion_tokens": 50,
                            "reasoning_tokens": 0,
                        },
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            state = root / "state"
            state.mkdir()
            index_path = state / "usage-index.sqlite3"
            daemon_index = UsageAggregator(cache_path=index_path, homes={"grok": (grok,)})
            daemon_index.refresh_index({})
            daemon_index.close()

            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(io.StringIO()),
                contextlib.redirect_stderr(io.StringIO()),
            ):
                main(["--state-dir", str(state), "sessions"])
            with contextlib.closing(sqlite3.connect(index_path)) as connection:
                rows = connection.execute("SELECT COUNT(*) FROM usage_delta").fetchone()[0]

        self.assertEqual(rows, 1)

    def test_sessions_command_does_not_prune_history(self) -> None:
        """普通 sessions 查询不能触发历史清理，即使保留期低于记录年龄。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory).resolve()
            state = root / "state"
            state.mkdir()
            index_path = state / "usage-index.sqlite3"
            store = _UsageIndexStore(index_path)
            store.close()
            old_ts = time.time() - 100 * 86_400
            usage_payload = json.dumps(
                {
                    "input_tokens": 100,
                    "cached_input_tokens": 0,
                    "output_tokens": 0,
                    "reasoning_output_tokens": 0,
                    "total_tokens": 100,
                }
            )
            with contextlib.closing(sqlite3.connect(index_path)) as connection, connection:
                connection.execute(
                    "INSERT INTO usage_file_state "
                    "(path, inode, mtime_ns, file_size, next_offset, complete, state_json) "
                    "VALUES (?, 1, 1, 1, 1, 1, '{}')",
                    (str(root / "old.jsonl"),),
                )
                connection.execute(
                    "INSERT INTO usage_delta "
                    "(path, kind, timestamp, model, usage_json, billing_usage_json, project) "
                    "VALUES (?, 'total', ?, 'gpt-5', ?, ?, 'proj')",
                    (str(root / "old.jsonl"), old_ts, usage_payload, usage_payload),
                )

            # 模拟 daemon 配置了长保留期（无 settings.json Web 覆盖）并跑过维护。
            daemon = MultiAccountMonitor(
                accounts=(),
                state_dir=state,
                config=MonitorConfig(auto_resume=False, usage_retention_days=365.0),
                homes={key: () for key in home_keys()},
            )
            try:
                daemon._run_maintenance(time.time())
            finally:
                daemon.close()

            def run_sessions_twice() -> int:
                with (
                    mock.patch.dict(os.environ, _missing_provider_env(root)),
                    mock.patch("a_token_monitor.multi_account.QuotaSampler") as sampler_cls,
                    contextlib.redirect_stdout(io.StringIO()),
                    contextlib.redirect_stderr(io.StringIO()),
                ):
                    main(["--state-dir", str(state), "sessions"])
                    main(["--state-dir", str(state), "sessions"])
                sampler_cls.assert_not_called()
                with contextlib.closing(sqlite3.connect(index_path)) as connection:
                    return int(
                        connection.execute(
                            "SELECT COUNT(*) FROM usage_delta"
                        ).fetchone()[0]
                    )

            rows_before_settings = run_sessions_twice()
            RetentionSettings(overrides={"usage_days": 365.0}).save(
                state / "settings.json"
            )
            rows_after_settings = run_sessions_twice()
            quota_db_exists = (state / "quota-cycles.sqlite3").exists()

        self.assertEqual(rows_before_settings, 1)
        self.assertEqual(rows_after_settings, 1)
        self.assertFalse(quota_db_exists)

    def test_quota_without_any_provider_prints_hint(self) -> None:
        """没有任何账号时 quota 给出可读提示而不是空输出。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                code = main(["--state-dir", str(root / "state"), "quota"])

        self.assertEqual(code, 2)
        self.assertIn("未发现任何账号", buffer.getvalue())

    def test_daemon_monitor_prefers_web_scan_dirs(self) -> None:
        """daemon 组装监控器时 Web 扫描目录覆盖优先于命令行参数。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_dir = root / "state"
            state_dir.mkdir()
            cli_grok = root / "cli-grok"
            web_grok = root / "web-grok"
            ScanDirsConfig(overrides={"grok": (web_grok,)}).save(
                state_dir / "scan-dirs.json"
            )
            args = build_parser().parse_args(
                [
                    "--state-dir",
                    str(state_dir),
                    "--grok-home",
                    str(cli_grok),
                    "daemon",
                ]
            )
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                mock.patch(
                    "a_token_monitor.cli.daemon.MultiAccountMonitor"
                ) as monitor_class,
            ):
                monitor = _monitor(args)
            kwargs = monitor_class.call_args.kwargs

        self.assertIs(monitor, monitor_class.return_value)
        self.assertEqual(kwargs["homes"]["grok"], (web_grok,))
        self.assertEqual(kwargs["accounts"], ())
        # 没有覆盖也没有命令行参数的 provider 传 None，保留自动探测。
        self.assertIsNone(kwargs["homes"]["kimi"])
        self.assertIsNone(kwargs["homes"]["dsh"])
        self.assertIsNone(kwargs["homes"]["commandcode"])
        self.assertIsNone(kwargs["homes"]["claude"])
        self.assertIsInstance(
            kwargs["scan_dirs_controller"],
            ScanDirsController,
        )

    def test_daemon_monitor_uses_cli_homes_without_web_override(self) -> None:
        """没有 Web 覆盖时命令行参数优先于自动探测。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_dir = root / "state"
            state_dir.mkdir()
            cli_grok = root / "cli-grok"
            cli_grok.mkdir()
            auto_grok = root / "auto-grok"
            auto_grok.mkdir()
            env = _missing_provider_env(root)
            env["GROK_HOME"] = str(auto_grok)
            args = build_parser().parse_args(
                [
                    "--state-dir",
                    str(state_dir),
                    "--grok-home",
                    str(cli_grok),
                    "daemon",
                ]
            )
            with (
                mock.patch.dict(os.environ, env),
                mock.patch(
                    "a_token_monitor.cli.daemon.MultiAccountMonitor"
                ) as monitor_class,
            ):
                _monitor(args)
            kwargs = monitor_class.call_args.kwargs

        self.assertEqual(kwargs["homes"]["grok"], (cli_grok,))
        self.assertIsInstance(
            kwargs["scan_dirs_controller"],
            ScanDirsController,
        )

    def test_one_shot_command_tolerates_corrupt_scan_dirs_config(self) -> None:
        """scan-dirs.json 损坏时一次性命令降级为命令行/自动探测而不是报错。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state_dir = root / "state"
            state_dir.mkdir()
            (state_dir / "scan-dirs.json").write_text(
                "{ 这不是合法 JSON",
                encoding="utf-8",
            )
            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                mock.patch("a_token_monitor.cli.quota._accounts", return_value=()),
                contextlib.redirect_stdout(buffer),
            ):
                code = main(["--state-dir", str(state_dir), "quota"])

        self.assertEqual(code, 2)
        self.assertIn("未发现任何账号", buffer.getvalue())


    def test_parser_accepts_bundle_options_and_rejects_conflicts(self) -> None:
        """--export-all / --import-bundle 与归档、清理、恢复互斥。"""

        parser = build_parser()
        exported = parser.parse_args(["sessions", "--export-all", "--yes", "--json"])
        self.assertTrue(exported.export_all)
        self.assertIsNone(exported.import_bundle)
        imported = parser.parse_args(
            ["sessions", "--import-bundle", "/tmp/bundle-x.tar.gz", "--json"]
        )
        self.assertEqual(imported.import_bundle, Path("/tmp/bundle-x.tar.gz"))
        self.assertFalse(imported.export_all)
        conflicts = (
            ["--export-all", "--archive"],
            ["--export-all", "--clean"],
            ["--export-all", "--restore", "/tmp/a.tar.gz"],
            ["--import-bundle", "/tmp/bundle-x.tar.gz", "--archive"],
            ["--import-bundle", "/tmp/bundle-x.tar.gz", "--clean"],
            ["--export-all", "--import-bundle", "/tmp/bundle-x.tar.gz"],
        )
        for arguments in conflicts:
            with self.subTest(arguments=arguments):
                with self.assertRaises(SystemExit):
                    parser.parse_args(["sessions", *arguments])

    def test_sessions_archive_and_clean_partial_failure_keep_zero_exit_code(self) -> None:
        """归档/清理有失败项时退出码保持为 0（文本与 JSON 一致）。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / "old-machine" / ".codex"
            session = _write_stale_session(home, 100)
            state_dir = root / "state"
            for command in ("--archive", "--clean"):
                for json_mode in (False, True):
                    with self.subTest(command=command, json_mode=json_mode):
                        argv = [
                            "--state-dir",
                            str(state_dir),
                            "--codex-home",
                            str(home),
                            "sessions",
                            command,
                            "--older-than",
                            "30",
                            "--yes",
                        ]
                        if json_mode:
                            argv.append("--json")
                        buffer = io.StringIO()
                        with (
                            mock.patch.dict(
                                os.environ,
                                _missing_provider_env(root),
                            ),
                            mock.patch(
                                "a_token_monitor.housekeeping._delete_files",
                                return_value=(
                                    [],
                                    [
                                        {
                                            "path": str(session),
                                            "error": "simulated failure",
                                        }
                                    ],
                                ),
                            ),
                            contextlib.redirect_stdout(buffer),
                        ):
                            code = main(argv)
                        self.assertEqual(code, 0)
                        if json_mode:
                            payload = json.loads(buffer.getvalue())
                            self.assertEqual(len(payload["failed"]), 1)
                        else:
                            self.assertIn("删除失败", buffer.getvalue())
                        self.assertTrue(session.exists())

    def test_sessions_export_all_and_import_bundle_round_trip(self) -> None:
        """一键打包默认预览、--yes 保留原文件；新电脑从任意路径解压且不覆盖。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / "old-machine" / ".codex"
            session = _write_stale_session(home, 100)
            fresh = _write_stale_session(
                home,
                0,
                session_id="88888888-8888-4888-8888-888888888888",
                day="02",
            )
            state_dir = root / "state"
            original_mtime = session.stat().st_mtime

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                preview_code = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--export-all",
                        "--json",
                    ]
                )
            preview = json.loads(buffer.getvalue())
            self.assertEqual(preview_code, 0)
            self.assertEqual(preview["count"], 1)
            self.assertEqual(preview["skipped_recent"], 1)
            self.assertTrue(session.exists())
            self.assertTrue(fresh.exists())
            archives = state_dir / "archives"
            self.assertFalse(archives.exists() and any(archives.glob("bundle-*.tar.gz")))

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                text_preview_code = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--export-all",
                    ]
                )
            self.assertEqual(text_preview_code, 0)
            self.assertIn("加上 --yes", buffer.getvalue())
            self.assertIn("原文件会保留", buffer.getvalue())

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                exported_code = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--export-all",
                        "--yes",
                        "--json",
                    ]
                )
            exported = json.loads(buffer.getvalue())
            self.assertEqual(exported_code, 0)
            bundle = Path(exported["bundle"])
            self.assertTrue(bundle.is_file())
            self.assertTrue(bundle.name.startswith("bundle-"))
            self.assertTrue(session.exists())
            self.assertTrue(fresh.exists())
            self.assertEqual(exported["skipped_recent"], 1)

            # 模拟复制到新电脑的任意路径，不受归档目录限制。
            transfer = root / "transfer" / bundle.name
            transfer.parent.mkdir(parents=True)
            transfer.write_bytes(bundle.read_bytes())

            new_home = root / "new-machine" / ".codex"
            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                import_preview_code = main(
                    [
                        "--state-dir",
                        str(root / "new-state"),
                        "--codex-home",
                        str(new_home),
                        "sessions",
                        "--import-bundle",
                        str(transfer),
                        "--json",
                    ]
                )
            import_preview = json.loads(buffer.getvalue())
            self.assertEqual(import_preview_code, 0)
            self.assertEqual(import_preview["importable"], 1)
            self.assertFalse(new_home.exists())

            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                imported_code = main(
                    [
                        "--state-dir",
                        str(root / "new-state"),
                        "--codex-home",
                        str(new_home),
                        "sessions",
                        "--import-bundle",
                        str(transfer),
                        "--yes",
                        "--json",
                    ]
                )
            imported = json.loads(buffer.getvalue())
            self.assertEqual(imported_code, 0)
            self.assertEqual(imported["imported"], 1)
            restored = (
                new_home
                / session.relative_to(home)
            )
            self.assertTrue(restored.is_file())
            self.assertEqual(restored.read_bytes(), session.read_bytes())
            self.assertAlmostEqual(
                restored.stat().st_mtime,
                original_mtime,
                places=6,
            )

            restored.write_text("user-edited\n", encoding="utf-8")
            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                repeated_code = main(
                    [
                        "--state-dir",
                        str(root / "new-state"),
                        "--codex-home",
                        str(new_home),
                        "sessions",
                        "--import-bundle",
                        str(transfer),
                        "--yes",
                    ]
                )
            self.assertEqual(repeated_code, 0)
            self.assertIn("已存在 1 个", buffer.getvalue())
            self.assertEqual(restored.read_text(encoding="utf-8"), "user-edited\n")

    def test_import_bundle_reports_failures_with_nonzero_exit(self) -> None:
        """解压有文件失败时返回非零，并列出失败项。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / "old-machine" / ".codex"
            session = _write_stale_session(home, 100)
            state_dir = root / "state"
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                code = main(
                    [
                        "--state-dir",
                        str(state_dir),
                        "--codex-home",
                        str(home),
                        "sessions",
                        "--export-all",
                        "--yes",
                        "--json",
                    ]
                )
            self.assertEqual(code, 0)
            bundle = next((state_dir / "archives").glob("bundle-*.tar.gz"))

            # 目标会话目录被普通文件占用，写入必然失败。
            broken_home = root / "broken-machine" / ".codex"
            broken_home.mkdir(parents=True)
            (broken_home / "sessions").write_text("not a directory", encoding="utf-8")
            buffer = io.StringIO()
            with (
                mock.patch.dict(os.environ, _missing_provider_env(root)),
                contextlib.redirect_stdout(buffer),
            ):
                failed_code = main(
                    [
                        "--state-dir",
                        str(root / "broken-state"),
                        "--codex-home",
                        str(broken_home),
                        "sessions",
                        "--import-bundle",
                        str(bundle),
                        "--yes",
                        "--json",
                    ]
                )
            payload = json.loads(buffer.getvalue())
            self.assertEqual(failed_code, 1)
            self.assertEqual(payload["imported"], 0)
            self.assertEqual(len(payload["failed"]), 1)
            self.assertTrue(session.exists())


def _write_stale_session(
    home: Path,
    days_old: float,
    session_id: str = "99999999-9999-4999-8999-999999999999",
    day: str = "01",
) -> Path:
    """写入一个超过保留期的 Codex session 文件。"""

    path = (
        home
        / "sessions"
        / "2026"
        / "06"
        / day
        / f"rollout-2026-06-{day}T01-00-00-{session_id}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * 4096)
    stamp = time.time() - days_old * 86_400
    os.utime(path, (stamp, stamp))
    return path


def _write_usage_index(root: Path) -> None:
    """写入一个带会话目录的合成用量 JSONL。"""

    session = (
        root
        / ".codex"
        / "sessions"
        / "2026"
        / "08"
        / "27"
        / "rollout-2026-08-27T01-00-00-44444444-4444-4444-8444-444444444444.jsonl"
    )
    session.parent.mkdir(parents=True, exist_ok=True)
    session.write_text(
        "\n".join(
            json.dumps(event)
            for event in (
                {
                    "timestamp": "2026-08-27T01:00:00Z",
                    "type": "session_meta",
                    "payload": {"cwd": "/home/dev/delta"},
                },
                {
                    "timestamp": "2026-08-27T02:00:00Z",
                    "type": "event_msg",
                    "payload": {
                        "thread_settings": {"model": "gpt-5.6-luna"},
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 4_000,
                                "total_tokens": 4_000,
                            }
                        },
                    },
                },
                {
                    "timestamp": "2026-08-27T03:00:00Z",
                    "type": "event_msg",
                    "payload": {
                        "thread_settings": {"model": "gpt-5.6-luna"},
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 9_000,
                                "total_tokens": 9_000,
                            }
                        },
                    },
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )


if __name__ == "__main__":
    unittest.main()
