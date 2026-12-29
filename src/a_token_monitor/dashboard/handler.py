"""Dashboard HTTP 请求处理器。"""

from __future__ import annotations

import ipaddress
import json
import logging
from dataclasses import dataclass, field
import time
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import Lock, Thread
from typing import Any, Callable, ClassVar, Mapping
from urllib.parse import parse_qs, urlsplit

from .. import __version__
from ..agents import product_label
from ..alerts import (
    AlertStoreError,
    TrafficAlertStore,
)
from ..alert_context import configured_alert_context_roots, load_alert_context
from ..discovery import default_session_root
from ..i18n import localize_payload, resolve_language
from ..housekeeping import (
    CleanupCriteria,
    HousekeepingError,
    HousekeepingMonitor,
)
from ..health import HealthTracker, sanitize_error
from ..packages import clean_release_entries, scan_release_leftovers
from ..providers import ProviderHomes, clear_quota_caches, home_keys
from ..content_access import ContentAccessController, ContentAccessError
from ..redact.control import RedactControlError, RedactController
from ..registry import RegistryError
from ..provider_quota_baseline import ProviderQuotaBaselineStore
from ..quota_compare import _account_key, _prepare_accounts, build_quota_compare
from ..quota_cycles import QuotaCycleError, QuotaCycleStore, normalize_period
from ..subscription_pricing import (
    SubscriptionPriceError,
    save_override,
    snapshot as subscription_snapshot,
)
from ..banked_resets import (
    BankedResetError,
    add_reset as add_banked_reset,
    load_entries as load_banked_resets,
    remove_reset as remove_banked_reset,
    snapshot as banked_resets_snapshot,
    summarize as summarize_banked_resets,
)
from ..local_time import current_timezone_info, to_local
from ..timezone_settings import (
    TimezoneSettingsError,
    apply_saved_timezone,
    load_timezone,
    save_timezone,
)
from ..retention import HistoryDataManager, RetentionController, RetentionError
from ..scan_dirs import PROVIDER_SPECS, ScanDirsController, ScanDirsError
from ..speed import SpeedTracker
from ..traffic import TrafficMonitor, empty_traffic_snapshot
from ..updates import UpdateChecker
from ..project_usage import ProjectUsageError, ProjectUsageManager
from ..prompts import PromptIndexer, content_disabled_payload, indexer_unavailable_payload
from ..usage import (
    SessionSwitchThresholds,
    UsageAggregator,
)
from .assets import (
    _DASHBOARD_HTML,
    _LANGUAGE_COOKIE_NAME,
    _SETTINGS_HTML,
    _localize_page,
)
from .favicon import (
    _FAVICON_CACHE_SECONDS,
    favicon_response,
)
from .payloads import (
    _MAX_REQUEST_BYTES,
    _alert_query_from_url,
    _apply_alert_action,
    _archive_path_for,
    _bounded_int,
    _healthz_payload,
    _history_get_payload,
    _housekeeping_arguments,
    _insights_window,
    _readyz_payload,
    _prompt_search_arguments,
    _usage_search_arguments,
    empty_alert_history_payload,
    empty_housekeeping_payload,
)
from .state import (
    _AccountSet,
    _RecentFileCache,
    _attach_session_advice,
    _attach_session_archive,
    _housekeeping_summary,
    _usage_index_summary,
    SPEED_KEYS_FIELD,
    apply_live_speed,
    build_multi_dashboard_state,
)


# 中文注释：请求体最多读这么多字节（正常请求上限是 64 KiB，这里留足余量）。
# 超过硬上限的部分不再读取，避免异常的超大 body 把内存或线程占满。
_BODY_DRAIN_LIMIT = 8 * 1024 * 1024

# 中文注释：/api/state 慢速部分（账号、额度、会话汇总等）的缓存秒数。取两倍多的
# 5 秒轮询间隔，单页轮询时每 12 秒才重建一次；速度、流量、健康、告警数、时区、
# 更新状态不进缓存，每次请求都重新生成。写接口、``fresh=1`` 和目录热更新会让它失效。
# TTL 过期时先返回旧数据并在后台重建，避免额度网络超时拖垮前端 15 秒轮询。
# 没有缓存、revision 变化、写接口脏标记、``force`` / ``bypass_cache`` 仍同步重建。
_STATE_CACHE_TTL_SECONDS = 12
# 中文注释：后台重建失败后，短暂推迟下一次 TTL 刷新，避免错误循环打满额度接口。
_STATE_REFRESH_BACKOFF_SECONDS = 5

# 中文注释：Dashboard 功能页共用同一份 HTML，由前端按路径只显示对应区块。
# 带别名的路径兼容旧书签（#alert-history、/accounts）和截图脚本用过的名字。
# /accounts 仍 200，前端把它当成总览（账号卡片挂在 KPI 下方）。
_DASHBOARD_PAGE_PATHS: tuple[str, ...] = (
    "/",
    "/accounts",
    "/traffic",
    "/usage",
    "/insights",
    "/quota-compare",
    "/alerts",
    "/search",
    "/disk",
    "/alert-history",
    "/usage-search",
    "/prompts",
    "/prompt-search",
    "/housekeeping",
)


