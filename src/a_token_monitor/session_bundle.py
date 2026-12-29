"""会话迁移包：把所有项目的会话打包成可携带的 tar.gz，并在另一台电脑解压。

与按条件归档不同，迁移包只打包、不删除也不修改原文件；解压时按产品映射到本机
各 agent 的数据目录，不覆盖已有文件或活动会话，也不改写会话里的 ``cwd``。
包内包含 ``manifest.json``（格式版本、目标目录和每个文件的摘要）和 ``index.md``
（按项目与 Agent 列出的可读索引，不含对话正文）。
"""

from __future__ import annotations

import fnmatch
import hashlib
import io
import json
import os
import re
import tarfile
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Mapping, Sequence

from .housekeeping import (
    AuditTarget,
    CleanupCriteria,
    HousekeepingError,
    HousekeepingMonitor,
    _CHAT_SUFFIXES,
    _SESSION_SPECS,
    _UNKNOWN_PROJECT,
    _guard_member,
    _path_is_protected,
    _report_progress,
    _restore_member,
    _safe_size,
    _session_file_signature,
)
from .local_time import to_local
from .traffic import format_bytes

BUNDLE_PREFIX = "bundle-"
BUNDLE_FORMAT = "a-token-monitor-session-bundle"
BUNDLE_FORMAT_VERSION = 1
_MANIFEST_NAME = "manifest.json"
_INDEX_NAME = "index.md"
_MAX_MANIFEST_BYTES = 64 * 1024 * 1024
_MAX_BUNDLE_ATTEMPTS = 5
_DEFAULT_CHUNK = 1024 * 1024
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class _BundleFile:
    """迁移包里的一个文件（会话文件或附带的辅助文件）。"""

    relative: str
    path: Path
    kind: str
    size: int
    mtime: float
    session_id: str
    project: str


@dataclass
class _BundleUnit:
    """一个会话对应的整组文件；发生变化时整组跳过。"""

    key: str
    target: AuditTarget
    target_id: str
    product: str
    label: str
    session_id: str
    project: str
    files: list[_BundleFile] = field(default_factory=list)


class _HashingReader:
    """边读边计算 SHA-256 和字节数的文件包装器。"""

    def __init__(self, handle: Any) -> None:
        self._handle = handle
        self.digest = hashlib.sha256()
        self.count = 0

    def read(self, size: int = -1) -> bytes:
        chunk = self._handle.read(size)
        if chunk:
            self.digest.update(chunk)
            self.count += len(chunk)
        return chunk


# ---------------------------------------------------------------- 公开入口


