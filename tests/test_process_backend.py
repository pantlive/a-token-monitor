"""跨平台进程后端测试：Linux /proc 路径与 macOS ps + lsof 路径。"""

from __future__ import annotations

import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

from _platform_support import posix_only, requires_symlinks
from a_token_monitor import process_backend
from a_token_monitor.agents import scan_running_agents

_PS_OUTPUT = """\
    1     0 Mon Jan  1 00:00:00 2026 /sbin/launchd
  501     1 Mon Jan  1 00:00:05 2026 /Applications/Grok.app/grok --resume abc
  502   501 Mon Jan  1 00:00:06 2026 /opt/homebrew/bin/node /opt/dsh/bin/dsh web
  503     1 Mon Jan  1 00:00:07 2026 /usr/bin/vim notes.md
"""


def _lsof_output(files: dict[int, list[str]], cwds: dict[int, str]) -> str:
    """拼出 lsof -Ffn 风格的输出。"""

    lines: list[str] = []
    for pid in sorted(set(files) | set(cwds)):
        lines.append(f"p{pid}")
        if pid in cwds:
            lines.extend(["fcwd", f"n{cwds[pid]}"])
        for index, path in enumerate(files.get(pid, ()), start=3):
            lines.extend([f"f{index}", f"n{path}"])
    return "\n".join(lines) + "\n"


class ReadLinkTextTests(unittest.TestCase):
    """readlink 结果去掉 Windows 扩展路径前缀，才能和会话目录比较。"""

    def _read(self, target: str) -> str | None:
        with mock.patch.object(Path, "readlink", return_value=Path(target)):
            return process_backend.read_link_text(Path("fd") / "3")

    def test_strips_extended_prefix(self) -> None:
        self.assertEqual(self._read("\\\\?\\C:\\work\\a.jsonl"), str(Path("C:\\work\\a.jsonl")))

    def test_strips_extended_unc_prefix(self) -> None:
        self.assertEqual(
            self._read("\\\\?\\UNC\\server\\share\\a.jsonl"),
            str(Path("\\\\server\\share\\a.jsonl")),
        )

    def test_keeps_plain_targets_and_reports_missing_links(self) -> None:
        self.assertEqual(self._read("socket:[123]"), "socket:[123]")
        with mock.patch.object(Path, "readlink", side_effect=OSError):
            self.assertIsNone(process_backend.read_link_text(Path("fd") / "3"))