@dataclass
class _DashboardContext:
    """请求处理器共享的依赖与状态缓存；一个 Dashboard 服务对应一个实例。

    注册表与账号元数据经由 accounts 容器读取，DashboardServer 可以在运行中
    热替换账号集合而无需重启 HTTP 服务。
    """

    accounts: _AccountSet
    logger: logging.Logger
    usage_aggregator: UsageAggregator | None = None
    prompt_indexer: PromptIndexer | None = None
    budget_usd: float | None = None
    alert_context_content: bool = False
    content_access: ContentAccessController | None = None
    content_enabled_fn: Callable[[], bool] | None = None
    prompt_indexer_fn: Callable[[], PromptIndexer | None] | None = None
    traffic_monitor: TrafficMonitor | None = None
    alert_store: TrafficAlertStore | None = None
    housekeeping: HousekeepingMonitor | None = None
    project_usage: ProjectUsageManager | None = None
    updates: UpdateChecker | None = None
    # 中文注释：实时速度采样器要跨请求保留，才能对新增字节算增量。
    speed: SpeedTracker = field(default_factory=SpeedTracker)
    # 中文注释：会话文件发现按 30 秒缓存，避免每 5 秒刷新都 glob 每个 provider 目录。
    recent_files: _RecentFileCache = field(
        default_factory=_RecentFileCache, repr=False
    )
    # 中文注释：版本/安装残留默认只报告；打开后才接受清理请求（见 packages 模块）。
    allow_package_cleanup: bool = False
    thresholds_in_use: SessionSwitchThresholds = field(
        default_factory=SessionSwitchThresholds
    )
    scan_dirs: ScanDirsController | None = None
    health: HealthTracker | None = None
    history: HistoryDataManager | None = None
    retention: RetentionController | None = None
    redact: RedactController | None = None
    quota_baselines: ProviderQuotaBaselineStore | None = None
    quota_cycles: QuotaCycleStore | None = None
    state_dir: Path | None = None
    usage_index: Path | None = None
    writes_enabled: bool = False
    state_cache_lock: Lock = field(default_factory=Lock, repr=False)
    state_build_lock: Lock = field(default_factory=Lock, repr=False)
    state_cache: dict[str, Any] = field(default_factory=dict, repr=False)
    state_refresh_thread: Thread | None = field(default=None, repr=False)
    packages_lock: Lock = field(default_factory=Lock, repr=False)
    packages_cache: dict[str, Any] = field(default_factory=dict, repr=False)

    def content_enabled(self) -> bool:
        """本次请求是否应返回提问原文和告警内容摘要。"""

        if self.content_enabled_fn is not None:
            return bool(self.content_enabled_fn())
        return self.alert_context_content

    def current_prompt_indexer(self) -> PromptIndexer | None:
        """本次请求使用的提问索引器；开关关闭时为 None。"""

        if self.prompt_indexer_fn is not None:
            return self.prompt_indexer_fn()
        return self.prompt_indexer

    def package_report(self, *, refresh: bool = False) -> dict[str, Any]:
        """版本/安装残留报告；扫描走 10 秒缓存，避免连点刷新反复遍历磁盘。"""

        if self.housekeeping is None:
            return {
                "available": False,
                "cleanup_enabled": self.allow_package_cleanup,
                "report": None,
            }
        moment = time.monotonic()
        with self.packages_lock:
            cached = self.packages_cache.get("payload")
            expires = self.packages_cache.get("expires", 0.0)
        if not refresh and cached is not None and moment < expires:
            return cached
        report = scan_release_leftovers(self.housekeeping.targets)
        payload = {
            "available": True,
            "cleanup_enabled": self.allow_package_cleanup,
            "report": report,
        }
        with self.packages_lock:
            self.packages_cache.update(expires=time.monotonic() + 10, payload=payload)
        return payload

    def alert_stats(self) -> dict[str, Any]:
        """返回落盘告警的统计；数据库不可用时降级为空统计。"""

        if self.alert_store is None:
            return {
                "available": False,
                "total": 0,
                "unread": 0,
                "danger": 0,
                "warn": 0,
                "last_alert_at": None,
            }
        try:
            return {"available": True, **self.alert_store.stats()}
        except AlertStoreError:
            self.logger.exception("Dashboard 读取告警统计失败")
            return {
                "available": False,
                "total": 0,
                "unread": 0,
                "danger": 0,
                "warn": 0,
                "last_alert_at": None,
            }

    def invalidate_state_cache(self) -> None:
        """让下一次 ``state_payload`` 同步重新构建；不清额度网络缓存。"""

        with self.state_cache_lock:
            self.state_cache["expires"] = 0
            self.state_cache["dirty"] = True
            self.state_cache["generation"] = (
                int(self.state_cache.get("generation") or 0) + 1
            )

    def state_payload(
        self, *, force: bool = False, bypass_cache: bool = False
    ) -> dict[str, Any]:
        """返回状态快照；``force`` 跳过缓存并清额度缓存。

        状态分两部分：
        - 慢速部分（账号、额度、会话及其建议/归档、磁盘与用量索引摘要、重置卡）
          构建开销大，缓存 ``_STATE_CACHE_TTL_SECONDS`` 秒；同一时刻只允许一个
          重建（``state_build_lock``），并发请求合并到这一次；
        - 实时部分（速度、流量、健康、告警统计、更新状态、时区、``updated_at``）
          每次请求都基于缓存的慢速部分重新生成。

        返回的是新 dict（顶层和每个账号都浅拷贝过），调用方修改它不会影响缓存。
        ``bypass_cache`` 只跳过缓存、不清额度缓存，构建结果照常写回。

        目录热更新、写接口会打脏标记，下一次请求同步重建。TTL 过期且已有缓存时
        先返回旧数据，再在后台线程重建，避免额度网络超时阻塞轮询。``force`` /
        ``fresh=1`` 仍同步等待最新结果。拷贝 payload 和速度采样持有
        ``state_cache_lock``，网络请求期间不持有这把锁。
        """

        registries, metadata, homes, revision = self.accounts.configuration()
        with self.state_cache_lock:
            need_sync = (
                force
                or bypass_cache
                or self.state_cache.get("payload") is None
                or self.state_cache.get("revision") != revision
                or bool(self.state_cache.get("dirty"))
            )
            ttl_expired = (
                not need_sync
                and time.monotonic() >= float(self.state_cache.get("expires") or 0)
            )
        if need_sync:
            self._rebuild_state_base(
                registries,
                metadata,
                homes,
                revision,
                force=force,
                bypass_cache=bypass_cache,
            )
        elif ttl_expired:
            self._spawn_state_refresh(registries, metadata, homes, revision)
        with self.state_cache_lock:
            return self._snapshot_from_cache(homes)

    def _snapshot_from_cache(self, homes: Any) -> dict[str, Any]:
        """基于缓存的慢速部分生成完整快照；调用方必须持有 ``state_cache_lock``。"""

        base: dict[str, Any] = self.state_cache["payload"]
        state = dict(base)
        accounts = base.get("accounts")
        if isinstance(accounts, list):
            # 中文注释：速度会写进账号 dict，必须拷贝，不能污染缓存。
            state["accounts"] = [
                dict(item) if isinstance(item, dict) else item for item in accounts
            ]
        self._attach_live_state(state)
        apply_live_speed(
            state,
            speed=self.speed,
            homes=homes,
            recent_files=self.recent_files,
            accounts_by_home=self.state_cache.get("speed_keys"),
        )
        return state

    def _cache_is_fresh(self, revision: Any) -> bool:
        """慢速缓存是否仍可直接使用；调用方必须持有 ``state_cache_lock``。"""

        return (
            self.state_cache.get("payload") is not None
            and self.state_cache.get("revision") == revision
            and not self.state_cache.get("dirty")
            and time.monotonic() < float(self.state_cache.get("expires") or 0)
        )

    def _spawn_state_refresh(
        self,
        registries: Any,
        metadata: Any,
        homes: Any,
        revision: Any,
    ) -> Thread | None:
        """TTL 过期后启动单个后台重建；已有重建在跑时直接返回该线程。"""

        with self.state_cache_lock:
            existing = self.state_refresh_thread
            if self.state_cache.get("refreshing") or (
                existing is not None and existing.is_alive()
            ):
                return existing
            thread = Thread(
                target=self._refresh_state_base_in_background,
                args=(registries, metadata, homes, revision),
                name="a-token-monitor-state-refresh",
                daemon=True,
            )
            self.state_refresh_thread = thread
            self.state_cache["refreshing"] = True
        thread.start()
        return thread

    def _refresh_state_base_in_background(
        self,
        registries: Any,
        metadata: Any,
        homes: Any,
        revision: Any,
    ) -> None:
        """后台重建慢速状态；失败时保留旧缓存并短暂退避。"""

        try:
            self._rebuild_state_base(
                registries,
                metadata,
                homes,
                revision,
                force=False,
                bypass_cache=False,
            )
        except Exception:  # noqa: BLE001 - 后台失败不能打断轮询，保留旧快照
            self.logger.exception("Dashboard 后台重建状态失败")
            with self.state_cache_lock:
                self.state_cache["expires"] = (
                    time.monotonic() + _STATE_REFRESH_BACKOFF_SECONDS
                )
        finally:
            with self.state_cache_lock:
                self.state_cache["refreshing"] = False

    def _rebuild_state_base(
        self,
        registries: Any,
        metadata: Any,
        homes: Any,
        revision: Any,
        *,
        force: bool,
        bypass_cache: bool = False,
    ) -> None:
        """重建状态的慢速部分并写入缓存。

        同一时刻只允许一个重建。网络请求期间不持有 ``state_cache_lock``；
        算完后再在锁内替换 payload。调用方不必持有任何锁。
        """

        with self.state_build_lock:
            with self.state_cache_lock:
                generation = int(self.state_cache.get("generation") or 0)
                if (
                    not force
                    and not bypass_cache
                    and self._cache_is_fresh(revision)
                ):
                    return
            if force:
                clear_quota_caches()
            state = build_multi_dashboard_state(
                registries,
                account_metadata=metadata,
                homes=homes,
                budget_usd=self.budget_usd,
                health=self.health,
                recent_files=self.recent_files,
                quota_baselines=self.quota_baselines,
                sample_speed=False,
            )
            # 中文注释：补采速度要用的归组键单独缓存，不能留在会发给前端的 payload 里。
            speed_keys = state.pop(SPEED_KEYS_FIELD, None)
            _attach_session_advice(state, self.usage_aggregator, self.thresholds_in_use)
            _attach_session_archive(state, self.housekeeping)
            state["housekeeping"] = _housekeeping_summary(self.housekeeping)
            state["usage_index"] = _usage_index_summary(self.usage_aggregator)
            self._attach_banked_resets(state)
            # 中文注释：TTL 从构建完成后计算。重建期间若有写接口打脏标记，
            # 保留 dirty，让下一次请求再同步重建，避免用过期快照清掉脏标记。
            with self.state_cache_lock:
                current_generation = int(self.state_cache.get("generation") or 0)
                self.state_cache.update(
                    revision=revision,
                    expires=time.monotonic() + _STATE_CACHE_TTL_SECONDS,
                    payload=state,
                    speed_keys=speed_keys if isinstance(speed_keys, dict) else {},
                    dirty=current_generation != generation,
                )

    def _attach_live_state(self, state: dict[str, Any]) -> None:
        """填入每次请求都要最新的字段（速度另由 ``apply_live_speed`` 采样）。"""

        state["updated_at"] = time.time()
        state["traffic"] = (
            self.traffic_monitor.latest()
            if self.traffic_monitor is not None
            else empty_traffic_snapshot()
        ).to_dict()
        state["health"] = self.health.snapshot() if self.health is not None else None
        state["alert_history"] = self.alert_stats()
        state["update"] = self.updates.snapshot() if self.updates is not None else None
        # 中文注释：当前生效的时区（手动设置优先），前端按它格式化时间。
        state["timezone"] = current_timezone_info()

    def _attach_banked_resets(self, state: dict[str, Any]) -> None:
        """给每个账号挂上重置卡摘要和明细；读取失败只记日志，不影响整个状态。"""

        writable = bool(self.writes_enabled and self.state_dir is not None)
        state["banked_resets_writable"] = writable
        accounts = state.get("accounts")
        if not isinstance(accounts, list):
            return
        entries: dict[tuple[str, str], list[dict[str, object]]] = {}
        if self.state_dir is not None:
            try:
                entries = load_banked_resets(self.state_dir)
            except BankedResetError:
                self.logger.exception("读取重置卡摘要失败")
        # 中文注释：过期时间精确到分钟，判断「今天是否已过期」要用当前时刻，
        # 不能只看日期——当天 09:00 到期的卡在 10:00 就已经过期了。
        now = to_local(time.time())
        today = now.date()
        now_naive = now.replace(tzinfo=None)
        for account in accounts:
            if not isinstance(account, dict):
                continue
            product = str(account.get("product") or "codex")
            account_key = _account_key(account)
            if not account_key:
                continue
            items = entries.get((product, account_key), [])
            public_items = [
                {
                    "id": str(item.get("id") or ""),
                    "expires_at": str(item.get("expires_at") or ""),
                    "note": str(item.get("note") or ""),
                }
                for item in items
                if isinstance(item, Mapping)
            ]
            account["banked_reset_key"] = {
                "product": product,
                "account_key": account_key,
            }
            account["banked_reset_items"] = public_items
            account["banked_resets"] = summarize_banked_resets(
                items, today, now=now_naive
            )
            auto = _auto_banked_resets(account, product)
            if auto is not None:
                account["banked_resets_auto"] = auto


