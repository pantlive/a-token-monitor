"""本地 Dashboard 的 HTTP 接口测试。"""

from __future__ import annotations

import base64
import json
import os
import re
import shutil
import struct
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from threading import Event, Thread
import zlib
from pathlib import Path
from unittest import mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from xml.etree import ElementTree

from a_token_monitor.alerts import TrafficAlertStore
from a_token_monitor.claude import ClaudeAccount
from a_token_monitor.housekeeping import (
    AuditTarget,
    DiskThresholds,
    HousekeepingMonitor,
)
from a_token_monitor.dashboard import favicon as favicon_module
from a_token_monitor.accounts import CodexAccount, read_codex_plan_type
from a_token_monitor.usage import calendar_day_start

from a_token_monitor.dashboard import (
    _BASE_CSS,
    _DASHBOARD_CSS,
    _DASHBOARD_HTML,
    _RESPONSIVE_CSS,
    _FAVICON_GLYPHS,
    _SETTINGS_HTML,
    _quota_summary,
    _brand_mark_svg,
    DashboardConfig,
    DashboardServer,
    _favicon_ico,
    _favicon_svg,
    _favicon_token,
    build_multi_dashboard_state,
    favicon_response,
)
from a_token_monitor.dashboard.handler import (
    DashboardRequestHandler,
    _auto_banked_resets,
    _DashboardContext,
    _STATE_CACHE_TTL_SECONDS,
    _STATE_REFRESH_BACKOFF_SECONDS,
)
from a_token_monitor.dashboard import state as dashboard_state
from a_token_monitor.dashboard.state import SPEED_KEYS_FIELD, _RecentFileCache
from a_token_monitor.health import HealthTracker
from a_token_monitor.i18n import substitute
from a_token_monitor.retention import RetentionController, RetentionError
from a_token_monitor.speed import SpeedTracker
from a_token_monitor.updates import ISSUES_URL, PROJECT_URL, RELEASES_URL
from a_token_monitor.multi_models import (
    DetectionConfidence,
    SessionStatus,
    TrackedSession,
)
from a_token_monitor.quota import QuotaDayBaseline, QuotaSnapshot, QuotaWindow
from a_token_monitor.local_time import local_day_key, local_day_start
from a_token_monitor.providers import home_keys
from a_token_monitor.provider_quota_baseline import (
    ProviderQuotaBaselineError,
    ProviderQuotaBaselineStore,
)
from _provider_patch import patch_provider
from a_token_monitor.registry import MultiSessionRegistry, RegistryError
from a_token_monitor.scan_dirs import ScanDirsController
from a_token_monitor.traffic import TrafficAlert
from a_token_monitor.usage import UsageAggregator


class DashboardTests(unittest.TestCase):
    """验证网页只展示额度、会话和用量状态。"""

    def setUp(self) -> None:
        from a_token_monitor import grok as grok_module

        grok_module._clear_quota_cache()
        patcher = mock.patch.object(
            grok_module, "_http_get_json", return_value=(0, None)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(grok_module._clear_quota_cache)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证页面脚本")
    def test_localized_javascript_is_valid(self) -> None:
        """两种语言的真实脚本都必须可解析，防止译文引号破坏页面。"""

        for page in (_DASHBOARD_HTML, _SETTINGS_HTML):
            for language in ("zh", "en"):
                scripts = re.findall(
                    r"<script(?:\s[^>]*)?>(.*?)</script>",
                    substitute(page, language),
                    re.S,
                )
                for index, script in enumerate(scripts):
                    with self.subTest(language=language, script=index):
                        result = subprocess.run(
                            [shutil.which("node"), "--check"],
                            input=script,
                            text=True,
                            capture_output=True,
                            timeout=10,
                        )
                        self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证账号刷新按钮")
    def test_account_refresh_button_is_icon_only(self) -> None:
        """账号卡片的刷新按钮只含 SVG 和英文标签，不能把账号名/汉字写进按钮。"""

        helper = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index(
                "  const accountRefreshButton ="
            ): _DASHBOARD_HTML.index("  const renderAccounts =")
        ]
        script = f"{helper}\nconsole.log(accountRefreshButton());\n"
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        button = result.stdout
        self.assertIn("data-account-refresh", button)
        self.assertIn("<svg", button)
        self.assertIn('type="button"', button)
        self.assertIn('aria-label="Refresh"', button)
        self.assertIn('title="Refresh"', button)
        self.assertNotRegex(button, r"[\u4e00-\u9fff]")

    def test_account_cards_render_refresh_button(self) -> None:
        """每个账号卡片模板都带一个刷新按钮和包裹速度徽标的 .account-actions。"""

        page = _DASHBOARD_HTML
        start = page.index("  const renderAccounts =")
        end = page.index("  // 运行健康徽标", start)
        render_accounts = page[start:end]
        self.assertIn('class="account-actions"', render_accounts)
        self.assertEqual(render_accounts.count("${accountRefreshButton()}"), 1)
        self.assertIn("[data-account-refresh]", render_accounts)
        self.assertIn('class="account-speed-note"', render_accounts)
        self.assertIn("${speedBadge(account.speed)}${accountRefreshButton()}", render_accounts)
        self.assertIn("${escapeHtml(activeCount)} 个活动", render_accounts)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证速度徽标分行")
    def test_speed_badge_splits_main_and_note(self) -> None:
        """主行只含折线与 tps；TTFT 和多久以前在附注行用 · 连接。"""

        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        renderer = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const formatTtft =") : _DASHBOARD_HTML.index(
                "  // 中文注释：token 单元格"
            )
        ]
        script = (
            helpers
            + renderer
            + """
const live = {tps: 42, ttft_ms: 1200, live: true, history: [10, 20, 30]};
const stale = {tps: 18, ttft_ms: 800, live: false, age_seconds: 90, history: [8, 12], approx: true};
const tooOld = {tps: 9, live: false, age_seconds: 4000, history: [1]};
console.log(JSON.stringify({
  empty: speedBadge(null),
  emptyNote: speedNote(null),
  main: speedBadge(live),
  note: speedNote(live),
  staleMain: speedBadge(stale),
  staleNote: speedNote(stale),
  tooOld: speedBadge(tooOld),
  tooOldNote: speedNote(tooOld)
}));
"""
        )
        for language in ("zh", "en"):
            with self.subTest(language=language):
                result = subprocess.run(
                    [shutil.which("node"), "-e", substitute(script, language)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                payload = json.loads(result.stdout)
                self.assertEqual(payload["empty"], "")
                self.assertEqual(payload["emptyNote"], "")
                self.assertIn("account-speed", payload["main"])
                self.assertIn("speed-tps", payload["main"])
                self.assertIn("speed-spark", payload["main"])
                self.assertIn("TTFT", payload["main"])
                self.assertNotIn("TTFT", payload["main"].split(">", 1)[1])
                self.assertNotIn("speed-note", payload["main"])
                self.assertTrue(payload["note"].startswith("TTFT "))
                self.assertNotIn(" · ", payload["note"])
                self.assertIn("≈", payload["staleMain"])
                self.assertIn("TTFT ", payload["staleNote"])
                self.assertIn(" · ", payload["staleNote"])
                self.assertEqual(payload["tooOld"], "")
                self.assertEqual(payload["tooOldNote"], "")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证旧额度提示")
    def test_account_cards_explain_stale_quota(self) -> None:
        """执行真实账号渲染，旧值带时间及固定原因，恢复后去掉标签。"""

        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        renderer = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaStaleBadge =") : _DASHBOARD_HTML.index(
                "  // 运行健康徽标"
            )
        ]
        script = (
            helpers
            + renderer
            + """
const assert = require('node:assert/strict');
const card = {innerHTML: '', dataset: {}, querySelectorAll: () => []};
const document = {getElementById: (id) => id === 'account-list' ? card : {}};
const accountProfileLabel = (value) => value;
const accountProductLabel = () => 'Claude Code';
const planLabel = (value) => value || '';
const distinctSorted = (values) => [...new Set(values.filter(Boolean))].sort();
const subscriptionInitials = () => 'CC';
const speedBadge = () => '';
const speedNote = () => '';
const renderQuotaRows = () => '额度行';
const renderSessionTable = () => '';
Date.now = () => 1600 * 1000;
for (const [reason, expected] of Object.entries({
  credentials_expired: '凭据已过期或续期失败，显示上次成功读取的额度',
  rate_limited: '额度接口限流，退避期间显示上次成功读取的额度',
  app_server_unavailable: 'Codex App Server 不可用，显示本地日志中的旧额度，实际用量可能更高',
  unavailable: '额度接口暂不可用，显示上次成功读取的额度',
  '<img src=x onerror=alert(1)>': '额度接口暂不可用，显示上次成功读取的额度'
})) {
  renderAccounts({accounts: [{name: 'example'}], quotas: [{
    account: 'example', observed_at: 1000,
    metadata: {stale: '1', stale_reason: reason}
  }]});
  assert.ok(card.innerHTML.includes('10 分钟前'));
  assert.ok(card.innerHTML.includes(expected));
  assert.ok(card.innerHTML.includes('class="quota-badge"'));
  assert.ok(!card.innerHTML.includes('<img'));
}
assert.equal(quotaStaleBadge([{observed_at: 1700, metadata: {stale: '1'}}], 1600)
  .includes('0 分钟前'), true);
renderAccounts({accounts: [{name: 'example'}], quotas: [{account: 'example', metadata: {}}]});
assert.ok(!card.innerHTML.includes('分钟前'));
assert.equal(card.dataset.count, '1');
renderAccounts({accounts: [{name: 'a'}, {name: 'b'}], quotas: [{account: 'c', metadata: {}}]});
assert.equal(card.dataset.count, '3');
renderAccounts({accounts: [], quotas: []});
assert.equal(card.dataset.count, '0');
"""
        )
        for language in ("zh", "en"):
            with self.subTest(language=language):
                result = subprocess.run(
                    [shutil.which("node"), "-e", substitute(script, language)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证账号卡片排序")
    def test_account_cards_keep_dragged_order(self) -> None:
        """卡片按本地保存的顺序渲染；拖动期间定时刷新不能重绘卡片。"""

        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        renderer = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaStaleBadge =") : _DASHBOARD_HTML.index(
                "  // 运行健康徽标"
            )
        ]
        script = (
            helpers
            + renderer
            + """
const assert = require('node:assert/strict');
const card = {innerHTML: '', dataset: {}, querySelectorAll: () => []};
const document = {getElementById: (id) => id === 'account-list' ? card : {}};
const stored = {};
const window = {localStorage: {
  getItem: (key) => stored[key] ?? null,
  setItem: (key, value) => { stored[key] = String(value); },
}};
const accountProfileLabel = (value) => value;
const accountProductLabel = () => 'Claude Code';
const planLabel = (value) => value || '';
const distinctSorted = (values) => [...new Set(values.filter(Boolean))].sort();
const subscriptionInitials = () => 'CC';
const speedBadge = () => '';
const speedNote = () => '';
const renderQuotaRows = () => '';
const renderSessionTable = () => '';
const rendered = () => [...card.innerHTML.matchAll(/data-account-name="([^"]*)"/g)].map((match) => match[1]);

const names = ['a', 'b', 'c'];
assert.deepEqual(orderAccountNames(names, ['c', 'a', 'b']), ['c', 'a', 'b']);
assert.deepEqual(orderAccountNames(names, ['b']), ['b', 'a', 'c']);
assert.deepEqual(orderAccountNames(names, ['gone', 'c', 'c']), ['c', 'a', 'b']);
for (const saved of [[], null, undefined, 'cba', {a: 1}]) {
  assert.deepEqual(orderAccountNames(names, saved), names);
}

const state = {accounts: [{name: 'a'}, {name: 'b'}, {name: '<"x">'}]};
for (const broken of ['not json', '{"a":1}']) {
  stored[ACCOUNT_ORDER_STORAGE_KEY] = broken;
  renderAccounts(state);
  assert.deepEqual(rendered(), ['a', 'b', '&lt;&quot;x&quot;&gt;']);
}
writeAccountOrder(['<"x">', 'b']);
renderAccounts(state);
assert.deepEqual(rendered(), ['&lt;&quot;x&quot;&gt;', 'b', 'a']);
assert.equal(card.innerHTML.split('class="account-drag-handle"').length - 1, 3);

const before = card.innerHTML;
accountDragActive = true;
renderAccounts({accounts: [{name: 'new'}]});
assert.equal(card.innerHTML, before);
assert.equal(pendingAccountState.accounts[0].name, 'new');
accountDragActive = false;

window.localStorage.setItem = () => { throw new Error('quota'); };
writeAccountOrder(['a', 'b']);
renderAccounts(state);
assert.deepEqual(rendered(), ['a', 'b', '&lt;&quot;x&quot;&gt;']);

// 只用到 children / insertBefore 的假节点，核对换位结果且被拖节点从未移出。
const parent = {children: [], insertBefore(node, reference) {
  assert.notEqual(node, dragged);
  this.children.splice(this.children.indexOf(node), 1);
  const index = reference ? this.children.indexOf(reference) : this.children.length;
  this.children.splice(index, 0, node);
}};
let dragged;
const make = (id) => ({id, parentElement: parent, get nextElementSibling() {
  return parent.children[parent.children.indexOf(this) + 1] || null;
}});
for (let from = 0; from < 4; from += 1) {
  for (let to = 0; to <= 4; to += 1) {
    const items = ['p', 'q', 'r', 's'].map(make);
    parent.children = [...items];
    dragged = items[from];
    const expected = items.filter((item) => item !== dragged);
    expected.splice(to > from ? to - 1 : to, 0, dragged);
    assert.equal(moveAccountCard(dragged, items[to] || null), to !== from && to !== from + 1);
    assert.deepEqual(parent.children.map((item) => item.id), expected.map((item) => item.id));
  }
}
"""
        )
        for language in ("zh", "en"):
            with self.subTest(language=language):
                source = substitute(script, language)
                result = subprocess.run(
                    [shutil.which("node"), "-e", source],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(
            'title="Drag to reorder cards"', substitute(renderer, "en")
        )

    def test_account_drag_handle_styles(self) -> None:
        self.assertIn(".account-drag-handle {", _DASHBOARD_CSS)
        self.assertIn("touch-action: none;", _DASHBOARD_CSS)
        self.assertIn(".account-block.is-dragging {", _DASHBOARD_CSS)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证账号卡片分组排序")
    def test_account_cards_with_quota_windows_first(self) -> None:
        """有额度窗口的账号卡片排在前面，组内仍服从拖动顺序。"""

        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        renderer = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaStaleBadge =") : _DASHBOARD_HTML.index(
                "  // 运行健康徽标"
            )
        ]
        script = (
            helpers
            + renderer
            + """
const assert = require('node:assert/strict');
const card = {innerHTML: '', dataset: {}, querySelectorAll: () => []};
const document = {getElementById: (id) => id === 'account-list' ? card : {}};
const stored = {};
const window = {localStorage: {
  getItem: (key) => stored[key] ?? null,
  setItem: (key, value) => { stored[key] = String(value); },
}};
const accountProfileLabel = (value) => value;
const accountProductLabel = () => 'Claude Code';
const planLabel = (value) => value || '';
const distinctSorted = (values) => [...new Set(values.filter(Boolean))].sort();
const subscriptionInitials = () => 'CC';
const speedBadge = () => '';
const speedNote = () => '';
const renderQuotaRows = () => '';
const renderSessionTable = () => '';
const rendered = () => [...card.innerHTML.matchAll(/data-account-name="([^"]*)"/g)].map((match) => match[1]);
const windowOf = (name) => ({account: name, windows: [{limit_id: 'primary', name: 'primary'}]});

const names = ['a', 'b', 'c'];

// a. 只有 c 有额度窗口，没保存顺序时 c 排到最前面，组内保持原顺序。
assert.deepEqual(
  orderAccountNamesByQuota(names, [], [windowOf('c')]),
  ['c', 'a', 'b']
);

// b. 保存顺序 ['b','a','c'] 且 a、c 都有窗口：组内按保存顺序，无窗口的 b 排后面。
assert.deepEqual(
  orderAccountNamesByQuota(names, ['b', 'a', 'c'], [windowOf('a'), windowOf('c')]),
  ['a', 'c', 'b']
);

// c. windows 为空数组或缺失都算没有额度窗口。
assert.deepEqual(
  orderAccountNamesByQuota(names, [], [
    {account: 'a', windows: []},
    {account: 'b'}
  ]),
  ['a', 'b', 'c']
);

// d. quota 没有 account 字段时归到 codex。
assert.deepEqual(
  orderAccountNamesByQuota(['codex', 'a'], [], [{windows: [{limit_id: 'primary'}]}]),
  ['codex', 'a']
);
assert.equal(accountHasQuotaWindows('codex', [{windows: [{}]}]), true);
assert.equal(accountHasQuotaWindows('codex', [{windows: []}]), false);
assert.equal(accountHasQuotaWindows('codex', [{}]), false);
assert.equal(accountHasQuotaWindows('codex', null), false);

// e. 真正渲染一次，data-account-name 的顺序按分组规则来。
stored[ACCOUNT_ORDER_STORAGE_KEY] = JSON.stringify(['b', 'a', 'c']);
renderAccounts({
  accounts: [{name: 'a'}, {name: 'b'}, {name: 'c'}],
  quotas: [windowOf('c')],
  sessions: []
});
// 组内仍按保存顺序：b 排在 a 前面，只是有窗口的 c 提到最前。
assert.deepEqual(rendered(), ['c', 'b', 'a']);

// 跨组拖动：没有额度窗口的卡片被拖到有窗口的卡片前面，松手后立刻回到本组。
renderAccounts({
  accounts: [{name: 'a'}, {name: 'b'}],
  quotas: [windowOf('a')],
  sessions: []
});
assert.deepEqual(rendered(), ['a', 'b']);
const dragParent = {children: [], insertBefore(node, reference) {
  this.children.splice(this.children.indexOf(node), 1);
  const index = reference ? this.children.indexOf(reference) : this.children.length;
  this.children.splice(index, 0, node);
}};
const dragCard = (name) => ({dataset: {accountName: name}, parentElement: dragParent, get nextElementSibling() {
  return dragParent.children[dragParent.children.indexOf(this) + 1] || null;
}, get previousElementSibling() {
  return dragParent.children[dragParent.children.indexOf(this) - 1] || null;
}});
dragParent.children = [dragCard('a'), dragCard('b')];
const dragContainer = {querySelectorAll: (selector) => selector === '.account-block' ? dragParent.children : []};
const handle = {
  closest: (selector) => selector === '.account-block' ? dragParent.children[1] : null,
  scrollIntoView: () => {}
};
moveAccountCardByKey({key: 'ArrowUp', preventDefault: () => {}}, dragContainer, handle);
// DOM 里 b 确实挪到了 a 前面，但重画后 b 立刻回到本组末尾。
assert.deepEqual(dragParent.children.map((item) => item.dataset.accountName), ['b', 'a']);
assert.deepEqual(rendered(), ['a', 'b']);
"""
        )
        for language in ("zh", "en"):
            with self.subTest(language=language):
                result = subprocess.run(
                    [shutil.which("node"), "-e", substitute(script, language)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证额度重置文案")
    def test_quota_reset_shows_days_hours_and_minutes(self) -> None:
        """长额度窗口先拆出天数，再用「h + m」紧凑展示，不再只堆成几千分钟。"""

        helper = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const formatReset ="): _DASHBOARD_HTML.index(
                "  const formatPercent ="
            )
        ]
        script = (
            "const formatTime = () => 'T';\n"
            "const now = 1_700_000_000_000;\n"
            "Date.now = () => now;\n"
            f"{helper}\n"
            "const at = (minutes) => formatReset(now / 1000 + minutes * 60);\n"
            "console.log(JSON.stringify([at(6996), at(1440), at(1470), at(3000), at(204), at(61), at(30), at(120), at(-1)]));\n"
        )
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            [
                "T （4 天 20h 36m 后）",
                "T （1 天后）",
                "T （1 天 30m 后）",
                "T （2 天 2h 后）",
                "T （3h 24m 后）",
                "T （1h 1m 后）",
                "T （30 分钟后）",
                "T （2 小时后）",
                "T （已到时间）",
            ],
        )

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证额度预测文案")
    def test_quota_forecast_text_only_covers_five_hours_and_week(self) -> None:
        """只有 5 小时 / 周窗口展示预测，其余周期或状态不显示。"""

        helper = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaForecastText ="): _DASHBOARD_HTML.index(
                "  const renderQuotaRow ="
            )
        ]
        script = (
            "const quotaPeriod = (window) => window.period;\n"
            "const formatTime = (seconds) => `T${seconds}`;\n"
            f"{helper}\n"
            "const windows = [\n"
            "  {period: 'five_hours', projection_status: 'before_reset', projected_exhausted_at: 123},\n"
            "  {period: 'week', projection_status: 'after_reset'},\n"
            "  {period: 'month', projection_status: 'before_reset', projected_exhausted_at: 123},\n"
            "  {period: 'five_hours', projection_status: 'exhausted'},\n"
            "];\n"
            "console.log(JSON.stringify(windows.map(quotaForecastText)));\n"
        )
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            [
                "按此速度，预计 T123 用完",
                "按此速度，能撑到重置",
                "",
                "",
            ],
        )

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证实际页面渲染")
    def test_alert_context_renders_purpose_instead_of_commands(self) -> None:
        """执行真实渲染函数，展示目的、证据和对象，隐藏工具与命令。"""

        # 中文注释：直接提取产品代码，避免另写一份渲染逻辑作为测试。
        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        sizes = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const formatDataSize =") : _DASHBOARD_HTML.index(
                "  const formatCredits ="
            )
        ]
        renderer = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index(
                "  const ALERT_CONTEXT_REASONS ="
            ) : _DASHBOARD_HTML.index("  const renderAlertContextRow =")
        ]
        context = {
            "found": True,
            "content_enabled": False,
            "activity_summary": ["发起图片上传", "发起代码推送"],
            "events": [
                {
                    "kind": "tool",
                    "label": "exec → exec_command",
                    "detail": "curl -T file.png",
                    "activities": [{"summary": "发起图片上传", "basis": "parameters"}],
                },
                {
                    "kind": "tool_output",
                    "label": "exec → exec_command",
                    "activities": [
                        {
                            "summary": "发起图片上传",
                            "basis": "parameters",
                            "phase": "result",
                        }
                    ],
                },
                {"kind": "tool", "label": ""},
                {
                    "kind": "tool",
                    "activities": [
                        {
                            "summary": '<img src=x onerror="alert(1)">',
                            "basis": "unknown",
                        }
                    ],
                },
            ],
        }
        result = subprocess.run(
            [shutil.which("node"), "--input-type=module"],
            input=(
                helpers
                + sizes
                + renderer
                + f"process.stdout.write(renderAlertContext({json.dumps(context)}));"
            ),
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        self.assertIn("发起图片上传", result.stdout)
        self.assertIn("发起代码推送", result.stdout)
        self.assertIn("执行结果", result.stdout)
        self.assertIn("用途无法判断", result.stdout)
        self.assertIn("根据参数判断", result.stdout)
        self.assertIn("行为类别仍可见", result.stdout)
        self.assertNotIn("exec_command", result.stdout)
        self.assertNotIn("curl", result.stdout)
        self.assertIn("&lt;img", result.stdout)
        self.assertNotIn("<img", result.stdout)

    def test_aggregates_quotas_without_mixing_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            personal = MultiSessionRegistry(root / "personal-state")
            company = MultiSessionRegistry(root / "company-state")
            personal.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type="plus",
                    source="personal-app-server",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=20,
                            window_minutes=300,
                            resets_at=200,
                        ),
                    ),
                )
            )
            company.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type="plus",
                    source="company-app-server",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=80,
                            window_minutes=300,
                            resets_at=300,
                        ),
                    ),
                )
            )
            personal.upsert_session(
                TrackedSession(
                    thread_id="personal-thread",
                    session_id="personal-session",
                    jsonl_path=None,
                    cwd=str(root),
                    source="cli",
                    status=SessionStatus.RUNNING,
                    confidence=DetectionConfidence.APP_SERVER,
                    first_seen_at=90,
                    last_seen_at=100,
                )
            )

            state = build_multi_dashboard_state(
                {"personal": personal, "company": company}
            )

        self.assertEqual(
            [(item["account"], item["source"]) for item in state["quotas"]],
            [
                ("personal", "personal-app-server"),
                ("company", "company-app-server"),
            ],
        )
        self.assertIsNone(state["quota"])
        self.assertEqual(state["sessions"][0]["account"], "personal")

    def test_groups_profiles_by_real_account_id(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            personal = MultiSessionRegistry(root / "personal-state")
            work = MultiSessionRegistry(root / "work-state")
            for registry, observed_at in ((personal, 100), (work, 110)):
                registry.save_quota(
                    QuotaSnapshot(
                        observed_at=observed_at,
                        plan_type="plus",
                        source="app-server",
                        windows=(
                            QuotaWindow(
                                limit_id="codex",
                                name="primary",
                                used_percent=20,
                                window_minutes=300,
                                resets_at=200,
                            ),
                        ),
                    )
                )
            for registry, thread_id in (
                (personal, "personal-thread"),
                (work, "work-thread"),
            ):
                registry.upsert_session(
                    TrackedSession(
                        thread_id=thread_id,
                        session_id=thread_id,
                        jsonl_path=None,
                        cwd=str(root),
                        source="cli",
                        status=SessionStatus.RUNNING,
                        confidence=DetectionConfidence.PERSISTED,
                        first_seen_at=90,
                        last_seen_at=100,
                    )
                )

            state = build_multi_dashboard_state(
                {"codex": personal, "codex-work": work},
                account_metadata={
                    "codex": {
                        "account_id": "same-account",
                        "profile_name": "codex",
                        "codex_home": str(root / ".codex"),
                    },
                    "codex-work": {
                        "account_id": "same-account",
                        "profile_name": "codex-work",
                        "codex_home": str(root / ".codex-work"),
                    },
                },
            )

        self.assertEqual([item["name"] for item in state["accounts"]], ["same-account"])
        self.assertEqual(
            {item["name"] for item in state["accounts"][0]["profiles"]},
            {"codex", "codex-work"},
        )
        self.assertEqual(len(state["quotas"]), 1)
        self.assertEqual(
            {item["profile_name"] for item in state["sessions"]},
            {"codex", "codex-work"},
        )

    def test_keeps_old_session_under_its_recorded_account_id(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type="plus",
                    source="current-account",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=20,
                            window_minutes=300,
                            resets_at=200,
                        ),
                    ),
                )
            )
            registry.upsert_session(
                TrackedSession(
                    thread_id="old-account-thread",
                    session_id="old-account-session",
                    jsonl_path=None,
                    cwd=str(root),
                    source="cli",
                    status=SessionStatus.RUNNING,
                    confidence=DetectionConfidence.PERSISTED,
                    first_seen_at=90,
                    last_seen_at=100,
                    account_id="account-personal",
                )
            )

            state = build_multi_dashboard_state(
                {"codex": registry},
                account_metadata={
                    "codex": {
                        "account_id": "account-work",
                        "profile_name": "codex",
                        "codex_home": str(root / ".codex"),
                    }
                },
            )

        self.assertEqual(state["sessions"][0]["account"], "account-personal")
        account_by_name = {account["name"]: account for account in state["accounts"]}
        self.assertIsNone(account_by_name["account-personal"]["quota"])
        self.assertIsNotNone(account_by_name["account-work"]["quota"])

    def test_serves_state_html_and_rejects_write_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type="plus",
                    source="app-server",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=42,
                            window_minutes=300,
                            resets_at=200,
                        ),
                    ),
                )
            )
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-dashboard",
                    session_id="session-dashboard",
                    jsonl_path=str(root / "session.jsonl"),
                    cwd=str(root),
                    source="cli",
                    status=SessionStatus.RUNNING,
                    confidence=DetectionConfidence.OPEN_FILE,
                    first_seen_at=90,
                    last_seen_at=100,
                    pids=(123,),
                )
            )
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            host, port = server.address
            base_url = f"http://{host}:{port}"
            try:
                with urlopen(f"{base_url}/api/state", timeout=2) as response:
                    state = json.load(response)
                    self.assertEqual(response.status, 200)
                    self.assertEqual(
                        response.headers["Cache-Control"],
                        "no-store",
                    )
                    self.assertEqual(state["usage"]["periods"], [])
                with urlopen(f"{base_url}/api/usage", timeout=2) as response:
                    usage_state = json.load(response)
                    self.assertEqual(response.status, 200)
                    self.assertIn("usage", usage_state)
                with urlopen(f"{base_url}/", timeout=2) as response:
                    html = response.read().decode("utf-8")
                    self.assertIn("Token Monitor", html)
                    self.assertNotIn("Codex Monitor", html)
                    self.assertIn(
                        '<div class="brand-name">Token <span>Monitor</span></div>',
                        html,
                    )
                    self.assertIn("<title>Token Monitor</title>", html)
                    self.assertIn("用量与成本估算", html)
                    self.assertIn("API 等价金额", html)
                    self.assertIn("Dashboard 导航", html)
                    self.assertNotIn('data-nav-target="accounts"', html)
                    self.assertNotIn("<h1>账号与额度</h1>", html)
                    self.assertIn("'/accounts': 'overview'", html)
                    self.assertIn('href="/usage"', html)
                    self.assertIn('href="/traffic"', html)
                    self.assertIn("异常流量监控", html)
                    self.assertLess(
                        html.find('data-nav-target="overview"'),
                        html.find('data-nav-target="traffic"'),
                    )
                    self.assertLess(
                        html.find('id="overview"'), html.find('id="account-list"')
                    )
                    self.assertLess(
                        html.find('id="account-list"'), html.find('id="traffic"')
                    )
                    self.assertIn('class="page-view"', html)
                    self.assertIn("__dashboardPages", html)
                    self.assertIn('id="account-list"', html)
                    self.assertIn('id="usage-content"', html)
                    self.assertIn('id="traffic-content"', html)
                    self.assertIn("traffic", state)
                    self.assertIn('id="usage-load-button"', html)
                    self.assertIn('id="refresh-button"', html)
                    self.assertIn('id="accounts-online"', html)
                    self.assertIn("usage-model-filter", html)
                    self.assertIn("usage-project-filter", html)
                    self.assertIn("项目 / 工作目录", html)
                    self.assertIn("data-session-toggle", html)
                    self.assertIn("个活动会话", html)
                    self.assertIn("收起会话列表", html)
                    self.assertIn("expandedSessionTables", html)
                    self.assertIn("session-collapsible", html)
                    self.assertNotIn("额度中断与恢复记录", html)
                    self.assertNotIn("自动恢复", html)
                    self.assertNotIn("/api/recovery/cancel", html)
                head_request = Request(base_url + "/", method="HEAD")
                with urlopen(head_request, timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    self.assertGreater(int(response.headers["Content-Length"]), 0)
                    self.assertEqual(response.read(), b"")
                request = Request(base_url + "/api/state", method="POST")
                with self.assertRaises(HTTPError) as context:
                    urlopen(request, timeout=2)
            finally:
                server.close()

        self.assertEqual(state["counts"]["active"], 1)
        self.assertEqual(state["counts"]["process_backed"], 1)
        self.assertEqual(state["quota"]["windows"][0]["used_percent"], 42)
        self.assertEqual(context.exception.code, 405)
        self.assertNotIn("prompt", json.dumps(state, ensure_ascii=False))

    def test_feature_pages_serve_the_same_dashboard(self) -> None:
        """流量等功能页共用主页 HTML；/accounts 仍是总览别名，刷新不会 404。"""

        paths = (
            "/accounts",
            "/traffic",
            "/usage",
            "/insights",
            "/alerts",
            "/search",
            "/disk",
            "/alert-history",
            "/usage-search",
            "/housekeeping",
        )
        empty_homes = {
            "grok": (),
            "kimi": (),
            "dsh": (),
            "commandcode": (),
            "claude": (),
            "opencode": (),
            "cursor": (),
            "gemini": (),
            "qwen": (),
            "aider": (),
        }
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "state"),
                config=DashboardConfig(port=0),
                homes=empty_homes,
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/", timeout=2) as response:
                    home = response.read().decode("utf-8")
                self.assertNotIn("__SIDEBAR_NAV__", home)
                self.assertIn("'/accounts': 'overview'", home)
                self.assertNotIn('data-nav-target="accounts"', home)
                self.assertIn('class="page-view"', home)
                for path in paths:
                    with urlopen(f"{base_url}{path}", timeout=2) as response:
                        html = response.read().decode("utf-8")
                        self.assertEqual(response.status, 200)
                        self.assertEqual(html, home)
                    head_request = Request(f"{base_url}{path}", method="HEAD")
                    with urlopen(head_request, timeout=2) as response:
                        self.assertEqual(response.status, 200)
                        self.assertEqual(response.read(), b"")
                with self.assertRaises(HTTPError) as missing:
                    urlopen(f"{base_url}/not-a-page", timeout=2)
            finally:
                server.close()

        self.assertEqual(missing.exception.code, 404)

    def test_accounts_live_on_the_overview(self) -> None:
        """账号卡片挂在总览 KPI 下方，侧栏不再单独设「账号与额度」页。"""

        page = _DASHBOARD_HTML
        overview = page.find('id="overview"')
        account_list = page.find('id="account-list"')
        traffic = page.find('id="traffic"')
        self.assertNotEqual(overview, -1)
        self.assertNotEqual(account_list, -1)
        self.assertLess(overview, account_list)
        self.assertLess(account_list, traffic)
        self.assertNotIn('data-nav-target="accounts"', page)
        self.assertNotIn("<h1>账号与额度</h1>", page)
        self.assertNotIn('html[data-page="accounts"]', page)
        self.assertIn("'/accounts': 'overview'", page)
        self.assertIn("accounts: 'overview'", page)
        self.assertIn("'account-list': 'overview'", page)
        self.assertIn("const scrollHashForLocation = (pathname, hash) => {", page)
        self.assertIn("href: '/#account-list'", page)

    def test_attention_alerts_are_scoped_to_the_overview(self) -> None:
        """「需要关注」只属于总览，不应出现在其它功能页顶部。"""

        page = _DASHBOARD_HTML
        self.assertEqual(page.count('id="alert-list"'), 1)
        overview = page.find('id="overview"')
        alert_list = page.find('id="alert-list"')
        account_list = page.find('id="account-list"')
        traffic = page.find('id="traffic"')
        session_notice = page.find('id="session-notice"')
        self.assertNotEqual(overview, -1)
        self.assertNotEqual(alert_list, -1)
        self.assertNotEqual(account_list, -1)
        self.assertNotEqual(traffic, -1)
        self.assertNotEqual(session_notice, -1)
        self.assertLess(overview, alert_list)
        self.assertLess(alert_list, account_list)
        self.assertLess(account_list, traffic)
        self.assertLess(session_notice, overview)

    def test_attention_alerts_can_be_marked_read_or_ignored(self) -> None:
        """「需要关注」的已读 / 忽略记在浏览器本地，每类提醒都要有稳定的 key。"""

        page = _DASHBOARD_HTML
        self.assertIn("const ALERT_DISMISS_KEY = ", page)
        self.assertIn("window.localStorage.getItem(ALERT_DISMISS_KEY)", page)
        self.assertIn("window.localStorage.setItem(ALERT_DISMISS_KEY", page)
        self.assertIn("data-attention-action", page)
        self.assertIn("data-attention-key", page)
        start = page.index("const renderAlerts = () => {")
        body = page[start:page.index("const parseHeatmapDate", start)]
        self.assertIn("loadAlertDismissals()", body)
        for marker in (
            "key: quotaAlertKey(`${scope}exhausted|`",
            "key: quotaAlertKey(`${scope}warn|`",
            "key: `traffic|",
            "const key = `budget|",
            "alerts.push({ key, level: 'danger'",
            "alerts.push({ key, level: 'warn'",
            "key: `disk|",
            "key: `session|",
            "key: `${scope}${reset.level}|",
        ):
            self.assertIn(marker, body)

    def test_long_session_alert_link_carries_session_focus_path(self) -> None:
        """长会话提醒带着定位属性；额度提醒仍只跳到账号区。"""

        page = _DASHBOARD_HTML
        self.assertIn("data-session-focus-path", page)
        self.assertIn("data-session-focus-account", page)
        self.assertIn("data-session-path", page)
        self.assertIn("focusSessionRow", page)
        self.assertIn("session-row-focus", page)
        self.assertIn("closest('[data-session-focus-path]')", page)
        self.assertIn("href: '/#account-list'", page)
        self.assertIn(
            "#account-list, #packages-block, #housekeeping-actions, .session-table tr { scroll-margin-top: 88px; }",
            _DASHBOARD_CSS,
        )
        self.assertIn(".session-row-focus", _DASHBOARD_CSS)
        self.assertIn("session-row-focus-fade", _DASHBOARD_CSS)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证长会话提醒定位")
    def test_long_session_alert_focuses_the_session_row(self) -> None:
        """执行真实渲染：查看会话会展开对应账号并高亮目标行。"""

        names = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const statusNames =") : _DASHBOARD_HTML.index(
                "  const escapeHtml ="
            )
        ]
        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        numbers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const formatNumber =") : _DASHBOARD_HTML.index(
                "  // 中文注释：实时速度展示"
            )
        ]
        status = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const statusClass =") : _DASHBOARD_HTML.index(
                "  // 额度窗口按周期成行"
            )
        ]
        sessions = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index(
                "  const expandedSessionTables = new Set();"
            ) : _DASHBOARD_HTML.index("  let selectedUsagePeriod = 'today';")
        ]
        alerts = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const ALERT_VISIBLE_ROWS = 3;") : _DASHBOARD_HTML.index(
                "  const focusSessionRow ="
            )
        ]
        focus = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const focusSessionRow =") : _DASHBOARD_HTML.index(
                "  // 按钮随轮询重建，点击统一在容器上处理。"
            )
        ]
        script = (
            names
            + helpers
            + numbers
            + status
            + sessions
            + """
const assert = require('node:assert/strict');
let now = 1700000000000;
Date.now = () => now;
let latestState = null;
let latestUsageState = null;
const budgetUsd = () => null;
const shown = [];
const scrolled = [];
const showPage = (id, options) => { shown.push({id, options}); };
const window = {localStorage: {getItem: () => '{}', setItem: () => {}}};
const alertBox = {innerHTML: ''};
const accountList = {
  innerHTML: '',
  querySelector(selector) {
    const text = String(selector);
    if (text.includes('data-session-path=') && this.innerHTML.includes('data-session-path=')) {
      return {scrollIntoView: (opts) => { scrolled.push(['row', text, opts]); }};
    }
    if (text.includes('data-account-name=')) return null;
    return null;
  },
  scrollIntoView: (opts) => { scrolled.push(['list', opts]); }
};
const document = {
  getElementById: (id) => ({'alert-list': alertBox, 'account-list': accountList})[id] || null
};
const renderAccounts = (state) => {
  const name = 'codex';
  const rows = (state.sessions || []).filter((session) => (session.account || 'codex') === name);
  accountList.innerHTML = renderSessionTable(rows, name);
};
"""
            + alerts
            + focus
            + """
const sessionPath = '/home/dev/proj/session.jsonl';
const session = {
  session_id: 'sess-1',
  thread_id: 'thread-1',
  jsonl_path: sessionPath,
  account: 'codex',
  source: 'cli',
  status: 'running',
  pids: [11],
  process_backed: true,
  cwd: '/home/dev/proj',
  last_event_type: 'turn',
  last_event_at: 1,
  usage: {turns: 80, context_tokens: 1000, total_tokens: 2000, reminder: true},
  archive: {eligible: false, reason: 'active'}
};
latestState = {
  session_advice: {sessions: [{
    session_id: 'sess-1',
    title: 'long session',
    detail: '80 turns',
    path: sessionPath,
    account: 'codex'
  }]},
  sessions: [session],
  accounts: [{name: 'codex'}]
};
renderAlerts();
assert.ok(alertBox.innerHTML.includes('data-session-focus-path="/home/dev/proj/session.jsonl"'));
assert.ok(alertBox.innerHTML.includes('data-session-focus-account="codex"'));
assert.ok(alertBox.innerHTML.includes('href="/#account-list"'));
const collapsed = renderSessionTable([session], 'codex');
assert.ok(collapsed.includes('data-session-path="/home/dev/proj/session.jsonl"'));
assert.ok(!collapsed.includes('session-row-focus'));
focusSessionRow('codex', sessionPath);
assert.equal(expandedSessionTables.has('codex'), true);
assert.ok(accountList.innerHTML.includes('session-row-focus'));
assert.ok(accountList.innerHTML.includes('data-session-path="/home/dev/proj/session.jsonl"'));
assert.deepEqual(shown[0], {id: 'overview', options: {push: true, hash: '#account-list'}});
assert.equal(scrolled[0][0], 'row');
now += 5000;
const expired = renderSessionTable([session], 'codex');
assert.equal(expandedSessionTables.has('codex'), true);
assert.ok(!expired.includes('session-row-focus'));
scrolled.length = 0;
latestState.sessions = [];
focusSessionRow('codex', sessionPath);
assert.equal(scrolled[0][0], 'list');
"""
        )
        for language in ("zh", "en"):
            with self.subTest(language=language):
                result = subprocess.run(
                    [shutil.which("node"), "-e", substitute(script, language)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_state_includes_kimi_account_without_quota(self) -> None:
        """Kimi 配额接口不可用时应只展示账号身份。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            kimi_home = root / ".kimi-code"
            credentials = kimi_home / "credentials"
            credentials.mkdir(parents=True)
            (credentials / "kimi-code.json").write_text(
                json.dumps({"access_token": "SECRET-TOKEN"}),
                encoding="utf-8",
            )
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                homes={
                    "grok": (),
                    "kimi": (kimi_home,),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            host, port = server.address
            try:
                with patch_provider(
                    "kimi",
                    "read_quota",
                    return_value=None,
                ):
                    with urlopen(
                        f"http://{host}:{port}/api/state", timeout=2
                    ) as response:
                        state = json.load(response)
            finally:
                server.close()

        kimi_accounts = [
            account
            for account in state["accounts"]
            if account.get("product") == "kimi"
        ]
        self.assertEqual(len(kimi_accounts), 1)
        self.assertEqual(kimi_accounts[0]["name"], "kimi")
        self.assertIsNone(kimi_accounts[0]["quota"])
        self.assertNotIn("SECRET-TOKEN", json.dumps(state, ensure_ascii=False))

    def test_state_includes_commandcode_account_and_quota(self) -> None:
        """Command Code 订阅额度应出现在账号卡片和额度区。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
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
            quota = QuotaSnapshot(
                observed_at=1_789_490_000.0,
                windows=(
                    QuotaWindow(
                        limit_id="command-code",
                        name="Weekly",
                        used_percent=16.0,
                        window_minutes=10_080.0,
                        resets_at=1_790_217_789.0,
                    ),
                ),
                plan_type="GOAT",
                source="command-code-api",
                raw_limit_ids=("command-code",),
                metadata={
                    "period_credits_spent": "28.69",
                    "monthly_credits_remaining": "41.63",
                    "period_requests": "5095",
                    "days_left": "17",
                },
            )
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                # 中文注释：DashboardServer 会按 auto_detect=True 补全没给出的
                # provider，没给出的会落到本机真实目录（例如 ~/.claude），
                # 于是这个用例会真的去连 Anthropic 接口，网络一慢就撞上
                # urlopen(timeout=2) 超时。这里显式把所有 provider 置空，
                # 只留本用例要验的 commandcode，测试进程保持不联网。
                homes={
                    **{key: () for key in home_keys()},
                    "commandcode": (home,),
                },
            )
            server.start()
            host, port = server.address
            try:
                with patch_provider(
                    "commandcode",
                    "read_quota",
                    return_value=quota,
                ):
                    with urlopen(
                        f"http://{host}:{port}/api/state", timeout=2
                    ) as response:
                        state = json.load(response)
            finally:
                server.close()

        accounts = [
            account
            for account in state["accounts"]
            if account.get("product") == "command-code"
        ]
        self.assertEqual(len(accounts), 1)
        self.assertEqual(accounts[0]["name"], "tester")
        self.assertEqual(
            accounts[0]["account_id"],
            "a8f7ddce-358a-4441-9d10-de053e64c79f",
        )
        quota_payload = accounts[0]["quota"]
        self.assertIsNotNone(quota_payload)
        assert quota_payload is not None
        self.assertEqual(quota_payload["plan_type"], "GOAT")
        self.assertEqual(quota_payload["product"], "command-code")
        self.assertEqual(quota_payload["windows"][0]["name"], "Weekly")
        self.assertEqual(
            quota_payload["metadata"]["monthly_credits_remaining"],
            "41.63",
        )
        self.assertNotIn("SECRET-API-KEY", json.dumps(state, ensure_ascii=False))
        # 账号卡片产品标签与用量区对账都依赖这两个前端标记。
        self.assertIn("Command Code", _DASHBOARD_HTML)
        self.assertIn("renderCommandCodeReconciliation", _DASHBOARD_HTML)

    def test_serves_insights_and_page_markers(self) -> None:
        """习惯分析端点应返回对话画像，页面应带分析区标记。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            sessions_dir = home / "sessions"
            sessions_dir.mkdir(parents=True)
            for index in range(3):
                (sessions_dir / f"session-{index}.jsonl").write_text(
                    json.dumps(
                        {
                            "timestamp": "2026-08-27T09:00:00Z",
                            "type": "event_msg",
                            "payload": {
                                "thread_settings": {"model": "gpt-5.6-luna"},
                                "info": {
                                    "total_token_usage": {
                                        "input_tokens": 100 + index,
                                        "cached_input_tokens": 0,
                                        "output_tokens": 10,
                                        "reasoning_output_tokens": 0,
                                        "total_tokens": 110 + index,
                                    },
                                },
                            },
                        }
                    )
                    + "\n",
                    encoding="utf-8",
                )
            registry = MultiSessionRegistry(root / "state")
            aggregator = UsageAggregator(discovery_interval=0.01)
            metadata = {
                "codex": {
                    "account_id": "account-personal",
                    "profile_name": "codex",
                    "codex_home": str(home),
                },
            }
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                account_metadata=metadata,
                usage_aggregator=aggregator,
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            host, port = server.address
            try:
                with urlopen(
                    f"http://{host}:{port}/api/insights", timeout=2
                ) as response:
                    payload = json.load(response)
                    self.assertEqual(response.status, 200)
                # 夹具时间早于当前日期，days=1 的窗口应过滤掉全部对话。
                with urlopen(
                    f"http://{host}:{port}/api/insights?days=1", timeout=2
                ) as response:
                    window_payload = json.load(response)
                    self.assertEqual(response.status, 200)
                with urlopen(
                    f"http://{host}:{port}/api/insights?days=today", timeout=2
                ) as response:
                    today_payload = json.load(response)
                    self.assertEqual(response.status, 200)
                head_request = Request(
                    f"http://{host}:{port}/api/insights",
                    method="HEAD",
                )
                with urlopen(head_request, timeout=2) as response:
                    self.assertEqual(response.status, 200)
                with urlopen(f"http://{host}:{port}/", timeout=2) as response:
                    html = response.read().decode("utf-8")
            finally:
                server.close()

        insights = payload["insights"]
        self.assertTrue(insights["ready"])
        self.assertIsNone(insights["window_days"])
        self.assertEqual(insights["conversation_count"], 3)
        self.assertEqual(len(insights["hour_histogram"]), 24)
        self.assertIn("suggestions", insights)
        self.assertIn("context_recommendation", insights)
        self.assertIsNone(insights["context_recommendation"])
        window_insights = window_payload["insights"]
        self.assertTrue(window_insights["ready"])
        self.assertEqual(window_insights["window_days"], 1)
        self.assertEqual(window_insights["window_kind"], "days")
        # days=today 用本地日历日起点，与「近 1 天」的滚动 24 小时不是一回事。
        today_insights = today_payload["insights"]
        self.assertTrue(today_insights["ready"])
        self.assertEqual(today_insights["window_kind"], "today")
        self.assertIsNone(today_insights["window_days"])
        self.assertEqual(
            today_insights["window_since"],
            calendar_day_start(today_insights["observed_at"]),
        )
        self.assertLessEqual(
            today_insights["window_since"],
            today_insights["observed_at"],
        )
        self.assertEqual(window_insights["conversation_count"], 0)
        for marker in (
            'id="insights"',
            'id="insights-load-button"',
            'id="insights-period-tabs"',
            'data-insights-days="7"',
            'data-insights-days="today">今天<',
            "renderInsights",
            "/api/insights",
            "习惯分析",
            "推荐上下文长度",
            "按请求上下文估算",
            "context-recommendation",
        ):
            self.assertIn(marker, html)
        # 习惯分析默认按「今天」分析：选中 tab 与脚本初始值要一致，否则首屏会按全部历史请求。
        self.assertIn("insightsPeriodDays = 'today'", html)
        self.assertIn(
            '<button class="usage-tab selected" type="button" data-insights-days="today">今天</button>',
            html,
        )
        self.assertNotIn(
            '<button class="usage-tab selected" type="button" data-insights-days="">全部</button>',
            html,
        )
        self.assertIn(
            '<button class="usage-tab" type="button" data-insights-days="">全部</button>',
            html,
        )
        # tab 顺序与用量页一致：「今天」排在最前，「全部」排在最后。
        tab_order = re.findall(r'data-insights-days="([^"]*)"', html)
        self.assertEqual(tab_order, ["today", "7", "30", ""])

    def test_state_includes_budget_and_kimi_booster_metadata(self) -> None:
        """预算和 Kimi booster 真实扣费字段应出现在 Dashboard 状态里。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            kimi_home = root / ".kimi-code"
            credentials = kimi_home / "credentials"
            credentials.mkdir(parents=True)
            (credentials / "kimi-code.json").write_text(
                json.dumps({"access_token": "SECRET-TOKEN"}),
                encoding="utf-8",
            )
            snapshot = QuotaSnapshot(
                observed_at=1_789_700_000.0,
                source="kimi-api",
                metadata={
                    "booster_monthly_used_cents": "1234",
                    "booster_currency": "CNY",
                },
            )
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0, budget_usd=50.0),
                homes={
                    "grok": (),
                    "kimi": (kimi_home,),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            host, port = server.address
            try:
                with patch_provider(
                    "kimi",
                    "read_quota",
                    return_value=snapshot,
                ):
                    with urlopen(
                        f"http://{host}:{port}/api/state", timeout=2
                    ) as response:
                        state = json.load(response)
                    with urlopen(f"http://{host}:{port}/", timeout=2) as response:
                        html = response.read().decode("utf-8")
            finally:
                server.close()

        self.assertEqual(state["budget_usd"], 50.0)
        kimi_quotas = [
            quota for quota in state["quotas"] if quota.get("product") == "kimi"
        ]
        self.assertEqual(len(kimi_quotas), 1)
        self.assertEqual(
            kimi_quotas[0]["metadata"]["booster_monthly_used_cents"],
            "1234",
        )
        for marker in (
            'id="alert-list"',
            "renderAlerts",
            "renderTrend",
            "usage-trend",
            "trend-axis",
            "hours-panel",
            "renderUsageHeatmap",
            "usage-heatmap",
            "data-heatmap-metric",
            "heatmap-cell",
            "usage.heatmap",
            "renderUsageRanking",
            "账号成本排行",
            "项目成本排行",
            "data-usage-dimension",
            'id="usage-account-filter"',
            "renderKimiReconciliation",
            "budget-bar",
            "本月预算",
            "缓存节省",
        ):
            self.assertIn(marker, html)
        self.assertNotIn("SECRET-TOKEN", json.dumps(state, ensure_ascii=False))

    def test_state_includes_kimi_quota_when_available(self) -> None:
        """Kimi 配额读取成功时账号卡片应带窗口数据。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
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
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                homes={
                    "grok": (),
                    "kimi": (kimi_home,),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            host, port = server.address
            try:
                with patch_provider(
                    "kimi",
                    "read_quota",
                    return_value=snapshot,
                ):
                    with urlopen(
                        f"http://{host}:{port}/api/state", timeout=2
                    ) as response:
                        state = json.load(response)
            finally:
                server.close()

        kimi_accounts = [
            account
            for account in state["accounts"]
            if account.get("product") == "kimi"
        ]
        self.assertEqual(len(kimi_accounts), 1)
        quota = kimi_accounts[0]["quota"]
        self.assertIsNotNone(quota)
        self.assertEqual(quota["product"], "kimi")
        self.assertEqual(quota["source"], "kimi-api")
        self.assertEqual(quota["windows"][0]["name"], "limit_5h")
        self.assertEqual(quota["windows"][0]["used_percent"], 25.0)
        self.assertNotIn("SECRET-TOKEN", json.dumps(state, ensure_ascii=False))

    def test_includes_kimi_and_dsh_live_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            kimi_home = root / ".kimi-code"
            session_dir = kimi_home / "sessions" / "wd_demo" / "session_1"
            session_dir.mkdir(parents=True)
            state_path = session_dir / "state.json"
            state_path.write_text(
                json.dumps({"id": "session_1", "cwd": "/workspace/demo"}),
                encoding="utf-8",
            )
            (kimi_home / "credentials").mkdir()
            (kimi_home / "credentials" / "kimi-code.json").write_text(
                "{}",
                encoding="utf-8",
            )
            dsh_home = root / ".dsh"
            dsh_home.mkdir()
            (dsh_home / ".anonymous-user-id").write_text("anon-dsh\n", encoding="utf-8")
            (dsh_home / ".credentials.yaml").write_text("apiKey: x\n", encoding="utf-8")
            lock = (
                dsh_home
                / "sessions"
                / "--workspace-demo--"
                / "session-9"
                / "session.lock"
            )
            lock.parent.mkdir(parents=True)
            lock.write_text("", encoding="utf-8")
            cache = (
                dsh_home
                / "storages"
                / "session_projcache"
                / "sessions"
                / "session-9.json"
            )
            cache.parent.mkdir(parents=True)
            cache.write_text(
                json.dumps(
                    {
                        "record": {
                            "identity": {"cwd": "/workspace/demo"},
                            "rows": {
                                "tokenUsage": {
                                    "val": {
                                        "totals": {
                                            "uncachedInputTokens": 1,
                                            "outputTokens": 1,
                                            "cacheReadTokens": 0,
                                            "cacheWriteTokens": 0,
                                        }
                                    }
                                },
                                "modelSelection": {
                                    "val": {
                                        "lastUsed": {
                                            "model": "deepseek/deepseek-v4.1-flash"
                                        }
                                    }
                                },
                                "sessionListMetadata": {"val": {}},
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            kimi_session = TrackedSession(
                thread_id="kimi:session_1",
                session_id="session_1",
                jsonl_path=str(state_path),
                cwd="/workspace/demo",
                source="kimi-cli",
                status=SessionStatus.RUNNING,
                confidence=DetectionConfidence.OPEN_FILE,
                first_seen_at=90,
                last_seen_at=100,
                pids=(88,),
            )
            dsh_session = TrackedSession(
                thread_id="dsh:session-9",
                session_id="session-9",
                jsonl_path=str(lock),
                cwd="/workspace/demo",
                source="dsh",
                status=SessionStatus.RUNNING,
                confidence=DetectionConfidence.OPEN_FILE,
                first_seen_at=90,
                last_seen_at=100,
                pids=(70,),
            )
            with (
                patch_provider(
                    "kimi",
                    "active_sessions",
                    return_value=(kimi_session,),
                ),
                patch_provider(
                    "dsh",
                    "active_sessions",
                    return_value=(dsh_session,),
                ),
            ):
                state = build_multi_dashboard_state(
                    {"personal": registry},
                    homes={
                        "kimi": (kimi_home,),
                        "dsh": (dsh_home,),
                    },
                )

        products = {session.get("product") for session in state["sessions"]}
        self.assertIn("kimi", products)
        self.assertIn("dsh", products)
        dsh_accounts = [
            account
            for account in state["accounts"]
            if account.get("product") == "dsh"
        ]
        self.assertEqual(len(dsh_accounts), 1)
        self.assertEqual(dsh_accounts[0]["counts"].get("active"), 1)

    def test_web_rejects_recovery_write_requests(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            host, port = server.address
            base_url = f"http://{host}:{port}"
            try:
                request = Request(
                    base_url + "/api/recovery/cancel",
                    method="POST",
                )
                with self.assertRaises(HTTPError) as context:
                    urlopen(request, timeout=2)
            finally:
                server.close()

        self.assertEqual(context.exception.code, 405)

    def test_does_not_expose_legacy_recovery_records(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-recovered",
                    session_id="session-recovered",
                    jsonl_path=None,
                    cwd=str(root),
                    source="cli",
                    status=SessionStatus.COMPLETED,
                    confidence=DetectionConfidence.PERSISTED,
                    first_seen_at=90,
                    last_seen_at=140,
                    terminal=True,
                    quota_blocked_at=100,
                    last_resume_started_at=130,
                    last_resume_finished_at=140,
                    last_resume_result="success",
                )
            )

            state = build_multi_dashboard_state({"personal": registry})

        self.assertEqual(state["sessions"], [])
        self.assertNotIn("recoveries", state)

    def test_hides_legacy_recovery_text_from_session_errors(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-blocked",
                    session_id="session-blocked",
                    jsonl_path=None,
                    cwd=str(root),
                    source="cli",
                    status=SessionStatus.RUNNING,
                    confidence=DetectionConfidence.PERSISTED,
                    first_seen_at=90,
                    last_seen_at=100,
                    last_error="已从 Dashboard 手动取消自动恢复；进程已退出，不自动恢复",
                )
            )

            state = build_multi_dashboard_state({"personal": registry})

        error = state["sessions"][0]["last_error"]
        self.assertEqual(error, "历史会话状态")
        self.assertNotIn("自动恢复", error)

    def test_expired_quota_leftover_is_not_listed_or_counted(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            old = time.time() - 25 * 3600
            jsonl_path = root / "old.jsonl"
            jsonl_path.write_text("{}\n", encoding="utf-8")
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-old-quota",
                    session_id="session-old-quota",
                    jsonl_path=str(jsonl_path),
                    cwd=str(root),
                    source="cli",
                    status=SessionStatus.ORPHANED,
                    confidence=DetectionConfidence.PERSISTED,
                    first_seen_at=old,
                    last_seen_at=old,
                    last_error="Codex 额度限制事件（turn.failed）",
                    quota_blocked_at=old,
                    metadata={"quota_blocked": "1"},
                )
            )

            state = build_multi_dashboard_state({"personal": registry})

        self.assertEqual(state["sessions"], [])
        self.assertEqual(state["counts"].get("active", 0), 0)

    def test_merges_same_session_threads_and_samples_hidden_logs(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            session_id = "01a06f59-2375-7710-9f77-2edee6243627"
            now = time.time()
            hidden_path = str(root / "hidden-thread.jsonl")
            primary_path = str(root / "primary-thread.jsonl")
            Path(hidden_path).write_text("{}\n", encoding="utf-8")
            Path(primary_path).write_text("{}\n", encoding="utf-8")
            for index in range(6):
                thread_id = session_id if index == 0 else f"{session_id}-t{index}"
                registry.upsert_session(
                    TrackedSession(
                        thread_id=thread_id,
                        session_id=session_id,
                        jsonl_path=primary_path if index == 0 else (
                            hidden_path if index == 1 else str(root / f"t{index}.jsonl")
                        ),
                        cwd=str(root),
                        source="codex-tui",
                        status=SessionStatus.RUNNING,
                        confidence=DetectionConfidence.OPEN_FILE
                        if index == 0
                        else DetectionConfidence.PERSISTED,
                        first_seen_at=now,
                        last_seen_at=now + index,
                        pids=(11,) if index == 0 else (),
                        last_event_at=now + index,
                    )
                )
            for index in range(2):
                registry.upsert_session(
                    TrackedSession(
                        thread_id=f"empty-thread-{index}",
                        session_id="",
                        jsonl_path=str(root / f"empty-{index}.jsonl"),
                        cwd=str(root),
                        source="codex-tui",
                        status=SessionStatus.RUNNING,
                        confidence=DetectionConfidence.PERSISTED,
                        first_seen_at=now,
                        last_seen_at=now,
                    )
                )
            speed = mock.Mock()
            speed.snapshot.return_value = {
                "sampled_at": now,
                "window_seconds": 0,
                "accounts": {},
                "totals": {
                    "tps": 0.0,
                    "accounts": 0,
                    "live_accounts": 0,
                    "ttft_ms": None,
                },
            }

            state = build_multi_dashboard_state(
                {"personal": registry},
                speed=speed,
            )

        sessions = state["sessions"]
        merged = [
            item for item in sessions if item.get("session_id") == session_id
        ]
        empty = [item for item in sessions if not item.get("session_id")]
        self.assertEqual(len(merged), 1)
        self.assertEqual(len(empty), 2)
        self.assertEqual(len(sessions), 3)
        self.assertEqual(merged[0]["thread_count"], 6)
        self.assertEqual(merged[0]["thread_id"], session_id)
        self.assertEqual(merged[0]["pids"], [11])
        self.assertTrue(merged[0]["process_backed"])
        self.assertIn(hidden_path, merged[0]["thread_log_paths"])
        self.assertEqual(state["counts"]["active"], 3)
        self.assertEqual(state["counts"]["process_backed"], 1)
        account_counts = state["accounts"][0]["counts"]
        self.assertEqual(account_counts["active"], 3)
        sampled_paths = []
        for call in speed.sample_sessions.call_args_list:
            for item in call.args[0]:
                sampled_paths.append(item.get("jsonl_path"))
        self.assertIn(hidden_path, sampled_paths)
        self.assertIn(primary_path, sampled_paths)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证线程数文案")
    def test_session_table_shows_thread_count_without_duplicate_finished(
        self,
    ) -> None:
        names = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const statusNames =") : _DASHBOARD_HTML.index(
                "  const escapeHtml ="
            )
        ]
        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        numbers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const formatNumber =") : _DASHBOARD_HTML.index(
                "  // 中文注释：实时速度展示"
            )
        ]
        status = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const statusClass =") : _DASHBOARD_HTML.index(
                "  // 额度窗口按周期成行"
            )
        ]
        sessions = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index(
                "  const expandedSessionTables = new Set();"
            ) : _DASHBOARD_HTML.index("  let selectedUsagePeriod = 'today';")
        ]
        dashboard_js = names + helpers + numbers + status + sessions
        assertion = """
const assert = require('node:assert/strict');
const merged = {
  session_id: 'sess-1',
  thread_id: 'sess-1',
  jsonl_path: '/tmp/session.jsonl',
  source: 'codex-tui',
  status: 'orphaned',
  active: false,
  pids: [],
  process_backed: false,
  thread_count: 6,
  cwd: '/tmp',
  last_event_type: 'turn.failed',
  last_event_at: 1,
  last_error: '额度限制事件'
};
const html = renderSessionTable([merged], 'codex');
assert.ok(html.includes('共 6 个线程') || html.includes('6 threads'));
assert.equal((html.match(/已结束/g) || []).length + (html.match(/Finished/g) || []).length, 1);
assert.ok(!html.includes('额度受限'));
assert.ok(!html.includes('limit_blocked'));
"""
        for language in ("zh", "en"):
            with self.subTest(language=language):
                localized = substitute(dashboard_js, language)
                result = subprocess.run(
                    [shutil.which("node"), "-e", localized + assertion],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                if language == "zh":
                    self.assertIn("共 ${threadCount} 个线程", localized)
                else:
                    self.assertIn("${threadCount} threads", localized)
                    self.assertNotIn("共 ${threadCount} 个线程", localized)


class AlertHistoryDashboardTests(unittest.TestCase):
    """验证告警历史查询、已读和清理接口。"""

    def _store(self, root: Path) -> TrafficAlertStore:
        """写入两条历史告警，一条 danger 一条 warn。"""

        store = TrafficAlertStore(root / "state")
        observed_at = time.time()
        store.record(
            [
                TrafficAlert(
                    level="danger",
                    product="codex",
                    pid=11,
                    kind="burst",
                    bytes=40 * 1024 * 1024,
                    window_seconds=15.0,
                    message="codex pid 11 突发外发",
                    observed_at=observed_at,
                    remote="203.0.113.10:443",
                    process_key="codex:11:10",
                    command="codex",
                    cwd="/home/dev/project",
                ),
                TrafficAlert(
                    level="warn",
                    product="kimi",
                    pid=12,
                    kind="window",
                    bytes=80 * 1024 * 1024,
                    window_seconds=300.0,
                    message="kimi pid 12 累计外发",
                    observed_at=observed_at,
                    remote="198.51.100.7:8443",
                    process_key="kimi:12:20",
                    command="kimi",
                    cwd="/srv/app",
                ),
            ]
        )
        return store

    def _server(
        self,
        root: Path,
        alert_store: TrafficAlertStore | None,
    ) -> DashboardServer:
        """启动一个只绑定回环随机端口的 Dashboard。"""

        server = DashboardServer(
            registry=MultiSessionRegistry(root / "monitor-state"),
            config=DashboardConfig(port=0),
            homes={
                "grok": (),
                "kimi": (),
                "dsh": (),
                "commandcode": (),
                "claude": (),
                "opencode": (),
                "cursor": (),
                "gemini": (),
                "qwen": (),
                "aider": (),
            },
            alert_store=alert_store,
        )
        server.start()
        return server

    @staticmethod
    def _post(url: str, payload: object, content_type: str = "application/json"):
        """发送 JSON POST 请求。"""

        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": content_type},
            method="POST",
        )
        return urlopen(request, timeout=2)

    def test_main_refresh_only_reloads_alert_list_on_alert_page(self) -> None:
        """主刷新只在告警页拉历史列表；未读数仍来自全局 state。"""

        self.assertIn(
            "if (alertHistoryState && currentPageId() === 'alert-history') "
            "refreshAlertHistory();",
            _DASHBOARD_HTML,
        )
        self.assertNotIn(
            "if (alertHistoryState) refreshAlertHistory();", _DASHBOARD_HTML
        )
        self.assertIn("alertHistory.unread", _DASHBOARD_HTML)

    def test_alert_history_drops_stale_responses(self) -> None:
        """翻页或筛选并发请求时，只有最新的请求能渲染和恢复按钮。"""

        start = _DASHBOARD_HTML.index("  const refreshAlertHistory = async () => {")
        body = _DASHBOARD_HTML[start : _DASHBOARD_HTML.index("  const mutateAlerts", start)]
        self.assertIn("let alertHistoryRequestSeq = 0;", _DASHBOARD_HTML)
        self.assertIn("const requestSeq = ++alertHistoryRequestSeq;", body)
        self.assertIn("requestSeq === alertHistoryRequestSeq", body)
        # 渲染、错误提示和按钮恢复都要在序号检查之后。
        render_at = body.index("renderAlertHistory(payload);")
        self.assertLess(body.index("if (!isLatest()) return;"), render_at)
        catch_body = body[body.index("} catch (error) {") :]
        self.assertLess(
            catch_body.index("if (!isLatest()) return;"),
            catch_body.index("读取告警历史失败"),
        )
        self.assertIn("if (button && isLatest())", body)

    def test_api_returns_filtered_alert_history(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._store(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/alerts", timeout=2) as response:
                    payload = json.load(response)
                with urlopen(
                    f"{base_url}/api/alerts?level=warn&ack=unread",
                    timeout=2,
                ) as response:
                    warn_only = json.load(response)
                with urlopen(
                    f"{base_url}/api/alerts?q=%2Fsrv%2Fapp",
                    timeout=2,
                ) as response:
                    keyword = json.load(response)
                with urlopen(
                    f"{base_url}/api/alerts?limit=1",
                    timeout=2,
                ) as response:
                    first_page = json.load(response)
                with urlopen(f"{base_url}/api/state", timeout=2) as response:
                    state = json.load(response)
            finally:
                server.close()

        self.assertTrue(payload["available"])
        self.assertEqual(payload["retention_days"], 30.0)
        self.assertEqual(payload["stats"]["total"], 2)
        self.assertEqual(payload["stats"]["unread"], 2)
        self.assertEqual(
            [item["product"] for item in payload["alerts"]],
            ["kimi", "codex"],
        )
        self.assertEqual(len(warn_only["alerts"]), 1)
        self.assertEqual(warn_only["alerts"][0]["pid"], 12)
        self.assertEqual(len(keyword["alerts"]), 1)
        self.assertEqual(keyword["alerts"][0]["cwd"], "/srv/app")
        self.assertEqual(len(first_page["alerts"]), 1)
        self.assertTrue(first_page["has_more"])
        self.assertEqual(state["alert_history"]["unread"], 2)

    def test_post_invalidates_state_cache_before_responding(self) -> None:
        """写接口发响应之前状态缓存已过期，紧接着的 GET 能读到新数据。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._store(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            expires_at_send: list[float] = []
            send_json = DashboardRequestHandler._send_json

            def record(handler, *args, **kwargs):
                if handler.command == "POST":
                    expires_at_send.append(handler.context.state_cache["expires"])
                return send_json(handler, *args, **kwargs)

            try:
                with mock.patch.object(DashboardRequestHandler, "_send_json", record):
                    with urlopen(f"{base_url}/api/state", timeout=2) as response:
                        before = json.load(response)
                    with self._post(
                        f"{base_url}/api/alerts", {"action": "ack", "all": True}
                    ) as response:
                        response.read()
                    with urlopen(f"{base_url}/api/state", timeout=2) as response:
                        after = json.load(response)
            finally:
                server.close()

        self.assertEqual(before["alert_history"]["unread"], 2)
        self.assertEqual(after["alert_history"]["unread"], 0)
        self.assertEqual(expires_at_send, [0])

    def test_alert_context_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._store(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            codex_home = root / ".codex"
            now = time.time()
            session = (
                codex_home
                / "sessions"
                / "2026"
                / "06"
                / "17"
                / "rollout-2026-06-17T13-24-00-019ed409-4ff8-7083-98a5-2502125735ce.jsonl"
            )
            session.parent.mkdir(parents=True, exist_ok=True)

            def iso(ts: float) -> str:
                from datetime import datetime, timezone

                return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")

            lines = [
                {"timestamp": iso(now - 60), "type": "session_meta", "payload": {"id": "019ed409-4ff8-7083-98a5-2502125735ce", "cwd": "/home/dev/project"}},
                {"timestamp": iso(now - 5), "type": "event_msg", "payload": {"type": "user_message", "message": "分析这个大日志"}},
            ]
            session.write_text(
                "\n".join(json.dumps(line, ensure_ascii=False) for line in lines) + "\n",
                encoding="utf-8",
            )
            original_home = os.environ.get("CODEX_HOME")
            os.environ["CODEX_HOME"] = str(codex_home)
            try:
                with urlopen(f"{base_url}/api/alerts", timeout=2) as response:
                    alerts = json.load(response)["alerts"]
                codex_alert = next(item for item in alerts if item["product"] == "codex")
                with urlopen(
                    f"{base_url}/api/alerts/context?id={codex_alert['id']}",
                    timeout=2,
                ) as response:
                    payload = json.load(response)
                context = payload["context"]
                self.assertTrue(context["found"])
                self.assertEqual(context["session"]["path"], str(session))
                self.assertEqual(
                    [event["kind"] for event in context["events"]],
                    ["user"],
                )
                with self.assertRaises(HTTPError) as not_found:
                    urlopen(f"{base_url}/api/alerts/context?id=99999", timeout=2)
                self.assertEqual(not_found.exception.code, 404)
                with self.assertRaises(HTTPError) as invalid:
                    urlopen(f"{base_url}/api/alerts/context?id=abc", timeout=2)
                self.assertEqual(invalid.exception.code, 400)
            finally:
                if original_home is None:
                    os.environ.pop("CODEX_HOME", None)
                else:
                    os.environ["CODEX_HOME"] = original_home
                server.close()

    def test_alert_context_uses_commandcode_and_grok_homes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            observed_at = time.time()
            commandcode_home = root / "commandcode"
            grok_home = root / "grok"
            session_id = "72be7711-615e-4d09-b176-d8ec114aa8f8"
            transcript = (
                commandcode_home / "projects" / "home-dev-app" / f"{session_id}.jsonl"
            )
            transcript.parent.mkdir(parents=True)
            grok_session = grok_home / "sessions" / "project" / "sess-grok"
            grok_session.mkdir(parents=True)
            (grok_session / "summary.json").write_text(
                json.dumps({"info": {"cwd": "/home/dev/app", "id": "sess-grok"}}),
                encoding="utf-8",
            )

            def iso(ts: float) -> str:
                from datetime import datetime, timezone

                return (
                    datetime.fromtimestamp(ts, timezone.utc)
                    .isoformat()
                    .replace("+00:00", "Z")
                )

            transcript.write_text(
                "\n".join(
                    json.dumps(line, ensure_ascii=False)
                    for line in (
                        {
                            "type": "session",
                            "cwd": "/home/dev/app",
                            "timestamp": iso(observed_at - 60),
                        },
                        {
                            "type": "message",
                            "timestamp": iso(observed_at - 5),
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {
                                        "type": "tool_use",
                                        "id": "tool-1",
                                        "name": "shell_command",
                                        "input": {
                                            "command": (
                                                "curl -F image=@/tmp/chart.png "
                                                "https://example.org"
                                            )
                                        },
                                    }
                                ],
                            },
                        },
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            (grok_session / "updates.jsonl").write_text(
                json.dumps(
                    {
                        "timestamp": int(observed_at - 5),
                        "params": {
                            "update": {
                                "sessionUpdate": "tool_call",
                                "toolCallId": "call-1",
                                "rawInput": {"target_file": "/home/dev/app/main.py"},
                                "_meta": {"x.ai/tool": {"name": "read_file"}},
                            }
                        },
                    },
                    ensure_ascii=False,
                )
                + "\n",
                encoding="utf-8",
            )
            store = TrafficAlertStore(root / "state")
            store.record(
                [
                    TrafficAlert(
                        level="warn",
                        product="command-code",
                        pid=21,
                        kind="burst",
                        bytes=20 * 1024 * 1024,
                        window_seconds=15.0,
                        message="command code 突发外发",
                        observed_at=observed_at,
                        remote="203.0.113.10:443",
                        process_key="command-code:21:10",
                        command="command-code",
                        cwd="/home/dev/app",
                    ),
                    TrafficAlert(
                        level="warn",
                        product="grok",
                        pid=22,
                        kind="burst",
                        bytes=20 * 1024 * 1024,
                        window_seconds=15.0,
                        message="grok 突发外发",
                        observed_at=observed_at,
                        remote="203.0.113.11:443",
                        process_key="grok:22:10",
                        command="grok",
                        cwd="/home/dev/app",
                    ),
                ]
            )
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor-state"),
                config=DashboardConfig(port=0),
                homes={
                    "grok": (grok_home,),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (commandcode_home,),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
                alert_store=store,
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/alerts", timeout=2) as response:
                    alerts = json.load(response)["alerts"]
                contexts = {}
                for alert in alerts:
                    with urlopen(
                        f"{base_url}/api/alerts/context?id={alert['id']}",
                        timeout=2,
                    ) as response:
                        contexts[alert["product"]] = json.load(response)["context"]
            finally:
                server.close()

        command_context = contexts["command-code"]
        grok_context = contexts["grok"]
        self.assertTrue(command_context["found"])
        self.assertEqual(command_context["session"]["session_id"], session_id)
        self.assertEqual(
            command_context["events"][0]["activities"][0]["summary"],
            "发起图片上传",
        )
        self.assertTrue(grok_context["found"])
        self.assertEqual(grok_context["session"]["session_id"], "sess-grok")
        self.assertEqual(grok_context["events"][0]["label"], "read_file")
        self.assertEqual(
            grok_context["events"][0]["activities"][0]["summary"],
            "读取代码",
        )

    def test_api_without_store_reports_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, None)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/alerts", timeout=2) as response:
                    payload = json.load(response)
                with urlopen(f"{base_url}/api/state", timeout=2) as response:
                    state = json.load(response)
            finally:
                server.close()

        self.assertFalse(payload["available"])
        self.assertEqual(payload["alerts"], [])
        self.assertFalse(state["alert_history"]["available"])

    def test_acknowledge_unacknowledge_and_clear_actions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._store(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/alerts", timeout=2) as response:
                    alert_id = json.load(response)["alerts"][0]["id"]
                with self._post(
                    f"{base_url}/api/alerts",
                    {"action": "ack", "all": True},
                ) as response:
                    acked = json.load(response)
                with self._post(
                    f"{base_url}/api/alerts",
                    {"action": "unack", "ids": [alert_id]},
                ) as response:
                    restored = json.load(response)
                with self._post(
                    f"{base_url}/api/alerts",
                    {"action": "clear", "ids": [alert_id]},
                ) as response:
                    cleared = json.load(response)
                with self._post(
                    f"{base_url}/api/alerts",
                    {"action": "clear", "all": True},
                ) as response:
                    cleared_all = json.load(response)
                with urlopen(f"{base_url}/api/alerts", timeout=2) as response:
                    final_state = json.load(response)
            finally:
                server.close()

        self.assertTrue(acked["ok"])
        self.assertEqual(acked["changed"], 2)
        self.assertEqual(acked["stats"]["unread"], 0)
        self.assertEqual(restored["changed"], 1)
        self.assertEqual(restored["stats"]["unread"], 1)
        self.assertEqual(cleared["changed"], 1)
        self.assertEqual(cleared_all["changed"], 1)
        self.assertEqual(final_state["stats"]["total"], 0)

    def test_invalid_alert_requests_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._store(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with self.assertRaises(HTTPError) as bad_action:
                    self._post(f"{base_url}/api/alerts", {"action": "drop"})
                with self.assertRaises(HTTPError) as bad_body:
                    self._post(
                        f"{base_url}/api/alerts",
                        {"action": "ack"},
                        content_type="text/plain",
                    )
                with self.assertRaises(HTTPError) as bad_level:
                    urlopen(f"{base_url}/api/alerts?level=critical", timeout=2)
                with self.assertRaises(HTTPError) as read_only:
                    self._post(f"{base_url}/api/state", {"action": "ack"})
            finally:
                server.close()

        self.assertEqual(bad_action.exception.code, 400)
        self.assertEqual(bad_body.exception.code, 400)
        self.assertEqual(bad_level.exception.code, 400)
        self.assertEqual(read_only.exception.code, 405)

    def test_page_contains_alert_history_section(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._store(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/", timeout=2) as response:
                    html = response.read().decode("utf-8")
            finally:
                server.close()

        self.assertIn("告警历史", html)
        self.assertIn('id="alert-history"', html)
        self.assertIn('href="/alerts"', html)
        self.assertIn('data-nav-target="alert-history"', html)
        self.assertIn('id="alert-history-content"', html)
        self.assertIn('id="alert-range-filter"', html)
        self.assertIn('id="alert-ack-all-button"', html)
        self.assertIn('id="alert-clear-button"', html)
        self.assertLess(html.find('id="traffic"'), html.find('id="alert-history"'))
        self.assertLess(html.find('id="insights"'), html.find('id="alert-history"'))
        self.assertIn('id="alert-history-body"', html)
        self.assertIn("/api/alerts", html)


class GrokSessionDashboardTests(unittest.TestCase):
    """验证 Grok 活动会话以统一字段进入 Dashboard 状态。"""

    def setUp(self) -> None:
        from a_token_monitor import grok as grok_module

        grok_module._clear_quota_cache()
        patcher = mock.patch.object(
            grok_module, "_http_get_json", return_value=(0, None)
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(grok_module._clear_quota_cache)

    def test_grok_sessions_use_unified_fields(self) -> None:
        from a_token_monitor.multi_models import DetectionConfidence, SessionStatus
        from a_token_monitor.multi_models import TrackedSession as Model

        session = Model(
            thread_id="grok:session-1",
            session_id="session-1",
            jsonl_path="/home/dev/.grok/sessions/%2Fworkspace%2Fdemo/session-1/chat_history.jsonl",
            cwd="/workspace/demo",
            source="grok-cli",
            status=SessionStatus.RUNNING,
            confidence=DetectionConfidence.OPEN_FILE,
            first_seen_at=100.0,
            last_seen_at=200.0,
            pids=(4242,),
            last_event_at=190.0,
            last_event_type="updates.jsonl",
            product="grok",
            model="grok-4.6",
            project="/workspace/demo",
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            grok_home = root / ".grok"
            grok_home.mkdir(parents=True)
            registry = MultiSessionRegistry(root / "state")
            with (
                patch_provider(
                    "grok",
                    "active_sessions",
                    return_value=(session,),
                ),
                patch_provider(
                    "grok",
                    "read_quota",
                    return_value=None,
                ),
            ):
                state = build_multi_dashboard_state(
                    {"personal": registry},
                    homes={
                        "grok": (grok_home,),
                        "kimi": (),
                        "dsh": (),
                        "commandcode": (),
                        "claude": (),
                    },
                )

        grok_entries = [
            item for item in state["sessions"] if item.get("product") == "grok"
        ]
        self.assertEqual(len(grok_entries), 1)
        entry = grok_entries[0]
        self.assertEqual(entry["session_id"], "session-1")
        self.assertEqual(entry["source"], "grok-cli")
        self.assertEqual(entry["cwd"], "/workspace/demo")
        self.assertEqual(entry["pids"], [4242])
        self.assertEqual(entry["status"], "running")
        self.assertEqual(entry["last_event_type"], "updates.jsonl")
        self.assertTrue(entry["process_backed"])
        self.assertEqual(entry["account"], "grok")
        # 统一会话模型字段
        self.assertEqual(entry["product"], "grok")
        self.assertEqual(entry["model"], "grok-4.6")
        self.assertEqual(entry["project"], "/workspace/demo")
        self.assertEqual(entry["started_at"], 100.0)
        self.assertEqual(entry["last_activity_at"], 190.0)
        self.assertIn("tokens", entry)
        self.assertIn("turns", entry)
        grok_accounts = [
            account for account in state["accounts"] if account.get("product") == "grok"
        ]
        self.assertTrue(grok_accounts)
        self.assertEqual(state["counts"]["active"], 1)


class NoCodexDashboardTests(unittest.TestCase):
    """验证没有 Codex 账号时 Dashboard 与 provider 隔离仍然可用。"""

    def _missing_homes(self, root: Path) -> dict[str, object]:
        missing = root / "missing"
        return {
            "homes": {
                "grok": (missing / "grok",),
                "kimi": (missing / "kimi",),
                "dsh": (missing / "dsh",),
                "commandcode": (missing / "commandcode",),
                "claude": (missing / "claude",),
            },
        }

    def test_state_without_any_account_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            state = build_multi_dashboard_state({}, **self._missing_homes(root))

        self.assertEqual(state["accounts"], [])
        self.assertEqual(state["sessions"], [])
        self.assertEqual(state["counts"], {})
        self.assertEqual(state["quotas"] if "quotas" in state else [], [])

    def test_server_serves_state_without_accounts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = DashboardServer(
                registries={},
                config=DashboardConfig(port=0),
                homes={
                    "grok": (root / "missing" / "grok",),
                    "kimi": (root / "missing" / "kimi",),
                    "dsh": (root / "missing" / "dsh",),
                    "commandcode": (root / "missing" / "commandcode",),
                    "claude": (root / "missing" / "claude",),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    status = response.status
                    state = json.load(response)
                with urlopen(f"{base_url}/", timeout=5) as response:
                    html = response.read().decode("utf-8")
            finally:
                server.close()

        self.assertEqual(status, 200)
        self.assertEqual(state["accounts"], [])
        self.assertEqual(state["sessions"], [])
        self.assertIn("Token Monitor", html)

    def test_one_failing_provider_does_not_break_state(self) -> None:
        """单个 provider 读取失败只降级自己，不影响其他 provider。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            grok_home = root / ".grok"
            grok_home.mkdir()
            claude_home = root / ".claude"
            claude_home.mkdir()
            (root / ".claude.json").write_text(
                json.dumps({"userID": "user-abc"}),
                encoding="utf-8",
            )
            with (
                patch_provider(
                    "grok",
                    "read_account",
                    side_effect=RuntimeError("模拟 Grok 目录损坏"),
                ),
                self.assertLogs("a_token_monitor.dashboard", level="ERROR") as captured,
            ):
                state = build_multi_dashboard_state(
                    {},
                    homes={
                        "grok": (grok_home,),
                        "kimi": (root / "missing" / "kimi",),
                        "dsh": (root / "missing" / "dsh",),
                        "commandcode": (root / "missing" / "commandcode",),
                        "claude": (claude_home,),
                    },
                )

        products = [item.get("product") for item in state["accounts"]]
        self.assertNotIn("grok", products)
        self.assertIn("claude", products)
        self.assertTrue(
            any("Grok 目录读取失败" in line for line in captured.output),
            captured.output,
        )

    def test_claude_config_dir_home_gets_its_own_account(self) -> None:
        """~/.claude-work 这类 CLAUDE_CONFIG_DIR 目录是独立账号，额度不能被默认目录覆盖。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            default_home = root / ".claude"
            work_home = root / ".claude-work"
            default_home.mkdir()
            work_home.mkdir()
            (root / ".claude.json").write_text(
                json.dumps(
                    {
                        "userID": "user-personal",
                        "oauthAccount": {"emailAddress": "me@example.com"},
                    }
                ),
                encoding="utf-8",
            )
            (work_home / ".claude.json").write_text(
                json.dumps(
                    {
                        "userID": "user-work",
                        "oauthAccount": {"emailAddress": "work@example.com"},
                    }
                ),
                encoding="utf-8",
            )
            used = {default_home: 10.0, work_home: 70.0}

            def quota(home: Path) -> QuotaSnapshot:
                return QuotaSnapshot(
                    observed_at=1_000.0,
                    windows=(
                        QuotaWindow(
                            limit_id="claude",
                            name="5-hour",
                            used_percent=used[home],
                            window_minutes=300.0,
                            resets_at=2_000.0,
                        ),
                    ),
                    source="claude-oauth",
                )

            with (
                patch_provider("claude", "read_quota", side_effect=quota),
                patch_provider("claude", "active_sessions", return_value=()),
            ):
                state = build_multi_dashboard_state(
                    {},
                    homes={"claude": (work_home, default_home)},
                )

        claude_accounts = {
            account["account_id"]: account
            for account in state["accounts"]
            if account.get("product") == "claude"
        }
        self.assertEqual(set(claude_accounts), {"user-personal", "user-work"})
        work = claude_accounts["user-work"]
        self.assertEqual(work["name"], "work@example.com")
        self.assertEqual(
            work["profiles"], [{"name": "claude", "codex_home": str(work_home)}]
        )
        self.assertEqual(work["quota"]["windows"][0]["used_percent"], 70.0)
        personal = claude_accounts["user-personal"]
        self.assertEqual(personal["quota"]["windows"][0]["used_percent"], 10.0)

    def test_account_without_quota_is_still_listed(self) -> None:
        """额度接口暂时不可用时账号仍保留在状态里，页面才能展示它的用量与会话。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            default_home = root / ".claude"
            work_home = root / ".claude-work"
            default_home.mkdir()
            work_home.mkdir()
            (root / ".claude.json").write_text(
                json.dumps({"userID": "user-personal"}),
                encoding="utf-8",
            )
            (work_home / ".claude.json").write_text(
                json.dumps({"userID": "user-work"}),
                encoding="utf-8",
            )

            def quota(home: Path) -> QuotaSnapshot | None:
                if home == work_home:
                    return None
                return QuotaSnapshot(
                    observed_at=1_000.0,
                    windows=(
                        QuotaWindow(
                            limit_id="claude",
                            name="5-hour",
                            used_percent=10.0,
                            window_minutes=300.0,
                            resets_at=2_000.0,
                        ),
                    ),
                    source="claude-oauth",
                )

            with (
                patch_provider("claude", "read_quota", side_effect=quota),
                patch_provider("claude", "active_sessions", return_value=()),
            ):
                state = build_multi_dashboard_state(
                    {},
                    homes={"claude": (work_home, default_home)},
                )

        accounts = {
            account["account_id"]: account
            for account in state["accounts"]
            if account.get("product") == "claude"
        }
        self.assertEqual(set(accounts), {"user-personal", "user-work"})
        self.assertIsNone(accounts["user-work"]["quota"])
        self.assertIsNotNone(accounts["user-personal"]["quota"])


class ClaudeSessionDashboardTests(unittest.TestCase):
    """验证 Claude Code 活动会话通过统一适配器进入 Dashboard 状态。"""

    def test_claude_sessions_use_unified_fields(self) -> None:
        session = TrackedSession(
            thread_id="claude:session-1",
            session_id="session-1",
            jsonl_path="/home/dev/.claude/projects/-home-dev-proj/session-1.jsonl",
            cwd="/home/dev/proj",
            source="claude-cli",
            status=SessionStatus.RUNNING,
            confidence=DetectionConfidence.OPEN_FILE,
            first_seen_at=100.0,
            last_seen_at=200.0,
            pids=(9,),
            last_event_at=150.0,
            last_event_type="assistant",
            product="claude",
            model="claude-sonnet-4-5",
            project="/home/dev/proj",
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            claude_home = root / ".claude"
            claude_home.mkdir(parents=True)
            registry = MultiSessionRegistry(root / "state")
            with (
                patch_provider(
                    "claude",
                    "active_sessions",
                    return_value=(session,),
                ),
                patch_provider(
                    "grok",
                    "read_quota",
                    return_value=None,
                ),
            ):
                state = build_multi_dashboard_state(
                    {"personal": registry},
                    homes={
                        "grok": (root / "missing" / "grok",),
                        "kimi": (root / "missing" / "kimi",),
                        "dsh": (root / "missing" / "dsh",),
                        "commandcode": (root / "missing" / "commandcode",),
                        "claude": (claude_home,),
                    },
                )

        entries = [
            item for item in state["sessions"] if item.get("product") == "claude"
        ]
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["source"], "claude-cli")
        self.assertEqual(entry["model"], "claude-sonnet-4-5")
        self.assertEqual(entry["project"], "/home/dev/proj")
        self.assertEqual(entry["started_at"], 100.0)
        self.assertEqual(entry["last_activity_at"], 150.0)
        self.assertEqual(entry["pids"], [9])
        claude_accounts = [
            account
            for account in state["accounts"]
            if account.get("product") == "claude"
        ]
        self.assertTrue(claude_accounts)

    def test_claude_session_is_grouped_under_the_account_display_name(self) -> None:
        """Claude 活动会话必须归到邮箱卡片，不能另起一张哈希 ID 的 Codex 卡片。"""

        session = TrackedSession(
            thread_id="claude:session-1",
            session_id="session-1",
            jsonl_path="/home/dev/.claude/projects/-home-dev-proj/session-1.jsonl",
            cwd="/home/dev/proj",
            source="claude-cli",
            status=SessionStatus.RUNNING,
            confidence=DetectionConfidence.OPEN_FILE,
            first_seen_at=100.0,
            last_seen_at=200.0,
            pids=(9,),
            last_event_at=150.0,
            last_event_type="assistant",
            product="claude",
            model="claude-sonnet-4-5",
            project="/home/dev/proj",
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            claude_home = root / ".claude"
            claude_home.mkdir(parents=True)
            (root / ".claude.json").write_text(
                json.dumps(
                    {
                        "userID": "claude-hash-id",
                        "oauthAccount": {"emailAddress": "work@example.com"},
                    }
                ),
                encoding="utf-8",
            )
            registry = MultiSessionRegistry(root / "state")
            with (
                patch_provider(
                    "claude",
                    "active_sessions",
                    return_value=(session,),
                ),
                patch_provider("claude", "read_quota", return_value=None),
            ):
                state = build_multi_dashboard_state(
                    {"personal": registry},
                    homes={
                        "grok": (root / "missing" / "grok",),
                        "kimi": (root / "missing" / "kimi",),
                        "dsh": (root / "missing" / "dsh",),
                        "commandcode": (root / "missing" / "commandcode",),
                        "claude": (claude_home,),
                    },
                )

        entries = [
            item for item in state["sessions"] if item.get("product") == "claude"
        ]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["account"], "work@example.com")
        claude_accounts = [
            account
            for account in state["accounts"]
            if account.get("product") == "claude"
        ]
        self.assertEqual(len(claude_accounts), 1)
        account = claude_accounts[0]
        self.assertEqual(account["name"], "work@example.com")
        self.assertEqual(account["account_id"], "claude-hash-id")
        self.assertEqual(account["counts"]["active"], 1)
        # 不能再出现一张以哈希 ID 命名、产品被误判成 Codex 的重复卡片。
        self.assertNotIn("claude-hash-id", {item["name"] for item in state["accounts"]})


class SpeedAccountKeyTests(unittest.TestCase):
    """同一份日志不能以两个账号键各采一次，否则概览合计会重复。"""

    def _claude_state(
        self, root: Path, registry: MultiSessionRegistry, *, split: bool = False
    ) -> dict:
        claude_home = root / ".claude"
        claude_home.mkdir(parents=True)
        projects = claude_home / "projects" / "-home-dev-proj"
        projects.mkdir(parents=True)
        transcript = projects / "session-1.jsonl"
        transcript.write_text(
            "\n".join(
                json.dumps(line)
                for line in (
                    {
                        "type": "api-request",
                        "id": "request-1",
                        "timestamp": "2026-10-19T03:31:52.000Z",
                    },
                    {
                        "type": "assistant",
                        "timestamp": "2026-10-19T03:31:54.000Z",
                        "requestRef": "request-1",
                        "message": {
                            "id": "message-1",
                            "usage": {"output_tokens": 200},
                        },
                    },
                )
            )
            + "\n",
            encoding="utf-8",
        )
        account = ClaudeAccount(
            home=claude_home,
            account_id="claude-account-id",
            display_name="dev@example.com",
            profile_name="claude",
        )
        speed = SpeedTracker()
        now = time.time()
        with (
            patch_provider("claude", "read_account", return_value=account),
            patch_provider("claude", "read_quota", return_value=None),
            patch_provider("claude", "active_sessions", return_value=()),
        ):
            state = build_multi_dashboard_state(
                {"personal": registry},
                homes={
                    "grok": (root / "missing" / "grok",),
                    "kimi": (root / "missing" / "kimi",),
                    "dsh": (root / "missing" / "dsh",),
                    "commandcode": (root / "missing" / "commandcode",),
                    "claude": (claude_home,),
                },
                speed=speed,
                sample_speed=not split,
            )
            if split:
                # 中文注释：模拟 Dashboard 的拆分缓存：构建时不采样，之后单独采样。
                self.assertEqual(state["speed"]["accounts"], {})
                self.assertNotIn("speed", state["accounts"][0])
                keys = state.pop(SPEED_KEYS_FIELD)
                dashboard_state.apply_live_speed(
                    state,
                    speed=speed,
                    homes={"claude": (claude_home,)},
                    accounts_by_home=keys,
                )
        self.assertLess(abs(transcript.stat().st_mtime - now), 600)
        return state

    def test_recent_provider_file_uses_the_account_identity(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            state = self._claude_state(root, registry)
        self.assertEqual(list(state["speed"]["accounts"]), ["claude-account-id"])
        claude_account = next(
            account for account in state["accounts"] if account.get("product") == "claude"
        )
        self.assertIsNotNone(claude_account["speed"])

    def test_split_speed_sampling_matches_inline_sampling(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            inline = self._claude_state(root / "inline", registry)
            split = self._claude_state(root / "split", registry, split=True)
        self.assertNotIn(SPEED_KEYS_FIELD, inline)
        self.assertEqual(list(split["speed"]["accounts"]), ["claude-account-id"])
        claude_account = next(
            account for account in split["accounts"] if account.get("product") == "claude"
        )
        self.assertIsNotNone(claude_account["speed"])

    def test_sampled_account_is_counted_once_in_the_kpi(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            state = self._claude_state(root, registry)
        # 空 transcript 没有用量，这里只验证键集合：一个账号一个键，
        # 不会同时出现账号 ID 与产品名两份。
        self.assertEqual(
            set(state["speed"]["accounts"]),
            {"claude-account-id"},
        )


class RecentProviderFileTests(unittest.TestCase):
    """速度补采的文件发现必须使用产品 ID，并缓存重复的全目录扫描。"""

    def test_commandcode_uses_product_id_and_main_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".commandcode"
            project = home / "projects" / "demo"
            project.mkdir(parents=True)
            transcript = project / "session-1.jsonl"
            transcript.write_text('{"type":"session"}\n', encoding="utf-8")
            meta = project / "session-1.meta.json"
            meta.write_text("{}", encoding="utf-8")
            checkpoints = project / "session-1.checkpoints.jsonl"
            checkpoints.write_text("{}\n", encoding="utf-8")
            now = time.time()
            os.utime(transcript, (now - 120, now - 120))
            os.utime(meta, (now, now))
            os.utime(checkpoints, (now, now))

            candidates = dashboard_state._recent_provider_files(
                {"commandcode": (home,)},
                accounts_by_home={
                    str(home): {"account_id": "commandcode-account"}
                },
                window_seconds=600,
            )

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["product"], "command-code")
        self.assertEqual(candidates[0]["jsonl_path"], str(transcript))
        self.assertEqual(candidates[0]["account_id"], "commandcode-account")

    def test_file_discovery_cache_hits_negative_results_and_clear(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory) / ".claude"
            home.mkdir()
            cache = _RecentFileCache(ttl_seconds=30)
            with mock.patch.object(
                dashboard_state, "_newest_provider_file", return_value=None
            ) as discover:
                first = dashboard_state._recent_provider_files(
                    {"claude": (home,)}, cache=cache
                )
                second = dashboard_state._recent_provider_files(
                    {"claude": (home,)}, cache=cache
                )
                # 没有文件的目录同样要缓存，否则每 5 秒仍会 glob 一次。
                self.assertEqual(discover.call_count, 1)
                self.assertEqual(first, [])
                self.assertEqual(second, [])

                cache.clear()
                dashboard_state._recent_provider_files(
                    {"claude": (home,)}, cache=cache
                )
                self.assertEqual(discover.call_count, 2)

    def test_file_discovery_cache_expires(self) -> None:
        home = Path("/nonexistent/example-home")
        cache = _RecentFileCache(ttl_seconds=30)
        calls: list[int] = []

        def loader() -> None:
            calls.append(1)
            return None

        with mock.patch(
            "a_token_monitor.dashboard.state.time.monotonic",
            side_effect=[100.0, 131.0, 131.0],
        ):
            self.assertIsNone(cache.get("claude", home, 600, loader))
            self.assertIsNone(cache.get("claude", home, 600, loader))
        self.assertEqual(len(calls), 2)


class ThemeTests(unittest.TestCase):
    """验证白天 / 夜间主题的变量覆盖与切换入口。"""

    CORE_PALETTE_VARS = frozenset(
        {
            "--bg",
            "--sidebar",
            "--panel",
            "--text",
            "--muted",
            "--line",
            "--track",
            "--violet",
            "--violet-soft",
            "--violet-border",
            "--violet-border-accent",
            "--violet-border-strong",
            "--violet-border-active",
            "--violet-border-selected",
            "--violet-text",
            "--violet-text-accent",
            "--violet-text-soft",
            "--violet-text-strong",
            "--violet-glow",
            "--heatmap-0",
            "--heatmap-1",
            "--heatmap-2",
            "--heatmap-3",
            "--heatmap-4",
            "--focus-ring",
            "--shadow",
            "--overlay-hover",
            "--overlay-chip",
            "--overlay-scrim",
        }
    )
    THEME_BLOCK = re.compile(
        r"[^{}]*?(?::root|\[data-theme=\"(?:light|dark)\"\]|\.palette-swatch)[^{]*\{[^{}]*\}",
        re.S,
    )
    PALETTE_SELECTOR = re.compile(
        r'\[data-theme="(light|dark)"\]\[data-palette="([a-z0-9-]+)"\]'
    )

    @staticmethod
    def _variables(block: str) -> set[str]:
        return set(re.findall(r"(--[a-z0-9-]+)\s*:", block))

    @staticmethod
    def _page_style(page: str) -> str:
        return re.search(r"<style>(.*?)</style>", page, re.S).group(1)

    def _blocks(self) -> tuple[str, str]:
        style = self._page_style(_DASHBOARD_HTML)
        dark = re.search(r":root(?:\s*,[^{]+)?\s*\{(.*?)\}", style, re.S).group(1)
        light = re.search(
            r'html\[data-theme="light"\](?:\s*,[^{]+)?\s*\{(.*?)\}',
            style,
            re.S,
        ).group(1)
        return dark, light

    def _palette_ids_from_css(self, style: str) -> dict[str, set[str]]:
        ids: dict[str, set[str]] = {"light": {"default"}, "dark": {"default"}}
        for theme, palette in self.PALETTE_SELECTOR.findall(style):
            ids[theme].add(palette)
        return ids

    @staticmethod
    def _palette_ids_from_js(page: str, mode: str) -> list[str]:
        start = page.index("const THEME_PALETTES")
        chunk = page[start : start + 2000]
        block = re.search(rf"\b{mode}:\s*\[(.*?)\]", chunk, re.S)
        assert block is not None, f"THEME_PALETTES 缺少 {mode}"
        return re.findall(r"\bid:\s*'([a-z0-9-]+)'", block.group(1))

    @staticmethod
    def _palette_ids_from_boot(page: str, mode: str) -> list[str]:
        boot = re.search(r"<script>(.*?)</script>", page, re.S).group(1)
        block = re.search(rf"\b{mode}:\s*\[([^\]]+)\]", boot)
        assert block is not None, f"theme-boot 缺少 {mode} 白名单"
        return re.findall(r"'([a-z0-9-]+)'", block.group(1))

    def test_light_theme_overrides_every_dark_variable(self) -> None:
        """白天模式必须覆盖全部语义变量，否则会漏出深色底。"""

        dark, light = self._blocks()

        self.assertTrue(self._variables(dark))
        self.assertEqual(
            sorted(self._variables(dark) - self._variables(light)),
            [],
        )
        self.assertIn("color-scheme: dark", dark)
        self.assertIn("color-scheme: light", light)

    def test_theme_blocks_contain_no_hardcoded_colors(self) -> None:
        """两个页面的主题块之外都不允许再有硬编码颜色，否则白天模式会漏色。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                style = self._page_style(page)
                body = self.THEME_BLOCK.sub("", style)
                leftovers = re.findall(
                    r"#[0-9a-fA-F]{3,8}\b|rgba?\([^)]*\)",
                    body,
                )
                self.assertEqual(leftovers, [])

    def test_each_mode_has_at_least_five_palettes(self) -> None:
        """白天、夜间各至少 5 套配色（含 default），同一模式内 id 不重复。"""

        style = self._page_style(_DASHBOARD_HTML)
        ids = self._palette_ids_from_css(style)
        for mode in ("light", "dark"):
            with self.subTest(mode=mode):
                self.assertGreaterEqual(len(ids[mode]), 5)
                self.assertIn("default", ids[mode])
        html_ids = re.findall(
            r'html\[data-theme="(light|dark)"\]\[data-palette="([a-z0-9-]+)"\]',
            style,
        )
        self.assertEqual(
            len(html_ids),
            len(set(html_ids)),
            "同一模式的 palette id 在 html 选择器里必须唯一",
        )

    def test_palette_blocks_cover_core_variables(self) -> None:
        """每个配色块都要覆盖底色、文字、violet、heatmap 等核心变量。"""

        style = self._page_style(_DASHBOARD_HTML)
        dark, light = self._blocks()
        for name, block in (("dark-default", dark), ("light-default", light)):
            with self.subTest(palette=name):
                missing = sorted(self.CORE_PALETTE_VARS - self._variables(block))
                self.assertEqual(missing, [])
        for match in re.finditer(
            r'html\[data-theme="(light|dark)"\]\[data-palette="([a-z0-9-]+)"\][^{]*\{(.*?)\}',
            style,
            re.S,
        ):
            theme, palette, block = match.groups()
            with self.subTest(theme=theme, palette=palette):
                missing = sorted(self.CORE_PALETTE_VARS - self._variables(block))
                self.assertEqual(missing, [])

    def test_palette_ids_match_across_css_js_and_boot(self) -> None:
        """theme-boot 与 theme.js 的白名单必须和 CSS 里的 id 一致。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            style = self._page_style(page)
            css_ids = self._palette_ids_from_css(style)
            with self.subTest(page=name):
                for mode in ("light", "dark"):
                    js_ids = self._palette_ids_from_js(page, mode)
                    boot_ids = self._palette_ids_from_boot(page, mode)
                    self.assertEqual(set(js_ids), css_ids[mode])
                    self.assertEqual(set(boot_ids), css_ids[mode])
                    self.assertEqual(js_ids[0], "default")
                    self.assertEqual(boot_ids[0], "default")

    def test_settings_page_has_theme_palette_block(self) -> None:
        """设置页有外观主题区块和侧栏锚点。"""

        self.assertIn('id="theme-settings"', _SETTINGS_HTML)
        self.assertIn('href="#theme-settings"', _SETTINGS_HTML)
        self.assertIn('id="theme-palettes"', _SETTINGS_HTML)
        self.assertIn('id="theme-count"', _SETTINGS_HTML)
        self.assertIn("window.tokenMonitorTheme", _SETTINGS_HTML)
        self.assertIn("window.tokenMonitorTheme", _DASHBOARD_HTML)

    def test_theme_toggle_is_wired(self) -> None:
        """页面要有切换按钮、localStorage 记忆与系统偏好监听。"""

        for marker in (
            'id="theme-toggle"',
            'id="theme-label"',
            "data-theme-mode",
            "a-token-monitor-theme",
            "prefers-color-scheme: light",
            "theme-icon-light",
            "theme-icon-dark",
        ):
            self.assertIn(marker, _DASHBOARD_HTML)

    def test_both_pages_share_one_theme_implementation(self) -> None:
        """Dashboard 与设置页共用同一份主题实现，且不能重复注入。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                self.assertNotIn("__THEME_", page)
                self.assertEqual(page.count("const THEME_STORAGE_KEY"), 1)
                self.assertEqual(page.count('id="theme-toggle"'), 1)
                # 一处用于首屏预置，一处用于跟随系统时的运行时监听
                self.assertEqual(page.count("prefers-color-scheme: light"), 2)
                self.assertIn('id="theme-label"', page)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证配色切换")
    def test_set_palette_writes_storage_and_dataset(self) -> None:
        """setPalette 写入 localStorage，当前模式立刻改 data-palette。"""

        start = _SETTINGS_HTML.index("  const THEME_STORAGE_KEY")
        end = _SETTINGS_HTML.index("  const LANGUAGE_STORAGE_KEY")
        theme_js = _SETTINGS_HTML[start:end]
        script = f"""
const assert = require('node:assert/strict');
const store = {{
  'a-token-monitor-theme': 'dark',
  'a-token-monitor-theme-dark': 'not-a-palette'
}};
const root = {{dataset: {{}}}};
global.document = {{
  documentElement: root,
  getElementById: () => null
}};
global.window = {{
  localStorage: {{
    getItem: (key) => Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null,
    setItem: (key, value) => {{ store[key] = String(value); }}
  }},
  matchMedia: () => ({{matches: false, addEventListener() {{}}}})
}};
{theme_js}
const api = window.tokenMonitorTheme;
assert.equal(root.dataset.theme, 'dark');
assert.equal(root.dataset.palette, 'default', '非法配色 id 应回退到 default');
api.setPalette('dark', 'mocha');
assert.equal(store['a-token-monitor-theme-dark'], 'mocha');
assert.equal(root.dataset.palette, 'mocha');
api.setPalette('light', 'paper');
assert.equal(store['a-token-monitor-theme-light'], 'paper');
assert.equal(root.dataset.palette, 'mocha', '改另一组只保存，不切换当前配色');
api.setPalette('dark', 'nope');
assert.equal(root.dataset.palette, 'default');
console.log('ok');
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")


class FontScaleTests(unittest.TestCase):
    """字号档位：首屏预置、CSS 乘比例、设置页入口。"""

    def test_both_pages_include_the_boot_script(self) -> None:
        """两个页面各含一次 localStorage 预置脚本。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                head = page.split("<style>", 1)[0]
                self.assertEqual(head.count("a-token-monitor-font-scale"), 1)
                self.assertIn("setProperty('--font-scale'", head)
                self.assertIn("dataset.fontScale", head)

    def test_pages_have_no_unscaled_px_font_size(self) -> None:
        """样式和主页脚本里不能再留下未乘 --font-scale 的 px 字号。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                style = re.search(r"<style>(.*?)</style>", page, re.S).group(1)
                self.assertEqual(re.findall(r"font-size:\s*\d+px", style), [])
                self.assertEqual(re.findall(r"font:\s*\d+px", style), [])
        script = _DASHBOARD_HTML[
            _DASHBOARD_HTML.rindex("<script>") + len("<script>") : _DASHBOARD_HTML.rindex(
                "</script>"
            )
        ]
        self.assertEqual(re.findall(r"font-size:\d+px", script), [])

    def test_settings_page_has_the_display_block(self) -> None:
        """设置页有字体大小区块和对应的侧栏锚点。"""

        self.assertIn('id="display-settings"', _SETTINGS_HTML)
        self.assertIn('href="#display-settings"', _SETTINGS_HTML)
        self.assertIn('id="font-scale-content"', _SETTINGS_HTML)
        self.assertIn("FONT_SCALE_VALUES", _SETTINGS_HTML)
        self.assertIn("['0.9','1','1.12','1.25']", _SETTINGS_HTML.replace(" ", ""))

    def test_root_block_does_not_define_font_scale(self) -> None:
        """--font-scale 不能放进 :root，否则白天主题覆盖测试会要求再写一遍。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                style = re.search(r"<style>(.*?)</style>", page, re.S).group(1)
                dark = re.search(r":root(?:\s*,[^{]+)?\s*\{(.*?)\}", style, re.S).group(1)
                self.assertNotIn("--font-scale", dark)


class ProjectLinkTests(unittest.TestCase):
    """项目仓库链接：地址统一来自 updates.py。"""

    def test_both_pages_link_to_the_repository(self) -> None:
        """两页顶栏都有带文字的仓库链接，且占位符已全部替换。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                self.assertIn(f'class="github-link" href="{PROJECT_URL}"', page)
                self.assertIn("<span>GitHub</span>", page)
                self.assertIsNone(re.search(r"__(?:PROJECT|RELEASES|ISSUES)_\w+__", page))

    def test_settings_page_has_the_about_block(self) -> None:
        """设置页有关于区块、侧栏锚点以及发布说明和问题反馈链接。"""

        self.assertIn('id="about-settings"', _SETTINGS_HTML)
        self.assertIn('href="#about-settings"', _SETTINGS_HTML)
        self.assertIn(f'href="{RELEASES_URL}"', _SETTINGS_HTML)
        self.assertIn(f'href="{ISSUES_URL}"', _SETTINGS_HTML)

    def test_update_panel_links_to_releases_and_repository(self) -> None:
        """升级面板同时给出发布说明与项目仓库。"""

        self.assertIn(f'id="update-link" class="update-link" href="{RELEASES_URL}"', _DASHBOARD_HTML)
        self.assertIn(
            f'id="update-repository" class="update-link" href="{PROJECT_URL}"', _DASHBOARD_HTML
        )

    def test_english_pages_label_the_repository(self) -> None:
        """英文页面里的新增文案已翻译。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                self.assertIn("Project GitHub repository", substitute(page, "en"))
        self.assertIn(">Project repository</a>", substitute(_DASHBOARD_HTML, "en"))
        self.assertIn("<dt>Project repository</dt>", substitute(_SETTINGS_HTML, "en"))


class SidebarCollapseTests(unittest.TestCase):
    """侧栏折叠：首屏预置、按钮注入、桌面断点样式、交互脚本。"""

    def test_both_pages_include_the_boot_script(self) -> None:
        """两个页面在样式之前各含一次侧栏预置脚本。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                head = page.split("<style>", 1)[0]
                self.assertEqual(head.count("a-token-monitor-sidebar"), 1)
                self.assertIn("dataset.sidebar", head)

    def test_both_pages_have_the_toggle_button(self) -> None:
        """两个页面都注入折叠按钮，且按钮指向带 id 的侧栏。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                self.assertEqual(page.count('id="sidebar-toggle"'), 1)
                self.assertIn('aria-controls="app-sidebar"', page)
                self.assertIn('id="app-sidebar"', page)
                self.assertNotIn("__SIDEBAR_TOGGLE__", page)

    def test_english_page_translates_toggle_labels(self) -> None:
        """英文页的按钮文案和脚本里的切换文案都是英文。"""

        page = substitute(_DASHBOARD_HTML, "en")
        self.assertIn('title="Collapse sidebar"', page)
        self.assertIn("'Expand sidebar'", page)
        self.assertNotIn("收起侧栏", page)
        self.assertNotIn("展开侧栏", page)

    def test_collapsed_rules_are_desktop_only(self) -> None:
        """折叠样式全部放在 min-width: 901px 媒体查询里，窄屏布局不受影响。"""

        selector = 'html[data-sidebar="collapsed"]'
        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                style = re.search(r"<style>(.*?)</style>", page, re.S).group(1)
                style = re.sub(r"/\*.*?\*/", "", style, flags=re.S)
                self.assertIn(selector, style)
                ranges = []
                for match in re.finditer(r"@media\s*\(min-width:\s*901px\)\s*\{", style):
                    depth, index = 1, match.end()
                    while depth:
                        char = style[index]
                        depth += (char == "{") - (char == "}")
                        index += 1
                    ranges.append((match.start(), index))
                self.assertTrue(ranges)
                for found in re.finditer(re.escape(selector), style):
                    self.assertTrue(
                        any(start < found.start() < end for start, end in ranges),
                        style[found.start() : found.start() + 80],
                    )

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证侧栏折叠")
    def test_toggle_updates_dataset_storage_and_link_titles(self) -> None:
        """toggle 切换 data-sidebar、按钮状态、存储和链接提示；存储抛异常也不报错。"""

        from a_token_monitor.dashboard.assets import _SIDEBAR_SCRIPT

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            with self.subTest(page=name):
                self.assertEqual(page.count(_SIDEBAR_SCRIPT), 1)
        script = """
const assert = require('node:assert/strict');
const source = __SOURCE__;
const makeLink = (text) => ({
  title: '',
  querySelector: (selector) => (selector === 'span' ? {textContent: text} : null),
  removeAttribute(name) { if (name === 'title') this.title = ''; }
});
const setup = (storage) => {
  const root = {dataset: {}};
  const attrs = {};
  const button = {
    title: '收起侧栏',
    setAttribute(name, value) { attrs[name] = String(value); },
    addEventListener(type, handler) { if (type === 'click') this.click = handler; }
  };
  const links = [makeLink('总览'), makeLink('设置')];
  global.document = {
    documentElement: root,
    getElementById: (id) => (id === 'sidebar-toggle' ? button : null),
    querySelectorAll: (selector) => (selector === '.sidebar-link' ? links : [])
  };
  global.window = {localStorage: storage};
  new Function(source)();
  return {root, attrs, button, links, api: window.tokenMonitorSidebar};
};
const store = {};
const memory = {
  getItem: (key) => (Object.prototype.hasOwnProperty.call(store, key) ? store[key] : null),
  setItem: (key, value) => { store[key] = String(value); }
};
let page = setup(memory);
assert.equal(page.root.dataset.sidebar, undefined);
assert.equal(page.attrs['aria-expanded'], 'true');
assert.deepEqual(page.links.map((link) => link.title), ['', '']);
page.button.click();
assert.equal(page.root.dataset.sidebar, 'collapsed');
assert.equal(page.api.isCollapsed(), true);
assert.equal(page.attrs['aria-expanded'], 'false');
assert.equal(page.attrs['aria-label'], '展开侧栏');
assert.equal(page.button.title, '展开侧栏');
assert.equal(store['a-token-monitor-sidebar'], 'collapsed');
assert.deepEqual(page.links.map((link) => link.title), ['总览', '设置']);
page.api.toggle();
assert.equal(page.root.dataset.sidebar, undefined);
assert.equal(page.api.isCollapsed(), false);
assert.equal(page.attrs['aria-expanded'], 'true');
assert.equal(page.attrs['aria-label'], '收起侧栏');
assert.equal(page.button.title, '收起侧栏');
assert.equal(store['a-token-monitor-sidebar'], 'expanded');
assert.deepEqual(page.links.map((link) => link.title), ['', '']);
// 预置脚本没跑成时，按存储补上折叠状态。
store['a-token-monitor-sidebar'] = 'collapsed';
page = setup(memory);
assert.equal(page.root.dataset.sidebar, 'collapsed');
assert.equal(page.links[1].title, '设置');
// 存储不可用：页面不报错，本次切换仍然生效。
const broken = {
  getItem() { throw new Error('denied'); },
  setItem() { throw new Error('denied'); }
};
page = setup(broken);
assert.equal(page.api.isCollapsed(), false);
page.api.toggle();
assert.equal(page.root.dataset.sidebar, 'collapsed');
assert.equal(page.attrs['aria-expanded'], 'false');
console.log('ok');
""".replace("__SOURCE__", json.dumps(_SIDEBAR_SCRIPT))
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")


class StylesheetIntegrityTests(unittest.TestCase):
    """防止样式块在重构中被整段删除。

    曾经因为合并 :root 块时吞掉了两个块之间的规则，导致 `box-sizing` 丢失、
    页面横向溢出、按钮错位；这里用几个关键锚点把这类事故钉住。
    """

    CRITICAL_SELECTORS = (
        "*",
        "body",
        ".app-shell",
        "main",
        "table",
        "th, td",
        ".table-wrap",
        ".panel",
        ".card",
        ".btn",
        ".topbar",
        ".topbar-actions",
        ".usage-tab",
        ".usage-tabs",
        ".usage-filter select",
        ".account-block",
        ".quota-rows",
        ".quota-row",
        ".quota-row-label",
        ".bar",
        ".pill",
        ".session-id",
        ".section-meta",
        ".section-count",
    )

    @staticmethod
    def _selectors() -> set[str]:
        return {
            " ".join(match.group(1).split())
            for match in re.finditer(r"(?m)^\s*([^\n{}]+?)\s*\{", _BASE_CSS)
        }

    def test_box_sizing_is_border_box(self) -> None:
        """全局 border-box 缺失会让所有带内边距的元素撑破布局。"""

        self.assertIn("* { box-sizing: border-box; }", _BASE_CSS)

    def test_layout_critical_selectors_survive(self) -> None:
        selectors = self._selectors()
        missing = [
            item for item in self.CRITICAL_SELECTORS if item not in selectors
        ]
        self.assertEqual(missing, [])

    def test_main_content_is_centered(self) -> None:
        """宽屏下主内容要在侧栏右侧居中，不能贴着侧栏、右边留一大片空白。

        侧栏固定 232px、主内容封顶 1500px；视口再宽时如果没有左右 auto
        外边距，1500px 的内容会一直靠左，右侧空白越拉越大。
        """

        main_rules = re.findall(r"\n    main \{([^}]*)\}", _BASE_CSS)
        self.assertTrue(main_rules, "base.css 缺少 main 规则")
        last_rule = main_rules[-1]
        self.assertRegex(last_rule, r"(?m)^\s*max-width:\s*1500px\s*;")
        self.assertTrue(
            re.search(r"(?m)^\s*margin-inline:\s*auto\s*;", last_rule)
            or re.search(r"(?m)^\s*margin:\s*0(?:px)?\s+auto\s*;", last_rule)
            or (
                re.search(r"(?m)^\s*margin-left:\s*auto\s*;", last_rule)
                and re.search(r"(?m)^\s*margin-right:\s*auto\s*;", last_rule)
            ),
            last_rule,
        )
        rule = last_rule.strip()
        for name, page in (
            ("dashboard", _DASHBOARD_HTML),
            ("settings", _SETTINGS_HTML),
        ):
            with self.subTest(page=name):
                style = re.search(r"<style>(.*?)</style>", page, re.S)
                self.assertIsNotNone(style)
                self.assertIn(rule, style.group(1))

    def test_account_cards_use_masonry_columns(self) -> None:
        """账号卡片按内容高度瀑布流排列；卡片内部结构保持固定。

        实测过的坑：百分比列用 auto 时进度条一行一个长度（259 / 274 / 294 / 314px）；
        总览主栏约 1420px 时排出 4 列，标题和速度徽章被挤出卡片。
        """

        css = _BASE_CSS + _DASHBOARD_CSS

        def rules(selector: str) -> list[str]:
            return re.findall(rf"\n    {re.escape(selector)} \{{([^}}]*)\}}", css)

        # base.css 里还有同名规则，层叠后生效的是 dashboard.css 这一条。
        list_rule = rules(".account-list")[-1]
        for declaration in (
            "display: block;",
            "column-width: 340px;",
            "column-count: 3;",
            "column-gap: 15px;",
        ):
            self.assertIn(declaration, list_rule)
        for count in (1, 2):
            self.assertIn(
                f'.account-list[data-count="{count}"] {{ column-count: {count}; }}',
                css,
            )
        self.assertIn(".account-list > .empty-state { column-span: all; }", css)
        block_rules = rules(".account-block")
        for declaration in ("break-inside: avoid", "min-width: 0"):
            self.assertTrue(
                any(declaration in rule for rule in block_rules), block_rules
            )
        self.assertNotIn("margin-top: auto; }", "".join(
            re.findall(r"\.account-block [^{}]*\{[^}]*\}", css)
        ))
        self.assertNotIn("min-height: 102px", css)
        self.assertIn(
            ".account-list, .account-list[data-count] { column-count: 1; }",
            _RESPONSIVE_CSS,
        )
        row_rules = rules(".quota-row")
        self.assertTrue(row_rules)
        self.assertTrue(
            any("92px minmax(60px, 1fr) 76px" in rule for rule in row_rules),
            row_rules,
        )
        meta_rules = rules(".account-meta")
        self.assertTrue(
            any("-webkit-line-clamp: 2" in rule for rule in meta_rules),
            meta_rules,
        )
        side_rules = rules(".account-side")
        self.assertTrue(side_rules)
        self.assertTrue(
            any(
                "nowrap" in rule and "grid-template-rows:" in rule
                for rule in side_rules
            ),
            side_rules,
        )
        speed_rules = rules(".account-speed")
        self.assertTrue(speed_rules)
        self.assertTrue(
            all("flex-wrap: wrap" not in rule for rule in speed_rules),
            speed_rules,
        )
        self.assertTrue(
            any(
                '"label bar percent"' in rule
                and '"label meta meta"' in rule
                and '"label extra extra"' in rule
                for rule in row_rules
            ),
            row_rules,
        )
        row_min_heights = [
            int(value)
            for rule in row_rules
            for value in re.findall(r"min-height:\s*(\d+)px", rule)
        ]
        self.assertTrue(
            row_min_heights and max(row_min_heights) >= 72,
            row_rules,
        )
        quota_meta_rules = rules(".quota-row-meta")
        self.assertTrue(quota_meta_rules)
        self.assertTrue(
            any(
                "nowrap" in rule and "text-overflow: ellipsis" in rule
                for rule in quota_meta_rules
            ),
            quota_meta_rules,
        )

    def test_usage_heatmap_fills_the_card_width(self) -> None:
        """热力图按卡片宽度铺满，不能固定 16px 只占左半边。

        格子用 `minmax(14px, 1fr)` 随宽度拉伸、`aspect-ratio` 保持正方形；
        星期标签和格子放在同一张网格里，行高才能跟着自动对齐。
        """

        page = _DASHBOARD_HTML
        self.assertIn(
            "grid-template-columns:max-content repeat(${weeks}, "
            "minmax(var(--heatmap-cell-min), 1fr))",
            page,
        )
        self.assertIn(
            ".heatmap-grid { display: grid; grid-template-rows: 16px repeat(7, auto); "
            "row-gap: var(--heatmap-gap); column-gap: var(--heatmap-gap); "
            "width: min-content; min-width: 100%; }",
            page,
        )
        self.assertIn(
            ".heatmap-cell { width: 100%; height: auto; aspect-ratio: 1; "
            "border-radius: 3px;",
            page,
        )
        self.assertIn(
            'class="heatmap-weekday" style="grid-column:1;grid-row:${index + 2}"',
            page,
        )
        self.assertIn(
            ".heatmap-weekday { position: sticky; left: 0; z-index: 1;",
            page,
        )
        self.assertNotIn('class="heatmap-weekdays"', page)
        # 旧实现用固定 16px 列宽，宽屏下格子只铺到卡片左侧，右边留一大片空白。
        self.assertNotIn("--heatmap-cell-size", page)
        self.assertNotIn("repeat(${weeks}, var(--heatmap-cell-size))", page)

    def test_usage_filters_and_summary_are_even_grids(self) -> None:
        """筛选区等宽排列、汇总卡自适应一行，避免参差换行与孤立的卡片。"""

        css = _DASHBOARD_CSS + _RESPONSIVE_CSS
        self.assertIn(
            ".usage-filters { display: grid; "
            "grid-template-columns: repeat(auto-fit, minmax(190px, 1fr));",
            css,
        )
        self.assertIn(
            ".usage-summary { display: grid; "
            "grid-template-columns: repeat(auto-fit, minmax(130px, 1fr));",
            css,
        )
        # 窄屏两列时，张数为奇数就让最后一张占满整行。
        self.assertIn(
            ".usage-summary-item:last-child:nth-child(odd) { grid-column: 1 / -1; }",
            css,
        )
        self.assertIn("@media (max-width: 760px) {", css)
        self.assertIn("@media (max-width: 700px) {", css)
        # 旧的固定三列与固定 220px 宽（会退化成 2+1 换行）不应再出现。
        self.assertNotIn("repeat(3, minmax(130px, 1fr))", css)
        self.assertNotIn(".usage-filter select { min-width: 220px", css)

    def test_summary_amounts_share_one_format(self) -> None:
        """汇总卡金额统一为「大额 2 位、小额 4 位」，精确值放 tooltip。"""

        page = _DASHBOARD_HTML
        self.assertIn("const formatUsdSummary = (value) => {", page)
        self.assertIn(
            "`$${number.toFixed(Math.abs(number) >= 1 ? 2 : 4)}`",
            page,
        )
        self.assertIn('title="${escapeHtml(formatUsd(totalUsd))}"', page)
        self.assertIn('title="${escapeHtml(formatUsd(totalCacheSavings))}"', page)

    def test_section_descriptions_stay_short(self) -> None:
        """区块说明只留一行摘要：细节放 README，避免标题下堆成长段落。"""

        for name, page in (("dashboard", _DASHBOARD_HTML), ("settings", _SETTINGS_HTML)):
            # 说明文字有的在静态 HTML（<p>），有的由折叠区块的 JS 模板给出（<span>），
            # 所以这里按 class 抓全部，而不是只看 <h2> 后面那一段。
            bodies = re.findall(r'class="section-description">([^<]*)<', page)
            self.assertTrue(bodies, f"{name} 应该还有区块说明")
            for body in bodies:
                with self.subTest(page=name, text=body[:24]):
                    self.assertLessEqual(
                        len(body),
                        90,
                        f"{name} 的说明太长（{len(body)} 字）：{body}",
                    )
                    self.assertGreater(len(body), 10)

    def test_page_switches_language_by_request(self) -> None:
        """页面语言：Accept-Language / 顶栏 cookie / ?lang= 都能切英文，默认中文。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            server = DashboardServer(
                registries={
                    "codex": MultiSessionRegistry(Path(temporary_directory) / "state")
                },
                config=DashboardConfig(port=0),
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            base = f"http://{server.address[0]}:{server.address[1]}"
            try:
                def fetch(path: str, headers: dict[str, str] | None = None) -> str:
                    request = Request(f"{base}{path}", headers=headers or {})
                    with urlopen(request, timeout=5) as response:
                        return response.read().decode("utf-8")

                chinese = fetch("/")
                english_header = fetch("/", {"Accept-Language": "en-US,en;q=0.9"})
                english_cookie = fetch(
                    "/",
                    {"Cookie": "a-token-monitor-language=en"},
                )
                english_query = fetch("/?lang=en")
                english_settings = fetch(
                    "/settings",
                    {"Accept-Language": "en-US"},
                )
            finally:
                server.close()

        from a_token_monitor import i18n

        self.assertIn('<html lang="zh-CN">', chinese)
        self.assertIn("用量与费用", chinese)
        for page in (english_header, english_cookie, english_query):
            self.assertIn('<html lang="en">', page)
            self.assertIn("Usage & cost", page)
            # 注释里的中文说明不算界面文案，去掉注释再比。
            self.assertNotIn("用量与费用", i18n._strip_comments(page))
        self.assertIn('<html lang="en">', english_settings)
        self.assertIn("Scan directories", english_settings)
        # 顶栏语言开关与预置脚本（含 cookie 名）必须存在于两种语言下。
        for page in (chinese, english_header):
            self.assertIn('id="language-toggle"', page)
            self.assertIn("a-token-monitor-language", page)

    def test_api_switches_language_by_request(self) -> None:
        """同一个接口：带 Accept-Language: en 时负载全英文，默认仍是中文。"""

        from a_token_monitor import i18n

        with tempfile.TemporaryDirectory() as temporary_directory:
            state_dir = Path(temporary_directory) / "state"
            server = DashboardServer(
                registries={"codex": MultiSessionRegistry(state_dir)},
                config=DashboardConfig(port=0),
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            base = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base}/api/state", timeout=5) as response:
                    chinese_payload = json.load(response)
                english_request = Request(
                    f"{base}/api/state",
                    headers={"Accept-Language": "en-US,en;q=0.9"},
                )
                with urlopen(english_request, timeout=5) as response:
                    english_payload = json.load(response)
            finally:
                server.close()

        def chinese_strings(value: object, path: str = "") -> list[tuple[str, str]]:
            found: list[tuple[str, str]] = []
            if isinstance(value, str):
                if i18n.contains_cjk(value):
                    found.append((path, value))
            elif isinstance(value, dict):
                for key, item in value.items():
                    found.extend(chinese_strings(item, f"{path}.{key}"))
            elif isinstance(value, list):
                for index, item in enumerate(value):
                    found.extend(chinese_strings(item, f"{path}[{index}]"))
            return found

        # 中文请求保持中文（定价说明是固定中文文案）。
        self.assertTrue(
            any("pricing.note" in path for path, _ in chinese_strings(chinese_payload))
        )
        # 英文请求不允许再出现中文。
        self.assertEqual(chinese_strings(english_payload), [])

    def test_shell_can_shrink_and_topbar_wraps(self) -> None:
        """主区域必须可收缩、顶栏允许换行，否则新增按钮会挤出视口。"""

        main_rules = re.findall(r"\n    main \{([^}]*)\}", _BASE_CSS)
        self.assertTrue(any("min-width: 0" in rule for rule in main_rules), main_rules)
        topbar = re.search(r"\n    \.topbar \{([^}]*)\}", _BASE_CSS)
        self.assertIsNotNone(topbar)
        self.assertIn("flex-wrap: wrap", topbar.group(1))
        actions = re.search(r"\n    \.topbar-actions \{([^}]*)\}", _BASE_CSS)
        self.assertIsNotNone(actions)
        self.assertIn("flex-wrap: wrap", actions.group(1))


def _decode_favicon_png(
    raw: bytes,
) -> tuple[int, int, list[list[tuple[int, int, int, int]]]]:
    """最小 PNG 解码器：只处理本模块生成的 8 位 RGBA、过滤器 0 的图标。"""

    assert raw[:8] == b"\x89PNG\r\n\x1a\n"
    offset = 8
    width = height = 0
    compressed = bytearray()
    while offset < len(raw):
        length = struct.unpack(">I", raw[offset : offset + 4])[0]
        kind = raw[offset + 4 : offset + 8]
        payload = raw[offset + 8 : offset + 8 + length]
        if kind == b"IHDR":
            width, height, depth, color_type = struct.unpack(">IIBB", payload[:10])
            assert (depth, color_type) == (8, 6)
        elif kind == b"IDAT":
            compressed.extend(payload)
        offset += 12 + length
    data = zlib.decompress(bytes(compressed))
    stride = width * 4
    rows: list[list[tuple[int, int, int, int]]] = []
    for row in range(height):
        start = row * (stride + 1)
        assert data[start] == 0, "图标 PNG 只应使用过滤器 0"
        line = data[start + 1 : start + 1 + stride]
        rows.append(
            [
                (line[index], line[index + 1], line[index + 2], line[index + 3])
                for index in range(0, stride, 4)
            ]
        )
    return width, height, rows


class SubscriptionPlanTests(unittest.TestCase):
    """验证订阅类型（Codex plus / prolite、Grok SuperGrok 等）的读取与合并。"""

    @staticmethod
    def _jwt(claims: dict) -> str:
        """构造一个只有 payload 有意义的假 JWT（不校验签名）。"""

        def encode(value: dict) -> str:
            raw = json.dumps(value, separators=(",", ":")).encode("utf-8")
            return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

        return f"{encode({'alg': 'none'})}.{encode(claims)}.signature"

    def test_reads_plan_from_id_token_claims(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory) / ".codex"
            home.mkdir(parents=True)
            (home / "auth.json").write_text(
                json.dumps(
                    {
                        "tokens": {
                            "account_id": "account-1",
                            "access_token": "SECRET-ACCESS",
                            "refresh_token": "SECRET-REFRESH",
                            "id_token": self._jwt(
                                {
                                    "sub": "user-1",
                                    "https://api.openai.com/auth": {
                                        "chatgpt_plan_type": "plus",
                                        "chatgpt_account_id": "account-1",
                                    },
                                }
                            ),
                        }
                    }
                ),
                encoding="utf-8",
            )

            plan = read_codex_plan_type(home)
            account = CodexAccount(
                name="codex",
                home=home,
                session_root=home / "sessions",
                state_dir=Path(temporary_directory) / "state",
                account_id="account-1",
                plan_type=plan,
            )

        self.assertEqual(plan, "plus")
        self.assertEqual(account.plan_type, "plus")

    def test_reads_plan_from_plain_field_and_handles_broken_auth(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            plain = root / "plain"
            plain.mkdir(parents=True)
            (plain / "auth.json").write_text(
                json.dumps({"tokens": {"chatgpt_plan_type": "prolite"}}),
                encoding="utf-8",
            )
            broken = root / "broken"
            broken.mkdir(parents=True)
            (broken / "auth.json").write_text("{not json", encoding="utf-8")
            weird = root / "weird"
            weird.mkdir(parents=True)
            (weird / "auth.json").write_text(
                json.dumps({"tokens": {"id_token": "not-a-jwt"}}),
                encoding="utf-8",
            )

            plain_plan = read_codex_plan_type(plain)
            broken_plan = read_codex_plan_type(broken)
            weird_plan = read_codex_plan_type(weird)
            missing_plan = read_codex_plan_type(root / "missing")

        self.assertEqual(plain_plan, "prolite")
        self.assertIsNone(broken_plan)
        self.assertIsNone(weird_plan)
        self.assertIsNone(missing_plan)

    def test_plan_type_is_cached_until_auth_file_changes(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            home = Path(temporary_directory) / ".codex"
            home.mkdir(parents=True)
            auth = home / "auth.json"
            auth.write_text(
                json.dumps({"tokens": {"chatgpt_plan_type": "plus"}}),
                encoding="utf-8",
            )
            original = auth.stat().st_mtime_ns
            first = read_codex_plan_type(home)
            # 内容变了但 mtime 被还原成原值时仍然命中缓存（避免每 5 秒重解析）。
            auth.write_text(
                json.dumps({"tokens": {"chatgpt_plan_type": "pro"}}),
                encoding="utf-8",
            )
            os.utime(auth, ns=(original, original))
            cached = read_codex_plan_type(home)
            # mtime 变化后必须重新解析。
            os.utime(auth, ns=(original + 1_000_000_000, original + 1_000_000_000))
            refreshed = read_codex_plan_type(home)

        self.assertEqual(first, "plus")
        self.assertEqual(cached, "plus")
        self.assertEqual(refreshed, "pro")

    def test_state_fills_missing_quota_plan_from_auth_file(self) -> None:
        """Codex 额度快照常常没有 planType，要从 profile 的 auth.json 补齐。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            home.mkdir(parents=True)
            (home / "auth.json").write_text(
                json.dumps({"tokens": {"chatgpt_plan_type": "plus"}}),
                encoding="utf-8",
            )
            registry = MultiSessionRegistry(root / "state")
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type=None,
                    source="app-server",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=20,
                            window_minutes=300,
                            resets_at=200,
                        ),
                    ),
                )
            )

            state = build_multi_dashboard_state(
                {"codex": registry},
                account_metadata={
                    "codex": {
                        "account_id": "account-1",
                        "profile_name": "codex",
                        "codex_home": str(home),
                    }
                },
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                },
            )

        self.assertEqual(state["quotas"][0]["plan_type"], "plus")
        self.assertEqual(state["accounts"][0]["plan_type"], "plus")

    def test_each_account_keeps_its_own_plan(self) -> None:
        """多账号时每个账号必须用自己的套餐。

        回归用例：套餐曾经在外层循环里算好、在内层循环里被复用，导致两个
        Codex 账号都显示成最后一个账号的套餐（plus / prolite 全变成 prolite）。
        """

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registries = {
                "codex": MultiSessionRegistry(root / "personal-state"),
                "codex-work": MultiSessionRegistry(root / "work-state"),
            }
            registries["codex"].save_quota(
                QuotaSnapshot(observed_at=100, plan_type=None, source="app-server")
            )
            registries["codex-work"].save_quota(
                QuotaSnapshot(observed_at=100, plan_type=None, source="app-server")
            )

            state = build_multi_dashboard_state(
                registries,
                account_metadata={
                    "codex": {
                        "account_id": "account-personal",
                        "profile_name": "codex",
                        "codex_home": str(root / "missing-personal"),
                        "plan_type": "plus",
                    },
                    "codex-work": {
                        "account_id": "account-work",
                        "profile_name": "codex-work",
                        "codex_home": str(root / "missing-work"),
                        "plan_type": "prolite",
                    },
                },
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                },
            )

        plans = {
            account["account_id"]: account["plan_type"]
            for account in state["accounts"]
        }
        self.assertEqual(
            plans,
            {"account-personal": "plus", "account-work": "prolite"},
        )
        quota_plans = {
            quota["account_id"]: quota["plan_type"] for quota in state["quotas"]
        }
        self.assertEqual(
            quota_plans,
            {"account-personal": "plus", "account-work": "prolite"},
        )

    def test_plans_come_from_each_accounts_auth_file(self) -> None:
        """两个 CODEX_HOME 各自解析自己的 id_token，互不串味。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            homes = {}
            for name, plan in (("personal", "plus"), ("work", "prolite")):
                home = root / f".codex-{name}"
                home.mkdir(parents=True)
                (home / "auth.json").write_text(
                    json.dumps(
                        {
                            "tokens": {
                                "account_id": f"account-{name}",
                                "id_token": self._jwt(
                                    {
                                        "https://api.openai.com/auth": {
                                            "chatgpt_plan_type": plan
                                        }
                                    }
                                ),
                            }
                        }
                    ),
                    encoding="utf-8",
                )
                homes[name] = home
            registries = {
                "codex": MultiSessionRegistry(root / "personal-state"),
                "codex-work": MultiSessionRegistry(root / "work-state"),
            }

            state = build_multi_dashboard_state(
                registries,
                account_metadata={
                    "codex": {
                        "account_id": "account-personal",
                        "profile_name": "codex",
                        "codex_home": str(homes["personal"]),
                    },
                    "codex-work": {
                        "account_id": "account-work",
                        "profile_name": "codex-work",
                        "codex_home": str(homes["work"]),
                    },
                },
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                },
            )

        self.assertEqual(
            {account["account_id"]: account["plan_type"] for account in state["accounts"]},
            {"account-personal": "plus", "account-work": "prolite"},
        )

    def test_auth_file_plan_wins_over_the_declared_snapshot(self) -> None:
        """auth.json 是 Codex 自己写的：续费 / 换号后不必重启 daemon。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = root / ".codex"
            home.mkdir(parents=True)
            (home / "auth.json").write_text(
                json.dumps({"tokens": {"chatgpt_plan_type": "plus"}}),
                encoding="utf-8",
            )
            registry = MultiSessionRegistry(root / "state")
            registry.save_quota(
                QuotaSnapshot(observed_at=100, plan_type=None, source="app-server")
            )

            state = build_multi_dashboard_state(
                {"codex": registry},
                account_metadata={
                    "codex": {
                        "account_id": "account-1",
                        "profile_name": "codex",
                        "codex_home": str(home),
                        # 账号构造时的旧快照，应当被 auth.json 覆盖。
                        "plan_type": "prolite",
                    }
                },
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                },
            )

        self.assertEqual(state["accounts"][0]["plan_type"], "plus")
        self.assertEqual(state["quotas"][0]["plan_type"], "plus")

    def test_declared_plan_is_the_fallback_when_auth_file_is_missing(self) -> None:
        """auth.json 读不到时（未登录 / 目录不存在）退回账号元数据里的值。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "state")
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type=None,
                    source="app-server",
                    windows=(),
                )
            )

            state = build_multi_dashboard_state(
                {"codex": registry},
                account_metadata={
                    "codex": {
                        "account_id": "account-1",
                        "profile_name": "codex",
                        "codex_home": str(root / "missing-home"),
                        "plan_type": "prolite",
                    }
                },
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                },
            )

        self.assertEqual(state["accounts"][0]["plan_type"], "prolite")
        self.assertEqual(state["quotas"][0]["plan_type"], "prolite")


class FaviconTests(unittest.TestCase):
    """验证浏览器标签图标：两个页面都注入，页面内 logo 与它同图，路由都能取到。"""
    def test_both_pages_link_the_favicon_once(self) -> None:
        token = _favicon_token()
        self.assertRegex(token, r"^[0-9a-f]{10}$")
        self.assertEqual(token, _favicon_token())
        for html in (_DASHBOARD_HTML, _SETTINGS_HTML):
            self.assertNotIn("__FAVICON__", html)
            self.assertEqual(html.count('rel="icon"'), 2)
            self.assertEqual(html.count(f'href="/favicon.ico?v={token}"'), 1)
            self.assertEqual(html.count(f'href="/favicon.svg?v={token}"'), 1)
            self.assertEqual(html.count('type="image/svg+xml"'), 1)
            # 版本参数让浏览器把它当成新图标，旧缓存不会一直顶着空白标签。
            self.assertEqual(html.count("?v="), 2)

    def test_svg_icon_is_valid_and_uses_shared_geometry(self) -> None:
        svg = _favicon_svg()
        root = ElementTree.fromstring(svg)

        self.assertEqual(root.tag, "{http://www.w3.org/2000/svg}svg")
        self.assertEqual(root.get("viewBox"), "0 0 64 64")
        # 图标是自包含的：不引用外部资源、不依赖主题（否则标签图标会跟着页面闪）。
        self.assertNotIn("<image", svg)
        self.assertNotIn("data-theme", svg)
        self.assertNotIn("prefers-color-scheme", svg)
        style = favicon_module._FAVICON_STYLE
        glyph = _FAVICON_GLYPHS[style]
        rects = [
            item
            for item in glyph
            if not isinstance(item, dict) and item[0] == "rect"
        ]
        groups = [item for item in root.iter() if item.tag.endswith("}g")]
        self.assertEqual(len(groups), 1)
        glyph_rects = [
            item for item in groups[0].iter() if item.tag.endswith("}rect")
        ]
        self.assertEqual(len(glyph_rects), len(rects))
        self.assertEqual(
            [
                (float(item.get("x")), float(item.get("y")))
                for item in glyph_rects
            ],
            [(item[1], item[2]) for item in rects],
        )
        # 有 cut 原语就必须有 mask，且洞用黑色画；没有就不能多画 mask。
        cuts = [item for item in glyph if isinstance(item, dict)]
        self.assertEqual("<mask" in svg, bool(cuts))
        if cuts:
            self.assertIn("black", svg)

    def test_all_candidate_styles_render(self) -> None:
        """Stitch 方案的每个候选都要能出 SVG 和位图，方便换方案。"""

        for style in _FAVICON_GLYPHS:
            with mock.patch.object(favicon_module, "_FAVICON_STYLE", style):
                svg = _favicon_svg()
                root = ElementTree.fromstring(svg)
                self.assertEqual(root.get("viewBox"), "0 0 64 64")
                self.assertIn("<linearGradient", svg)
                self.assertGreaterEqual(
                    len([item for item in root.iter() if item.tag.endswith("}rect")]),
                    1,
                )
                _, _, rows = _decode_favicon_png(favicon_module._favicon_png(32))
                painted = [
                    pixel
                    for row in rows
                    for pixel in row
                    if pixel[3] > 200
                ]
                self.assertGreater(len(painted), 200, style)
                # 图形必须真的画出白色部分，而不是只有一个空徽章。
                white = [pixel for pixel in painted if min(pixel[:3]) > 240]
                self.assertGreater(len(white), 20, style)

    def test_switching_the_style_changes_the_version_token(self) -> None:
        """换图标必须换 URL 指纹，否则浏览器会一直用旧图标。"""

        tokens = {}
        for style in _FAVICON_GLYPHS:
            with mock.patch.object(favicon_module, "_FAVICON_STYLE", style):
                tokens[style] = favicon_module._favicon_token()
        self.assertEqual(len(set(tokens.values())), len(tokens))

    def test_geometry_primitives_cover_their_shapes(self) -> None:
        """原语的点包含判定：直接决定光栅化结果，逐条钉住。"""

        inside = favicon_module._inside_shape
        self.assertTrue(inside(20.0, 20.0, ("circle", 20.0, 20.0, 4.0)))
        self.assertFalse(inside(26.0, 20.0, ("circle", 20.0, 20.0, 4.0)))
        # 圆环：只有描边宽度内的点算命中。
        self.assertTrue(inside(24.0, 20.0, ("ring", 20.0, 20.0, 4.0, 1.0)))
        self.assertFalse(inside(20.0, 20.0, ("ring", 20.0, 20.0, 4.0, 1.0)))
        # 圆头线段：端点外侧半个线宽内仍然算命中（圆头）。
        self.assertTrue(inside(13.0, 20.0, ("capsule", 10.0, 20.0, 30.0, 20.0, 6.0)))
        self.assertFalse(inside(6.0, 20.0, ("capsule", 10.0, 20.0, 30.0, 20.0, 6.0)))
        # 圆弧只覆盖给定角度区间。
        arc = ("arc", 20.0, 20.0, 10.0, 0.0, 90.0, 2.0)
        self.assertTrue(inside(30.0, 20.0, arc))
        self.assertFalse(inside(10.0, 20.0, arc))
        # 折线按到线段的最短距离判定。
        self.assertTrue(
            inside(15.0, 15.5, ("polyline", ((10.0, 10.0), (20.0, 20.0)), 2.0))
        )
        self.assertFalse(
            inside(10.0, 20.0, ("polyline", ((10.0, 10.0), (20.0, 20.0)), 2.0))
        )
        # 多边形按射线法填充。
        square = ("polygon", ((10.0, 10.0), (20.0, 10.0), (20.0, 20.0), (10.0, 20.0)))
        self.assertTrue(inside(15.0, 15.0, square))
        self.assertFalse(inside(25.0, 15.0, square))

    def test_cut_shapes_punch_holes_through_the_glyph(self) -> None:
        """挖洞处必须露出渐变底色，而不是白色。"""

        with mock.patch.object(favicon_module, "_FAVICON_STYLE", "bars"):
            _, _, rows = _decode_favicon_png(favicon_module._favicon_png(32))
        # 高水位刻度孔中心：画布 (46, 18.5) → 32px 图上的 (23, 9)。
        hole = rows[9][23]
        self.assertEqual(hole[3], 255)
        self.assertGreater(hole[2], hole[0])  # 露出的是蓝→青渐变，不是白色
        self.assertLess(min(hole[:3]), 240)

        # 盾牌里的脉搏线是描边洞：画布 (26, 33) 在脉搏线上 → 渐变而非白色。
        with mock.patch.object(favicon_module, "_FAVICON_STYLE", "guard"):
            _, _, shield = _decode_favicon_png(favicon_module._favicon_png(32))
        pulse = shield[16][13]
        self.assertEqual(pulse[3], 255)
        self.assertLess(min(pulse[:3]), 240)
        # 紧邻脉搏线上方的盾牌内部仍是白色，说明洞只挖在描边范围内。
        self.assertGreaterEqual(min(shield[21][13][:3]), 250)

    def test_ico_contains_16_and_32_pixel_pngs(self) -> None:
        ico = _favicon_ico()

        reserved, image_type, count = struct.unpack("<HHH", ico[:6])
        self.assertEqual((reserved, image_type, count), (0, 1, 2))
        self.assertIs(_favicon_ico(), ico)  # 生成结果缓存，重复请求不再重算
        sizes = []
        for index in range(count):
            entry = ico[6 + index * 16 : 22 + index * 16]
            width, height, _, _, planes, depth, length, offset = struct.unpack(
                "<BBBBHHII",
                entry,
            )
            self.assertEqual((width, height, planes, depth), (width, height, 1, 32))
            payload = ico[offset : offset + length]
            self.assertEqual(payload[:8], b"\x89PNG\r\n\x1a\n")
            header = payload[8:33]
            self.assertEqual(header[:4], struct.pack(">I", 13))  # IHDR 长度
            self.assertEqual(header[4:8], b"IHDR")
            png_width, png_height, depth, color_type = struct.unpack(
                ">IIBB",
                header[8:18],
            )
            self.assertEqual((png_width, png_height), (width, height))
            self.assertEqual((depth, color_type), (8, 6))
            sizes.append(width)
        self.assertEqual(sizes, [16, 32])

    # 每个方案在 32×32 光栅图上的锚点（像素坐标）：图形内部应为纯白、
    # 徽章内部无图形处应为渐变、圆角外应完全透明。
    PIXEL_ANCHORS = {
        "bars": {"white": (16, 16), "gradient": (6, 6)},
        "token": {"white": (16, 7), "gradient": (5, 5)},
        "gauge": {"white": (16, 8), "gradient": (5, 5)},
        "guard": {"white": (16, 24), "gradient": (5, 5)},
        "whale": {"white": (15, 16), "gradient": (5, 5)},
    }

    def test_rasterized_pixels_match_every_candidate(self) -> None:
        """逐像素校验：图形纯白、徽章是蓝到青渐变、圆角外透明。"""

        self.assertEqual(set(self.PIXEL_ANCHORS), set(_FAVICON_GLYPHS))
        for style, anchors in self.PIXEL_ANCHORS.items():
            with mock.patch.object(favicon_module, "_FAVICON_STYLE", style):
                width, height, rows = _decode_favicon_png(
                    favicon_module._favicon_png(32)
                )
            self.assertEqual((width, height), (32, 32), style)
            # 圆角外的像素完全透明，否则标签页上是方块。
            self.assertEqual(rows[0][0][3], 0, style)
            self.assertEqual(rows[31][31][3], 0, style)
            white = rows[anchors["white"][1]][anchors["white"][0]]
            self.assertEqual(white[3], 255, style)
            self.assertGreaterEqual(min(white[:3]), 250, style)
            gradient = rows[anchors["gradient"][1]][anchors["gradient"][0]]
            self.assertEqual(gradient[3], 255, style)
            self.assertLess(min(gradient[:3]), 250, style)
            self.assertGreater(gradient[2], gradient[0], style)

    def test_gradient_runs_from_violet_to_cyan(self) -> None:
        """底色必须是对角渐变：左上偏 violet（红>绿），右下偏 cyan（绿>红）。"""

        with mock.patch.object(favicon_module, "_FAVICON_STYLE", "guard"):
            _, _, rows = _decode_favicon_png(favicon_module._favicon_png(32))
        top_left = rows[4][4]
        bottom_right = rows[27][27]
        self.assertEqual((top_left[3], bottom_right[3]), (255, 255))
        # 两端分别是页面主色 violet 与状态色 cyan：色相从紫转到青。
        self.assertGreater(top_left[0], top_left[1])
        self.assertGreater(bottom_right[1], bottom_right[0])
        # 两端都保留很高的蓝色通道，整体仍是冷色调。
        self.assertGreater(top_left[2], 200)
        self.assertGreater(bottom_right[2], 200)
        # 绿通道必须明显上升，否则只是同一色的深浅变化。
        self.assertGreater(bottom_right[1] - top_left[1], 30)

    def test_page_logo_is_the_same_artwork_as_the_tab_icon(self) -> None:
        """页面内品牌图形与标签页图标必须出自同一份几何，不能各画一套。"""

        def geometry(svg: str) -> list[tuple[str, str, str, str, str]]:
            root = ElementTree.fromstring(svg)
            return [
                (
                    item.get("x"),
                    item.get("y"),
                    item.get("width"),
                    item.get("height"),
                    item.get("rx"),
                )
                for item in root.iter()
                if item.tag.endswith("}rect")
            ]

        mark = _brand_mark_svg()
        favicon = _favicon_svg()
        self.assertEqual(geometry(mark), geometry(favicon))
        self.assertEqual(
            [stop.get("stop-color") for stop in ElementTree.fromstring(mark).iter()
             if stop.tag.endswith("}stop")],
            [stop.get("stop-color") for stop in ElementTree.fromstring(favicon).iter()
             if stop.tag.endswith("}stop")],
        )
        # 标签页图标要有可访问名称；页面内的那个只是装饰（外层 aria-hidden）。
        self.assertIn('aria-label="Token Monitor"', favicon)
        self.assertIn('aria-hidden="true"', mark)
        self.assertNotIn("receipt", mark)

    def test_quota_payload_carries_the_unified_period(self) -> None:
        """窗口必须带 period / 展示名 / 时长文案，面板不再自己猜周期。"""

        summary = _quota_summary(
            QuotaSnapshot(
                observed_at=1.0,
                windows=(
                    QuotaWindow("codex", "primary", 2.0, 300.0, 10.0),
                    QuotaWindow("kimi", "limit_month_total", 17.9, None, None),
                ),
            )
        )
        self.assertIsNotNone(summary)
        windows = summary["windows"]
        self.assertEqual(windows[0]["period"], "five_hours")
        self.assertEqual(windows[0]["period_label"], "5 小时")
        self.assertEqual(windows[0]["duration_label"], "5 小时")
        self.assertEqual(windows[1]["period"], "month")
        self.assertEqual(windows[1]["period_label"], "月")
        self.assertEqual(windows[1]["duration_label"], "1 个月")

    def test_quota_payload_carries_projection(self) -> None:
        """窗口带出预测状态与预计耗尽时间，前端据此决定是否展示文案。"""

        summary = _quota_summary(
            QuotaSnapshot(
                observed_at=11_000.0,
                windows=(
                    QuotaWindow("codex", "primary", 60.0, 300.0, 20_000.0),
                    QuotaWindow("codex", "secondary", 100.0, 10_080.0, 20_000.0),
                    QuotaWindow("kimi", "limit_month_total", 17.9, None, None),
                ),
            )
        )
        self.assertIsNotNone(summary)
        windows = summary["windows"]
        self.assertEqual(windows[0]["projection_status"], "before_reset")
        self.assertEqual(windows[0]["projected_exhausted_at"], 17_000.0)
        self.assertEqual(windows[1]["projection_status"], "exhausted")
        self.assertEqual(windows[1]["projected_exhausted_at"], 11_000.0)
        self.assertEqual(windows[2]["projection_status"], "unknown")
        self.assertIsNone(windows[2]["projected_exhausted_at"])

    def test_quota_payload_hides_past_predicted_exhaustion(self) -> None:
        """预计用完时间已经过去却还没被新数据刷新时，不能再展示成倒计时。"""

        summary = _quota_summary(
            QuotaSnapshot(
                observed_at=11_000.0,
                windows=(QuotaWindow("codex", "primary", 60.0, 300.0, 20_000.0),),
            ),
            now=20_500.0,
        )
        self.assertIsNotNone(summary)
        windows = summary["windows"]
        self.assertEqual(windows[0]["projection_status"], "unknown")
        self.assertIsNone(windows[0]["projected_exhausted_at"])

    def test_quota_payload_keeps_future_predicted_exhaustion_with_now(self) -> None:
        """传入 now 但预测时间还没到时，仍然正常展示预计耗尽时间。"""

        summary = _quota_summary(
            QuotaSnapshot(
                observed_at=11_000.0,
                windows=(QuotaWindow("codex", "primary", 60.0, 300.0, 20_000.0),),
            ),
            now=12_000.0,
        )
        self.assertIsNotNone(summary)
        windows = summary["windows"]
        self.assertEqual(windows[0]["projection_status"], "before_reset")
        self.assertEqual(windows[0]["projected_exhausted_at"], 17_000.0)

    def test_quota_payload_without_now_keeps_past_predicted_exhaustion(self) -> None:
        """未传 now 时行为不变：仍然按快照自带的时间展示，不主动隐藏。"""

        summary = _quota_summary(
            QuotaSnapshot(
                observed_at=11_000.0,
                windows=(QuotaWindow("codex", "primary", 60.0, 300.0, 20_000.0),),
            )
        )
        self.assertIsNotNone(summary)
        windows = summary["windows"]
        self.assertEqual(windows[0]["projection_status"], "before_reset")
        self.assertEqual(windows[0]["projected_exhausted_at"], 17_000.0)

    def test_quota_rows_only_show_present_periods(self) -> None:
        """只渲染上游实际返回的周期：不再有固定占位，三种状态（正常 / 待采集 / 无数据）仍保留。"""

        page = _DASHBOARD_HTML
        # 固定周期常量已删除，缺的周期不占位、不标「不适用」。
        self.assertNotIn("QUOTA_FIXED_PERIODS", page)
        self.assertIn("const QUOTA_PERIOD_ORDER = ['five_hours', 'day', 'week', 'month', 'other'];", page)
        self.assertIn("const renderQuotaRows = (quotas) => {", page)
        self.assertIn("const quotaForecastText = (window) => {", page)
        self.assertIn('class="quota-forecast', page)
        self.assertIn("该订阅没有${escapeHtml(label)}额度", page)
        self.assertIn("暂无额度窗口数据，这里只统计用量", page)
        self.assertIn("待采集", page)
        self.assertIn("另有 ${rest.length} 条", page)
        # 旧的「一个窗口一张卡片」渲染不应该留下任何残骸。
        for stale in ("renderQuotaCards", "quota-card", "quota-grid", "quota-meta"):
            self.assertNotIn(stale, page)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证额度行渲染")
    def test_quota_rows_render_only_periods_the_subscription_has(self) -> None:
        """只渲染订阅实际有的周期：缺的周期不占位、不标「不适用」；5 小时排在周之前。"""

        # 中文注释：直接截取产品代码里的 QUOTA_PERIOD_LABELS 到 renderQuotaRows 结束的位置，
        # 避免另写一份渲染逻辑作为测试。
        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const QUOTA_PERIOD_LABELS ="): _DASHBOARD_HTML.index(
                "  // 活动会话整块默认折叠"
            )
        ]
        stubs = (
            "const escapeHtml = (value) => String(value);\n"
            "const formatPercent = (value) => `${value}%`;\n"
            "const formatReset = (value) => `R${value}`;\n"
            "const formatTime = (value) => `T${value}`;\n"
        )
        script = (
            stubs
            + helpers
            + r"""
const makeWindow = (period) => ({
  period, limit_id: 'acc', name: period, used_percent: 10, resets_at: 1, duration_label: period,
});
const cases = {
  onlyFiveHours: [{product: 'codex', windows: [makeWindow('five_hours')]}],
  onlyMonth: [{product: 'codex', windows: [makeWindow('month')]}],
  fiveHoursAndWeek: [{product: 'codex', windows: [makeWindow('week'), makeWindow('five_hours')]}],
  noWindows: [{product: 'codex', windows: []}],
};
const summarize = (html) => ({
  labels: [...html.matchAll(/quota-row-label">([^<]+)</g)].map((match) => match[1]),
  absentRows: html.includes('quota-row absent'),
  naText: html.includes('不适用'),
  note: html.includes('暂无额度窗口数据，这里只统计用量'),
});
console.log(JSON.stringify(Object.fromEntries(
  Object.entries(cases).map(([key, quotas]) => [key, summarize(renderQuotaRows(quotas))]),
)));
"""
        )
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        summary = json.loads(result.stdout)

        # 只有 5 小时窗口：只出现一行，不出现「不适用」占位行。
        self.assertEqual(summary["onlyFiveHours"]["labels"], ["5 小时"])
        self.assertFalse(summary["onlyFiveHours"]["absentRows"])
        self.assertFalse(summary["onlyFiveHours"]["naText"])
        # 只有月窗口：只有一行「月」。
        self.assertEqual(summary["onlyMonth"]["labels"], ["月"])
        self.assertFalse(summary["onlyMonth"]["absentRows"])
        # 有 5 小时和周、没有月：恰好两行，5 小时在前、周在后，不出现「不适用」。
        self.assertEqual(summary["fiveHoursAndWeek"]["labels"], ["5 小时", "周"])
        self.assertFalse(summary["fiveHoursAndWeek"]["absentRows"])
        self.assertFalse(summary["fiveHoursAndWeek"]["naText"])
        # 完全没有额度窗口：只给一行说明，不渲染任何周期行。
        self.assertTrue(summary["noWindows"]["note"])
        self.assertEqual(summary["noWindows"]["labels"], [])

    def test_accounts_without_quota_windows_stay_visible(self) -> None:
        """额度窗口缺失的账号也保留卡片，计数包含全部账号。"""

        page = _DASHBOARD_HTML
        # 账号卡片不再按「有没有额度窗口」过滤；额度接口失败或 provider 没有额度
        # 概念的账号仍然要出现在总览的账号卡片区。
        self.assertNotIn("accountsWithQuota", page)
        self.assertNotIn("不在本区显示", page)
        self.assertIn("const names = [...new Set([", page)
        self.assertIn("暂无额度窗口数据，这里只统计用量", page)
        self.assertIn("暂无账号", page)
        # 计数用全部 names，不随额度读取结果变化。
        self.assertIn(
            "document.getElementById('quota-source').textContent = "
            "names.length ? `${names.length} 个账号` : '暂无账号';",
            page,
        )
        self.assertIn(
            "const accountCount = document.getElementById('account-section-count');",
            page,
        )

    def test_account_avatar_shows_the_subscription(self) -> None:
        """头像显示订阅缩写（CP / CPL / GS / CCG），不再是账号 ID 的前两位。"""

        page = _DASHBOARD_HTML
        self.assertIn("const subscriptionInitials = (value) => {", page)
        self.assertIn(
            'title="${escapeHtml(subscription)}">${escapeHtml(subscriptionInitials(subscription))}',
            page,
        )
        # 旧的「账号 ID 前两位」实现不该留下残骸。
        self.assertNotIn("accountInitials", page)

    def test_long_model_lists_collapse(self) -> None:
        """「调用模型」列表过长时默认折叠，只列用量最大的前几个。"""

        page = _DASHBOARD_HTML
        self.assertIn("const USAGE_MODEL_PREVIEW = 3;", page)
        self.assertIn("const expandedUsageModelLists = new Set();", page)
        self.assertIn("const modelsToggle = modelItems.length > USAGE_MODEL_PREVIEW", page)
        self.assertIn("data-usage-models=", page)
        self.assertIn("另有 ${hiddenModels} 个模型", page)
        self.assertIn("收起模型", page)
        self.assertIn(
            "container.querySelectorAll('[data-usage-models]').forEach((button) => {",
            page,
        )
        # 折叠只影响账号维度的模型列：模型/项目维度仍然列前 3 个账号。
        self.assertIn("group.accountList.slice(0, 3)", page)
        self.assertIn(".usage-models-toggle { justify-self: start;", page)

    def test_cost_rankings_share_one_row(self) -> None:
        """成本排行按有效榜单数并排，窄屏堆叠。"""

        page = _DASHBOARD_HTML
        self.assertIn(
            "const rankingBlocks = [agentRanking, accountRanking, projectRanking].filter(Boolean);",
            page,
        )
        self.assertIn(
            """`<div class="usage-rankings${rankingLayout[rankingBlocks.length] || ''}">${rankingBlocks.join('')}</div>`""",
            page,
        )
        self.assertIn(
            ".usage-rankings { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; margin-bottom: 14px; }",
            page,
        )
        self.assertIn(".usage-rankings.single { grid-template-columns: minmax(0, 1fr); }", page)
        self.assertIn(".usage-rankings.triple { grid-template-columns: repeat(3, minmax(0, 1fr)); }", page)
        self.assertIn(".usage-rankings .usage-top-projects { margin: 0; min-width: 0; }", page)
        self.assertIsNotNone(
            re.search(
                r"@media \(max-width: 900px\) \{\n      \.usage-rankings, \.usage-rankings\.triple \{ grid-template-columns: minmax\(0, 1fr\); \}",
                page,
            )
        )

    def test_account_ranking_uses_subscription_and_id(self) -> None:
        """账号成本排行标签是「产品 · 套餐/账号 ID」，与账号卡片同源。"""

        page = _DASHBOARD_HTML
        self.assertIn("const accountProductLabel = (account) => {", page)
        self.assertIn("const usageAccountSubscriptions = () => {", page)
        self.assertIn(
            "const usageAccountRankingLabel = (group, subscriptions) => {",
            page,
        )
        self.assertIn("const projectLabel = (group) => {", page)
        # 排行渲染改成接收「标签 HTML」函数，两个排行各自决定格式。
        self.assertIn("const renderUsageRanking = (title, hint, groups, labelOf) => {", page)
        self.assertIn(
            "const accountLabel = (group) => usageAccountRankingLabel(group, accountSubscriptions);",
            page,
        )
        self.assertIn("      accountLabel,\n", page)
        self.assertIn("projectLabel,", page)
        # 明细表第一列也用同一份标签，表头跟着改成「订阅 / 账号 ID」。
        self.assertIn(
            'labelCell = `<td><div>${accountLabel(group)}</div><div class="muted">Profile：',
            page,
        )
        self.assertIn("account: '<tr><th>订阅 / 账号 ID</th><th>调用模型</th>", page)
        self.assertNotIn("账号 / Profile", page)
        # 卡片里的产品映射抽成公用函数，避免两处叫法不一致。
        self.assertNotIn("const productLabel = (id, label) =>", page)
        self.assertIn('`<span class="muted">/${escapeHtml(accountId)}</span>`', page)

    def test_top_conversations_show_subscription_and_session(self) -> None:
        """最贵对话标签：订阅（产品 · 套餐）· 账号 · 会话 · 项目路径。"""

        page = _DASHBOARD_HTML
        self.assertIn("const conversationTitle = (item) => {", page)
        self.assertIn(
            "const conversationDetail = (item, fullSessionId = false) => {",
            page,
        )
        # 行内显示前 12 位会话 ID，完整 ID 放整行 tooltip。
        self.assertIn(
            "sessionId ? `会话 ${fullSessionId ? sessionId : sessionId.slice(0, 12)}` : '',",
            page,
        )
        self.assertIn(
            "`${conversationTitle(item)} · ${conversationDetail(item, true)}`",
            page,
        )
        # 订阅与账号卡片同源（/api/state + planLabel 归一化）。
        self.assertIn("const topSubscriptions = usageAccountSubscriptions();", page)
        self.assertIn("const statRow = (label, valueText, width, hint, title) =>", page)
        self.assertIn(
            """<span class="top-project-label"${title ? ` title="${escapeHtml(title)}"` : ''}""",
            page,
        )

    def test_account_card_leads_with_the_subscription(self) -> None:
        """「账号与额度」卡片必须把订阅类型放最前，账号 ID 降到次要信息。"""

        page = _DASHBOARD_HTML
        self.assertIn('<div class="account-label">订阅</div>', page)
        self.assertIn('<h3 class="account-title">${escapeHtml(subscription)}</h3>', page)
        # 原始 ID 可能通过 title 属性挂在 span 上，这里只断言 span 的前缀。
        self.assertIn('Account ID：<span class="mono"', page)
        self.assertNotIn('<div class="account-label">Account ID</div>', page)
        # 订阅类型来自额度快照或账号元数据，并做展示名归一化。
        self.assertIn("const PLAN_NAMES = {", page)
        self.assertIn("const planLabel = (value) => {", page)
        self.assertIn("planLabel(account.plan_type)", page)
        for raw, label in (
            ("plus", "Plus"),
            ("prolite", "Pro Lite"),
            ("supergrok", "SuperGrok"),
            ("goat", "GOAT"),
        ):
            self.assertIn(f"{raw}: '{label}'", page)
        # 同产品多目录（~/.claude 与 ~/.claude-work）必须能从 profile 标签区分。
        self.assertIn("const accountProfileLabel = (profile) => {", page)
        self.assertIn(
            "return directory && directory !== name ? `${name} (${directory})` : name;",
            page,
        )
        self.assertIn("(account.profiles || []).map(accountProfileLabel)", page)

    def test_both_pages_use_the_shared_logo(self) -> None:
        for html in (_DASHBOARD_HTML, _SETTINGS_HTML):
            self.assertEqual(html.count('class="brand-mark"'), 1)
            self.assertIn('class="brand-mark" aria-hidden="true">' + _brand_mark_svg(), html)
            # 旧的「文档 / 清单」图形已经彻底退场。
            self.assertNotIn("M7 4.5h10v15H7z", html)
            self.assertNotIn("__BRAND_MARK__", html)
        # 一页里品牌图形只出现一次，避免同 id 渐变重复定义。
        self.assertEqual(_DASHBOARD_HTML.count('id="brand-badge"'), 1)
        self.assertEqual(_SETTINGS_HTML.count('id="brand-badge"'), 1)

    def test_icon_routes_accept_version_parameters(self) -> None:
        self.assertIsNotNone(favicon_response("/favicon.svg?v=abc123"))
        self.assertIsNotNone(favicon_response("/favicon.ico?v=abc123"))
        self.assertIsNone(favicon_response("/favicon.svg/extra"))

    def test_routes_serve_icons_with_the_right_mime(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = DashboardServer(
                registries={"codex": MultiSessionRegistry(root / "state")},
                config=DashboardConfig(port=0),
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(
                    f"{base_url}/favicon.svg?v={_favicon_token()}",
                    timeout=5,
                ) as response:
                    svg_type = response.headers["Content-Type"]
                    svg_cache = response.headers["Cache-Control"]
                    svg_body = response.read()
                with urlopen(f"{base_url}/favicon.ico", timeout=5) as response:
                    ico_type = response.headers["Content-Type"]
                    ico_cache = response.headers["Cache-Control"]
                    ico_body = response.read()
                with urlopen(f"{base_url}/", timeout=5) as response:
                    page_cache = response.headers["Cache-Control"]
            finally:
                server.close()

        self.assertEqual(svg_type, "image/svg+xml")
        self.assertEqual(ico_type, "image/x-icon")
        self.assertEqual(svg_body.decode("utf-8"), _favicon_svg())
        self.assertEqual(ico_body, _favicon_ico())
        # 图标按内容寻址，可以长期缓存；页面与监控状态仍然必须 no-store。
        self.assertEqual(svg_cache, ico_cache)
        self.assertIn("max-age=", svg_cache)
        self.assertNotIn("no-store", svg_cache)
        self.assertEqual(page_cache, "no-store")


class UsageSearchDashboardTests(unittest.TestCase):
    """验证用量检索接口和页面入口。"""

    def _aggregator(self, root: Path) -> UsageAggregator:
        """写入一个会话的合成用量索引。"""

        home = root / ".codex"
        session = (
            home
            / "sessions"
            / "2026"
            / "08"
            / "27"
            / "rollout-2026-08-27T01-00-00-33333333-3333-4333-8333-333333333333.jsonl"
        )
        session.parent.mkdir(parents=True, exist_ok=True)
        session.write_text(
            "\n".join(
                json.dumps(event)
                for event in (
                    {
                        "timestamp": "2026-08-27T01:00:00Z",
                        "type": "session_meta",
                        "payload": {"cwd": "/home/dev/gamma"},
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
                )
            )
            + "\n",
            encoding="utf-8",
        )
        aggregator = UsageAggregator(
            discovery_interval=0.01,
            refresh_interval=0.01,
            cache_path=root / "state" / "usage-index.sqlite3",
        )
        aggregator.snapshot(
            {"codex": MultiSessionRegistry(root / "monitor-state")},
            account_metadata={
                "codex": {
                    "account_id": "account-personal",
                    "profile_name": "codex",
                    "codex_home": str(home),
                }
            },
            now=time.time(),
        )
        return aggregator

    def _server(self, root: Path, aggregator: UsageAggregator) -> DashboardServer:
        server = DashboardServer(
            registry=MultiSessionRegistry(root / "monitor-state"),
            config=DashboardConfig(port=0),
            homes={
                "grok": (),
                "kimi": (),
                "dsh": (),
                "commandcode": (),
                "claude": (),
                "opencode": (),
                "cursor": (),
                "gemini": (),
                "qwen": (),
                "aider": (),
            },
            usage_aggregator=aggregator,
        )
        server.start()
        return server

    def test_api_returns_usage_search_results(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._aggregator(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(
                    f"{base_url}/api/usage/search?days=0",
                    timeout=5,
                ) as response:
                    payload = json.load(response)
                with urlopen(
                    f"{base_url}/api/usage/search?days=0&group=model&sort=tokens",
                    timeout=5,
                ) as response:
                    by_model = json.load(response)
                with urlopen(
                    f"{base_url}/api/usage/search?days=0&model=nonexistent",
                    timeout=5,
                ) as response:
                    empty = json.load(response)
                with urlopen(
                    f"{base_url}/api/usage/search?days=0&group=account",
                    timeout=5,
                ) as response:
                    by_account = json.load(response)
                with urlopen(
                    f"{base_url}/api/usage/search?days=0&account=account-personal",
                    timeout=5,
                ) as response:
                    filtered = json.load(response)
                with urlopen(
                    f"{base_url}/api/usage/search?days=0&account=nobody",
                    timeout=5,
                ) as response:
                    nobody = json.load(response)
            finally:
                server.close()

        self.assertTrue(payload["search"]["available"])
        self.assertEqual(payload["search"]["totals"]["records"], 1)
        self.assertEqual(payload["search"]["totals"]["total_tokens"], 4_000)
        self.assertEqual(
            payload["search"]["rows"][0]["project"],
            "/home/dev/gamma",
        )
        self.assertEqual(payload["facets"]["models"], ["gpt-5.6-luna"])
        self.assertEqual(payload["facets"]["accounts"], ["account-personal"])
        self.assertEqual(by_model["search"]["group"], "model")
        self.assertEqual(by_model["search"]["rows"][0]["models"], ["gpt-5.6-luna"])
        self.assertEqual(empty["search"]["matched_rows"], 0)
        # 按账号汇总：一行一个账号，并带上产品与账号 ID。
        self.assertEqual(by_account["search"]["group"], "account")
        self.assertEqual(by_account["search"]["matched_rows"], 1)
        account_row = by_account["search"]["rows"][0]
        self.assertEqual(account_row["account"], "account-personal")
        self.assertEqual(account_row["account_id"], "account-personal")
        self.assertEqual(account_row["products"], ["Codex CLI"])
        self.assertEqual(account_row["total_tokens"], 4_000)
        self.assertEqual(filtered["search"]["totals"]["total_tokens"], 4_000)
        self.assertEqual(nobody["search"]["matched_rows"], 0)

    def test_api_without_index_reports_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, UsageAggregator())
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(
                    f"{base_url}/api/usage/search",
                    timeout=5,
                ) as response:
                    payload = json.load(response)
                with self.assertRaises(HTTPError) as invalid:
                    urlopen(
                        f"{base_url}/api/usage/search?group=project",
                        timeout=5,
                    )
            finally:
                server.close()

        self.assertFalse(payload["search"]["available"])
        self.assertFalse(payload["facets"]["available"])
        self.assertEqual(invalid.exception.code, 400)

    def test_page_contains_usage_search_section(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._aggregator(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/", timeout=5) as response:
                    html = response.read().decode("utf-8")
            finally:
                server.close()

        self.assertIn("用量检索", html)
        self.assertIn('id="usage-search"', html)
        self.assertIn('href="/search"', html)
        self.assertIn('data-nav-target="usage-search"', html)
        self.assertIn('id="usage-search-content"', html)
        self.assertIn('data-usage-search-group="date"', html)
        self.assertIn('data-usage-search-group="account"', html)
        self.assertIn('id="usage-search-model"', html)
        self.assertIn('id="usage-search-account"', html)
        self.assertIn("/api/usage/search", html)
        self.assertLess(html.find('id="usage"'), html.find('id="usage-search"'))
        self.assertLess(html.find('id="insights"'), html.find('id="usage-search"'))
        self.assertIn('id="usage-search-body"', html)

    def test_quota_compare_page_renders_charts(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._aggregator(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/quota-compare", timeout=5) as response:
                    html = response.read().decode("utf-8")
            finally:
                server.close()

        for marker in (
            'id="quota-compare-current"',
            'id="quota-compare-charts"',
            'id="quota-compare-history"',
            'id="quota-compare-detail"',
            "quotaPaceChart",
            "quotaValueChart",
            "quotaHistoryChart",
            "quotaLineChart",
            "key: 'tokens'",
            "key: 'cost_usd'",
            "quotaDetailTable",
            "<details",
            "<svg",
            "/api/quota-compare",
            'data-quota-period="5h"',
            'data-quota-period="week"',
        ):
            with self.subTest(marker=marker):
                self.assertIn(marker, html)
        self.assertNotIn("cdn.", html)
        # 中文注释：横轴起点由后端下发的 history_since 决定，宽度按容器
        # clientWidth 计算，不能再退回写死的 480 像素画布。
        self.assertIn("history_since", html)
        self.assertIn("clientWidth", html)
        self.assertNotIn("const width = 480", html)
        for library in ("chart.js", "d3.js", "echarts", "plotly", "highcharts"):
            with self.subTest(library=library):
                self.assertNotIn(library, html.lower())

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证额度历史曲线")
    def test_quota_history_draws_usage_token_and_cost_charts(self) -> None:
        """执行真实绘图函数：空值断线不补零，进行中的周期画空心点。"""

        formatters = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const formatNumber =") : _DASHBOARD_HTML.index(
                "  const formatTokens ="
            )
        ] + _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const formatTokens =") : _DASHBOARD_HTML.index(
                "\n  };\n", _DASHBOARD_HTML.index("  const formatTokens =")
            )
            + len("\n  };\n")
        ]
        usd = re.search(r"  const formatUsdCompact = .*\n", _DASHBOARD_HTML).group(0)
        charts = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaPercent =") : _DASHBOARD_HTML.index(
                "  const quotaPaceLevel ="
            )
        ] + _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaPeakScale =") : _DASHBOARD_HTML.index(
                "  const quotaDetailTable ="
            )
        ]
        week = 7 * 86400
        cycles = [
            {
                "product": "codex",
                "account_key": "a",
                "cycle_start": index * week,
                "max_used_percent": 10 * (index + 1),
                "tokens": tokens,
                "cost_usd": None,
                "incomplete": False,
                "settled": "pending" if index == 4 else "done",
                "live_usage": index == 4,
            }
            for index, tokens in enumerate([1000, 2000, None, 3000, 4000])
        ]
        script = (
            "const escapeHtml = (value) => String(value ?? '');\n"
            "const formatTime = (value) => String(value);\n"
            "const timeZoneOptions = () => ({ timeZone: 'UTC' });\n"
            "const window = {};\n"
            "const document = { getElementById: () => null };\n"
            + formatters
            + usd
            + charts
            + f"const cycles = {json.dumps(cycles)};\n"
            + "process.stdout.write(quotaHistoryChart(cycles, new Map(), 'week', null));"
        )
        result = subprocess.run(
            [shutil.which("node"), "--input-type=module"],
            input=script,
            text=True,
            capture_output=True,
            check=True,
            timeout=10,
        )
        percent, tokens, cost = result.stdout.split('<div class="quota-chart">')[1:]
        self.assertEqual(percent.count("<circle"), 5)
        self.assertEqual(percent.count("<polyline"), 1)
        # 中文注释：第三个周期没有 token，只剩 4 个点、前后两段线。
        self.assertEqual(tokens.count("<circle"), 4)
        self.assertEqual(tokens.count("<polyline"), 2)
        self.assertEqual(tokens.count('class="quota-dot hollow"'), 1)
        self.assertIn("进行中", tokens)
        self.assertIn("4,000 tokens", tokens)
        self.assertIn("暂无已结算的美元数据", cost)
        self.assertNotIn("<svg", cost)

    def test_quota_history_gives_every_account_a_distinct_stable_color(self) -> None:
        """每个账号一个颜色：超过调色板长度也不重复，且与数据顺序无关。"""

        charts = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaPercent =") : _DASHBOARD_HTML.index(
                "  const quotaPaceLevel ="
            )
        ] + _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaPeakScale =") : _DASHBOARD_HTML.index(
                "  const quotaDetailTable ="
            )
        ]
        week = 7 * 86400
        cycles = [
            {
                "product": "codex",
                "account_key": f"acc{index:02d}",
                "cycle_start": index * week,
                "max_used_percent": 10 + index,
                "tokens": 1000 * (index + 1),
                "cost_usd": 1.5 * (index + 1),
                "incomplete": False,
                "settled": "done",
                "live_usage": False,
            }
            for index in range(14)
        ]
        rows = [
            {"product": "codex", "account_key": f"acc{index:02d}"}
            for index in range(14)
        ]
        script = (
            "const escapeHtml = (value) => String(value ?? '');\n"
            "const formatTime = (value) => String(value);\n"
            "const timeZoneOptions = () => ({ timeZone: 'UTC' });\n"
            "const formatNumber = (value) => String(value);\n"
            "const formatTokens = (value) => `${value} tokens`;\n"
            "const formatUsdCompact = (value) => `$${Number(value).toFixed(2)}`;\n"
            "const window = {};\n"
            "const document = { getElementById: () => null };\n"
            + charts
            + f"const cycles = {json.dumps(cycles)};\n"
            + f"const rows = {json.dumps(rows)};\n"
            + "const colors = quotaColorMap(rows, cycles);\n"
            + "const keys = [...colors.keys()].sort();\n"
            + "const values = keys.map((key) => colors.get(key));\n"
            + "const shuffled = [...rows].reverse();\n"
            + "const reversed = quotaColorMap(shuffled, [...cycles].reverse());\n"
            + "const stable = keys.every((key) => reversed.get(key) === colors.get(key));\n"
            + "const html = quotaHistoryChart(cycles, colors, 'week', null);\n"
            + "process.stdout.write(JSON.stringify({"
            + "count: values.length, unique: new Set(values).size, stable,"
            + "colors: values, ids: keys, html }));"
        )
        result = subprocess.run(
            [shutil.which("node"), "--input-type=module"],
            input=script,
            text=True,
            capture_output=True,
            check=True,
            timeout=20,
        )
        payload = json.loads(result.stdout)
        self.assertEqual(payload["count"], 14)
        self.assertEqual(payload["unique"], 14, payload["colors"])
        self.assertTrue(payload["stable"])
        # 中文注释：图里的线、圆点和图例都要用同一套账号颜色。
        html = payload["html"]
        used = payload["colors"]
        strokes = set(re.findall(r"stroke:([^;\"]+)", html))
        for color in used:
            self.assertIn(color, strokes)
        for swatch in re.findall(r'class="quota-swatch" style="background:([^"]+)"', html):
            self.assertIn(swatch, used)

    def test_quota_palette_uses_dedicated_series_variables(self) -> None:
        """调色板不能借用主题强调色，系列色在两个主题块里都要定义。"""

        self.assertNotIn("--violet", _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const QUOTA_PALETTE =") : _DASHBOARD_HTML.index(
                "  const quotaHasValue ="
            )
        ])
        for index in range(1, 13):
            name = f"--series-{index}:"
            self.assertEqual(
                len(re.findall(rf"(?m)^\s*{re.escape(name)}", _BASE_CSS)),
                2,
                f"{name} 需要在暗色和亮色两个主题块里各定义一次",
            )

    def test_usage_section_supports_account_dimension(self) -> None:
        """用量与成本估算区必须能按账号统计：维度切换、账号筛选和账号排行。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, self._aggregator(root))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/", timeout=5) as response:
                    html = response.read().decode("utf-8")
            finally:
                server.close()

        self.assertIn('id="usage"', html)
        self.assertIn("usageDimensions", html)
        self.assertIn("data-usage-dimension", html)
        self.assertIn("'按账号'", html)
        self.assertIn("'按模型'", html)
        self.assertIn("'按项目'", html)
        self.assertIn("usageGroups", html)
        self.assertIn("usageAccountMatches", html)
        self.assertIn('id="usage-account-filter"', html)
        self.assertIn("账号成本排行", html)
        self.assertIn("匹配账号", html)

    def test_usage_section_supports_agent_dimension(self) -> None:
        """用量页提供 Agent 维度、筛选和排行。"""

        self.assertIn("['agent', '按 Agent']", _DASHBOARD_HTML)
        self.assertIn('id="usage-agent-filter"', _DASHBOARD_HTML)
        self.assertIn("Agent 成本排行", _DASHBOARD_HTML)
        self.assertIn("selectedUsageAgent", _DASHBOARD_HTML)


class HousekeepingDashboardTests(unittest.TestCase):
    """验证磁盘/会话管理接口和长会话提醒。"""

    _SESSION = "66666666-6666-4666-8666-666666666666"

    def _environment(
        self,
        root: Path,
    ) -> tuple[HousekeepingMonitor, UsageAggregator, MultiSessionRegistry]:
        """构造一个带旧会话、长会话和目录占用的临时环境。"""

        home = root / ".codex"
        old_session = (
            home
            / "sessions"
            / "2026"
            / "06"
            / "01"
            / "rollout-2026-06-01T01-00-00-77777777-7777-4777-8777-777777777777.jsonl"
        )
        long_session = (
            home
            / "sessions"
            / "2026"
            / "08"
            / "27"
            / f"rollout-2026-08-27T01-00-00-{self._SESSION}.jsonl"
        )
        long_session.parent.mkdir(parents=True, exist_ok=True)
        long_session.write_text(
            "\n".join(
                json.dumps(event)
                for event in (
                    {
                        "timestamp": "2026-08-27T01:00:00Z",
                        "type": "session_meta",
                        "payload": {"cwd": "/home/dev/iota"},
                    },
                    {
                        "timestamp": "2026-08-27T02:00:00Z",
                        "type": "event_msg",
                        "payload": {
                            "thread_settings": {"model": "gpt-5.6-luna"},
                            "info": {
                                "total_token_usage": {
                                    "input_tokens": 500_000,
                                    "total_tokens": 500_000,
                                }
                            },
                        },
                    },
                )
            )
            + "\n",
            encoding="utf-8",
        )
        old_session.parent.mkdir(parents=True, exist_ok=True)
        # 中文注释：session_meta 带上工作目录，供按项目筛选的测试使用；
        # 长会话（/home/dev/iota）在另一个项目里。
        old_session.write_text(
            json.dumps(
                {
                    "timestamp": "2026-06-01T01:00:00Z",
                    "type": "session_meta",
                    "payload": {"cwd": "/home/dev/alpha"},
                }
            )
            + "\n"
            + "x" * 4096,
            encoding="utf-8",
        )
        stale = time.time() - 100 * 86_400
        os.utime(old_session, (stale, stale))
        aggregator = UsageAggregator(
            discovery_interval=0.01,
            refresh_interval=0.01,
            cache_path=root / "state" / "usage-index.sqlite3",
        )
        aggregator.snapshot(
            {"codex": MultiSessionRegistry(root / "monitor-state")},
            account_metadata={
                "codex": {
                    "account_id": "account-personal",
                    "profile_name": "codex",
                    "codex_home": str(home),
                }
            },
            now=time.time(),
        )
        monitor = HousekeepingMonitor(
            targets=(
                AuditTarget(
                    label="Codex (codex)",
                    product="codex",
                    path=home,
                    sessions_root=home / "sessions",
                ),
            ),
            thresholds=DiskThresholds.from_gb(
                single_warn_gb=0.000001,
                total_warn_gb=0.000001,
            ),
            archive_dir=root / "state" / "archives",
            # 中文注释：daemon 会把仍在运行的会话路径交进来，归档时必须跳过。
            active_paths=lambda: {str(long_session)},
        )
        registry = MultiSessionRegistry(root / "monitor-state")
        registry.upsert_session(
            TrackedSession(
                thread_id="thread-long",
                session_id=self._SESSION,
                jsonl_path=str(long_session),
                cwd="/home/dev/iota",
                source="cli",
                status=SessionStatus.RUNNING,
                confidence=DetectionConfidence.OPEN_FILE,
                first_seen_at=100,
                last_seen_at=200,
                pids=(4321,),
            )
        )
        return monitor, aggregator, registry

    def _add_dsh_sessions(
        self,
        root: Path,
        monitor: HousekeepingMonitor,
    ) -> tuple[Path, Path]:
        """加入与 Codex 同名的项目及一个 DSH 独有项目。"""

        home = root / ".dsh"
        sessions: list[Path] = []
        for name, project in (
            ("dsh-shared", "/home/dev/alpha"),
            ("dsh-other", "/home/dev/dsh-only"),
        ):
            path = home / "sessions" / "--aHR0cHM--" / name / "messages.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"d" * 2048)
            cache = (
                home
                / "storages"
                / "session_projcache"
                / "sessions"
                / f"{name}.json"
            )
            cache.parent.mkdir(parents=True, exist_ok=True)
            cache.write_text(
                json.dumps(
                    {
                        "record": {
                            "identity": {"cwd": project},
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
            stamp = time.time() - 100 * 86_400
            os.utime(path, (stamp, stamp))
            sessions.append(path)
        monitor.update_targets(
            (
                *monitor.targets,
                AuditTarget(
                    label="DeepSeek Harness (dsh)",
                    product="dsh",
                    path=home,
                    sessions_root=home / "sessions",
                ),
            )
        )
        return sessions[0], sessions[1]

    def _server(
        self,
        root: Path,
        monitor: HousekeepingMonitor,
        aggregator: UsageAggregator,
        registry: MultiSessionRegistry,
    ) -> DashboardServer:
        server = DashboardServer(
            registry=registry,
            config=DashboardConfig(port=0),
            homes={
                "grok": (),
                "kimi": (),
                "dsh": (),
                "commandcode": (),
                "claude": (),
                "opencode": (),
                "cursor": (),
                "gemini": (),
                "qwen": (),
                "aider": (),
            },
            usage_aggregator=aggregator,
            housekeeping=monitor,
        )
        server.start()
        return server

    @staticmethod
    def _post(url: str, payload: object):
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return urlopen(request, timeout=5)

    def test_state_reports_long_session_and_disk_pressure(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    state = json.load(response)
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30",
                    timeout=5,
                ) as response:
                    housekeeping = json.load(response)
            finally:
                server.close()

        advice = state["session_advice"]
        self.assertEqual(advice["count"], 1)
        self.assertEqual(advice["sessions"][0]["session_id"], self._SESSION)
        self.assertEqual(
            advice["sessions"][0]["title"],
            "会话 /home/dev/iota 建议切换新会话",
        )
        self.assertEqual(advice["sessions"][0]["context_tokens"], 500_000)
        self.assertEqual(
            state["sessions"][0]["usage"]["turns"],
            1,
        )
        self.assertTrue(state["housekeeping"]["available"])
        self.assertTrue(state["housekeeping"]["reminders"])
        self.assertEqual(state["housekeeping"]["directories"][0]["product"], "codex")
        self.assertEqual(
            state["housekeeping"]["directories"][0]["product_label"],
            "Codex CLI",
        )
        self.assertEqual(housekeeping["preview"]["count"], 1)
        self.assertEqual(housekeeping["archives"], [])

    def test_archive_and_restore_through_the_api(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with self.assertRaises(HTTPError) as unconfirmed:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {"action": "archive", "days": 30},
                    )
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {"action": "archive", "days": 30, "confirm": True},
                ) as response:
                    archived = json.load(response)
                archive_name = Path(archived["result"]["archive"]).name
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {"action": "restore", "archive": archive_name},
                ) as response:
                    restored = json.load(response)
                with self.assertRaises(HTTPError) as escaping:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {"action": "restore", "archive": "../etc/passwd"},
                    )
                with self.assertRaises(HTTPError) as unknown:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {"action": "rm-rf", "confirm": True},
                    )
            finally:
                server.close()

        self.assertEqual(unconfirmed.exception.code, 400)
        self.assertEqual(archived["result"]["count"], 1)
        self.assertEqual(archived["result"]["deleted"], 1)
        self.assertGreater(archived["result"]["archive_bytes"], 0)
        self.assertEqual(
            archived["result"]["saved_bytes"],
            max(0, archived["result"]["bytes"] - archived["result"]["archive_bytes"]),
        )
        self.assertEqual(restored["result"]["restored"], 1)
        self.assertEqual(restored["result"]["total"], 1)
        self.assertEqual(restored["result"]["skipped"], [])
        self.assertEqual(restored["result"]["failed"], [])
        self.assertEqual(escaping.exception.code, 400)
        self.assertEqual(unknown.exception.code, 400)

    def test_async_archive_returns_task_and_progress(self) -> None:
        """归档接口支持后台任务，返回可轮询的任务 id 和进度。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {
                        "action": "archive",
                        "days": 30,
                        "confirm": True,
                        "async": True,
                    },
                ) as response:
                    started = json.load(response)
                task_id = started["task"]["id"]
                deadline = time.time() + 30
                status = None
                while time.time() < deadline:
                    with urlopen(
                        f"{base_url}/api/housekeeping?task={task_id}",
                        timeout=5,
                    ) as response:
                        status = json.load(response)
                    if status["task"]["state"] != "running":
                        break
                    time.sleep(0.05)
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30",
                    timeout=5,
                ) as response:
                    refreshed = json.load(response)
            finally:
                server.close()

        # 中文注释：只归档一个小文件时任务可能在响应返回前就跑完了，
        # 所以这里只要求「已被接受」，真正的完成状态由后面的轮询断言。
        self.assertIn(started["task"]["state"], {"running", "done"})
        self.assertIsNotNone(status)
        self.assertEqual(status["task"]["state"], "done")
        self.assertEqual(status["task"]["result"]["count"], 1)
        self.assertGreater(status["task"]["result"]["archive_bytes"], 0)
        self.assertIn("saved_bytes", status["task"]["result"])
        self.assertTrue(status["tasks"])
        self.assertEqual(refreshed["preview"]["count"], 0)
        self.assertEqual(len(refreshed["archives"]), 1)

    def test_active_sessions_expose_archive_capability(self) -> None:
        """活动会话表要给出能否单独归档，并附上原因。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            running_jsonl = None
            for session in registry.list_sessions():
                if session.pids:
                    running_jsonl = session.jsonl_path
            # 追加一个已结束、可归档的会话
            finished = (
                root
                / ".codex"
                / "sessions"
                / "2026"
                / "09"
                / "10"
                / "rollout-2026-09-10T01-00-00-99999999-8888-4777-8666-555544443333.jsonl"
            )
            finished.parent.mkdir(parents=True, exist_ok=True)
            finished.write_bytes(b"x" * 4096)
            stamp = time.time() - 12 * 86_400
            os.utime(finished, (stamp, stamp))
            registry.upsert_session(
                TrackedSession(
                    thread_id="thread-finished",
                    session_id="99999999-8888-4777-8666-555544443333",
                    jsonl_path=str(finished),
                    cwd="/home/dev/iota",
                    source="cli",
                    status=SessionStatus.COMPLETED,
                    confidence=DetectionConfidence.OPEN_FILE,
                    first_seen_at=100,
                    last_seen_at=time.time() - 60,
                )
            )
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    state = json.load(response)
            finally:
                server.close()

        by_id = {item["session_id"]: item for item in state["sessions"]}
        self.assertIn("99999999-8888-4777-8666-555544443333", by_id)
        finished_entry = by_id["99999999-8888-4777-8666-555544443333"]
        self.assertTrue(finished_entry["archive"]["eligible"])
        self.assertFalse(finished_entry["active"])
        self.assertEqual(state["counts"]["recent"], 1)
        running = next(item for item in state["sessions"] if item["pids"])
        self.assertFalse(running["archive"]["eligible"])
        self.assertEqual(running["archive"]["reason"], "会话仍在运行")
        self.assertEqual(running["jsonl_path"], running_jsonl)

    def test_archive_single_session_through_the_api(self) -> None:
        """POST 指定 session 时只归档该会话，并拒绝不可归档的路径。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            finished = (
                root
                / ".codex"
                / "sessions"
                / "2026"
                / "09"
                / "10"
                / "rollout-2026-09-10T01-00-00-77777777-8888-4777-8666-555544443333.jsonl"
            )
            finished.parent.mkdir(parents=True, exist_ok=True)
            finished.write_bytes(b"y" * 2048)
            stamp = time.time() - 20 * 86_400
            os.utime(finished, (stamp, stamp))
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {
                        "action": "archive",
                        "session": str(finished),
                        "confirm": True,
                        "async": True,
                    },
                ) as response:
                    started = json.load(response)
                task_id = started["task"]["id"]
                deadline = time.time() + 30
                status = None
                while time.time() < deadline:
                    with urlopen(
                        f"{base_url}/api/housekeeping?task={task_id}",
                        timeout=5,
                    ) as response:
                        status = json.load(response)
                    if status["task"]["state"] != "running":
                        break
                    time.sleep(0.05)
                with self.assertRaises(HTTPError) as outside:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {
                            "action": "archive",
                            "session": str(root / "nope.jsonl"),
                            "confirm": True,
                        },
                    )
            finally:
                server.close()
            archived_exists = finished.exists()

        self.assertEqual(status["task"]["state"], "done")
        self.assertEqual(status["task"]["result"]["count"], 1)
        self.assertFalse(archived_exists)
        self.assertEqual(outside.exception.code, 400)

    def test_preview_filters_by_project(self) -> None:
        """GET 带 project 时预览只含该项目文件，并返回项目聚合。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30&project=/home/dev/alpha",
                    timeout=5,
                ) as response:
                    filtered = json.load(response)
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30",
                    timeout=5,
                ) as response:
                    unfiltered = json.load(response)
            finally:
                server.close()

        # 中文注释：可归档的只有 /home/dev/alpha 的旧会话；长会话在活动列表里被跳过。
        self.assertEqual(filtered["preview"]["count"], 1)
        self.assertEqual(
            filtered["preview"]["criteria"]["projects"],
            ["/home/dev/alpha"],
        )
        self.assertEqual(
            filtered["preview"]["files"][0]["project"],
            "/home/dev/alpha",
        )
        self.assertEqual(unfiltered["preview"]["criteria"]["projects"], [])
        projects = {item["project"]: item for item in filtered["projects"]}
        self.assertIn("/home/dev/alpha", projects)
        self.assertIn("/home/dev/iota", projects)
        self.assertEqual(projects["/home/dev/alpha"]["files"], 1)
        self.assertEqual(projects["/home/dev/iota"]["files"], 1)
        # 中文注释：按当前条件（30 天前、非活动）只有 alpha 的旧会话会被处理；
        # iota 的长会话在活动列表里，符合当前条件数为 0。
        self.assertEqual(projects["/home/dev/alpha"]["selected_files"], 1)
        self.assertEqual(projects["/home/dev/iota"]["selected_files"], 0)

    def test_archive_by_project_only_archives_that_project(self) -> None:
        """POST 带 project + confirm + async 时只归档该项目的会话。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            # 中文注释：另一个项目里的旧会话，用来证明项目筛选不会误伤。
            other = (
                root
                / ".codex"
                / "sessions"
                / "2026"
                / "07"
                / "01"
                / "rollout-2026-07-01T01-00-00-88888888-8888-4888-8888-888888888888.jsonl"
            )
            other.parent.mkdir(parents=True, exist_ok=True)
            other.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-07-01T01:00:00Z",
                        "type": "session_meta",
                        "payload": {"cwd": "/home/dev/iota"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            stamp = time.time() - 60 * 86_400
            os.utime(other, (stamp, stamp))
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {
                        "action": "archive",
                        "days": 30,
                        "project": "/home/dev/alpha",
                        "confirm": True,
                        "async": True,
                    },
                ) as response:
                    started = json.load(response)
                task_id = started["task"]["id"]
                deadline = time.time() + 30
                status = None
                while time.time() < deadline:
                    with urlopen(
                        f"{base_url}/api/housekeeping?task={task_id}",
                        timeout=5,
                    ) as response:
                        status = json.load(response)
                    if status["task"]["state"] != "running":
                        break
                    time.sleep(0.05)
            finally:
                server.close()
            other_exists = other.exists()

        self.assertEqual(status["task"]["state"], "done")
        self.assertEqual(status["task"]["result"]["count"], 1)
        self.assertTrue(other_exists)

    def test_archive_all_project_sessions_ignores_retention_days(self) -> None:
        """POST all_sessions 时归档项目全部非活动会话，不看保留天数。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            home = root / ".codex"
            # 中文注释：一天前的会话不满足 30 天保留期，但整项目压缩应带上它；
            # 刚写入的会话即使在 any_age 模式下也必须跳过。
            fresh_done = (
                home
                / "sessions"
                / "2026"
                / "09"
                / "20"
                / "rollout-2026-09-20T01-00-00-99999999-9999-4999-8999-999999999999.jsonl"
            )
            fresh_done.parent.mkdir(parents=True, exist_ok=True)
            fresh_done.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-09-20T01:00:00Z",
                        "type": "session_meta",
                        "payload": {"cwd": "/home/dev/alpha"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )
            stamp = time.time() - 1 * 86_400
            os.utime(fresh_done, (stamp, stamp))
            writing = (
                home
                / "sessions"
                / "2026"
                / "09"
                / "21"
                / "rollout-2026-09-21T01-00-00-aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa.jsonl"
            )
            writing.parent.mkdir(parents=True, exist_ok=True)
            writing.write_text(
                json.dumps(
                    {
                        "timestamp": "2026-09-21T01:00:00Z",
                        "type": "session_meta",
                        "payload": {"cwd": "/home/dev/alpha"},
                    }
                )
                + "\n",
                encoding="utf-8",
            )  # mtime 是当前时刻，命中 10 分钟写入守卫
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {
                        "action": "archive",
                        "project": "/home/dev/alpha",
                        "all_sessions": True,
                        "confirm": True,
                        "async": True,
                    },
                ) as response:
                    started = json.load(response)
                task_id = started["task"]["id"]
                deadline = time.time() + 30
                status = None
                while time.time() < deadline:
                    with urlopen(
                        f"{base_url}/api/housekeeping?task={task_id}",
                        timeout=5,
                    ) as response:
                        status = json.load(response)
                    if status["task"]["state"] != "running":
                        break
                    time.sleep(0.05)
            finally:
                server.close()
            writing_exists = writing.exists()

        # 中文注释：整项目模式应归档 2 个（100 天前的旧会话 + 1 天前的）；
        # 刚写入的与活动的（iota 长会话）仍跳过。
        self.assertEqual(status["task"]["state"], "done")
        self.assertEqual(status["task"]["result"]["count"], 2)
        self.assertTrue(writing_exists)

    def test_get_project_sessions_lists_all_with_archive_state(self) -> None:
        """GET 带 project 时返回该项目全部会话及归档状态；不带时不返回。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30&project=/home/dev/alpha",
                    timeout=5,
                ) as response:
                    alpha = json.load(response)
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30&project=/home/dev/iota",
                    timeout=5,
                ) as response:
                    iota = json.load(response)
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30",
                    timeout=5,
                ) as response:
                    plain = json.load(response)
            finally:
                server.close()

        alpha_sessions = alpha["project_sessions"]
        self.assertEqual(len(alpha_sessions), 1)
        self.assertEqual(alpha_sessions[0]["project"], "/home/dev/alpha")
        self.assertTrue(alpha_sessions[0]["archive_state"]["eligible"])
        iota_sessions = iota["project_sessions"]
        self.assertEqual(len(iota_sessions), 1)
        self.assertFalse(iota_sessions[0]["archive_state"]["eligible"])
        self.assertEqual(iota_sessions[0]["archive_state"]["reason"], "会话仍在运行")
        self.assertIsNone(plain["project_sessions"])

    def test_product_filters_preview_projects_and_project_sessions(self) -> None:
        """GET 的预览、项目聚合和项目会话都只包含所选 Agent。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            self._add_dsh_sessions(root, monitor)
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30&product=dsh",
                    timeout=5,
                ) as response:
                    filtered = json.load(response)
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30&product=dsh"
                    "&project=/home/dev/alpha",
                    timeout=5,
                ) as response:
                    project = json.load(response)
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30&product=not-installed",
                    timeout=5,
                ) as response:
                    unknown = json.load(response)
            finally:
                server.close()

        self.assertEqual(filtered["preview"]["count"], 2)
        self.assertEqual(filtered["preview"]["criteria"]["products"], ["dsh"])
        self.assertTrue(
            all(item["product"] == "dsh" for item in filtered["preview"]["files"])
        )
        self.assertEqual(
            {item["project"] for item in filtered["projects"]},
            {"/home/dev/alpha", "/home/dev/dsh-only"},
        )
        self.assertEqual(project["preview"]["count"], 1)
        self.assertEqual(len(project["project_sessions"]), 1)
        self.assertEqual(project["project_sessions"][0]["product"], "dsh")
        self.assertEqual(
            project["project_sessions"][0]["project"],
            "/home/dev/alpha",
        )
        self.assertEqual(unknown["preview"]["count"], 0)
        self.assertEqual(unknown["projects"], [])

    def test_archive_same_project_only_archives_selected_product(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            dsh, dsh_other = self._add_dsh_sessions(root, monitor)
            codex = (
                root
                / ".codex"
                / "sessions"
                / "2026"
                / "06"
                / "01"
                / "rollout-2026-06-01T01-00-00-77777777-7777-4777-8777-777777777777.jsonl"
            )
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {
                        "action": "archive",
                        "days": 30,
                        "product": "dsh",
                        "project": "/home/dev/alpha",
                        "confirm": True,
                    },
                ) as response:
                    archived = json.load(response)
            finally:
                server.close()
            remaining = (codex.exists(), dsh.exists(), dsh_other.exists())

        self.assertEqual(archived["result"]["count"], 1)
        self.assertEqual(remaining, (True, False, True))
        self.assertEqual(archived["preview"]["criteria"]["products"], ["dsh"])

    def test_archive_all_project_sessions_respects_selected_product(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            dsh, dsh_other = self._add_dsh_sessions(root, monitor)
            codex = (
                root
                / ".codex"
                / "sessions"
                / "2026"
                / "06"
                / "01"
                / "rollout-2026-06-01T01-00-00-77777777-7777-4777-8777-777777777777.jsonl"
            )
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {
                        "action": "archive",
                        "product": "codex",
                        "project": "/home/dev/alpha",
                        "all_sessions": True,
                        "confirm": True,
                    },
                ) as response:
                    archived = json.load(response)
            finally:
                server.close()
            remaining = (codex.exists(), dsh.exists(), dsh_other.exists())

        self.assertEqual(archived["result"]["count"], 1)
        self.assertEqual(remaining, (False, True, True))
        self.assertEqual(archived["preview"]["criteria"]["products"], ["codex"])

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证 Agent 筛选联动")
    def test_housekeeping_agent_javascript_filters_and_requests_product(self) -> None:
        """切换 Agent 清空项目，合计只算所选产品，GET 携带 product。"""

        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        numbers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const formatNumber =") : _DASHBOARD_HTML.index(
                "  const formatTokens ="
            )
        ]
        sizes = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const formatDataSize =") : _DASHBOARD_HTML.index(
                "  const formatCredits ="
            )
        ]
        housekeeping = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  let housekeepingState = null;") : _DASHBOARD_HTML.index(
                "  // 包与版本残留："
            )
        ]
        refresh = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const changeHousekeepingAgent =") : _DASHBOARD_HTML.index(
                "  const housekeepingNote ="
            )
        ]
        script = (
            """
import assert from 'node:assert/strict';
const elements = {};
const makeElement = (id) => ({
  id, value: '', innerHTML: '', textContent: '', disabled: false,
  classList: {add() {}, remove() {}},
  querySelectorAll() { return []; }, addEventListener() {}, prepend() {}
});
for (const id of [
  'housekeeping-agent', 'housekeeping-project', 'housekeeping-days',
  'housekeeping-min-size', 'housekeeping-scan-button', 'housekeeping-stats',
  'housekeeping-content', 'housekeeping-count', 'housekeeping-dirs-summary',
  'housekeeping-dirs-body', 'housekeeping-quick', 'housekeeping-actions',
  'housekeeping-projects'
]) elements[id] = makeElement(id);
elements['housekeeping-days'].value = '30';
elements['housekeeping-min-size'].value = '0';
globalThis.document = {
  getElementById(id) { return elements[id] || null; },
  createElement() { return makeElement('created'); }
};
globalThis.window = {confirm() { return true; }};
let latestState = {housekeeping: {
  available: true, totals: {bytes: 999, files: 9, session_bytes: 900,
    session_files: 9, directories: 5},
  preview: {count: 99}, thresholds: {}, reminders: [],
  directories: [
    {product: 'codex', product_label: 'Codex CLI', label: 'Codex one',
      path: '/codex-one', bytes: 200, files: 2, session_bytes: 180, session_files: 2},
    {product: 'dsh', product_label: 'DeepSeek Harness', label: 'DSH one',
      path: '/dsh-one', bytes: 40, files: 1, session_bytes: 40, session_files: 1},
    {product: 'codex', product_label: 'Codex CLI', label: 'Codex two',
      path: '/codex-two', bytes: 100, files: 1, session_bytes: 80, session_files: 1},
    {product: 'dsh', product_label: 'DeepSeek Harness', label: 'DSH two',
      path: '/dsh-two', bytes: 60, files: 1, session_bytes: 60, session_files: 1}
  ]
}};
const requests = [];
globalThis.fetch = async (url) => {
  requests.push(url);
  return {ok: true, async json() { return {
    available: true, projects: [], project_sessions: null, archives: [],
    preview: {count: 2, bytes: 100, criteria: {older_than_days: 30}}
  }; }};
};
const refreshPackages = () => {};
const refreshFresh = () => {};
"""
            + helpers
            + numbers
            + sizes
            + housekeeping
            + refresh
            + """
let projectRenders = 0;
elements['project-usage-content'] = {
  querySelectorAll() { return []; },
  set innerHTML(value) { projectRenders += 1; }
};
projectUsageState = {available: true, scanned: true, state: {state: 'done'}, projects: []};
elements['housekeeping-agent'].value = 'dsh';
elements['housekeeping-project'].value = '/home/user/shared';
housekeepingTablePage = 4;
changeHousekeepingAgent();
await new Promise((resolve) => setImmediate(resolve));
assert.equal(housekeepingCriteria().product, 'dsh');
assert.equal(housekeepingCriteria().project, '');
assert.equal(housekeepingTablePage, 0);
assert.equal(projectRenders, 1);
assert.equal(requests.length, 1);
assert.match(requests[0], /[?&]product=dsh(?:&|$)/);
assert.ok(elements['housekeeping-stats'].innerHTML.includes('100 B'),
  elements['housekeeping-stats'].innerHTML);
assert.ok(!elements['housekeeping-stats'].innerHTML.includes('999 B'));
assert.ok(elements['housekeeping-content'].innerHTML.includes('2 个文件'));
const agentOptions = elements['housekeeping-agent'].innerHTML;
assert.equal((agentOptions.match(/value=\"codex\"/g) || []).length, 1);
assert.equal((agentOptions.match(/value=\"dsh\"/g) || []).length, 1);
assert.ok(agentOptions.indexOf('value=\"codex\"') < agentOptions.indexOf('value=\"dsh\"'));
renderHousekeepingAgents([]);
assert.equal(housekeepingCriteria().product, 'dsh');
assert.equal(elements['housekeeping-agent'].value, 'dsh');
"""
        )
        result = subprocess.run(
            [shutil.which("node"), "--input-type=module"],
            input=script,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)
        self.assertIn("product: criteria.product || undefined", _DASHBOARD_HTML)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证项目目录占用")
    def test_project_usage_javascript_filters_candidates_and_keeps_result(self) -> None:
        """Agent 筛选、候选表转义，以及删除结果在局部重扫后仍可见。"""

        def cut(start: str, end: str) -> str:
            return _DASHBOARD_HTML[
                _DASHBOARD_HTML.index(start) : _DASHBOARD_HTML.index(end)
            ]

        script = (
            """
import assert from 'node:assert/strict';
const elements = {};
const makeElement = (id) => ({
  id, value: '', innerHTML: '', textContent: '', disabled: false, dataset: {},
  handlers: {}, checked: [],
  querySelectorAll(selector) {
    return selector === '[data-pu-item]:checked' ? this.checked : [];
  },
  addEventListener(name, handler) { this.handlers[name] = handler; }
});
for (const id of [
  'housekeeping-count', 'housekeeping-quick', 'housekeeping-agent', 'project-usage-content',
  'project-usage-summary', 'project-usage-analysis', 'project-usage-preview',
  'project-usage-scan-note', 'project-usage-delete-button', 'project-usage-selected',
  'project-usage-cancel-button'
]) elements[id] = makeElement(id);
globalThis.document = {getElementById(id) { return elements[id] || null; }};
globalThis.window = {confirm() { return true; }, setTimeout(run) { setImmediate(run); }};
let latestState = {housekeeping: {directories: [
  {product: 'codex', product_label: 'Codex CLI'},
  {product: 'dsh', product_label: 'DeepSeek Harness'}
]}};
const entry = (path, relative, advice, bytes, extra = {}) => ({
  path, relative_path: relative, name: relative.split('/').pop(), advice, bytes,
  kind: advice === 'safe' ? 'cache' : 'suspected', deletable: true, covered: false,
  is_dir: true, nested: relative.includes('/'), reason: 'reason', ...extra
});
const shared = {path: '/w/shared', name: 'shared', agents: ['codex', 'dsh'], bytes: 100,
  safe_bytes: 60, safe_entries: 1, review_bytes: 0, review_entries: 0,
  entries: [entry('/w/shared/web/node_modules', 'web/node_modules', 'safe', 60),
    entry('/w/shared/x/hidden', 'x/hidden', 'safe', 5, {covered: true})]};
const solo = {path: '/w/solo', name: '<img src=x>', agents: ['codex'], bytes: 200,
  safe_bytes: 0, safe_entries: 0, review_bytes: 90, review_entries: 1,
  entries: [entry('/w/solo/<b>', '<b>', 'review', 90, {recent: true})]};
const payload = (state, extra = {}) => ({available: true, writable: true, scanned: true,
  state: {state, ...extra}, projects: [shared, solo], wsl: {}, extra: [],
  candidates: [
    {...solo.entries[0], project: solo.path, project_name: solo.name, agents: solo.agents},
    {...shared.entries[0], project: shared.path, project_name: shared.name, agents: shared.agents}
  ]});
let replies = [];
const requests = [];
globalThis.fetch = async (url, options) => {
  requests.push(options && options.body ? JSON.parse(options.body) : url);
  const reply = replies.shift() || payload('done');
  return {ok: !reply.failed, status: 400, async json() { return reply; }};
};
"""
            + cut("  const escapeHtml =", "  const formatRelativeTime =")
            + cut("  const formatNumber =", "  const formatTokens =")
            + cut("  const formatDataSize =", "  const formatCredits =")
            + cut("  let housekeepingState = null;", "  // 包与版本残留：")
            + """
const html = (id) => elements[id].innerHTML;
// 未扫描：快捷区显示「尚未扫描」，没有分析表。
projectUsageState = {available: true, scanned: false, state: {state: 'idle'}, projects: [shared]};
renderProjectUsage(projectUsageState);
assert.ok(html('housekeeping-quick').includes('尚未扫描'));
assert.equal(html('project-usage-analysis'), '');
// 全部：两个项目都在，只有 safe 计入可释放合计，未转义内容不出现。
projectUsageState = payload('done');
renderProjectUsage(projectUsageState);
const all = html('project-usage-analysis');
assert.ok(all.includes('web/node_modules') && all.includes('&lt;b&gt;'), all);
assert.ok(all.includes('10 分钟内有写入'));
assert.ok(all.includes('data-pu-whole="/w/shared/web/node_modules"'));
assert.ok(!all.includes('<img src=x>') && !html('project-usage-content').includes('<img src=x>'));
assert.ok(elements['housekeeping-count'].textContent.includes('60 B'));
assert.ok(elements['project-usage-summary'].textContent.includes('300 B'));
assert.ok(html('project-usage-content').includes('DeepSeek Harness'));
assert.ok(!html('project-usage-content').includes('x/hidden'));
// 中文注释：读取失败后仍显示旧占用和候选，项目与其他位置都明确标出过期。
const failedScan = {...payload('partial'),
  projects: [{...shared, outdated: true}, solo],
  extra: [{label: '用户缓存', path: '/example/cache', bytes: 8192, complete: true, outdated: true}]
};
renderProjectUsage(failedScan);
const failedContent = html('project-usage-content');
assert.equal((failedContent.match(/上次扫描结果/g) || []).length, 2);
assert.ok(failedContent.includes('60 B') && failedContent.includes('8.0 KiB'));
assert.ok(html('project-usage-analysis').includes('web/node_modules'));
assert.ok(elements['project-usage-summary'].textContent.includes('300 B'));
renderProjectUsage(projectUsageState);
assert.ok(!html('project-usage-content').includes('上次扫描结果'));
// 选中 dsh：只剩共用项目，候选和合计同步变化。
housekeepingSelectedProduct = 'dsh';
renderProjectUsage(projectUsageState);
assert.ok(html('project-usage-analysis').includes('web/node_modules'));
assert.ok(!html('project-usage-analysis').includes('/w/solo'));
assert.ok(!html('project-usage-content').includes('/w/solo'));
assert.ok(elements['project-usage-summary'].textContent.includes('100 B'));
housekeepingSelectedProduct = 'kimi';
renderProjectUsage(projectUsageState);
assert.ok(html('project-usage-content').includes('该 Agent 没有关联的项目'));
housekeepingSelectedProduct = '';
// 全量扫描隐藏旧卡片，局部重扫保留。
renderProjectUsage(payload('running'));
assert.ok(!html('project-usage-content').includes('/w/solo'));
renderProjectUsage(payload('running', {partial_scan: true}));
assert.ok(html('project-usage-content').includes('/w/solo'));
// 删除：结果提示在刷新、重扫和重扫失败后都还在。
const settle = async () => { for (let i = 0; i < 40; i += 1) await new Promise((r) => setImmediate(r)); };
const removeOnce = async (after) => {
  renderProjectUsagePreview({token: 't', project: '/w/shared', path: '/w/shared/web/node_modules',
    whole: true, items: [{path: '/w/shared/web/node_modules', size: 60}]});
  elements['project-usage-preview'].checked = [
    {dataset: {puItem: '/w/shared/web/node_modules', puSize: '60'}}];
  requests.length = 0;
  replies = [{deleted_count: 1, freed_bytes: 60}, payload('done'), ...after];
  await elements['project-usage-delete-button'].handlers.click();
  await settle();
  assert.deepEqual(requests.find((item) => item.action === 'scan').projects, ['/w/shared']);
  assert.ok(html('project-usage-preview').includes('已删除 1 项'), html('project-usage-preview'));
  assert.ok(!html('project-usage-preview').includes('data-pu-item'));
};
await removeOnce([{state: {state: 'running', partial_scan: true}}, payload('done')]);
assert.equal(html('project-usage-scan-note'), '');
await removeOnce([{failed: true, message: 'busy'}]);
assert.ok(html('project-usage-scan-note').includes('扫描失败：busy'));
// 首次打开时扫描已在后台执行：继续轮询到结束。
replies = [payload('running'), payload('done')];
await refreshProjectUsage();
await settle();
assert.equal(projectUsageState.state.state, 'done');
// 索引里的 Agent 即使已无数据目录，也必须能在筛选框中选到。
solo.agents.push('kimi');
renderProjectUsage(projectUsageState);
assert.ok(html('housekeeping-agent').includes('value="kimi"'));
solo.agents.pop();
// 较旧的请求晚解析 JSON 时，不能覆盖已完成的新刷新。
let releaseOld;
const oldBody = new Promise((resolve) => { releaseOld = resolve; });
const normalFetch = globalThis.fetch;
globalThis.fetch = async () => ({ok: true, json: () => oldBody});
const oldRefresh = refreshProjectUsage();
await settle();
globalThis.fetch = async () => ({ok: true, async json() { return payload('done'); }});
await refreshProjectUsage();
releaseOld({...payload('done'), projects: [], candidates: []});
await oldRefresh;
assert.equal(projectUsageState.projects.length, 2);
// 离线刷新保留上次的卡片，恢复网络后可正常重试。
globalThis.fetch = async () => { throw new Error('offline'); };
await refreshProjectUsage();
assert.ok(html('project-usage-content').includes('/w/shared'));
assert.ok(html('project-usage-scan-note').includes('offline'));
globalThis.fetch = normalFetch;
await refreshProjectUsage();
assert.equal(html('project-usage-scan-note'), '');
// HTTP 错误不能显示取消成功，随后重试应能恢复。
replies = [{failed: true, message: 'cancel denied'}];
await elements['project-usage-cancel-button'].handlers.click();
assert.ok(html('project-usage-scan-note').includes('取消失败：cancel denied'));
replies = [{ok: true}];
await elements['project-usage-cancel-button'].handlers.click();
assert.ok(html('project-usage-scan-note').includes('已请求取消扫描'));
"""
        )
        result = subprocess.run(
            [shutil.which("node"), "--input-type=module"],
            input=script,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)

    def test_page_contains_housekeeping_section(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/", timeout=5) as response:
                    html = response.read().decode("utf-8")
            finally:
                server.close()

        self.assertIn("磁盘与会话管理", html)
        self.assertIn('id="housekeeping"', html)
        self.assertIn('href="/disk"', html)
        self.assertIn('id="housekeeping-content"', html)
        self.assertIn('id="housekeeping-agent"', html)
        self.assertIn('id="housekeeping-project"', html)
        self.assertIn('id="housekeeping-projects"', html)
        self.assertIn('id="housekeeping-archive-button"', html)
        self.assertIn('id="housekeeping-clean-button"', html)
        self.assertIn("建议开新会话", html)
        self.assertIn("轮数 / 上下文", html)
        self.assertIn("data-archive-session", html)
        self.assertIn("归档此会话", html)
        self.assertIn('id="session-notice"', html)
        self.assertLess(html.find('id="insights"'), html.find('id="housekeeping"'))
        self.assertIn('id="housekeeping-body"', html)
        self.assertIn('<div class="sidebar-label">管理</div>', html)


    def test_bundles_unavailable_and_export_import_through_the_api(self) -> None:
        """GET/POST 返回 bundles；export_all/import_bundle 需要确认并走后台任务。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            monitor, aggregator, registry = self._environment(root)
            old_session = next(
                (
                    root / ".codex" / "sessions"
                ).rglob("rollout-2026-06-01*.jsonl")
            )
            server = self._server(root, monitor, aggregator, registry)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30",
                    timeout=5,
                ) as response:
                    initial = json.load(response)
                with self.assertRaises(HTTPError) as unconfirmed:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {"action": "export_all"},
                    )
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {"action": "export_all", "confirm": True},
                ) as response:
                    exported = json.load(response)
                task_id = exported["task"]["id"]
                deadline = time.time() + 30
                finished = None
                while time.time() < deadline:
                    with urlopen(
                        f"{base_url}/api/housekeeping?task={task_id}",
                        timeout=5,
                    ) as response:
                        status = json.load(response)
                    if status["task"]["state"] != "running":
                        finished = status["task"]
                        break
                    time.sleep(0.05)
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30",
                    timeout=5,
                ) as response:
                    after_export = json.load(response)
                self.assertTrue(old_session.exists())
                bundle_name = Path(finished["result"]["bundle"]).name

                old_session.unlink()
                with self.assertRaises(HTTPError) as bad_name:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {
                            "action": "import_bundle",
                            "bundle": "../etc/passwd",
                            "confirm": True,
                        },
                    )
                with self.assertRaises(HTTPError) as bad_prefix:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {
                            "action": "import_bundle",
                            "bundle": "sessions-not-a-bundle.tar.gz",
                            "confirm": True,
                        },
                    )
                with self.assertRaises(HTTPError) as restore_bundle:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {"action": "restore", "archive": bundle_name},
                    )
                with self._post(
                    f"{base_url}/api/housekeeping",
                    {
                        "action": "import_bundle",
                        "bundle": bundle_name,
                        "confirm": True,
                    },
                ) as response:
                    imported = json.load(response)
                import_task_id = imported["task"]["id"]
                deadline = time.time() + 30
                import_finished = None
                while time.time() < deadline:
                    with urlopen(
                        f"{base_url}/api/housekeeping?task={import_task_id}",
                        timeout=5,
                    ) as response:
                        status = json.load(response)
                    if status["task"]["state"] != "running":
                        import_finished = status["task"]
                        break
                    time.sleep(0.05)
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30",
                    timeout=5,
                ) as response:
                    after_import = json.load(response)
                restored_exists = old_session.exists()
            finally:
                server.close()

        self.assertEqual(initial["bundles"], [])
        self.assertEqual(unconfirmed.exception.code, 400)
        self.assertIn(exported["task"]["state"], {"running", "done"})
        self.assertIsNotNone(finished)
        self.assertEqual(finished["action"], "export")
        self.assertEqual(finished["state"], "done")
        self.assertEqual(finished["progress"]["done"], finished["result"]["exported"])
        self.assertEqual(finished["progress"]["total"], finished["result"]["count"])
        self.assertGreaterEqual(finished["result"]["skipped_active"], 1)
        self.assertEqual(len(after_export["bundles"]), 1)
        self.assertEqual(after_export["bundles"][0]["name"], bundle_name)
        self.assertEqual(after_export["bundles"][0]["count"], finished["result"]["count"])
        self.assertEqual(after_export["archives"], [])
        self.assertEqual(bad_name.exception.code, 400)
        self.assertEqual(bad_prefix.exception.code, 400)
        self.assertEqual(restore_bundle.exception.code, 400)
        self.assertEqual(imported["action"], "import_bundle")
        self.assertIsNotNone(import_finished)
        self.assertEqual(import_finished["action"], "import")
        self.assertEqual(import_finished["state"], "done")
        self.assertEqual(import_finished["progress"]["done"], 1)
        self.assertEqual(import_finished["progress"]["total"], 1)
        self.assertEqual(import_finished["result"]["imported"], 1)
        self.assertTrue(restored_exists)
        self.assertEqual(len(after_import["bundles"]), 1)

    def test_bundles_unavailable_payload_and_read_only_rejection(self) -> None:
        """未接入磁盘管理时 bundles 为空；只读模式下打包和解压都返回 403。"""

        with (
            tempfile.TemporaryDirectory() as temporary_directory,
            mock.patch(
                "a_token_monitor.dashboard.server.dashboard_writable",
                return_value=False,
            ),
        ):
            root = Path(temporary_directory)
            homes = {
                "grok": (),
                "kimi": (),
                "dsh": (),
                "commandcode": (),
                "claude": (),
                "opencode": (),
                "cursor": (),
                "gemini": (),
                "qwen": (),
                "aider": (),
            }
            plain = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0),
                homes=homes,
            )
            plain.start()
            base_url = f"http://{plain.address[0]}:{plain.address[1]}"
            try:
                with urlopen(
                    f"{base_url}/api/housekeeping?days=30",
                    timeout=5,
                ) as response:
                    payload = json.load(response)
            finally:
                plain.close()
            self.assertFalse(payload["available"])
            self.assertEqual(payload["bundles"], [])

            monitor, aggregator, registry = self._environment(root / "ro")
            readonly = self._server(root / "ro", monitor, aggregator, registry)
            base_url = f"http://{readonly.address[0]}:{readonly.address[1]}"
            try:
                with self.assertRaises(HTTPError) as export_forbidden:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {"action": "export_all", "confirm": True},
                    )
                with self.assertRaises(HTTPError) as import_forbidden:
                    self._post(
                        f"{base_url}/api/housekeeping",
                        {
                            "action": "import_bundle",
                            "bundle": "bundle-x.tar.gz",
                            "confirm": True,
                        },
                    )
            finally:
                readonly.close()
        self.assertEqual(export_forbidden.exception.code, 403)
        self.assertEqual(import_forbidden.exception.code, 403)

    def test_page_contains_migration_bundle_section(self) -> None:
        """页面包含迁移包区块、一键打包/解压按钮和限制说明。"""

        html = _DASHBOARD_HTML
        self.assertIn('id="housekeeping-bundles"', html)
        self.assertIn('id="housekeeping-export-all-button"', html)
        self.assertIn('id="housekeeping-bundles-list"', html)
        self.assertIn('id="housekeeping-bundle-summary"', html)
        self.assertIn("一键打包所有项目", html)
        self.assertIn("解压到本机", html)
        self.assertIn("原文件会保留", html)
        self.assertIn("完整对话", html)
        self.assertIn("OpenCode", html)
        self.assertIn("项目源码目录", html)
        self.assertIn("继续会话", html)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证迁移包脚本")
    def test_migration_bundle_javascript_renders_cards_and_submits_import(self) -> None:
        """迁移包列表渲染、转义、解压提交与完成/阶段文案。"""

        def cut(start: str, end: str) -> str:
            return _DASHBOARD_HTML[
                _DASHBOARD_HTML.index(start) : _DASHBOARD_HTML.index(end)
            ]

        script = (
            """
import assert from 'node:assert/strict';
const elements = {};
const makeElement = (id) => ({
  id, value: '', innerHTML: '', textContent: '', disabled: false,
  classList: {add() {}, remove() {}},
  querySelectorAll() { return []; }, addEventListener() {}, prepend() {}
});
elements['housekeeping-bundles-list'] = makeElement('housekeeping-bundles-list');
elements['housekeeping-bundle-summary'] = makeElement('housekeeping-bundle-summary');
let importButtons = [];
elements['housekeeping-bundles-list'].querySelectorAll = () => importButtons;
globalThis.document = {
  getElementById(id) { return elements[id] || null; },
  createElement() { return makeElement('created'); }
};
const confirmations = [];
globalThis.window = {confirm(message) { confirmations.push(message); return true; }};
const mutations = [];
const mutateHousekeeping = (action, body) => { mutations.push({action, body}); };
"""
            + cut("  const escapeHtml =", "  const formatRelativeTime =")
            + cut("  const formatNumber =", "  const formatTokens =")
            + cut("  const formatDataSize =", "  const formatCredits =")
            + cut("  const housekeepingActionLabel =", "  // 中文注释：归档结果带 saved_bytes")
            + cut("  const housekeepingDoneText =", "  const pollHousekeepingTask =")
            + """
renderHousekeepingBundles({bundles: []});
assert.equal(elements['housekeeping-bundle-summary'].textContent, '还没有迁移包');
assert.ok(elements['housekeeping-bundles-list'].innerHTML.includes('一键打包所有项目'));
renderHousekeepingBundles({bundles: [
  {name: 'bundle-20260101-000000.tar.gz', created_at: 1767225600, count: 2, sessions: 1,
    bytes: 120, original_bytes: 4096},
  {name: '<img src=x>.tar.gz', created_at: null, count: null, sessions: null, bytes: 0}
]});
assert.ok(elements['housekeeping-bundle-summary'].textContent.includes('2 份迁移包'));
const html = elements['housekeeping-bundles-list'].innerHTML;
assert.ok(html.includes('bundle-20260101-000000.tar.gz'));
assert.ok(html.includes('data-housekeeping-import="bundle-20260101-000000.tar.gz"'));
assert.ok(html.includes('解压到本机'));
assert.ok(html.includes('120 B'));
assert.ok(html.includes('4.0 KiB'));
assert.ok(!html.includes('<img src=x>'));
assert.ok(html.includes('&lt;img src=x&gt;'));
importButtons = [{
  dataset: {housekeepingImport: 'bundle-20260101-000000.tar.gz'},
  addEventListener(event, handler) { this.handler = handler; }
}];
renderHousekeepingBundles({bundles: [
  {name: 'bundle-20260101-000000.tar.gz', created_at: 1767225600, count: 2, sessions: 1,
    bytes: 120, original_bytes: 4096}
]});
importButtons[0].handler();
assert.equal(confirmations.length, 1);
assert.ok(confirmations[0].includes('bundle-20260101-000000.tar.gz'));
assert.deepEqual(mutations, [{action: 'import_bundle', body: {bundle: 'bundle-20260101-000000.tar.gz'}}]);
assert.equal(housekeepingActionLabel('archive'), '归档');
assert.equal(housekeepingActionLabel('export_all'), '打包');
assert.equal(housekeepingActionLabel('import_bundle'), '解压');
assert.equal(housekeepingPhaseLabel('hash', 'export'), '计算校验摘要');
assert.equal(housekeepingPhaseLabel('compress', 'export'), '打包压缩');
assert.equal(housekeepingPhaseLabel('verify', 'import'), '校验迁移包');
assert.equal(housekeepingPhaseLabel('extract', 'import'), '解压写入');
const exportText = housekeepingDoneText('打包', {action: 'export', bundle: '/tmp/bundle-1.tar.gz', sessions: 2,
  count: 3, bytes: 300, archive_bytes: 100, skipped_active: 1, skipped_recent: 2, skipped_changed: 1});
assert.ok(exportText.includes('打包完成'));
assert.ok(exportText.includes('bundle-1.tar.gz'));
assert.ok(exportText.includes('跳过'));
const importText = housekeepingDoneText('解压', {action: 'import', imported: 1, imported_bytes: 10,
  skipped_existing: 2, skipped_active: 3, skipped_unmapped: 4, failed: [{path: 'x'}]});
for (const part of ['解压完成', '成功 1 个文件', '已存在 2 个', '活动中 3 个', '未映射 4 个', '失败 1 个']) {
  assert.ok(importText.includes(part), importText);
}
"""
        )
        result = subprocess.run(
            [shutil.which("node"), "--input-type=module"],
            input=script,
            text=True,
            capture_output=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr + "\n" + result.stdout)


class ScanDirsDashboardTests(unittest.TestCase):
    """验证扫描目录的查询与在线管理接口。"""

    _CLI_HOMES = {
        "codex": None,
        "claude": None,
        "commandcode": None,
        "dsh": None,
        "grok": None,
        "kimi": None,
    }

    @staticmethod
    def _home(root: Path) -> Path:
        """构造一个带 Codex 典型目录结构的假主目录。"""

        home = root / "home"
        (home / ".codex" / "sessions").mkdir(parents=True)
        return home

    def _controller(self, root: Path, home: Path) -> ScanDirsController:
        """在临时目录上构造扫描目录控制器；校验范围指向假主目录。"""

        return ScanDirsController(
            state_dir=root / "state",
            cli_homes=dict(self._CLI_HOMES),
            home_dir=home,
        )

    def _server(
        self,
        root: Path,
        controller: ScanDirsController | None,
    ) -> DashboardServer:
        """启动一个只绑定回环随机端口的 Dashboard。"""

        server = DashboardServer(
            registries={},
            config=DashboardConfig(port=0),
            homes={
                "grok": (),
                "kimi": (),
                "dsh": (),
                "commandcode": (),
                "claude": (),
                "opencode": (),
                "cursor": (),
                "gemini": (),
                "qwen": (),
                "aider": (),
            },
            scan_dirs=controller,
        )
        server.start()
        return server

    @staticmethod
    def _post(url: str, payload: object) -> tuple[int, dict]:
        """发送 JSON POST 请求；出错状态码也解析响应体后返回。"""

        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    @staticmethod
    def _provider(payload: dict, key: str) -> dict:
        """从快照里取出单个 provider 的条目。"""

        for provider in payload["providers"]:
            if provider["key"] == key:
                return provider
        raise AssertionError(f"快照中缺少 provider: {key}")

    def test_get_returns_snapshot_with_all_providers(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = self._home(root)
            server = self._server(root, self._controller(root, home))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/scan-dirs", timeout=5) as response:
                    payload = json.load(response)
                    self.assertEqual(response.status, 200)
                head_request = Request(
                    f"{base_url}/api/scan-dirs",
                    method="HEAD",
                )
                with urlopen(head_request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"")
            finally:
                server.close()

        self.assertTrue(payload["available"])
        self.assertIn("updated_at", payload)
        self.assertEqual(payload["priority"], ["web", "cli", "auto"])
        self.assertEqual(len(payload["providers"]), 12)
        self.assertEqual(
            [provider["key"] for provider in payload["providers"]],
            [
                "codex",
                "claude",
                "commandcode",
                "dsh",
                "grok",
                "kimi",
                "antigravity",
                "opencode",
                "cursor",
                "gemini",
                "qwen",
                "aider",
            ],
        )
        for provider in payload["providers"]:
            name = provider["name"]
            self.assertFalse(any("\u4e00" <= char <= "\u9fff" for char in name))
        codex = self._provider(payload, "codex")
        self.assertEqual(codex["source"], "auto")
        self.assertIsNone(codex["override_dirs"])
        self.assertEqual(codex["cli_option"], "--codex-home")

    def test_get_without_controller_reports_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, None)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/scan-dirs", timeout=5) as response:
                    payload = json.load(response)
                    self.assertEqual(response.status, 200)
            finally:
                server.close()

        self.assertFalse(payload["available"])
        self.assertEqual(payload["providers"], [])

    def test_add_remove_reset_flow(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = self._home(root)
            extra = home / ".codex-work"
            (extra / "sessions").mkdir(parents=True)
            server = self._server(root, self._controller(root, home))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                add_status, added = self._post(
                    f"{base_url}/api/scan-dirs",
                    {"action": "add", "provider": "codex", "path": str(extra)},
                )
                outside_status, outside = self._post(
                    f"{base_url}/api/scan-dirs",
                    {"action": "add", "provider": "codex", "path": "/etc"},
                )
                unconfirmed_status, unconfirmed = self._post(
                    f"{base_url}/api/scan-dirs",
                    {
                        "action": "remove",
                        "provider": "codex",
                        "path": str(extra),
                    },
                )
                remove_status, removed = self._post(
                    f"{base_url}/api/scan-dirs",
                    {
                        "action": "remove",
                        "provider": "codex",
                        "path": str(extra),
                        "confirm": True,
                    },
                )
                reset_status, reset = self._post(
                    f"{base_url}/api/scan-dirs",
                    {"action": "reset", "provider": "codex", "confirm": True},
                )
                persisted = (root / "state" / "scan-dirs.json").is_file()
            finally:
                server.close()

        self.assertEqual(add_status, 200)
        self.assertTrue(added["ok"])
        self.assertEqual(added["action"], "add")
        codex = self._provider(added, "codex")
        self.assertEqual(codex["source"], "web")
        self.assertEqual(codex["override_dirs"], [str(extra)])
        self.assertEqual(codex["directories"][0]["path"], str(extra))
        self.assertTrue(codex["directories"][0]["ok"])
        self.assertTrue(codex["directories"][0]["structure_ok"])
        self.assertTrue(persisted)

        self.assertEqual(outside_status, 400)
        self.assertEqual(outside["error"], "invalid_scan_dir")
        self.assertIn("主目录", outside["message"])

        self.assertEqual(unconfirmed_status, 400)
        self.assertEqual(unconfirmed["error"], "invalid_scan_dir_action")

        self.assertEqual(remove_status, 200)
        self.assertTrue(removed["ok"])
        codex_after_remove = self._provider(removed, "codex")
        self.assertEqual(codex_after_remove["override_dirs"], [])
        self.assertEqual(codex_after_remove["directories"], [])
        self.assertFalse(codex_after_remove["enabled"])

        self.assertEqual(reset_status, 200)
        self.assertTrue(reset["ok"])
        codex_after_reset = self._provider(reset, "codex")
        self.assertEqual(codex_after_reset["source"], "auto")
        self.assertIsNone(codex_after_reset["override_dirs"])

    def test_reset_requires_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = self._home(root)
            server = self._server(root, self._controller(root, home))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    f"{base_url}/api/scan-dirs",
                    {"action": "reset", "provider": "codex"},
                )
            finally:
                server.close()

        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "invalid_scan_dir_action")

    def test_invalid_requests_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = self._home(root)
            server = self._server(root, self._controller(root, home))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                unknown_action = self._post(
                    f"{base_url}/api/scan-dirs",
                    {"action": "wipe", "provider": "codex"},
                )
                unknown_provider = self._post(
                    f"{base_url}/api/scan-dirs",
                    {
                        "action": "add",
                        "provider": "emacs",
                        "path": str(home / ".emacs"),
                    },
                )
                non_string_path = self._post(
                    f"{base_url}/api/scan-dirs",
                    {"action": "add", "provider": "codex", "path": 123},
                )
                missing_path = self._post(
                    f"{base_url}/api/scan-dirs",
                    {"action": "add", "provider": "codex"},
                )
            finally:
                server.close()

        for status, payload in (
            unknown_action,
            unknown_provider,
            non_string_path,
            missing_path,
        ):
            self.assertEqual(status, 400)
            self.assertEqual(payload["error"], "invalid_scan_dir_action")

    def test_post_without_controller_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = self._server(root, None)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    f"{base_url}/api/scan-dirs",
                    {"action": "reset", "provider": "codex", "confirm": True},
                )
            finally:
                server.close()

        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "scan_dirs_unavailable")

    def test_page_contains_scan_dirs_section(self) -> None:
        """主页只保留指向 /settings 的链接；扫描目录管理在独立设置页。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            home = self._home(root)
            server = self._server(root, self._controller(root, home))
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/", timeout=5) as response:
                    html = response.read().decode("utf-8")
                with urlopen(f"{base_url}/settings", timeout=5) as response:
                    settings_html = response.read().decode("utf-8")
                    self.assertEqual(response.status, 200)
                head_request = Request(f"{base_url}/settings", method="HEAD")
                with urlopen(head_request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"")
            finally:
                server.close()

        # 主页：设置入口改为指向独立页面的普通链接，不再内嵌扫描目录区块。
        self.assertIn("设置", html)
        self.assertIn('href="/settings"', html)
        self.assertIn('data-nav-target="settings"', html)
        self.assertNotIn('id="settings"', html)
        self.assertNotIn('id="scan-dirs"', html)
        self.assertNotIn("/api/scan-dirs", html)

        # 设置页：第一个子块是扫描目录管理，结构与 JS 保持完整。
        self.assertIn("<title>设置 - Token Monitor</title>", settings_html)
        self.assertNotIn("__SIDEBAR_NAV__", settings_html)
        self.assertIn("总览", settings_html)
        self.assertNotIn('data-nav-target="accounts"', settings_html)
        self.assertIn('href="/"', settings_html)
        self.assertIn('id="settings-body"', settings_html)
        self.assertIn('id="scan-dirs"', settings_html)
        self.assertIn('id="scan-dirs-content"', settings_html)
        self.assertIn('id="scan-dirs-count"', settings_html)
        self.assertIn('id="scan-dirs-refresh-button"', settings_html)
        self.assertIn("/api/scan-dirs", settings_html)
        self.assertIn("refreshScanDirs", settings_html)
        self.assertIn("优先级：Web 配置", settings_html)
        # 设置页打开时直接加载扫描目录，不再走主页的懒加载机制。
        self.assertLess(
            settings_html.find('id="scan-dirs"'),
            settings_html.find('id="scan-dirs-content"'),
        )
        self.assertLess(
            settings_html.find('id="settings-body"'),
            settings_html.find('id="scan-dirs"'),
        )

    def test_update_accounts_swaps_registries(self) -> None:
        """update_accounts 应在不重启服务的情况下替换 /api/state 的账号集合。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry_a = MultiSessionRegistry(root / "state-a")
            registry_b = MultiSessionRegistry(root / "state-b")
            server = DashboardServer(
                registries={"codex": registry_a},
                config=DashboardConfig(port=0),
                account_metadata={
                    "codex": {
                        "account_id": "account-a",
                        "profile_name": "codex",
                    }
                },
                homes={
                    "grok": (),
                    "kimi": (),
                    "dsh": (),
                    "commandcode": (),
                    "claude": (),
                    "opencode": (),
                    "cursor": (),
                    "gemini": (),
                    "qwen": (),
                    "aider": (),
                },
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    before = json.load(response)
                server.update_accounts(
                    {"codex": registry_b},
                    {
                        "codex": {
                            "account_id": "account-b",
                            "profile_name": "codex",
                        }
                    },
                )
                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    after = json.load(response)
            finally:
                server.close()

        self.assertEqual(
            [account["name"] for account in before["accounts"]],
            ["account-a"],
        )
        self.assertEqual(
            [account["name"] for account in after["accounts"]],
            ["account-b"],
        )
        self.assertEqual(server.registry, registry_b)


class HealthEndpointTests(unittest.TestCase):
    """验证 /healthz、/readyz 与 /api/state 的健康上报。"""

    def _server(self, health: HealthTracker | None = None, **kwargs) -> DashboardServer:
        """启动一个只绑定回环随机端口的 Dashboard。"""

        options = {
            "registries": {},
            "config": DashboardConfig(port=0),
            "homes": {key: () for key in home_keys()},
            "health": health,
        }
        options.update(kwargs)
        server = DashboardServer(**options)
        server.start()
        return server

    @staticmethod
    def _get(base_url: str, path: str) -> tuple[int, dict]:
        """GET 并解析 JSON；出错状态码也解析响应体后返回。"""

        try:
            with urlopen(f"{base_url}{path}", timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    @staticmethod
    def _head(base_url: str, path: str) -> tuple[int, bytes]:
        """HEAD 请求；返回状态码与（应为空的）响应体。"""

        request = Request(f"{base_url}{path}", method="HEAD")
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except HTTPError as error:
            return error.code, error.read()

    def test_healthz_and_readyz_without_tracker(self) -> None:
        server = self._server()
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            healthz_status, healthz = self._get(base_url, "/healthz")
            readyz_status, readyz = self._get(base_url, "/readyz")
            head_status, head_body = self._head(base_url, "/healthz")
        finally:
            server.close()

        self.assertEqual(healthz_status, 200)
        self.assertEqual(healthz["status"], "ok")
        self.assertIn("updated_at", healthz)
        self.assertEqual(readyz_status, 200)
        self.assertEqual(readyz["status"], "ok")
        self.assertEqual(head_status, 200)
        self.assertEqual(head_body, b"")

    def test_healthz_ok_when_main_loop_ok(self) -> None:
        tracker = HealthTracker()
        tracker.register("main-loop", "主循环", critical=True)
        tracker.record_success("main-loop")
        server = self._server(health=tracker)
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            status, payload = self._get(base_url, "/healthz")
            head_status, head_body = self._head(base_url, "/healthz")
        finally:
            server.close()

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ok")
        self.assertGreaterEqual(payload["uptime_seconds"], 0)
        self.assertIn("updated_at", payload)
        self.assertEqual(head_status, 200)
        self.assertEqual(head_body, b"")

    def test_healthz_stuck_when_main_loop_starting(self) -> None:
        """主循环登记后从未成功（starting）视为卡死。"""

        tracker = HealthTracker()
        tracker.register("main-loop", "主循环", critical=True)
        server = self._server(health=tracker)
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            status, payload = self._get(base_url, "/healthz")
            head_status, _ = self._head(base_url, "/healthz")
        finally:
            server.close()

        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "stuck")
        self.assertEqual(payload["main_loop"], "starting")
        self.assertEqual(head_status, 503)

    def test_healthz_stuck_when_main_loop_degraded(self) -> None:
        """主循环数据过期（degraded）同样视为卡死。"""

        tracker = HealthTracker()
        tracker.register("main-loop", "主循环", critical=True, stale_after=30)
        tracker.record_success("main-loop", now=time.time() - 120)
        server = self._server(health=tracker)
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            status, payload = self._get(base_url, "/healthz")
        finally:
            server.close()

        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "stuck")
        self.assertEqual(payload["main_loop"], "degraded")

    def test_readyz_ignores_non_critical_provider_failure(self) -> None:
        """非关键 provider failed 只拉低 overall，不影响就绪判定。"""

        tracker = HealthTracker()
        tracker.register("main-loop", "主循环", critical=True)
        tracker.record_success("main-loop")
        tracker.record_failure("provider:grok", RuntimeError("模拟 Grok 读取失败"))
        server = self._server(health=tracker)
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            status, payload = self._get(base_url, "/readyz")
        finally:
            server.close()

        self.assertEqual(status, 200)
        self.assertEqual(payload["status"], "ready")
        self.assertEqual(payload["overall"], "failed")
        grok = next(
            item for item in payload["components"] if item["key"] == "provider:grok"
        )
        self.assertEqual(grok["status"], "failed")
        self.assertFalse(grok["critical"])
        self.assertIn("模拟 Grok 读取失败", grok["last_error"])

    def test_readyz_not_ready_when_critical_failed(self) -> None:
        tracker = HealthTracker()
        tracker.register("main-loop", "主循环", critical=True)
        tracker.record_failure("main-loop", RuntimeError("模拟主循环崩溃"))
        server = self._server(health=tracker)
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            status, payload = self._get(base_url, "/readyz")
        finally:
            server.close()

        self.assertEqual(status, 503)
        self.assertEqual(payload["status"], "not_ready")
        self.assertEqual(payload["overall"], "failed")
        main_loop = next(
            item for item in payload["components"] if item["key"] == "main-loop"
        )
        self.assertTrue(main_loop["critical"])
        self.assertEqual(main_loop["status"], "failed")

    def test_state_includes_health_snapshot(self) -> None:
        tracker = HealthTracker()
        tracker.register("main-loop", "主循环", critical=True)
        tracker.record_success("main-loop")
        server = self._server(health=tracker)
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            status, payload = self._get(base_url, "/api/state")
        finally:
            server.close()

        self.assertEqual(status, 200)
        self.assertIn("health", payload)
        self.assertEqual(payload["health"]["overall"], "ok")
        self.assertIn("uptime_seconds", payload["health"])
        keys = {item["key"] for item in payload["health"]["components"]}
        self.assertIn("main-loop", keys)

    def test_state_health_field_none_without_tracker(self) -> None:
        server = self._server()
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            status, payload = self._get(base_url, "/api/state")
        finally:
            server.close()

        self.assertEqual(status, 200)
        self.assertIsNone(payload.get("health"))

    def test_state_force_refresh_clears_quota_caches(self) -> None:
        """GET 的 refresh=1/true 强制清额度缓存；普通 GET 与 HEAD 不触发。"""

        server = self._server()
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            with mock.patch(
                "a_token_monitor.dashboard.handler.clear_quota_caches"
            ) as clear:
                normal_status, _ = self._get(base_url, "/api/state")
                head_status, head_body = self._head(
                    base_url, "/api/state?refresh=1"
                )
                self.assertEqual(clear.call_count, 0)
                first_status, _ = self._get(base_url, "/api/state?refresh=1")
                second_status, _ = self._get(base_url, "/api/state?refresh=1")
                self.assertEqual(clear.call_count, 2)
                true_status, _ = self._get(base_url, "/api/state?refresh=true")
                self.assertEqual(clear.call_count, 3)
                after_normal_status, _ = self._get(base_url, "/api/state")
                after_head_status, after_head_body = self._head(
                    base_url, "/api/state?refresh=1"
                )
                self.assertEqual(clear.call_count, 3)
        finally:
            server.close()

        self.assertEqual(
            (
                normal_status,
                head_status,
                first_status,
                second_status,
                true_status,
                after_normal_status,
                after_head_status,
            ),
            (200,) * 7,
        )
        self.assertEqual(head_body, b"")
        self.assertEqual(after_head_body, b"")

    def test_state_cache_outlives_poll_interval(self) -> None:
        """单页每 5 秒轮询：12 秒内只构建一次，超过 12 秒后重新构建。"""

        server = self._server()
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        now = [1000.0]
        try:
            with (
                # 中文注释：只替换 handler 模块里的 time，不影响服务线程的计时。
                mock.patch(
                    "a_token_monitor.dashboard.handler.time", wraps=time
                ) as clock,
                mock.patch(
                    "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
                    wraps=build_multi_dashboard_state,
                ) as build,
            ):
                clock.monotonic.side_effect = lambda: now[0]
                self._get(base_url, "/api/state")
                now[0] += 5
                self._get(base_url, "/api/state")
                now[0] += 5
                self._get(base_url, "/api/state")
                self.assertEqual(build.call_count, 1)
                now[0] += 2.1
                status, _ = self._get(base_url, "/api/state")
                thread = server._server.RequestHandlerClass.context.state_refresh_thread
                self.assertIsNotNone(thread)
                assert thread is not None
                thread.join(timeout=2)
                self.assertEqual(build.call_count, 2)
        finally:
            server.close()

        self.assertEqual(status, 200)

    def test_state_fresh_rebuilds_without_clearing_quota_caches(self) -> None:
        """GET 的 fresh=1/true 跳过状态缓存但不清额度缓存；HEAD 忽略该参数。"""

        server = self._server()
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            with (
                mock.patch(
                    "a_token_monitor.dashboard.handler.clear_quota_caches"
                ) as clear,
                mock.patch(
                    "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
                    wraps=build_multi_dashboard_state,
                ) as build,
            ):
                self._get(base_url, "/api/state")
                self._head(base_url, "/api/state?fresh=1")
                self.assertEqual(build.call_count, 1)
                self._get(base_url, "/api/state?fresh=1")
                self._get(base_url, "/api/state?fresh=true")
                self.assertEqual(build.call_count, 3)
                status, _ = self._get(base_url, "/api/state")
                self.assertEqual(build.call_count, 3)
                self.assertEqual(clear.call_count, 0)
        finally:
            server.close()

        self.assertEqual(status, 200)

    def test_invalidate_state_cache_rebuilds_next_call(self) -> None:
        accounts = mock.Mock()
        accounts.configuration.return_value = ({}, {}, {}, 0)
        context = _DashboardContext(accounts=accounts, logger=mock.Mock())
        with mock.patch(
            "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
            side_effect=lambda *args, **kwargs: {},
        ) as build:
            context.state_payload()
            context.state_payload()
            self.assertEqual(build.call_count, 1)
            context.invalidate_state_cache()
            context.state_payload()

        self.assertEqual(build.call_count, 2)

    @staticmethod
    def _split_cache_context(**kwargs) -> _DashboardContext:
        """给拆分缓存测试用的最小上下文：没有注册表，构建函数另行 mock。"""

        accounts = mock.Mock()
        accounts.configuration.return_value = ({}, {}, {}, 0)
        logger = kwargs.pop("logger", mock.Mock())
        return _DashboardContext(accounts=accounts, logger=logger, **kwargs)

    @staticmethod
    def _built_state(*args, **kwargs) -> dict:
        """模拟 ``sample_speed=False`` 的构建结果（含内部归组键字段）。"""

        return {
            "accounts": [
                {"name": "acct-a", "account_id": "acct-a", "product": "codex"}
            ],
            "sessions": [],
            "quotas": [],
            SPEED_KEYS_FIELD: {"/tmp/example-home": {"account_id": "acct-a"}},
        }

    def test_state_live_fields_refresh_on_cache_hit(self) -> None:
        """缓存命中时速度、流量、告警数、健康、时区仍每次重新生成。"""

        traffic_monitor = mock.Mock()
        traffic_monitor.latest.side_effect = [
            mock.Mock(**{"to_dict.return_value": {"marker": "traffic-1"}}),
            mock.Mock(**{"to_dict.return_value": {"marker": "traffic-2"}}),
        ]
        alert_store = mock.Mock()
        alert_store.stats.side_effect = [{"unread": 1}, {"unread": 2}]
        health = mock.Mock()
        health.snapshot.side_effect = [{"marker": "health-1"}, {"marker": "health-2"}]
        speed = mock.Mock()
        speed.snapshot.side_effect = [
            {"accounts": {"acct-a": {"tps": 1.0}}, "totals": {"tps": 1.0}},
            {"accounts": {"acct-a": {"tps": 2.0}}, "totals": {"tps": 2.0}},
        ]
        context = self._split_cache_context(
            traffic_monitor=traffic_monitor,
            alert_store=alert_store,
            health=health,
            speed=speed,
        )
        now = [1000.0]
        with (
            mock.patch("a_token_monitor.dashboard.handler.time", wraps=time) as clock,
            mock.patch(
                "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
                side_effect=self._built_state,
            ) as build,
            mock.patch(
                "a_token_monitor.dashboard.handler.current_timezone_info",
                side_effect=[{"name": "UTC"}, {"name": "UTC+8"}],
            ),
            mock.patch(
                "a_token_monitor.dashboard.state._recent_provider_files",
                return_value=[],
            ) as recent,
        ):
            clock.monotonic.side_effect = lambda: now[0]
            first = context.state_payload()
            now[0] += 5
            second = context.state_payload()

        self.assertEqual(build.call_count, 1)
        self.assertIs(build.call_args.kwargs["sample_speed"], False)
        self.assertEqual(first["traffic"], {"marker": "traffic-1"})
        self.assertEqual(second["traffic"], {"marker": "traffic-2"})
        self.assertEqual(first["alert_history"]["unread"], 1)
        self.assertEqual(second["alert_history"]["unread"], 2)
        self.assertEqual(second["health"], {"marker": "health-2"})
        self.assertEqual(second["timezone"], {"name": "UTC+8"})
        self.assertEqual(first["accounts"][0]["speed"], {"tps": 1.0})
        self.assertEqual(second["accounts"][0]["speed"], {"tps": 2.0})
        self.assertEqual(second["speed"]["totals"], {"tps": 2.0})
        # 中文注释：每次请求采样两次（会话表 + provider 目录补采），共两次请求。
        self.assertEqual(speed.sample_sessions.call_count, 4)
        self.assertEqual(speed.snapshot.call_count, 2)
        self.assertEqual(
            recent.call_args.kwargs["accounts_by_home"],
            {"/tmp/example-home": {"account_id": "acct-a"}},
        )
        # 中文注释：内部归组键字段不能出现在 API 输出里。
        self.assertNotIn(SPEED_KEYS_FIELD, first)
        self.assertNotIn(SPEED_KEYS_FIELD, second)
        self.assertNotIn(SPEED_KEYS_FIELD, context.state_cache["payload"])

    def test_state_payload_mutation_does_not_leak_into_cache(self) -> None:
        speed = mock.Mock()
        speed.snapshot.return_value = {
            "accounts": {"acct-a": {"tps": 3.0}},
            "totals": {"tps": 3.0},
        }
        context = self._split_cache_context(speed=speed)
        with (
            mock.patch(
                "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
                side_effect=self._built_state,
            ) as build,
            mock.patch(
                "a_token_monitor.dashboard.state._recent_provider_files",
                return_value=[],
            ),
        ):
            first = context.state_payload()
            first["accounts"][0]["speed"] = "tampered"
            first["accounts"][0]["name"] = "tampered"
            first["accounts"].append({"name": "extra"})
            first["traffic"] = None
            second = context.state_payload()

        self.assertEqual(build.call_count, 1)
        self.assertEqual(len(second["accounts"]), 1)
        self.assertEqual(second["accounts"][0]["name"], "acct-a")
        self.assertEqual(second["accounts"][0]["speed"], {"tps": 3.0})
        self.assertIsInstance(second["traffic"], dict)
        self.assertNotIn("speed", context.state_cache["payload"]["accounts"][0])

    def test_state_payload_force_and_ttl_rebuild(self) -> None:
        """超过 TTL 立即返回旧数据并后台重建；force 绕过缓存并清额度网络缓存。"""

        context = self._split_cache_context(speed=None)
        now = [1000.0]
        with (
            mock.patch("a_token_monitor.dashboard.handler.time", wraps=time) as clock,
            mock.patch(
                "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
                side_effect=lambda *args, **kwargs: {"sessions": []},
            ) as build,
            mock.patch(
                "a_token_monitor.dashboard.handler.clear_quota_caches"
            ) as clear,
        ):
            clock.monotonic.side_effect = lambda: now[0]
            context.state_payload()
            now[0] += _STATE_CACHE_TTL_SECONDS - 0.1
            payload = context.state_payload()
            self.assertEqual(build.call_count, 1)
            now[0] += 0.2
            context.state_payload()
            thread = context.state_refresh_thread
            self.assertIsNotNone(thread)
            assert thread is not None
            thread.join(timeout=2)
            self.assertEqual(build.call_count, 2)
            self.assertEqual(clear.call_count, 0)
            context.state_payload(force=True)
            self.assertEqual(build.call_count, 3)
            self.assertEqual(clear.call_count, 1)

        # 中文注释：mock 返回的最小 dict 也能补齐实时字段；没有速度跟踪器时是空结构。
        self.assertEqual(payload["speed"]["accounts"], {})
        self.assertIn("traffic", payload)
        self.assertIn("timezone", payload)

    def test_ttl_refresh_does_not_block_other_readers(self) -> None:
        """TTL 过期后后台重建期间，其它轮询立刻返回旧数据，且只启动一个线程。"""

        started = Event()
        release = Event()
        calls = {"n": 0}

        def fake_build(*args: object, **kwargs: object) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                return {"sessions": ["cached"]}
            started.set()
            if not release.wait(timeout=2):
                raise AssertionError("background rebuild was not released")
            return {"sessions": ["fresh"]}

        context = self._split_cache_context(speed=None)
        now = [1000.0]
        try:
            with (
                mock.patch(
                    "a_token_monitor.dashboard.handler.time", wraps=time
                ) as clock,
                mock.patch(
                    "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
                    side_effect=fake_build,
                ) as build,
            ):
                clock.monotonic.side_effect = lambda: now[0]
                first = context.state_payload()
                self.assertEqual(first["sessions"], ["cached"])
                self.assertEqual(build.call_count, 1)
                now[0] += _STATE_CACHE_TTL_SECONDS
                stale = context.state_payload()
                self.assertEqual(stale["sessions"], ["cached"])
                self.assertTrue(started.wait(timeout=2))
                first_thread = context.state_refresh_thread
                self.assertIsNotNone(first_thread)
                started_at = time.perf_counter()
                concurrent = context.state_payload()
                self.assertLess(time.perf_counter() - started_at, 0.5)
                self.assertEqual(concurrent["sessions"], ["cached"])
                self.assertIs(context.state_refresh_thread, first_thread)
                self.assertEqual(build.call_count, 2)
                release.set()
                assert first_thread is not None
                first_thread.join(timeout=2)
                self.assertFalse(first_thread.is_alive())
                self.assertEqual(build.call_count, 2)
                refreshed = context.state_payload()
                self.assertEqual(refreshed["sessions"], ["fresh"])
                self.assertEqual(build.call_count, 2)
        finally:
            release.set()

    def test_background_refresh_exception_keeps_old_cache(self) -> None:
        """后台重建抛错时仍返回旧数据，并记下日志、短暂退避。"""

        logger = mock.Mock()
        context = self._split_cache_context(speed=None, logger=logger)
        now = [1000.0]
        calls = {"n": 0}

        def fake_build(*args: object, **kwargs: object) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                return {"sessions": ["old"]}
            raise RegistryError("模拟后台重建失败")

        with (
            mock.patch("a_token_monitor.dashboard.handler.time", wraps=time) as clock,
            mock.patch(
                "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
                side_effect=fake_build,
            ),
        ):
            clock.monotonic.side_effect = lambda: now[0]
            context.state_payload()
            now[0] += _STATE_CACHE_TTL_SECONDS
            stale = context.state_payload()
            thread = context.state_refresh_thread
            self.assertIsNotNone(thread)
            assert thread is not None
            thread.join(timeout=2)
            self.assertEqual(stale["sessions"], ["old"])
            logger.exception.assert_called_with("Dashboard 后台重建状态失败")
            self.assertEqual(context.state_cache["payload"]["sessions"], ["old"])
            self.assertEqual(
                context.state_cache["expires"],
                now[0] + _STATE_REFRESH_BACKOFF_SECONDS,
            )
            again = context.state_payload()
            self.assertEqual(again["sessions"], ["old"])
            self.assertEqual(calls["n"], 2)

    def test_invalidate_state_cache_rebuilds_synchronously(self) -> None:
        """写接口打脏标记后，下一次请求同步等待重建，而不是后台刷新。"""

        started = Event()
        release = Event()
        calls = {"n": 0}

        def fake_build(*args: object, **kwargs: object) -> dict:
            calls["n"] += 1
            if calls["n"] == 1:
                return {"sessions": ["a"]}
            started.set()
            if not release.wait(timeout=2):
                raise AssertionError("sync rebuild was not released")
            return {"sessions": ["b"]}

        context = self._split_cache_context(speed=None)
        try:
            with mock.patch(
                "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
                side_effect=fake_build,
            ):
                first = context.state_payload()
                self.assertEqual(first["sessions"], ["a"])
                context.invalidate_state_cache()
                self.assertTrue(context.state_cache.get("dirty"))
                result: list[dict] = []
                worker = Thread(
                    target=lambda: result.append(context.state_payload()),
                    daemon=True,
                )
                worker.start()
                self.assertTrue(started.wait(timeout=2))
                time.sleep(0.05)
                self.assertTrue(worker.is_alive())
                self.assertIsNone(context.state_refresh_thread)
                release.set()
                worker.join(timeout=2)
                self.assertFalse(worker.is_alive())
                self.assertEqual(calls["n"], 2)
                self.assertEqual(result[0]["sessions"], ["b"])
                self.assertFalse(context.state_cache.get("dirty"))
        finally:
            release.set()

    def test_every_post_route_invalidates_state_cache(self) -> None:
        """任意写接口完成后，下一次 /api/state 都会重新构建。"""

        server = self._server()
        base_url = f"http://{server.address[0]}:{server.address[1]}"

        def fake_write(handler) -> None:
            handler._send_json(status=200, payload={"ok": True})

        try:
            with mock.patch(
                "a_token_monitor.dashboard.handler.build_multi_dashboard_state",
                wraps=build_multi_dashboard_state,
            ) as build:
                for path, route in DashboardRequestHandler._POST_ROUTES.items():
                    with self.subTest(path=path):
                        self._get(base_url, "/api/state")
                        before = build.call_count
                        self._get(base_url, "/api/state")
                        self.assertEqual(build.call_count, before)
                        with mock.patch.object(
                            DashboardRequestHandler, route, fake_write
                        ):
                            request = Request(
                                f"{base_url}{path}",
                                data=b"{}",
                                method="POST",
                                headers={"Content-Type": "application/json"},
                            )
                            with urlopen(request, timeout=5) as response:
                                self.assertEqual(response.status, 200)
                        self._get(base_url, "/api/state")
                        self.assertEqual(build.call_count, before + 1)
        finally:
            server.close()

    def test_dashboard_refresh_button_skips_state_cache(self) -> None:
        self.assertIn("loadState('/api/state?fresh=1'", _DASHBOARD_HTML)
        self.assertIn("addEventListener('click', refreshFresh)", _DASHBOARD_HTML)
        self.assertIn("window.setInterval(refresh, 5000)", _DASHBOARD_HTML)
        self.assertIn("timeoutMs: STATE_REFRESH_TIMEOUT_MS", _DASHBOARD_HTML)
        self.assertIn("{ poll: true }", _DASHBOARD_HTML)
        self.assertIn("TimeoutError", _DASHBOARD_HTML)

    def test_provider_failure_recorded_and_state_still_200(self) -> None:
        """provider 读取抛错时记为 failed，且 /api/state 本身仍返回 200。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            grok_home = root / ".grok"
            grok_home.mkdir()
            tracker = HealthTracker()
            server = self._server(
                health=tracker,
                homes={**{key: () for key in home_keys()}, "grok": (grok_home,)},
            )
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with (
                    patch_provider(
                        "grok",
                        "read_account",
                        side_effect=RuntimeError("模拟 Grok 目录损坏"),
                    ),
                    self.assertLogs("a_token_monitor.dashboard", level="ERROR"),
                ):
                    status, payload = self._get(base_url, "/api/state")
            finally:
                server.close()

        self.assertEqual(status, 200)
        self.assertEqual(tracker.component_status("provider:grok"), "failed")
        products = [item.get("product") for item in payload["accounts"]]
        self.assertNotIn("grok", products)

    def test_housekeeping_refresh_failure_degrades_state(self) -> None:
        """housekeeping.refresh 抛错时 /api/state 仍 200，磁盘摘要降级为不可用。"""

        class FailingHousekeeping:
            def latest(self) -> dict:
                return {"observed_at": None}

            def refresh(self) -> dict:
                raise OSError("模拟磁盘不可读")

        server = self._server(housekeeping=FailingHousekeeping())
        base_url = f"http://{server.address[0]}:{server.address[1]}"
        try:
            with self.assertLogs("a_token_monitor.dashboard", level="ERROR"):
                status, payload = self._get(base_url, "/api/state")
        finally:
            server.close()

        self.assertEqual(status, 200)
        self.assertFalse(payload["housekeeping"]["available"])

    def test_page_contains_health_indicator(self) -> None:
        self.assertIn('id="health-indicator"', _DASHBOARD_HTML)
        self.assertIn('id="health-detail"', _DASHBOARD_HTML)
        self.assertIn("renderHealth", _DASHBOARD_HTML)


class HistoryDashboardTests(unittest.TestCase):
    """验证历史数据管理的查询、保留期配置与清理端点。

    中文注释:retention.py 依赖的 store 方法(如 registry.count_sessions)
    由并行开发实现,这里用轻量 fake manager 验证端点行为,保留期控制
    使用真实的 RetentionController(只依赖 settings.json)。
    """

    class _FakeHistoryManager:
        """实现 HistoryDataManager 的鸭子类型接口。"""

        def __init__(self) -> None:
            self._last_cleanup: dict | None = None
            self.fail_cleanup = False

        @property
        def retention_days(self) -> dict[str, float]:
            return {"usage_days": 90.0, "session_days": 30.0, "alert_days": 14.0}

        @property
        def last_cleanup(self) -> dict | None:
            return self._last_cleanup

        def db_sizes(self) -> list[dict]:
            return [{"key": "usage-index", "label": "用量索引", "bytes": 2048}]

        def preview(self, now: float | None = None) -> dict:
            return {
                "observed_at": time.time(),
                "kinds": [
                    {
                        "kind": "usage",
                        "cutoff": 1000.0,
                        "rows_to_delete": 3,
                        "total_rows": 10,
                        "db_bytes": 2048,
                        "estimated_free_bytes": 600,
                    }
                ],
                "dbs": self.db_sizes(),
                "estimated_free_bytes": 600,
            }

        def cleanup(self, now: float | None = None) -> dict:
            result: dict = {
                "observed_at": time.time(),
                "deleted": {"usage": 3, "sessions": 1, "alerts": 0},
                "freed_bytes": 700,
                "vacuumed": ["usage"],
                "vacuum_skipped": [],
                "errors": [],
            }
            if self.fail_cleanup:
                result["errors"] = ["用量索引删除失败: 模拟磁盘错误"]
                self._last_cleanup = result
                raise RetentionError("用量索引删除失败: 模拟磁盘错误")
            self._last_cleanup = result
            return result

    def _server(
        self,
        root: Path,
        *,
        manager: "_FakeHistoryManager | None" = None,
        with_controller: bool = True,
    ) -> tuple[DashboardServer, "_FakeHistoryManager | None", RetentionController | None]:
        """启动带 fake manager 和真实保留期控制器的回环 Dashboard。"""

        controller = (
            RetentionController(
                state_dir=root / "state",
                cli_values={
                    "usage_days": 90.0,
                    "session_days": 30.0,
                    "alert_days": 14.0,
                },
            )
            if with_controller
            else None
        )
        server = DashboardServer(
            registries={},
            config=DashboardConfig(port=0),
            homes={
                "grok": (),
                "kimi": (),
                "dsh": (),
                "commandcode": (),
                "claude": (),
                "opencode": (),
                "cursor": (),
                "gemini": (),
                "qwen": (),
                "aider": (),
            },
            history=manager,
            retention=controller,
        )
        server.start()
        return server, manager, controller

    @staticmethod
    def _get(base_url: str, path: str) -> tuple[int, dict]:
        try:
            with urlopen(f"{base_url}{path}", timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    @staticmethod
    def _post(base_url: str, path: str, payload: object) -> tuple[int, dict]:
        request = Request(
            f"{base_url}{path}",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urlopen(request, timeout=5) as response:
                return response.status, json.load(response)
        except HTTPError as error:
            return error.code, json.loads(error.read().decode("utf-8"))

    def test_get_without_manager_reports_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=None)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._get(base_url, "/api/history")
                head_request = Request(f"{base_url}/api/history", method="HEAD")
                with urlopen(head_request, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"")
            finally:
                server.close()

        self.assertEqual(status, 200)
        self.assertFalse(payload["available"])
        self.assertIn("updated_at", payload)

    def test_get_returns_shape(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            manager = self._FakeHistoryManager()
            server, _, _ = self._server(root, manager=manager)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._get(base_url, "/api/history")
            finally:
                server.close()

        self.assertEqual(status, 200)
        self.assertTrue(payload["available"])
        self.assertEqual(
            payload["retention_days"],
            {"usage_days": 90.0, "session_days": 30.0, "alert_days": 14.0},
        )
        self.assertEqual(payload["dbs"][0]["key"], "usage-index")
        self.assertIsNone(payload["last_cleanup"])
        self.assertNotIn("preview", payload)
        retention = payload["retention"]
        self.assertEqual(retention["usage_days"]["value"], 90.0)
        self.assertEqual(retention["usage_days"]["source"], "cli")
        self.assertIsNone(retention["usage_days"]["override"])
        self.assertEqual(retention["session_days"]["source"], "cli")

    def test_get_with_preview(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=self._FakeHistoryManager())
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._get(base_url, "/api/history?preview=1")
            finally:
                server.close()

        self.assertEqual(status, 200)
        preview = payload["preview"]
        self.assertEqual(preview["kinds"][0]["kind"], "usage")
        self.assertEqual(preview["kinds"][0]["rows_to_delete"], 3)
        self.assertEqual(preview["estimated_free_bytes"], 600)

    def test_cleanup_requires_confirm(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=self._FakeHistoryManager())
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    base_url, "/api/history", {"action": "cleanup"}
                )
            finally:
                server.close()

        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "invalid_history_action")

    def test_cleanup_success(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            manager = self._FakeHistoryManager()
            server, _, _ = self._server(root, manager=manager)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    base_url,
                    "/api/history",
                    {"action": "cleanup", "confirm": True},
                )
                get_status, state = self._get(base_url, "/api/history")
            finally:
                server.close()

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["result"]["deleted"]["usage"], 3)
        self.assertEqual(payload["result"]["freed_bytes"], 700)
        self.assertEqual(get_status, 200)
        self.assertIsNotNone(state["last_cleanup"])
        self.assertEqual(state["last_cleanup"]["deleted"]["sessions"], 1)

    def test_cleanup_partial_failure_returns_500(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            manager = self._FakeHistoryManager()
            manager.fail_cleanup = True
            server, _, _ = self._server(root, manager=manager)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    base_url,
                    "/api/history",
                    {"action": "cleanup", "confirm": True},
                )
            finally:
                server.close()

        self.assertEqual(status, 500)
        self.assertEqual(payload["error"], "history_cleanup_failed")
        self.assertIn("模拟磁盘错误", payload["message"])
        self.assertEqual(payload["result"]["deleted"]["usage"], 3)
        self.assertEqual(payload["result"]["errors"], ["用量索引删除失败: 模拟磁盘错误"])

    def test_set_retention_persists_override(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=self._FakeHistoryManager())
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    base_url,
                    "/api/history",
                    {"action": "set-retention", "usage_days": 45, "session_days": 10},
                )
            finally:
                server.close()
            reloaded = RetentionController(
                state_dir=root / "state",
                cli_values={
                    "usage_days": 90.0,
                    "session_days": 30.0,
                    "alert_days": 14.0,
                },
            ).effective()

        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["retention"]["usage_days"]["value"], 45)
        self.assertEqual(payload["retention"]["usage_days"]["source"], "web")
        self.assertEqual(payload["retention"]["session_days"]["value"], 10)
        # 中文注释:配置已落盘,新控制器能读到同样的覆盖。
        self.assertEqual(
            reloaded, {"usage_days": 45.0, "session_days": 10.0, "alert_days": 14.0}
        )

    def test_set_alert_retention_is_editable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=self._FakeHistoryManager())
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    base_url,
                    "/api/history",
                    {"action": "set-retention", "alert_days": 7},
                )
            finally:
                server.close()

        self.assertEqual(status, 200)
        self.assertEqual(payload["retention"]["alert_days"]["value"], 7)
        self.assertEqual(payload["retention"]["alert_days"]["source"], "web")
        self.assertEqual(payload["retention"]["usage_days"]["source"], "cli")

    def test_set_retention_rejects_invalid_values(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=self._FakeHistoryManager())
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                missing_status, missing = self._post(
                    base_url, "/api/history", {"action": "set-retention"}
                )
                bad_type_status, bad_type = self._post(
                    base_url,
                    "/api/history",
                    {"action": "set-retention", "usage_days": "abc"},
                )
                bad_range_status, bad_range = self._post(
                    base_url,
                    "/api/history",
                    {"action": "set-retention", "session_days": -5},
                )
            finally:
                server.close()

        for status in (missing_status, bad_type_status, bad_range_status):
            self.assertEqual(status, 400)
        for payload in (missing, bad_type, bad_range):
            self.assertEqual(payload["error"], "invalid_retention")

    def test_reset_retention(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=self._FakeHistoryManager())
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                self._post(
                    base_url,
                    "/api/history",
                    {"action": "set-retention", "usage_days": 45},
                )
                no_confirm_status, no_confirm = self._post(
                    base_url, "/api/history", {"action": "reset-retention"}
                )
                status, payload = self._post(
                    base_url,
                    "/api/history",
                    {"action": "reset-retention", "confirm": True},
                )
            finally:
                server.close()

        self.assertEqual(no_confirm_status, 400)
        self.assertEqual(no_confirm["error"], "invalid_history_action")
        self.assertEqual(status, 200)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["retention"]["usage_days"]["value"], 90.0)
        self.assertEqual(payload["retention"]["usage_days"]["source"], "cli")

    def test_set_retention_without_controller_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(
                root,
                manager=self._FakeHistoryManager(),
                with_controller=False,
            )
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    base_url,
                    "/api/history",
                    {"action": "set-retention", "usage_days": 45},
                )
            finally:
                server.close()

        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "retention_unavailable")

    def test_post_without_manager_returns_503(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=None)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    base_url,
                    "/api/history",
                    {"action": "cleanup", "confirm": True},
                )
            finally:
                server.close()

        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "history_unavailable")

    def test_early_error_still_drains_the_request_body(self) -> None:
        """提前返回（无 manager 的 503）也要先读完 body。

        中文注释：服务端没读完就关闭连接时，Windows 客户端拿到的是 WinError 10053
        （连接中止）而不是响应，所以这里用带 body 的请求验证响应可读。
        """

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=None)
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    base_url,
                    "/api/history",
                    {"action": "cleanup", "confirm": True, "padding": "x" * 32768},
                )
            finally:
                server.close()

        self.assertEqual(status, 503)
        self.assertEqual(payload["error"], "history_unavailable")

        # 超过正文上限的请求（有 manager 时会走校验分支）同样先被读完再回 400。
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=self._FakeHistoryManager())
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                oversized = self._post(
                    base_url,
                    "/api/history",
                    {"action": "cleanup", "confirm": True, "padding": "x" * 131072},
                )
            finally:
                server.close()

        self.assertEqual(oversized[0], 400)
        self.assertEqual(oversized[1]["error"], "invalid_history_action")

    def test_unknown_action_returns_400(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server, _, _ = self._server(root, manager=self._FakeHistoryManager())
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                status, payload = self._post(
                    base_url, "/api/history", {"action": "explode"}
                )
            finally:
                server.close()

        self.assertEqual(status, 400)
        self.assertEqual(payload["error"], "invalid_history_action")

    def test_settings_page_contains_redact_interception_timeline(self) -> None:
        self.assertIn('id="redact-settings"', _SETTINGS_HTML)
        self.assertIn("拦截记录", _SETTINGS_HTML)
        self.assertIn("拦下的敏感数据", _SETTINGS_HTML)
        self.assertIn("redactTimeline", _SETTINGS_HTML)
        self.assertIn("redact-stats", _SETTINGS_HTML)
        # 设置页从 /api/redact 的 stats / events 字段取数。
        self.assertIn("payload.stats", _SETTINGS_HTML)
        self.assertIn("payload.events", _SETTINGS_HTML)

    def test_settings_page_contains_history_section(self) -> None:
        self.assertIn('id="history-settings"', _SETTINGS_HTML)
        self.assertIn('id="history-content"', _SETTINGS_HTML)
        self.assertIn('id="history-preview-content"', _SETTINGS_HTML)
        self.assertIn("refreshHistory", _SETTINGS_HTML)
        self.assertIn("/api/history", _SETTINGS_HTML)
        self.assertIn('data-history-days="alert_days"', _SETTINGS_HTML)
        self.assertNotIn("只读，由运行配置决定", _SETTINGS_HTML)
        # 主页不出现历史数据设置区块。
        self.assertNotIn('id="history-settings"', _DASHBOARD_HTML)
        self.assertNotIn("/api/history", _DASHBOARD_HTML)


class QuotaTodaySegmentTests(unittest.TestCase):
    """验证「今日消耗」额度段的 API 字段、持久化接线和前端渲染。"""

    # 中文注释：让 5 小时窗口起点落在昨天，才能验证历史 10% 与今日 12% 的分段。
    NOW = local_day_start(1_800_000_000.0) + 3600.0
    RESETS_AT = NOW + 3600.0

    def snapshot(self, observed_at: float, used_percent: float = 22.0) -> QuotaSnapshot:
        return QuotaSnapshot(
            observed_at=observed_at,
            windows=(
                QuotaWindow(
                    limit_id="codex",
                    name="primary",
                    used_percent=used_percent,
                    window_minutes=300.0,
                    resets_at=self.RESETS_AT,
                ),
            ),
        )

    def baseline(
        self,
        used_percent: float = 10.0,
        *,
        high_water_percent: float | None = None,
        carried_percent: float = 0.0,
        resets_at: float | None = None,
    ) -> QuotaDayBaseline:
        return QuotaDayBaseline(
            day_key=local_day_key(self.NOW),
            used_percent=used_percent,
            resets_at=self.RESETS_AT if resets_at is None else resets_at,
            observed_at=self.NOW - 600.0,
            high_water_percent=(
                used_percent if high_water_percent is None else high_water_percent
            ),
            carried_percent=carried_percent,
        )

    def test_quota_summary_exposes_today_segment(self) -> None:
        summary = _quota_summary(
            self.snapshot(self.NOW),
            {("codex", "primary"): self.baseline(high_water_percent=22.0)},
            self.NOW,
        )

        self.assertIsNotNone(summary)
        window = summary["windows"][0]
        self.assertEqual(window["day_start_used_percent"], 10.0)
        self.assertEqual(window["today_used_percent"], 12.0)

    def test_quota_summary_hides_today_segment_outside_the_local_day(self) -> None:
        summary = _quota_summary(
            self.snapshot(self.NOW),
            {("codex", "primary"): self.baseline()},
            self.NOW + 86400.0,
        )

        self.assertIsNotNone(summary)
        window = summary["windows"][0]
        self.assertIsNone(window["day_start_used_percent"])
        self.assertIsNone(window["today_used_percent"])

    def test_quota_summary_keeps_today_when_reset_time_differs(self) -> None:
        summary = _quota_summary(
            self.snapshot(self.NOW),
            {
                ("codex", "primary"): self.baseline(
                    0.0,
                    high_water_percent=4.0,
                    carried_percent=12.0,
                    resets_at=self.RESETS_AT - 3600.0,
                )
            },
            self.NOW,
        )

        self.assertIsNotNone(summary)
        window = summary["windows"][0]
        self.assertEqual(window["day_start_used_percent"], 0.0)
        self.assertEqual(window["today_used_percent"], 16.0)

    def test_quota_summary_without_baseline_keeps_the_single_bar(self) -> None:
        summary = _quota_summary(self.snapshot(self.NOW))

        self.assertIsNotNone(summary)
        window = summary["windows"][0]
        self.assertIsNone(window["day_start_used_percent"])
        self.assertIsNone(window["today_used_percent"])

    def test_quota_summary_clips_today_consumption(self) -> None:
        cases = (
            (0.0, 20.0, 90.0, 100.0),
            (30.0, 30.0, 0.0, 0.0),
            (0.0, 4.0, 12.0, 16.0),
        )
        for start, high_water, carried, expected in cases:
            with self.subTest(start=start, high_water=high_water, carried=carried):
                summary = _quota_summary(
                    self.snapshot(self.NOW, used_percent=50.0),
                    {
                        ("codex", "primary"): self.baseline(
                            start,
                            high_water_percent=high_water,
                            carried_percent=carried,
                        )
                    },
                    self.NOW,
                )
                self.assertEqual(
                    summary["windows"][0]["today_used_percent"], expected
                )

    def test_build_dashboard_state_reads_the_persisted_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.save_quota(self.snapshot(self.NOW - 3600.0, used_percent=10.0))
            registry.save_quota(self.snapshot(self.NOW, used_percent=22.0))
            with mock.patch.object(
                dashboard_state.time,
                "time",
                return_value=self.NOW + 60.0,
            ):
                state = dashboard_state.build_dashboard_state(registry)

        window = state["quota"]["windows"][0]
        self.assertEqual(window["day_start_used_percent"], 10.0)
        self.assertEqual(window["today_used_percent"], 12.0)

    def test_build_dashboard_state_omits_expired_finished_sessions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            now = time.time()
            for thread_id, status, age in (
                ("running", SessionStatus.RUNNING, 0.0),
                ("expired", SessionStatus.COMPLETED, 2 * 24 * 3600.0),
            ):
                registry.upsert_session(
                    TrackedSession(
                        thread_id=thread_id,
                        session_id=thread_id,
                        jsonl_path="/tmp/session.jsonl",
                        cwd="/tmp",
                        source="cli",
                        status=status,
                        confidence=DetectionConfidence.PERSISTED,
                        first_seen_at=now - age,
                        last_seen_at=now - age,
                    )
                )

            with mock.patch.object(
                registry, "list_sessions", side_effect=AssertionError("full read")
            ):
                state = dashboard_state.build_dashboard_state(registry)

        self.assertEqual(
            [item["thread_id"] for item in state["sessions"]], ["running"]
        )
        self.assertEqual(state["counts"]["running"], 1)
        self.assertEqual(state["counts"]["active"], 1)
        self.assertEqual(state["counts"]["recent"], 0)
        self.assertNotIn("completed", state["counts"])

    def test_today_segment_survives_rebuild_and_stale_lower_snapshot(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            registry = MultiSessionRegistry(Path(temporary_directory) / "state")
            registry.save_quota(self.snapshot(self.NOW - 3600.0, used_percent=10.0))
            registry.save_quota(self.snapshot(self.NOW, used_percent=22.0))
            with mock.patch.object(
                dashboard_state.time, "time", return_value=self.NOW + 60.0
            ):
                first = dashboard_state.build_dashboard_state(registry)
                second = dashboard_state.build_dashboard_state(registry)
            registry.save_quota(self.snapshot(self.NOW - 1800.0, used_percent=8.0))
            with mock.patch.object(
                dashboard_state.time, "time", return_value=self.NOW + 120.0
            ):
                third = dashboard_state.build_dashboard_state(registry)

        first_today = first["quota"]["windows"][0]["today_used_percent"]
        second_today = second["quota"]["windows"][0]["today_used_percent"]
        third_today = third["quota"]["windows"][0]["today_used_percent"]
        self.assertGreater(first_today, 0.0)
        self.assertEqual(second_today, first_today)
        self.assertEqual(third_today, first_today)

    def test_provider_growth_exposes_today_segment(self) -> None:
        """所有有额度的 provider 都接入同一套每日基线。"""

        for provider in ("claude", "commandcode", "grok", "kimi", "dsh"):
            with (
                self.subTest(provider=provider),
                tempfile.TemporaryDirectory() as tmp,
            ):
                root = Path(tmp)
                home = root / provider
                home.mkdir()
                store = ProviderQuotaBaselineStore(root / "state")
                account = mock.Mock(
                    account_key=f"{provider}:test-account",
                    account_id="test-account",
                    display_name="Example account",
                    profile_name=provider,
                )
                with (
                    patch_provider(
                        provider, "read_account", return_value=account
                    ),
                    patch_provider(
                        provider,
                        "read_quota",
                        side_effect=(
                            self.snapshot(self.NOW - 60.0, 10.0),
                            self.snapshot(self.NOW, 22.0),
                        ),
                    ),
                    patch_provider(
                        provider, "active_sessions", return_value=()
                    ),
                    mock.patch.object(
                        dashboard_state.time, "time", return_value=self.NOW
                    ),
                ):
                    first = build_multi_dashboard_state(
                        {}, homes={provider: (home,)}, quota_baselines=store
                    )
                    second = build_multi_dashboard_state(
                        {}, homes={provider: (home,)}, quota_baselines=store
                    )
                self.assertEqual(
                    first["accounts"][0]["quota"]["windows"][0][
                        "today_used_percent"
                    ],
                    0.0,
                )
                window = second["accounts"][0]["quota"]["windows"][0]
                self.assertEqual(window["day_start_used_percent"], 10.0)
                self.assertEqual(window["today_used_percent"], 12.0)

    def test_provider_without_baselines_or_with_store_failure_keeps_quota(
        self,
    ) -> None:
        """未启用或存储故障时保留账号和当前额度。"""

        for broken in (False, True):
            with (
                self.subTest(broken=broken),
                tempfile.TemporaryDirectory() as tmp,
            ):
                home = Path(tmp)
                store = (
                    mock.Mock(spec=ProviderQuotaBaselineStore)
                    if broken
                    else None
                )
                if store is not None:
                    store.observe.side_effect = ProviderQuotaBaselineError(
                        "模拟不可用"
                    )
                account = mock.Mock(
                    account_key="claude:test-account",
                    account_id="test-account",
                    display_name="Example account",
                    profile_name="claude",
                )
                with (
                    patch_provider(
                        "claude", "read_account", return_value=account
                    ),
                    patch_provider(
                        "claude",
                        "read_quota",
                        return_value=self.snapshot(self.NOW),
                    ),
                    patch_provider(
                        "claude", "active_sessions", return_value=()
                    ),
                ):
                    if broken:
                        with self.assertLogs(
                            "a_token_monitor.dashboard.state", "WARNING"
                        ):
                            state = build_multi_dashboard_state(
                                {},
                                homes={"claude": (home,)},
                                quota_baselines=store,
                            )
                    else:
                        state = build_multi_dashboard_state(
                            {}, homes={"claude": (home,)}
                        )
                window = state["accounts"][0]["quota"]["windows"][0]
                self.assertEqual(window["used_percent"], 22.0)
                self.assertIsNone(window["today_used_percent"])

    def test_server_passes_provider_store_to_state_endpoint(self) -> None:
        """真实 HTTP 请求验证 server、handler 到状态构建的完整接线。"""

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            home = root / "claude"
            home.mkdir()
            homes = {key: () for key in home_keys()}
            homes["claude"] = (home,)
            account = mock.Mock(
                account_key="claude:test-account",
                account_id="test-account",
                display_name="Example account",
                profile_name="claude",
            )
            with (
                patch_provider("claude", "read_account", return_value=account),
                patch_provider(
                    "claude",
                    "read_quota",
                    side_effect=(
                        self.snapshot(self.NOW - 60.0, 10.0),
                        self.snapshot(self.NOW, 22.0),
                    ),
                ),
                patch_provider("claude", "active_sessions", return_value=()),
                mock.patch.object(
                    dashboard_state.time, "time", return_value=self.NOW
                ),
                DashboardServer(
                    config=DashboardConfig(port=0, update_check=False),
                    homes=homes,
                    state_dir=root / "state",
                ) as server,
            ):
                host, port = server.address
                url = f"http://{host}:{port}/api/state?refresh=1"
                with urlopen(url, timeout=5) as response:
                    json.load(response)
                with urlopen(url, timeout=5) as response:
                    state = json.load(response)
            window = state["accounts"][0]["quota"]["windows"][0]
            self.assertEqual(window["today_used_percent"], 12.0)

    def test_server_baseline_initialization_failure_is_nonfatal(self) -> None:
        """初始化失败时服务可继续使用，且不启用今日段存储。"""

        with (
            tempfile.TemporaryDirectory() as tmp,
            mock.patch(
                "a_token_monitor.dashboard.server.ProviderQuotaBaselineStore",
                side_effect=ProviderQuotaBaselineError("模拟不可用"),
            ),
            self.assertLogs("a_token_monitor.dashboard.server", "WARNING"),
        ):
            server = DashboardServer(
                config=DashboardConfig(update_check=False),
                homes={key: () for key in home_keys()},
                state_dir=Path(tmp),
            )
            try:
                self.assertIsNone(server.quota_baselines)
            finally:
                server.close()

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证今日额度段")
    def test_quota_today_segment_js_clips_invalid_ranges(self) -> None:
        helper = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index(
                "  const quotaTodaySegment ="
            ): _DASHBOARD_HTML.index("  const quotaPercentText =")
        ]
        script = (
            f"{helper}\n"
            "const cases = [\n"
            "  {used_percent: 22, today_used_percent: 12},\n"
            "  {used_percent: 22},\n"
            "  {used_percent: 22, today_used_percent: 0},\n"
            "  {used_percent: 120, today_used_percent: 130},\n"
            "  {used_percent: 22, today_used_percent: 30},\n"
            "  {used_percent: 22, today_used_percent: 0.04},\n"
            "  {used_percent: null, today_used_percent: 5},\n"
            "  {used_percent: 22, today_used_percent: 'x'},\n"
            "  {used_percent: 5, today_used_percent: 5},\n"
            "  {used_percent: -5, today_used_percent: 5},\n"
            "  {used_percent: 22, today_used_percent: -5},\n"
            "  {used_percent: Infinity, today_used_percent: 5},\n"
            "  {used_percent: 22, today_used_percent: NaN},\n"
            "  {used_percent: 0, today_used_percent: 16},\n"
            "];\n"
            "console.log(JSON.stringify(cases.map(quotaTodaySegment)));\n"
        )
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            [
                {"used": 22, "today": 12, "drawn": 12, "start": 10},
                None,
                None,
                {"used": 100, "today": 100, "drawn": 100, "start": 0},
                {"used": 22, "today": 30, "drawn": 22, "start": 0},
                None,
                None,
                None,
                {"used": 5, "today": 5, "drawn": 5, "start": 0},
                None,
                None,
                None,
                None,
                {"used": 0, "today": 16, "drawn": 0, "start": 0},
            ],
        )

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证今日额度段渲染")
    def test_render_quota_row_overlays_the_today_segment(self) -> None:
        # 中文注释：执行真实格式化函数与渲染器，同时检查中文、英文的今日角标。
        renderer = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const statusNames ="):
            _DASHBOARD_HTML.index("  const renderQuotaRows =")
        ]
        script = (
            f"{renderer}\n"
            "const withToday = renderQuotaRow('five_hours', '5 小时', "
            "[{used_percent: 22, today_used_percent: 12, resets_at: 1}]);\n"
            "const withoutToday = renderQuotaRow('five_hours', '5 小时', "
            "[{used_percent: 22, resets_at: 1}]);\n"
            "const absent = renderQuotaRow('month', '月', []);\n"
            "const carried = renderQuotaRow('five_hours', '5 小时', "
            "[{used_percent: 4, today_used_percent: 16, resets_at: 1}]);\n"
            "console.log(JSON.stringify([withToday, withoutToday, absent, carried]));\n"
        )
        for language, today_label in (("zh", "今日 +"), ("en", "Today +")):
            with self.subTest(language=language):
                result = subprocess.run(
                    [shutil.which("node"), "-e", substitute(script, language)],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                with_today, without_today, absent, carried = json.loads(result.stdout)
                self.assertIn('style="width:22%"', with_today)
                self.assertIn('class="today" style="left:10%;width:12%"', with_today)
                self.assertIn(f"{today_label}12.0%", with_today)
                self.assertIn('style="width:4%"', carried)
                self.assertIn('class="today" style="left:0%;width:4%"', carried)
                self.assertIn(f"{today_label}16.0%", carried)
                self.assertLess(
                    with_today.index("width:22%"), with_today.index('class="today"')
                )
                extra_at = with_today.index('class="quota-row-extra"')
                meta_at = with_today.index('class="quota-row-meta"')
                today_at = with_today.index("quota-today")
                self.assertLess(meta_at, extra_at)
                self.assertLess(extra_at, today_at)
                self.assertNotIn(
                    "quota-today",
                    with_today[meta_at:extra_at],
                )
                self.assertNotIn(today_label, with_today[meta_at:extra_at])
                self.assertNotIn('class="today"', without_today)
                self.assertNotIn(today_label, without_today)
                self.assertIn('style="width:22%"', without_today)
                self.assertIn('class="quota-row-extra"', without_today)
                self.assertIn('class="quota-row-extra"', absent)
                self.assertIn('class="quota-row-meta"', absent)

    def test_quota_today_css_overlays_without_changing_the_base_level(self) -> None:
        css = _BASE_CSS + _DASHBOARD_CSS

        self.assertIn(".quota-bar { grid-area: bar; position: relative; }", css)
        self.assertIn(".quota-bar > .today", css)
        self.assertIn("background: var(--blue);", css)
        self.assertIn(".quota-today", css)
        self.assertIn("border: 1px solid var(--blue-border);", css)
        self.assertIn("color: var(--blue-text);", css)


class PromptSearchDashboardTests(unittest.TestCase):
    """提问检索页、HEAD，以及内容开关关闭时不返回原文。"""

    def _empty_homes(self) -> dict[str, tuple[Path, ...]]:
        return {
            "grok": (),
            "kimi": (),
            "dsh": (),
            "commandcode": (),
            "claude": (),
            "opencode": (),
            "cursor": (),
            "gemini": (),
            "qwen": (),
            "aider": (),
        }

    def test_prompt_page_and_disabled_search_hide_questions(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0, alert_context_content=False),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(base + "/prompts", timeout=2) as response:
                    page = response.read().decode("utf-8")
                self.assertEqual(response.status, 200)
                self.assertIn('id="prompt-search"', page)
                with urlopen(base + "/prompt-search", timeout=2) as response:
                    alias = response.read().decode("utf-8")
                self.assertIn('id="prompt-search"', alias)
                with urlopen(
                    base + "/api/prompts/search?q=%E9%85%8D%E9%A2%9D%E7%9C%8B%E6%9D%BF",
                    timeout=2,
                ) as response:
                    payload = json.loads(response.read().decode("utf-8"))
                self.assertFalse(payload["available"])
                self.assertEqual(payload["reason"], "content_disabled")
                self.assertEqual(payload["results"], [])
                self.assertIsNone(payload["indexing"])
                encoded = json.dumps(payload, ensure_ascii=False)
                self.assertNotIn("配额看板", encoded)
                self.assertNotIn("excerpt", encoded)
                head = Request(base + "/api/prompts/search", method="HEAD")
                with urlopen(head, timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"")
            finally:
                server.close()
            self.assertFalse((root / "state" / "prompts.sqlite3").exists())

    def test_enabled_search_returns_indexed_question_without_raw_field(self) -> None:
        from a_token_monitor.alert_context import AlertContextRoots
        from a_token_monitor.local_time import to_local
        from a_token_monitor.prompts import PromptIndexer

        now = time.time()
        stamp = to_local(now - 5)
        session_id = "019ed409-4ff8-7083-98a5-2502125735ce"
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            codex = root / "codex"
            path = (
                codex
                / stamp.strftime("%Y")
                / stamp.strftime("%m")
                / stamp.strftime("%d")
                / (
                    "rollout-"
                    + stamp.strftime("%Y-%m-%dT%H-%M-%S")
                    + f"-{session_id}.jsonl"
                )
            )
            path.parent.mkdir(parents=True)
            when = datetime.fromtimestamp(now - 5, timezone.utc).isoformat()
            when = when.replace("+00:00", "Z")
            path.write_text(
                "\n".join(
                    json.dumps(line, ensure_ascii=False)
                    for line in (
                        {
                            "timestamp": when,
                            "type": "session_meta",
                            "payload": {
                                "id": session_id,
                                "cwd": "/home/dev/codex-app",
                            },
                        },
                        {
                            "timestamp": when,
                            "type": "event_msg",
                            "payload": {
                                "type": "user_message",
                                "message": "请打开配额看板",
                            },
                        },
                    )
                )
                + "\n",
                encoding="utf-8",
            )
            os.utime(path, (now, now))
            indexer = PromptIndexer(
                root / "prompts.sqlite3",
                AlertContextRoots(codex_sessions=(codex,)),
            )
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(
                    host="127.0.0.1",
                    port=0,
                    alert_context_content=True,
                ),
                homes=self._empty_homes(),
                prompt_indexer=indexer,
            )
            server.start()
            base = f"http://{server.address[0]}:{server.address[1]}"
            try:
                payload = {"results": []}
                deadline = time.time() + 8
                while time.time() < deadline:
                    with urlopen(
                        base + "/api/prompts/search?q=%E9%85%8D%E9%A2%9D%E7%9C%8B%E6%9D%BF",
                        timeout=2,
                    ) as response:
                        payload = json.loads(response.read().decode("utf-8"))
                    if payload.get("results"):
                        break
                    time.sleep(0.05)
                self.assertTrue(payload["available"])
                self.assertEqual(payload["total"], 1)
                item = payload["results"][0]
                self.assertEqual(item["product"], "codex")
                self.assertEqual(item["session_id"], session_id)
                self.assertEqual(item["cwd"], "/home/dev/codex-app")
                self.assertIn("配额看板", item["excerpt"])
                self.assertNotIn("text", item)
                head = Request(base + "/api/prompts/search", method="HEAD")
                with urlopen(head, timeout=2) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"")
            finally:
                server.close()

    def test_settings_page_has_content_access_section(self) -> None:
        """设置页有内容开关区块、侧栏锚点和 API 调用。"""

        self.assertIn('id="content-settings"', _SETTINGS_HTML)
        self.assertIn('href="#content-settings"', _SETTINGS_HTML)
        self.assertIn('id="content-access-content"', _SETTINGS_HTML)
        self.assertIn("/api/content-access", _SETTINGS_HTML)
        self.assertIn("refreshContentAccess", _SETTINGS_HTML)
        self.assertIn("mutateContentAccess", _SETTINGS_HTML)
        self.assertNotIn('id="content-settings"', _DASHBOARD_HTML)

    def test_prompt_search_empty_state_links_to_settings(self) -> None:
        self.assertIn("/settings#content-settings", _DASHBOARD_HTML)
        self.assertIn("可到设置页打开", _DASHBOARD_HTML)


class BankedResetDashboardTests(unittest.TestCase):
    """重置卡 GET/POST 接口和 state 挂载的测试。"""

    def _empty_homes(self) -> dict[str, tuple[Path, ...]]:
        return {
            "grok": (),
            "kimi": (),
            "dsh": (),
            "commandcode": (),
            "claude": (),
            "opencode": (),
            "cursor": (),
            "gemini": (),
            "qwen": (),
            "aider": (),
        }

    @staticmethod
    def _post(url: str, payload: object):
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return urlopen(request, timeout=5)

    def test_get_and_post_endpoints_work(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "monitor")
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type="plus",
                    source="app-server",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=10,
                            window_minutes=300,
                            resets_at=200,
                        ),
                    ),
                )
            )
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/banked-resets", timeout=5) as response:
                    payload = json.load(response)
                self.assertTrue(payload["available"])
                self.assertTrue(payload["writable"])
                self.assertEqual(len(payload["accounts"]), 1)
                account = payload["accounts"][0]
                self.assertEqual(account["items"], [])

                with self._post(
                    f"{base_url}/api/banked-resets",
                    {
                        "action": "add",
                        "product": account["product"],
                        "account_key": account["account_key"],
                        "expires_at": "2026-12-10",
                        "note": "测试重置卡",
                    },
                ) as response:
                    added = json.load(response)
                self.assertTrue(added["ok"])
                item = added["accounts"][0]["items"][0]
                self.assertEqual(item["expires_at"], "2026-12-10")
                self.assertEqual(item["note"], "测试重置卡")

                with urlopen(f"{base_url}/api/state?refresh=1", timeout=5) as response:
                    state = json.load(response)
                state_account = state["accounts"][0]
                self.assertIn("banked_resets", state_account)
                self.assertEqual(state_account["banked_resets"]["count"], 1)

                with self._post(
                    f"{base_url}/api/banked-resets",
                    {
                        "action": "remove",
                        "product": account["product"],
                        "account_key": account["account_key"],
                        "id": item["id"],
                    },
                ) as response:
                    removed = json.load(response)
                self.assertTrue(removed["ok"])
                self.assertEqual(removed["accounts"][0]["items"], [])

                head = Request(f"{base_url}/api/banked-resets", method="HEAD")
                with urlopen(head, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"")
            finally:
                server.close()

    def test_add_with_minute_precision_round_trips(self) -> None:
        """带分钟的过期时间能保存，并原样读回。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "monitor")
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type="plus",
                    source="app-server",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=10,
                            window_minutes=300,
                            resets_at=200,
                        ),
                    ),
                )
            )
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/banked-resets", timeout=5) as response:
                    listed = json.load(response)
                account = listed["accounts"][0]
                with self._post(
                    f"{base_url}/api/banked-resets",
                    {
                        "action": "add",
                        "product": account["product"],
                        "account_key": account["account_key"],
                        "expires_at": "2026-12-10T09:15",
                        "note": "分钟级",
                    },
                ) as response:
                    added = json.load(response)
                self.assertTrue(added["ok"])
                self.assertEqual(
                    added["accounts"][0]["items"][0]["expires_at"],
                    "2026-12-10T09:15",
                )

                with urlopen(f"{base_url}/api/state?refresh=1", timeout=5) as response:
                    state = json.load(response)
                state_account = state["accounts"][0]
                self.assertEqual(
                    state_account["banked_reset_items"][0]["expires_at"],
                    "2026-12-10T09:15",
                )
                self.assertEqual(
                    state_account["banked_resets"]["nearest_expires_at"],
                    "2026-12-10T09:15",
                )
                self.assertEqual(state_account["banked_resets"]["count"], 1)
            finally:
                server.close()

    def test_read_only_mode_rejects_post_with_403(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temporary_directory,
            mock.patch(
                "a_token_monitor.dashboard.server.dashboard_writable",
                return_value=False,
            ),
        ):
            root = Path(temporary_directory)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/banked-resets", timeout=5) as response:
                    payload = json.load(response)
                self.assertFalse(payload["writable"])
                with self.assertRaises(HTTPError) as context:
                    self._post(
                        f"{base_url}/api/banked-resets",
                        {
                            "action": "add",
                            "product": "codex",
                            "account_key": "account-1",
                            "expires_at": "2026-12-10",
                        },
                    )
                self.assertEqual(context.exception.code, 403)
            finally:
                server.close()

    def test_without_state_dir_reports_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/banked-resets", timeout=5) as response:
                    payload = json.load(response)
                self.assertFalse(payload["available"])
                with self.assertRaises(HTTPError) as context:
                    self._post(
                        f"{base_url}/api/banked-resets",
                        {
                            "action": "add",
                            "product": "codex",
                            "account_key": "account-1",
                            "expires_at": "2026-12-10",
                        },
                    )
                self.assertEqual(context.exception.code, 503)
            finally:
                server.close()

    def test_post_add_is_visible_on_next_state_without_force_refresh(self) -> None:
        """新增成功后立刻 GET /api/state（不带 refresh）就能看到新摘要。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "monitor")
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type="plus",
                    source="app-server",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=10,
                            window_minutes=300,
                            resets_at=200,
                        ),
                    ),
                )
            )
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    before = json.load(response)
                self.assertTrue(before["banked_resets_writable"])
                self.assertEqual(before["accounts"][0]["banked_resets"]["count"], 0)

                with urlopen(f"{base_url}/api/banked-resets", timeout=5) as response:
                    listed = json.load(response)
                account = listed["accounts"][0]
                with self._post(
                    f"{base_url}/api/banked-resets",
                    {
                        "action": "add",
                        "product": account["product"],
                        "account_key": account["account_key"],
                        "expires_at": "2026-12-10",
                        "note": "测试重置卡",
                    },
                ) as response:
                    added = json.load(response)
                self.assertTrue(added["ok"])

                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    state = json.load(response)
                state_account = state["accounts"][0]
                self.assertEqual(state_account["banked_resets"]["count"], 1)
                self.assertEqual(len(state_account["banked_reset_items"]), 1)
                self.assertEqual(
                    state_account["banked_reset_items"][0]["expires_at"],
                    "2026-12-10",
                )
                self.assertEqual(
                    state_account["banked_reset_key"]["product"],
                    account["product"],
                )
                self.assertEqual(
                    state_account["banked_reset_key"]["account_key"],
                    account["account_key"],
                )
            finally:
                server.close()

    def test_non_local_mode_marks_banked_resets_read_only_in_state(self) -> None:
        """非本机模式下 /api/state 的 banked_resets_writable 为 False。"""

        with (
            tempfile.TemporaryDirectory() as temporary_directory,
            mock.patch(
                "a_token_monitor.dashboard.server.dashboard_writable",
                return_value=False,
            ),
        ):
            root = Path(temporary_directory)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    state = json.load(response)
                self.assertFalse(state["banked_resets_writable"])
            finally:
                server.close()

    def test_quota_metadata_exposes_auto_banked_resets_without_adding_manual(self) -> None:
        """额度 metadata 有张数时挂上 banked_resets_auto，手动摘要保持独立。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "monitor")
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type="plus",
                    source="app-server",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=10,
                            window_minutes=300,
                            resets_at=200,
                        ),
                    ),
                    metadata={
                        "reset_credits_available": "2",
                        "reset_credits_nearest_expires_at": "1765296000",
                    },
                )
            )
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    before = json.load(response)
                account = before["accounts"][0]
                auto = account["banked_resets_auto"]
                self.assertEqual(auto["count"], 2)
                self.assertEqual(auto["nearest_expires_at"], "2025-12-10 00:00")
                self.assertEqual(auto["nearest_expires_ts"], 1765296000.0)
                self.assertEqual(auto["source"], "Codex CLI")
                self.assertEqual(auto["observed_at"], 100)
                self.assertEqual(account["banked_resets"]["count"], 0)

                with urlopen(f"{base_url}/api/banked-resets", timeout=5) as response:
                    listed = json.load(response)
                listed_account = listed["accounts"][0]
                with self._post(
                    f"{base_url}/api/banked-resets",
                    {
                        "action": "add",
                        "product": listed_account["product"],
                        "account_key": listed_account["account_key"],
                        "expires_at": "2026-12-10",
                        "note": "手动卡",
                    },
                ) as response:
                    added = json.load(response)
                self.assertTrue(added["ok"])

                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    after = json.load(response)
                after_account = after["accounts"][0]
                self.assertEqual(after_account["banked_resets"]["count"], 1)
                self.assertEqual(after_account["banked_resets_auto"]["count"], 2)
            finally:
                server.close()

    def test_claude_quota_metadata_becomes_banked_resets_auto(self) -> None:
        """Claude 额度 metadata 的重置卡字段会挂成 banked_resets_auto。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            claude_home = root / ".claude"
            claude_home.mkdir()
            (claude_home / ".claude.json").write_text(
                json.dumps(
                    {
                        "userID": "user-claude",
                        "oauthAccount": {"emailAddress": "claude@example.com"},
                    }
                ),
                encoding="utf-8",
            )
            snapshot = QuotaSnapshot(
                observed_at=100,
                plan_type="max",
                source="claude-oauth",
                windows=(
                    QuotaWindow(
                        limit_id="claude",
                        name="5-hour",
                        used_percent=10,
                        window_minutes=300,
                        resets_at=200,
                    ),
                ),
                metadata={
                    "reset_credits_available": "3",
                    "reset_credits_nearest_expires_at": "1765296000",
                },
            )
            homes = self._empty_homes()
            homes["claude"] = (claude_home,)
            with (
                patch_provider("claude", "read_quota", return_value=snapshot),
                patch_provider("claude", "active_sessions", return_value=()),
            ):
                server = DashboardServer(
                    registry=MultiSessionRegistry(root / "monitor"),
                    config=DashboardConfig(port=0),
                    homes=homes,
                    state_dir=root / "state",
                )
                server.start()
                base_url = f"http://{server.address[0]}:{server.address[1]}"
                try:
                    with urlopen(f"{base_url}/api/state", timeout=5) as response:
                        state = json.load(response)
                    claude_accounts = [
                        account
                        for account in state["accounts"]
                        if account.get("product") == "claude"
                    ]
                    self.assertEqual(len(claude_accounts), 1)
                    auto = claude_accounts[0]["banked_resets_auto"]
                    self.assertEqual(auto["count"], 3)
                    self.assertEqual(auto["nearest_expires_at"], "2025-12-10 00:00")
                    self.assertEqual(auto["nearest_expires_ts"], 1765296000.0)
                    self.assertEqual(auto["source"], "Claude Code")
                finally:
                    server.close()

    def test_auto_banked_resets_batches_format_and_invalid_json(self) -> None:
        """batches 按当前时区格式化到分钟；非法 JSON 或格式不对时为空列表。"""

        def build(raw: str | None) -> dict[str, object]:
            metadata = {"reset_credits_available": "2"}
            if raw is not None:
                metadata["reset_credits_batches"] = raw
            result = _auto_banked_resets({"quota": {"metadata": metadata}}, "codex")
            assert result is not None
            return result

        good = build(
            json.dumps(
                [
                    {"count": 2, "starts_at": 1765296000, "ends_at": 1765382400},
                    {"count": 1, "starts_at": None, "ends_at": 1765296060},
                ]
            )
        )
        self.assertEqual(
            good["batches"],
            [
                {
                    "count": 2,
                    "starts_at": "2025-12-10 00:00",
                    "ends_at": "2025-12-11 00:00",
                    "starts_ts": 1765296000.0,
                    "ends_ts": 1765382400.0,
                },
                {
                    "count": 1,
                    "starts_at": None,
                    "ends_at": "2025-12-10 00:01",
                    "starts_ts": None,
                    "ends_ts": 1765296060.0,
                },
            ],
        )
        for raw in (None, "not json", "{}", '["x", 1]'):
            with self.subTest(raw=raw):
                self.assertEqual(build(raw)["batches"], [])

    def test_auto_banked_resets_unavailable_reason(self) -> None:
        """没有张数、但有不可用原因时 count 为 None，并带上 reason 与 source。"""

        result = _auto_banked_resets(
            {
                "quota": {
                    "metadata": {"reset_credits_unavailable_reason": "surface"},
                    "observed_at": 100,
                }
            },
            "claude",
        )
        self.assertIsNotNone(result)
        assert result is not None
        self.assertIsNone(result["count"])
        self.assertEqual(result["unavailable_reason"], "surface")
        self.assertEqual(result["source"], "Claude Code")
        self.assertNotIn("nearest_expires_at", result)

        self.assertIsNone(
            _auto_banked_resets({"quota": {"metadata": {}}}, "claude")
        )
        self.assertIsNone(
            _auto_banked_resets(
                {"quota": {"metadata": {"reset_credits_unavailable_reason": "  "}}},
                "claude",
            )
        )

    def test_claude_ineligible_reset_credits_expose_unavailable_auto(self) -> None:
        """Claude 没有资格时 banked_resets_auto.count 为 null，不伪装成 0 张。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            claude_home = root / ".claude"
            claude_home.mkdir()
            (claude_home / ".claude.json").write_text(
                json.dumps(
                    {
                        "userID": "user-claude",
                        "oauthAccount": {"emailAddress": "claude@example.com"},
                    }
                ),
                encoding="utf-8",
            )
            snapshot = QuotaSnapshot(
                observed_at=100,
                plan_type="pro",
                source="claude-oauth",
                windows=(
                    QuotaWindow(
                        limit_id="claude",
                        name="5-hour",
                        used_percent=10,
                        window_minutes=300,
                        resets_at=200,
                    ),
                ),
                metadata={"reset_credits_unavailable_reason": "surface"},
            )
            homes = self._empty_homes()
            homes["claude"] = (claude_home,)
            with (
                patch_provider("claude", "read_quota", return_value=snapshot),
                patch_provider("claude", "active_sessions", return_value=()),
            ):
                server = DashboardServer(
                    registry=MultiSessionRegistry(root / "monitor"),
                    config=DashboardConfig(port=0),
                    homes=homes,
                    state_dir=root / "state",
                )
                server.start()
                base_url = f"http://{server.address[0]}:{server.address[1]}"
                try:
                    with urlopen(f"{base_url}/api/state", timeout=5) as response:
                        state = json.load(response)
                    claude_accounts = [
                        account
                        for account in state["accounts"]
                        if account.get("product") == "claude"
                    ]
                    self.assertEqual(len(claude_accounts), 1)
                    auto = claude_accounts[0]["banked_resets_auto"]
                    self.assertIsNone(auto["count"])
                    self.assertEqual(auto["unavailable_reason"], "surface")
                    self.assertEqual(auto["source"], "Claude Code")
                finally:
                    server.close()

    def test_quota_without_reset_credit_metadata_has_no_auto_banked_resets(self) -> None:
        """没有重置卡 metadata 时账号上不出现 banked_resets_auto。"""

        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            registry = MultiSessionRegistry(root / "monitor")
            registry.save_quota(
                QuotaSnapshot(
                    observed_at=100,
                    plan_type="plus",
                    source="app-server",
                    windows=(
                        QuotaWindow(
                            limit_id="codex",
                            name="primary",
                            used_percent=10,
                            window_minutes=300,
                            resets_at=200,
                        ),
                    ),
                )
            )
            server = DashboardServer(
                registry=registry,
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    state = json.load(response)
                self.assertNotIn("banked_resets_auto", state["accounts"][0])
            finally:
                server.close()

    def test_frontend_sources_render_banked_reset_sections(self) -> None:
        """前端源码里有重置卡的渲染与请求函数（参照账号卡片测试的断言方式）。"""

        page = _DASHBOARD_HTML
        self.assertIn("account.banked_resets", page)
        self.assertIn("account.banked_resets_auto", page)
        self.assertIn("bankedReset.level", page)
        self.assertIn("data-banked-reset-open", page)
        self.assertIn("/api/banked-resets", page)
        self.assertIn("该 CLI 不提供重置卡数据，只能手动录入", page)
        self.assertIn("CLI 已提供", page)
        self.assertIn("自动：接口不提供", page)
        self.assertIn("autoUnavailable", page)
        self.assertIn("formatResetPeriod", page)
        self.assertIn("有效期（时间段）", page)
        settings_page = _SETTINGS_HTML
        self.assertNotIn("banked-reset-content", settings_page)
        self.assertNotIn('id="banked-resets"', settings_page)

    def test_frontend_shows_auto_captured_reset_expiry_date(self) -> None:
        """自动捕获的重置卡要显示最近过期日：弹窗提示语与账号卡片标题行都要带日期。"""

        page = _DASHBOARD_HTML
        # 弹窗提示语引用自动数据的过期日，并把日期写进文案。
        self.assertIn("autoReset.nearest_expires_at", page)
        self.assertIn("最近一张 ${autoExpiryDate} 过期", page)
        # 账号卡片的重置卡标签带上日期（放在标题行，不依赖会被 line-clamp 截断的 .account-meta）。
        self.assertIn("自动 ${autoCount} 张 · 最近 ${autoExpiry} 过期 · 手动 ${resetCount} 张", page)
        # 中文注释：过期时间精确到分钟：统一走 formatResetExpiry，输入框用 datetime-local。
        self.assertIn("formatResetExpiry", page)
        self.assertIn('type="datetime-local"', page)
        self.assertIn("请先选择过期时间", page)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证重置卡日期渲染")
    def test_auto_captured_reset_expiry_date_is_rendered(self) -> None:
        """真正跑一遍渲染：卡片标题行与弹窗提示语都要出现自动捕获的过期日。"""

        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        card_renderer = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaStaleBadge =") : _DASHBOARD_HTML.index(
                "  // 运行健康徽标"
            )
        ]
        script = (
            helpers
            + card_renderer
            + """
const assert = require('node:assert/strict');
const card = {innerHTML: '', dataset: {}, querySelectorAll: () => []};
const dialog = {dataset: {}};
const dialogBody = {innerHTML: ''};
const dialogTitle = {textContent: ''};
const document = {
  getElementById: (id) => ({
    'account-list': card,
    'quota-source': {textContent: ''},
    'account-section-count': {textContent: ''},
    'banked-reset-dialog': dialog,
    'banked-reset-dialog-body': dialogBody,
    'banked-reset-dialog-title': dialogTitle
  })[id] || null
};
const accountProfileLabel = (value) => value;
const accountProductLabel = () => 'Codex';
const planLabel = (value) => value || '';
const distinctSorted = (values) => [...new Set(values.filter(Boolean))].sort();
const subscriptionInitials = () => 'CX';
const speedBadge = () => '';
const speedNote = () => '';
const renderQuotaRows = () => '';
const renderSessionTable = () => '';
const state = {banked_resets_writable: true, accounts: [], quotas: [], sessions: []};

// 1) 有自动数据且带过期日：卡片标题行显示简写日期，弹窗提示语显示完整日期。
state.accounts = [{
  name: 'codex-main',
  account_id: '00000000-0000-4000-8000-000000000000',
  banked_reset_key: {product: 'codex', account_key: 'codex-main'},
  banked_resets: {count: 0, nearest_expires_at: null, level: 'ok'},
  banked_reset_items: [],
  banked_resets_auto: {count: 1, nearest_expires_at: '2026-12-25', source: 'Codex CLI'}
}];
renderAccounts(state);
assert.ok(card.innerHTML.includes('12-25'), '卡片标题行应显示简写的过期日');
assert.ok(!card.innerHTML.includes('2026-12-25'), '卡片标题行用简写日期');
renderBankedResetDialog({
  product: 'codex', accountKey: 'codex-main', displayName: 'codex-main',
  items: [], writable: true, autoReset: state.accounts[0].banked_resets_auto
});
assert.ok(dialogBody.innerHTML.includes('2026-12-25'), '弹窗提示语应出现自动捕获的过期日');
assert.ok(dialogBody.innerHTML.includes('1'), '弹窗提示语应保留张数');

// 2) 自动数据没有过期日：不显示日期，也不留下多余的分隔符。
state.accounts[0].banked_resets_auto = {count: 2, nearest_expires_at: null, source: 'Codex CLI'};
renderAccounts(state);
assert.ok(!card.innerHTML.includes('12-25'), '没有过期日时卡片不应显示日期');
renderBankedResetDialog({
  product: 'codex', accountKey: 'codex-main', displayName: 'codex-main',
  items: [], writable: true, autoReset: state.accounts[0].banked_resets_auto
});
assert.ok(!dialogBody.innerHTML.includes('2026-12-25'), '没有过期日时弹窗不应出现日期');

// 3) 完全没有自动数据：提示语保持原样。
renderBankedResetDialog({
  product: 'claude', accountKey: 'claude-main', displayName: 'claude-main',
  items: [], writable: true, autoReset: null
});
assert.ok(dialogBody.innerHTML.includes(NO_AUTO_TEXT), '没有自动数据时提示语保持原样');

// 4) 自动不可用：标题行显示「接口不提供」，不能画成自动 0 张；弹窗也不显示 0。
state.accounts[0].banked_resets_auto = {count: null, unavailable_reason: 'surface', source: 'Claude Code'};
renderAccounts(state);
assert.ok(card.innerHTML.includes(UNAVAILABLE_MARK), '不可用时应显示接口不提供');
assert.ok(!card.innerHTML.includes('自动 0'), '不可用时卡片不能显示自动 0 张');
assert.ok(!card.innerHTML.includes('Auto 0'), '不可用时卡片不能显示 Auto 0');
renderBankedResetDialog({
  product: 'codex', accountKey: 'codex-main', displayName: 'codex-main',
  items: [], writable: true, autoReset: state.accounts[0].banked_resets_auto
});
assert.ok(dialogBody.innerHTML.includes(UNAVAILABLE_HINT), '弹窗应说明接口不返回重置卡');
assert.ok(!dialogBody.innerHTML.includes('CLI 已提供 0'), '弹窗不能把 count=null 显示成 0 张');
assert.ok(!dialogBody.innerHTML.includes('CLI reported 0'), '英文弹窗也不能把 count=null 显示成 0');

// 5) 自动数据精确到分钟：卡片标题行显示 M-D HH:MM，弹窗显示完整的 YYYY-MM-DD HH:MM。
state.accounts[0].banked_resets_auto = {count: 1, nearest_expires_at: '2026-12-25 08:30', source: 'Codex CLI'};
renderAccounts(state);
assert.ok(card.innerHTML.includes('12-25 08:30'), '卡片标题行应显示到分钟的过期时间');
assert.ok(!card.innerHTML.includes('2026-12-25 08:30'), '卡片标题行用简写日期');
renderBankedResetDialog({
  product: 'codex', accountKey: 'codex-main', displayName: 'codex-main',
  items: [], writable: true, autoReset: state.accounts[0].banked_resets_auto
});
assert.ok(dialogBody.innerHTML.includes('2026-12-25 08:30'), '弹窗提示语应出现精确到分钟的过期时间');

// 6) 带时间段：弹窗表格显示"开始 ~ 结束"；缺开始只显示"至 结束"；老数据没有 batches 时不出现表格。
state.accounts[0].banked_resets_auto = {
  count: 3, nearest_expires_at: '2026-12-25 08:30', source: 'Codex CLI',
  batches: [
    {count: 2, starts_at: '2026-12-01 09:05', ends_at: '2026-12-25 08:30'},
    {count: 1, starts_at: null, ends_at: '2026-12-31 23:59'}
  ]
};
renderAccounts(state);
assert.ok(card.innerHTML.includes('2026-12-01 09:05 ~ 2026-12-25 08:30'), '卡片悬停提示应带时间段');
renderBankedResetDialog({
  product: 'codex', accountKey: 'codex-main', displayName: 'codex-main',
  items: [], writable: true, autoReset: state.accounts[0].banked_resets_auto
});
assert.ok(dialogBody.innerHTML.includes('2026-12-01 09:05 ~ 2026-12-25 08:30'), '弹窗应显示开始~结束');
assert.ok(dialogBody.innerHTML.includes('至 2026-12-31 23:59'), '缺开始时只显示"至 结束"');
state.accounts[0].banked_resets_auto = {count: 1, nearest_expires_at: '2026-12-25 08:30', source: 'Codex CLI'};
renderBankedResetDialog({
  product: 'codex', accountKey: 'codex-main', displayName: 'codex-main',
  items: [], writable: true, autoReset: state.accounts[0].banked_resets_auto
});
assert.ok(!dialogBody.innerHTML.includes('~'), '没有 batches 时不应出现时间段表格');
console.log('ok');
"""
        )
        for language in ("zh", "en"):
            with self.subTest(language=language):
                # 「该 CLI 不提供重置卡数据，只能手动录入」按语言取期望文案。
                no_auto_text = substitute("该 CLI 不提供重置卡数据，只能手动录入", language)
                unavailable_mark = substitute(
                    "自动：接口不提供 · 手动 ${resetCount} 张", language
                ).replace("${resetCount}", "0")
                unavailable_hint = substitute(
                    "Claude Code 的 OAuth 接口不返回重置卡（服务端标记不可读取），请在管理重置卡里手动录入",
                    language,
                )
                result = subprocess.run(
                    [
                        shutil.which("node"),
                        "-e",
                        substitute(script, language)
                        .replace(
                            "NO_AUTO_TEXT", json.dumps(no_auto_text, ensure_ascii=False)
                        )
                        .replace(
                            "UNAVAILABLE_MARK",
                            json.dumps(unavailable_mark, ensure_ascii=False),
                        )
                        .replace(
                            "UNAVAILABLE_HINT",
                            json.dumps(unavailable_hint, ensure_ascii=False),
                        ),
                    ],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "ok")

    def test_account_card_id_matches_quota_compare_display(self) -> None:
        """总览账号卡片的 Account ID 行与额度对比页同序取值：展示名优先，原始 ID 只放 title。"""

        page = _DASHBOARD_HTML
        # 旧写法优先显示 provider 原始 ID（Claude/Grok/Command Code 会显示哈希）。
        self.assertNotIn("account.account_id || name", page)
        self.assertIn(
            "const accountDisplay = account.display_name || account.name || name",
            page,
        )
        self.assertIn(
            'Account ID：<span class="mono"${accountIdTitle}>${escapeHtml(accountDisplay)}</span>',
            page,
        )

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证账号卡片的 Account ID 渲染")
    def test_account_card_shows_display_name_and_keeps_raw_id_in_title(self) -> None:
        """真正跑一遍渲染：Claude 显示邮箱、哈希只进 title；Codex 与无 name 账号保持原样。"""

        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const escapeHtml =") : _DASHBOARD_HTML.index(
                "  const formatRelativeTime ="
            )
        ]
        card_renderer = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const quotaStaleBadge =") : _DASHBOARD_HTML.index(
                "  // 运行健康徽标"
            )
        ]
        script = (
            helpers
            + card_renderer
            + """
const assert = require('node:assert/strict');
const card = {innerHTML: '', dataset: {}, querySelectorAll: () => []};
const document = {
  getElementById: (id) => ({
    'account-list': card,
    'quota-source': {textContent: ''},
    'account-section-count': {textContent: ''}
  })[id] || null
};
const accountProfileLabel = (value) => value;
const accountProductLabel = () => 'Claude Code';
const planLabel = (value) => value || '';
const distinctSorted = (values) => [...new Set(values.filter(Boolean))].sort();
const subscriptionInitials = () => 'CC';
const speedBadge = () => '';
const speedNote = () => '';
const renderQuotaRows = () => '';
const renderSessionTable = () => '';
const state = {banked_resets_writable: true, quotas: [], sessions: [], accounts: []};

// 1) Claude：卡片正文显示邮箱，原始哈希只出现在 title 里。
state.accounts = [{
  name: 'user@example.com', account_id: 'abc123hash', product: 'claude', profiles: [], counts: {}
}];
renderAccounts(state);
assert.ok(
  card.innerHTML.includes('Account ID：<span class="mono" title="abc123hash">user@example.com</span>'),
  'Claude 账号应显示邮箱，哈希放进 title'
);
assert.equal(card.innerHTML.split('abc123hash').length - 1, 1, '哈希只能出现一次，即 title 里');

// 2) Codex：name 就等于 account_id，显示不变，且不重复放 title。
state.accounts = [{
  name: 'codex-id-1', account_id: 'codex-id-1', product: 'codex', profiles: [], counts: {}
}];
renderAccounts(state);
assert.ok(card.innerHTML.includes('Account ID：<span class="mono">codex-id-1</span>'), 'Codex 显示保持不变');
assert.ok(!card.innerHTML.includes('title="codex-id-1"'), '展示值与 account_id 相同时不放 title');

// 3) 只有 account_id、没有 name：回退显示 account_id。
state.accounts = [{account_id: 'only-id-42', product: 'codex', profiles: [], counts: {}}];
renderAccounts(state);
assert.ok(card.innerHTML.includes('Account ID：<span class="mono">only-id-42</span>'), '无 name 时回退显示 account_id');
console.log('ok');
"""
        )
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")


class TimezoneDashboardTests(unittest.TestCase):
    """时区 GET/POST 接口和 /api/state 里的 timezone 字段。"""

    def _empty_homes(self) -> dict[str, tuple[Path, ...]]:
        return {
            "grok": (),
            "kimi": (),
            "dsh": (),
            "commandcode": (),
            "claude": (),
            "opencode": (),
            "cursor": (),
            "gemini": (),
            "qwen": (),
            "aider": (),
        }

    @staticmethod
    def _post(url: str, payload: object):
        request = Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        return urlopen(request, timeout=5)

    def test_get_and_post_endpoints_work(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/timezone", timeout=5) as response:
                    payload = json.load(response)
                self.assertTrue(payload["available"])
                self.assertTrue(payload["writable"])
                self.assertIsNone(payload["setting"])
                self.assertEqual(payload["source"], "system")

                with self._post(
                    f"{base_url}/api/timezone",
                    {"timezone": "Asia/Tokyo"},
                ) as response:
                    saved = json.load(response)
                self.assertTrue(saved["ok"])
                self.assertEqual(saved["setting"], "Asia/Tokyo")
                self.assertEqual(saved["source"], "user")
                self.assertEqual(saved["intl_zone"], "Asia/Tokyo")
                self.assertEqual(saved["offset_minutes"], 9 * 60)

                with urlopen(f"{base_url}/api/state", timeout=5) as response:
                    state = json.load(response)
                self.assertEqual(state["timezone"]["setting"], "Asia/Tokyo")
                self.assertEqual(state["timezone"]["source"], "user")

                head = Request(f"{base_url}/api/timezone", method="HEAD")
                with urlopen(head, timeout=5) as response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.read(), b"")

                # 中文注释：清空设置后恢复跟随系统时区。
                with self._post(f"{base_url}/api/timezone", {"timezone": ""}) as response:
                    cleared = json.load(response)
                self.assertTrue(cleared["ok"])
                self.assertIsNone(cleared["setting"])
                self.assertEqual(cleared["source"], "system")
            finally:
                server.close()

    def test_invalid_timezone_is_rejected_with_400(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with self.assertRaises(HTTPError) as context:
                    self._post(
                        f"{base_url}/api/timezone",
                        {"timezone": "Not/AZone"},
                    )
                self.assertEqual(context.exception.code, 400)
                payload = json.loads(context.exception.read())
                self.assertEqual(payload["error"], "invalid_timezone")
            finally:
                server.close()

    def test_read_only_mode_rejects_post_with_403(self) -> None:
        with (
            tempfile.TemporaryDirectory() as temporary_directory,
            mock.patch(
                "a_token_monitor.dashboard.server.dashboard_writable",
                return_value=False,
            ),
        ):
            root = Path(temporary_directory)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
                state_dir=root / "state",
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/timezone", timeout=5) as response:
                    payload = json.load(response)
                self.assertFalse(payload["writable"])
                with self.assertRaises(HTTPError) as context:
                    self._post(
                        f"{base_url}/api/timezone",
                        {"timezone": "Asia/Tokyo"},
                    )
                self.assertEqual(context.exception.code, 403)
            finally:
                server.close()

    def test_without_state_dir_reports_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            root = Path(temporary_directory)
            server = DashboardServer(
                registry=MultiSessionRegistry(root / "monitor"),
                config=DashboardConfig(port=0),
                homes=self._empty_homes(),
            )
            server.start()
            base_url = f"http://{server.address[0]}:{server.address[1]}"
            try:
                with urlopen(f"{base_url}/api/timezone", timeout=5) as response:
                    payload = json.load(response)
                self.assertFalse(payload["available"])
                with self.assertRaises(HTTPError) as context:
                    self._post(
                        f"{base_url}/api/timezone",
                        {"timezone": "Asia/Tokyo"},
                    )
                self.assertEqual(context.exception.code, 503)
            finally:
                server.close()

    def test_settings_page_has_the_timezone_block(self) -> None:
        """设置页有时区区块、输入框和「跟随系统」按钮。"""

        settings_page = _SETTINGS_HTML
        self.assertIn('id="timezone-settings"', settings_page)
        self.assertIn('id="timezone-input"', settings_page)
        self.assertIn("/api/timezone", settings_page)
        self.assertIn("跟随系统", settings_page)
        self.assertIn("Asia/Tokyo", settings_page)

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证时区渲染")
    def test_frontend_formats_times_in_the_configured_timezone(self) -> None:
        """真正跑一遍渲染：指定时区后，「今天」和日期都按当地日历。"""

        helpers = _DASHBOARD_HTML[
            _DASHBOARD_HTML.index("  const statusNames =") : _DASHBOARD_HTML.index(
                "  const formatReset ="
            )
        ]
        script = helpers + """
const assert = require('node:assert/strict');
// 2026-08-26T17:00:00Z：UTC+8 是 8 月 27 日，UTC+0 是 8 月 26 日。
const moment = Date.UTC(2026, 7, 26, 17, 0, 0) / 1000;
activeTimeZone = null;
assert.ok(formatDay(moment).startsWith('2026-08-2'), '浏览器时区下也能格式化日期');
activeTimeZone = 'Asia/Tokyo';
assert.equal(formatDay(moment), '2026-08-27', '东京时区的自然日应为 8 月 27 日');
const todayKey = new Intl.DateTimeFormat('sv-SE', timeZoneOptions()).format(new Date(Date.UTC(2026, 7, 26, 17, 0, 0)));
assert.equal(todayKey, '2026-08-27', '「今天」应按东京时区算');
activeTimeZone = 'Etc/GMT+8';
assert.equal(formatDay(moment), '2026-08-26', 'UTC+8 的自然日应为 8 月 26 日');
console.log('ok');
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")

    @unittest.skipUnless(shutil.which("node"), "需要 Node.js 验证时区设置页")
    def test_settings_page_renders_the_timezone_block(self) -> None:
        """设置页渲染时区区块：显示当前偏移，输入框回填已保存的值。"""

        helpers = _SETTINGS_HTML[
            _SETTINGS_HTML.index("  const escapeHtml =") : _SETTINGS_HTML.index(
                "  const formatDataSize ="
            )
        ]
        timezone_block = _SETTINGS_HTML[
            _SETTINGS_HTML.index("  const COMMON_TIMEZONES =") : _SETTINGS_HTML.index(
                "  const refreshTimezone ="
            )
        ]
        script = helpers + timezone_block + """
const assert = require('node:assert/strict');
const container = {innerHTML: ''};
const countLabel = {textContent: ''};
const document = {
  getElementById: (id) => ({
    'timezone-content': container,
    'timezone-count': countLabel
  })[id] || null
};
const window = {alert: () => {}};
renderTimezone({available: true, writable: true, setting: 'Asia/Tokyo', source: 'user', offset_minutes: 540, intl_zone: 'Asia/Tokyo'});
assert.ok(countLabel.textContent.includes('UTC+9'), '当前偏移应显示为 UTC+9');
assert.ok(container.innerHTML.includes('Asia/Tokyo'), '输入框应回填已保存的时区');
assert.equal(activeTimeZone, 'Asia/Tokyo', '页面时间应按保存的时区显示');
renderTimezone({available: true, writable: true, setting: null, source: 'system', offset_minutes: -480, intl_zone: null});
assert.ok(countLabel.textContent.includes('UTC-8'), '负偏移也要正确显示');
assert.equal(activeTimeZone, null, '没有 IANA 名字时退回浏览器时区');
// 整小时以外的固定偏移：网页时间只能退回浏览器时区，要提示用户。
renderTimezone({available: true, writable: true, setting: 'UTC+5:30', source: 'user', offset_minutes: 330, intl_zone: null});
assert.ok(container.innerHTML.includes('IANA'), '半小时偏移应提示浏览器时区不一致');
assert.equal(activeTimeZone, null, '半小时偏移没有 IANA 名字');
// 跟随系统时区不需要提示（浏览器时区就是用户时区）。
renderTimezone({available: true, writable: true, setting: null, source: 'system', offset_minutes: 330, intl_zone: null});
assert.ok(!container.innerHTML.includes('IANA'), '跟随系统时不应提示');
console.log('ok');
"""
        result = subprocess.run(
            [shutil.which("node"), "-e", script],
            capture_output=True,
            text=True,
            timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "ok")


if __name__ == "__main__":
    unittest.main()
