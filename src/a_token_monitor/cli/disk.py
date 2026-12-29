"""disk 子命令：统计 agent 数据目录占用，预览和执行会话归档清理。"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path
from typing import Any, Callable, Sequence

from ..housekeeping import (
    DEFAULT_SINGLE_WARN_GIB,
    DEFAULT_TOTAL_WARN_GIB,
    AuditTarget,
    CleanupCriteria,
    DiskThresholds,
    HousekeepingError,
    HousekeepingMonitor,
    default_sessions_root,
)
from ..multi_account import MultiAccountMonitor, external_active_session_paths
from ..monitor import MonitorConfig
from ..providers import home_providers
from ..traffic import format_bytes
from .common import (
    _accounts,
    _dump_json,
    _effective_scan_dirs,
    _format_alert_time,
)


def _housekeeping_targets(args: argparse.Namespace) -> tuple[AuditTarget, ...]:
    """根据 CLI 参数收集需要统计占用的 agent 数据目录。"""

    targets: list[AuditTarget] = []
    for account in _accounts(args):
        targets.append(
            AuditTarget(
                label=f"Codex ({account.name})",
                product="codex",
                path=account.home,
                sessions_root=account.home / "sessions",
            )
        )
    effective_dirs = _effective_scan_dirs(args)
    for spec in home_providers():
        for home in effective_dirs.homes(spec.key):
            targets.append(
                AuditTarget(
                    spec.display_name,
                    spec.product_id,
                    home,
                    sessions_root=default_sessions_root(spec.product_id, home),
                )
            )
    targets.append(
        AuditTarget("监控状态目录", "state", args.state_dir.expanduser())
    )
    return tuple(targets)


def _housekeeping_monitor(args: argparse.Namespace) -> HousekeepingMonitor:
    """构造命令行使用的磁盘/会话管家。"""

    state_dir = args.state_dir.expanduser()
    return HousekeepingMonitor(
        targets=_housekeeping_targets(args),
        thresholds=DiskThresholds.from_gb(
            single_warn_gb=getattr(
                args,
                "disk_warn_gb",
                DEFAULT_SINGLE_WARN_GIB,
            ),
            total_warn_gb=getattr(
                args,
                "disk_total_warn_gb",
                DEFAULT_TOTAL_WARN_GIB,
            ),
        ),
        archive_dir=state_dir / "archives",
        active_paths=_active_session_paths(args),
        logger=logging.getLogger(__name__),
    )


def _show_disk(args: argparse.Namespace) -> int:
    """输出 agent 数据目录占用、提醒和可归档/清理的会话预览。"""

    monitor = _housekeeping_monitor(args)
    report = monitor.refresh(force=True)
    preview = monitor.preview(
        CleanupCriteria(older_than_days=args.days)
    )
    if args.json:
        sys.stdout.write(
            f"{_dump_json({'report': report, 'preview': preview})}\n"
        )
        return 0
    totals = report["totals"]
    sys.stdout.write(
        f"agent 数据目录合计 {format_bytes(totals['bytes'])} / "
        f"{totals['files']} 个文件"
        f"（会话文件 {format_bytes(totals['session_bytes'])} / "
        f"{totals['session_files']} 个）· 归档目录 {report['archive_dir']}\n"
    )
    for entry in report["directories"]:
        sys.stdout.write(
            f"{entry['label']} | {entry['path']} | "
            f"{format_bytes(entry['bytes'])} / {entry['files']} 个文件 | "
            f"会话 {format_bytes(entry['session_bytes'])} / "
            f"{entry['session_files']} 个"
            f"{'' if entry['cleanable'] else ' | 仅统计，不在此处清理'}\n"
        )
        for child in entry["top_children"][: args.top]:
            sys.stdout.write(
                f"    ↳ {child['name']} {format_bytes(child['bytes'])}\n"
            )
    if report["reminders"]:
        for reminder in report["reminders"]:
            sys.stdout.write(
                f"[{reminder['level']}] {reminder['title']}：{reminder['detail']}\n"
            )
    else:
        sys.stdout.write("磁盘占用未超过提醒阈值。\n")
    sys.stdout.write(
        f"预览：{preview['count']} 个超过 {args.days} 天的会话文件可归档或清理，"
        f"约 {format_bytes(preview['bytes'])}"
        f"（跳过活动会话 {preview['skipped_active']} 个、过新 "
        f"{preview['skipped_recent']} 个）。\n"
    )
    sys.stdout.write(
        "执行：a-token-monitor sessions --archive --older-than "
        f"{args.days} --yes 或 sessions --clean --older-than {args.days} --yes\n"
    )
    return 0


def _session_housekeeping(args: argparse.Namespace) -> int:
    """执行会话归档、清理、恢复、迁移包打包或解压，并保证默认只预览。"""

    monitor = _housekeeping_monitor(args)
    if getattr(args, "export_all", False):
        return _export_all_bundle(args, monitor)
    if getattr(args, "import_bundle", None) is not None:
        return _import_bundle_command(args, monitor)
    if args.restore is not None:
        result = monitor.restore(args.restore, destination=args.to)
        if args.json:
            sys.stdout.write(
                f"{_dump_json(result)}\n"
            )
        else:
            sys.stdout.write(
                f"已从 {result['archive']} 恢复 {result['restored']} 个会话文件到 "
                f"{result['destination']}。\n"
            )
            skipped = result["skipped"]
            if skipped:
                existing = sum(
                    1 for item in skipped if item["reason"] == "exists"
                )
                active = sum(
                    1 for item in skipped if item["reason"] == "active"
                )
                sys.stdout.write(
                    f"跳过 {len(skipped)} 个（已存在 {existing} / 活动 {active}）。\n"
                )
                for item in skipped:
                    reason = "活动" if item["reason"] == "active" else "已存在"
                    sys.stdout.write(f"  - {item['path']}（{reason}）\n")
            failed = result["failed"]
            if failed:
                sys.stdout.write(f"失败 {len(failed)} 个。\n")
                for item in failed:
                    sys.stdout.write(
                        f"  - {item['path']}：{item['error']}\n"
                    )
        return 1 if result["failed"] else 0
    criteria = CleanupCriteria(
        older_than_days=args.older_than,
        min_bytes=int(args.min_size_mb * 1024 * 1024),
        paths=_resolve_session_paths(monitor, args.session_keys),
    )
    if args.archive and args.clean:
        raise ValueError("--archive 和 --clean 不能同时使用")
    if not args.archive and not args.clean:
        preview = monitor.preview(criteria)
        if args.json:
            sys.stdout.write(
                f"{json.dumps(preview, ensure_ascii=False, indent=2)}\n"
            )
        else:
            _print_cleanup_preview(preview, args.older_than)
        return 0
    if not args.yes:
        preview = monitor.preview(criteria)
        if args.json:
            sys.stdout.write(
                f"{json.dumps(preview, ensure_ascii=False, indent=2)}\n"
            )
            return 0
        _print_cleanup_preview(preview, args.older_than)
        sys.stdout.write(
            "以上只是预览；确认后重新执行并加上 --yes 才会真正"
            f"{'归档' if args.archive else '删除'}。\n"
        )
        return 0
    if args.archive:
        result = monitor.archive(criteria, confirm=True)
    else:
        result = monitor.clean(criteria, confirm=True)
    if args.json:
        sys.stdout.write(f"{_dump_json(result)}\n")
        return 0
    if result["count"] == 0:
        sys.stdout.write("没有符合条件的会话文件，未做任何改动。\n")
        return 0
    if result["action"] == "archive":
        sys.stdout.write(
            f"已归档并删除 {result['deleted']} 个会话文件"
            f"（计划 {result['count']} 个），"
            f"已删原文件 {format_bytes(result['deleted_bytes'])}，"
            f"归档 {format_bytes(result['archive_bytes'])}，"
            f"实际减少磁盘占用 {format_bytes(result['saved_bytes'])}。\n"
        )
        sys.stdout.write(
            f"归档文件 {result['archive']}，manifest {result['manifest']}。\n"
        )
        sys.stdout.write(
            f"恢复：a-token-monitor sessions --restore {result['archive']}\n"
        )
    else:
        sys.stdout.write(
            f"已清理：实际删除 {result['deleted']} 个会话文件"
            f"（计划 {result['count']} 个），"
            f"实际释放 {format_bytes(result['deleted_bytes'])}。\n"
        )
    if result["failed"]:
        sys.stdout.write(
            f"{len(result['failed'])} 个文件删除失败，已保留：\n"
        )
        for item in result["failed"]:
            sys.stdout.write(f"  - {item['path']}：{item['error']}\n")
    return 1 if result.get("failed") else 0


def _export_all_bundle(
    args: argparse.Namespace,
    monitor: HousekeepingMonitor,
) -> int:
    """默认预览全部项目打包；带 --yes 才生成迁移包。"""

    if not args.yes:
        preview = monitor.preview(CleanupCriteria(any_age=True))
        if args.json:
            sys.stdout.write(f"{_dump_json(preview)}\n")
            return 0
        sys.stdout.write(
            f"将打包全部项目的可处理会话：{preview['count']} 个文件"
            f"（{preview['sessions']} 个会话），约 "
            f"{format_bytes(int(preview['bytes']))}"
            f"（跳过活动 {preview['skipped_active']} 个、"
            f"10 分钟内写入 {preview['skipped_recent']} 个）。\n"
        )
        sys.stdout.write(
            "原文件会保留；包内包含完整对话，请妥善保管。\n"
        )
        sys.stdout.write(
            "以上只是预览；确认后重新执行并加上 --yes 才会生成迁移包。\n"
        )
        return 0
    result = monitor.export_bundle(confirm=True)
    if args.json:
        sys.stdout.write(f"{_dump_json(result)}\n")
        return 1 if result.get("failed") else 0
    if result["bundle"]:
        sys.stdout.write(
            f"已生成迁移包 {result['bundle']}："
            f"{result['sessions']} 个会话 / {result['count']} 个文件，"
            f"原始 {format_bytes(int(result['bytes']))}，"
            f"包大小 {format_bytes(int(result['archive_bytes']))}"
            f"（跳过活动 {result['skipped_active']} 个、过新 "
            f"{result['skipped_recent']} 个、打包期间变化 "
            f"{result['skipped_changed']} 个）。原文件未删除。\n"
        )
    else:
        sys.stdout.write(
            "没有可打包的会话文件，未生成迁移包"
            f"（跳过活动 {result['skipped_active']} 个、过新 "
            f"{result['skipped_recent']} 个、打包期间变化 "
            f"{result['skipped_changed']} 个）。\n"
        )
    for item in result.get("failed") or []:
        sys.stdout.write(f"  - {item['path']}：{item['error']}\n")
    return 1 if result.get("failed") else 0


def _import_bundle_command(
    args: argparse.Namespace,
    monitor: HousekeepingMonitor,
) -> int:
    """默认预览迁移包将写入的位置；带 --yes 才解压到本机目录。"""

    bundle = Path(args.import_bundle).expanduser()
    if not args.yes:
        preview = monitor.preview_import_bundle(bundle)
        if args.json:
            sys.stdout.write(f"{_dump_json(preview)}\n")
            return 0
        sys.stdout.write(
            f"迁移包预览：共 {preview['total']} 个文件"
            f"（{preview['sessions']} 个会话），约 "
            f"{format_bytes(int(preview['bytes']))}；可导入 "
            f"{preview['importable']} 个，已存在 "
            f"{preview['skipped_existing']} 个，活动中 "
            f"{preview['skipped_active']} 个，未映射 "
            f"{preview['skipped_unmapped']} 个。\n"
        )
        _print_unmapped_bundles(preview.get("unmapped") or [])
        sys.stdout.write(
            "以上只是预览；确认后重新执行并加上 --yes 才会解压到本机各 Agent 目录。\n"
        )
        return 0
    result = monitor.import_bundle(bundle, confirm=True)
    if args.json:
        sys.stdout.write(f"{_dump_json(result)}\n")
        return 1 if result.get("failed") else 0
    sys.stdout.write(
        f"已解压迁移包 {Path(result['bundle']).name}：成功 "
        f"{result['imported']} 个文件"
        f"（{format_bytes(int(result['imported_bytes']))}），已存在 "
        f"{result['skipped_existing']} 个，活动中 "
        f"{result['skipped_active']} 个，未映射 "
        f"{result['skipped_unmapped']} 个，失败 "
        f"{len(result['failed'])} 个。\n"
    )
    _print_unmapped_bundles(result.get("unmapped") or [])
    for item in result.get("failed") or []:
        sys.stdout.write(f"  - {item['path']}：{item['error']}\n")
    return 1 if result.get("failed") else 0


def _print_unmapped_bundles(items: Sequence[dict[str, Any]]) -> None:
    for item in items:
        labels = "、".join(item.get("labels") or []) or str(item.get("product") or "")
        sys.stdout.write(
            f"  未映射 {labels}（{item.get('product', '')}）："
            f"{item.get('files', 0)} 个文件 / {item.get('sessions', 0)} 个会话"
            f"（{item.get('reason', '')}）\n"
        )


def _resolve_session_paths(
    monitor: HousekeepingMonitor,
    keys: Sequence[str] | None,
) -> tuple[str, ...]:
    """把 --session 的会话 ID 或路径解析成可归档的 JSONL 路径。

    只有完全没传 ``--session``（``keys is None``）时才返回空元组，后续才能
    按天数批量选取。显式空值、找不到或同一 ID 对应多个目录都会拒绝，避免
    误把范围扩大成全部过期会话。
    """

    if keys is None:
        return ()
    if not keys:
        raise HousekeepingError("--session 不能为空")
    sessions = monitor.sessions()
    by_path = {str(item.path): item for item in sessions}
    by_id: dict[str, set[str]] = {}
    by_group: dict[str, list[str]] = {}
    for item in sessions:
        by_id.setdefault(item.session_id, set()).add(item.session_key)
        by_group.setdefault(item.session_key, []).append(str(item.path))
    resolved: list[str] = []
    seen: set[str] = set()
    for index, key in enumerate(keys, start=1):
        text = str(key).strip()
        if not text:
            raise HousekeepingError(
                f"第 {index} 个 --session 是空值；这样会扩大清理范围，已拒绝"
            )
        candidate = str(Path(text).expanduser())
        if candidate in by_path:
            groups = {by_path[candidate].session_key}
        else:
            groups = by_id.get(text) or by_id.get(Path(text).stem) or set()
        if not groups:
            raise HousekeepingError(
                f"找不到会话 {text}；可用 a-token-monitor sessions --all 查看会话 ID"
            )
        if len(groups) > 1:
            listed = "、".join(
                path for group in sorted(groups) for path in by_group.get(group, ())
            )
            raise HousekeepingError(
                f"会话 ID {text} 匹配到 {len(groups)} 个会话：{listed}。"
                "请改用完整 JSONL 路径。"
            )
        # 中文注释：一个会话由多个文件组成时，选中任一成员即处理整组；
        # 同组路径去重后一起交给 CleanupCriteria。
        for path in by_group.get(next(iter(groups)), ()):
            if path in seen:
                continue
            seen.add(path)
            resolved.append(path)
    return tuple(resolved)


def _print_cleanup_preview(preview: dict[str, object], days: int) -> None:
    """打印一次归档/清理预览。"""

    criteria = preview.get("criteria") or {}
    scope = (
        "指定的会话"
        if criteria.get("paths")
        else f"超过 {days} 天的会话文件"
    )
    sys.stdout.write(
        f"将处理 {preview['count']} 个{scope}"
        f"（{preview.get('sessions', preview['count'])} 个会话），"
        f"约 {format_bytes(int(preview['bytes']))}"
        f"（跳过活动会话 {preview['skipped_active']} 个、过新 "
        f"{preview['skipped_recent']} 个、小于下限 {preview['skipped_small']} 个）。\n"
    )
    for item in preview.get("unmatched") or []:
        sys.stdout.write(f"  跳过无法匹配的会话：{item}\n")
    for item in list(preview.get("files") or [])[:20]:
        sys.stdout.write(
            f"  {_format_alert_time(float(item['modified_at']))} | "
            f"{item['session_id']} | {format_bytes(int(item['size']))} | "
            f"{item['path']}\n"
        )
    if preview.get("truncated"):
        sys.stdout.write("  …（仅显示前 20 个）\n")


def _active_session_paths(
    args: argparse.Namespace,
) -> "Callable[[], set[str]]":
    """返回读取活动会话 JSONL 路径的回调，用于保护正在运行的会话。

    中文注释：监控器和扫描目录只在第一次调用时构造并缓存；之后每次调用
    仍重新查询注册表和外部进程，保证拿到的是最新的活动状态。
    """

    cache: dict[str, Any] = {}

    def collect() -> set[str]:
        if "monitor" not in cache:
            effective_dirs = _effective_scan_dirs(args)
            homes = effective_dirs.provider_homes()
            cache["monitor"] = MultiAccountMonitor(
                accounts=_accounts(args),
                state_dir=args.state_dir,
                config=MonitorConfig(auto_resume=False),
                homes=homes,
            )
            cache["homes"] = homes
        monitor: MultiAccountMonitor = cache["monitor"]
        paths: set[str] = set()
        for item in monitor.account_monitors:
            for session in item.registry.list_sessions(active_only=True):
                if session.pids and session.jsonl_path:
                    paths.add(str(Path(session.jsonl_path)))
        paths.update(external_active_session_paths(homes=cache["homes"]))
        return paths

    return collect