def _auto_reset_batches(raw: object) -> list[dict[str, object]]:
    """解析 ``reset_credits_batches``；格式不对时当作空列表。"""

    if not isinstance(raw, str) or not raw.strip():
        return []
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return []
    if not isinstance(loaded, list):
        return []

    def local_text(value: object) -> tuple[str | None, float | None]:
        if value is None or isinstance(value, bool):
            return None, None
        try:
            stamp = float(value)  # type: ignore[arg-type]
            return to_local(stamp).strftime("%Y-%m-%d %H:%M"), stamp
        except (TypeError, ValueError, OverflowError, OSError):
            return None, None

    batches: list[dict[str, object]] = []
    for item in loaded:
        if not isinstance(item, Mapping):
            continue
        starts_at, starts_ts = local_text(item.get("starts_at"))
        ends_at, ends_ts = local_text(item.get("ends_at"))
        if starts_ts is None and ends_ts is None:
            continue
        try:
            count = int(item.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        batches.append(
            {
                "count": count,
                "starts_at": starts_at,
                "ends_at": ends_at,
                "starts_ts": starts_ts,
                "ends_ts": ends_ts,
            }
        )
    return batches


def _auto_banked_resets(
    account: Mapping[str, Any],
    product: str,
) -> dict[str, object] | None:
    """从额度 metadata 组装 CLI 自动读取的重置卡；没有字段就返回 None。

    服务端标明不可读取时 ``count`` 为 None，并带上 ``unavailable_reason``。
    """

    quota = account.get("quota")
    if not isinstance(quota, Mapping):
        return None
    metadata = quota.get("metadata")
    if not isinstance(metadata, Mapping):
        return None
    if "reset_credits_available" not in metadata:
        reason = metadata.get("reset_credits_unavailable_reason")
        if not isinstance(reason, str) or not reason.strip():
            return None
        return {
            "count": None,
            "unavailable_reason": reason.strip(),
            "source": product_label(product),
        }
    try:
        count = int(float(str(metadata.get("reset_credits_available")).strip()))
    except (TypeError, ValueError, OverflowError):
        return None
    if count < 0:
        return None
    nearest: str | None = None
    nearest_ts: float | None = None
    raw_expires = metadata.get("reset_credits_nearest_expires_at")
    if raw_expires not in (None, ""):
        try:
            nearest_ts = float(str(raw_expires).strip())
        except (TypeError, ValueError, OverflowError):
            nearest_ts = None
        if nearest_ts is not None:
            # 中文注释：自动读到的到期时间是秒级时间戳，按当前生效的时区显示到分钟。
            nearest = to_local(nearest_ts).strftime("%Y-%m-%d %H:%M")
    return {
        "count": count,
        "nearest_expires_at": nearest,
        "nearest_expires_ts": nearest_ts,
        "batches": _auto_reset_batches(metadata.get("reset_credits_batches")),
        "source": product_label(product),
        "observed_at": quota.get("observed_at"),
    }


class DashboardRequestHandler(BaseHTTPRequestHandler):
    """处理 Dashboard 页面、只读状态和告警历史请求。

    路由表把路径映射到方法名；GET 与 HEAD 共用页面和健康检查的实现，HEAD 的
    数据接口只回响应头、不触发扫描。``_make_handler`` 为每个服务生成绑定了
    ``context`` 的子类。
    """

    # 中文注释：Server 头跟随发行版本号，不再手写，避免发版时漏改。
    server_version = f"ATokenMonitorDashboard/{__version__}"
    context: ClassVar[_DashboardContext]
    # 中文注释：do_POST 每次请求都会重新赋值；GET/HEAD 与直接调用处理器方法时为空。
    # 不能用 ClassVar：mypy 不允许通过实例给类变量赋值。
    _request_body: bytes = b""

    _GET_ROUTES: ClassVar[dict[str, str]] = {
        **{path: "_get_dashboard_page" for path in _DASHBOARD_PAGE_PATHS},
        "/settings": "_get_settings_page",
        "/healthz": "_get_healthz",
        "/readyz": "_get_readyz",
        "/api/state": "_get_state",
        "/api/alerts": "_get_alerts",
        "/api/alerts/context": "_get_alert_context",
        "/api/scan-dirs": "_get_scan_dirs",
        "/api/history": "_get_history",
        "/api/usage": "_get_usage",
        "/api/usage/search": "_get_usage_search",
        "/api/prompts/search": "_get_prompt_search",
        "/api/housekeeping": "_get_housekeeping",
        "/api/project-usage": "_get_project_usage",
        "/api/insights": "_get_insights",
        "/api/quota-compare": "_get_quota_compare",
        "/api/subscription-prices": "_get_subscription_prices",
        "/api/banked-resets": "_get_banked_resets",
        "/api/timezone": "_get_timezone",
        "/api/update": "_get_update",
        "/api/packages": "_get_packages",
        "/api/redact": "_get_redact",
        "/api/content-access": "_get_content_access",
    }
    _HEAD_ROUTES: ClassVar[dict[str, str]] = {
        **{path: "_head_dashboard_page" for path in _DASHBOARD_PAGE_PATHS},
        "/settings": "_head_settings_page",
        "/healthz": "_head_healthz",
        "/readyz": "_head_readyz",
        "/api/state": "_head_state",
        "/api/alerts": "_head_alerts",
        "/api/scan-dirs": "_head_scan_dirs",
        "/api/history": "_head_history",
        "/api/usage": "_head_usage",
        "/api/usage/search": "_head_usage_search",
        "/api/prompts/search": "_head_prompt_search",
        "/api/housekeeping": "_head_housekeeping",
        "/api/project-usage": "_head_project_usage",
        "/api/insights": "_head_insights",
        "/api/quota-compare": "_head_quota_compare",
        "/api/subscription-prices": "_head_subscription_prices",
        "/api/banked-resets": "_head_banked_resets",
        "/api/timezone": "_head_timezone",
        "/api/update": "_head_update",
        "/api/packages": "_head_packages",
        "/api/redact": "_head_redact",
        "/api/content-access": "_head_content_access",
    }
    _POST_ROUTES: ClassVar[dict[str, str]] = {
        "/api/alerts": "_post_alerts",
        "/api/housekeeping": "_post_housekeeping",
        "/api/project-usage": "_post_project_usage",
        "/api/scan-dirs": "_post_scan_dirs",
        "/api/history": "_post_history",
        "/api/update": "_post_update",
        "/api/packages": "_post_packages",
        "/api/redact": "_post_redact",
        "/api/content-access": "_post_content_access",
        "/api/subscription-prices": "_post_subscription_prices",
        "/api/banked-resets": "_post_banked_resets",
        "/api/timezone": "_post_timezone",
    }

    def do_GET(self) -> None:
        """返回静态页面或当前监控状态。"""

        if not self._dispatch(self._GET_ROUTES, include_body=True):
            self._send_json(status=404, payload={"error": "not_found"})

    def do_HEAD(self) -> None:
        """返回 GET 的响应头，便于使用 curl 做健康检查。"""

        if not self._dispatch(self._HEAD_ROUTES, include_body=False):
            self._send_json(
                status=404,
                payload={"error": "not_found"},
                include_body=False,
            )

    def do_POST(self) -> None:
        """处理告警历史、磁盘管理、扫描目录和历史数据的写请求，其余路径仍为只读。"""

        # 中文注释：先把请求体读干净再分发。带 body 的 POST 如果服务端没读完就回响应
        # 并关闭连接，Windows 会直接 RST，客户端拿到 WinError 10053（连接中止）而不是
        # 我们的状态码；提前返回的错误分支（405 / 503 / 400）尤其容易踩到。
        self._request_body = self._take_request_body()
        route = self._POST_ROUTES.get(urlsplit(self.path).path)
        if route is None:
            self._send_json(status=405, payload={"error": "read_only"})
            return
        try:
            getattr(self, route)()
        finally:
            # 中文注释：兜底失效。各写接口要在发响应前自己清缓存（否则前端收到
            # 响应后立刻请求会读到旧数据）；这里覆盖异常路径和以后新增的接口。
            self.context.invalidate_state_cache()

    def _take_request_body(self) -> bytes:
        """按 Content-Length 读完请求体；只保留正文上限以内的字节。

        超过硬上限的部分不再读取（连接也标记为不可复用），避免异常的超大 body
        把内存或线程占满。
        """

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return b""
        if length <= 0:
            return b""
        kept = bytearray()
        remaining = min(length, _BODY_DRAIN_LIMIT)
        while remaining > 0:
            chunk = self.rfile.read(min(remaining, 65536))
            if not chunk:
                break
            if len(kept) < _MAX_REQUEST_BYTES:
                kept.extend(chunk[: _MAX_REQUEST_BYTES - len(kept)])
            remaining -= len(chunk)
        if length > _BODY_DRAIN_LIMIT:
            self.close_connection = True
        return bytes(kept)

    def _dispatch(self, routes: dict[str, str], include_body: bool) -> bool:
        """按路由表分发；未命中路由时再尝试 favicon，都不匹配返回 False。"""

        path = urlsplit(self.path).path
        route = routes.get(path)
        if route is not None:
            getattr(self, route)()
            return True
        favicon = favicon_response(path)
        if favicon is None:
            return False
        self._send_bytes(
            status=200,
            content_type=favicon[0],
            body=favicon[1],
            include_body=include_body,
            cache_seconds=_FAVICON_CACHE_SECONDS,
        )
        return True

    @property
    def _query(self) -> str:
        """当前请求的查询字符串。"""

        return urlsplit(self.path).query

    def _send_page(self, page: str, include_body: bool) -> None:
        """按请求语言本地化并发送 HTML 页面。"""

        self._send_bytes(
            status=200,
            content_type="text/html; charset=utf-8",
            body=_localize_page(page, self._request_language()).encode("utf-8"),
            include_body=include_body,
        )

    def _get_dashboard_page(self) -> None:
        self._send_page(_DASHBOARD_HTML, include_body=True)

    def _head_dashboard_page(self) -> None:
        self._send_page(_DASHBOARD_HTML, include_body=False)

    def _get_settings_page(self) -> None:
        self._send_page(_SETTINGS_HTML, include_body=True)

    def _head_settings_page(self) -> None:
        self._send_page(_SETTINGS_HTML, include_body=False)

    def _send_probe(self, payload_builder: Any, include_body: bool) -> None:
        """健康检查：GET 与 HEAD 返回同样的状态码。"""

        status, payload = payload_builder(self.context.health)
        self._send_json(status=status, payload=payload, include_body=include_body)

    def _get_healthz(self) -> None:
        self._send_probe(_healthz_payload, include_body=True)

    def _head_healthz(self) -> None:
        self._send_probe(_healthz_payload, include_body=False)

    def _get_readyz(self) -> None:
        self._send_probe(_readyz_payload, include_body=True)

    def _head_readyz(self) -> None:
        self._send_probe(_readyz_payload, include_body=False)

    def _send_state(
        self,
        include_body: bool,
        *,
        force: bool = False,
        bypass_cache: bool = False,
    ) -> None:
        """GET / HEAD /api/state：合并后的监控状态快照。"""

        try:
            state = self.context.state_payload(
                force=force, bypass_cache=bypass_cache
            )
        except RegistryError:
            self.context.logger.exception("Dashboard 读取状态失败")
            self._send_json(
                status=503,
                payload={"error": "monitor_state_unavailable"},
                include_body=include_body,
            )
            return
        self._send_json(status=200, payload=state, include_body=include_body)

    def _get_state(self) -> None:
        """GET /api/state。

        ``refresh=1`` / ``refresh=true`` 强制刷新额度；``fresh=1`` /
        ``fresh=true`` 只跳过状态缓存重新构建，不清额度网络缓存。
        """

        query = parse_qs(self._query)
        force, fresh = (
            query.get(name, [""])[0].strip().lower() in {"1", "true"}
            for name in ("refresh", "fresh")
        )
        self._send_state(include_body=True, force=force, bypass_cache=fresh)

    def _head_state(self) -> None:
        """HEAD /api/state：只返回响应头，忽略 refresh / fresh 参数。"""

        self._send_state(include_body=False)

    def _get_alerts(self) -> None:
        """GET /api/alerts：分页查询落盘告警。"""

        ctx = self.context
        if ctx.alert_store is None:
            self._send_json(
                status=200,
                payload={
                    "updated_at": time.time(),
                    **empty_alert_history_payload(),
                },
            )
            return
        try:
            criteria = _alert_query_from_url(self._query)
            alerts, has_more = ctx.alert_store.query_page(criteria)
            stats = ctx.alert_store.stats(since=criteria.since)
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_alert_query",
                    "message": str(error),
                },
            )
            return
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": True,
                "retention_days": ctx.alert_store.retention_days,
                "merge_window_seconds": ctx.alert_store.merge_window_seconds,
                "alerts": [item.to_dict() for item in alerts],
                "stats": stats,
                "has_more": has_more,
                "limit": criteria.limit,
                "offset": criteria.offset,
            },
        )


    def _get_alert_context(self) -> None:
        """GET /api/alerts/context：按告警关联当时的本地会话活动。"""

        ctx = self.context
        homes = ctx.accounts.provider_homes()
        if ctx.alert_store is None:
            self._send_json(
                status=200,
                payload={
                    "updated_at": time.time(),
                    "available": False,
                    "context": None,
                },
            )
            return
        raw_id = parse_qs(self._query).get("id", [""])[0]
        try:
            alert_id = int(raw_id)
        except ValueError:
            self._send_json(
                status=400,
                payload={"error": "invalid_alert_id", "message": "id 必须是整数"},
            )
            return
        try:
            alert = ctx.alert_store.get(alert_id)
        except AlertStoreError as error:
            self._send_json(
                status=500,
                payload={"error": "alert_store_error", "message": str(error)},
            )
            return
        if alert is None:
            self._send_json(
                status=404,
                payload={"error": "alert_not_found", "message": f"告警 #{alert_id} 不存在"},
            )
            return
        # 中文注释：多账号各自有独立 CODEX_HOME，会话分散在每个 home 的
        # sessions/ 下；从当前生效的账号元数据收集全部根目录，再补上
        # 默认 home 兜底（例如只跑了默认账号的独立部署）。
        _, metadata_map = ctx.accounts.snapshot()
        codex_roots = []
        for meta in metadata_map.values():
            home = (meta or {}).get("codex_home")
            if home:
                codex_roots.append(Path(str(home)).expanduser() / "sessions")
        # 中文注释：配置控制器显式禁用 Codex 时不能再扫描默认主目录。
        if ctx.scan_dirs is None and not codex_roots:
            codex_roots.append(default_session_root())
        context = load_alert_context(
            alert,
            configured_alert_context_roots(
                codex_sessions=tuple(codex_roots),
                homes=homes,
            ),
            include_content=ctx.content_enabled(),
        )
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": True,
                "context": context,
            },
        )


    def _get_scan_dirs(self) -> None:
        """GET /api/scan-dirs：返回各 provider 的扫描目录。"""

        ctx = self.context
        if ctx.scan_dirs is None:
            self._send_json(
                status=200,
                payload={
                    "updated_at": time.time(),
                    "available": False,
                    "providers": [],
                },
            )
            return
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": True,
                **ctx.scan_dirs.snapshot(),
            },
        )


    def _get_history(self) -> None:
        """GET /api/history：返回历史数据保留期与清理预览。"""

        ctx = self.context
        status, payload = _history_get_payload(
            ctx.history,
            ctx.retention,
            self._query,
        )
        self._send_json(status=status, payload=payload)


    def _get_usage(self) -> None:
        """GET /api/usage：返回用量快照。"""

        ctx = self.context
        current_registries, current_metadata = ctx.accounts.snapshot()
        try:
            usage = (
                ctx.usage_aggregator.snapshot(
                    current_registries,
                    account_metadata=current_metadata,
                )
                if ctx.usage_aggregator is not None
                else UsageAggregator.empty_snapshot()
            )
        except RegistryError:
            ctx.logger.exception("Dashboard 读取用量失败")
            self._send_json(
                status=503,
                payload={"error": "usage_state_unavailable"},
            )
            return
        self._send_json(
            status=200,
            payload={"updated_at": time.time(), "usage": usage},
        )


    def _get_usage_search(self) -> None:
        """GET /api/usage/search：按条件检索用量明细。"""

        ctx = self.context
        indexing = None
        if ctx.usage_aggregator is not None:
            # 中文注释：检索页可能先于用量页打开，这里只登记任务并启动后台索引，
            # 不等待读盘；进度取自已发布快照，前端据此提示「正在建立索引」。
            try:
                current_registries, current_metadata = ctx.accounts.snapshot()
                ctx.usage_aggregator.ensure_indexing(
                    current_registries,
                    current_metadata,
                )
            except RegistryError:
                ctx.logger.exception("Dashboard 启动用量索引失败")
            cached_indexing = ctx.usage_aggregator.cached_snapshot().get("indexing")
            if isinstance(cached_indexing, dict):
                indexing = dict(cached_indexing)
        try:
            arguments = _usage_search_arguments(self._query)
            result = (
                ctx.usage_aggregator.search(**arguments)
                if ctx.usage_aggregator is not None
                else UsageAggregator.empty_search(
                    group=arguments["group"],
                    sort=arguments["sort"],
                    limit=arguments["limit"],
                    offset=arguments["offset"],
                )
            )
            facets = (
                ctx.usage_aggregator.usage_facets()
                if ctx.usage_aggregator is not None
                else {
                    "available": False,
                    "records": 0,
                    "sessions": 0,
                    "models": [],
                    "accounts": [],
                    "first_at": None,
                    "last_at": None,
                }
            )
        except ValueError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_usage_search",
                    "message": str(error),
                },
            )
            return
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "search": result,
                "facets": facets,
                "indexing": indexing,
            },
        )


    def _get_prompt_search(self) -> None:
        """GET /api/prompts/search：检索已索引的历史提问。"""

        ctx = self.context
        if not ctx.content_enabled():
            self._send_json(status=200, payload=content_disabled_payload())
            return
        indexer = ctx.current_prompt_indexer()
        if indexer is None:
            self._send_json(status=200, payload=indexer_unavailable_payload())
            return
        arguments = _prompt_search_arguments(self._query)
        result = indexer.search(**arguments)
        for item in result.get("results") or ():
            if isinstance(item, dict):
                item.pop("text", None)
        self._send_json(status=200, payload=result)


    def _get_housekeeping(self) -> None:
        """GET /api/housekeeping：返回磁盘统计、清理预览和归档任务。"""

        ctx = self.context
        if ctx.housekeeping is None:
            self._send_json(
                status=200,
                payload={
                    "updated_at": time.time(),
                    "available": False,
                    "report": empty_housekeeping_payload(),
                    "preview": None,
                    "projects": [],
                    "project_sessions": None,
                    "archives": [],
                    "bundles": [],
                },
            )
            return
        try:
            arguments = _housekeeping_arguments(self._query)
            if arguments["task"]:
                self._send_json(
                    status=200,
                    payload={
                        "updated_at": time.time(),
                        "available": True,
                        "task": ctx.housekeeping.task(arguments["task"]),
                        "tasks": list(ctx.housekeeping.tasks()),
                        "bundles": list(ctx.housekeeping.bundles()),
                    },
                )
                return
            criteria = CleanupCriteria(
                older_than_days=arguments["days"],
                min_bytes=arguments["min_bytes"],
                projects=(
                    (arguments["project"],) if arguments["project"] else ()
                ),
                products=(
                    (arguments["product"],) if arguments["product"] else ()
                ),
            )
            report = ctx.housekeeping.refresh(force=arguments["refresh"])
            preview = ctx.housekeeping.preview(criteria)
            # 中文注释：选中项目时返回该项目的全部会话文件及归档资格，
            # 供前端逐个管理；未选中项目时不携带，避免大清单拖慢轮询。
            project_sessions: list[dict[str, Any]] | None = None
            if arguments["project"]:
                rows = [
                    item
                    for item in ctx.housekeeping.sessions()
                    if item.project == arguments["project"]
                    and (
                        not arguments["product"]
                        or item.product == arguments["product"]
                    )
                ]
                rows.sort(
                    key=lambda item: item.size
                    * max(0.0, time.time() - item.modified_at),
                    reverse=True,
                )
                states = ctx.housekeeping.session_archive_state(
                    [str(item.path) for item in rows[:200]]
                )
                project_sessions = [
                    {
                        **item.to_dict(),
                        "archive_state": states.get(str(item.path)),
                    }
                    for item in rows[:200]
                ]
        except (HousekeepingError, ValueError) as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_housekeeping_query",
                    "message": str(error),
                },
            )
            return
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": True,
                "report": report,
                "preview": preview,
                "projects": list(ctx.housekeeping.projects(criteria)),
                "project_sessions": project_sessions,
                "archives": list(ctx.housekeeping.restores()),
                "bundles": list(ctx.housekeeping.bundles()),
                "tasks": list(ctx.housekeeping.tasks()),
            },
        )


    def _get_project_usage(self) -> None:
        """GET /api/project-usage：返回最近一次项目占用扫描（不触发扫描）。"""

        ctx = self.context
        manager = ctx.project_usage
        if manager is None:
            self._send_json(
                status=200,
                payload={
                    "updated_at": time.time(),
                    "available": False,
                    "writable": False,
                    "state": {"state": "idle"},
                    "projects": [],
                    "summary": {},
                    "extra": [],
                    "wsl": {"is_wsl": False, "steps": []},
                },
            )
            return
        try:
            payload = manager.snapshot()
        except (OSError, ValueError, ProjectUsageError) as error:
            self._send_json(
                status=500,
                payload={"error": "project_usage_failed", "message": str(error)},
            )
            return
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": True,
                "writable": bool(ctx.writes_enabled),
                **payload,
            },
        )

    def _head_project_usage(self) -> None:
        """HEAD /api/project-usage：只回能力和状态，不扫描磁盘。"""

        ctx = self.context
        manager = ctx.project_usage
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": manager is not None,
                "writable": bool(ctx.writes_enabled and manager is not None),
                "state": manager.state() if manager is not None else {"state": "idle"},
            },
            include_body=False,
        )

    def _get_insights(self) -> None:
        """GET /api/insights：返回使用习惯分析。"""

        ctx = self.context
        window_kind, window_days, window_since = _insights_window(
            self._query
        )
        current_registries, current_metadata = ctx.accounts.snapshot()
        try:
            insights = (
                ctx.usage_aggregator.insights(
                    current_registries,
                    account_metadata=current_metadata,
                    since_days=window_days,
                    since=window_since,
                    window_kind=window_kind,
                )
                if ctx.usage_aggregator is not None
                else UsageAggregator.empty_insights()
            )
        except RegistryError:
            ctx.logger.exception("Dashboard 读取习惯分析失败")
            self._send_json(
                status=503,
                payload={"error": "insights_state_unavailable"},
            )
            return
        self._send_json(
            status=200,
            payload={"updated_at": time.time(), "insights": insights},
        )

    def _compare_period(self) -> str:
        """读取并校验额度对比的周期参数。"""

        raw = parse_qs(self._query).get("period", [""])[0]
        if normalize_period(str(raw)) is None:
            raise ValueError("period 只能是 5h 或 week")
        return str(raw)

    def _get_quota_compare(self) -> None:
        """GET /api/quota-compare：当前窗口对比和最近几个周期。"""

        try:
            period = self._compare_period()
        except ValueError as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_period", "message": str(error)},
            )
            return
        ctx = self.context
        state = ctx.state_payload(force=False)
        try:
            payload = build_quota_compare(
                period,
                accounts=state.get("accounts") or [],
                cycle_store=ctx.quota_cycles,
                usage_index=ctx.usage_index,
                state_dir=ctx.state_dir,
            )
        except (QuotaCycleError, SubscriptionPriceError) as error:
            self._send_json(
                status=503,
                payload={"error": "quota_compare_unavailable", "message": str(error)},
            )
            return
        self._send_json(status=200, payload=payload)

    def _head_quota_compare(self) -> None:
        """HEAD /api/quota-compare：只回响应头，不扫描额度。"""

        try:
            period = self._compare_period()
        except ValueError as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_period", "message": str(error)},
                include_body=False,
            )
            return
        self._send_json(
            status=200,
            payload={"period": period, "rows": [], "history": []},
            include_body=False,
        )

    def _subscription_accounts(self) -> list[dict[str, object]]:
        """从当前面板状态抽出支持额度对比的订阅账号，供月费表单使用。"""

        ctx = self.context
        try:
            state = ctx.state_payload(force=False)
        except Exception:
            ctx.logger.exception("读取订阅月费账号失败")
            return []
        accounts = state.get("accounts") if isinstance(state, dict) else None
        if not isinstance(accounts, list):
            return []
        return [
            {
                "product": item["product"],
                "account_key": item["account_key"],
                "display_name": item["display_name"],
                "detected_plan": item["detected_plan"],
            }
            for item in _prepare_accounts(accounts)
        ]

    def _get_subscription_prices(self) -> None:
        """GET /api/subscription-prices：默认价、按账号覆盖和是否可写。"""

        ctx = self.context
        try:
            payload = subscription_snapshot(
                ctx.state_dir,
                self._subscription_accounts() if ctx.state_dir is not None else [],
                writable=ctx.writes_enabled,
            )
        except SubscriptionPriceError as error:
            self._send_json(
                status=503,
                payload={
                    "error": "subscription_prices_unavailable",
                    "message": str(error),
                },
            )
            return
        self._send_json(status=200, payload=payload)

    def _head_subscription_prices(self) -> None:
        """HEAD /api/subscription-prices：只回响应头，不读账号状态。"""

        self._send_json(
            status=200,
            payload={
                "available": self.context.state_dir is not None,
                "accounts": [],
                "plans": {},
            },
            include_body=False,
        )

    def _post_subscription_prices(self) -> None:
        """POST /api/subscription-prices：按账号保存套餐和月费。"""

        ctx = self.context
        if ctx.state_dir is None:
            self._send_json(
                status=503,
                payload={
                    "error": "subscription_prices_unavailable",
                    "message": "该运行模式没有状态目录，不能保存订阅月费",
                },
            )
            return
        if not ctx.writes_enabled:
            self._send_json(
                status=403,
                payload={
                    "error": "read_only",
                    "message": "Dashboard 开放到了非本机地址，订阅月费只读；请在本机修改。",
                },
            )
            return
        try:
            body = self._read_json_body()
            raw_plan = body.get("plan")
            if raw_plan is None or raw_plan == "":
                plan: str | None = None
            elif isinstance(raw_plan, str):
                plan = raw_plan
            else:
                raise SubscriptionPriceError("套餐名无法识别")
            save_override(
                ctx.state_dir,
                product=str(body.get("product") or ""),
                account_key=str(body.get("account_key") or ""),
                plan=plan,
                monthly_usd=body.get("monthly_usd"),
            )
            payload = subscription_snapshot(
                ctx.state_dir,
                self._subscription_accounts(),
                writable=True,
            )
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_subscription_price",
                    "message": str(error),
                },
            )
            return
        except SubscriptionPriceError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_subscription_price",
                    "message": str(error),
                },
            )
            return
        ctx.invalidate_state_cache()
        self._send_json(status=200, payload={"ok": True, **payload})

    def _reset_accounts(self) -> list[dict[str, object]]:
        """从当前面板状态抽出全部账号，供重置卡表单使用。"""

        ctx = self.context
        try:
            state = ctx.state_payload(force=False)
        except Exception:
            ctx.logger.exception("读取重置卡账号失败")
            return []
        accounts = state.get("accounts") if isinstance(state, dict) else None
        if not isinstance(accounts, list):
            return []
        rows: list[dict[str, object]] = []
        for item in accounts:
            if not isinstance(item, Mapping):
                continue
            product = item.get("product")
            if not isinstance(product, str) or not product.strip():
                product = "codex"
            account_key = _account_key(item)
            if not account_key:
                continue
            display = item.get("name") or item.get("display_name") or account_key
            rows.append(
                {
                    "product": product.strip(),
                    "account_key": account_key,
                    "display_name": str(display),
                }
            )
        return rows

    def _get_banked_resets(self) -> None:
        """GET /api/banked-resets：按账号列出已录入的重置卡和是否可写。"""

        ctx = self.context
        try:
            payload = banked_resets_snapshot(
                ctx.state_dir,
                self._reset_accounts() if ctx.state_dir is not None else [],
                writable=ctx.writes_enabled,
            )
        except BankedResetError as error:
            self._send_json(
                status=503,
                payload={
                    "error": "banked_resets_unavailable",
                    "message": str(error),
                },
            )
            return
        self._send_json(status=200, payload=payload)

    def _head_banked_resets(self) -> None:
        """HEAD /api/banked-resets：只回响应头，不读账号状态。"""

        self._send_json(
            status=200,
            payload={
                "available": self.context.state_dir is not None,
                "accounts": [],
            },
            include_body=False,
        )

    def _post_banked_resets(self) -> None:
        """POST /api/banked-resets：按账号新增或删除一张重置卡。"""

        ctx = self.context
        if ctx.state_dir is None:
            self._send_json(
                status=503,
                payload={
                    "error": "banked_resets_unavailable",
                    "message": "该运行模式没有状态目录，不能保存重置卡",
                },
            )
            return
        if not ctx.writes_enabled:
            self._send_json(
                status=403,
                payload={
                    "error": "read_only",
                    "message": "Dashboard 开放到了非本机地址，重置卡只读；请在本机修改。",
                },
            )
            return
        try:
            body = self._read_json_body()
            action = str(body.get("action") or "")
            product = str(body.get("product") or "")
            account_key = str(body.get("account_key") or "")
            if action == "add":
                add_banked_reset(
                    ctx.state_dir,
                    product=product,
                    account_key=account_key,
                    expires_at=str(body.get("expires_at") or ""),
                    note=body.get("note"),
                )
            elif action == "remove":
                remove_banked_reset(
                    ctx.state_dir,
                    product=product,
                    account_key=account_key,
                    reset_id=str(body.get("id") or ""),
                )
            else:
                raise BankedResetError(f"不支持的操作: {action}")
            # 中文注释：只让状态缓存过期，不清额度网络缓存；随后 /api/state 能读到新摘要。
            ctx.invalidate_state_cache()
            payload = banked_resets_snapshot(
                ctx.state_dir,
                self._reset_accounts(),
                writable=True,
            )
        except BankedResetError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_banked_reset",
                    "message": str(error),
                },
            )
            return
        self._send_json(status=200, payload={"ok": True, **payload})

    def _timezone_payload(self, *, writable: bool) -> dict[str, Any]:
        """时区接口的负载：当前生效信息 + 是否允许写入。"""

        ctx = self.context
        payload: dict[str, Any] = {
            "available": ctx.state_dir is not None,
            "writable": bool(writable and ctx.state_dir is not None),
            **current_timezone_info(),
        }
        if ctx.state_dir is not None:
            try:
                payload["setting"] = load_timezone(ctx.state_dir)
            except TimezoneSettingsError:
                ctx.logger.exception("读取时区设置失败")
        return payload

    def _get_timezone(self) -> None:
        """GET /api/timezone：当前生效的时区和是否可写。"""

        self._send_json(
            status=200,
            payload=self._timezone_payload(writable=self.context.writes_enabled),
        )

    def _head_timezone(self) -> None:
        """HEAD /api/timezone：只回响应头，不读设置文件。"""

        self._send_json(
            status=200,
            payload={
                "available": self.context.state_dir is not None,
                "writable": bool(
                    self.context.writes_enabled
                    and self.context.state_dir is not None
                ),
            },
            include_body=False,
        )

    def _post_timezone(self) -> None:
        """POST /api/timezone：保存手动时区；空值表示恢复跟随系统。"""

        ctx = self.context
        if ctx.state_dir is None:
            self._send_json(
                status=503,
                payload={
                    "error": "timezone_unavailable",
                    "message": "该运行模式没有状态目录，不能保存时区",
                },
            )
            return
        if not ctx.writes_enabled:
            self._send_json(
                status=403,
                payload={
                    "error": "read_only",
                    "message": "Dashboard 开放到了非本机地址，时区只读；请在本机修改。",
                },
            )
            return
        try:
            body = self._read_json_body()
            raw = body.get("timezone")
            if raw is None:
                raw = body.get("value")
            text = "" if raw is None else str(raw)
            save_timezone(ctx.state_dir, text)
            apply_saved_timezone(ctx.state_dir)
        except TimezoneSettingsError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_timezone",
                    "message": str(error),
                },
            )
            return
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_timezone",
                    "message": str(error),
                },
            )
            return
        # 中文注释：时区变了，「今天」和按天汇总都要重算；状态缓存立即过期，
        # 用量聚合器的展示缓存也要清掉，否则页面还会显示旧日界线的统计。
        if ctx.usage_aggregator is not None:
            ctx.usage_aggregator.invalidate_day_caches()
        ctx.invalidate_state_cache()
        self._send_json(
            status=200,
            payload={"ok": True, **self._timezone_payload(writable=True)},
        )

    def _head_alerts(self) -> None:
        """HEAD /api/alerts：只回响应头，不做实际查询。"""

        ctx = self.context
        # 中文注释：HEAD 只用于健康检查，不返回告警明细。
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": ctx.alert_store is not None,
                "stats": ctx.alert_stats(),
            },
            include_body=False,
        )


    def _get_redact(self) -> None:
        """GET /api/redact：各 agent 的脱敏方式、代理运行状态与规则配置。"""

        controller = self.context.redact
        if controller is None:
            self._send_json(status=200, payload={"updated_at": time.time(), "available": False})
            return
        self._send_json(
            status=200,
            payload={"updated_at": time.time(), **controller.snapshot()},
        )

    def _head_redact(self) -> None:
        """HEAD /api/redact：只回响应头。"""

        self._send_json(
            status=200,
            payload={"updated_at": time.time(), "available": self.context.redact is not None},
            include_body=False,
        )

    def _post_redact(self) -> None:
        """POST /api/redact：切换 hook / 代理、热启停代理、修改规则与上游、测试规则。"""

        controller = self.context.redact
        if controller is None:
            self._send_json(status=503, payload={"error": "redact_unavailable"})
            return
        try:
            body = self._read_json_body()
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_redact_action", "message": str(error)},
            )
            return
        try:
            payload = controller.apply(body)
        except RedactControlError as error:
            status = 403 if not controller.writable and body.get("action") != "scan" else 400
            self._send_json(
                status=status,
                payload={"error": "invalid_redact_action", "message": str(error)},
            )
            return
        except OSError as error:
            self._send_json(
                status=500,
                payload={"error": "redact_write_failed", "message": sanitize_error(error)},
            )
            return
        self.context.invalidate_state_cache()
        self._send_json(status=200, payload={"updated_at": time.time(), **payload})

    def _content_access_payload(self, extra: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """组装内容开关快照；索引器可用时附带进度。"""

        ctx = self.context
        controller = ctx.content_access
        if controller is None:
            payload: dict[str, Any] = {
                "updated_at": time.time(),
                "available": False,
            }
        else:
            payload = {"updated_at": time.time(), **controller.snapshot()}
            indexer = ctx.current_prompt_indexer()
            payload["indexing"] = (
                indexer.progress() if indexer is not None else None
            )
        if extra:
            payload.update(extra)
        return payload

    def _get_content_access(self) -> None:
        """GET /api/content-access：内容开关状态与提问索引进度。"""

        self._send_json(status=200, payload=self._content_access_payload())

    def _head_content_access(self) -> None:
        """HEAD /api/content-access：只回响应头。"""

        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": self.context.content_access is not None,
            },
            include_body=False,
        )

    def _post_content_access(self) -> None:
        """POST /api/content-access：打开或关闭内容开关，或恢复命令行设置。"""

        controller = self.context.content_access
        if controller is None:
            self._send_json(status=503, payload={"error": "content_access_unavailable"})
            return
        try:
            body = self._read_json_body()
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_content_access_action", "message": str(error)},
            )
            return
        try:
            payload = controller.apply(body)
        except ContentAccessError as error:
            status = 403 if not controller.writable else 400
            self._send_json(
                status=status,
                payload={"error": "invalid_content_access_action", "message": str(error)},
            )
            return
        except OSError as error:
            self._send_json(
                status=500,
                payload={
                    "error": "content_access_write_failed",
                    "message": sanitize_error(error),
                },
            )
            return
        self.context.invalidate_state_cache()
        indexer = self.context.current_prompt_indexer()
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                **payload,
                "indexing": indexer.progress() if indexer is not None else None,
            },
        )

    def _head_scan_dirs(self) -> None:
        """HEAD /api/scan-dirs：只回响应头，不做实际查询。"""

        ctx = self.context
        # 中文注释：HEAD 只用于健康检查，不做目录校验。
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": ctx.scan_dirs is not None,
            },
            include_body=False,
        )


    def _head_history(self) -> None:
        """HEAD /api/history：只回响应头，不做实际查询。"""

        ctx = self.context
        # 中文注释：HEAD 只用于健康检查，不触发预览统计。
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": ctx.history is not None,
            },
            include_body=False,
        )


    def _head_usage(self) -> None:
        """HEAD /api/usage：只回响应头，不做实际查询。"""

        ctx = self.context
        usage = (
            ctx.usage_aggregator.cached_snapshot()
            if ctx.usage_aggregator is not None
            else UsageAggregator.empty_snapshot()
        )
        self._send_json(
            status=200,
            payload={"updated_at": time.time(), "usage": usage},
            include_body=False,
        )


    def _head_usage_search(self) -> None:
        """HEAD /api/usage/search：只回响应头，不做实际查询。"""

        ctx = self.context
        # 中文注释：HEAD 只用于健康检查，不触发一次完整用量检索。
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "search": UsageAggregator.empty_search(),
                "facets": {
                    "available": ctx.usage_aggregator is not None,
                    "records": 0,
                    "sessions": 0,
                    "models": [],
                    "accounts": [],
                    "first_at": None,
                    "last_at": None,
                },
            },
            include_body=False,
        )


    def _head_prompt_search(self) -> None:
        """HEAD /api/prompts/search：只回响应头，不查询也不返回提问。"""

        ctx = self.context
        if not ctx.content_enabled():
            payload: dict[str, Any] = content_disabled_payload()
        elif ctx.current_prompt_indexer() is None:
            payload = indexer_unavailable_payload()
        else:
            payload = {
                "available": True,
                "reason": None,
                "total": 0,
                "limit": 0,
                "offset": 0,
                "results": [],
                "indexing": None,
            }
        self._send_json(status=200, payload=payload, include_body=False)


    def _head_housekeeping(self) -> None:
        """HEAD /api/housekeeping：只回响应头，不做实际查询。"""

        ctx = self.context
        # 中文注释：HEAD 只用于健康检查，不触发一次目录扫描。
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": ctx.housekeeping is not None,
                "report": (
                    ctx.housekeeping.latest()
                    if ctx.housekeeping is not None
                    else empty_housekeeping_payload()
                ),
                "preview": None,
                "projects": [],
                "project_sessions": None,
                "archives": [],
            },
            include_body=False,
        )


    def _update_payload(self) -> dict[str, Any]:
        """版本更新状态；没有接入检查器时返回不可用。"""

        checker = self.context.updates
        if checker is None:
            return {"available": False, "update": None}
        # 中文注释：available 表示「这个运行模式能查更新」（有状态目录且没被关闭），
        # update 里始终带快照，页面据此区分「没有新版本」与「检查已关闭」。
        return {"available": checker.enabled, "update": checker.snapshot()}

    def _get_update(self) -> None:
        """GET /api/update：只读缓存，不触发网络检查。"""

        self._send_json(
            status=200,
            payload={"updated_at": time.time(), **self._update_payload()},
        )

    def _head_update(self) -> None:
        """HEAD /api/update：只回响应头。"""

        self._send_json(
            status=200,
            payload={"updated_at": time.time(), **self._update_payload()},
            include_body=False,
        )

    def _post_update(self) -> None:
        """POST /api/update：后台异步补一次检查，请求线程不等待网络。"""

        checker = self.context.updates
        if checker is None:
            self._send_json(
                status=503,
                payload={"error": "update_check_unavailable"},
            )
            return
        try:
            body = self._read_json_body()
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_update_request", "message": str(error)},
            )
            return
        action = str(body.get("action") or "check").strip()
        if action != "check":
            self._send_json(status=400, payload={"error": "invalid_update_action"})
            return
        started = checker.refresh_async(force=True)
        self.context.invalidate_state_cache()
        self._send_json(
            status=200,
            payload={
                "ok": True,
                "checking": started,
                "available": True,
                "update": checker.snapshot(),
            },
        )

    def _get_packages(self) -> None:
        """GET /api/packages：版本/安装残留报告（只统计，不删除）。"""

        refresh = "refresh=1" in self._query
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                **self.context.package_report(refresh=refresh),
            },
        )

    def _head_packages(self) -> None:
        """HEAD /api/packages：只回响应头，不触发磁盘扫描。"""

        ctx = self.context
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "available": ctx.housekeeping is not None,
                "cleanup_enabled": ctx.allow_package_cleanup,
                "report": None,
            },
            include_body=False,
        )

    def _post_packages(self) -> None:
        """POST /api/packages：清理旧的版本残留；默认关闭，且必须显式确认。"""

        ctx = self.context
        if ctx.housekeeping is None:
            self._send_json(status=503, payload={"error": "package_scan_unavailable"})
            return
        if not ctx.allow_package_cleanup:
            self._send_json(
                status=403,
                payload={
                    "error": "package_cleanup_disabled",
                    "message": "版本残留清理已关闭（daemon 启动时带了 --no-package-cleanup）",
                },
            )
            return
        try:
            body = self._read_json_body()
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_package_request", "message": str(error)},
            )
            return
        action = str(body.get("action") or "clean").strip()
        if action != "clean":
            self._send_json(status=400, payload={"error": "invalid_package_action"})
            return
        if body.get("confirm") is not True:
            self._send_json(status=400, payload={"error": "confirmation_required"})
            return
        raw_items = body.get("items")
        items = [str(item) for item in raw_items] if isinstance(raw_items, list) else []
        if not items:
            self._send_json(status=400, payload={"error": "no_items_selected"})
            return
        result = clean_release_entries(items, ctx.housekeeping.targets)
        with ctx.packages_lock:
            ctx.packages_cache.clear()
        ctx.invalidate_state_cache()
        self._send_json(
            status=200,
            payload={
                "ok": True,
                "action": action,
                "freed_bytes": result["freed_bytes"],
                "removed": result["removed"],
                "skipped": result["skipped"],
                "report": result["report"],
            },
        )

    def _head_insights(self) -> None:
        """HEAD /api/insights：只回响应头，不做实际查询。"""

        # 中文注释：HEAD 只用于健康检查，不触发一次完整习惯分析。
        self._send_json(
            status=200,
            payload={
                "updated_at": time.time(),
                "insights": UsageAggregator.empty_insights(),
            },
            include_body=False,
        )


    def _post_alerts(self) -> None:
        """POST /api/alerts：标记已读、删除或清空告警。"""

        ctx = self.context
        if ctx.alert_store is None:
            self._send_json(
                status=503,
                payload={"error": "alert_history_unavailable"},
            )
            return
        try:
            body = self._read_json_body()
            action = str(body.get("action") or "").strip()
            changed = _apply_alert_action(ctx.alert_store, action, body)
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_alert_action", "message": str(error)},
            )
            return
        ctx.invalidate_state_cache()
        self._send_json(
            status=200,
            payload={
                "ok": True,
                "action": action,
                "changed": changed,
                "stats": ctx.alert_stats(),
            },
        )

    def _write_allowed(self) -> bool:
        """写接口是否允许执行：仅本机监听，且 Host 必须是本机地址。

        中文注释：``writes_enabled`` 由监听地址决定；再校验 Host 头，防止
        DNS 重绑定把浏览器请求带到本机服务后执行删除。缺少 Host 的直连
        （HTTP/1.0 或测试）按本机处理，由监听地址负责第一道限制。
        """

        if not self.context.writes_enabled:
            return False
        host = self.headers.get("Host") if hasattr(self, "headers") else None
        if not host:
            return True
        return _host_is_loopback(str(host))

    def _send_write_forbidden(self) -> None:
        """返回统一的只读错误。"""

        self._send_json(
            status=403,
            payload={
                "error": "read_only",
                "message": "写操作只允许在本机地址监听时执行",
            },
        )

    def _post_housekeeping(self) -> None:
        self._handle_housekeeping_post(self.context.housekeeping)

    def _post_project_usage(self) -> None:
        """POST /api/project-usage：扫描、取消、添加、标记、预览和删除。"""

        ctx = self.context
        if not self._write_allowed():
            self._send_write_forbidden()
            return
        manager = ctx.project_usage
        if manager is None:
            self._send_json(
                status=503,
                payload={"error": "project_usage_unavailable"},
            )
            return
        try:
            body = self._read_json_body()
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_project_usage_action", "message": str(error)},
            )
            return
        action = str(body.get("action") or "").strip()
        try:
            if action in {"scan", "refresh"}:
                raw = body.get("projects", body.get("paths"))
                paths = (
                    [str(item) for item in raw if str(item).strip()]
                    if isinstance(raw, list)
                    else None
                )
                state = manager.start_scan(paths)
                payload: dict[str, Any] = {"state": state}
            elif action in {"cancel", "cancel_scan"}:
                payload = {"state": manager.cancel()}
            elif action in {"add", "add_project"}:
                projects = manager.add_project(
                    str(body.get("path") or body.get("project") or "")
                )
                payload = {"projects": projects}
            elif action == "remove":
                projects = manager.remove_project(str(body.get("path") or ""))
                payload = {"projects": projects}
            elif action in {"mark", "unmark"}:
                payload = manager.mark(
                    str(body.get("project") or ""),
                    str(body.get("path") or ""),
                    unmark=action == "unmark",
                )
            elif action == "preview":
                raw_filter = body.get("filter")
                filters = raw_filter if isinstance(raw_filter, dict) else body
                days = _bounded_int(filters.get("days"), maximum=3650) or 30
                keep = _bounded_int(filters.get("keep"), maximum=1000) or 5
                mode = str(filters.get("mode") or "older_than").strip()
                if mode not in {"older_than", "keep_latest"}:
                    raise ProjectUsageError("未知的筛选方式")
                payload = manager.preview(
                    str(body.get("project") or ""),
                    str(body.get("path") or ""),
                    mode=mode,
                    days=days,
                    keep=keep,
                    whole=(
                        body.get("whole") is True
                        or filters.get("whole") is True
                    ),
                )
            elif action == "delete":
                if body.get("confirm") is not True:
                    raise ProjectUsageError("删除需要显式确认")
                raw_items = body.get("items")
                if raw_items is not None and not isinstance(raw_items, list):
                    raise ProjectUsageError("items 必须是路径数组")
                items = (
                    [
                        str(item.get("path") if isinstance(item, dict) else item)
                        for item in raw_items
                    ]
                    if isinstance(raw_items, list)
                    else None
                )
                payload = manager.delete(
                    str(body.get("token") or ""),
                    items=items,
                    confirm=True,
                )
            else:
                raise ProjectUsageError(f"未知操作: {action or '(空)'}")
        except (ProjectUsageError, TypeError, ValueError, OSError) as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_project_usage_action", "message": str(error)},
            )
            return
        ctx.invalidate_state_cache()
        self._send_json(
            status=200,
            payload={
                "ok": True,
                "action": action,
                **payload,
                "updated_at": time.time(),
            },
        )

    def _post_scan_dirs(self) -> None:
        self._handle_scan_dirs_post(self.context.scan_dirs)

    def _post_history(self) -> None:
        self._handle_history_post(self.context.history, self.context.retention)

    def _sync_usage_after_cleanup(self, result: object) -> None:
        """历史清理后让同一实例的用量缓存与已删除的明细保持一致。"""

        aggregator = self.context.usage_aggregator
        if aggregator is None or not isinstance(result, dict):
            return
        cutoff = result.get("usage_cutoff")
        if isinstance(cutoff, (int, float)):
            aggregator.after_retention_cleanup(float(cutoff))

    def _handle_housekeeping_post(
        self,
        monitor: HousekeepingMonitor | None,
    ) -> None:
        """处理会话归档、清理和恢复请求；必须显式确认。"""

        if not self._write_allowed():
            self._send_write_forbidden()
            return
        if monitor is None:
            self._send_json(
                status=503,
                payload={"error": "housekeeping_unavailable"},
            )
            return
        try:
            body = self._read_json_body()
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_housekeeping_action",
                    "message": str(error),
                },
            )
            return
        try:
            action = str(body.get("action") or "").strip()
            days = _bounded_int(body.get("days"), maximum=3650) or 30
            min_bytes = int(
                float(body.get("min_size_mb") or 0) * 1024 * 1024
            )
            session_path = str(body.get("session") or "").strip()
            # 中文注释：项目筛选按字符串原样接收（strip、限长），
            # 具体会话优先于项目筛选。
            project = str(body.get("project") or "").strip()[:512] or None
            product = str(body.get("product") or "").strip() or None
            # 中文注释：项目卡片的「压缩归档」压缩整个项目的全部非活动会话，
            # 不看保留天数和体积下限；活动会话与过新文件仍由后端跳过。
            all_sessions = bool(body.get("all_sessions")) and bool(project)
            if session_path:
                # 中文注释：单个会话先确认它确实在自己的可归档目录里，
                # 不接受网页传来的任意路径。
                state = monitor.session_archive_state([session_path])
                entry = state.get(str(Path(session_path).expanduser()))
                if entry is None or not entry.get("eligible"):
                    reason = (entry or {}).get("reason") or "会话不存在"
                    raise HousekeepingError(f"该会话当前不能归档：{reason}")
                criteria = CleanupCriteria(paths=(session_path,))
            elif all_sessions:
                # 中文注释：all_sessions 只在给了 project 时才为真。
                criteria = CleanupCriteria(
                    projects=(project,) if project else (),
                    products=(product,) if product else (),
                    any_age=True,
                )
            else:
                criteria = CleanupCriteria(
                    older_than_days=days,
                    min_bytes=max(0, min_bytes),
                    projects=(project,) if project else (),
                    products=(product,) if product else (),
                )
            if action == "export_all":
                if body.get("confirm") is not True:
                    raise HousekeepingError("打包需要确认")
                task = monitor.start_task("export")
                self.context.invalidate_state_cache()
                self._send_json(
                    status=200,
                    payload={
                        "ok": True,
                        "action": action,
                        "task": task,
                        "report": monitor.latest(),
                        "preview": monitor.preview(criteria),
                        "archives": list(monitor.restores()),
                        "bundles": list(monitor.bundles()),
                    },
                )
                return
            if action == "import_bundle":
                if body.get("confirm") is not True:
                    raise HousekeepingError("解压迁移包需要确认")
                bundle_name = str(
                    body.get("bundle") or body.get("archive") or ""
                )
                bundle_path = _archive_path_for(monitor, bundle_name)
                if not bundle_path.name.startswith("bundle-"):
                    raise HousekeepingError("迁移包文件名必须以 bundle- 开头")
                task = monitor.start_task("import", bundle=bundle_path)
                self.context.invalidate_state_cache()
                self._send_json(
                    status=200,
                    payload={
                        "ok": True,
                        "action": action,
                        "task": task,
                        "report": monitor.latest(),
                        "preview": monitor.preview(criteria),
                        "archives": list(monitor.restores()),
                        "bundles": list(monitor.bundles()),
                    },
                )
                return
            if action == "archive" and body.get("async") is True:
                if body.get("confirm") is not True:
                    raise HousekeepingError("归档需要确认")
                task = monitor.start_task("archive", criteria)
                self.context.invalidate_state_cache()
                self._send_json(
                    status=200,
                    payload={
                        "ok": True,
                        "action": action,
                        "task": task,
                        "report": monitor.latest(),
                        "preview": monitor.preview(criteria),
                        "archives": list(monitor.restores()),
                        "bundles": list(monitor.bundles()),
                    },
                )
                return
            if action == "clean" and body.get("async") is True:
                if body.get("confirm") is not True:
                    raise HousekeepingError("清理需要确认")
                task = monitor.start_task("clean", criteria)
                self.context.invalidate_state_cache()
                self._send_json(
                    status=200,
                    payload={
                        "ok": True,
                        "action": action,
                        "task": task,
                        "report": monitor.latest(),
                        "preview": monitor.preview(criteria),
                        "archives": list(monitor.restores()),
                        "bundles": list(monitor.bundles()),
                    },
                )
                return
            if action == "archive":
                if body.get("confirm") is not True:
                    raise HousekeepingError("归档需要确认")
                result = monitor.archive(criteria, confirm=True)
            elif action == "clean":
                if body.get("confirm") is not True:
                    raise HousekeepingError("清理需要确认")
                result = monitor.clean(criteria, confirm=True)
            elif action == "restore":
                archive = _archive_path_for(
                    monitor,
                    str(body.get("archive") or ""),
                )
                result = monitor.restore(archive)
            else:
                raise HousekeepingError(f"未知操作: {action or '(空)'}")
        except (HousekeepingError, TypeError, ValueError) as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_housekeeping_action", "message": str(error)},
            )
            return
        report = monitor.refresh(force=True)
        self.context.invalidate_state_cache()
        self._send_json(
            status=200,
            payload={
                "ok": True,
                "action": action,
                "result": result,
                "report": report,
                "preview": monitor.preview(criteria),
                "projects": list(monitor.projects(criteria)),
                "archives": list(monitor.restores()),
                "bundles": list(monitor.bundles()),
            },
        )

    def _handle_scan_dirs_post(
        self,
        controller: ScanDirsController | None,
    ) -> None:
        """处理扫描目录的添加、移除和恢复默认；移除与恢复需显式确认。"""

        if controller is None:
            self._send_json(
                status=503,
                payload={"error": "scan_dirs_unavailable"},
            )
            return
        try:
            body = self._read_json_body()
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_scan_dir_action",
                    "message": str(error),
                },
            )
            return
        action = str(body.get("action") or "").strip()
        if action not in {"add", "remove", "reset"}:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_scan_dir_action",
                    "message": f"未知操作: {action or '(空)'}",
                },
            )
            return
        provider = body.get("provider")
        if not isinstance(provider, str) or provider not in PROVIDER_SPECS:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_scan_dir_action",
                    "message": "未知或未提供的 provider",
                },
            )
            return
        if action in {"remove", "reset"} and body.get("confirm") is not True:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_scan_dir_action",
                    "message": "移除和恢复默认需要 confirm: true",
                },
            )
            return
        path: Path | None = None
        if action in {"add", "remove"}:
            raw_path = body.get("path")
            if not isinstance(raw_path, str) or not raw_path.strip():
                self._send_json(
                    status=400,
                    payload={
                        "error": "invalid_scan_dir_action",
                        "message": f"{action} 操作需要字符串形式的 path",
                    },
                )
                return
            path = Path(raw_path)
        try:
            snapshot = controller.apply(action, provider, path)
        except ScanDirsError as error:
            self._send_json(
                status=400,
                payload={"error": "invalid_scan_dir", "message": str(error)},
            )
            return
        self.context.invalidate_state_cache()
        self._send_json(
            status=200,
            payload={"ok": True, "action": action, **snapshot},
        )

    def _handle_history_post(
        self,
        manager: HistoryDataManager | None,
        controller: RetentionController | None,
    ) -> None:
        """处理历史数据清理和保留期配置；清理与恢复默认需显式确认。"""

        if manager is None:
            self._send_json(
                status=503,
                payload={"error": "history_unavailable"},
            )
            return
        try:
            body = self._read_json_body()
        except AlertStoreError as error:
            self._send_json(
                status=400,
                payload={
                    "error": "invalid_history_action",
                    "message": str(error),
                },
            )
            return
        action = str(body.get("action") or "").strip()
        if action == "cleanup":
            if body.get("confirm") is not True:
                self._send_json(
                    status=400,
                    payload={
                        "error": "invalid_history_action",
                        "message": "清理需要 confirm: true",
                    },
                )
                return
            try:
                result = manager.cleanup()
            except RetentionError as error:
                # 中文注释：部分库清理失败时仍回传已完成的部分结果。
                self._sync_usage_after_cleanup(manager.last_cleanup)
                self.context.invalidate_state_cache()
                self._send_json(
                    status=500,
                    payload={
                        "error": "history_cleanup_failed",
                        "message": sanitize_error(error),
                        "result": manager.last_cleanup,
                    },
                )
                return
            self._sync_usage_after_cleanup(result)
            self.context.invalidate_state_cache()
            self._send_json(
                status=200,
                payload={"ok": True, "action": action, "result": result},
            )
            return
        if action in {"set-retention", "reset-retention"}:
            if controller is None:
                self._send_json(
                    status=503,
                    payload={"error": "retention_unavailable"},
                )
                return
            if action == "reset-retention":
                if body.get("confirm") is not True:
                    self._send_json(
                        status=400,
                        payload={
                            "error": "invalid_history_action",
                            "message": "恢复默认需要 confirm: true",
                        },
                    )
                    return
                try:
                    snapshot = controller.apply("reset")
                except RetentionError as error:
                    self._send_json(
                        status=400,
                        payload={
                            "error": "invalid_retention",
                            "message": str(error),
                        },
                    )
                    return
                self.context.invalidate_state_cache()
                self._send_json(
                    status=200,
                    payload={"ok": True, "action": action, **snapshot},
                )
                return
            usage_days = body.get("usage_days")
            session_days = body.get("session_days")
            alert_days = body.get("alert_days")
            if (
                usage_days is None
                and session_days is None
                and alert_days is None
            ):
                self._send_json(
                    status=400,
                    payload={
                        "error": "invalid_retention",
                        "message": (
                            "至少提供 usage_days、session_days 或 alert_days 之一"
                        ),
                    },
                )
                return
            for name, value in (
                ("usage_days", usage_days),
                ("session_days", session_days),
                ("alert_days", alert_days),
            ):
                if value is not None and (
                    isinstance(value, bool)
                    or not isinstance(value, (int, float))
                ):
                    self._send_json(
                        status=400,
                        payload={
                            "error": "invalid_retention",
                            "message": f"{name} 必须是数值",
                        },
                    )
                    return
            try:
                snapshot = controller.apply(
                    "set",
                    usage_days=usage_days,
                    session_days=session_days,
                    alert_days=alert_days,
                )
            except RetentionError as error:
                self._send_json(
                    status=400,
                    payload={"error": "invalid_retention", "message": str(error)},
                )
                return
            self.context.invalidate_state_cache()
            self._send_json(
                status=200,
                payload={"ok": True, "action": action, **snapshot},
            )
            return
        self._send_json(
            status=400,
            payload={
                "error": "invalid_history_action",
                "message": f"未知操作: {action or '(空)'}",
            },
        )

    def _read_json_body(self) -> dict[str, Any]:
        """读取并校验 JSON 请求体，限制大小和内容类型。"""

        content_type = (
            (self.headers.get("Content-Type") or "")
            .split(";")[0]
            .strip()
            .lower()
        )
        if content_type != "application/json":
            raise AlertStoreError("请求体必须是 application/json")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError as error:
            raise AlertStoreError("Content-Length 非法") from error
        if length <= 0 or length > _MAX_REQUEST_BYTES:
            raise AlertStoreError("请求体大小非法")
        # 中文注释：body 已由 do_POST 在分发前读完（见 _take_request_body），
        # 这里只做校验与解析。
        raw = self._request_body[:length]
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise AlertStoreError(f"请求体不是合法 JSON: {error}") from error
        if not isinstance(payload, dict):
            raise AlertStoreError("请求体顶层必须是 JSON 对象")
        return payload

    def log_message(self, format: str, *args: object) -> None:
        """把 HTTP 访问日志交给监控器日志，不污染标准输出。"""

        self.context.logger.debug("Dashboard HTTP " + format, *args)

    def _request_language(self) -> str:
        """当前请求的语言。

        优先级：显式 ``?lang=`` > 顶栏开关写入的 cookie > ``Accept-Language`` > 中文。
        cookie 让「手动切换」对后续接口请求同样生效，不必给每个 fetch 加参数。
        """

        try:
            query = parse_qs(self._query)
        except ValueError:
            query = {}
        languages = query.get("lang")
        override = languages[0] if languages else None
        header = (
            self.headers.get("Accept-Language")
            if hasattr(self, "headers")
            else None
        )
        cookie = self._language_cookie() if override is None else None
        return resolve_language(
            accept_language=header,
            override=override or cookie,
        )

    def _language_cookie(self) -> str | None:
        """读取顶栏语言开关写入的 cookie。"""

        header = self.headers.get("Cookie") if hasattr(self, "headers") else None
        if not header:
            return None
        for item in header.split(";"):
            name, _, value = item.strip().partition("=")
            if name == _LANGUAGE_COOKIE_NAME:
                return value.strip() or None
        return None

    def _localized(self, payload: object) -> object:
        """按请求语言本地化负载里的字符串值（字典键与结构不动）。"""

        language = self._request_language()
        return localize_payload(payload, language)

    def _send_json(
        self,
        status: int,
        payload: object,
        include_body: bool = True,
    ) -> None:
        """发送 JSON 响应（英文请求会把负载里的文案换成英文）。"""

        body = json.dumps(
            self._localized(payload),
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
        self._send_bytes(
            status=status,
            content_type="application/json; charset=utf-8",
            body=body,
            include_body=include_body,
        )

    def _send_bytes(
        self,
        status: int,
        content_type: str,
        body: bytes,
        include_body: bool = True,
        cache_seconds: int | None = None,
    ) -> None:
        """发送带有本地安全响应头的字节响应。

        ``cache_seconds`` 只给内容寻址的静态资源（例如带版本号的 favicon）用；
        监控状态与页面默认一律 ``no-store``，避免浏览器缓存出过期的监控数据。
        """

        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        if cache_seconds is None:
            self.send_header("Cache-Control", "no-store")
        else:
            self.send_header(
                "Cache-Control",
                f"public, max-age={int(cache_seconds)}",
            )
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'unsafe-inline'; "
            "style-src 'unsafe-inline'; connect-src 'self'; "
            "base-uri 'none'; frame-ancestors 'none'",
        )
        self.end_headers()
        if include_body:
            self.wfile.write(body)


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _host_is_loopback(value: str) -> bool:
    """解析 Host 头，判断是否为本机地址（允许带端口）。"""

    text = value.strip().lower()
    if not text:
        return False
    if text.startswith("["):
        end = text.find("]")
        host = text[1:end] if end > 0 else text
    elif text.count(":") == 1:
        host = text.split(":", 1)[0]
    else:
        host = text
    if host in _LOOPBACK_HOSTS:
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _make_handler(
    accounts: _AccountSet,
    logger: logging.Logger,
    usage_aggregator: UsageAggregator | None = None,
    homes: ProviderHomes | None = None,
    budget_usd: float | None = None,
    alert_context_content: bool = False,
    traffic_monitor: TrafficMonitor | None = None,
    alert_store: TrafficAlertStore | None = None,
    housekeeping: HousekeepingMonitor | None = None,
    project_usage: ProjectUsageManager | None = None,
    session_thresholds: SessionSwitchThresholds | None = None,
    scan_dirs: ScanDirsController | None = None,
    health: HealthTracker | None = None,
    history: HistoryDataManager | None = None,
    retention: RetentionController | None = None,
    updates: UpdateChecker | None = None,
    allow_package_cleanup: bool = False,
    redact: RedactController | None = None,
    quota_baselines: ProviderQuotaBaselineStore | None = None,
    quota_cycles: QuotaCycleStore | None = None,
    state_dir: Path | None = None,
    usage_index: Path | None = None,
    writes_enabled: bool = False,
    prompt_indexer: PromptIndexer | None = None,
    content_access: ContentAccessController | None = None,
    content_enabled_fn: Callable[[], bool] | None = None,
    prompt_indexer_fn: Callable[[], PromptIndexer | None] | None = None,
) -> type[BaseHTTPRequestHandler]:
    """为一个 Dashboard 服务创建绑定了依赖的请求处理器类型。"""

    accounts.update_homes(
        {key: tuple((homes or {}).get(key, ())) for key in home_keys()}
    )
    attached_indexer = prompt_indexer
    if prompt_indexer_fn is None and not alert_context_content:
        attached_indexer = None
    context = _DashboardContext(
        accounts=accounts,
        logger=logger,
        usage_aggregator=usage_aggregator,
        prompt_indexer=attached_indexer,
        budget_usd=budget_usd,
        alert_context_content=alert_context_content,
        content_access=content_access,
        content_enabled_fn=content_enabled_fn,
        prompt_indexer_fn=prompt_indexer_fn,
        traffic_monitor=traffic_monitor,
        alert_store=alert_store,
        housekeeping=housekeeping,
        project_usage=project_usage,
        updates=updates,
        allow_package_cleanup=allow_package_cleanup,
        thresholds_in_use=session_thresholds or SessionSwitchThresholds(),
        scan_dirs=scan_dirs,
        health=health,
        history=history,
        retention=retention,
        redact=redact,
        quota_baselines=quota_baselines,
        quota_cycles=quota_cycles,
        state_dir=state_dir,
        usage_index=usage_index,
        writes_enabled=writes_enabled,
    )
    return type(
        "DashboardRequestHandler",
        (DashboardRequestHandler,),
        {"context": context},
    )