class BackendSelectionTests(unittest.TestCase):
    """验证后端选择与 netlink 可用性判断。"""

    def test_explicit_proc_root_always_uses_proc_backend(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            self.assertEqual(
                process_backend.select_backend(Path(temporary_directory) / "proc"),
                "proc",
            )

    def test_macos_backend_when_proc_is_missing(self) -> None:
        missing = Path("/nonexistent-proc")
        with (
            mock.patch.object(process_backend, "PROC_ROOT", missing),
            mock.patch.object(sys, "platform", "darwin"),
        ):
            self.assertEqual(process_backend.select_backend(), "macos")
            self.assertEqual(process_backend.backend_name(), "macos")
        with (
            mock.patch.object(process_backend, "PROC_ROOT", missing),
            mock.patch.object(sys, "platform", "linux"),
        ):
            # 其它平台没有 /proc 时保持 proc 语义，结果为空而不是报错
            self.assertEqual(process_backend.select_backend(), "proc")

    def test_netlink_reason_explains_macos(self) -> None:
        with mock.patch.object(process_backend, "socket", object()):
            self.assertFalse(process_backend.netlink_available())
            with mock.patch.object(sys, "platform", "darwin"):
                reason = process_backend.netlink_reason()
            self.assertIsNotNone(reason)
            self.assertIn("netlink", reason or "")
        # 中文注释：用带 AF_NETLINK 的替身模拟 Linux，不依赖运行测试的真实平台。
        with mock.patch.object(
            process_backend, "socket", types.SimpleNamespace(AF_NETLINK=16)
        ):
            self.assertIsNone(process_backend.netlink_reason())


class MacosProcessTests(unittest.TestCase):
    """验证 macOS 的 ps + lsof 解析。"""

    def _patch_run(self, lsof: str):
        """把 ps / lsof 子进程换成固定输出并统计调用次数。"""

        calls: list[tuple[str, ...]] = []

        def fake_run(command, timeout):  # noqa: ANN001, ARG001
            calls.append(tuple(command))
            if command[0] == "ps":
                return _PS_OUTPUT
            if "-i" in command:
                return "p501\nf10\nn10.0.0.9:52344->93.184.216.34:443\n"
            return lsof

        return calls, mock.patch.object(process_backend, "_run", side_effect=fake_run)

    def test_scan_processes_parses_ps_tree(self) -> None:
        calls, patcher = self._patch_run("")
        missing = Path("/nonexistent-proc")
        with (
            patcher,
            mock.patch.object(process_backend, "PROC_ROOT", missing),
            mock.patch.object(sys, "platform", "darwin"),
        ):
            process_backend.reset_cache()
            processes = process_backend.scan_processes()

        self.assertEqual(sorted(processes), [1, 501, 502, 503])
        self.assertEqual(processes[502].ppid, 501)
        self.assertEqual(processes[502].command[0], "/opt/homebrew/bin/node")
        self.assertEqual(processes[502].comm, "node")
        self.assertTrue(processes[501].start_token.startswith("macos:"))
        self.assertTrue(any(call[0] == "ps" for call in calls))

    # 中文注释：模拟 macOS 的 lsof 输出，路径必须是 POSIX 写法，Windows 临时目录不适用。
    @posix_only
    def test_scan_agents_uses_lsof_for_cwd_and_open_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            transcript = root / "chat_history.jsonl"
            transcript.write_text("", encoding="utf-8")
            calls, patcher = self._patch_run(
                _lsof_output({501: [str(transcript)]}, {501: str(root)})
            )
            missing = Path("/nonexistent-proc")
            with (
                patcher,
                mock.patch.object(process_backend, "PROC_ROOT", missing),
                mock.patch.object(sys, "platform", "darwin"),
            ):
                process_backend.reset_cache()
                agents = process_backend.scan_macos_agents()

            found = {agent.pid: agent for agent in agents}

        self.assertIn(501, found)
        self.assertNotIn(503, found)  # vim 不是 agent
        grok = found[501]
        self.assertEqual(grok.product, "grok")
        self.assertEqual(grok.cwd, root)
        self.assertEqual(grok.open_paths, (transcript,))
        self.assertEqual(grok.command[0], "/Applications/Grok.app/grok")
        lsof_calls = [call for call in calls if call[0] == "lsof"]
        self.assertTrue(lsof_calls)
        self.assertIn("-a", lsof_calls[0])

    def test_scan_agents_filters_products_and_ignores_pids(self) -> None:
        _, patcher = self._patch_run("")
        missing = Path("/nonexistent-proc")
        with (
            patcher,
            mock.patch.object(process_backend, "PROC_ROOT", missing),
            mock.patch.object(sys, "platform", "darwin"),
        ):
            process_backend.reset_cache()
            only_dsh = process_backend.scan_macos_agents(products=("dsh",))
            without_grok = process_backend.scan_macos_agents(ignore_pids=(501,))

        self.assertEqual([agent.pid for agent in only_dsh], [502])
        self.assertNotIn(501, [agent.pid for agent in without_grok])

    def test_lsof_results_are_cached_within_ttl(self) -> None:
        calls, patcher = self._patch_run("")
        missing = Path("/nonexistent-proc")
        with (
            patcher,
            mock.patch.object(process_backend, "PROC_ROOT", missing),
            mock.patch.object(sys, "platform", "darwin"),
        ):
            process_backend.reset_cache()
            process_backend.scan_macos_agents()
            first = len(calls)
            process_backend.scan_macos_agents()
            second = len(calls)
            process_backend.reset_cache()
            process_backend.scan_macos_agents()
            third = len(calls)

        self.assertEqual(first, second)  # 命中缓存，不再 fork
        self.assertGreater(third, second)  # 清缓存后重新查询

    # 中文注释：模拟 macOS 的 lsof 输出，路径必须是 POSIX 写法，Windows 临时目录不适用。
    @posix_only
    def test_parse_lsof_skips_devices_and_sockets(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            real = root / "session.jsonl"
            real.write_text("", encoding="utf-8")
            details = process_backend._parse_lsof(
                "\n".join(
                    [
                        "p42",
                        "fcwd",
                        f"n{root}",
                        "f3",
                        f"n{real}",
                        "f4",
                        "n/dev/null",
                        "f5",
                        "nTCP 10.0.0.9:52344->93.184.216.34:443",
                    ]
                )
            )

        self.assertEqual(details[42]["cwd"], root)
        self.assertEqual(details[42]["files"], [real])

    def test_scan_macos_connections_parses_endpoints(self) -> None:
        def fake_run(command, timeout):  # noqa: ANN001, ARG001
            return "\n".join(
                [
                    "p501",
                    "f10",
                    "n10.0.0.9:52344->93.184.216.34:443",
                    "f11",
                    "n127.0.0.1:8080->127.0.0.1:3080",
                    "f12",
                    "n*:3080",
                ]
            )

        with mock.patch.object(process_backend, "_run", side_effect=fake_run):
            process_backend.reset_cache()
            connections = process_backend.scan_macos_connections((501,))

        parsed = connections[501]
        self.assertEqual(parsed[0].remote, "93.184.216.34:443")
        self.assertEqual(parsed[0].local_port, 52344)
        self.assertFalse(parsed[0].loopback)
        self.assertTrue(parsed[1].loopback)
        self.assertTrue(parsed[2].listening)
        self.assertIsNone(parsed[2].remote)


class ProcBackendTests(unittest.TestCase):
    """验证 Linux /proc 后端仍按原语义工作。"""

    def _write_proc(self, proc_root: Path, pid: int, session: Path) -> None:
        directory = proc_root / str(pid)
        (directory / "fd").mkdir(parents=True)
        (directory / "cmdline").write_bytes(b"codex\0exec\0")
        (directory / "comm").write_text("codex\n", encoding="utf-8")
        (directory / "stat").write_text(
            f"{pid} (codex) " + " ".join(["S", "1"] + ["0"] * 17 + ["77"]),
            encoding="utf-8",
        )
        (directory / "cwd").symlink_to(session.parent)
        (directory / "fd" / "3").symlink_to(session)

    # 中文注释：模拟 macOS 的 lsof 输出，路径必须是 POSIX 写法，Windows 临时目录不适用。
    @posix_only
    def test_agents_scan_dispatches_to_macos_backend(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            transcript = root / "chat_history.jsonl"
            transcript.write_text("", encoding="utf-8")
            calls: list[tuple[str, ...]] = []

            def fake_run(command, timeout):  # noqa: ANN001, ARG001
                calls.append(tuple(command))
                if command[0] == "ps":
                    return _PS_OUTPUT
                return _lsof_output({501: [str(transcript)]}, {501: str(root)})

            with (
                mock.patch.object(process_backend, "_run", side_effect=fake_run),
                mock.patch.object(
                    process_backend,
                    "PROC_ROOT",
                    Path("/nonexistent-proc"),
                ),
                mock.patch.object(sys, "platform", "darwin"),
            ):
                process_backend.reset_cache()
                agents = scan_running_agents(products=("grok",))

        self.assertEqual([agent.pid for agent in agents], [501])
        self.assertEqual(agents[0].open_paths, (transcript,))

    @requires_symlinks
    def test_scan_processes_reads_proc_tree(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            session = root / "sessions" / "rollout-1.jsonl"
            session.parent.mkdir(parents=True)
            session.write_text("", encoding="utf-8")
            proc_root = root / "proc"
            self._write_proc(proc_root, 4242, session)

            processes = process_backend.scan_processes(proc_root)
            process_backend.reset_cache()
            agents = scan_running_agents(proc_root=proc_root, products=("codex",))

        self.assertEqual(processes[4242].ppid, 1)
        self.assertEqual(processes[4242].command, ("codex", "exec"))
        self.assertEqual(processes[4242].start_token, "77")
        self.assertEqual(processes[4242].cwd, session.parent)
        self.assertEqual([agent.pid for agent in agents], [4242])
        self.assertEqual(agents[0].open_paths, (session,))

    def test_missing_proc_root_returns_empty(self) -> None:
        missing = Path("/nonexistent-proc")
        process_backend.reset_cache()
        self.assertEqual(process_backend.scan_processes(missing), {})
        self.assertEqual(process_backend.scan_agents(missing), ())


class ProcAgentCacheTests(unittest.TestCase):
    """真实 /proc 的 agent 扫描结果在 TTL 内复用。"""

    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.proc_root = Path(temporary_directory.name) / "proc"
        self.proc_root.mkdir()
        self._write_agent(101, "claude")
        self._write_agent(202, "kimi")
        process_backend.reset_cache()
        self.addCleanup(process_backend.reset_cache)

    def _write_agent(self, pid: int, name: str) -> None:
        # 中文注释：这里只关心进程识别，不建 cwd / fd 链接，没有符号链接权限也能跑。
        directory = self.proc_root / str(pid)
        directory.mkdir()
        (directory / "cmdline").write_bytes(name.encode() + b"\0")
        (directory / "comm").write_text(f"{name}\n", encoding="utf-8")

    def _default_root(self):
        """把假目录当成默认的 /proc。"""

        return mock.patch.object(process_backend, "PROC_ROOT", self.proc_root)

    def _count_reads(self):
        return mock.patch.object(
            process_backend, "_read_command", wraps=process_backend._read_command
        )

    @staticmethod
    def _pids(**kwargs) -> list[int]:
        return sorted(agent.pid for agent in process_backend.scan_agents(**kwargs))

    def test_products_share_one_proc_walk(self) -> None:
        original = Path.iterdir
        walks: list[Path] = []

        def counting_iterdir(path: Path):
            if path == self.proc_root:
                walks.append(path)
            return original(path)

        with (
            self._default_root(),
            self._count_reads() as reads,
            mock.patch.object(Path, "iterdir", counting_iterdir),
        ):
            claude = self._pids(products=("claude",))
            kimi = self._pids(products=("kimi",))
            # 显式传入默认根目录与不传等价
            every = self._pids(proc_root=self.proc_root)

        self.assertEqual(claude, [101])
        self.assertEqual(kimi, [202])
        self.assertEqual(every, [101, 202])
        self.assertEqual(len(walks), 1)
        self.assertEqual(reads.call_count, 2)  # 两个进程各读一次

    def test_ignore_pids_applies_to_cached_result(self) -> None:
        with self._default_root(), self._count_reads() as reads:
            self.assertEqual(self._pids(), [101, 202])
            self.assertEqual(self._pids(ignore_pids=(101,)), [202])
            # 过滤不能污染缓存
            self.assertEqual(self._pids(), [101, 202])

        self.assertEqual(reads.call_count, 2)

    def test_rescans_after_ttl_and_reset(self) -> None:
        clock = mock.patch.object(process_backend.time, "monotonic", return_value=100.0)
        with self._default_root(), clock as monotonic:
            self.assertEqual(self._pids(), [101, 202])
            self._write_agent(303, "claude")
            monotonic.return_value = 101.9
            self.assertEqual(self._pids(), [101, 202])
            monotonic.return_value = 102.0
            self.assertEqual(self._pids(), [101, 202, 303])
            self._write_agent(404, "kimi")
            process_backend.reset_cache()
            self.assertEqual(self._pids(), [101, 202, 303, 404])

    def test_other_proc_roots_are_not_cached(self) -> None:
        self.assertEqual(self._pids(proc_root=self.proc_root), [101, 202])
        self._write_agent(303, "claude")
        self.assertEqual(self._pids(proc_root=self.proc_root), [101, 202, 303])


class NodePathEnvironmentTests(unittest.TestCase):
    """验证子进程 PATH 补全：仅在找不到 node 且入口是 node 脚本时才生效。"""

    @staticmethod
    def _write_node_script(directory: Path, name: str = "entry.js") -> Path:
        script = directory / name
        script.write_text("#!/usr/bin/env node\nconsole.log('hi')\n", encoding="utf-8")
        script.chmod(0o755)
        return script

    @staticmethod
    def _write_fake_node(bin_dir: Path) -> Path:
        bin_dir.mkdir(parents=True, exist_ok=True)
        node_path = bin_dir / "node"
        node_path.write_text("#!/bin/sh\n", encoding="utf-8")
        node_path.chmod(0o755)
        return node_path

    @posix_only
    def test_supplements_path_via_sibling_bin_directory(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            install_dir = root / "install"
            bin_dir = install_dir / "bin"
            self._write_fake_node(bin_dir)
            script = self._write_node_script(install_dir)

            environment = process_backend.environment_with_node_path(
                str(script), {"PATH": "/usr/bin"}
            )

        self.assertIsNotNone(environment)
        assert environment is not None
        self.assertTrue(environment["PATH"].startswith(str(bin_dir)))
        self.assertIn("/usr/bin", environment["PATH"])

    @posix_only
    def test_checks_entry_files_own_directory_for_node(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            install_dir = root / "install"
            install_dir.mkdir()
            self._write_fake_node(install_dir)
            script = self._write_node_script(install_dir)

            environment = process_backend.environment_with_node_path(
                str(script), {"PATH": "/usr/bin"}
            )

        self.assertIsNotNone(environment)
        assert environment is not None
        self.assertTrue(environment["PATH"].startswith(str(install_dir)))

    @requires_symlinks
    @posix_only
    def test_resolves_symlink_entry_before_searching(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            install_dir = root / "install"
            bin_dir = install_dir / "bin"
            self._write_fake_node(bin_dir)
            real_script = self._write_node_script(install_dir)
            link_dir = root / "shim"
            link_dir.mkdir()
            link = link_dir / "codex"
            link.symlink_to(real_script)

            environment = process_backend.environment_with_node_path(
                str(link), {"PATH": "/usr/bin"}
            )

        self.assertIsNotNone(environment)
        assert environment is not None
        self.assertTrue(environment["PATH"].startswith(str(bin_dir)))

    @posix_only
    def test_leaves_env_untouched_when_node_already_on_path(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            bin_dir = root / "bin"
            self._write_fake_node(bin_dir)
            script = self._write_node_script(root)

            environment = process_backend.environment_with_node_path(
                str(script), {"PATH": str(bin_dir)}
            )

        self.assertEqual(environment, {"PATH": str(bin_dir)})

    @posix_only
    def test_leaves_native_binary_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            script = root / "codex"
            script.write_bytes(b"\x7fELF" + b"\0" * 12)
            script.chmod(0o755)

            environment = process_backend.environment_with_node_path(
                str(script), {"PATH": "/usr/bin"}
            )

        self.assertEqual(environment, {"PATH": "/usr/bin"})

    def test_windows_returns_env_unchanged(self) -> None:
        with mock.patch.object(sys, "platform", "win32"):
            environment = process_backend.environment_with_node_path(
                "codex", {"PATH": "C:\\x"}
            )
        self.assertEqual(environment, {"PATH": "C:\\x"})

    @posix_only
    def test_none_base_env_without_supplement_stays_none(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            script = root / "codex"
            script.write_bytes(b"\x7fELF")
            script.chmod(0o755)
            with mock.patch.dict(os.environ, {"PATH": "/usr/bin"}, clear=False):
                environment = process_backend.environment_with_node_path(str(script), None)
        self.assertIsNone(environment)


if __name__ == "__main__":
    unittest.main()
