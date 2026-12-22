"""Dashboard HTTP 服务：配置、启动与账号集合热替换。"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Event, RLock, Thread
from typing import Mapping

from ..alert_context import (
    AlertContextRoots,
    configured_alert_context_roots,
)
from ..content_access import ContentAccessController
from ..discovery import default_session_root
from ..project_usage import ProjectUsageManager
from ..prompts import PromptIndexer

from .assets import warm_localized_pages
from ..alerts import (
    TrafficAlertStore,
)
from ..housekeeping import (
    HousekeepingMonitor,
)
from ..health import HealthTracker
from ..providers import (
    ProviderHomesInput,
    resolve_provider_homes,
    update_provider_homes,
)
from ..redact.control import RedactController, dashboard_writable
from ..registry import MultiSessionRegistry
from ..provider_quota_baseline import (
    ProviderQuotaBaselineError,
    ProviderQuotaBaselineStore,
)
from ..quota_cycles import QuotaCycleError, QuotaCycleStore
from ..retention import HistoryDataManager, RetentionController
from ..scan_dirs import ScanDirsController
from ..traffic import TrafficMonitor
from ..updates import (
    DEFAULT_INTERVAL as UPDATE_INTERVAL,
    DEFAULT_TIMEOUT as UPDATE_TIMEOUT,
    UpdateChecker,
)
from ..usage import (
    SessionSwitchThresholds,
    UsageAggregator,
)
from .handler import (
    _make_handler,
)
from .state import (
    _AccountSet,
)


@dataclass(frozen=True)
class DashboardConfig:
    """Dashboard HTTP 服务配置。"""

    host: str = "127.0.0.1"
    port: int = 8765
    budget_usd: float | None = None
    alert_context_content: bool = False
    # 中文注释：常驻 daemon 启动时在后台预先生成英文页面（约 1 秒 CPU）；测试与一次性
    # 场景默认关闭，避免大量短命实例在后台抢 CPU。
    warm_english_pages: bool = False
    # 中文注释：版本更新检查只在给出状态目录时生效（缓存落盘、多进程共享），
    # 一次性构造的 Dashboard（测试、临时预览）不会在后台打网络。
    update_check: bool = True
    # 中文注释：版本/安装残留默认可以在网页上清理（每次仍要勾选 + 确认）；
    # 无人值守或对局域网开放时用 --no-package-cleanup 关掉。
    allow_package_cleanup: bool = True
    update_interval: float = UPDATE_INTERVAL
    update_timeout: float = UPDATE_TIMEOUT

    def __post_init__(self) -> None:
        """校验监听地址和端口。"""

        if not self.host.strip():
            raise ValueError("dashboard host 不能为空")
        if not 0 <= self.port <= 65535:
            raise ValueError("dashboard port 必须在 0 到 65535 之间")
        if self.alert_context_content and self.host not in {
            "127.0.0.1",
            "::1",
            "localhost",
        }:
            raise ValueError("内容摘要只能在本机监听地址启用")
        if self.budget_usd is not None and self.budget_usd <= 0:
            raise ValueError("budget_usd 必须大于 0")
        if self.update_interval <= 0:
            raise ValueError("update_interval 必须大于 0")
        if self.update_timeout <= 0:
            raise ValueError("update_timeout 必须大于 0")


class _DashboardHTTPServer(ThreadingHTTPServer):
    """允许快速重启且不让请求线程阻塞主监控退出的 HTTP 服务。"""

    allow_reuse_address = True
    daemon_threads = True


class DashboardServer:
    """提供 Dashboard 状态、用量数据和告警历史的本地 HTTP 服务。"""

    def __init__(
        self,
        registry: MultiSessionRegistry | None = None,
        config: DashboardConfig | None = None,
        logger: logging.Logger | None = None,
        registries: Mapping[str, MultiSessionRegistry] | None = None,
        account_metadata: Mapping[str, Mapping[str, str | None]] | None = None,
        usage_aggregator: UsageAggregator | None = None,
        homes: ProviderHomesInput | None = None,
        traffic_monitor: TrafficMonitor | None = None,
        alert_store: TrafficAlertStore | None = None,
        housekeeping: HousekeepingMonitor | None = None,
        project_usage: ProjectUsageManager | None = None,
        session_thresholds: SessionSwitchThresholds | None = None,
        scan_dirs: ScanDirsController | None = None,
        health: HealthTracker | None = None,
        history: HistoryDataManager | None = None,
        retention: RetentionController | None = None,
        state_dir: Path | str | None = None,
        redact: RedactController | None = None,
        prompt_indexer: PromptIndexer | None = None,
    ) -> None:
        if registries is not None and registry is not None:
            raise ValueError("registry 和 registries 只能传入一个")
        if registry is not None:
            registries = {"codex": registry}
        # 中文注释：没有 Codex 账号时允许空注册表，Dashboard 仍然展示
        # Grok / Kimi / DSH / Claude Code / Command Code 的状态。
        self.registries = dict(registries or {})
        self.account_metadata = dict(account_metadata or {})
        self.registry = next(iter(self.registries.values()), None)
        self.config = config or DashboardConfig()
        self.logger = logger or logging.getLogger(__name__)
        # 中文注释：未给出的 provider 自动探测本机默认目录。
        self.homes = resolve_provider_homes(homes, auto_detect=True)
        self.traffic_monitor = traffic_monitor
        self.alert_store = alert_store
        self.housekeeping = housekeeping
        self.project_usage = project_usage
        self.scan_dirs = scan_dirs
        self.health = health
        self.history = history
        self.retention = retention
        self.redact = redact
        self.session_thresholds = session_thresholds or SessionSwitchThresholds()
        self.usage_aggregator = usage_aggregator or UsageAggregator(homes=self.homes)
        # 中文注释：版本检查与 CLI 共用状态目录里的缓存文件；没有状态目录时
        # 直接关闭，避免临时构造的 Dashboard 在后台发请求。
        self.state_dir = (
            Path(state_dir).expanduser() if state_dir is not None else None
        )
        if self.project_usage is None and self.state_dir is not None:
            # 中文注释：单账号模式没有独立的 housekeeping 时，项目仍可从用量
            # 索引和手动列表发现；扫描与删除沿用同一套本机写权限检查。
            self.project_usage = ProjectUsageManager(
                self.state_dir,
                housekeeping=self.housekeeping,
                usage_index=self.state_dir / "usage-index.sqlite3",
                logger=self.logger,
            )
        # 中文注释：非 Codex 额度按面板观察建立每日基线；没有状态目录时保持原行为。
        self.quota_baselines: ProviderQuotaBaselineStore | None = None
        self.quota_cycles: QuotaCycleStore | None = None
        if self.state_dir is not None:
            try:
                self.quota_baselines = ProviderQuotaBaselineStore(self.state_dir)
            except ProviderQuotaBaselineError:
                self.logger.warning("provider 今日额度基线库不可用，已降级")
            try:
                self.quota_cycles = QuotaCycleStore(self.state_dir)
            except QuotaCycleError:
                self.logger.warning("额度周期库不可用，已降级")
        self.updates = UpdateChecker(
            state_dir=self.state_dir,
            interval=self.config.update_interval,
            timeout=self.config.update_timeout,
            enabled=bool(self.config.update_check and self.state_dir is not None),
        )
        # 中文注释：handler 闭包只持有这个容器；扫描目录变化导致账号增减时
        # 由 update_accounts 热替换内容，无需重启 HTTP 服务。
        self._accounts = _AccountSet(self.registries, self.account_metadata)
        # 中文注释：内容开关关闭时不建索引，也不接管调用方传入的索引器。
        # 没有状态目录时同样不自动建库，避免测试里的短命服务去扫本机会话。
        # Web 配置优先于 --alert-context-content；非本机监听时控制器会强制关闭。
        self._indexer_lock = RLock()
        self.prompt_indexer: PromptIndexer | None = None
        self.content_access: ContentAccessController | None = None
        if self.state_dir is not None:
            self.content_access = ContentAccessController(
                self.state_dir,
                cli_enabled=self.config.alert_context_content,
                writable=dashboard_writable(self.config.host),
                on_change=self._apply_content_access,
                logger=self.logger,
            )
        if self.content_enabled():
            if prompt_indexer is not None:
                self.prompt_indexer = prompt_indexer
            else:
                self.prompt_indexer = self._new_prompt_indexer()
        self._server: _DashboardHTTPServer | None = None
        self._thread: Thread | None = None
        self._update_thread: Thread | None = None
        self._update_stop = Event()

    @property
    def address(self) -> tuple[str, int]:
        """返回实际监听地址；端口为 0 时返回系统分配的端口。"""

        if self._server is None:
            return self.config.host, self.config.port
        raw_host, raw_port = self._server.server_address[:2]
        return str(raw_host), int(raw_port)

    def update_accounts(
        self,
        registries: Mapping[str, MultiSessionRegistry],
        account_metadata: Mapping[str, Mapping[str, str | None]] | None,
    ) -> None:
        """热替换注册表与账号元数据；扫描目录调整后账号集合会随之变化。"""

        self.registries = dict(registries)
        self.account_metadata = dict(account_metadata or {})
        self.registry = next(iter(self.registries.values()), None)
        self._accounts.update(self.registries, self.account_metadata)

    def start(self) -> None:
        """绑定地址并启动 Dashboard 请求线程。"""

        if self._server is not None:
            return
        handler = _make_handler(
            self._accounts,
            self.logger,
            self.usage_aggregator,
            homes=self.homes,
            budget_usd=self.config.budget_usd,
            alert_context_content=self.config.alert_context_content,
            traffic_monitor=self.traffic_monitor,
            alert_store=self.alert_store,
            housekeeping=self.housekeeping,
            project_usage=self.project_usage,
            session_thresholds=self.session_thresholds,
            scan_dirs=self.scan_dirs,
            health=self.health,
            history=self.history,
            retention=self.retention,
            updates=self.updates,
            allow_package_cleanup=self.config.allow_package_cleanup,
            redact=self.redact,
            quota_baselines=self.quota_baselines,
            quota_cycles=self.quota_cycles,
            state_dir=self.state_dir,
            usage_index=(
                self.state_dir / "usage-index.sqlite3"
                if self.state_dir is not None
                else None
            ),
            writes_enabled=dashboard_writable(self.config.host),
            prompt_indexer=self.current_prompt_indexer(),
            content_access=self.content_access,
            content_enabled_fn=self.content_enabled,
            prompt_indexer_fn=self.current_prompt_indexer,
        )
        indexer = self.current_prompt_indexer()
        if indexer is not None:
            indexer.ensure()
        server = _DashboardHTTPServer(
            (self.config.host, self.config.port),
            handler,
        )
        self._server = server
        if self.updates.enabled:
            # 中文注释：先立刻抓一次（页面打开时横幅就有数据），之后按 interval 复查；
            # 结果写进状态目录缓存，一次性 CLI 命令直接复用，不用自己联网。
            self._update_stop.clear()
            self._update_thread = Thread(
                target=self._update_loop,
                name="a-token-monitor-update-checker",
                daemon=True,
            )
            self._update_thread.start()
        # 中文注释：英文页面整页翻译约 1 秒，后台预热后首个英文请求直接命中缓存；
        # 缓存是进程级的，重复启动不会重复计算。
        if self.config.warm_english_pages:
            Thread(
                target=warm_localized_pages,
                name="a-token-monitor-dashboard-warmup",
                daemon=True,
            ).start()
        self._thread = Thread(
            target=server.serve_forever,
            name="a-token-monitor-dashboard",
            daemon=True,
        )
        self._thread.start()

    def update_homes(self, homes: ProviderHomesInput) -> None:
        """热更新额度、活动会话和告警详情请求使用的数据目录。

        给出的 provider（含空元组）替换，未给出或 None 的保持不变。
        """

        self.homes = update_provider_homes(self.homes, homes)
        self.usage_aggregator.update_homes(self.homes)
        self._accounts.update_homes(self.homes)

    def _update_loop(self) -> None:
        """后台周期检查版本更新；首轮立即执行，之后按配置间隔复查。"""

        while True:
            try:
                self.updates.refresh()
            except Exception:  # noqa: BLE001 - 检查失败只记录，不影响监控
                self.logger.exception("版本更新检查失败")
            if self._update_stop.wait(self.config.update_interval):
                return

    def close(self) -> None:
        """停止 HTTP 服务并等待请求线程退出。"""

        server = self._server
        thread = self._thread
        update_thread = self._update_thread
        self._server = None
        self._thread = None
        self._update_thread = None
        # 中文注释：先让后台检查线程退出，避免它在服务关闭后还写缓存文件。
        self._update_stop.set()
        if update_thread is not None:
            update_thread.join(timeout=2)
        if server is not None:
            server.shutdown()
            server.server_close()
            if thread is not None:
                thread.join(timeout=2)
        with self._indexer_lock:
            indexer = self.prompt_indexer
            self.prompt_indexer = None
        if indexer is not None:
            indexer.close()
        if self.project_usage is not None:
            self.project_usage.cancel()
        self.usage_aggregator.close()

    def content_enabled(self) -> bool:
        """当前请求是否应返回提问原文和告警内容摘要。"""

        if self.content_access is not None:
            return self.content_access.effective()[0]
        return self.config.alert_context_content

    def current_prompt_indexer(self) -> PromptIndexer | None:
        """返回此刻正在用的提问索引器；关闭开关后为 None。"""

        with self._indexer_lock:
            return self.prompt_indexer

    def _new_prompt_indexer(self) -> PromptIndexer | None:
        if self.state_dir is None:
            return None
        try:
            return PromptIndexer(
                self.state_dir / "prompts.sqlite3",
                self._prompt_roots,
            )
        except (OSError, sqlite3.DatabaseError):
            self.logger.warning("提问索引不可用，已降级", exc_info=True)
            return None

    def _apply_content_access(self, enabled: bool) -> None:
        """按 Web 开关热启停提问索引；close() 之后的实例不能再复用。"""

        closing: PromptIndexer | None = None
        starting: PromptIndexer | None = None
        with self._indexer_lock:
            if enabled:
                if self.prompt_indexer is None:
                    self.prompt_indexer = self._new_prompt_indexer()
                starting = self.prompt_indexer
            else:
                closing = self.prompt_indexer
                self.prompt_indexer = None
        # 中文注释：close() 最多等后台线程 2 秒，放到锁外，避免检索请求卡住。
        if closing is not None:
            closing.close()
        if starting is not None and self._server is not None:
            starting.ensure()

    def _prompt_roots(self) -> AlertContextRoots:
        """按当前账号目录生成提问索引的扫描根。热更新后下一轮才会读到新目录。"""

        homes = self._accounts.provider_homes()
        _, metadata_map = self._accounts.snapshot()
        codex_roots: list[Path] = []
        for meta in metadata_map.values():
            home = (meta or {}).get("codex_home")
            if home:
                codex_roots.append(Path(str(home)).expanduser() / "sessions")
        if self.scan_dirs is None and not codex_roots:
            codex_roots.append(default_session_root())
        return configured_alert_context_roots(
            codex_sessions=tuple(codex_roots),
            homes=homes,
        )

    def __enter__(self) -> "DashboardServer":
        """进入上下文并启动服务。"""

        self.start()
        return self

    def __exit__(self, *args: object) -> None:
        """退出上下文并关闭服务。"""

        self.close()
