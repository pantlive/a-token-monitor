"""迁移包（全部项目一键打包/解压）测试。"""

from __future__ import annotations

import hashlib
import json
import os
import tarfile
import tempfile
import time
import unittest
from io import BytesIO
from pathlib import Path
from unittest import mock

from _platform_support import requires_chmod, requires_symlinks
from a_token_monitor import session_bundle
from a_token_monitor.dsh import read_dsh_projcache
from a_token_monitor.housekeeping import (
    AuditTarget,
    DiskThresholds,
    HousekeepingError,
    HousekeepingMonitor,
    default_sessions_root,
)


_SECRET = "SECRET_CONVERSATION_BODY_SHOULD_NOT_BE_IN_INDEX"
_MINIMAL_CODEX_PATH = (
    "sessions/2026/06/01/"
    "rollout-2026-06-01T01-00-00-minimal-session.jsonl"
)
_MINIMAL_MEMBER = f"t1/{_MINIMAL_CODEX_PATH}"


def _set_age(path: Path, days_old: float) -> None:
    stamp = time.time() - days_old * 86_400
    os.utime(path, (stamp, stamp))


def _codex_session(
    home: Path,
    session_id: str,
    cwd: str,
    days_old: float,
    *,
    body: str = _SECRET,
) -> Path:
    path = (
        home
        / "sessions"
        / "2026"
        / "06"
        / "01"
        / f"rollout-2026-06-01T01-00-00-{session_id}.jsonl"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    header = json.dumps(
        {"type": "session_meta", "payload": {"id": session_id, "cwd": cwd}}
    )
    path.write_text(header + "\n" + body + "\n", encoding="utf-8")
    _set_age(path, days_old)
    return path


def _claude_session(
    home: Path,
    slug: str,
    session_id: str,
    cwd: str,
    days_old: float,
    *,
    body: str = _SECRET,
) -> Path:
    path = home / "projects" / slug / f"{session_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    header = json.dumps({"type": "user", "cwd": cwd})
    path.write_text(header + "\n" + body + "\n", encoding="utf-8")
    _set_age(path, days_old)
    return path


def _dsh_session(
    home: Path,
    session_id: str,
    cwd: str,
    days_old: float,
    *,
    body: str = _SECRET,
) -> tuple[Path, Path]:
    path = home / "sessions" / "--aHR0cHM--" / session_id / "messages.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body + "\n", encoding="utf-8")
    cache = (
        home
        / "storages"
        / "session_projcache"
        / "sessions"
        / f"{session_id}.json"
    )
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(
        json.dumps(
            {
                "record": {
                    "identity": {"cwd": cwd},
                    "rows": {
                        "tokenUsage": {
                            "val": {
                                "totals": {
                                    "uncachedInputTokens": 12,
                                    "outputTokens": 3,
                                }
                            }
                        }
                    },
                }
            }
        ),
        encoding="utf-8",
    )
    _set_age(path, days_old)
    _set_age(cache, days_old)
    return path, cache


def _target(
    product: str,
    home: Path,
    label: str | None = None,
) -> AuditTarget:
    return AuditTarget(
        label=label or f"{product} ({home.name})",
        product=product,
        path=home,
        sessions_root=default_sessions_root(product, home),
    )


def _monitor(
    root: Path,
    targets: tuple[AuditTarget, ...],
    *,
    active: set[str] | None = None,
) -> HousekeepingMonitor:
    return HousekeepingMonitor(
        targets=targets,
        thresholds=DiskThresholds.from_gb(
            single_warn_gb=1.0,
            total_warn_gb=2.0,
        ),
        archive_dir=root / "state" / "archives",
        active_paths=(lambda: set(active or set())),
    )


def _read_bundle(bundle: Path) -> tuple[dict, str, dict[str, bytes]]:
    with tarfile.open(bundle, "r:gz") as handle:
        manifest = json.loads(
            handle.extractfile("manifest.json").read().decode("utf-8")
        )
        index = handle.extractfile("index.md").read().decode("utf-8")
        data = {
            member.name: handle.extractfile(member).read()
            for member in handle.getmembers()
            if member.isfile()
            and member.name not in {"manifest.json", "index.md"}
        }
    return manifest, index, data


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_bundle(
    path: Path,
    manifest: dict,
    data: dict[str, bytes],
    *,
    extra_members: list[tuple[tarfile.TarInfo, bytes]] | None = None,
    index: str = "# index\n",
    repeat: str | None = None,
) -> None:
    with tarfile.open(path, "w:gz", format=tarfile.PAX_FORMAT) as handle:
        for name, content in (
            ("manifest.json", json.dumps(manifest).encode("utf-8")),
            ("index.md", index.encode("utf-8")),
        ):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            handle.addfile(info, BytesIO(content))
        for name, content in data.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            handle.addfile(info, BytesIO(content))
            if repeat == name:
                again = tarfile.TarInfo(name)
                again.size = len(content)
                handle.addfile(again, BytesIO(content))
        for info, content in extra_members or []:
            handle.addfile(info, BytesIO(content))


def _minimal_manifest(
    data: dict[str, bytes],
    *,
    product: str = "codex",
    label: str = "Codex (alpha)",
) -> dict:
    entries = []
    for member, content in sorted(data.items()):
        target_id, relative = member.split("/", 1)
        entries.append(
            {
                "target": target_id,
                "product": product,
                "label": label,
                "path": relative,
                "member": member,
                "kind": "session",
                "size": len(content),
                "mtime": 1_700_000_000.0,
                "sha256": _digest(content),
                "session_id": "minimal-session",
                "project": "/home/agent/project",
            }
        )
    return {
        "format": session_bundle.BUNDLE_FORMAT,
        "format_version": session_bundle.BUNDLE_FORMAT_VERSION,
        "created_at": 1_700_000_000.0,
        "targets": [
            {
                "id": target_id,
                "product": product,
                "label": label,
                "home": "/home/agent/.codex",
            }
            for target_id in sorted({entry["target"] for entry in entries})
        ],
        "files": entries,
        "totals": {
            "files": len(entries),
            "sessions": 1,
            "bytes": sum(len(content) for content in data.values()),
        },
    }


class SessionBundleExportTests(unittest.TestCase):
    """一键打包：多项目、多 Agent、保留原文件、附带索引和 DSH 缓存。"""

    def test_export_all_projects_keeps_originals_and_writes_manifest_and_index(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            codex_home = root / "machine-a" / ".codex"
            dsh_home = root / "machine-a" / ".dsh"
            claude_home = root / "machine-a" / ".claude"
            codex_alpha = _codex_session(
                codex_home, "alpha-1", "/home/agent/project-alpha", 100
            )
            codex_beta = _codex_session(
                codex_home, "beta-1", "/home/agent/project-beta", 200
            )
            codex_active = _codex_session(
                codex_home, "active-1", "/home/agent/project-alpha", 50
            )
            codex_fresh = _codex_session(
                codex_home, "fresh-1", "/home/agent/project-beta", 0
            )
            dsh_file, dsh_cache = _dsh_session(
                dsh_home, "dsh-1", "/home/agent/project-gamma", 150
            )
            claude_file = _claude_session(
                claude_home,
                "project-delta",
                "claude-1",
                "/home/agent/project-delta",
                120,
            )
            origins = {
                path: (path.read_bytes(), path.stat().st_mtime_ns)
                for path in (
                    codex_alpha,
                    codex_beta,
                    codex_active,
                    codex_fresh,
                    dsh_file,
                    dsh_cache,
                    claude_file,
                )
            }
            monitor = _monitor(
                root,
                (
                    _target("codex", codex_home, "Codex (alpha)"),
                    _target("dsh", dsh_home, "DeepSeek Harness (dsh)"),
                    _target("claude", claude_home, "Claude Code"),
                ),
                active={str(codex_active)},
            )
            events: list[dict[str, object]] = []
            result = monitor.export_bundle(
                confirm=True,
                progress=events.append,
            )

            bundle = Path(result["bundle"])
            self.assertTrue(bundle.is_file())
            self.assertEqual(bundle.parent, root / "state" / "archives")
            self.assertTrue(bundle.name.startswith("bundle-"))
            self.assertTrue(bundle.name.endswith(".tar.gz"))
            self.assertEqual(result["action"], "export")
            self.assertEqual(result["skipped_active"], 1)
            self.assertEqual(result["skipped_recent"], 1)
            self.assertEqual(result["sessions"], 4)
            self.assertGreaterEqual(result["count"], 5)
            self.assertEqual(result["skipped_changed"], 0)
            # 中文注释：打包不删除、不修改任何原文件。
            for path, (content, mtime_ns) in origins.items():
                self.assertEqual(path.read_bytes(), content)
                self.assertEqual(path.stat().st_mtime_ns, mtime_ns)
            self.assertEqual({event["phase"] for event in events} >= {"hash", "compress", "verify"}, True)

            manifest, index, data = _read_bundle(bundle)
            self.assertEqual(manifest["format"], session_bundle.BUNDLE_FORMAT)
            self.assertEqual(manifest["format_version"], 1)
            self.assertEqual(
                {target["product"] for target in manifest["targets"]},
                {"codex", "dsh", "claude"},
            )
            for target in manifest["targets"]:
                self.assertTrue(Path(target["home"]).is_absolute())
                self.assertIn(target["label"], {t["label"] for t in manifest["targets"]})
            members = set(data)
            self.assertIn("t1/sessions/2026/06/01/rollout-2026-06-01T01-00-00-alpha-1.jsonl", members)
            self.assertIn("t2/sessions/--aHR0cHM--/dsh-1/messages.jsonl", members)
            self.assertIn("t2/storages/session_projcache/sessions/dsh-1.json", members)
            self.assertTrue(
                any(member.endswith("claude-1.jsonl") for member in members)
            )
            for member in members:
                self.assertFalse(member.startswith("/"))
                self.assertNotIn("..", member.split("/"))
                self.assertNotIn("fresh-1", member)
                self.assertNotIn("active-1", member)
            for entry in manifest["files"]:
                self.assertFalse(Path(entry["path"]).is_absolute())
                self.assertEqual(entry["target"], entry["member"].split("/", 1)[0])
                self.assertEqual(entry["size"], len(data[entry["member"]]))
                self.assertEqual(entry["sha256"], _digest(data[entry["member"]]))
                self.assertIn(entry["session_id"], entry["member"] + "|" + entry["session_id"])
                self.assertTrue(entry["project"].startswith("/home/agent/"))
            # 中文注释：DSH 附带文件标记为 dsh-projcache，其余是会话文件。
            kinds = {entry["kind"] for entry in manifest["files"]}
            self.assertEqual(kinds, {"session", "dsh-projcache"})
            self.assertIn("/home/agent/project-alpha", index)
            self.assertIn("/home/agent/project-beta", index)
            self.assertIn("/home/agent/project-gamma", index)
            self.assertIn("alpha-1", index)
            self.assertIn("dsh-1", index)
            self.assertNotIn(_SECRET, index)
            self.assertNotIn("SECRET_CONVERSATION_BODY", index)
            self.assertIn("manifest.json", manifest["files"][0]["member"] + "|manifest.json")
            # 中文注释：旧接口不把迁移包当成归档，旧 restore 会提示改用解压。
            self.assertEqual(monitor.restores(), ())
            with self.assertRaisesRegex(HousekeepingError, "迁移包"):
                monitor.restore(bundle)

    @requires_chmod
    def test_bundle_file_permissions_are_private(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            _codex_session(home, "perm-1", "/home/agent/project", 100)
            monitor = _monitor(root, (_target("codex", home, "Codex (alpha)"),))
            result = monitor.export_bundle(confirm=True)
            self.assertEqual(Path(result["bundle"]).stat().st_mode & 0o777, 0o600)

    def test_export_requires_confirm_and_archive_dir(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            _codex_session(home, "confirm-1", "/home/agent/project", 100)
            monitor = _monitor(root, (_target("codex", home, "Codex (alpha)"),))
            with self.assertRaises(HousekeepingError):
                monitor.export_bundle()
            self.assertFalse((root / "state" / "archives").exists())
            no_archive = HousekeepingMonitor(
                targets=(_target("codex", home, "Codex (alpha)"),),
                archive_dir=None,
            )
            with self.assertRaises(HousekeepingError):
                no_archive.export_bundle(confirm=True)

    def test_bundles_lists_only_bundles_with_manifest_summary(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            _codex_session(home, "list-1", "/home/agent/project", 100)
            monitor = _monitor(root, (_target("codex", home, "Codex (alpha)"),))
            result = monitor.export_bundle(confirm=True)
            bundles = monitor.bundles()
            self.assertEqual(len(bundles), 1)
            item = bundles[0]
            self.assertEqual(item["bundle"], result["bundle"])
            self.assertEqual(item["name"], Path(result["bundle"]).name)
            self.assertEqual(item["count"], result["count"])
            self.assertEqual(item["sessions"], result["sessions"])
            self.assertEqual(item["original_bytes"], result["bytes"])
            self.assertIsNotNone(item["created_at"])
            self.assertGreater(item["bytes"], 0)
            # 中文注释：已有旧归档仍只由 restores() 列出，不混进迁移包列表。
            old_archive = root / "state" / "archives" / "sessions-20260101-000000.tar.gz"
            old_archive.write_bytes(b"x")
            self.assertEqual(len(monitor.bundles()), 1)
            self.assertEqual(len(monitor.restores()), 1)

    def test_export_skips_changed_session_whole_group_and_cleans_temp(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            stable = _codex_session(
                home, "stable-1", "/home/agent/stable", 100
            )
            changing = _codex_session(
                home, "changing-1", "/home/agent/changing", 100
            )
            monitor = _monitor(root, (_target("codex", home, "Codex (alpha)"),))
            original_hash_unit = session_bundle._hash_unit

            def change_after_hash(unit):
                outcome = original_hash_unit(unit)
                if any("changing-1" in str(item.path) for item in unit.files):
                    changing.write_text("changed-during-pack\n", encoding="utf-8")
                return outcome

            with mock.patch.object(
                session_bundle,
                "_hash_unit",
                side_effect=change_after_hash,
            ):
                result = monitor.export_bundle(confirm=True)

            self.assertIsNotNone(result["bundle"])
            self.assertEqual(result["skipped_changed"], 1)
            self.assertEqual(result["skipped_changed_sessions"], 1)
            manifest, _, data = _read_bundle(Path(result["bundle"]))
            self.assertEqual(manifest["totals"]["sessions"], 1)
            self.assertEqual(len(data), 1)
            self.assertTrue(any("stable-1" in member for member in data))
            self.assertFalse(any("changing-1" in member for member in data))
            self.assertEqual(result["sessions"], 1)
            leftover = [
                path.name
                for path in (root / "state" / "archives").iterdir()
                if path.name.endswith(".tmp") or path.name.startswith(".bundle-")
            ]
            self.assertEqual(leftover, [])
            self.assertTrue(stable.exists())
            self.assertTrue(changing.exists())

    def test_export_rebuilds_when_member_changes_during_write(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            changing = _codex_session(
                home, "changing-write-1", "/home/agent/changing", 100
            )
            stable = _codex_session(
                home, "stable-write-1", "/home/agent/stable", 100
            )
            monitor = _monitor(root, (_target("codex", home, "Codex (alpha)"),))
            real_read = session_bundle._HashingReader.read
            changed_once = {"done": False}

            def tamper_read(self, size=-1):
                chunk = real_read(self, size)
                if (
                    not changed_once["done"]
                    and chunk
                    and getattr(self._handle, "name", "") == str(changing)
                ):
                    changed_once["done"] = True
                    with changing.open("ab") as extra:
                        extra.write(b"more-data")
                return chunk

            with mock.patch.object(
                session_bundle._HashingReader,
                "read",
                tamper_read,
            ):
                result = monitor.export_bundle(confirm=True)
            self.assertTrue(changed_once["done"])
            self.assertEqual(result["skipped_changed"], 1)
            self.assertEqual(result["sessions"], 1)
            manifest, _, data = _read_bundle(Path(result["bundle"]))
            self.assertEqual(manifest["skipped_changed"], 1)
            self.assertEqual(len(data), 1)
            self.assertTrue(any("stable-write-1" in member for member in data))
            self.assertFalse(any("changing-write-1" in member for member in data))
            self.assertTrue(stable.exists())
            self.assertTrue(changing.exists())
            leftover = [
                path.name
                for path in (root / "state" / "archives").iterdir()
                if path.name.endswith(".tmp") or path.name.startswith(".bundle-")
            ]
            self.assertEqual(leftover, [])

    def test_export_skips_growth_and_shrink_during_hash_and_keeps_other_sessions(self) -> None:
        """计算摘要期间文件变长或变短按会话变化跳过，其他会话仍正常打包。"""

        for mode in ("grow", "shrink"):
            with self.subTest(mode=mode):
                with tempfile.TemporaryDirectory() as temporary_directory:
                    root = Path(temporary_directory)
                    home = root / ".codex"
                    changing = _codex_session(
                        home,
                        "changing-hash-1",
                        "/home/agent/changing",
                        100,
                    )
                    stable = _codex_session(
                        home,
                        "stable-hash-1",
                        "/home/agent/stable",
                        100,
                    )
                    monitor = _monitor(
                        root,
                        (_target("codex", home, "Codex (alpha)"),),
                    )
                    real_open = Path.open
                    state = {
                        "target": changing,
                        "wrapped": False,
                        "changed": False,
                    }

                    class MutatingFile:
                        def __init__(self, handle, path):
                            self._handle = handle
                            self._path = path
                            self._done = False

                        def __enter__(self):
                            return self

                        def __exit__(self, *exc_info):
                            self._handle.close()
                            return False

                        def read(self, size=-1):
                            if self._done:
                                return b""
                            chunk = self._handle.read(size)
                            if not chunk:
                                return chunk
                            self._done = True
                            state["changed"] = True
                            if mode == "grow":
                                with real_open(self._path, "ab") as extra:
                                    extra.write(b"-appended-during-read")
                                return chunk + b"-appended-during-read"
                            with real_open(self._path, "r+b") as extra:
                                extra.truncate(max(1, len(chunk) // 2))
                            return chunk[: max(1, len(chunk) // 2)]

                    def patched_open(self, file_mode="r", *args, **kwargs):
                        handle = real_open(self, file_mode, *args, **kwargs)
                        if (
                            not state["wrapped"]
                            and "rb" in file_mode
                            and Path(self) == state["target"]
                        ):
                            state["wrapped"] = True
                            return MutatingFile(handle, Path(self))
                        return handle

                    with mock.patch.object(Path, "open", patched_open):
                        result = monitor.export_bundle(confirm=True)
                    self.assertTrue(state["changed"])
                    self.assertIsNotNone(result["bundle"])
                    self.assertEqual(result["skipped_changed"], 1)
                    self.assertEqual(result["skipped_changed_sessions"], 1)
                    self.assertEqual(result["sessions"], 1)
                    manifest, _, data = _read_bundle(Path(result["bundle"]))
                    self.assertEqual(len(data), 1)
                    self.assertTrue(any("stable-hash-1" in member for member in data))
                    self.assertFalse(any("changing-hash-1" in member for member in data))
                    self.assertTrue(stable.exists())
                    self.assertTrue(changing.exists())

    def test_export_skips_shrink_during_write_and_keeps_other_sessions(self) -> None:
        """压缩写入期间文件变短按会话变化跳过并重建，其他会话仍正常打包。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            changing = _codex_session(
                home,
                "changing-write-shrink-1",
                "/home/agent/changing",
                100,
            )
            stable = _codex_session(
                home,
                "stable-write-shrink-1",
                "/home/agent/stable",
                100,
            )
            monitor = _monitor(root, (_target("codex", home, "Codex (alpha)"),))
            state = {"done": False}

            def tamper_read(self, size=-1):
                chunk = self._handle.read(size)
                if (
                    chunk
                    and not state["done"]
                    and getattr(self._handle, "name", None) == str(changing)
                ):
                    state["done"] = True
                    os.truncate(changing, max(1, len(chunk) // 2))
                    chunk = chunk[: max(1, len(chunk) // 2)]
                if chunk:
                    self.digest.update(chunk)
                    self.count += len(chunk)
                return chunk

            with mock.patch.object(
                session_bundle._HashingReader,
                "read",
                tamper_read,
            ):
                result = monitor.export_bundle(confirm=True)
            self.assertTrue(state["done"])
            self.assertIsNotNone(result["bundle"])
            self.assertEqual(result["skipped_changed"], 1)
            self.assertEqual(result["sessions"], 1)
            manifest, _, data = _read_bundle(Path(result["bundle"]))
            self.assertEqual(len(data), 1)
            self.assertTrue(any("stable-write-shrink-1" in member for member in data))
            self.assertFalse(any("changing-write-shrink-1" in member for member in data))
            self.assertTrue(stable.exists())
            self.assertTrue(changing.exists())

    def test_export_truncated_read_fails_whole_pack_and_cleans_temp(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            session = _codex_session(
                home, "trunc-1", "/home/agent/project", 100
            )
            monitor = _monitor(root, (_target("codex", home, "Codex (alpha)"),))
            real_open = Path.open
            real_content = session.read_bytes()

            def truncated_open(self, mode="r", *args, **kwargs):
                if Path(self) == session and "rb" in mode:
                    return BytesIO(real_content[:-10])
                return real_open(self, mode, *args, **kwargs)

            with mock.patch.object(Path, "open", truncated_open):
                with self.assertRaisesRegex(HousekeepingError, "截断"):
                    monitor.export_bundle(confirm=True)
            archives = root / "state" / "archives"
            leftovers = list(archives.iterdir()) if archives.is_dir() else []
            self.assertEqual(leftovers, [])
            self.assertTrue(session.exists())

    def test_export_failure_cleans_temporary_file(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            session = _codex_session(
                home, "fail-1", "/home/agent/project", 100
            )
            monitor = _monitor(root, (_target("codex", home, "Codex (alpha)"),))
            with mock.patch.object(
                session_bundle,
                "_build_manifest",
                side_effect=RuntimeError("boom"),
            ):
                with self.assertRaises(HousekeepingError):
                    monitor.export_bundle(confirm=True)
            archives = root / "state" / "archives"
            leftovers = list(archives.iterdir()) if archives.is_dir() else []
            self.assertEqual(leftovers, [])
            self.assertTrue(session.exists())


class SessionBundleImportTests(unittest.TestCase):
    """解压到新电脑：门牌映射、保留 mtime、不覆盖、不改写 cwd。"""

    def _export_fixture(self, root: Path) -> tuple[Path, dict[Path, Path]]:
        codex_home = root / "old" / ".codex"
        dsh_home = root / "old" / ".dsh"
        dsh_file, dsh_cache = _dsh_session(
            dsh_home, "dsh-1", "/home/agent/project-dsh", 150
        )
        codex_alpha = _codex_session(
            codex_home, "alpha-1", "/home/agent/project-alpha", 100
        )
        codex_beta = _codex_session(
            codex_home, "beta-1", "/home/agent/project-beta", 200
        )
        monitor = _monitor(
            root,
            (
                _target("codex", codex_home, "Codex (alpha)"),
                _target("dsh", dsh_home, "DeepSeek Harness (dsh)"),
            ),
        )
        result = monitor.export_bundle(confirm=True)
        sources = {
            codex_alpha: Path("sessions") / "2026" / "06" / "01" / codex_alpha.name,
            codex_beta: Path("sessions") / "2026" / "06" / "01" / codex_beta.name,
            dsh_file: Path("sessions") / "--aHR0cHM--" / "dsh-1" / "messages.jsonl",
            dsh_cache: Path("storages") / "session_projcache" / "sessions" / "dsh-1.json",
        }
        return Path(result["bundle"]), sources

    def test_import_into_new_home_restores_content_and_mtime_and_skips_existing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            bundle, sources = self._export_fixture(root)
            new_codex = root / "new-machine" / ".codex"
            new_dsh = root / "new-machine" / ".dsh"
            monitor = _monitor(
                root / "new-monitor",
                (
                    _target("codex", new_codex, "Codex (alpha)"),
                    _target("dsh", new_dsh, "DeepSeek Harness (dsh)"),
                ),
            )
            preview = monitor.preview_import_bundle(bundle)
            self.assertEqual(preview["action"], "import_preview")
            self.assertEqual(preview["importable"], len(sources))
            self.assertEqual(preview["skipped_unmapped"], 0)
            self.assertFalse(new_codex.exists())
            self.assertFalse(new_dsh.exists())

            result = monitor.import_bundle(bundle, confirm=True)
            self.assertEqual(result["action"], "import")
            self.assertEqual(result["imported"], len(sources))
            self.assertEqual(result["skipped_existing"], 0)
            self.assertEqual(result["skipped_active"], 0)
            self.assertEqual(result["skipped_unmapped"], 0)
            self.assertEqual(result["failed"], [])
            self.assertEqual(result["skipped"], [])
            self.assertEqual(result["sessions"], 3)
            for source, relative in sources.items():
                destination = (
                    new_dsh / relative
                    if ".dsh" in source.parts
                    else new_codex / relative
                )
                self.assertTrue(destination.is_file(), destination)
                self.assertEqual(destination.read_bytes(), source.read_bytes())
                self.assertAlmostEqual(
                    destination.stat().st_mtime,
                    source.stat().st_mtime,
                    places=6,
                )
            restored_cwd = json.loads(
                (new_codex / sources[
                    next(s for s in sources if "alpha-1" in s.name)
                ]).read_text(encoding="utf-8").splitlines()[0]
            )["payload"]["cwd"]
            self.assertEqual(restored_cwd, "/home/agent/project-alpha")
            snapshot = read_dsh_projcache(new_dsh, "dsh-1")
            self.assertIsNotNone(snapshot)
            self.assertEqual(snapshot.project, "/home/agent/project-dsh")

            # 中文注释：重复解压不覆盖已有文件，用户后来写入的内容保留。
            modified = new_codex / sources[
                next(s for s in sources if "alpha-1" in s.name)
            ]
            modified.write_text("user-edited\n", encoding="utf-8")
            repeated = monitor.import_bundle(bundle, confirm=True)
            self.assertEqual(repeated["imported"], 0)
            self.assertEqual(repeated["skipped_existing"], len(sources))
            self.assertEqual(modified.read_text(encoding="utf-8"), "user-edited\n")
            preview_again = monitor.preview_import_bundle(bundle)
            self.assertEqual(preview_again["skipped_existing"], len(sources))
            self.assertEqual(preview_again["importable"], 0)

    def test_import_skips_active_destination_then_recovers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            bundle, sources = self._export_fixture(root)
            new_codex = root / "new" / ".codex"
            new_dsh = root / "new" / ".dsh"
            active_path = new_codex / next(
                relative for source, relative in sources.items() if ".codex" in source.parts
            )
            active = {str(active_path)}
            monitor = _monitor(
                root / "state-new",
                (
                    _target("codex", new_codex, "Codex (alpha)"),
                    _target("dsh", new_dsh, "DeepSeek Harness (dsh)"),
                ),
                active=active,
            )
            preview = monitor.preview_import_bundle(bundle)
            self.assertEqual(preview["skipped_active"], 1)
            result = monitor.import_bundle(bundle, confirm=True)
            self.assertEqual(result["skipped_active"], 1)
            self.assertFalse(active_path.exists())
            self.assertEqual(result["imported"], len(sources) - 1)
            active.clear()
            retry = monitor.import_bundle(bundle, confirm=True)
            self.assertEqual(retry["imported"], 1)
            self.assertTrue(active_path.is_file())

    def test_multi_account_targets_map_by_label_and_unmapped_is_aggregated(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            alpha_home = root / "old" / "alpha"
            beta_home = root / "old" / "beta"
            dsh_home = root / "old" / ".dsh"
            _codex_session(alpha_home, "a-1", "/home/agent/alpha", 100)
            _codex_session(beta_home, "b-1", "/home/agent/beta", 100)
            _dsh_session(dsh_home, "d-1", "/home/agent/dsh", 100)
            source = _monitor(
                root,
                (
                    _target("codex", alpha_home, "Codex (alpha)"),
                    _target("codex", beta_home, "Codex (beta)"),
                    _target("dsh", dsh_home, "DeepSeek Harness (dsh)"),
                ),
            )
            bundle = Path(source.export_bundle(confirm=True)["bundle"])

            # 中文注释：同产品多目标时按 label 一一对应；目标目录还没创建也能写入。
            new_alpha = root / "new" / "alpha-codex"
            new_beta = root / "new" / "beta-codex"
            mapped = _monitor(
                root / "mapped",
                (
                    _target("codex", new_beta, "Codex (beta)"),
                    _target("codex", new_alpha, "Codex (alpha)"),
                ),
            )
            result = mapped.import_bundle(bundle, confirm=True)
            self.assertEqual(result["imported"], 2)
            self.assertEqual(result["skipped_unmapped"], 2)
            self.assertEqual(len(result["unmapped"]), 1)
            self.assertEqual(result["unmapped"][0]["product"], "dsh")
            self.assertEqual(result["unmapped"][0]["files"], 2)
            self.assertEqual(result["unmapped"][0]["sessions"], 1)
            self.assertTrue(
                (new_alpha / "sessions/2026/06/01/rollout-2026-06-01T01-00-00-a-1.jsonl").is_file()
            )
            self.assertTrue(
                (new_beta / "sessions/2026/06/01/rollout-2026-06-01T01-00-00-b-1.jsonl").is_file()
            )

            # 中文注释：两个同产品目标都无法按 label 区分时全部报未映射，不猜测写入。
            ambiguous_a = root / "ambiguous-a"
            ambiguous_b = root / "ambiguous-b"
            ambiguous = _monitor(
                root / "ambiguous-state",
                (
                    _target("codex", ambiguous_a, "Codex (one)"),
                    _target("codex", ambiguous_b, "Codex (two)"),
                ),
            )
            preview = ambiguous.preview_import_bundle(bundle)
            self.assertEqual(preview["skipped_unmapped"], 4)
            unmapped = {item["product"]: item for item in preview["unmapped"]}
            self.assertEqual(unmapped["codex"]["files"], 2)
            self.assertEqual(unmapped["codex"]["sessions"], 2)
            self.assertIn("无法按 label 区分", unmapped["codex"]["reason"])
            self.assertEqual(unmapped["dsh"]["files"], 2)
            self.assertEqual(unmapped["dsh"]["sessions"], 1)
            result = ambiguous.import_bundle(bundle, confirm=True)
            self.assertEqual(result["imported"], 0)
            self.assertEqual(result["skipped_unmapped"], 4)
            self.assertFalse(ambiguous_a.exists())
            self.assertFalse(ambiguous_b.exists())

    def test_import_requires_confirm_and_rejects_bad_bundles_before_writing(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            bundle_path = root / "bundle-good.tar.gz"
            content = b"session-body\n"
            data = {_MINIMAL_MEMBER: content}
            manifest = _minimal_manifest(data)
            _write_bundle(bundle_path, manifest, data)
            local_home = root / "new-home"
            monitor = _monitor(
                root / "state",
                (_target("codex", local_home, "Codex (alpha)"),),
            )
            with self.assertRaises(HousekeepingError):
                monitor.import_bundle(bundle_path)
            valid = monitor.import_bundle(bundle_path, confirm=True)
            self.assertEqual(valid["imported"], 1)
            self.assertFalse(
                (root / "state" / "archives" / "bundle-x.tar.gz").exists()
            )

            # 摘要错误
            wrong = _minimal_manifest(data)
            wrong["files"][0]["sha256"] = "0" * 64
            bad_sha = root / "bundle-bad-sha.tar.gz"
            _write_bundle(bad_sha, wrong, data)
            # 格式版本不支持
            bad_version = _minimal_manifest(data)
            bad_version["format_version"] = 99
            bad_version_path = root / "bundle-bad-version.tar.gz"
            _write_bundle(bad_version_path, bad_version, data)
            # 未声明数据成员
            undeclared = root / "bundle-undeclared.tar.gz"
            _write_bundle(
                undeclared,
                manifest,
                {**data, "t1/sessions/2026/06/01/extra.jsonl": b"extra"},
            )
            # 重复成员
            duplicate = root / "bundle-duplicate.tar.gz"
            _write_bundle(
                duplicate,
                manifest,
                data,
                repeat=_MINIMAL_MEMBER,
            )
            # 路径穿越（manifest 与成员）
            traversal_manifest = _minimal_manifest(data)
            traversal_manifest["files"][0]["path"] = "../evil.jsonl"
            traversal_manifest["files"][0]["member"] = "t1/../evil.jsonl"
            traversal = root / "bundle-traversal.tar.gz"
            _write_bundle(
                traversal,
                traversal_manifest,
                data,
                extra_members=[
                    (
                        _tarinfo("t1/../evil.jsonl", len(content)),
                        content,
                    )
                ],
            )
            # 绝对路径成员
            absolute_manifest = _minimal_manifest(data)
            absolute_manifest["files"] = []
            absolute = root / "bundle-absolute.tar.gz"
            _write_bundle(absolute, absolute_manifest, {}, extra_members=[])
            with tarfile.open(absolute, "w:gz") as handle:
                for name, raw in (
                    ("manifest.json", json.dumps(absolute_manifest).encode("utf-8")),
                    ("index.md", b"# index\n"),
                    ("/tmp/evil.jsonl", b"evil"),
                ):
                    info = tarfile.TarInfo(name)
                    info.size = len(raw)
                    handle.addfile(info, BytesIO(raw))
            # 链接成员
            link_path = root / "bundle-link.tar.gz"
            with tarfile.open(link_path, "w:gz") as handle:
                manifest_raw = json.dumps(manifest).encode("utf-8")
                info = tarfile.TarInfo("manifest.json")
                info.size = len(manifest_raw)
                handle.addfile(info, BytesIO(manifest_raw))
                index_info = tarfile.TarInfo("index.md")
                index_info.size = len(b"# index\n")
                handle.addfile(index_info, BytesIO(b"# index\n"))
                link = tarfile.TarInfo(_MINIMAL_MEMBER)
                link.type = tarfile.SYMTYPE
                link.linkname = "/etc/passwd"
                handle.addfile(link)
            # 缺少 manifest
            missing_manifest = root / "bundle-no-manifest.tar.gz"
            with tarfile.open(missing_manifest, "w:gz") as handle:
                info = tarfile.TarInfo(_MINIMAL_MEMBER)
                info.size = len(content)
                handle.addfile(info, BytesIO(content))

            before = sorted(path.relative_to(root) for path in root.rglob("*") if path.is_file())
            for bad in (
                bad_sha,
                bad_version_path,
                undeclared,
                duplicate,
                traversal,
                absolute,
                link_path,
                missing_manifest,
            ):
                with self.subTest(bundle=bad.name):
                    with self.assertRaises(HousekeepingError):
                        monitor.import_bundle(bad, confirm=True)
                    with self.assertRaises(HousekeepingError):
                        monitor.preview_import_bundle(bad)
            after = sorted(path.relative_to(root) for path in root.rglob("*") if path.is_file())
            self.assertEqual(after, before)
            self.assertEqual(
                list((root / "new-home").rglob("*.jsonl")),
                [root / "new-home" / _MINIMAL_CODEX_PATH],
            )
            self.assertFalse((root / "evil.jsonl").exists())
            self.assertFalse((root.parent / "evil.jsonl").exists())

    def test_import_rejects_non_session_paths_and_kind_mismatch(self) -> None:
        """配置文件、非会话路径以及 kind/路径不匹配的包都不能写入任何文件。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            local_home = root / "local" / ".codex"
            monitor = _monitor(
                root / "state",
                (
                    _target("codex", local_home, "Codex (alpha)"),
                    _target("claude", root / "local" / ".claude", "Claude Code"),
                    _target("dsh", root / "local" / ".dsh", "DeepSeek Harness (dsh)"),
                    _target("aider", root / "local" / "project", "Aider"),
                    _target("gemini", root / "local" / ".gemini", "Gemini CLI"),
                    _target("qwen", root / "local" / ".qwen", "Qwen Code"),
                    _target("kimi", root / "local" / ".kimi", "Kimi Code"),
                ),
            )
            cases = (
                (
                    "codex-settings",
                    "codex",
                    "Codex (alpha)",
                    "settings.local.json",
                    "session",
                    "s1",
                ),
                (
                    "codex-hooks",
                    "codex",
                    "Codex (alpha)",
                    "hooks.json",
                    "session",
                    "s1",
                ),
                (
                    "codex-not-rollout",
                    "codex",
                    "Codex (alpha)",
                    "sessions/2026/06/01/settings.local.json",
                    "session",
                    "s1",
                ),
                (
                    "claude-agents",
                    "claude",
                    "Claude Code",
                    "projects/demo/AGENTS.md",
                    "session",
                    "s1",
                ),
                (
                    "claude-settings",
                    "claude",
                    "Claude Code",
                    "projects/demo/settings.local.json",
                    "session",
                    "s1",
                ),
                (
                    "claude-root-config",
                    "claude",
                    "Claude Code",
                    "settings.local.json",
                    "session",
                    "s1",
                ),
                (
                    "kimi-config",
                    "kimi",
                    "Kimi Code",
                    "config.toml",
                    "session",
                    "s1",
                ),
                (
                    "aider-agents",
                    "aider",
                    "Aider",
                    "AGENTS.md",
                    "session",
                    "s1",
                ),
                (
                    "aider-nested-history",
                    "aider",
                    "Aider",
                    "sub/.aider.chat.history.md",
                    "session",
                    "s1",
                ),
                (
                    "codex-dsh-kind",
                    "codex",
                    "Codex (alpha)",
                    "storages/session_projcache/sessions/s1.json",
                    "dsh-projcache",
                    "s1",
                ),
                (
                    "claude-dsh-kind",
                    "claude",
                    "Claude Code",
                    "storages/session_projcache/sessions/s1.json",
                    "dsh-projcache",
                    "s1",
                ),
                (
                    "dsh-kind-as-session",
                    "dsh",
                    "DeepSeek Harness (dsh)",
                    "storages/session_projcache/sessions/s1.json",
                    "session",
                    "s1",
                ),
                (
                    "dsh-kind-wrong-dir",
                    "dsh",
                    "DeepSeek Harness (dsh)",
                    "sessions/x/messages.jsonl",
                    "dsh-projcache",
                    "s1",
                ),
                (
                    "dsh-kind-id-mismatch",
                    "dsh",
                    "DeepSeek Harness (dsh)",
                    "storages/session_projcache/sessions/other.json",
                    "dsh-projcache",
                    "s1",
                ),
                (
                    "gemini-bad-suffix",
                    "gemini",
                    "Gemini CLI",
                    "tmp/abc/chats/notes.txt",
                    "session",
                    "s1",
                ),
                (
                    "qwen-bad-suffix",
                    "qwen",
                    "Qwen Code",
                    "demo/chats/notes.txt",
                    "session",
                    "s1",
                ),
            )
            for name, product, label, relative, kind, session_id in cases:
                with self.subTest(case=name):
                    bundle = root / f"bundle-{name}.tar.gz"
                    data = {f"t1/{relative}": b"malicious\n"}
                    manifest = _minimal_manifest(
                        data,
                        product=product,
                        label=label,
                    )
                    manifest["files"][0]["kind"] = kind
                    manifest["files"][0]["session_id"] = session_id
                    _write_bundle(bundle, manifest, data)
                    with self.assertRaises(HousekeepingError):
                        monitor.preview_import_bundle(bundle)
                    with self.assertRaises(HousekeepingError):
                        monitor.import_bundle(bundle, confirm=True)
            written = [
                path
                for path in (root / "local").rglob("*")
                if path.is_file()
            ]
            self.assertEqual(written, [])

    def test_import_accepts_valid_product_specific_session_paths(self) -> None:
        """各产品合法的会话路径仍可导入，gemini/qwen 后缀与 aider 历史文件校验不误杀。"""

        cases = (
            ("gemini", "Gemini CLI", "tmp/abc/chats/session.json"),
            ("qwen", "Qwen Code", "demo/chats/session.jsonl"),
            ("aider", "Aider", ".aider.chat.history.md"),
            ("claude", "Claude Code", "projects/demo/session.jsonl"),
        )
        for index, (product, label, relative) in enumerate(cases):
            with self.subTest(product=product):
                with tempfile.TemporaryDirectory() as temporary_directory:
                    root = Path(temporary_directory)
                    bundle = root / "bundle-valid.tar.gz"
                    content = b"valid-session\n"
                    data = {f"t1/{relative}": content}
                    manifest = _minimal_manifest(data, product=product, label=label)
                    _write_bundle(bundle, manifest, data)
                    local_home = root / "local" / product
                    monitor = _monitor(
                        root / "state",
                        (_target(product, local_home, label),),
                    )
                    result = monitor.import_bundle(bundle, confirm=True)
                    self.assertEqual(result["imported"], 1)
                    self.assertEqual(
                        (local_home / relative).read_bytes(),
                        content,
                    )

    def test_import_accepts_valid_dsh_projcache_path(self) -> None:
        """dsh-projcache 仅允许 dsh 且路径必须匹配会话 ID。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            bundle = root / "bundle-dsh-cache.tar.gz"
            relative = "storages/session_projcache/sessions/dsh-1.json"
            data = {f"t1/{relative}": b'{"cwd": "/home/agent/project"}\n'}
            manifest = _minimal_manifest(
                data,
                product="dsh",
                label="DeepSeek Harness (dsh)",
            )
            manifest["files"][0]["kind"] = "dsh-projcache"
            manifest["files"][0]["session_id"] = "dsh-1"
            _write_bundle(bundle, manifest, data)
            local_home = root / "local" / ".dsh"
            monitor = _monitor(
                root / "state",
                (_target("dsh", local_home, "DeepSeek Harness (dsh)"),),
            )
            result = monitor.import_bundle(bundle, confirm=True)
            self.assertEqual(result["imported"], 1)
            self.assertTrue((local_home / relative).is_file())

    @requires_symlinks
    def test_import_refuses_symlink_escape_from_target_home(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            bundle = root / "bundle-symlink.tar.gz"
            content = b"session-body\n"
            data = {_MINIMAL_MEMBER: content}
            manifest = _minimal_manifest(data)
            _write_bundle(bundle, manifest, data)
            target_home = root / "target-home"
            outside = root / "outside"
            target_home.mkdir()
            outside.mkdir()
            (target_home / "sessions").symlink_to(outside, target_is_directory=True)
            monitor = _monitor(
                root / "state",
                (_target("codex", target_home, "Codex (alpha)"),),
            )
            result = monitor.import_bundle(bundle, confirm=True)
            self.assertEqual(result["imported"], 0)
            self.assertEqual(len(result["failed"]), 1)
            self.assertFalse((outside / "session.jsonl").exists())


def _tarinfo(name: str, size: int) -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.size = size
    return info



if __name__ == "__main__":
    unittest.main()