def export_bundle(
    monitor: HousekeepingMonitor,
    *,
    now: float | None = None,
    confirm: bool = False,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """打包全部项目的可处理会话；不删除、不修改原文件。"""

    if not confirm:
        raise HousekeepingError("打包迁移包需要显式确认")
    with monitor._operation_lock:
        return _export_bundle_locked(monitor, now=now, progress=progress)


def import_bundle(
    monitor: HousekeepingMonitor,
    bundle_path: Path | str,
    *,
    confirm: bool = False,
    progress: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """校验迁移包并解压到本机对应 agent 目录；不覆盖已有文件。"""

    if not confirm:
        raise HousekeepingError("解压迁移包需要显式确认")
    with monitor._operation_lock:
        return _import_bundle_locked(monitor, bundle_path, progress=progress)


def preview_import_bundle(
    monitor: HousekeepingMonitor,
    bundle_path: Path | str,
) -> dict[str, Any]:
    """校验迁移包并预览会解压到本机哪些目录，不写入任何文件。"""

    source = Path(bundle_path).expanduser()
    manifest, targets, entries = _load_and_validate_bundle(source)
    mapping, reasons = _map_bundle_targets(monitor, targets)
    active = _read_active(monitor, "无法读取活动会话名单；未解压任何文件")
    counts = _preview_entries(entries, mapping, active)
    unmapped = _summarize_unmapped(targets, entries, mapping, reasons)
    return {
        "action": "import_preview",
        "bundle": str(source),
        "valid": True,
        "total": len(entries),
        "sessions": _session_count(entries),
        "bytes": sum(int(entry["size"]) for entry in entries),
        "importable": counts["importable"],
        "importable_bytes": counts["importable_bytes"],
        "skipped_existing": counts["existing"],
        "skipped_active": counts["active"],
        "skipped_unmapped": counts["unmapped"],
        "unmapped": unmapped,
        "targets": [
            {
                "id": target_id,
                "product": info["product"],
                "label": info["label"],
                "source_home": info["home"],
                "local_home": (
                    str(mapping[target_id].path)
                    if mapping.get(target_id) is not None
                    else None
                ),
                "reason": reasons.get(target_id),
            }
            for target_id, info in targets.items()
        ],
        "manifest": manifest,
    }


def list_bundles(monitor: HousekeepingMonitor) -> tuple[dict[str, Any], ...]:
    """列出归档目录里的迁移包摘要（不列旧归档）。"""

    archive_dir = monitor.archive_dir
    if archive_dir is None or not archive_dir.is_dir():
        return ()
    items: list[dict[str, Any]] = []
    for path in sorted(archive_dir.glob(f"{BUNDLE_PREFIX}*.tar.gz"), reverse=True):
        if not path.is_file():
            continue
        manifest = _read_bundle_manifest(path)
        files = manifest.get("files") if isinstance(manifest, dict) else None
        totals = manifest.get("totals") if isinstance(manifest, dict) else None
        file_count = None
        session_count = None
        original_bytes = None
        if isinstance(totals, Mapping):
            if isinstance(totals.get("files"), int):
                file_count = totals["files"]
            if isinstance(totals.get("sessions"), int):
                session_count = totals["sessions"]
            if isinstance(totals.get("bytes"), int):
                original_bytes = totals["bytes"]
        if isinstance(files, list):
            if file_count is None:
                file_count = len(files)
            if original_bytes is None:
                original_bytes = sum(
                    int(item.get("size") or 0)
                    for item in files
                    if isinstance(item, Mapping)
                )
        items.append(
            {
                "bundle": str(path),
                "name": path.name,
                "bytes": _safe_size(path),
                "created_at": (
                    manifest.get("created_at")
                    if isinstance(manifest, dict)
                    else None
                ),
                "count": file_count,
                "sessions": session_count,
                "original_bytes": original_bytes,
                "format_version": (
                    manifest.get("format_version")
                    if isinstance(manifest, dict)
                    else None
                ),
            }
        )
    return tuple(items)


# ---------------------------------------------------------------- 打包


def _export_bundle_locked(
    monitor: HousekeepingMonitor,
    *,
    now: float | None,
    progress: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    if monitor.archive_dir is None:
        raise HousekeepingError("没有配置归档目录")
    observed_at = time.time() if now is None else float(now)
    plan = monitor.plan(CleanupCriteria(any_age=True), now=observed_at)
    units = _build_units(monitor, plan.files)
    target_ids = _assign_target_ids(monitor, units)
    for unit in units:
        unit.target_id = target_ids[id(unit.target)]
    skipped_changed_keys: set[str] = set()
    all_units = {unit.key: unit for unit in units}
    if not units:
        return _export_result(
            observed_at=observed_at,
            plan=plan,
            skipped_changed_keys=skipped_changed_keys,
            all_units=all_units,
            bundle_path=None,
            bundle_bytes=0,
            entries=[],
            session_count=0,
        )
    archive_dir = monitor.archive_dir
    archive_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    bundle_path = _bundle_path(archive_dir, observed_at)
    current_units = list(units)
    attempts = 0
    while True:
        attempts += 1
        if attempts > _MAX_BUNDLE_ATTEMPTS:
            raise HousekeepingError("会话在打包期间持续变化，未生成迁移包")
        fd, temporary_name = tempfile.mkstemp(
            dir=archive_dir,
            prefix=".bundle-",
            suffix=".tmp",
        )
        # 中文注释：临时文件创建后立即关闭描述符，交由写入阶段重新打开，
        # 这样早期失败或重试时不会遗留打开的文件句柄。
        os.close(fd)
        temporary = Path(temporary_name)
        try:
            outcome = _write_bundle_attempt(
                monitor=monitor,
                units=current_units,
                target_ids=target_ids,
                temporary=temporary,
                observed_at=observed_at,
                plan=plan,
                skipped_changed_keys=skipped_changed_keys,
                all_units=all_units,
                progress=progress,
            )
            if outcome["status"] == "retry":
                temporary.unlink(missing_ok=True)
                if not outcome["units"]:
                    return _export_result(
                        observed_at=observed_at,
                        plan=plan,
                        skipped_changed_keys=skipped_changed_keys,
                        all_units=all_units,
                        bundle_path=None,
                        bundle_bytes=0,
                        entries=[],
                        session_count=0,
                    )
                current_units = outcome["units"]
                continue
            _verify_bundle_archive(
                temporary,
                outcome["manifest"],
                outcome["index"],
            )
            accepted_units = outcome["units"]
            recorded_sigs = outcome["signatures"]
            changed = [
                unit
                for unit in accepted_units
                if not _unit_matches_sigs(unit, recorded_sigs[unit.key])
            ]
            if changed:
                for unit in changed:
                    skipped_changed_keys.add(unit.key)
                temporary.unlink(missing_ok=True)
                remaining = [
                    unit for unit in accepted_units if unit not in changed
                ]
                if not remaining:
                    return _export_result(
                        observed_at=observed_at,
                        plan=plan,
                        skipped_changed_keys=skipped_changed_keys,
                        all_units=all_units,
                        bundle_path=None,
                        bundle_bytes=0,
                        entries=[],
                        session_count=0,
                    )
                current_units = remaining
                continue
            os.replace(temporary, bundle_path)
            bundle_path.chmod(0o600)
            bundle_bytes = _safe_size(bundle_path)
            result = _export_result(
                observed_at=observed_at,
                plan=plan,
                skipped_changed_keys=skipped_changed_keys,
                all_units=all_units,
                bundle_path=bundle_path,
                bundle_bytes=bundle_bytes,
                entries=outcome["entries"],
                session_count=len(accepted_units),
            )
            monitor.logger.info(
                "已打包迁移包 %s：%d 个会话 / %d 个文件（原始 %s，包大小 %s）",
                bundle_path,
                result["sessions"],
                result["count"],
                format_bytes(result["bytes"]),
                format_bytes(bundle_bytes),
            )
            return result
        except HousekeepingError:
            temporary.unlink(missing_ok=True)
            raise
        except Exception as error:
            temporary.unlink(missing_ok=True)
            raise HousekeepingError(f"打包迁移包失败: {error}") from error


def _bundle_path(archive_dir: Path, now: float) -> Path:
    stamp = to_local(now).strftime("%Y%m%d-%H%M%S")
    bundle = archive_dir / f"{BUNDLE_PREFIX}{stamp}.tar.gz"
    counter = 1
    while bundle.exists():
        counter += 1
        bundle = archive_dir / f"{BUNDLE_PREFIX}{stamp}-{counter}.tar.gz"
    return bundle


def _build_units(
    monitor: HousekeepingMonitor,
    files: Sequence[Any],
) -> list[_BundleUnit]:
    units: dict[str, _BundleUnit] = {}
    for item in files:
        resolved = _resolve_target_for_item(monitor, item)
        if resolved is None:
            continue
        target, relative = resolved
        key = item.session_key
        unit = units.get(key)
        if unit is None:
            unit = _BundleUnit(
                key=key,
                target=target,
                target_id="",
                product=item.product,
                label=target.label,
                session_id=item.session_id,
                project=item.project,
                files=[],
            )
            units[key] = unit
        elif unit.project in {"", _UNKNOWN_PROJECT} and item.project not in {
            "",
            _UNKNOWN_PROJECT,
        }:
            unit.project = item.project
        unit.files.append(
            _BundleFile(
                relative=relative.as_posix(),
                path=item.path,
                kind="session",
                size=item.size,
                mtime=item.modified_at,
                session_id=item.session_id,
                project=item.project,
            )
        )
    for unit in units.values():
        if unit.product != "dsh":
            continue
        cache = (
            unit.target.path
            / "storages"
            / "session_projcache"
            / "sessions"
            / f"{unit.session_id}.json"
        )
        try:
            signature = _session_file_signature(cache)
            stat_result = cache.stat()
        except (OSError, HousekeepingError):
            continue
        # 中文注释：DSH 的项目归属靠 projcache 快照识别，迁移时一起带上。
        try:
            relative = cache.relative_to(unit.target.path).as_posix()
        except ValueError:
            continue
        unit.files.append(
            _BundleFile(
                relative=relative,
                path=cache,
                kind="dsh-projcache",
                size=int(signature[2]),
                mtime=stat_result.st_mtime,
                session_id=unit.session_id,
                project=unit.project,
            )
        )
    for unit in units.values():
        unit.files.sort(key=lambda entry: entry.relative)
    return list(units.values())


def _resolve_target_for_item(
    monitor: HousekeepingMonitor,
    item: Any,
) -> tuple[AuditTarget, PurePosixPath] | None:
    candidates: list[tuple[tuple[int, int], AuditTarget, Path]] = []
    for target in monitor._targets:
        if target.product != item.product:
            continue
        try:
            relative = item.path.relative_to(target.path)
        except ValueError:
            continue
        if not relative.parts:
            continue
        candidates.append(
            (
                (
                    1 if target.label == item.label else 0,
                    len(target.path.parts),
                ),
                target,
                relative,
            )
        )
    if not candidates:
        return None
    candidates.sort(key=lambda entry: entry[0], reverse=True)
    _, target, relative = candidates[0]
    return target, PurePosixPath(*relative.parts)


def _assign_target_ids(
    monitor: HousekeepingMonitor,
    units: Sequence[_BundleUnit],
) -> dict[int, str]:
    used = {id(unit.target) for unit in units}
    ordered = [
        target for target in monitor._targets if id(target) in used
    ]
    return {
        id(target): f"t{index}"
        for index, target in enumerate(ordered, start=1)
    }


def _write_bundle_attempt(
    *,
    monitor: HousekeepingMonitor,
    units: Sequence[_BundleUnit],
    target_ids: Mapping[int, str],
    temporary: Path,
    observed_at: float,
    plan: Any,
    skipped_changed_keys: set[str],
    all_units: Mapping[str, _BundleUnit],
    progress: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    total_files = sum(len(unit.files) for unit in units)
    total_bytes = sum(
        entry.size for unit in units for entry in unit.files
    )
    done_files = 0
    done_bytes = 0
    records: list[tuple[_BundleUnit, list[dict[str, Any]], dict[Path, tuple[int, ...]]]] = []
    for unit in units:
        hashed = _hash_unit(unit)
        size_sum = sum(entry.size for entry in unit.files)
        done_files += len(unit.files)
        done_bytes += size_sum
        _report_progress(
            progress,
            phase="hash",
            done=done_files,
            total=total_files,
            bytes_done=done_bytes,
            total_bytes=total_bytes,
        )
        if hashed is None:
            skipped_changed_keys.add(unit.key)
            continue
        entries, signatures = hashed
        records.append((unit, entries, signatures))
    if not records:
        return {"status": "retry", "units": []}
    manifest = _build_manifest(
        observed_at=observed_at,
        monitor_targets=monitor._targets,
        records=records,
        target_ids=target_ids,
        plan=plan,
        skipped_changed_keys=skipped_changed_keys,
        all_units=all_units,
    )
    index_text = _build_index(manifest)
    manifest_bytes = _manifest_bytes(manifest)
    index_bytes = index_text.encode("utf-8")
    accepted_files = sum(len(unit.files) for unit, _, _ in records)
    accepted_bytes = sum(
        bundle_file.size
        for unit, _, _ in records
        for bundle_file in unit.files
    )
    with temporary.open("wb") as raw:
        with tarfile.open(
            fileobj=raw,
            mode="w:gz",
            format=tarfile.PAX_FORMAT,
        ) as handle:
            _add_bytes_member(handle, _MANIFEST_NAME, manifest_bytes, observed_at)
            _add_bytes_member(handle, _INDEX_NAME, index_bytes, observed_at)
            done_files = 0
            done_bytes = 0
            for unit, entries, signatures in records:
                if not _unit_matches_sigs(unit, signatures):
                    skipped_changed_keys.add(unit.key)
                    return {
                        "status": "retry",
                        "units": _remaining_records(
                            records,
                            skip=unit,
                        ),
                    }
                for entry_data, bundle_file in zip(entries, unit.files):
                    info = tarfile.TarInfo(entry_data["member"])
                    info.size = bundle_file.size
                    info.mtime = bundle_file.mtime
                    info.mode = 0o600
                    info.type = tarfile.REGTYPE
                    reader: _HashingReader | None = None
                    try:
                        with bundle_file.path.open("rb") as source:
                            reader = _HashingReader(source)
                            handle.addfile(info, reader)
                    except FileNotFoundError:
                        skipped_changed_keys.add(unit.key)
                        return {
                            "status": "retry",
                            "units": _remaining_records(
                                records,
                                skip=unit,
                            ),
                        }
                    except (OSError, tarfile.TarError) as error:
                        if _changed_from_recorded(
                            bundle_file,
                            signatures,
                        ):
                            skipped_changed_keys.add(unit.key)
                            return {
                                "status": "retry",
                                "units": _remaining_records(
                                    records,
                                    skip=unit,
                                ),
                            }
                        if reader is not None and reader.count != bundle_file.size:
                            raise HousekeepingError(
                                f"读取会话文件被截断: {bundle_file.path}"
                            ) from error
                        raise
                    if reader.count != bundle_file.size:
                        if _changed_from_recorded(bundle_file, signatures):
                            skipped_changed_keys.add(unit.key)
                            return {
                                "status": "retry",
                                "units": _remaining_records(
                                    records,
                                    skip=unit,
                                ),
                            }
                        raise HousekeepingError(
                            f"读取会话文件被截断: {bundle_file.path}"
                        )
                    if reader.digest.hexdigest() != entry_data["sha256"]:
                        skipped_changed_keys.add(unit.key)
                        return {
                            "status": "retry",
                            "units": _remaining_records(
                                records,
                                skip=unit,
                            ),
                        }
                    done_files += 1
                    done_bytes += bundle_file.size
                    _report_progress(
                        progress,
                        phase="compress",
                        done=done_files,
                        total=accepted_files,
                        bytes_done=done_bytes,
                        total_bytes=accepted_bytes,
                    )
                if not _unit_matches_sigs(unit, signatures):
                    skipped_changed_keys.add(unit.key)
                    return {
                        "status": "retry",
                        "units": _remaining_records(records, skip=unit),
                    }
    _report_progress(
        progress,
        phase="verify",
        done=done_files,
        total=accepted_files,
        bytes_done=done_bytes,
        total_bytes=accepted_bytes,
    )
    return {
        "status": "done",
        "manifest": manifest,
        "index": index_text,
        "entries": [entry for _, entries, _ in records for entry in entries],
        "units": [unit for unit, _, _ in records],
        "signatures": {
            unit.key: signatures
            for unit, _, signatures in records
        },
    }


def _remaining_records(
    records: Sequence[tuple[_BundleUnit, list[dict[str, Any]], dict[Path, tuple[int, ...]]]],
    *,
    skip: _BundleUnit,
) -> list[_BundleUnit]:
    return [
        unit
        for unit, _, _ in records
        if unit.key != skip.key
    ]


def _hash_unit(
    unit: _BundleUnit,
) -> tuple[list[dict[str, Any]], dict[Path, tuple[int, ...]]] | None:
    before = _unit_plan_signatures(unit)
    if before is None:
        return None
    if _unit_group_has_new_files(unit):
        return None
    entries: list[dict[str, Any]] = []
    for bundle_file in unit.files:
        digest = hashlib.sha256()
        count = 0
        try:
            with bundle_file.path.open("rb") as handle:
                for chunk in iter(lambda: handle.read(_DEFAULT_CHUNK), b""):
                    digest.update(chunk)
                    count += len(chunk)
        except FileNotFoundError:
            return None
        except OSError:
            if not bundle_file.path.exists():
                return None
            raise
        after = _try_signature(bundle_file.path)
        if after is None or after != before[bundle_file.path]:
            return None
        if count != bundle_file.size:
            raise HousekeepingError(
                f"读取会话文件被截断: {bundle_file.path}"
            )
        entries.append(
            {
                "target": unit.target_id,
                "product": unit.product,
                "label": unit.label,
                "path": bundle_file.relative,
                "member": f"{unit.target_id}/{bundle_file.relative}",
                "kind": bundle_file.kind,
                "size": bundle_file.size,
                "mtime": bundle_file.mtime,
                "sha256": digest.hexdigest(),
                "session_id": bundle_file.session_id,
                "project": bundle_file.project,
            }
        )
    if not _unit_matches_sigs(unit, before) or _unit_group_has_new_files(unit):
        return None
    return entries, before


def _unit_plan_signatures(
    unit: _BundleUnit,
) -> dict[Path, tuple[int, ...]] | None:
    signatures: dict[Path, tuple[int, ...]] = {}
    for bundle_file in unit.files:
        signature = _try_signature(bundle_file.path)
        if signature is None:
            return None
        if signature[2] != bundle_file.size:
            return None
        try:
            mtime = bundle_file.path.stat().st_mtime
        except OSError:
            return None
        if mtime != bundle_file.mtime:
            return None
        signatures[bundle_file.path] = signature
    return signatures


def _try_signature(path: Path) -> tuple[int, ...] | None:
    try:
        return _session_file_signature(path)
    except (OSError, HousekeepingError):
        return None


def _changed_from_recorded(
    bundle_file: _BundleFile,
    signatures: Mapping[Path, tuple[int, ...]],
) -> bool:
    current = _try_signature(bundle_file.path)
    return current is None or current != signatures.get(bundle_file.path)


def _unit_matches_sigs(
    unit: _BundleUnit,
    signatures: Mapping[Path, tuple[int, ...]],
) -> bool:
    for bundle_file in unit.files:
        current = _try_signature(bundle_file.path)
        if current is None or current != signatures.get(bundle_file.path):
            return False
    return not _unit_group_has_new_files(unit)


def _unit_group_has_new_files(unit: _BundleUnit) -> bool:
    """会话目录里出现计划外的新会话文件时，整组按已变化处理。"""

    session_files = [
        bundle_file
        for bundle_file in unit.files
        if bundle_file.kind == "session"
    ]
    if not session_files:
        return False
    expected = {str(bundle_file.path) for bundle_file in session_files}
    group_path = Path(unit.key)
    if group_path.is_dir():
        suffixes = (
            {".jsonl"}
            if unit.product in {"claude", "cursor"}
            else None
        )
        try:
            for path in group_path.rglob("*"):
                if not path.is_file():
                    continue
                if suffixes is not None and path.suffix not in suffixes:
                    continue
                if str(path) not in expected:
                    return True
        except OSError:
            return True
        return False
    if unit.product == "command-code":
        stem = group_path.name
        try:
            for path in group_path.parent.glob(f"{stem}*"):
                if path.is_file() and str(path) not in expected:
                    return True
        except OSError:
            return True
    return False


def _build_manifest(
    *,
    observed_at: float,
    monitor_targets: Sequence[AuditTarget],
    records: Sequence[tuple[_BundleUnit, list[dict[str, Any]], dict[Path, tuple[int, ...]]]],
    target_ids: Mapping[int, str],
    plan: Any,
    skipped_changed_keys: set[str],
    all_units: Mapping[str, _BundleUnit],
) -> dict[str, Any]:
    accepted_targets: list[AuditTarget] = []
    seen_targets: set[int] = set()
    for target in monitor_targets:
        if id(target) not in target_ids:
            continue
        if any(unit.target is target for unit, _, _ in records):
            if id(target) not in seen_targets:
                accepted_targets.append(target)
                seen_targets.add(id(target))
    entries = [entry for _, entries, _ in records for entry in entries]
    entries.sort(key=lambda entry: (entry["target"], entry["path"]))
    skipped_changed_files = sum(
        len(all_units[key].files)
        for key in skipped_changed_keys
        if key in all_units
    )
    return {
        "format": BUNDLE_FORMAT,
        "format_version": BUNDLE_FORMAT_VERSION,
        "created_at": observed_at,
        "targets": [
            {
                "id": target_ids[id(target)],
                "product": target.product,
                "label": target.label,
                "home": str(target.path),
            }
            for target in accepted_targets
        ],
        "files": entries,
        "totals": {
            "files": len(entries),
            "sessions": len(records),
            "bytes": sum(int(entry["size"]) for entry in entries),
        },
        "skipped_active": int(plan.skipped_active),
        "skipped_recent": int(plan.skipped_recent),
        "skipped_small": int(plan.skipped_small),
        "skipped_changed": skipped_changed_files,
        "skipped_changed_sessions": len(skipped_changed_keys),
    }


def _manifest_bytes(manifest: Mapping[str, Any]) -> bytes:
    return (
        json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True)
        + "\n"
    ).encode("utf-8")


def _add_bytes_member(
    handle: tarfile.TarFile,
    name: str,
    data: bytes,
    mtime: float,
) -> None:
    info = tarfile.TarInfo(name)
    info.size = len(data)
    info.mtime = mtime
    info.mode = 0o600
    info.type = tarfile.REGTYPE
    handle.addfile(info, io.BytesIO(data))


def _build_index(manifest: Mapping[str, Any]) -> str:
    entries = list(manifest.get("files") or [])
    targets = {
        target["id"]: target for target in manifest.get("targets") or []
    }
    created = to_local(float(manifest.get("created_at") or 0)).strftime(
        "%Y-%m-%d %H:%M:%S"
    )
    projects: dict[str, dict[str, dict[str, list[dict[str, Any]]]]] = {}
    for entry in entries:
        project = entry.get("project") or _UNKNOWN_PROJECT
        target_id = str(entry.get("target") or "")
        target = targets.get(target_id) or {}
        product = str(entry.get("product") or target.get("product") or "")
        label = str(entry.get("label") or target.get("label") or product)
        agent_key = f"{label}\x00{product}\x00{target_id}"
        session_key = str(entry.get("session_id") or entry.get("member") or "")
        projects.setdefault(project, {}).setdefault(agent_key, {}).setdefault(
            session_key, []
        ).append(entry)
    lines = [
        "# 会话迁移包索引",
        "",
        f"- 生成时间：{created}",
        f"- 格式版本：{int(manifest.get('format_version') or 0)}",
        f"- 目标目录：{len(manifest.get('targets') or [])} 个",
        (
            "- 文件：{files} 个 · 会话：{sessions} 个 · 原始大小：{size}".format(
                files=int((manifest.get("totals") or {}).get("files") or 0),
                sessions=int((manifest.get("totals") or {}).get("sessions") or 0),
                size=format_bytes(int((manifest.get("totals") or {}).get("bytes") or 0)),
            )
        ),
        (
            "- 说明：本索引只列出会话元数据，不包含对话正文；完整对话保存在包内对应"
            "文件中。OpenCode（整库数据库）和项目源码目录不在迁移包内。"
        ),
        "",
    ]
    for project in sorted(projects):
        lines.append(f"## 项目 `{_md_cell(project)}`")
        lines.append("")
        for agent_key in sorted(projects[project]):
            label, product, target_id = agent_key.split("\x00", 2)
            target = targets.get(target_id) or {}
            home = str(target.get("home") or "")
            title = f"### {label}（{product}） · 目标 `{target_id}`"
            if home:
                title += f" · 原目录 `{_md_cell(home)}`"
            lines.append(title)
            lines.append("")
            lines.append("| 会话 ID | 最后修改 | 大小 | 包内路径 |")
            lines.append("| --- | --- | --- | --- |")
            sessions = projects[project][agent_key]
            rows: list[tuple[float, str, str, int, str]] = []
            for session_id, members in sessions.items():
                latest = max(float(item.get("mtime") or 0) for item in members)
                total = sum(int(item.get("size") or 0) for item in members)
                paths = sorted(str(item.get("member") or "") for item in members)
                rows.append(
                    (
                        latest,
                        session_id,
                        to_local(latest).strftime("%Y-%m-%d %H:%M:%S"),
                        total,
                        "<br>".join(f"`{_md_cell(path)}`" for path in paths),
                    )
                )
            rows.sort(key=lambda row: (-row[0], row[1]))
            for _, session_id, stamp, total, paths in rows:
                lines.append(
                    f"| `{_md_cell(session_id)}` | {stamp} | "
                    f"{format_bytes(total)} | {paths} |"
                )
            lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _md_cell(text: object) -> str:
    return (
        str(text)
        .replace("\\", "\\\\")
        .replace("`", "'")
        .replace("|", "\\|")
        .replace("\r", " ")
        .replace("\n", " ")
    )


def _export_result(
    *,
    observed_at: float,
    plan: Any,
    skipped_changed_keys: set[str],
    all_units: Mapping[str, _BundleUnit],
    bundle_path: Path | None,
    bundle_bytes: int,
    entries: Sequence[Mapping[str, Any]],
    session_count: int,
) -> dict[str, Any]:
    skipped_changed_files = sum(
        len(all_units[key].files)
        for key in skipped_changed_keys
        if key in all_units
    )
    return {
        "action": "export",
        "created_at": observed_at,
        "count": len(entries),
        "exported": len(entries),
        "sessions": session_count,
        "session_count": session_count,
        "bytes": sum(int(entry["size"]) for entry in entries),
        "planned": int(plan.count),
        "planned_bytes": int(plan.total_bytes),
        "archive_bytes": bundle_bytes,
        "bundle_bytes": bundle_bytes,
        "bundle": str(bundle_path) if bundle_path is not None else None,
        "manifest": None,
        "skipped_active": int(plan.skipped_active),
        "skipped_recent": int(plan.skipped_recent),
        "skipped_small": int(plan.skipped_small),
        "skipped_changed": skipped_changed_files,
        "skipped_changed_sessions": len(skipped_changed_keys),
        "failed": [],
    }


# ---------------------------------------------------------------- 校验


def _verify_bundle_archive(
    path: Path,
    manifest: Mapping[str, Any],
    index_text: str,
) -> None:
    expected = {
        str(entry["member"]): entry
        for entry in manifest.get("files") or []
    }
    seen: set[str] = set()
    manifest_seen = False
    index_seen = False
    try:
        with tarfile.open(path, "r:gz") as handle:
            for member in handle:
                if not member.isfile() or member.issym() or member.islnk():
                    raise HousekeepingError(
                        f"迁移包包含不安全的成员类型: {member.name}"
                    )
                _validate_relative_path(member.name)
                if member.name in seen:
                    raise HousekeepingError(
                        f"迁移包包含重复成员: {member.name}"
                    )
                seen.add(member.name)
                source = handle.extractfile(member)
                if source is None:
                    raise HousekeepingError(
                        f"无法读取迁移包成员: {member.name}"
                    )
                if member.name == _MANIFEST_NAME:
                    with source:
                        raw = source.read(_MAX_MANIFEST_BYTES + 1)
                    if len(raw) > _MAX_MANIFEST_BYTES:
                        raise HousekeepingError("迁移包 manifest 过大")
                    try:
                        loaded = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as error:
                        raise HousekeepingError("迁移包 manifest 损坏") from error
                    if loaded != manifest:
                        raise HousekeepingError("迁移包 manifest 校验失败")
                    manifest_seen = True
                    continue
                if member.name == _INDEX_NAME:
                    with source:
                        raw = source.read()
                    if raw.decode("utf-8") != index_text:
                        raise HousekeepingError("迁移包索引校验失败")
                    index_seen = True
                    continue
                entry = expected.get(member.name)
                if entry is None:
                    raise HousekeepingError(
                        f"迁移包包含未声明的成员: {member.name}"
                    )
                digest = hashlib.sha256()
                count = 0
                with source:
                    for chunk in iter(lambda: source.read(_DEFAULT_CHUNK), b""):
                        digest.update(chunk)
                        count += len(chunk)
                if count != int(entry["size"]):
                    raise HousekeepingError(
                        f"迁移包成员大小不匹配: {member.name}"
                    )
                if digest.hexdigest() != str(entry["sha256"]):
                    raise HousekeepingError(
                        f"迁移包成员摘要校验失败: {member.name}"
                    )
    except (OSError, tarfile.TarError, EOFError) as error:
        raise HousekeepingError(f"无法校验迁移包: {error}") from error
    if not manifest_seen:
        raise HousekeepingError("迁移包缺少 manifest.json")
    if not index_seen:
        raise HousekeepingError("迁移包缺少 index.md")
    missing = set(expected) - seen
    if missing:
        raise HousekeepingError(
            f"迁移包缺少文件: {sorted(missing)[0]}"
        )


def _load_and_validate_bundle(
    source: Path,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    if not source.is_file():
        raise HousekeepingError(f"迁移包不存在: {source}")
    data_members: dict[str, tuple[int, str]] = {}
    manifest: Any = None
    seen_names: set[str] = set()
    try:
        with tarfile.open(source, "r:gz") as handle:
            for member in handle:
                if member.issym() or member.islnk() or member.ischr() or member.isblk() or member.isfifo():
                    raise HousekeepingError(
                        f"迁移包包含不安全的成员类型: {member.name}"
                    )
                if member.isdir():
                    _validate_relative_path(member.name.rstrip("/"))
                    continue
                if not member.isfile():
                    raise HousekeepingError(
                        f"迁移包包含不安全的成员类型: {member.name}"
                    )
                _guard_member(member.name)
                _validate_relative_path(member.name)
                if member.name in seen_names:
                    raise HousekeepingError(
                        f"迁移包包含重复成员: {member.name}"
                    )
                seen_names.add(member.name)
                if member.name == _MANIFEST_NAME:
                    if member.size > _MAX_MANIFEST_BYTES:
                        raise HousekeepingError("迁移包 manifest 过大")
                    origin = handle.extractfile(member)
                    if origin is None:
                        raise HousekeepingError("无法读取迁移包 manifest")
                    with origin:
                        raw = origin.read(_MAX_MANIFEST_BYTES + 1)
                    if len(raw) > _MAX_MANIFEST_BYTES:
                        raise HousekeepingError("迁移包 manifest 过大")
                    try:
                        manifest = json.loads(raw.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as error:
                        raise HousekeepingError("迁移包 manifest 损坏") from error
                    continue
                if member.name == _INDEX_NAME:
                    # 中文注释：索引只是可读说明，不参与写入；大小上限防止异常包。
                    if member.size > _MAX_MANIFEST_BYTES:
                        raise HousekeepingError("迁移包索引过大")
                    origin = handle.extractfile(member)
                    if origin is None:
                        raise HousekeepingError("无法读取迁移包索引")
                    with origin:
                        for _ in iter(
                            lambda: origin.read(_DEFAULT_CHUNK),
                            b"",
                        ):
                            pass
                    continue
                origin = handle.extractfile(member)
                if origin is None:
                    raise HousekeepingError(
                        f"无法读取迁移包成员: {member.name}"
                    )
                digest = hashlib.sha256()
                count = 0
                with origin:
                    for chunk in iter(lambda: origin.read(_DEFAULT_CHUNK), b""):
                        digest.update(chunk)
                        count += len(chunk)
                data_members[member.name] = (count, digest.hexdigest())
    except HousekeepingError:
        raise
    except (OSError, tarfile.TarError, EOFError, UnicodeDecodeError) as error:
        raise HousekeepingError(f"读取迁移包失败: {error}") from error
    if not isinstance(manifest, dict):
        raise HousekeepingError("迁移包缺少有效的 manifest.json")
    targets, entries = _validate_manifest(manifest)
    expected = {entry["member"]: entry for entry in entries}
    missing = set(expected) - set(data_members)
    if missing:
        raise HousekeepingError(
            f"迁移包缺少 manifest 声明的文件: {sorted(missing)[0]}"
        )
    extra = set(data_members) - set(expected)
    if extra:
        raise HousekeepingError(
            f"迁移包包含 manifest 未声明的数据成员: {sorted(extra)[0]}"
        )
    for member, entry in expected.items():
        size, digest = data_members[member]
        if size != int(entry["size"]):
            raise HousekeepingError(
                f"迁移包成员大小不匹配: {member}"
            )
        if digest != str(entry["sha256"]):
            raise HousekeepingError(
                f"迁移包成员摘要校验失败: {member}"
            )
    return manifest, targets, entries


def _validate_manifest(
    manifest: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    if manifest.get("format") != BUNDLE_FORMAT:
        raise HousekeepingError("迁移包格式不受支持")
    version = manifest.get("format_version")
    if isinstance(version, bool) or not isinstance(version, int):
        raise HousekeepingError("迁移包格式版本无效")
    if version != BUNDLE_FORMAT_VERSION:
        raise HousekeepingError(
            f"迁移包格式版本不受支持: {version}"
        )
    raw_targets = manifest.get("targets")
    raw_files = manifest.get("files")
    if not isinstance(raw_targets, list) or not isinstance(raw_files, list):
        raise HousekeepingError("迁移包 manifest 结构无效")
    targets: dict[str, dict[str, Any]] = {}
    for item in raw_targets:
        if not isinstance(item, Mapping):
            raise HousekeepingError("迁移包 manifest 目标无效")
        target_id = item.get("id")
        if (
            not isinstance(target_id, str)
            or not target_id
            or not re.fullmatch(r"[A-Za-z0-9._-]+", target_id)
            or target_id in {".", ".."}
            or target_id in targets
        ):
            raise HousekeepingError("迁移包 manifest 目标编号无效")
        product = item.get("product")
        label = item.get("label")
        home = item.get("home")
        if not isinstance(product, str) or not product:
            raise HousekeepingError("迁移包 manifest 目标产品无效")
        if not isinstance(label, str):
            raise HousekeepingError("迁移包 manifest 目标名称无效")
        if not isinstance(home, str) or not home:
            raise HousekeepingError("迁移包 manifest 目标目录无效")
        targets[target_id] = {
            "id": target_id,
            "product": product,
            "label": label,
            "home": home,
        }
    entries: list[dict[str, Any]] = []
    seen_members: set[str] = set()
    for item in raw_files:
        if not isinstance(item, Mapping):
            raise HousekeepingError("迁移包 manifest 文件项无效")
        target_id = item.get("target")
        if not isinstance(target_id, str) or target_id not in targets:
            raise HousekeepingError("迁移包 manifest 文件目标不存在")
        relative = _validate_relative_path(item.get("path"))
        member = f"{target_id}/{relative}"
        declared_member = item.get("member")
        if declared_member is not None and declared_member != member:
            raise HousekeepingError("迁移包 manifest 成员路径不一致")
        if member in seen_members:
            raise HousekeepingError(f"迁移包 manifest 重复声明成员: {member}")
        seen_members.add(member)
        size = item.get("size")
        if isinstance(size, bool) or not isinstance(size, int) or size < 0:
            raise HousekeepingError("迁移包 manifest 文件大小无效")
        mtime = item.get("mtime")
        if (
            isinstance(mtime, bool)
            or not isinstance(mtime, (int, float))
        ):
            raise HousekeepingError("迁移包 manifest 修改时间无效")
        sha256 = item.get("sha256")
        if not isinstance(sha256, str) or not _SHA256_PATTERN.fullmatch(sha256):
            raise HousekeepingError("迁移包 manifest 文件摘要无效")
        session_id = item.get("session_id")
        if session_id is None:
            session_id = ""
        if not isinstance(session_id, str):
            raise HousekeepingError("迁移包 manifest 会话 ID 无效")
        project = item.get("project")
        if project is None:
            project = _UNKNOWN_PROJECT
        if not isinstance(project, str):
            raise HousekeepingError("迁移包 manifest 项目无效")
        kind = item.get("kind")
        if kind is None:
            kind = "session"
        if kind not in {"session", "dsh-projcache"}:
            raise HousekeepingError("迁移包 manifest 文件类型无效")
        target = targets[target_id]
        _validate_bundle_file_path(
            product=str(target["product"]),
            kind=str(kind),
            relative=relative,
            session_id=session_id,
        )
        entries.append(
            {
                "target": target_id,
                "product": target["product"],
                "label": target["label"],
                "source_home": target["home"],
                "path": relative,
                "member": member,
                "kind": kind,
                "size": size,
                "mtime": float(mtime),
                "sha256": sha256,
                "session_id": session_id,
                "project": project,
            }
        )
    return targets, entries


def _validate_bundle_file_path(
    *,
    product: str,
    kind: str,
    relative: str,
    session_id: str,
) -> None:
    """按产品与类型核对相对路径，防止解压写出会话目录之外的文件。"""

    if kind == "dsh-projcache":
        if product != "dsh":
            raise HousekeepingError(
                f"迁移包文件类型与 Agent 不符: {kind} / {product}"
            )
        if not _is_dsh_projcache_path(relative, session_id):
            raise HousekeepingError(
                f"迁移包包含不安全的 DSH 缓存路径: {relative}"
            )
        return
    if not _is_session_path(product, relative):
        raise HousekeepingError(
            f"迁移包包含非会话文件或不安全的路径: {relative}"
        )


def _is_dsh_projcache_path(relative: str, session_id: str) -> bool:
    parts = relative.split("/")
    if len(parts) != 4:
        return False
    if parts[:3] != ["storages", "session_projcache", "sessions"]:
        return False
    if not session_id:
        return False
    return parts[3] == f"{session_id}.json"


def _is_session_path(product: str, relative: str) -> bool:
    spec = _SESSION_SPECS.get(product)
    if spec is None:
        return False
    parts = tuple(relative.split("/"))
    if spec.sessions_dir:
        dir_parts = tuple(spec.sessions_dir.split("/"))
        if len(parts) <= len(dir_parts) or parts[: len(dir_parts)] != dir_parts:
            return False
        remainder = parts[len(dir_parts) :]
    else:
        remainder = parts
    if not _match_glob_parts(remainder, tuple(spec.pattern.split("/"))):
        return False
    if product in {"gemini", "qwen"}:
        if PurePosixPath(relative).suffix not in _CHAT_SUFFIXES:
            return False
    return True


def _match_glob_parts(
    parts: tuple[str, ...],
    pattern_parts: tuple[str, ...],
) -> bool:
    """按路径段匹配 glob，``**`` 匹配零个或多个完整目录段。"""

    if not pattern_parts:
        return not parts
    head = pattern_parts[0]
    tail = pattern_parts[1:]
    if head == "**":
        for index in range(len(parts) + 1):
            if _match_glob_parts(parts[index:], tail):
                return True
        return False
    if not parts:
        return False
    if not fnmatch.fnmatchcase(parts[0], head):
        return False
    return _match_glob_parts(parts[1:], tail)


def _validate_relative_path(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise HousekeepingError("迁移包包含非法路径")
    if "\x00" in value or "\\" in value or value.startswith("/"):
        raise HousekeepingError(f"迁移包包含不安全的路径: {value}")
    if len(value) >= 2 and value[1] == ":":
        raise HousekeepingError(f"迁移包包含不安全的路径: {value}")
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise HousekeepingError(f"迁移包包含不安全的路径: {value}")
    pure = PurePosixPath(value)
    if pure.is_absolute() or any(part == ".." for part in pure.parts):
        raise HousekeepingError(f"迁移包包含不安全的路径: {value}")
    return pure.as_posix()


def _read_bundle_manifest(path: Path) -> dict[str, Any] | None:
    try:
        with tarfile.open(path, "r:gz") as handle:
            for member in handle:
                if member.name != _MANIFEST_NAME:
                    continue
                if not member.isfile():
                    return None
                if member.size > _MAX_MANIFEST_BYTES:
                    return None
                source = handle.extractfile(member)
                if source is None:
                    return None
                with source:
                    raw = source.read(_MAX_MANIFEST_BYTES + 1)
                if len(raw) > _MAX_MANIFEST_BYTES:
                    return None
                loaded = json.loads(raw.decode("utf-8"))
                if (
                    isinstance(loaded, dict)
                    and loaded.get("format") == BUNDLE_FORMAT
                    and loaded.get("format_version") == BUNDLE_FORMAT_VERSION
                ):
                    return loaded
                return None
    except (
        OSError,
        tarfile.TarError,
        EOFError,
        UnicodeDecodeError,
        json.JSONDecodeError,
    ):
        return None
    return None


# ---------------------------------------------------------------- 解压


def _map_bundle_targets(
    monitor: HousekeepingMonitor,
    targets: Mapping[str, Mapping[str, Any]],
) -> tuple[dict[str, AuditTarget | None], dict[str, str]]:
    # 中文注释：映射必须用未经存在性过滤的 _targets，这样新电脑上还没创建
    # 目录的目标也能按产品/label 对上。
    local_targets = list(monitor._targets)
    mapping: dict[str, AuditTarget | None] = {}
    reasons: dict[str, str] = {}
    for target_id, source in targets.items():
        product = str(source["product"])
        label = str(source["label"])
        candidates = [
            target for target in local_targets if target.product == product
        ]
        if not candidates:
            mapping[target_id] = None
            reasons[target_id] = "本机没有对应目标"
            continue
        if len(candidates) == 1:
            mapping[target_id] = candidates[0]
            continue
        matched = [target for target in candidates if target.label == label]
        if len(matched) == 1:
            mapping[target_id] = matched[0]
            continue
        mapping[target_id] = None
        reasons[target_id] = "同产品有多个目标，无法按 label 区分"
    return mapping, reasons


def _destination_path(home: Path, relative: str) -> Path:
    return home.joinpath(*relative.split("/"))


def _read_active(
    monitor: HousekeepingMonitor,
    message: str,
) -> set[str]:
    try:
        return monitor.active_paths()
    except Exception as error:  # noqa: BLE001 - 名单不可用时放弃写入
        raise HousekeepingError(message) from error


def _preview_entries(
    entries: Sequence[Mapping[str, Any]],
    mapping: Mapping[str, AuditTarget | None],
    active: set[str],
) -> dict[str, int]:
    importable = 0
    importable_bytes = 0
    existing = 0
    active_count = 0
    unmapped = 0
    for entry in entries:
        local = mapping.get(str(entry["target"]))
        if local is None:
            unmapped += 1
            continue
        destination = _destination_path(local.path, str(entry["path"]))
        if _path_is_protected(destination, active):
            active_count += 1
        elif os.path.lexists(destination):
            existing += 1
        else:
            importable += 1
            importable_bytes += int(entry["size"])
    return {
        "importable": importable,
        "importable_bytes": importable_bytes,
        "existing": existing,
        "active": active_count,
        "unmapped": unmapped,
    }


def _session_count(entries: Sequence[Mapping[str, Any]]) -> int:
    return len(
        {
            (
                str(entry["target"]),
                str(entry["session_id"] or entry["member"]),
            )
            for entry in entries
        }
    )


def _summarize_unmapped(
    targets: Mapping[str, Mapping[str, Any]],
    entries: Sequence[Mapping[str, Any]],
    mapping: Mapping[str, AuditTarget | None],
    reasons: Mapping[str, str],
) -> list[dict[str, Any]]:
    buckets: dict[str, dict[str, Any]] = {}
    for entry in entries:
        target_id = str(entry["target"])
        if mapping.get(target_id) is not None:
            continue
        target = targets[target_id]
        product = str(target["product"])
        bucket = buckets.setdefault(
            product,
            {
                "product": product,
                "files": 0,
                "sessions": set(),
                "labels": set(),
                "reasons": set(),
            },
        )
        bucket["files"] += 1
        bucket["sessions"].add(
            str(entry["session_id"] or entry["member"])
        )
        bucket["labels"].add(str(target["label"]))
        bucket["reasons"].add(str(reasons.get(target_id) or "未映射"))
    return [
        {
            "product": product,
            "files": int(bucket["files"]),
            "sessions": len(bucket["sessions"]),
            "labels": sorted(bucket["labels"]),
            "reason": "；".join(sorted(bucket["reasons"])),
        }
        for product, bucket in sorted(buckets.items())
    ]


def _import_bundle_locked(
    monitor: HousekeepingMonitor,
    bundle_path: Path | str,
    *,
    progress: Callable[[dict[str, Any]], None] | None,
) -> dict[str, Any]:
    source = Path(bundle_path).expanduser()
    manifest, targets, entries = _load_and_validate_bundle(source)
    mapping, reasons = _map_bundle_targets(monitor, targets)
    active = _read_active(monitor, "无法读取活动会话名单；未解压任何文件")
    total = len(entries)
    total_bytes = sum(int(entry["size"]) for entry in entries)
    entries_by_member = {str(entry["member"]): entry for entry in entries}
    skipped: list[dict[str, str]] = []
    failed: list[dict[str, str]] = []
    imported = 0
    imported_bytes = 0
    existing = 0
    active_count = 0
    unmapped = 0
    imported_sessions: set[tuple[str, str]] = set()
    unmapped_buckets: dict[str, dict[str, Any]] = {}
    processed = 0
    processed_bytes = 0

    def advance(entry: Mapping[str, Any]) -> None:
        nonlocal processed, processed_bytes
        processed += 1
        processed_bytes += int(entry["size"])
        _report_progress(
            progress,
            phase="extract",
            done=processed,
            total=total,
            bytes_done=processed_bytes,
            total_bytes=total_bytes,
        )

    _report_progress(
        progress,
        phase="verify",
        done=0,
        total=total,
        bytes_done=0,
        total_bytes=total_bytes,
    )
    try:
        with tarfile.open(source, "r:gz") as handle:
            for member in handle:
                entry = entries_by_member.get(member.name)
                if entry is None:
                    continue
                local = mapping.get(str(entry["target"]))
                if local is None:
                    unmapped += 1
                    target = targets[str(entry["target"])]
                    bucket = unmapped_buckets.setdefault(
                        str(target["product"]),
                        {
                            "product": str(target["product"]),
                            "files": 0,
                            "sessions": set(),
                            "labels": set(),
                            "reasons": set(),
                        },
                    )
                    bucket["files"] += 1
                    bucket["sessions"].add(
                        str(entry["session_id"] or entry["member"])
                    )
                    bucket["labels"].add(str(target["label"]))
                    bucket["reasons"].add(
                        str(reasons.get(str(entry["target"])) or "未映射")
                    )
                    advance(entry)
                    continue
                destination = _destination_path(local.path, str(entry["path"]))
                if _path_is_protected(destination, active):
                    active_count += 1
                    skipped.append(
                        {"path": str(destination), "reason": "active"}
                    )
                    advance(entry)
                    continue
                if os.path.lexists(destination):
                    existing += 1
                    skipped.append(
                        {"path": str(destination), "reason": "exists"}
                    )
                    advance(entry)
                    continue
                try:
                    current_active = monitor.active_paths()
                    if _path_is_protected(destination, current_active):
                        active_count += 1
                        skipped.append(
                            {"path": str(destination), "reason": "active"}
                        )
                        advance(entry)
                        continue
                    outcome = _restore_member(
                        handle,
                        member,
                        destination,
                        root=local.path,
                    )
                except tarfile.TarError:
                    raise
                except Exception as error:  # noqa: BLE001 - 单文件失败不中断其余
                    failed.append(
                        {"path": str(destination), "error": str(error)}
                    )
                    advance(entry)
                    continue
                if outcome == "exists":
                    existing += 1
                    skipped.append(
                        {"path": str(destination), "reason": "exists"}
                    )
                else:
                    imported += 1
                    imported_bytes += int(entry["size"])
                    imported_sessions.add(
                        (
                            str(entry["target"]),
                            str(entry["session_id"] or entry["member"]),
                        )
                    )
                advance(entry)
    except HousekeepingError:
        raise
    except (OSError, tarfile.TarError, EOFError) as error:
        raise HousekeepingError(f"解压迁移包失败: {error}") from error
    finally:
        monitor._invalidate_sessions()
    unmapped_list = [
        {
            "product": product,
            "files": int(bucket["files"]),
            "sessions": len(bucket["sessions"]),
            "labels": sorted(bucket["labels"]),
            "reason": "；".join(sorted(bucket["reasons"])),
        }
        for product, bucket in sorted(unmapped_buckets.items())
    ]
    monitor.logger.info(
        "已解压迁移包 %s：导入 %d 个文件（共 %d 个，已存在 %d，活动 %d，未映射 %d，失败 %d）",
        source,
        imported,
        total,
        existing,
        active_count,
        unmapped,
        len(failed),
    )
    return {
        "action": "import",
        "bundle": str(source),
        "total": total,
        "total_sessions": _session_count(entries),
        "imported": imported,
        "restored": imported,
        "success": imported,
        "imported_bytes": imported_bytes,
        "bytes": total_bytes,
        "sessions": len(imported_sessions),
        "imported_sessions": len(imported_sessions),
        "skipped_existing": existing,
        "skipped_active": active_count,
        "skipped_unmapped": unmapped,
        "skipped": skipped,
        "unmapped": unmapped_list,
        "failed": failed,
        "manifest": manifest,
    }
