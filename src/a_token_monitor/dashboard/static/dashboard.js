  const statusNames = {
    running: '运行中',
    waiting_for_approval: '等待批准', discovered: '已发现',
    completed: '已完成', failed: '失败', orphaned: '已结束', unknown: '未知'
  };
  const escapeHtml = (value) => String(value ?? '').replace(/[&<>"']/g, (char) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  })[char]);
  // 中文注释：重置卡的过期时间可能是纯日期（老数据），也可能精确到分钟；
  // 完整模式给 YYYY-MM-DD HH:MM，简短模式给 M-D HH:MM。
  const formatResetExpiry = (value, short = false) => {
    const text = String(value ?? '').trim();
    if (!text) return '';
    const match = text.match(/^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2}))?/);
    if (!match) return text;
    const year = match[1];
    const month = String(Number(match[2]));
    const day = String(Number(match[3]));
    const hour = match[4];
    const minute = match[5];
    if (!hour) {
      return short ? `${month}-${day}` : `${year}-${match[2]}-${match[3]}`;
    }
    return short
      ? `${month}-${day} ${hour}:${minute}`
      : `${year}-${match[2]}-${match[3]} ${hour}:${minute}`;
  };
  // 中文注释：一批重置卡的生效时间段；缺开始只显示"至 结束"，缺结束只显示"开始 起"。
  const formatResetPeriod = (batch, short = false) => {
    if (!batch) return '';
    const start = formatResetExpiry(batch.starts_at, short);
    const end = formatResetExpiry(batch.ends_at, short);
    if (start && end) return `${start} ~ ${end}`;
    if (end) return `至 ${end}`;
    if (start) return `${start} 起`;
    return '';
  };
  // 中文注释：时间显示跟服务端生效的时区一致（出差时可手动指定）；
  // 读不到时区时退回浏览器时区，行为与之前一致。
  let activeTimeZone = null;
  const timeZoneOptions = () => (activeTimeZone ? { timeZone: activeTimeZone } : {});
  const formatTime = (seconds) => {
    if (seconds === null || seconds === undefined) return '未知';
    return new Date(Number(seconds) * 1000).toLocaleString(undefined, timeZoneOptions());
  };
  const formatRelativeTime = (seconds) => {
    if (seconds === null || seconds === undefined) return '未知';
    const delta = Math.max(0, Date.now() / 1000 - Number(seconds));
    if (delta < 60) return `${Math.floor(delta)} 秒前`;
    if (delta < 3600) return `${Math.floor(delta / 60)} 分钟前`;
    if (delta < 86400) return `${(delta / 3600).toFixed(1)} 小时前`;
    return `${(delta / 86400).toFixed(1)} 天前`;
  };
  const formatDay = (seconds) => {
    if (seconds === null || seconds === undefined) return '未知';
    // 中文注释：sv-SE 的日期格式就是 YYYY-MM-DD，配合时区选项得到当地自然日。
    return new Intl.DateTimeFormat('sv-SE', timeZoneOptions()).format(
      new Date(Number(seconds) * 1000)
    );
  };
  const formatReset = (seconds) => {
    if (seconds === null || seconds === undefined) return '未知';
    const remaining = Math.round(Number(seconds) - Date.now() / 1000);
    if (remaining <= 0) return `${formatTime(seconds)} （已到时间）`;
    // 中文注释：剩余时间超过一天时先写天数，再用「h + m」紧凑组合，避免出现 6996 分钟这种长数字。
    const totalMinutes = Math.ceil(remaining / 60);
    const days = Math.floor(totalMinutes / 1440);
    const hours = Math.floor((totalMinutes % 1440) / 60);
    const minutes = totalMinutes % 60;
    let suffix;
    if (days) {
      if (hours && minutes) suffix = `（${days} 天 ${hours}h ${minutes}m 后）`;
      else if (hours) suffix = `（${days} 天 ${hours}h 后）`;
      else if (minutes) suffix = `（${days} 天 ${minutes}m 后）`;
      else suffix = `（${days} 天后）`;
    } else if (hours) {
      suffix = minutes ? `（${hours}h ${minutes}m 后）` : `（${hours} 小时后）`;
    } else {
      suffix = `（${totalMinutes} 分钟后）`;
    }
    return `${formatTime(seconds)} ${suffix}`;
  };
  const formatPercent = (value) => value === null || value === undefined ? '未知' : `${Number(value).toFixed(1)}%`;
  const formatNumber = (value) => Number(value || 0).toLocaleString('zh-CN');
  const formatTokens = (value) => {
    const amount = Number(value || 0);
    if (amount >= 1e9) return `${(amount / 1e9).toFixed(2)}B`;
    if (amount >= 1e6) return `${(amount / 1e6).toFixed(2)}M`;
    if (amount >= 1e3) return `${(amount / 1e3).toFixed(1)}K`;
    return String(amount);
  };
  // 中文注释：实时速度展示——TTFT 用秒（一位小数），TPS 取整。
  const formatTtft = (value) => {
    const seconds = Number(value || 0) / 1000;
    if (!seconds) return '—';
    return `${seconds < 10 ? seconds.toFixed(1) : Math.round(seconds)}s`;
  };
  const formatSpeedAge = (seconds) => {
    const value = Number(seconds || 0);
    if (value < 60) return `${Math.max(1, Math.round(value))} 秒前`;
    if (value < 3600) return `${Math.round(value / 60)} 分钟前`;
    return `${Math.round(value / 3600)} 小时前`;
  };
  const speedSpark = (history, stale) => {
    const values = (Array.isArray(history) ? history : []).map((value) => Number(value || 0));
    if (!values.length) return '';
    const peak = Math.max(...values, 1);
    const bars = values.map((value) => {
      const height = Math.max(2, Math.round((value / peak) * 14));
      return `<i style="height:${height}px"></i>`;
    }).join('');
    return `<span class="speed-spark${stale ? ' is-stale' : ''}" aria-hidden="true">${bars}</span>`;
  };
  const speedBadgeVisible = (speed) => {
    if (!speed || !speed.tps) return false;
    const stale = !speed.live;
    return !(stale && Number(speed.age_seconds || 0) > 3600);
  };
  // 中文注释：主行只放折线 + tps，TTFT / 多久以前放到附注行，侧栏才能固定三行对齐。
  const speedBadge = (speed) => {
    if (!speedBadgeVisible(speed)) return '';
    const stale = !speed.live;
    const tps = `<span class="speed-tps">${speed.approx ? '≈' : ''}${Math.round(Number(speed.tps))}<small>tps</small></span>`;
    const title = `最近一次请求：输出 ${Math.round(Number(speed.tps))} tps${speed.ttft_ms ? ` · TTFT ${formatTtft(speed.ttft_ms)}` : ''}`;
    return `<span class="account-speed${stale ? ' is-stale' : ''}" title="${escapeHtml(title)}">${speedSpark(speed.history, stale)}${tps}</span>`;
  };
  const speedNote = (speed) => {
    if (!speedBadgeVisible(speed)) return '';
    const parts = [];
    if (speed.ttft_ms) parts.push(`TTFT ${formatTtft(speed.ttft_ms)}`);
    if (!speed.live) parts.push(formatSpeedAge(speed.age_seconds));
    return parts.join(' · ');
  };
  // 中文注释：token 单元格显示 K/M/B，悬浮给出精确值（要精确值时不用去数位数）。
  const tokenCell = (value) => `<td class="usage-number" title="${escapeHtml(formatNumber(value))}">${formatTokens(value)}</td>`;
  const formatBytes = (value) => `${(Number(value || 0) / 1024 / 1024).toFixed(1)} MiB`;
  const formatDataSize = (value) => {
    const amount = Math.max(0, Number(value || 0));
    if (amount < 1024) return `${Math.round(amount)} B`;
    if (amount < 1024 * 1024) return `${(amount / 1024).toFixed(amount >= 10240 ? 0 : 1)} KiB`;
    if (amount < 1024 * 1024 * 1024) return `${(amount / 1024 / 1024).toFixed(amount >= 10 * 1024 * 1024 ? 1 : 2)} MiB`;
    return `${(amount / 1024 / 1024 / 1024).toFixed(2)} GiB`;
  };
  const formatCredits = (value) => value === null || value === undefined ? '不可反推' : `${Number(value).toLocaleString('zh-CN', { maximumFractionDigits: 4 })} credits`;
  const formatUsd = (value) => value === null || value === undefined ? '未知' : `$${Number(value).toFixed(6)}`;
  // 中文注释：汇总卡用同一套金额格式——≥$1 保留 2 位、小额保留 4 位，
  // 避免「$7.117772」这种六位小数和旁边「$113.97」两种风格并排。
  const formatUsdSummary = (value) => {
    if (value === null || value === undefined) return '未知';
    const number = Number(value);
    return `$${number.toFixed(Math.abs(number) >= 1 ? 2 : 4)}`;
  };
  const formatUsdCompact = (value) => value === null || value === undefined ? '未计价' : `$${Number(value).toFixed(2)}`;
  // 中文注释：头像显示订阅缩写，而不是账号 ID 的前两位（"3" / "5" 这种看不出含义）。
  // 规则：产品与套餐各取单词首字母，最多 3 个字符——Codex · Plus → CP、
  // Codex · Pro Lite → CPL、Grok · SuperGrok → GS、Command Code · GOAT → CCG、Kimi → K。
  const subscriptionInitials = (value) => {
    const words = String(value || '').split(/[^0-9A-Za-z\u4e00-\u9fff]+/).filter(Boolean);
    if (!words.length) return '?';
    const letters = [words[0][0], ...words.slice(1).map((word) => word[0])];
    return letters.join('').slice(0, 3).toUpperCase() || '?';
  };
  // 订阅类型：Codex 的 planType 是小写（plus / prolite），Grok 是 SuperGrok，
  // Command Code 是 GOAT；未收录的值只做首字母大写，形如模型名的原样保留。
  const PLAN_NAMES = {
    plus: 'Plus', pro: 'Pro', prolite: 'Pro Lite', probusiness: 'Pro Business',
    team: 'Team', business: 'Business', enterprise: 'Enterprise', free: 'Free',
    edu: 'Edu', max: 'Max', supergrok: 'SuperGrok',
    supergrokheavy: 'SuperGrok Heavy', goat: 'GOAT'
  };
  const planLabel = (value) => {
    const raw = String(value || '').trim();
    if (!raw) return '';
    if (raw.includes('/')) return raw;
    const mapped = PLAN_NAMES[raw.toLowerCase().replace(/[\s_-]+/g, '')];
    if (mapped) return mapped;
    return raw.charAt(0).toUpperCase() + raw.slice(1);
  };
  const statusClass = (status) => ['running', 'waiting_for_approval', 'failed', 'orphaned'].includes(status) ? status : 'other';
  // 额度窗口按周期成行，顺序固定为 QUOTA_PERIOD_ORDER；只渲染上游实际返回的周期，缺的周期不占位。
  // 完全没有额度窗口的订阅只给一行说明。
  const QUOTA_PERIOD_LABELS = { five_hours: '5 小时', day: '日', week: '周', month: '月', other: '其它' };
  const QUOTA_PERIOD_ORDER = ['five_hours', 'day', 'week', 'month', 'other'];
  // 兜底：万一后端没带 period，就按和后端一致的规则现场判一次（时长优先、名字兜底）。
  const quotaPeriod = (window) => {
    if (window && window.period) return window.period;
    const minutes = Number(window && window.window_minutes);
    if (Number.isFinite(minutes) && minutes > 0) {
      if (minutes <= 360) return 'five_hours';
      if (minutes <= 2160) return 'day';
      if (minutes <= 14400) return 'week';
      return 'month';
    }
    const name = `${(window && window.name) || ''} ${(window && window.limit_id) || ''}`.toLowerCase();
    if (name.includes('hour') || name.includes('5h')) return 'five_hours';
    if (name.includes('day')) return 'day';
    if (name.includes('week')) return 'week';
    if (name.includes('month')) return 'month';
    return 'other';
  };
  const quotaPeriodLabel = (period) => QUOTA_PERIOD_LABELS[period] || QUOTA_PERIOD_LABELS.other;
  const quotaDuration = (window) => {
    if (window && window.duration_label) return window.duration_label;
    const minutes = Number(window && window.window_minutes);
    if (!Number.isFinite(minutes) || minutes <= 0) return '周期未知';
    if (minutes < 60) return `${Math.round(minutes)} 分钟`;
    if (minutes < 1440) return `${Math.round(minutes / 60)} 小时`;
    if (minutes < 14400) return `${Math.round(minutes / 1440)} 天`;
    return `${Math.round(minutes / 43200)} 个月`;
  };
  // 中文注释：蓝色段不能超过当前已用。角标用后端的今日值，跨过重置后可以比条更长。
  // 没有基线、数据不合法或今日值太小时返回 null，进度条保持单色。
  const quotaTodaySegment = (window) => {
    const rawUsed = window ? window.used_percent : null;
    const rawToday = window ? window.today_used_percent : null;
    if (rawUsed === null || rawUsed === undefined || rawToday === null || rawToday === undefined) return null;
    const usedValue = Number(rawUsed);
    const todayValue = Number(rawToday);
    if (!Number.isFinite(usedValue) || !Number.isFinite(todayValue) || usedValue < 0) return null;
    if (!(todayValue > 0.05)) return null;
    const used = Math.max(0, Math.min(100, usedValue));
    const today = Math.max(0, Math.min(100, todayValue));
    const drawn = Math.min(used, today);
    return { used, today, drawn, start: Math.max(0, used - drawn) };
  };
  const quotaPercentText = (window) => (window.used_percent === null || window.used_percent === undefined
    ? '待采集'
    : formatPercent(window.used_percent));
  const quotaWindowTitle = (window) => `${window.limit_id}/${window.name} · ${quotaPercentText(window)} · ${quotaDuration(window)}`;
  // 中文注释：只有 5 小时 / 周窗口展示速度预测；月/日窗口、已耗尽和数据不足
  // 都由后端标成 unknown，这里直接不渲染，避免给出误导性的日期。
  const quotaForecastText = (window) => {
    const period = quotaPeriod(window);
    if (period !== 'five_hours' && period !== 'week') return '';
    if (window.projection_status === 'after_reset') return '按此速度，能撑到重置';
    if (window.projection_status === 'before_reset') {
      const eta = formatTime(window.projected_exhausted_at);
      return `按此速度，预计 ${eta} 用完`;
    }
    return '';
  };
  const renderQuotaRow = (period, label, windows) => {
    if (!windows.length) {
      const absentMeta = `该订阅没有${escapeHtml(label)}额度`;
      return `<div class="quota-row absent">
        <span class="quota-row-label">${escapeHtml(label)}</span>
        <div class="bar quota-bar"><span style="width:0"></span></div>
        <span class="quota-row-percent absent">不适用</span>
        <span class="quota-row-meta" title="${absentMeta}">${absentMeta}</span>
        <span class="quota-row-extra"></span>
      </div>`;
    }
    // 同一周期有多条窗口（例如 Kimi 的 limit_month_total / limit_month_code）时取最紧的
    // 一条做主行，其余用角标提示，保证「一行一个周期」。
    const ordered = [...windows].sort((left, right) => (
      Number(right.used_percent === null || right.used_percent === undefined ? -1 : right.used_percent)
      - Number(left.used_percent === null || left.used_percent === undefined ? -1 : left.used_percent)
    ));
    const main = ordered[0];
    const rest = ordered.slice(1);
    const unknown = main.used_percent === null || main.used_percent === undefined;
    const percent = unknown ? 0 : Math.max(0, Math.min(100, Number(main.used_percent)));
    const level = main.is_exhausted ? 'danger' : percent >= 80 ? 'warn' : '';
    const stateText = main.is_exhausted ? '已耗尽' : unknown ? '未返回已用比例' : '可用';
    const badge = rest.length
      ? `<span class="quota-badge" title="${escapeHtml(ordered.map((window) => quotaWindowTitle(window)).join('\n'))}">另有 ${rest.length} 条</span>`
      : '';
    const meta = unknown
      ? `${escapeHtml(stateText)} · ${escapeHtml(quotaDuration(main))}`
      : `重置 ${escapeHtml(formatReset(main.resets_at))} · ${escapeHtml(quotaDuration(main))}`;
    // 中文注释：今日新增叠加在原有底色之上。蓝色段最长只能到当前已用，
    // 角标显示真实今日值，重置前的消耗可以比条上画出来的更长。
    const todaySegment = quotaTodaySegment(main);
    const todayBar = todaySegment && todaySegment.drawn > 0
      ? `<span class="today" style="left:${todaySegment.start}%;width:${todaySegment.drawn}%"></span>`
      : '';
    const todayBadge = todaySegment
      ? `<span class="quota-today">今日 +${escapeHtml(formatPercent(todaySegment.today))}</span>`
      : '';
    const forecast = quotaForecastText(main);
    const forecastClass = main.projection_status === 'after_reset' ? 'ok' : 'warn';
    const forecastHtml = forecast
      ? `<span class="quota-forecast ${forecastClass}">${escapeHtml(forecast)}</span>`
      : '';
    return `<div class="quota-row ${level || 'ok'}">
      <span class="quota-row-label">${escapeHtml(label)}</span>
      <div class="bar quota-bar"><span class="${level}" style="width:${percent}%"></span>${todayBar}</div>
      <span class="quota-row-percent ${level}">${escapeHtml(quotaPercentText(main))}</span>
      <span class="quota-row-meta" title="${meta}">${meta}</span>
      <span class="quota-row-extra">${todayBadge}${badge}${forecastHtml}</span>
    </div>`;
  };
  const renderQuotaRows = (quotas) => {
    const list = Array.isArray(quotas) ? quotas : [];
    const grouped = list.some((quota) => quota.product === 'antigravity');
    const windows = list.flatMap((quota) => quota.windows || []);
    if (!windows.length) {
      return '<div class="quota-note">暂无额度窗口数据，这里只统计用量</div>';
    }
    const buckets = new Map();
    windows.forEach((window) => {
      const period = quotaPeriod(window);
      if (!buckets.has(period)) buckets.set(period, []);
      buckets.get(period).push(window);
    });
    // 只渲染上游实际返回了窗口的周期，按规范顺序插入；缺的周期不占位，
    // 宁可多一行也不丢信息（额外的「日」或判不出的「其它」同样只在有窗口时出现）。
    // 中文注释：Antigravity 各模型分组的额度互相独立，不能只取最紧的一条，
    // 每个「分组 + 周期」单独一行。
    const rows = QUOTA_PERIOD_ORDER
      .filter((period) => buckets.has(period))
      .flatMap((period) => {
        const items = buckets.get(period);
        const label = quotaPeriodLabel(period);
        if (!grouped) return [renderQuotaRow(period, label, items)];
        return items.map((window) => renderQuotaRow(period, `${window.name} · ${label}`, [window]));
      });
    return `<div class="quota-rows">${rows.join('')}</div>`;
  };
  // 活动会话整块默认折叠，点击按钮再展开；折叠状态在 5 秒自动刷新之间保持。
  const expandedSessionTables = new Set();
  let focusedSession = { path: '', until: 0 };
  const renderSessionTable = (sessions, accountKey) => {
    if (!sessions || sessions.length === 0) {
      return '<div class="empty-state">没有活动会话</div>';
    }
    const renderRow = (session) => {
      const active = session.active !== false;
      const statusLabel = statusNames[session.status] || session.status || '未知';
      const status = escapeHtml(statusLabel);
      const cssStatus = active ? statusClass(session.status) : 'other';
      const pids = session.pids && session.pids.length ? session.pids.join(', ') : '无';
      const detail = session.last_error || '—';
      const usage = session.usage || {};
      const turns = usage.turns === undefined || usage.turns === null ? null : Number(usage.turns);
      const advice = usage.reminder
        ? `<div><span class="pill warn">建议开新会话</span></div>`
        : '';
      const usageCell = turns === null
        ? '<span class="muted">—</span>'
        : `${escapeHtml(String(turns))} 轮<div class="muted" title="上下文 ${escapeHtml(formatNumber(usage.context_tokens || 0))} · 累计 ${escapeHtml(formatNumber(usage.total_tokens || 0))}">上下文 ${escapeHtml(formatTokens(usage.context_tokens || 0))} · 累计 ${escapeHtml(formatTokens(usage.total_tokens || 0))}</div>${advice}`;
      const archive = session.archive || {};
      const archiveCell = !session.jsonl_path
        ? '<span class="muted">无 JSONL</span>'
        : archive.eligible
          ? `<button class="btn mini" type="button" data-archive-session="${escapeHtml(session.jsonl_path)}" title="把这个会话压缩归档（tar.gz，可恢复）">归档此会话</button>`
          : `<span class="muted" title="${escapeHtml(archive.reason || '当前不可归档')}">不可归档</span>`;
      const focused = Boolean(
        focusedSession.path
        && focusedSession.path === session.jsonl_path
        && Date.now() < focusedSession.until
      );
      const threadCount = Number(session.thread_count);
      const threadNote = threadCount > 1
        ? `<div class="muted">共 ${threadCount} 个线程</div>`
        : '';
      const endedNote = (!active && statusLabel !== '已结束')
        ? '<div class="cell-sub">已结束</div>'
        : '';
      return `<tr data-session-path="${escapeHtml(session.jsonl_path)}"${focused ? ' class="session-row-focus"' : ''}>
        <td><div class="session-id">${escapeHtml(session.session_id || session.thread_id)}</div><div class="muted">${escapeHtml(session.source)}</div>${threadNote}</td>
        <td><span class="pill ${cssStatus}">${status}</span>${endedNote}</td>
        <td>${escapeHtml(pids)}<div class="muted">${session.process_backed ? '已绑定 JSONL' : '无进程证据'}</div></td>
        <td class="usage-number">${usageCell}</td>
        <td class="cwd">${escapeHtml(session.cwd || '未知')}</td>
        <td class="event">${escapeHtml(session.last_event_type || '未知')}<div class="muted">${escapeHtml(formatTime(session.last_event_at))}</div></td>
        <td class="error-text">${escapeHtml(detail)}</td>
        <td>${archiveCell}</td>
      </tr>`;
    };
    const expanded = expandedSessionTables.has(accountKey);
    return `<div class="session-collapsible"${expanded ? '' : ' style="display:none"'}><div class="table-wrap session-table"><table>
      <thead><tr><th>会话</th><th>状态</th><th>进程</th><th>轮数 / 上下文</th><th>工作目录</th><th>最近事件</th><th>说明</th><th>归档</th></tr></thead>
      <tbody>${sessions.map(renderRow).join('')}</tbody>
    </table></div></div>
    <button class="session-toggle" type="button" data-session-toggle="${escapeHtml(accountKey)}" aria-expanded="${expanded}">${expanded ? '收起会话列表' : `展开 ${sessions.length} 个会话（含最近结束）`}</button>`;
  };
  let selectedUsagePeriod = 'today';
  let selectedUsageModel = '';
  let selectedUsageProject = '';
  // 中文注释：热力图默认看金额，和页面标题「用量与成本」的主指标一致。
  let selectedHeatmapMetric = 'cost';
  const heatmapMetrics = [
    { key: 'tokens', label: 'Token', value: (day) => Number(day && day.total_tokens || 0) },
    { key: 'requests', label: '请求', value: (day) => Number(day && day.requests || 0) },
    { key: 'cost', label: '费用', value: (day) => Number(day && day.estimated_cost_usd || 0) },
  ];
  // 用量统计维度共用同一份叶子聚合，只切换分组方式。
  const usageDimensions = [['account', '按账号'], ['agent', '按 Agent'], ['model', '按模型'], ['project', '按项目']];
  const usageDimensionLabels = Object.fromEntries(usageDimensions);
  let selectedUsageDimension = 'account';
  let selectedUsageAccount = '';
  let selectedUsageAgent = '';
  // 中文注释：一个账号可能用了几十个模型，全部铺开会把行撑得非常高；
  // 默认只列用量最大的前几个，展开状态记录在 Set 里（重新渲染后保持）。
  const USAGE_MODEL_PREVIEW = 3;
  const expandedUsageModelLists = new Set();
  let latestState = null;
  const STATE_POLL_TIMEOUT_MS = 15000;
  const STATE_REFRESH_TIMEOUT_MS = 45000;
  let latestUsageState = null;
  let latestHealthState = null;
  let usagePollTimer = 0;
  let usagePollSuspended = false;
  let latestInsightsState = null;
  let insightsPollTimer = 0;
  let insightsPollSuspended = false;
  let insightsPeriodDays = 'today';
  let quotaComparePeriod = '5h';
  let lastQuotaComparePayload = null;
  let quotaResizeTimer = 0;
  let mainRefreshTimer = 0;
  // 功能页：打开对应页面时才拉告警历史 / 用量检索 / 磁盘明细。
  const loadedSections = new Set();
  const sectionLoaders = {
    'alert-history': () => refreshAlertHistory(),
    'usage-search': () => refreshUsageSearch(),
    'prompt-search': () => refreshPromptSearch(),
    housekeeping: () => { refreshHousekeeping(); refreshProjectUsage(); }
  };
  const dashboardPages = window.__dashboardPages || { paths: {}, titles: {}, canonical: {}, aliases: {} };
  const currentPageId = () => document.documentElement.dataset.page || 'overview';
  const pageIdFromLocation = (pathname, hash) => {
    const path = (pathname || '/').replace(/\/+$/, '') || '/';
    const hashId = String(hash || '').replace(/^#/, '');
    if (hashId && dashboardPages.aliases && dashboardPages.aliases[hashId]) {
      return dashboardPages.aliases[hashId];
    }
    if (hashId && dashboardPages.canonical[hashId]) return hashId;
    if (dashboardPages.paths[path]) return dashboardPages.paths[path];
    return path === '/' ? 'overview' : '';
  };
  const scrollHashForLocation = (pathname, hash) => {
    const path = (pathname || '/').replace(/\/+$/, '') || '/';
    const hashId = String(hash || '').replace(/^#/, '');
    if (path === '/accounts' || hashId === 'accounts' || hashId === 'account-list') {
      return '#account-list';
    }
    return hash || '';
  };
  const urlForPage = (id, hash) => {
    const path = dashboardPages.canonical[id] || '/';
    const search = window.location.search || '';
    const fragment = hash && hash !== '#' ? (hash.charAt(0) === '#' ? hash : `#${hash}`) : '';
    return `${path}${search}${fragment}`;
  };
  const ensureSectionLoaded = (id) => {
    if (sectionLoaders[id] && !loadedSections.has(id)) {
      loadedSections.add(id);
      sectionLoaders[id]();
    }
  };
  const showPage = (id, options) => {
    const settings = options || {};
    if (!id || id === 'settings' || !dashboardPages.canonical[id]) return;
    document.documentElement.dataset.page = id;
    const breadcrumb = document.getElementById('page-breadcrumb');
    const title = dashboardPages.titles[id] || '总览';
    if (breadcrumb) breadcrumb.textContent = title;
    document.title = `${title} - Token Monitor`;
    ensureSectionLoaded(id);
    if (id === 'quota-compare') refreshQuotaCompare();
    const nextUrl = urlForPage(id, settings.hash);
    if (settings.push) {
      window.history.pushState({ page: id }, '', nextUrl);
    } else if (settings.replace !== false) {
      window.history.replaceState({ page: id }, '', nextUrl);
    }
    const hashId = String(settings.hash || '').replace(/^#/, '');
    if (hashId) {
      const target = document.getElementById(hashId === 'accounts' ? 'account-list' : hashId);
      if (target) target.scrollIntoView();
      else window.scrollTo(0, 0);
    } else {
      window.scrollTo(0, 0);
    }
  };
  const applyLocation = (options) => {
    const settings = options || {};
    const hash = scrollHashForLocation(window.location.pathname, window.location.hash);
    const id = pageIdFromLocation(window.location.pathname, window.location.hash) || 'overview';
    showPage(id, { ...settings, hash });
  };
  const usagePeriodOrder = ['today', 'seven_days', 'month', 'year'];
  const usageTokenFields = [
    'input_tokens', 'cached_input_tokens', 'cache_write_input_tokens',
    'output_tokens', 'reasoning_output_tokens', 'total_tokens'
  ];
  const distinctSorted = (values) => [...new Set(values.filter((value) => value))].sort();
  const sumNullable = (items, key) => {
    const values = items.map((item) => item[key]).filter((value) => value !== null && value !== undefined);
    return values.length ? values.reduce((sum, value) => sum + Number(value), 0) : null;
  };
  const sumUsageModels = (models) => {
    const summary = {};
    usageTokenFields.forEach((field) => {
      summary[field] = models.reduce((sum, model) => sum + Number(model[field] || 0), 0);
    });
    summary.models = models;
    summary.estimated_credits = sumNullable(models, 'estimated_credits');
    summary.estimated_cost_usd = sumNullable(models, 'estimated_cost_usd');
    summary.api_equivalent_cost_usd = sumNullable(models, 'api_equivalent_cost_usd');
    summary.cache_savings_usd = sumNullable(models, 'cache_savings_usd');
    summary.subscription_cost_usd = null;
    summary.unpriced_models = distinctSorted(models.filter((model) => (
      !model.api_pricing_known
    )).map((model) => model.model));
    return summary;
  };
  // 从 Agent 的项目中提取模型，旧快照沿用账号项目中的模型。
  const usageLeafModels = (account) => {
    const leaves = [];
    const agents = Array.isArray(account.agents) ? account.agents : [account];
    agents.forEach((agent) => {
      const product = agent === account ? '' : agent.product;
      const productLabel = agent === account ? '' : agent.product_label;
      if (selectedUsageAgent && product !== selectedUsageAgent) return;
      const projects = Array.isArray(agent.projects) && agent.projects.length
        ? agent.projects
        : [{ project: '', models: agent.models || [] }];
      projects.forEach((project) => {
        const projectName = project.project || '';
        if (selectedUsageProject && projectName !== selectedUsageProject) return;
        (project.models || []).forEach((model) => {
          if (selectedUsageModel && model.model !== selectedUsageModel) return;
          leaves.push({ model, project: projectName, product, productLabel });
        });
      });
    });
    return leaves;
  };
  const usageAccountName = (account) => account.account || account.account_id || '未知账号';
  const usageAccountMatches = (account) => (
    !selectedUsageAccount || usageAccountName(account) === selectedUsageAccount
  );
  const usageGroups = (accounts, dimension) => {
    const groups = new Map();
    accounts.forEach(({ account, leaves }) => {
      const name = usageAccountName(account);
      leaves.forEach((leaf) => {
        let key = name;
        if (dimension === 'agent') key = leaf.productLabel || '未知 Agent';
        if (dimension === 'model') key = leaf.model.model || '未知模型';
        if (dimension === 'project') key = leaf.project || '未知项目';
        let group = groups.get(key);
        if (!group) {
          group = {
            key,
            models: [],
            accounts: new Map(),
            profiles: new Set(),
            products: new Set(),
            accountId: account.account_id || '',
          };
          groups.set(key, group);
        }
        if (!group.accountId && account.account_id) group.accountId = account.account_id;
        group.models.push(leaf.model);
        group.accounts.set(name, (group.accounts.get(name) || 0) + Number(leaf.model.total_tokens || 0));
        (account.profiles || []).forEach((profile) => group.profiles.add(profile));
        const products = leaf.productLabel ? [leaf.productLabel] : account.products || [];
        products.forEach((product) => group.products.add(product));
      });
    });
    return [...groups.values()].map((group) => ({
      ...group,
      stats: sumUsageModels(group.models),
      accountList: [...group.accounts.entries()].sort((a, b) => b[1] - a[1]).map((item) => item[0]),
    }));
  };
  const usageTagLine = (values, fallback) => {
    const items = [...values].filter((item) => item);
    return items.length ? items.join(' · ') : fallback;
  };
  const usageAccountSubLabel = (group) => usageTagLine(
    group.products,
    usageTagLine(group.profiles, '未知 profile'),
  );
  // 中文注释：产品展示名与「账号与额度」卡片共用同一套映射（Codex / Grok / Kimi /
  // DeepSeek Harness / Command Code / Claude Code），避免两处叫法不一致。
  const accountProductLabel = (account) => {
    const profiles = (account && account.profiles) || [];
    const matches = (id) => account && (account.product === id || profiles.some((profile) => (typeof profile === 'string' ? profile : profile.name) === id));
    return matches('kimi') ? 'Kimi'
      : matches('grok') ? 'Grok'
        : matches('dsh') ? 'DeepSeek Harness'
          : matches('command-code') ? 'Command Code'
            : matches('claude') ? 'Claude Code'
              : matches('antigravity') ? 'Antigravity'
                : 'Codex';
  };
  // 中文注释：profile 名称（claude / codex）在多个数据目录下会重复；补上目录名，
  // 用户才能一眼区分 ~/.claude 与 ~/.claude-work 这类同产品账号。
  const accountProfileLabel = (profile) => {
    if (typeof profile === 'string') return profile;
    const name = (profile && profile.name) || '';
    const home = String((profile && profile.codex_home) || '');
    const directory = home.split(/[\\/]/).filter(Boolean).pop() || '';
    return directory && directory !== name ? `${name} (${directory})` : name;
  };
  // 账号 → 产品 · 套餐：套餐取自 /api/state（与卡片同源、同一套展示名归一化）。
  const usageAccountSubscriptions = () => {
    const map = new Map();
    const accounts = (latestState && Array.isArray(latestState.accounts)) ? latestState.accounts : [];
    const quotas = (latestState && Array.isArray(latestState.quotas)) ? latestState.quotas : [];
    accounts.forEach((account) => {
      const plans = distinctSorted(
        quotas
          .filter((quota) => (quota.account || 'codex') === account.name)
          .map((quota) => planLabel(quota.plan_type))
          .concat([planLabel(account.plan_type)]),
      );
      map.set(account.name, { product: accountProductLabel(account), plan: plans.join(' / ') });
    });
    return map;
  };
  // 账号成本排行的标签：`Codex · Plus/账号 ID`，与卡片标题同源。
  const usageAccountRankingLabel = (group, subscriptions) => {
    const meta = (subscriptions || usageAccountSubscriptions()).get(group.key) || {};
    const product = meta.product || usageTagLine(group.products, '未知产品');
    const subscription = meta.plan ? `${product} · ${meta.plan}` : product;
    const accountId = group.accountId || group.key;
    const suffix = accountId && accountId.toLowerCase() !== product.toLowerCase()
      ? `<span class="muted">/${escapeHtml(accountId)}</span>`
      : '';
    return `${escapeHtml(subscription)}${suffix}`;
  };
  const usageContributorLabel = (group) => {
    const names = group.accountList || [];
    if (!names.length) return '';
    return names.length === 1 ? names[0] : `${names[0]} 等 ${names.length} 个账号`;
  };
  const usageSortByCost = (groups) => [...groups].sort((a, b) => {
    const left = Number(a.stats.estimated_cost_usd || 0);
    const right = Number(b.stats.estimated_cost_usd || 0);
    if (left !== right) return right - left;
    return Number(b.stats.total_tokens || 0) - Number(a.stats.total_tokens || 0);
  });
  const renderUsageRanking = (title, hint, groups, labelOf) => {
    const ranked = usageSortByCost(groups).filter((group) => Number(group.stats.estimated_cost_usd || 0) > 0);
    if (!ranked.length) return '';
    const total = ranked.reduce((sum, group) => sum + Number(group.stats.estimated_cost_usd || 0), 0);
    const max = Number(ranked[0].stats.estimated_cost_usd) || 1;
    const top = ranked.slice(0, 5);
    const items = top.map((group) => {
      const cost = Number(group.stats.estimated_cost_usd || 0);
      const share = total > 0 ? (cost / total) * 100 : 0;
      const width = Math.max(3, Math.round((cost / max) * 100));
      return `<div class="top-project"><div class="top-project-row"><span class="top-project-label">${labelOf(group)}</span><span class="top-project-value">${escapeHtml(formatUsdCompact(cost))} · ${share.toFixed(1)}%</span></div><div class="bar"><span style="width:${width}%"></span></div></div>`;
    }).join('');
    return `<div class="usage-top-projects"><div class="usage-trend-head"><span>${escapeHtml(title)} Top ${top.length}</span><span class="muted">${escapeHtml(hint)}</span></div>${items}</div>`;
  };
  const usageFilterControls = (periods) => {
    const models = distinctSorted(periods.flatMap((period) => (period.accounts || []).flatMap((account) => (account.models || []).map((model) => model.model))));
    const projects = distinctSorted(periods.flatMap((period) => (period.accounts || []).flatMap((account) => (account.projects || []).map((project) => project.project))));
    const accounts = distinctSorted(periods.flatMap((period) => (period.accounts || []).map((account) => account.account || account.account_id)));
    // 选项显示产品名，筛选值使用产品 ID。
    const agents = new Map(periods.flatMap((period) => (
      (period.accounts || []).flatMap((account) => (
        (account.agents || []).map((agent) => [agent.product, agent.product_label])
      ))
    )));
    if (!models.includes(selectedUsageModel)) selectedUsageModel = '';
    if (!projects.includes(selectedUsageProject)) selectedUsageProject = '';
    if (!accounts.includes(selectedUsageAccount)) selectedUsageAccount = '';
    if (!agents.has(selectedUsageAgent)) selectedUsageAgent = '';
    const agentOptions = ['<option value="">全部 Agent</option>', ...[...agents]
      .sort((a, b) => a[1].localeCompare(b[1]))
      .map(([product, label]) => `<option value="${escapeHtml(product)}"${product === selectedUsageAgent ? ' selected' : ''}>${escapeHtml(label)}</option>`)
    ].join('');
    const modelOptions = [`<option value="">全部模型</option>`, ...models.map((model) => `<option value="${escapeHtml(model)}"${model === selectedUsageModel ? ' selected' : ''}>${escapeHtml(model)}</option>`)].join('');
    const projectOptions = [`<option value="">全部项目</option>`, ...projects.map((project) => `<option value="${escapeHtml(project)}"${project === selectedUsageProject ? ' selected' : ''}>${escapeHtml(project)}</option>`)].join('');
    const accountOptions = [`<option value="">全部账号</option>`, ...accounts.map((account) => `<option value="${escapeHtml(account)}"${account === selectedUsageAccount ? ' selected' : ''}>${escapeHtml(account)}</option>`)].join('');
    return `<div class="usage-filters">
      <label class="usage-filter">Agent<select id="usage-agent-filter">${agentOptions}</select></label>
      <label class="usage-filter">账号<select id="usage-account-filter">${accountOptions}</select></label>
      <label class="usage-filter">模型<select id="usage-model-filter">${modelOptions}</select></label>
      <label class="usage-filter">项目 / 工作目录<select id="usage-project-filter">${projectOptions}</select></label>
    </div>`;
  };
  const updateSpendFromUsage = (usage) => {
    if (!usage || (usage.indexing && usage.indexing.complete === false)) {
      document.getElementById('spend-count').textContent = '索引中';
      return;
    }
    const periods = usage && Array.isArray(usage.periods) ? usage.periods : [];
    const today = periods.find((period) => period.key === 'today');
    const todayCost = today ? sumNullable(today.accounts || [], 'estimated_cost_usd') : null;
    document.getElementById('spend-count').textContent = formatUsdCompact(todayCost);
  };
  const monthCost = (periods) => {
    const month = (periods || []).find((period) => period.key === 'month');
    return month ? sumNullable(month.accounts || [], 'estimated_cost_usd') : null;
  };
  const budgetUsd = () => {
    if (!latestState || latestState.budget_usd === null || latestState.budget_usd === undefined) return null;
    const value = Number(latestState.budget_usd);
    return value > 0 ? value : null;
  };
  // 配额耗尽 / 超 90% 与预算超 80% 的告警横幅，随 5 秒状态轮询刷新。
  // 横幅在各功能页顶部共用，点击可跳到对应页面。
  const renderSectionSummaries = (state) => {
    const alertHistory = (state && state.alert_history) || {};
    const alertSummary = document.getElementById('alert-history-summary');
    if (alertSummary) {
      alertSummary.textContent = alertHistory.available
        ? `未读 ${formatNumber(alertHistory.unread)} 条 · 共 ${formatNumber(alertHistory.total)} 条 · 最近 ${formatTime(alertHistory.last_alert_at)}`
        : '告警历史暂不可用（监控进程未启用落盘）';
    }
    const usageIndex = (state && state.usage_index) || {};
    const usageSummary = document.getElementById('usage-search-summary');
    if (usageSummary) {
      usageSummary.textContent = usageIndex.available
        ? `索引 ${formatNumber(usageIndex.records)} 条记录 / ${formatNumber(usageIndex.sessions)} 个会话 · ${formatNumber(usageIndex.models)} 个模型 · ${formatNumber(usageIndex.accounts)} 个账号 · ${formatDay(usageIndex.first_at)} ~ ${formatDay(usageIndex.last_at)}`
        : '用量索引还是空的，先让 daemon 完成一次索引';
    }
    const housekeeping = (state && state.housekeeping) || {};
    const housekeepingSummary = document.getElementById('housekeeping-summary');
    if (housekeepingSummary) {
      const totals = housekeeping.totals || {};
      const preview = housekeeping.preview || {};
      housekeepingSummary.textContent = housekeeping.available
        ? `合计 ${formatDataSize(totals.bytes || 0)} · 会话文件 ${formatDataSize(totals.session_bytes || 0)}（${formatNumber(totals.session_files || 0)} 个）· ${formatNumber(preview.count || 0)} 个可归档 · ${formatNumber((housekeeping.reminders || []).length)} 条磁盘提醒`
        : '磁盘统计不可用（监控进程未启动扫描）';
    }
  };
  // 顶部关注区：把额度、流量、预算、磁盘和长会话提醒收敛成可跳转的紧凑行。
  const ALERT_VISIBLE_ROWS = 3;
  let expandedAlerts = false;
  // 中文注释：已读 / 忽略只记在本机浏览器。key 带条件指纹，变严重或进入新周期会重新提醒。
  const ALERT_DISMISS_KEY = 'a-token-monitor-attention-dismissed';
  const ALERT_RESET_JITTER_SECONDS = 60;
  const ALERT_DISMISS_TTL_MS = 90 * 24 * 3600 * 1000;
  let showIgnoredAlerts = false;
  let lastAlertHtml = '';
  // 本地存储不可用时退回内存，本次打开页面期间按钮仍然有效。
  let alertDismissalFallback = null;
  const loadAlertDismissals = () => {
    if (alertDismissalFallback) return alertDismissalFallback;
    try {
      const parsed = JSON.parse(window.localStorage.getItem(ALERT_DISMISS_KEY) || '{}');
      return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : {};
    } catch (error) {
      return {};
    }
  };
  const saveAlertDismissals = (dismissals) => {
    try {
      window.localStorage.setItem(ALERT_DISMISS_KEY, JSON.stringify(dismissals));
      alertDismissalFallback = null;
    } catch (error) {
      alertDismissalFallback = dismissals;
    }
  };
  const setAlertDismissal = (key, state) => {
    const dismissals = loadAlertDismissals();
    if (state) dismissals[key] = { state, at: Date.now() };
    else delete dismissals[key];
    saveAlertDismissals(dismissals);
  };
  // 重置时间会有几秒抖动，容差内沿用已记录的 key。
  const quotaAlertKey = (prefix, resetsAt, dismissals) => {
    const current = Number(resetsAt || 0);
    const known = Object.keys(dismissals).find((key) => key.startsWith(prefix)
      && Math.abs(Number(key.slice(prefix.length)) - current) <= ALERT_RESET_JITTER_SECONDS);
    return known || `${prefix}${current}`;
  };
  // 只清理数据源已经读到、但提醒不再出现的记录；刚打开页面时用量和磁盘数据
  // 还没到，不能把对应的记录当成过期删掉。长期不出现的记录按时间兜底清理。
  const pruneAlertDismissals = (dismissals, alerts, readyScopes) => {
    const present = new Set(alerts.map((alert) => alert.key));
    const now = Date.now();
    const stale = Object.keys(dismissals).filter((key) => !present.has(key)
      && (readyScopes.some((scope) => key.startsWith(scope))
        || now - Number(dismissals[key]?.at || 0) > ALERT_DISMISS_TTL_MS));
    if (!stale.length) return;
    stale.forEach((key) => delete dismissals[key]);
    saveAlertDismissals(dismissals);
  };
  const alertRow = (alert) => {
    const key = escapeHtml(alert.key);
    const button = (action, label) => `<button class="btn mini" type="button" data-attention-action="${action}" data-attention-key="${key}">${label}</button>`;
    const buttons = alert.state === 'ignored'
      ? button('restore', '恢复')
      : `${alert.state === 'read' ? button('restore', '标为未读') : button('read', '已读')}${button('ignore', '忽略')}`;
    const focusAttrs = alert.focusPath != null
      ? ` data-session-focus-path="${escapeHtml(alert.focusPath)}" data-session-focus-account="${escapeHtml(alert.focusAccount || 'codex')}"`
      : '';
    return `<div class="alert-row ${alert.level}${alert.state === 'unread' ? '' : ' is-read'}" role="status">
        <span class="alert-accent" aria-hidden="true"></span>
        <div class="alert-body">
          <div class="alert-title">${escapeHtml(alert.title)}</div>
          ${alert.detail ? `<div class="alert-detail">${escapeHtml(alert.detail)}</div>` : ''}
        </div>
        <div class="alert-row-tools">${alert.href ? `<a class="alert-link" href="${escapeHtml(alert.href)}"${focusAttrs}>${escapeHtml(alert.link || '查看')}</a>` : ''}${buttons}</div>
      </div>`;
  };
  const renderAlerts = () => {
    const container = document.getElementById('alert-list');
    if (!container) return;
    const alerts = [];
    const dismissals = loadAlertDismissals();
    const readyScopes = latestState ? ['traffic|'] : [];
    const quotas = latestState && Array.isArray(latestState.quotas) ? latestState.quotas : [];
    quotas.forEach((quota) => {
      const account = quota.account || 'codex';
      (quota.windows || []).forEach((window) => {
        const label = `${account} · ${window.limit_id}/${window.name}`;
        const percent = Number(window.used_percent);
        const scope = `quota|${quota.product || ''}|${account}|${window.limit_id}/${window.name}|`;
        if (window.is_exhausted || (window.used_percent !== null && window.used_percent !== undefined)) {
          readyScopes.push(scope);
        }
        if (window.is_exhausted) {
          alerts.push({
            key: quotaAlertKey(`${scope}exhausted|`, window.resets_at, dismissals),
            level: 'danger',
            title: `${label} 额度已耗尽`,
            detail: `重置时间 ${formatReset(window.resets_at)}`,
            href: '/#account-list',
            link: '查看额度'
          });
        } else if (window.used_percent !== null && window.used_percent !== undefined && !Number.isNaN(percent) && percent >= 90) {
          alerts.push({
            key: quotaAlertKey(`${scope}warn|`, window.resets_at, dismissals),
            level: 'warn',
            title: `${label} 已使用 ${percent.toFixed(1)}%`,
            detail: '接近额度上限，注意剩余用量',
            href: '/#account-list',
            link: '查看额度'
          });
        }
      });
    });
    const traffic = (latestState && latestState.traffic) || {};
    (traffic.alerts || []).forEach((alert) => {
      if (!alert || !alert.message) return;
      alerts.push({
        // 用事件时间而不是文案：文案随界面语言变化，且同样内容的新事件应重新提醒。
        key: `traffic|${alert.kind}|${alert.remote || ''}|${alert.pid}|${alert.observed_at}`,
        level: alert.level === 'danger' ? 'danger' : 'warn',
        title: alert.message,
        detail: `${alert.kind === 'burst' ? '突发窗口' : '累计窗口'} · 对端 ${alert.remote || '未知'}`,
        href: '/alerts',
        link: '查看告警历史'
      });
    });
    const budget = budgetUsd();
    if (budget !== null && latestUsageState && latestUsageState.usage) {
      const spent = monthCost(latestUsageState.usage.periods);
      if (spent !== null) {
        const ratio = (spent / budget) * 100;
        const month = new Intl.DateTimeFormat('en-CA', { ...timeZoneOptions(), year: 'numeric', month: '2-digit' }).format(new Date());
        const key = `budget|${month}|${ratio >= 100 ? 'danger' : 'warn'}`;
        // 索引未完成时金额偏低，不能据此清理记录。
        if (latestUsageState.usage.indexing?.complete !== false) readyScopes.push('budget|');
        if (ratio >= 100) {
          alerts.push({ key, level: 'danger', title: `本月 API 等价金额 ${formatUsdCompact(spent)} 已超预算`, detail: `月预算 ${formatUsdCompact(budget)}（${ratio.toFixed(0)}%）`, href: '/usage', link: '查看用量' });
        } else if (ratio >= 80) {
          alerts.push({ key, level: 'warn', title: `本月 API 等价金额 ${formatUsdCompact(spent)} 已达预算 ${ratio.toFixed(0)}%`, detail: `月预算 ${formatUsdCompact(budget)}`, href: '/usage', link: '查看用量' });
        }
      }
    }
    const housekeeping = (latestState && latestState.housekeeping) || {};
    if (housekeeping.available) readyScopes.push('disk|');
    (housekeeping.reminders || []).forEach((reminder) => {
      alerts.push({
        // 标题里带占用大小，会随目录增长不断变化，所以用目录路径和级别。
        key: `disk|${reminder.path || 'total'}|${reminder.level}`,
        level: reminder.level === 'danger' ? 'danger' : 'warn',
        title: reminder.title || reminder.message,
        detail: reminder.detail || '',
        href: '/disk',
        link: '查看磁盘与会话管理'
      });
    });
    const sessionAdvice = (latestState && latestState.session_advice) || {};
    if (latestState?.usage_index?.available) readyScopes.push('session|');
    (sessionAdvice.sessions || []).forEach((reminder) => {
      alerts.push({
        key: `session|${reminder.session_id || reminder.title}`,
        level: 'warn',
        title: reminder.title || reminder.message,
        detail: reminder.detail || '',
        href: '/#account-list',
        link: '查看会话',
        focusPath: reminder.path || '',
        focusAccount: reminder.account || 'codex'
      });
    });
    const configuredAccounts = (latestState && Array.isArray(latestState.accounts)) ? latestState.accounts : [];
    configuredAccounts.forEach((account) => {
      const reset = account && account.banked_resets;
      if (!reset) return;
      const scope = `reset|${account.product || ''}|${account.account_id || account.name || ''}|`;
      readyScopes.push(scope);
      if (reset.level !== 'warn' && reset.level !== 'expired') return;
      const name = account.name || account.account_id || '账号';
      alerts.push({
        key: `${scope}${reset.level}|${reset.nearest_expires_at || ''}`,
        level: reset.level === 'expired' ? 'danger' : 'warn',
        title: reset.level === 'expired'
          ? `${name} 的重置卡已过期`
          : `${name} 的重置卡即将过期`,
        detail: reset.nearest_expires_at ? `最近一张 ${formatResetExpiry(reset.nearest_expires_at)} 过期 · 共 ${reset.count} 张` : '',
        href: '/#account-list',
        link: '查看账号'
      });
    });
    pruneAlertDismissals(dismissals, alerts, readyScopes);
    const marked = alerts.map((alert) => ({ ...alert, state: dismissals[alert.key]?.state || 'unread' }));
    const unread = marked.filter((alert) => alert.state === 'unread');
    const read = marked.filter((alert) => alert.state === 'read');
    const ignored = marked.filter((alert) => alert.state === 'ignored');
    if (!ignored.length) showIgnoredAlerts = false;
    let html = '';
    if (marked.length) {
      // 折叠只限制未读行数；已读行排在后面，仍然可见。
      const visibleUnread = expandedAlerts ? unread : unread.slice(0, ALERT_VISIBLE_ROWS);
      const rows = [...visibleUnread, ...read, ...(showIgnoredAlerts ? ignored : [])].map(alertRow).join('');
      const rest = unread.length - visibleUnread.length;
      const shown = unread.length + read.length;
      let count = '全部已处理';
      if (unread.length) count = `${shown} 条 · 未读 ${unread.length}`;
      else if (shown) count = `${shown} 条 · 全部已处理`;
      const ignoredToggle = ignored.length
        ? `<button class="btn mini" type="button" data-attention-action="toggle-ignored" aria-expanded="${showIgnoredAlerts}">已忽略 ${ignored.length} 条</button>`
        : '';
      const toggle = unread.length > ALERT_VISIBLE_ROWS
        ? `<button id="alert-toggle-button" class="btn mini" type="button" data-attention-action="toggle-rows">${rest > 0 ? `展开其余 ${rest} 条` : '收起'}</button>`
        : '';
      html = `<div class="alert-head"><span>需要关注</span><span class="section-count">${count}</span><span class="alert-head-spacer"></span>${ignoredToggle}${toggle}</div>${rows}`;
    }
    // 内容没变就不重建节点，避免 5 秒轮询打断焦点和点击。
    if (html !== lastAlertHtml) {
      container.innerHTML = html;
      lastAlertHtml = html;
    }
  };
  // 中文注释：长会话提醒带着 jsonl 路径。点「查看会话」时切到总览、展开对应账号的
  // 会话表，滚到那一行并短暂高亮；5 秒刷新后展开状态仍在，高亮跟有效期走。
  const focusSessionRow = (account, path) => {
    showPage('overview', { push: true, hash: '#account-list' });
    const accountKey = account || 'codex';
    expandedSessionTables.add(accountKey);
    focusedSession = { path: path || '', until: Date.now() + 4000 };
    if (latestState) renderAccounts(latestState);
    const list = document.getElementById('account-list');
    if (!list) return;
    const cssEscape = (value) => (
      typeof CSS !== 'undefined' && typeof CSS.escape === 'function'
        ? CSS.escape(value)
        : String(value).replace(/\\/g, '\\\\').replace(/"/g, '\\"')
    );
    const row = path ? list.querySelector(`tr[data-session-path="${cssEscape(path)}"]`) : null;
    if (row && typeof row.scrollIntoView === 'function') {
      row.scrollIntoView({ block: 'center' });
      return;
    }
    const card = list.querySelector(`.account-block[data-account-name="${cssEscape(accountKey)}"]`);
    const sessionArea = card && (
      card.querySelector('.session-table')
      || card.querySelector('.session-toggle')
      || card
    );
    if (sessionArea && typeof sessionArea.scrollIntoView === 'function') {
      sessionArea.scrollIntoView({ block: 'center' });
      return;
    }
    if (typeof list.scrollIntoView === 'function') list.scrollIntoView();
  };
  // 按钮随轮询重建，点击统一在容器上处理。
  document.getElementById('alert-list')?.addEventListener('click', (event) => {
    const focusLink = event.target.closest('[data-session-focus-path]');
    if (focusLink) {
      event.preventDefault();
      focusSessionRow(
        focusLink.dataset.sessionFocusAccount || 'codex',
        focusLink.dataset.sessionFocusPath || ''
      );
      return;
    }
    const button = event.target.closest('[data-attention-action]');
    if (!button) return;
    const action = button.dataset.attentionAction;
    const key = button.dataset.attentionKey;
    if (action === 'toggle-rows') expandedAlerts = !expandedAlerts;
    else if (action === 'toggle-ignored') showIgnoredAlerts = !showIgnoredAlerts;
    else if (action === 'read') setAlertDismissal(key, 'read');
    else if (action === 'ignore') setAlertDismissal(key, 'ignored');
    else if (action === 'restore') setAlertDismissal(key, null);
    renderAlerts();
  });
  // 中文注释：53 周 × 7 天固定网格，后端已经把起点对齐到周一；这里只负责
  // 按指标分档着色、月份/星期标签和悬浮明细，缺的日期由后端补零。
  const parseHeatmapDate = (value) => {
    const parts = String(value || '').split('-').map(Number);
    if (parts.length !== 3 || parts.some((part) => !Number.isFinite(part))) return null;
    return new Date(parts[0], parts[1] - 1, parts[2]);
  };
  const heatmapThresholds = (values) => {
    const positive = values.filter((value) => value > 0).sort((left, right) => left - right);
    if (!positive.length) return [0, 0, 0];
    const pick = (share) => positive[Math.min(positive.length - 1, Math.max(0, Math.ceil(positive.length * share) - 1))];
    return [pick(0.25), pick(0.5), pick(0.75)];
  };
  const heatmapLevel = (value, thresholds) => {
    if (!(value > 0)) return 0;
    if (value <= thresholds[0]) return 1;
    if (value <= thresholds[1]) return 2;
    if (value <= thresholds[2]) return 3;
    return 4;
  };
  const renderUsageHeatmap = (days) => {
    if (!Array.isArray(days) || !days.length) return '';
    const metric = heatmapMetrics.find((item) => item.key === selectedHeatmapMetric) || heatmapMetrics[heatmapMetrics.length - 1];
    const thresholds = heatmapThresholds(days.map((day) => metric.value(day)));
    const weeks = Math.ceil(days.length / 7);
    const locale = document.documentElement.lang === 'en' ? 'en-US' : 'zh-CN';
    // 中文注释：星期与月份标签来自服务端给的自然日（已经按生效时区切好），
    // 用浏览器本地时区格式化即可；「今天」才需要按生效时区算。
    const weekdayFormat = new Intl.DateTimeFormat(locale, { weekday: 'short' });
    const monthFormat = new Intl.DateTimeFormat(locale, { month: 'short' });
    const todayKey = new Intl.DateTimeFormat('sv-SE', timeZoneOptions()).format(new Date());
    const firstDate = parseHeatmapDate(days[0] && days[0].date);
    let previousMonth = '';
    const cells = [];
    days.forEach((day, index) => {
      const week = Math.floor(index / 7);
      const row = index % 7;
      const date = parseHeatmapDate(day && day.date);
      // 中文注释：星期标签和格子放在同一张网格里（第一列），格子随卡片宽度拉伸时
      // 行高由 aspect-ratio 决定，标签自动逐行对齐；粘在左侧方便窄屏横向滚动。
      if (index < 7 && index % 2 === 0 && firstDate) {
        const weekday = new Date(firstDate);
        weekday.setDate(firstDate.getDate() + index);
        cells.push(`<span class="heatmap-weekday" style="grid-column:1;grid-row:${index + 2}" aria-hidden="true">${escapeHtml(weekdayFormat.format(weekday))}</span>`);
      }
      if (row === 0 && date) {
        const monthKey = `${date.getFullYear()}-${date.getMonth()}`;
        if (monthKey !== previousMonth) {
          previousMonth = monthKey;
          cells.push(`<span class="heatmap-month" style="grid-column:${week + 2};grid-row:1">${escapeHtml(monthFormat.format(date))}</span>`);
        }
      }
      const value = metric.value(day);
      const classes = ['heatmap-cell', `level-${heatmapLevel(value, thresholds)}`];
      if (day && day.future) classes.push('is-future');
      if (day && day.date === todayKey) classes.push('is-today');
      const unpriced = day && day.has_unpriced ? '（含未定价模型）' : '';
      const title = `${day && day.date || ''} · ${formatNumber(day && day.requests || 0)} 次请求 · ${formatTokens(day && day.total_tokens || 0)} tokens · ${formatUsdCompact(day && day.estimated_cost_usd)}${unpriced}`;
      cells.push(`<span class="${classes.join(' ')}" style="grid-column:${week + 2};grid-row:${row + 2}" title="${escapeHtml(title)}"></span>`);
    });
    const tabs = heatmapMetrics.map((item) => {
      const selected = item.key === metric.key;
      return `<button class="usage-heatmap-tab${selected ? ' selected' : ''}" type="button" aria-pressed="${selected ? 'true' : 'false'}" data-heatmap-metric="${escapeHtml(item.key)}">${escapeHtml(item.label)}</button>`;
    }).join('');
    const legend = [0, 1, 2, 3, 4].map((level) => `<span class="heatmap-cell level-${level}"></span>`).join('');
    return `<div class="usage-heatmap">
      <div class="usage-heatmap-head">
        <div><div class="usage-heatmap-title">用量热力图</div><div class="usage-heatmap-subtitle">最近 ${weeks} 周的每日用量</div></div>
        <div class="usage-heatmap-tabs" role="group" aria-label="切换热力图指标">${tabs}</div>
      </div>
      <div class="usage-heatmap-body">
        <div class="heatmap-scroll"><div class="heatmap-grid" style="grid-template-columns:max-content repeat(${weeks}, minmax(var(--heatmap-cell-min), 1fr))">${cells.join('')}</div></div>
      </div>
      <div class="heatmap-legend" aria-hidden="true"><span>少</span>${legend}<span>多</span></div>
    </div>`;
  };
  // 中文注释：柱状图本身没有刻度，这里生成与 .trend-chart 对齐的横轴
  // （同样的 flex 布局和 2px 间距，每个刻度格与柱子一一对应），
  // marks 指定在哪些格子显示文字；末尾标记（如「24」）靠右对齐。
  const trendAxisHtml = (count, marks) => {
    const cells = [];
    for (let index = 0; index < count; index += 1) {
      const mark = marks[index];
      const classes = mark && mark.side === 'end' ? ' class="trend-axis-end"' : '';
      cells.push(`<span${classes}>${mark ? escapeHtml(mark.text) : ''}</span>`);
    }
    return `<div class="trend-axis">${cells.join('')}</div>`;
  };
  const renderTrend = (daily) => {
    if (!Array.isArray(daily) || !daily.length) return '';
    const costs = daily.map((day) => Number(day && day.estimated_cost_usd) || 0);
    const maxCost = costs.reduce((max, value) => Math.max(max, value), 0);
    const total = costs.reduce((sum, value) => sum + value, 0);
    const todayKey = new Intl.DateTimeFormat('sv-SE', timeZoneOptions()).format(new Date());
    const bars = daily.map((day, index) => {
      const cost = costs[index];
      const height = maxCost > 0 ? Math.max(3, Math.round((cost / maxCost) * 100)) : 3;
      const classes = ['trend-bar'];
      if (day.date === todayKey) classes.push('today');
      if (cost <= 0) classes.push('empty');
      const unpriced = day.has_unpriced ? '（含未定价模型）' : '';
      const title = `${day.date} · ${formatUsdCompact(day.estimated_cost_usd)} · ${formatNumber(day.total_tokens)} tokens${unpriced}`;
      return `<div class="${classes.join(' ')}" style="height:${height}%" title="${escapeHtml(title)}"></div>`;
    }).join('');
    // 中文注释：日期轴只标首日、中间一日和末日，避免拥挤；date 是 YYYY-MM-DD。
    const dayMarks = {};
    const middleIndex = Math.floor((daily.length - 1) / 2);
    [0, middleIndex, daily.length - 1].forEach((index) => {
      dayMarks[index] = { text: String(daily[index].date || '').slice(5) };
    });
    dayMarks[daily.length - 1].side = 'end';
    const dayAxis = trendAxisHtml(daily.length, dayMarks);
    return `<div class="usage-trend"><div class="usage-trend-head"><span>近 ${daily.length} 天 API 等价金额趋势</span><span class="muted">合计 ${escapeHtml(formatUsdCompact(total))}</span></div><div class="trend-chart">${bars}</div>${dayAxis}</div>`;
  };
  // Kimi booster 钱包返回的是真实扣费（分），与本地按公开 API 价的估算并排展示。
  const renderKimiReconciliation = (periods) => {
    if (!latestState || !Array.isArray(latestState.quotas)) return '';
    const month = (periods || []).find((period) => period.key === 'month');
    const monthAccounts = month && Array.isArray(month.accounts) ? month.accounts : [];
    const lines = latestState.quotas.filter((quota) => quota.product === 'kimi').map((quota) => {
      const meta = quota.metadata || {};
      if (meta.booster_monthly_used_cents === undefined) return '';
      const symbol = meta.booster_currency === 'CNY' ? '¥' : '$';
      const formatMoney = (cents) => `${symbol}${(Number(cents || 0) / 100).toFixed(2)}`;
      const limitEnabled = meta.booster_monthly_charge_limit_enabled === 'true' && Number(meta.booster_monthly_charge_limit_cents || 0) > 0;
      const limitText = limitEnabled ? `（限额 ${formatMoney(meta.booster_monthly_charge_limit_cents)}）` : '';
      const accountUsage = monthAccounts.find((account) => account.account === quota.account);
      const estimate = accountUsage && accountUsage.estimated_cost_usd !== null && accountUsage.estimated_cost_usd !== undefined
        ? ` · 本地 API 等价估算 ${formatUsdCompact(accountUsage.estimated_cost_usd)}`
        : '';
      return `<div class="usage-note">Kimi 对账 · ${escapeHtml(quota.account || 'kimi')}：本月 booster 真实扣费 ${escapeHtml(formatMoney(meta.booster_monthly_used_cents))}${escapeHtml(limitText)}，余额 ${escapeHtml(formatMoney(meta.booster_balance_cents))}${escapeHtml(estimate)}</div>`;
    }).filter((line) => line);
    return lines.join('');
  };
  // Command Code 订阅返回真实名额扣费（美元），与本地 API 等价估算并排展示。
  const renderCommandCodeReconciliation = (periods) => {
    if (!latestState || !Array.isArray(latestState.quotas)) return '';
    const month = (periods || []).find((period) => period.key === 'month');
    const monthAccounts = month && Array.isArray(month.accounts) ? month.accounts : [];
    const lines = latestState.quotas.filter((quota) => quota.product === 'command-code').map((quota) => {
      const meta = quota.metadata || {};
      if (meta.period_credits_spent === undefined) return '';
      const parts = [`本月订阅扣费 $${meta.period_credits_spent}`, `剩余名额 $${meta.monthly_credits_remaining || '0.00'}`];
      if (meta.period_requests !== undefined) parts.push(`${meta.period_requests} 次请求`);
      if (meta.days_left !== undefined) parts.push(`${meta.days_left} 天后重置`);
      const accountUsage = monthAccounts.find((account) => account.account === quota.account);
      const estimate = accountUsage && accountUsage.estimated_cost_usd !== null && accountUsage.estimated_cost_usd !== undefined
        ? ` · 本地 API 等价估算 ${formatUsdCompact(accountUsage.estimated_cost_usd)}`
        : '';
      return `<div class="usage-note">Command Code 对账 · ${escapeHtml(quota.account || 'command-code')}：${escapeHtml(parts.join('，'))}${escapeHtml(estimate)}</div>`;
    }).filter((line) => line);
    return lines.join('');
  };
  const renderUsage = (state) => {
    const container = document.getElementById('usage-content');
    const usage = state.usage || {};
    const periods = Array.isArray(usage.periods) ? usage.periods : [];
    const indexing = usage.indexing || {};
    const duplicateFiles = Number(indexing.deduplicated_files || 0);
    const duplicateNote = duplicateFiles > 0
      ? `已忽略 ${duplicateFiles} 份重复会话（${formatBytes(indexing.deduplicated_bytes)}）。`
      : '';
    if (indexing.complete === false) {
      const percent = Number(indexing.percent || 0).toFixed(2);
      const remainingBytes = Math.max(0, Number(indexing.total_bytes || 0) - Number(indexing.indexed_bytes || 0));
      const bytesPerSec = Number(indexing.bytes_per_sec || 0);
      const etaSeconds = bytesPerSec > 0 ? Math.ceil(remainingBytes / bytesPerSec) : 0;
      const eta = etaSeconds > 0 ? `预计剩余约 ${etaSeconds} 秒。` : '正在后台继续索引。';
      container.innerHTML = `<div class="empty-state"><strong>历史索引进行中（${escapeHtml(percent)}%）</strong><br>已确认 ${escapeHtml(formatBytes(indexing.indexed_bytes))} / ${escapeHtml(formatBytes(indexing.total_bytes))}。完成前不显示 token 和金额。待处理 ${escapeHtml(indexing.pending_files ?? 0)} 个文件。${escapeHtml(duplicateNote)}${escapeHtml(eta)} 页面会自动更新，无需连点刷新。</div>`;
      return;
    }
    if (periods.length === 0) {
      container.innerHTML = '<div class="empty-state">暂无可读取的 session JSONL 用量记录</div>';
      return;
    }
    const period = periods.find((item) => item.key === selectedUsagePeriod) || periods[0];
    selectedUsagePeriod = period.key;
    const tabs = usagePeriodOrder.map((key) => {
      const item = periods.find((candidate) => candidate.key === key);
      if (!item) return '';
      const selected = item.key === selectedUsagePeriod ? ' selected' : '';
      const pressed = item.key === selectedUsagePeriod ? 'true' : 'false';
      return `<button class="usage-tab${selected}" type="button" aria-pressed="${pressed}" data-usage-period="${escapeHtml(item.key)}">${escapeHtml(item.label)}</button>`;
    }).join('');
    const accounts = Array.isArray(period.accounts) ? period.accounts : [];
    const filterControls = usageFilterControls(periods);
    const note = usage.pricing && usage.pricing.note
      ? usage.pricing.note
      : '金额为估算值，不代表 Plus 实际扣款。';
    const indexingNote = duplicateNote ? `${duplicateNote} ` : '';
    // 每次渲染只应用一次筛选，表格、统计和排行共用匹配的模型条目。
    const filteredAccounts = accounts.filter(usageAccountMatches)
      .map((account) => ({ account, leaves: usageLeafModels(account) }))
      .filter(({ leaves }) => leaves.length > 0);
    const dimensionTabs = usageDimensions.map(([key, label]) => {
      const selected = key === selectedUsageDimension;
      return `<button class="usage-tab${selected ? ' selected' : ''}" type="button" aria-pressed="${selected ? 'true' : 'false'}" data-usage-dimension="${escapeHtml(key)}">${escapeHtml(label)}</button>`;
    }).join('');
    // 各维度从相同的模型条目计算合计。
    const groups = usageSortByCost(usageGroups(filteredAccounts, selectedUsageDimension));
    const statsList = groups.map((group) => group.stats);
    const totalTokens = statsList.reduce((sum, stats) => sum + Number(stats.total_tokens || 0), 0);
    const totalCredits = sumNullable(statsList, 'estimated_credits');
    const totalUsd = sumNullable(statsList, 'estimated_cost_usd');
    const totalCacheSavings = sumNullable(statsList, 'cache_savings_usd');
    const savingsItem = totalCacheSavings !== null && totalCacheSavings > 0
      ? `<div class="usage-summary-item"><div class="usage-summary-label">缓存节省（等价）</div><div class="usage-summary-value" title="${escapeHtml(formatUsd(totalCacheSavings))}">≈ ${escapeHtml(formatUsdSummary(totalCacheSavings))}</div></div>`
      : '';
    const budget = budgetUsd();
    let budgetItem = '';
    if (budget !== null) {
      const monthSpent = monthCost(periods);
      const ratio = monthSpent !== null ? (monthSpent / budget) * 100 : 0;
      const level = ratio >= 100 ? 'danger' : ratio >= 80 ? 'warn' : '';
      budgetItem = `<div class="usage-summary-item"><div class="usage-summary-label">本月预算（已用 ${escapeHtml(ratio.toFixed(0))}%）</div><div class="usage-summary-value">${escapeHtml(formatUsdCompact(monthSpent))} / ${escapeHtml(formatUsdCompact(budget))}</div><div class="bar budget-bar"><span class="${level}" style="width:${Math.min(100, Math.max(0, ratio))}%"></span></div></div>`;
    }
    const summary = `<div class="usage-summary">
      <div class="usage-summary-item"><div class="usage-summary-label">匹配账号</div><div class="usage-summary-value">${formatNumber(filteredAccounts.length)}</div></div>
      <div class="usage-summary-item"><div class="usage-summary-label">总 token</div><div class="usage-summary-value" title="${escapeHtml(formatNumber(totalTokens))}">${formatTokens(totalTokens)}</div></div>
      <div class="usage-summary-item"><div class="usage-summary-label">API 等价金额</div><div class="usage-summary-value" title="${escapeHtml(formatUsd(totalUsd))}">${escapeHtml(formatUsdSummary(totalUsd))}</div></div>
      ${savingsItem}${budgetItem}
    </div>`;
    const dimensionHeaders = {
      account: '<tr><th>订阅 / 账号 ID</th><th>调用模型</th><th>输入 token</th><th>缓存输入</th><th>缓存写入</th><th>输出 token</th><th>推理输出</th><th>总 token</th><th>Plus credits（不可反推）</th><th>API 等价金额</th><th>占比</th></tr>',
      agent: '<tr><th>Agent</th><th>使用账号</th><th>输入 token</th><th>缓存输入</th><th>缓存写入</th><th>输出 token</th><th>推理输出</th><th>总 token</th><th>Plus credits（不可反推）</th><th>API 等价金额</th><th>占比</th></tr>',
      model: '<tr><th>模型</th><th>使用账号</th><th>输入 token</th><th>缓存输入</th><th>缓存写入</th><th>输出 token</th><th>推理输出</th><th>总 token</th><th>Plus credits（不可反推）</th><th>API 等价金额</th><th>占比</th></tr>',
      project: '<tr><th>项目 / 工作目录</th><th>账号</th><th>输入 token</th><th>缓存输入</th><th>缓存写入</th><th>输出 token</th><th>推理输出</th><th>总 token</th><th>Plus credits（不可反推）</th><th>API 等价金额</th><th>占比</th></tr>',
    };
    const shareText = (stats) => {
      if (totalUsd === null || totalUsd <= 0) return '—';
      const cost = stats.estimated_cost_usd;
      if (cost === null || cost === undefined) return '—';
      return `${((Number(cost) / totalUsd) * 100).toFixed(1)}%`;
    };
    const groupsFor = (dimension) => dimension === selectedUsageDimension
      ? groups
      : usageGroups(filteredAccounts, dimension);
    // 订阅（产品 · 套餐）从 /api/state 取一次，表格与排行共用同一份标签。
    const accountSubscriptions = usageAccountSubscriptions();
    const accountLabel = (group) => usageAccountRankingLabel(group, accountSubscriptions);
    const rows = groups.map((group) => {
      const stats = group.stats;
      // 账号下跨 Agent、跨项目的同名模型在预览中汇合为一项。
      const tokensByModel = new Map();
      if (selectedUsageDimension === 'account') {
        stats.models.forEach((model) => {
          tokensByModel.set(model.model, (tokensByModel.get(model.model) || 0) + Number(model.total_tokens || 0));
        });
      }
      const modelItems = [...tokensByModel].sort((left, right) => right[1] - left[1]);
      const modelsExpanded = expandedUsageModelLists.has(group.key);
      const visibleModels = modelsExpanded ? modelItems : modelItems.slice(0, USAGE_MODEL_PREVIEW);
      const hiddenModels = modelItems.length - visibleModels.length;
      const models = visibleModels.map(([model, tokens]) => `<div><span class="usage-model">${escapeHtml(model)}</span> · <span title="${escapeHtml(formatNumber(tokens))}">${formatTokens(tokens)}</span> tokens</div>`).join('');
      const modelsToggle = modelItems.length > USAGE_MODEL_PREVIEW
        ? `<button class="chip-button usage-models-toggle" type="button" data-usage-models="${escapeHtml(group.key)}" aria-expanded="${modelsExpanded ? 'true' : 'false'}">${modelsExpanded ? '收起模型' : `另有 ${hiddenModels} 个模型`}</button>`
        : '';
      const profiles = usageTagLine(group.profiles, '未知 profile');
      const pricingWarning = stats.unpriced_models && stats.unpriced_models.length
        ? `<div class="muted">未定价（未计入金额）：${escapeHtml(stats.unpriced_models.join(', '))}</div>`
        : '';
      let labelCell;
      if (selectedUsageDimension !== 'account') {
        labelCell = `<td><div>${escapeHtml(group.key)}</div><div class="muted">${escapeHtml(usageContributorLabel(group) || '未知账号')}</div></td>`;
      } else {
        // 中文注释：与账号成本排行同一份标签（产品 · 套餐/账号 ID），
        // 次要行保留 profile，用来区分同一账号下的多个登录目录。
        labelCell = `<td><div>${accountLabel(group)}</div><div class="muted">Profile：${escapeHtml(profiles)}</div></td>`;
      }
      const detailCell = selectedUsageDimension === 'account'
        ? `<td class="usage-models">${models || '<span class="muted">暂无模型</span>'}${modelsToggle}${pricingWarning}</td>`
        : `<td class="usage-models">${group.accountList.slice(0, 3).map((name) => `<div>${escapeHtml(name)}</div>`).join('')}${group.accountList.length > 3 ? `<div class="muted">等 ${group.accountList.length} 个账号</div>` : ''}${pricingWarning}</td>`;
      return `<tr>
        ${labelCell}
        ${detailCell}
        ${tokenCell(stats.input_tokens)}
        ${tokenCell(stats.cached_input_tokens)}
        ${tokenCell(stats.cache_write_input_tokens)}
        ${tokenCell(stats.output_tokens)}
        ${tokenCell(stats.reasoning_output_tokens)}
        ${tokenCell(stats.total_tokens)}
        <td class="usage-number">${formatCredits(stats.estimated_credits)}</td>
        <td class="usage-number">${formatUsd(stats.estimated_cost_usd)}</td>
        <td class="usage-number">${escapeHtml(shareText(stats))}</td>
      </tr>`;
    }).join('');
    const totalsRow = groups.length > 1
      ? `<tfoot><tr>
        <td>合计（${formatNumber(groups.length)} 组）</td>
        <td>${formatNumber(filteredAccounts.length)} 个账号</td>
        ${tokenCell(statsList.reduce((sum, stats) => sum + Number(stats.input_tokens || 0), 0))}
        ${tokenCell(statsList.reduce((sum, stats) => sum + Number(stats.cached_input_tokens || 0), 0))}
        ${tokenCell(statsList.reduce((sum, stats) => sum + Number(stats.cache_write_input_tokens || 0), 0))}
        ${tokenCell(statsList.reduce((sum, stats) => sum + Number(stats.output_tokens || 0), 0))}
        ${tokenCell(statsList.reduce((sum, stats) => sum + Number(stats.reasoning_output_tokens || 0), 0))}
        ${tokenCell(totalTokens)}
        <td class="usage-number">${formatCredits(totalCredits)}</td>
        <td class="usage-number">${formatUsd(totalUsd)}</td>
        <td class="usage-number">${totalUsd && totalUsd > 0 ? '100.0%' : '—'}</td>
      </tr></tfoot>`
      : '';
    const agentRanking = renderUsageRanking(
      'Agent 成本排行',
      '当前筛选 · 占比为筛选内合计',
      groupsFor('agent'),
      (group) => escapeHtml(group.key),
    );
    const accountRanking = renderUsageRanking(
      '账号成本排行',
      '当前筛选 · 占比为筛选内合计',
      groupsFor('account'),
      accountLabel,
    );
    const projectLabel = (group) => {
      const sub = usageContributorLabel(group);
      return `${escapeHtml(group.key)}${sub ? `<span class="muted"> · ${escapeHtml(sub)}</span>` : ''}`;
    };
    const projectRanking = renderUsageRanking(
      '项目成本排行',
      '当前筛选 · 按 API 等价金额',
      groupsFor('project'),
      projectLabel,
    );
    // 根据有价格数据的排行数量选择列数。
    const rankingBlocks = [agentRanking, accountRanking, projectRanking].filter(Boolean);
    const rankingLayout = { 1: ' single', 3: ' triple' };
    const rankings = rankingBlocks.length
      ? `<div class="usage-rankings${rankingLayout[rankingBlocks.length] || ''}">${rankingBlocks.join('')}</div>`
      : '';
    container.innerHTML = `${renderUsageHeatmap(usage.heatmap)}${renderTrend(usage.daily)}
      <div class="usage-tabs">${tabs}<span class="usage-tabs-divider" aria-hidden="true"></span>${dimensionTabs}</div>
      ${filterControls}${summary}${rankings}<div class="usage-note">${indexingNote}${escapeHtml(note)} 统计维度：${escapeHtml(usageDimensionLabels[selectedUsageDimension] || '按账号')} · 时间范围：${escapeHtml(formatTime(period.start_at))} 至 ${escapeHtml(formatTime(period.end_at))} · credits：${escapeHtml(formatCredits(totalCredits))}</div>${renderKimiReconciliation(periods)}${renderCommandCodeReconciliation(periods)}
      <div class="table-wrap usage-table"><table>
        <thead>${dimensionHeaders[selectedUsageDimension] || dimensionHeaders.account}</thead>
        <tbody>${rows || '<tr><td colspan="11" class="empty-state">这个时间范围没有匹配的用量记录</td></tr>'}</tbody>
        ${totalsRow}
      </table></div>`;
    container.querySelectorAll('[data-usage-period]').forEach((button) => {
      button.addEventListener('click', () => {
        selectedUsagePeriod = button.dataset.usagePeriod || 'today';
        renderUsage(state);
      });
    });
    container.querySelectorAll('[data-usage-models]').forEach((button) => {
      button.addEventListener('click', () => {
        const key = button.dataset.usageModels || '';
        if (expandedUsageModelLists.has(key)) {
          expandedUsageModelLists.delete(key);
        } else {
          expandedUsageModelLists.add(key);
        }
        renderUsage(state);
      });
    });
    container.querySelectorAll('[data-heatmap-metric]').forEach((button) => {
      button.addEventListener('click', () => {
        selectedHeatmapMetric = button.dataset.heatmapMetric || 'cost';
        renderUsage(state);
      });
    });
    container.querySelectorAll('[data-usage-dimension]').forEach((button) => {
      button.addEventListener('click', () => {
        selectedUsageDimension = button.dataset.usageDimension || 'account';
        renderUsage(state);
      });
    });
    const agentFilter = document.getElementById('usage-agent-filter');
    const accountFilter = document.getElementById('usage-account-filter');
    const modelFilter = document.getElementById('usage-model-filter');
    const projectFilter = document.getElementById('usage-project-filter');
    if (agentFilter) {
      agentFilter.addEventListener('change', () => {
        selectedUsageAgent = agentFilter.value;
        renderUsage(state);
      });
    }
    if (accountFilter) {
      accountFilter.addEventListener('change', () => {
        selectedUsageAccount = accountFilter.value;
        renderUsage(state);
      });
    }
    if (modelFilter) {
      modelFilter.addEventListener('change', () => {
        selectedUsageModel = modelFilter.value;
        renderUsage(state);
      });
    }
    if (projectFilter) {
      projectFilter.addEventListener('change', () => {
        selectedUsageProject = projectFilter.value;
        renderUsage(state);
      });
    }
  };
  const refreshUsage = async () => {
    const button = document.getElementById('usage-load-button');
    const container = document.getElementById('usage-content');
    if (usagePollTimer) {
      window.clearTimeout(usagePollTimer);
      usagePollTimer = 0;
    }
    if (button) {
      button.disabled = true;
      button.textContent = '正在统计…';
    }
    if (!latestUsageState) {
      container.innerHTML = '<div class="empty-state">正在启动后台用量索引…</div>';
    }
    const poll = async () => {
      try {
        const response = await fetch('/api/usage', { cache: 'no-store' });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const payload = await response.json();
        latestUsageState = { usage: payload.usage || {} };
        renderUsage(latestUsageState);
        updateSpendFromUsage(latestUsageState.usage);
        renderAlerts();
        const indexing = latestUsageState.usage.indexing || {};
        if (indexing.complete === false) {
          if (button) {
            button.textContent = `索引中 ${Number(indexing.percent || 0).toFixed(1)}%`;
          }
          // 中文注释：标签页隐藏时暂停轮询，由 visibilitychange 恢复。
          if (document.hidden) {
            usagePollSuspended = true;
          } else {
            usagePollTimer = window.setTimeout(poll, 1000);
          }
          return;
        }
        if (button) {
          button.disabled = false;
          button.textContent = '刷新用量';
        }
      } catch (error) {
        container.innerHTML = `<div class="error" style="display:block">读取用量失败：${escapeHtml(error.message)}</div>`;
        if (button) {
          button.disabled = false;
          button.textContent = '刷新用量';
        }
      }
    };
    await poll();
  };
  const renderInsights = (payload) => {
    const container = document.getElementById('insights-content');
    const insights = (payload && payload.insights) || {};
    if (insights.ready !== true) {
      const indexing = insights.indexing || {};
      if (indexing.complete === false) {
        const percent = Number(indexing.percent || 0).toFixed(2);
        container.innerHTML = `<div class="empty-state"><strong>用量索引进行中（${escapeHtml(percent)}%）</strong><br>索引完成后才能生成习惯分析，页面会自动更新。</div>`;
      } else {
        container.innerHTML = '<div class="empty-state">用量索引尚未建立，请先在「用量与费用」区加载用量。</div>';
      }
      return;
    }
    if (insights.insufficient) {
      container.innerHTML = `<div class="empty-state">对话数量不足（当前 ${formatNumber(insights.conversation_count || 0)} 个，至少需要 3 个），再积累一些使用后再来分析。</div>`;
      return;
    }
    const hitRate = insights.cache_hit_rate;
    const windowDays = Number(insights.window_days || 0);
    // 中文注释：今天按本地日历日（后端 days=today 用同一个起点），与用量区一致。
    const windowLabel = insights.window_kind === 'today'
      ? '今天'
      : windowDays > 0 ? `近 ${windowDays} 天` : '全部历史';
    const summary = `<div class="usage-summary">
      <div class="usage-summary-item"><div class="usage-summary-label">分析对话数 · ${escapeHtml(windowLabel)}</div><div class="usage-summary-value">${formatNumber(insights.conversation_count)}</div></div>
      <div class="usage-summary-item"><div class="usage-summary-label">总 token</div><div class="usage-summary-value" title="${escapeHtml(formatNumber(insights.total_tokens))}">${formatTokens(insights.total_tokens)}</div></div>
      <div class="usage-summary-item"><div class="usage-summary-label">整体缓存命中率</div><div class="usage-summary-value">${hitRate === null || hitRate === undefined ? '未知' : `${Number(hitRate).toFixed(1)}%`}</div></div>
      <div class="usage-summary-item"><div class="usage-summary-label">预计可节省</div><div class="usage-summary-value">${escapeHtml(formatUsdCompact(insights.potential_savings_usd))}</div></div>
    </div>`;
    const contextRecommendation = insights.context_recommendation || null;
    const recommendedContext = contextRecommendation && Number(contextRecommendation.recommended_tokens || 0) > 0
      ? `<div class="usage-trend context-recommendation">
        <div class="usage-trend-head"><span>推荐上下文长度</span><span class="muted">按请求上下文估算</span></div>
        <div class="context-recommendation-value" title="${escapeHtml(formatNumber(contextRecommendation.recommended_tokens))}"><span>${escapeHtml(formatTokens(contextRecommendation.recommended_tokens))}</span><span class="context-recommendation-unit">tokens</span></div>
        <div class="context-recommendation-note">至少 90% 的请求不超过此值；达到后先压缩或开新会话，避免每轮重发全部上下文。</div>
      </div>`
      : '';
    const hours = Array.isArray(insights.hour_histogram) ? insights.hour_histogram : [];
    const maxHour = hours.reduce((max, item) => Math.max(max, Number(item.total_tokens || 0)), 0);
    // 中文注释：小时刻度用两位数字（如 08:00–09:00），纯数字文案不需要进 i18n 目录。
    const hourLabel = (hour) => `${String(hour).padStart(2, '0')}:00`;
    const hourBars = hours.map((item) => {
      const tokens = Number(item.total_tokens || 0);
      const height = maxHour > 0 ? Math.max(3, Math.round(tokens / maxHour * 100)) : 3;
      const classes = tokens > 0 ? 'trend-bar' : 'trend-bar empty';
      const hour = Number(item.hour || 0);
      const title = `${hourLabel(hour)}–${hourLabel(hour + 1)} · ${formatNumber(tokens)} tokens`;
      return `<div class="${classes}" style="height:${height}%" title="${escapeHtml(title)}"></div>`;
    }).join('');
    // 中文注释：横轴 24 格与柱子一一对应，只在 0/6/12/18 标数字，末格标 24。
    const hourMarks = {};
    [0, 6, 12, 18].forEach((hour) => {
      hourMarks[hour] = { text: String(hour) };
    });
    hourMarks[23] = { text: '24', side: 'end' };
    const hourAxis = hours.length ? trendAxisHtml(24, hourMarks) : '';
    const hoursPanel = `<div class="usage-trend hours-panel"><div class="usage-trend-head"><span>活跃时段</span><span class="muted">按 token 加权 · 24 小时</span></div><div class="trend-chart">${hourBars}</div>${hourAxis}</div>`;
    const statRow = (label, valueText, width, hint, title) => `<div class="top-project"><div class="top-project-row"><span class="top-project-label"${title ? ` title="${escapeHtml(title)}"` : ''}>${escapeHtml(label)}${hint ? `<span class="muted"> · ${escapeHtml(hint)}</span>` : ''}</span><span class="top-project-value">${escapeHtml(valueText)}</span></div><div class="bar"><span style="width:${width}%"></span></div></div>`;
    const models = Array.isArray(insights.models) ? insights.models : [];
    const maxModelCost = models.reduce((max, item) => Math.max(max, Number(item.estimated_cost_usd || 0)), 0);
    const modelRows = models.map((item) => statRow(item.model, `${formatUsdCompact(item.estimated_cost_usd)} · ${formatTokens(item.total_tokens)} tokens`, maxModelCost > 0 ? Math.max(3, Math.round(Number(item.estimated_cost_usd || 0) / maxModelCost * 100)) : 3)).join('');
    const modelsPanel = `<div class="usage-trend"><div class="usage-trend-head"><span>模型成本分布</span><span class="muted">Top ${models.length}</span></div>${modelRows || '<div class="muted">暂无模型数据</div>'}</div>`;
    const buckets = Array.isArray(insights.size_buckets) ? insights.size_buckets : [];
    const maxBucketCount = buckets.reduce((max, item) => Math.max(max, Number(item.conversations || 0)), 0);
    const bucketRows = buckets.map((item) => statRow(item.label, `${formatNumber(item.conversations)} 个 · ${formatUsdCompact(item.estimated_cost_usd)}`, maxBucketCount > 0 ? Math.max(3, Math.round(Number(item.conversations || 0) / maxBucketCount * 100)) : 3)).join('');
    const bucketsPanel = `<div class="usage-trend"><div class="usage-trend-head"><span>对话规模分布</span><span class="muted">按轮数</span></div>${bucketRows}</div>`;
    const suggestions = Array.isArray(insights.suggestions) ? insights.suggestions : [];
    const suggestionCards = suggestions.length
      ? suggestions.map((item) => `<div class="alert-banner ${escapeHtml(item.level || 'info')}">${item.saving_usd !== null && item.saving_usd !== undefined ? `<span class="suggestion-saving">可省 ${escapeHtml(formatUsdCompact(item.saving_usd))}</span>` : ''}<strong>${escapeHtml(item.title)}</strong><div>${escapeHtml(item.detail)}</div></div>`).join('')
      : '<div class="empty-state">当前用量模式很健康，没有发现明显的浪费点。</div>';
    const observations = Array.isArray(insights.observations) ? insights.observations : [];
    const observationItems = observations.map((item) => `<li>${escapeHtml(item)}</li>`).join('');
    const observationsPanel = observations.length
      ? `<div class="usage-trend"><div class="usage-trend-head"><span>习惯画像</span><span class="muted">${escapeHtml(windowLabel)}的已索引对话</span></div><ul class="observation-list">${observationItems}</ul></div>`
      : '';
    const topConversations = Array.isArray(insights.top_conversations) ? insights.top_conversations : [];
    const maxTopCost = Number((topConversations[0] || {}).estimated_cost_usd || 0);
    // 中文注释：最贵对话按「订阅（产品 · 套餐）· 账号 · 会话 · 项目路径」展示。
    // 订阅与账号卡片同源（/api/state + 同一套 planLabel 归一化），会话 ID 只显示
    // 前 12 位、完整 ID 放在悬停提示里，未定价提示仍然缀在最后。
    const topSubscriptions = usageAccountSubscriptions();
    const conversationTitle = (item) => {
      const meta = topSubscriptions.get(item.account) || {};
      const subscription = meta.plan ? `${meta.product} · ${meta.plan}` : (meta.product || '');
      return subscription || `${item.account || '未知账号'}`;
    };
    const conversationDetail = (item, fullSessionId = false) => {
      const sessionId = String(item.label || '').trim();
      return [
        item.account || '未知账号',
        sessionId ? `会话 ${fullSessionId ? sessionId : sessionId.slice(0, 12)}` : '',
        item.project || '',
      ].filter(Boolean).join(' · ');
    };
    const topRows = topConversations.map((item) => statRow(
      conversationTitle(item),
      `${formatUsdCompact(item.estimated_cost_usd)} · ${formatTokens(item.total_tokens)} tokens · ${formatNumber(item.turns)} 轮`,
      maxTopCost > 0 ? Math.max(3, Math.round(Number(item.estimated_cost_usd || 0) / maxTopCost * 100)) : 3,
      `${conversationDetail(item)}${item.has_unpriced ? ' · 含未定价模型' : ''}`,
      `${conversationTitle(item)} · ${conversationDetail(item, true)}`
    )).join('');
    container.innerHTML = `${summary}${observationsPanel}<div class="insights-grid">${recommendedContext}${hoursPanel}${modelsPanel}${bucketsPanel}</div><div class="usage-trend"><div class="usage-trend-head"><span>省 token 建议</span><span class="muted">${escapeHtml(windowLabel)} · 按用量规模估算</span></div><div class="alert-list">${suggestionCards}</div></div><div class="usage-trend"><div class="usage-trend-head"><span>最贵对话 Top ${topConversations.length}</span><span class="muted">按 API 等价金额</span></div>${topRows || '<div class="muted">暂无可计价对话</div>'}</div>`;
  };
  const refreshInsights = async () => {
    const button = document.getElementById('insights-load-button');
    const container = document.getElementById('insights-content');
    if (insightsPollTimer) {
      window.clearTimeout(insightsPollTimer);
      insightsPollTimer = 0;
    }
    if (button) {
      button.disabled = true;
      button.textContent = '正在分析…';
    }
    if (!latestInsightsState) {
      container.innerHTML = '<div class="empty-state">正在读取用量索引…</div>';
    }
    const poll = async () => {
      try {
        const insightsUrl = insightsPeriodDays ? `/api/insights?days=${insightsPeriodDays}` : '/api/insights';
        const response = await fetch(insightsUrl, { cache: 'no-store' });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        const payload = await response.json();
        latestInsightsState = payload;
        renderInsights(payload);
        const insights = payload.insights || {};
        const indexing = insights.indexing || {};
        if (insights.ready !== true && indexing.complete === false) {
          if (button) {
            button.textContent = `索引中 ${Number(indexing.percent || 0).toFixed(1)}%`;
          }
          if (document.hidden) {
            insightsPollSuspended = true;
          } else {
            insightsPollTimer = window.setTimeout(poll, 1000);
          }
          return;
        }
        if (button) {
          button.disabled = false;
          button.textContent = '重新分析';
        }
      } catch (error) {
        container.innerHTML = `<div class="error" style="display:block">读取习惯分析失败：${escapeHtml(error.message)}</div>`;
        if (button) {
          button.disabled = false;
          button.textContent = '重新分析';
        }
      }
    };
    await poll();
  };
  const renderTraffic = (state) => {
    const container = document.getElementById('traffic-content');
    const countLabel = document.getElementById('traffic-section-count');
    if (!container) return;
    const traffic = state.traffic || {};
    const processes = Array.isArray(traffic.processes) ? traffic.processes : [];
    const totals = traffic.totals || {};
    const thresholds = traffic.thresholds || {};
    if (countLabel) {
      countLabel.textContent = `${processes.length} 个进程 · 近 15 秒 ${formatDataSize(totals.burst_bytes || 0)}`;
    }
    if (traffic.source === 'unavailable') {
      const reason = traffic.reason || '无法读取内核 TCP 计数（INET_DIAG）';
      container.innerHTML = `<div class="empty-state">${escapeHtml(reason)}。异常流量监控暂不可用。</div>`;
      return;
    }
    if (processes.length === 0) {
      container.innerHTML = '<div class="empty-state">当前没有识别到 Codex / Grok / Kimi / DeepSeek Harness 等 code agent 进程。</div>';
      return;
    }
    const warnBytes = Number(thresholds.burst_warn_bytes || 0);
    const rank = { danger: 0, warn: 1 };
    const ordered = [...processes].sort((left, right) => {
      const leftRank = rank[left.alert_level] ?? 2;
      const rightRank = rank[right.alert_level] ?? 2;
      if (leftRank !== rightRank) return leftRank - rightRank;
      return Number(right.burst_bytes || 0) - Number(left.burst_bytes || 0);
    });
    const rows = ordered.map((item) => {
      const level = item.alert_level === 'danger' ? 'danger' : item.alert_level === 'warn' ? 'warn' : 'ok';
      const status = item.alert_level === 'danger' ? '异常大上传' : item.alert_level === 'warn' ? '偏高' : '正常';
      const remotes = (item.connections || []).filter((conn) => !conn.loopback && !conn.service).slice(0, 3).map((conn) => conn.remote).join(' · ') || '无外连';
      return `<tr>
        <td><div>${escapeHtml(item.product_label || item.product)}</div><div class="muted">pid ${escapeHtml(item.pid)}${(item.pids || []).length > 1 ? ` · ${item.pids.length} 个进程` : ''}</div></td>
        <td class="cwd">${escapeHtml(item.cwd || '未知')}</td>
        <td class="usage-number">${escapeHtml(formatDataSize(item.burst_bytes || 0))}<div class="muted">本轮 ${escapeHtml(formatDataSize(item.external_upload_delta || 0))}</div></td>
        <td class="usage-number">${escapeHtml(formatDataSize(item.window_bytes || 0))}<div class="muted">监控累计 ${escapeHtml(formatDataSize(item.observed_external_bytes || 0))}</div></td>
        <td class="traffic-remote">${escapeHtml(remotes)}</td>
        <td><span class="pill ${level}">${status}</span>${warnBytes ? `<div class="muted">阈值 ${escapeHtml(formatDataSize(warnBytes))} / 15s</div>` : ''}</td>
      </tr>`;
    }).join('');
    const platformNote = traffic.source === 'process-only'
      ? `<div class="usage-note">${escapeHtml(traffic.reason || '当前平台没有内核 TCP 计数')}，字节列仅供参考。</div>`
      : '';
    container.innerHTML = `${platformNote}<div class="usage-note">只统计离开本机的 TCP 发送字节。回环和进程自己监听的 Web UI（例如 DeepSeek Harness :3080 推给浏览器的会话）不计入外发告警。首次看到一条连接时只记基线，避免把监控启动前的历史流量当成突发上传。</div>
      <div class="table-wrap traffic-table"><table>
        <thead><tr><th>Agent</th><th>工作目录</th><th>近 15 秒外发</th><th>近 5 分钟 / 累计</th><th>主要对端</th><th>状态</th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>`;
  };
  // 告警历史：读取落盘告警，支持筛选、已读和清理。
  let alertHistoryState = null;
  // 中文注释：每页固定 50 条，alertHistoryPage 是当前页码（0 起）。
  const ALERT_PAGE_SIZE = 50;
  let alertHistoryPage = 0;
  const alertFilterValue = (id) => {
    const element = document.getElementById(id);
    return element ? String(element.value || '') : '';
  };
  const alertQueryString = () => {
    const params = new URLSearchParams();
    const days = alertFilterValue('alert-range-filter');
    if (days) params.set('days', days);
    const level = alertFilterValue('alert-level-filter');
    if (level) params.set('level', level);
    const kind = alertFilterValue('alert-kind-filter');
    if (kind) params.set('kind', kind);
    const ack = alertFilterValue('alert-ack-filter');
    if (ack) params.set('ack', ack);
    const keyword = alertFilterValue('alert-keyword-filter').trim();
    if (keyword) params.set('q', keyword);
    params.set('limit', String(ALERT_PAGE_SIZE));
    params.set('offset', String(alertHistoryPage * ALERT_PAGE_SIZE));
    return params.toString();
  };
  // 中文注释：告警 → 会话上下文的展开状态与缓存；5 秒自动刷新重渲染时保持展开。
  const alertContextCache = new Map();
  const ALERT_CONTEXT_REASONS = {
    no_session: '告警时间窗内没有匹配该工作目录的会话文件（可能已清理或归档）',
    unsupported_product: '该 agent 的会话格式暂不支持明细提取',
    unreadable: '会话文件无法读取',
  };
  const ALERT_CONTEXT_KINDS = {
    user: '用户消息',
    tool: '工具调用',
    tool_output: '工具输出',
    search: '联网搜索',
    assistant: '助手消息',
    image: '图片输入',
  };
  const ALERT_ACTIVITY_BASIS = {
    record: '日志记录',
    parameters: '根据参数判断',
    tool: '根据调用类型判断',
    unknown: '证据不足',
  };
  // 中文注释：上传原因分析。模型 API 不保存对话，每次请求都整份上传上下文；
  // 后端把请求次数 × 上下文大小、新增内容折算成字节，和观测峰值对照后给出主因。
  const ALERT_DIAGNOSIS_TITLES = {
    context_resend: '主因：长上下文在每次请求时整份重发',
    new_content: '主因：新增的大块内容随请求上传',
    tool_network: '可能原因：工具调用自己在向外发数据',
    unexplained: '原因不明：会话日志解释不了这次上传',
  };
  const renderAlertDiagnosis = (diagnosis) => {
    if (!diagnosis || !diagnosis.cause) return '';
    const observed = escapeHtml(formatDataSize(diagnosis.observed_bytes || 0));
    const estimated = escapeHtml(formatDataSize(diagnosis.estimated_bytes || 0));
    const requests = Number(diagnosis.requests || 0);
    const tokens = escapeHtml(formatTokens(diagnosis.context_tokens || 0));
    const perRequest = escapeHtml(formatDataSize(diagnosis.per_request_bytes || 0));
    const largest = (Array.isArray(diagnosis.largest) ? diagnosis.largest : []).map((item) => {
      const kindLabel = ALERT_CONTEXT_KINDS[item.kind] || '事件';
      const name = item.summary || item.label || kindLabel;
      return `${escapeHtml(name)} (${escapeHtml(kindLabel)}, ${escapeHtml(formatDataSize(item.size || 0))})`;
    }).join(' · ');
    const network = (Array.isArray(diagnosis.network_activities) ? diagnosis.network_activities : []).map(escapeHtml).join(' · ');
    const newSize = escapeHtml(formatDataSize(diagnosis.new_bytes || 0));
    let explanation = '';
    let advice = '';
    if (diagnosis.cause === 'context_resend') {
      const toPeak = diagnosis.requests_to_peak ? `告警峰值 ${observed} 约相当于 ${escapeHtml(String(diagnosis.requests_to_peak))} 次请求。` : '';
      explanation = `时间窗内 ${requests} 次模型请求，每次携带约 ${tokens} token 上下文（约 ${perRequest} / 次）。模型 API 不保存对话，每次请求都会重新上传完整上下文，提示缓存只减少计费、不减少上传。${toPeak}`;
      advice = '建议：上下文已经很长时先压缩（如 /compact）或开新会话；少把整份大文件、长日志读进对话。';
    } else if (diagnosis.cause === 'new_content') {
      const largestNote = largest ? `最大的几条：${largest}。` : '';
      explanation = diagnosis.new_before_window
        ? `告警前新增内容约 ${newSize}。${largestNote}这些内容进入上下文后随下一次请求上传，之后每次请求还会重复携带。`
        : `时间窗内新增内容约 ${newSize}。${largestNote}这些内容进入上下文后随下一次请求上传，之后每次请求还会重复携带。`;
      advice = '建议：图片和截图先缩小再交给模型；读文件、看日志时用 head、grep 只取需要的部分，避免整份输出。';
    } else if (diagnosis.cause === 'tool_network') {
      explanation = `会话日志估算的上传量约 ${estimated}，远小于观测峰值 ${observed}；时间窗内有这些与网络相关的工具调用：${network}。agent 启动的子进程（git push、curl、上传脚本等）的流量也计在 agent 名下。`;
      advice = '建议：打开内容摘要查看这些调用的具体命令和目标，确认是否是预期的上传。';
    } else {
      explanation = `会话日志估算的上传量约 ${estimated}，远小于观测峰值 ${observed}。外发可能来自没有写进会话日志的连接（例如 MCP 服务、插件或遥测），也可能匹配到的不是产生流量的那个会话。`;
      advice = '建议：结合主要对端地址和同一时间运行的其他会话一起判断。';
    }
    const breakdown = requests || Number(diagnosis.new_bytes || 0)
      ? `<div class="diagnosis-breakdown muted">估算：重发上下文 ${escapeHtml(formatDataSize(diagnosis.resend_bytes || 0))} · 新增内容 ${escapeHtml(formatDataSize(diagnosis.new_bytes || 0))} · 观测峰值 ${observed}（按每 token 约 ${escapeHtml(String(diagnosis.bytes_per_token || 4))} 字节折算，只用于判断量级）</div>`
      : '';
    const tone = diagnosis.cause === 'unexplained' || diagnosis.cause === 'tool_network' ? 'warn' : 'info';
    return `<div class="alert-diagnosis ${tone}">
      <div class="diagnosis-title">${escapeHtml(ALERT_DIAGNOSIS_TITLES[diagnosis.cause] || ALERT_DIAGNOSIS_TITLES.unexplained)}</div>
      <div>${explanation}</div>
      <div class="diagnosis-advice">${escapeHtml(advice)}</div>
      ${breakdown}
    </div>`;
  };
  const renderAlertContext = (context) => {
    if (!context || !context.found) {
      const reason = ALERT_CONTEXT_REASONS[(context && context.reason) || ''] || '未能定位会话';
      return `<div class="empty-state"><span class="empty-title">未找到可关联的会话</span><span class="empty-hint">${escapeHtml(reason)}</span></div>`;
    }
    const session = context.session || {};
    const totals = context.totals || {};
    const events = Array.isArray(context.events) ? context.events : [];
    const items = events.map((event) => {
      const kindLabel = ALERT_CONTEXT_KINDS[event.kind] || '事件';
      const size = Number(event.size || 0) > 0 ? ` <span class="muted">${escapeHtml(formatDataSize(event.size))}</span>` : '';
      // 中文注释：优先展示行为和对象，不把工具名称或命令当作执行目的。
      const activities = Array.isArray(event.activities) && event.activities.length ? event.activities : [{ summary: '用途无法判断', basis: 'unknown' }];
      const body = activities.map((activity) => {
        const result = activity.phase === 'result' ? ' · 执行结果' : '';
        const target = activity.target ? ` · ${escapeHtml(activity.target)}` : '';
        const basis = ALERT_ACTIVITY_BASIS[activity.basis] || ALERT_ACTIVITY_BASIS.unknown;
        return `<strong>${escapeHtml(activity.summary || '用途无法判断')}${result}</strong>${target} <span class="muted">${escapeHtml(basis)}</span>`;
      }).join('<br>');
      const detail = event.kind === 'user' || event.kind === 'search' ? escapeHtml(event.detail || '') : '';
      return `<div class="ctx-event"><span class="ctx-time mono">${escapeHtml(formatTime(event.t))}</span><span class="chip">${escapeHtml(kindLabel)}</span><span class="ctx-body">${body}${detail ? `<br>${detail}` : ''}${size}</span></div>`;
    }).join('');
    const truncated = context.truncated ? `（仅显示前 ${events.length} 条）` : '';
    const privacyNote = context.content_enabled ? '' : '<br>内容摘要已隐藏，行为类别仍可见。';
    const summaries = Array.isArray(context.activity_summary) ? context.activity_summary : [];
    const activityOverview = summaries.length ? `<div class="usage-note"><strong>涉及的行为：</strong>${summaries.map(escapeHtml).join(' · ')}</div>` : '';
    const statsNote = context.fallback
      ? '告警时间窗内该会话没有新事件；以下是告警发生前最近的活动，不能确认它们对应本次外发。'
      : `时间窗内 ${Number(totals.events || 0)} 条事件 · 本地输入记录 ${escapeHtml(formatDataSize(totals.input_bytes || 0))} · 工具输出 ${escapeHtml(formatDataSize(totals.output_bytes || 0))}${truncated}。行为来自本地日志，不能确认实际外发内容或上传成功。`;
    return `<div class="alert-context">
      ${renderAlertDiagnosis(context.diagnosis)}
      <div class="usage-note">会话 <span class="mono">${escapeHtml(session.path || '')}</span><br>${statsNote}${privacyNote}</div>
      ${activityOverview}
      ${items || '<div class="empty-state"><span class="empty-hint">时间窗内没有提取到事件明细。</span></div>'}
    </div>`;
  };
  const renderAlertContextRow = (alert) => {
    const entry = alertContextCache.get(String(alert.id));
    if (!entry) return '';
    let body = '';
    if (entry.status === 'loading') {
      body = '<div class="empty-state"><span class="empty-title">正在读取会话上下文…</span></div>';
    } else if (entry.status === 'error') {
      body = `<div class="empty-state"><span class="empty-title">读取会话上下文失败：${escapeHtml(entry.message)}</span></div>`;
    } else {
      body = renderAlertContext(entry.data);
    }
    return `<tr class="alert-context-row"><td colspan="8">${body}</td></tr>`;
  };
  const toggleAlertContext = async (id) => {
    if (!id) return;
    if (alertContextCache.has(id)) {
      alertContextCache.delete(id);
      if (alertHistoryState) renderAlertHistory(alertHistoryState);
      return;
    }
    alertContextCache.set(id, { status: 'loading' });
    if (alertHistoryState) renderAlertHistory(alertHistoryState);
    try {
      const response = await fetch(`/api/alerts/context?id=${encodeURIComponent(id)}`, { cache: 'no-store' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      alertContextCache.set(id, { status: 'ok', data: payload.context || {} });
    } catch (error) {
      alertContextCache.set(id, { status: 'error', message: error.message });
    }
    if (alertHistoryState) renderAlertHistory(alertHistoryState);
  };
  // 告警历史：先给结论（未读/红色/最近），再给可筛选的明细表。
  const renderAlertStats = (stats, payload) => {
    const container = document.getElementById('alert-history-stats');
    if (!container) return;
    const scope = Number((payload.filters && payload.filters.days) || 0);
    const unread = Number(stats.unread || 0);
    container.innerHTML = [
      `<div class="stat"><div class="stat-label">未读告警</div><div class="stat-value ${unread > 0 ? 'warn' : 'ok'}">${escapeHtml(formatNumber(unread))}</div><div class="stat-foot">共 ${escapeHtml(formatNumber(stats.total || 0))} 条匹配记录</div></div>`,
      `<div class="stat"><div class="stat-label">红色告警</div><div class="stat-value ${Number(stats.danger || 0) > 0 ? 'danger' : ''}">${escapeHtml(formatNumber(stats.danger || 0))}</div><div class="stat-foot">黄色 ${escapeHtml(formatNumber(stats.warn || 0))} 条</div></div>`,
      `<div class="stat"><div class="stat-label">最近一次</div><div class="stat-value" style="font-size:calc(15px * var(--font-scale, 1))">${escapeHtml(formatTime(stats.last_alert_at))}</div><div class="stat-foot">${scope ? `统计范围：近 ${escapeHtml(String(scope))} 天` : '统计范围：全部历史'}</div></div>`,
      `<div class="stat"><div class="stat-label">重复合并窗口</div><div class="stat-value">${escapeHtml(String(Number(payload.merge_window_seconds || 0)))} 秒</div><div class="stat-foot">同进程同规则告警合并为一条</div></div>`
    ].join('');
  };
  const renderAlertHistory = (payload) => {
    const container = document.getElementById('alert-history-content');
    const countLabel = document.getElementById('alert-history-count');
    if (!container) return;
    alertHistoryState = payload;
    if (payload.available === false) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">告警历史不可用</span><span class="empty-hint">当前监控进程未启用落盘，或数据库无法读取。</span></div>';
      if (countLabel) countLabel.textContent = '不可用';
      return;
    }
    const alerts = Array.isArray(payload.alerts) ? payload.alerts : [];
    const stats = payload.stats || {};
    renderAlertStats(stats, payload);
    if (countLabel) {
      countLabel.textContent = `未读 ${Number(stats.unread || 0)} / 共 ${Number(stats.total || 0)} 条`;
    }
    const totalPages = Math.max(1, Math.ceil(Number(stats.total || 0) / ALERT_PAGE_SIZE));
    if (alerts.length === 0 && alertHistoryPage > 0 && Number(stats.total || 0) > 0) {
      // 中文注释：筛选变化或清理后旧页码可能超出范围，收敛到末页重拉。
      alertHistoryPage = totalPages - 1;
      refreshAlertHistory();
      return;
    }
    if (alerts.length === 0) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">当前筛选条件下没有历史告警</span><span class="empty-hint">放宽时间范围、级别或已读状态再试。</span></div>';
      return;
    }
    const rows = alerts.map((alert) => {
      const level = alert.level === 'danger' ? 'danger' : 'warn';
      const levelText = alert.level === 'danger' ? '异常大上传' : '偏高';
      const rule = alert.kind === 'burst' ? '突发窗口' : '累计窗口';
      const repeat = Number(alert.count || 1) > 1 ? `<span class="chip warn">合并 ${Number(alert.count)} 次</span> ` : '';
      const ackAction = alert.acknowledged ? 'unack' : 'ack';
      const ackLabel = alert.acknowledged ? '标为未读' : '标为已读';
      return `<tr class="${alert.acknowledged ? '' : 'row-unread'}">
        <td><div class="cell-main">${escapeHtml(formatTime(alert.last_seen_at))}</div><div class="cell-sub">首次 ${escapeHtml(formatTime(alert.first_seen_at))}</div></td>
        <td><span class="pill ${level}">${levelText}</span><div class="cell-sub">#${escapeHtml(alert.id)}</div></td>
        <td><div class="cell-main">${escapeHtml(alert.product_label || alert.product)}</div><div class="cell-sub">pid ${escapeHtml(alert.pid)}${alert.command ? ` · ${escapeHtml(alert.command)}` : ''}</div></td>
        <td><span class="truncate" title="${escapeHtml(alert.cwd || '')}">${escapeHtml(alert.cwd || '未知目录')}</span></td>
        <td><div class="cell-main">${escapeHtml(formatDataSize(alert.peak_bytes || alert.bytes || 0))}</div><div class="cell-sub">${repeat}${escapeHtml(rule)} · ${escapeHtml(String(Number(alert.window_seconds || 0)))} 秒</div></td>
        <td><span class="mono">${escapeHtml(alert.remote || '—')}</span></td>
        <td><span class="pill ${alert.acknowledged ? 'other' : 'warn'}">${alert.acknowledged ? '已读' : '未读'}</span></td>
        <td><div class="alert-row-actions"><button class="btn mini" type="button" data-alert-context="${escapeHtml(alert.id)}">上下文</button><button class="btn mini" type="button" data-alert-action="${ackAction}" data-alert-id="${escapeHtml(alert.id)}">${ackLabel}</button></div></td>
      </tr>${renderAlertContextRow(alert)}`;
    }).join('');
    const pager = totalPages > 1
      ? `<div class="table-actions"><button class="btn" type="button" data-alert-page="-1" ${alertHistoryPage === 0 ? 'disabled' : ''}>上一页</button><span class="muted">第 ${alertHistoryPage + 1} / ${totalPages} 页 · 共 ${escapeHtml(formatNumber(stats.total || 0))} 条</span><button class="btn" type="button" data-alert-page="1" ${alertHistoryPage >= totalPages - 1 ? 'disabled' : ''}>下一页</button></div>`
      : '';
    container.innerHTML = `<div class="table-wrap alert-history-wrap"><table class="tight alert-history-table">
        <thead><tr><th>时间</th><th>级别</th><th>Agent / 进程</th><th>工作目录</th><th>外发峰值 / 规则</th><th>主要对端</th><th>状态</th><th>操作</th></tr></thead>
        <tbody>${rows}</tbody>
      </table></div>${pager}`;
    container.querySelectorAll('[data-alert-action]').forEach((button) => {
      button.addEventListener('click', () => mutateAlerts(button.dataset.alertAction, { ids: [Number(button.dataset.alertId)] }));
    });
    container.querySelectorAll('[data-alert-context]').forEach((button) => {
      button.addEventListener('click', () => toggleAlertContext(button.dataset.alertContext || ''));
    });
    container.querySelectorAll('[data-alert-page]').forEach((button) => {
      button.addEventListener('click', () => {
        alertHistoryPage += Number(button.dataset.alertPage || 0);
        refreshAlertHistory();
      });
    });
  };
  // 中文注释：翻页、筛选和主刷新可能并发请求告警历史；只渲染最新一次请求的响应，
  // 先发后到的旧响应直接丢弃，避免把列表覆盖回旧页码或旧筛选条件。
  let alertHistoryRequestSeq = 0;
  const refreshAlertHistory = async () => {
    const requestSeq = ++alertHistoryRequestSeq;
    const isLatest = () => requestSeq === alertHistoryRequestSeq;
    const container = document.getElementById('alert-history-content');
    const button = document.getElementById('alert-history-load-button');
    if (button) {
      button.disabled = true;
      button.classList.add('is-spinning');
    }
    try {
      const response = await fetch(`/api/alerts?${alertQueryString()}`, { cache: 'no-store' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      if (!isLatest()) return;
      renderAlertHistory(payload);
    } catch (error) {
      if (!isLatest()) return;
      if (container) container.innerHTML = `<div class="empty-state">读取告警历史失败：${escapeHtml(error.message)}</div>`;
    } finally {
      // 中文注释：按钮状态只由最新的请求恢复，旧请求结束时新请求可能还在加载。
      if (button && isLatest()) {
        button.disabled = false;
        button.classList.remove('is-spinning');
      }
    }
  };
  const mutateAlerts = async (action, body) => {
    try {
      const response = await fetch('/api/alerts', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, ...body })
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      await response.json();
      await refreshAlertHistory();
      refresh();
    } catch (error) {
      const container = document.getElementById('alert-history-content');
      if (container) container.innerHTML = `<div class="empty-state">更新告警失败：${escapeHtml(error.message)}</div>`;
    }
  };
  const clearAlertHistory = async () => {
    const days = Number(alertFilterValue('alert-range-filter') || 0);
    const total = Number((alertHistoryState && alertHistoryState.stats && alertHistoryState.stats.total) || 0);
    if (total === 0) {
      window.alert('当前筛选条件下没有可清理的告警。');
      return;
    }
    const scope = days ? `早于近 ${days} 天的历史告警` : '全部历史告警';
    if (!window.confirm(`将删除${scope}（当前筛选条件内约 ${total} 条，含已读与未读）。此操作不可撤销，是否继续？`)) return;
    await mutateAlerts('clear', days ? { before: Date.now() / 1000 - days * 86400 } : { all: true });
  };
  // 用量检索：按日期、模型和会话查询已索引的 token 历史。
  let usageSearchState = null;
  let usageSearchGroup = 'session';
  // 中文注释：每页固定 30 行，usageSearchPage 是当前页码（0 起）。
  const usageSearchLimit = 30;
  let usageSearchPage = 0;
  const usageSearchValue = (id) => {
    const element = document.getElementById(id);
    return element ? String(element.value || '') : '';
  };
  const usageSearchQueryString = () => {
    const params = new URLSearchParams();
    const from = usageSearchValue('usage-search-from');
    const to = usageSearchValue('usage-search-to');
    if (from || to) {
      if (from) params.set('from', from);
      if (to) params.set('to', to);
    } else {
      params.set('days', usageSearchValue('usage-search-range') || '30');
    }
    const model = usageSearchValue('usage-search-model');
    if (model) params.set('model', model);
    const account = usageSearchValue('usage-search-account');
    if (account) params.set('account', account);
    const keyword = usageSearchValue('usage-search-keyword').trim();
    if (keyword) params.set('q', keyword);
    params.set('group', usageSearchGroup);
    params.set('sort', usageSearchValue('usage-search-sort') || 'recent');
    params.set('limit', String(usageSearchLimit));
    params.set('offset', String(usageSearchPage * usageSearchLimit));
    return params.toString();
  };
  const fillUsageSearchModels = (models) => {
    const select = document.getElementById('usage-search-model');
    if (!select) return;
    const current = select.value;
    const options = ['<option value="">全部模型</option>'].concat(
      (models || []).map((model) => `<option value="${escapeHtml(model)}"${model === current ? ' selected' : ''}>${escapeHtml(model)}</option>`)
    );
    select.innerHTML = options.join('');
    select.value = current;
  };
  const fillUsageSearchAccounts = (accounts) => {
    const select = document.getElementById('usage-search-account');
    if (!select) return;
    const current = select.value;
    const options = ['<option value="">全部账号</option>'].concat(
      (accounts || []).map((account) => `<option value="${escapeHtml(account)}"${account === current ? ' selected' : ''}>${escapeHtml(account)}</option>`)
    );
    select.innerHTML = options.join('');
    select.value = current;
  };
  const usageSearchNumber = (value) => Number(value || 0).toLocaleString('zh-CN');
  const renderUsageSearchStats = (search, facets) => {
    const container = document.getElementById('usage-search-stats');
    if (!container) return;
    const totals = (search && search.totals) || {};
    const usage = totals.usage || {};
    const cost = totals.cost_usd;
    const scope = facets.records
      ? `索引 ${formatDay(facets.first_at)} ~ ${formatDay(facets.last_at)}`
      : '索引为空';
    container.innerHTML = [
      `<div class="stat"><div class="stat-label">匹配行</div><div class="stat-value">${escapeHtml(formatNumber(search.matched_rows || 0))}</div><div class="stat-foot">${escapeHtml(formatNumber(totals.records || 0))} 条原始记录</div></div>`,
      `<div class="stat"><div class="stat-label">涉及会话</div><div class="stat-value">${escapeHtml(formatNumber(totals.sessions || 0))}</div><div class="stat-foot">${escapeHtml(formatNumber(totals.models || 0))} 个模型</div></div>`,
      `<div class="stat"><div class="stat-label">输入 token</div><div class="stat-value">${escapeHtml(formatTokens(usage.input_tokens || 0))}</div><div class="stat-foot">其中缓存 ${escapeHtml(formatTokens(usage.cached_input_tokens || 0))}</div></div>`,
      `<div class="stat"><div class="stat-label">输出 token</div><div class="stat-value">${escapeHtml(formatTokens(usage.output_tokens || 0))}</div><div class="stat-foot">推理 ${escapeHtml(formatTokens(usage.reasoning_output_tokens || 0))}</div></div>`,
      `<div class="stat"><div class="stat-label">合计 token</div><div class="stat-value">${escapeHtml(formatTokens(totals.total_tokens || 0))}</div><div class="stat-foot">${escapeHtml(scope)}</div></div>`,
      `<div class="stat"><div class="stat-label">API 等价金额</div><div class="stat-value ${cost === null || cost === undefined ? '' : 'ok'}" style="font-size:calc(17px * var(--font-scale, 1))">${cost === null || cost === undefined ? '部分无单价' : escapeHtml(formatUsdCompact(cost))}</div><div class="stat-foot">${escapeHtml(formatNumber(totals.records || 0))} 条记录合计</div></div>`
    ].join('');
  };
  const renderUsageSearch = (payload) => {
    const container = document.getElementById('usage-search-content');
    const countLabel = document.getElementById('usage-search-count');
    if (!container) return;
    usageSearchState = payload;
    const search = payload.search || {};
    const facets = payload.facets || {};
    fillUsageSearchModels(facets.models);
    fillUsageSearchAccounts(facets.accounts);
    renderUsageSearchStats(search, facets);
    // 中文注释：后台索引未完成时提示进度，避免把「还没建完」误当成「没有数据」。
    const indexing = payload.indexing || null;
    const indexingHint = indexing && indexing.complete === false
      ? `正在建立用量索引（${escapeHtml(String(indexing.percent ?? 0))}%），完成后结果会更新。`
      : '';
    if (search.available === false || facets.available === false) {
      const scope = indexingHint || (facets.records
        ? `索引覆盖 ${escapeHtml(formatDay(facets.first_at))} ~ ${escapeHtml(formatDay(facets.last_at))}`
        : '用量索引还是空的，先让 daemon 完成一次索引再检索。');
      container.innerHTML = `<div class="empty-state"><span class="empty-title">没有可检索的用量索引</span><span class="empty-hint">${scope}</span></div>`;
      if (countLabel) countLabel.textContent = '索引为空';
      return;
    }
    const rows = Array.isArray(search.rows) ? search.rows : [];
    const totals = search.totals || {};
    if (countLabel) {
      countLabel.textContent = `${formatNumber(search.matched_rows)} 行 · ${formatTokens(totals.total_tokens)} token`;
    }
    const totalPages = Math.max(1, Math.ceil(Number(search.matched_rows || 0) / usageSearchLimit));
    if (rows.length === 0 && usageSearchPage > 0 && Number(search.matched_rows || 0) > 0) {
      // 中文注释：筛选变化后旧页码可能超出范围，收敛到末页重拉。
      usageSearchPage = totalPages - 1;
      refreshUsageSearch();
      return;
    }
    if (rows.length === 0) {
      container.innerHTML = `<div class="empty-state"><span class="empty-title">没有符合条件的用量记录</span><span class="empty-hint">${indexingHint || '若刚产生用量，索引可能仍在写入，可稍后重试。'}</span></div>`;
      return;
    }
    const group = search.group || usageSearchGroup;
    // 中文注释：时间/合计/金额三列对应服务端排序（recent/tokens/cost），点表头即切换。
    const currentSort = usageSearchValue('usage-search-sort') || 'recent';
    const usSortHeader = (label, key, numeric) => {
      const active = currentSort === key;
      const classes = `${numeric ? 'num ' : ''}sortable${active ? ' sorted' : ''}`;
      return `<th class="${classes}" data-us-sort="${key}">${label}${active ? ' ▼' : ''}</th>`;
    };
    const header = group === 'date'
      ? `<tr>${usSortHeader('日期', 'recent')}<th>会话 / 模型</th><th class="num">输入（缓存）</th><th class="num">输出</th>${usSortHeader('合计 token', 'tokens', true)}${usSortHeader('估算金额', 'cost', true)}<th class="num">记录</th></tr>`
      : group === 'model'
        ? `<tr><th>模型</th><th>会话</th><th class="num">输入（缓存）</th><th class="num">输出</th>${usSortHeader('合计 token', 'tokens', true)}${usSortHeader('估算金额', 'cost', true)}<th class="num">记录</th></tr>`
        : group === 'account'
          ? `<tr><th>账号</th><th>产品 / 模型</th><th class="num">输入（缓存）</th><th class="num">输出</th>${usSortHeader('合计 token', 'tokens', true)}${usSortHeader('估算金额', 'cost', true)}<th class="num">记录</th></tr>`
          : `<tr>${usSortHeader('时间', 'recent')}<th>会话</th><th>模型</th><th>项目 / 工作目录</th><th class="num">输入（缓存）</th><th class="num">输出</th>${usSortHeader('合计 token', 'tokens', true)}${usSortHeader('估算金额', 'cost', true)}<th class="num">记录</th></tr>`;
    const body = rows.map((row) => {
      const usage = row.usage || {};
      const cost = row.estimated_cost_usd === null || row.estimated_cost_usd === undefined
        ? '<span class="muted">未计价</span>'
        : escapeHtml(formatUsdCompact(row.estimated_cost_usd));
      const tokens = `<span title="${escapeHtml(formatNumber(usage.input_tokens))}">${escapeHtml(formatTokens(usage.input_tokens))}</span><div class="cell-sub">缓存 <span title="${escapeHtml(formatNumber(usage.cached_input_tokens))}">${escapeHtml(formatTokens(usage.cached_input_tokens))}</span></div>`;
      const output = `<span title="${escapeHtml(formatNumber(usage.output_tokens))}">${escapeHtml(formatTokens(usage.output_tokens))}</span><div class="cell-sub">推理 <span title="${escapeHtml(formatNumber(usage.reasoning_output_tokens))}">${escapeHtml(formatTokens(usage.reasoning_output_tokens))}</span></div>`;
      const total = `<span title="${escapeHtml(formatNumber(row.total_tokens))}">${escapeHtml(formatTokens(row.total_tokens))}</span>`;
      if (group === 'date') {
        return `<tr>
          <td><div class="cell-main">${escapeHtml(row.date)}</div><div class="cell-sub">最近 ${escapeHtml(formatTime(row.last_at))}</div></td>
          <td><div class="cell-main">${escapeHtml(formatNumber(row.records))} 条记录</div><div class="cell-sub">${escapeHtml(String((row.models || []).length))} 个模型</div></td>
          <td class="num">${tokens}</td><td class="num">${output}</td><td class="num">${total}</td><td class="num">${cost}</td><td class="num">${escapeHtml(formatNumber(row.records))}</td>
        </tr>`;
      }
      if (group === 'model') {
        return `<tr>
          <td><div class="cell-main">${escapeHtml((row.models || ['未知模型'])[0])}</div><div class="cell-sub">最近 ${escapeHtml(formatTime(row.last_at))}</div></td>
          <td>${escapeHtml(formatNumber(row.records))} 条<div class="cell-sub">${escapeHtml(String((row.models || []).length))} 个会话/模型组合</div></td>
          <td class="num">${tokens}</td><td class="num">${output}</td><td class="num">${total}</td><td class="num">${cost}</td><td class="num">${escapeHtml(formatNumber(row.records))}</td>
        </tr>`;
      }
      if (group === 'account') {
        const products = (row.products || []).map((product) => `<span class="chip">${escapeHtml(product)}</span>`).join(' ');
        return `<tr>
          <td><div class="cell-main">${escapeHtml(row.account || '未知账号')}</div><div class="cell-sub">${escapeHtml(row.account_id || row.account_key || '未记录账号 ID')}</div></td>
          <td><div>${escapeHtml(formatNumber(row.records))} 条记录</div><div class="cell-sub">${products || escapeHtml(String((row.models || []).length)) + ' 个模型'}</div></td>
          <td class="num">${tokens}</td><td class="num">${output}</td><td class="num">${total}</td><td class="num">${cost}</td><td class="num">${escapeHtml(formatNumber(row.records))}</td>
        </tr>`;
      }
      const sessionLabel = row.session_id || (row.session_path || '').split('/').pop() || '未知会话';
      // 中文注释：账号可能是很长的 account_id（UUID），截断单行显示，完整值放 title。
      const accountCell = row.account
        ? `<div class="cell-sub truncate" title="${escapeHtml(row.account)}">${escapeHtml(row.account)} · ${escapeHtml(formatNumber(row.records))} 条</div>`
        : `<div class="cell-sub">${escapeHtml(formatNumber(row.records))} 条</div>`;
      // 中文注释：模型列已显示主模型，项目列的模型 chip 只补充其余模型，避免重复。
      const extraModels = (row.models || []).filter((model) => model && model !== row.model);
      const extraChips = extraModels.map((model) => `<span class="chip">${escapeHtml(model)}</span>`).join(' ');
      return `<tr>
        <td><div class="cell-main">${escapeHtml(formatTime(row.last_at))}</div><div class="cell-sub">${escapeHtml(row.date)}</div></td>
        <td><button class="chip-button" type="button" data-usage-session="${escapeHtml(row.session_id || '')}" title="下钻到该会话">${escapeHtml(String(sessionLabel).slice(0, 12))}</button>${accountCell}</td>
        <td>${escapeHtml(row.model || '—')}</td>
        <td><span class="truncate" title="${escapeHtml(row.project || '')}">${escapeHtml(row.project || '未知目录')}</span>${extraChips ? `<div class="cell-sub">${extraChips}</div>` : ''}</td>
        <td class="num">${tokens}</td><td class="num">${output}</td><td class="num">${total}</td><td class="num">${cost}</td><td class="num">${escapeHtml(formatNumber(row.records))}</td>
      </tr>`;
    }).join('');
    const pager = totalPages > 1
      ? `<div class="table-actions"><button class="btn" type="button" data-us-page="-1" ${usageSearchPage === 0 ? 'disabled' : ''}>上一页</button><span class="muted">第 ${usageSearchPage + 1} / ${totalPages} 页 · 共 ${escapeHtml(formatNumber(search.matched_rows || 0))} 行</span><button class="btn" type="button" data-us-page="1" ${usageSearchPage >= totalPages - 1 ? 'disabled' : ''}>下一页</button></div>`
      : '';
    container.innerHTML = `<div class="table-wrap"><table class="tight usage-table">
        <thead>${header}</thead>
        <tbody>${body}</tbody>
      </table></div>${pager}`;
    container.querySelectorAll('[data-usage-session]').forEach((button) => {
      button.addEventListener('click', () => {
        const value = button.dataset.usageSession || '';
        if (!value) return;
        const input = document.getElementById('usage-search-keyword');
        if (input) input.value = value;
        usageSearchPage = 0;
        refreshUsageSearch();
      });
    });
    container.querySelectorAll('[data-us-page]').forEach((button) => {
      button.addEventListener('click', () => {
        usageSearchPage += Number(button.dataset.usPage || 0);
        refreshUsageSearch();
      });
    });
    container.querySelectorAll('[data-us-sort]').forEach((header) => {
      header.addEventListener('click', () => {
        const select = document.getElementById('usage-search-sort');
        if (select) select.value = header.dataset.usSort || 'recent';
        usageSearchPage = 0;
        refreshUsageSearch();
      });
    });
  };
  const refreshUsageSearch = async () => {
    const container = document.getElementById('usage-search-content');
    const button = document.getElementById('usage-search-load-button');
    if (button) {
      button.disabled = true;
      button.classList.add('is-spinning');
    }
    try {
      const response = await fetch(`/api/usage/search?${usageSearchQueryString()}`, { cache: 'no-store' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      renderUsageSearch(await response.json());
    } catch (error) {
      if (container) container.innerHTML = `<div class="empty-state">用量检索失败：${escapeHtml(error.message)}</div>`;
    } finally {
      if (button) {
        button.disabled = false;
        button.classList.remove('is-spinning');
      }
    }
  };
  // 磁盘与会话管理：目录占用、归档与清理。
  let housekeepingState = null;
  // 中文注释：版本残留状态与磁盘状态一起用于顶部「快速释放」，声明放在前面避免先读后声明。
  let packagesState = null;
  let projectUsageState = null;
  // 中文注释：项目卡片默认只看前 5 个，展开状态跨刷新保持。
  let housekeepingProjectsExpanded = false;
  // 中文注释：会话表格的当前页码；切换筛选条件时归零，刷新时按总页数收敛。
  let housekeepingTablePage = 0;
  // 中文注释：会话表格的列排序；空值表示保持后端「体积 × 闲置时长」的默认顺序。
  let housekeepingSortKey = '';
  let housekeepingSortDir = -1;
  // 中文注释：选中值独立于下拉框 DOM；选项暂时消失时也不能回退成全部 Agent。
  let housekeepingSelectedProduct = '';
  let housekeepingRequestSequence = 0;
  const housekeepingValue = (id, fallback) => {
    const element = document.getElementById(id);
    if (!element) return fallback;
    const raw = String(element.value || '').trim();
    if (!raw) return fallback;
    const number = Number(raw);
    return Number.isFinite(number) ? number : fallback;
  };
  const housekeepingCriteria = () => {
    const projectElement = document.getElementById('housekeeping-project');
    const project = projectElement ? String(projectElement.value || '').trim() : '';
    return {
      days: Math.max(1, Math.round(housekeepingValue('housekeeping-days', 30))),
      min_size_mb: Math.max(0, housekeepingValue('housekeeping-min-size', 0)),
      project,
      product: housekeepingSelectedProduct
    };
  };
  const housekeepingDirectories = (summary) => (
    Array.isArray(summary.directories) ? summary.directories : []
  );
  const housekeepingVisibleDirectories = (summary) => {
    const directories = housekeepingDirectories(summary);
    return housekeepingSelectedProduct
      ? directories.filter((item) => item.product === housekeepingSelectedProduct)
      : directories;
  };
  const housekeepingTotals = (summary, directories) => {
    if (!housekeepingSelectedProduct) return summary.totals || {};
    return directories.reduce((totals, item) => ({
      bytes: totals.bytes + Number(item.bytes || 0),
      files: totals.files + Number(item.files || 0),
      session_bytes: totals.session_bytes + Number(item.session_bytes || 0),
      session_files: totals.session_files + Number(item.session_files || 0),
      directories: totals.directories + 1
    }), { bytes: 0, files: 0, session_bytes: 0, session_files: 0, directories: 0 });
  };
  const housekeepingReminders = (summary, directories) => {
    const reminders = Array.isArray(summary.reminders) ? summary.reminders : [];
    if (!housekeepingSelectedProduct) return reminders;
    const paths = new Set(directories.map((item) => String(item.path || '')));
    return reminders.filter((item) => item.path && paths.has(String(item.path)));
  };
  const housekeepingProductLabel = (product) => {
    if (!product) return '';
    const summary = (latestState && latestState.housekeeping) || {};
    const item = housekeepingDirectories(summary).find((entry) => entry.product === product);
    return String((item && (item.product_label || item.label)) || product);
  };
  const renderHousekeepingAgents = (directories) => {
    const select = document.getElementById('housekeeping-agent');
    if (!select) return;
    const grouped = new Map();
    directories.forEach((item) => {
      const product = String(item.product || '').trim();
      if (!product) return;
      const current = grouped.get(product) || {
        product,
        label: String(item.product_label || item.label || product),
        bytes: 0
      };
      current.bytes += Number(item.bytes || 0);
      grouped.set(product, current);
    });
    // 中文注释：旧用量索引里的 Agent 可能已无数据目录，仍要能筛选其项目。
    const projects = projectUsageState && Array.isArray(projectUsageState.projects) ? projectUsageState.projects : [];
    projects.forEach((project) => {
      (project.agents || []).forEach((product) => {
        if (!product || grouped.has(product)) return;
        grouped.set(product, { product, label: housekeepingProductLabel(product), bytes: 0 });
      });
    });
    // 中文注释：同一产品的多个账号目录合并，按合计占用降序展示。
    const agents = Array.from(grouped.values()).sort((left, right) => (
      right.bytes - left.bytes || left.label.localeCompare(right.label)
    ));
    // 中文注释：目录临时不可见时补一个保留项，避免界面看似回到全部而筛选仍生效。
    if (housekeepingSelectedProduct && !grouped.has(housekeepingSelectedProduct)) {
      agents.push({
        product: housekeepingSelectedProduct,
        label: housekeepingProductLabel(housekeepingSelectedProduct),
        bytes: 0
      });
    }
    select.innerHTML = '<option value="">全部 Agent</option>' + agents.map((item) => (
      `<option value="${escapeHtml(item.product)}">${escapeHtml(item.label)} — ${escapeHtml(formatDataSize(item.bytes))}</option>`
    )).join('');
    select.value = housekeepingSelectedProduct;
  };
  const renderHousekeepingStats = (summary, payload) => {
    const container = document.getElementById('housekeeping-stats');
    if (!container) return;
    const directories = housekeepingVisibleDirectories(summary);
    const totals = housekeepingTotals(summary, directories);
    const preview = (payload && payload.preview) || summary.preview || {};
    const archives = (payload && payload.archives) || [];
    const reminderCount = housekeepingReminders(summary, directories).length;
    const singleWarn = (summary.thresholds || {}).single_warn_bytes || 0;
    container.innerHTML = [
      `<div class="stat"><div class="stat-label">目录合计</div><div class="stat-value">${escapeHtml(formatDataSize(totals.bytes || 0))}</div><div class="stat-foot">${escapeHtml(formatNumber(totals.directories || 0))} 个目录 · ${escapeHtml(formatNumber(totals.files || 0))} 个文件</div></div>`,
      `<div class="stat"><div class="stat-label">会话文件</div><div class="stat-value">${escapeHtml(formatDataSize(totals.session_bytes || 0))}</div><div class="stat-foot">${escapeHtml(formatNumber(totals.session_files || 0))} 个会话文件</div></div>`,
      `<div class="stat"><div class="stat-label">可归档 / 清理</div><div class="stat-value ${Number(preview.count || 0) > 0 ? 'warn' : 'ok'}">${escapeHtml(formatNumber(preview.count || 0))} 个</div><div class="stat-foot">约 ${escapeHtml(formatDataSize(preview.bytes || 0))} · 跳过活动 ${escapeHtml(formatNumber(preview.skipped_active || 0))} 个</div></div>`,
      `<div class="stat"><div class="stat-label">已有归档</div><div class="stat-value">${escapeHtml(formatNumber(archives.length))} 份</div><div class="stat-foot">${escapeHtml(summary.archive_dir ? String(summary.archive_dir).split('/').slice(-2).join('/') : '未配置归档目录')}</div></div>`,
      `<div class="stat"><div class="stat-label">单目录阈值</div><div class="stat-value ${reminderCount ? 'danger' : 'ok'}" style="font-size:calc(17px * var(--font-scale, 1))">${escapeHtml(formatDataSize(singleWarn || 0))}</div><div class="stat-foot">${reminderCount ? `${escapeHtml(formatNumber(reminderCount))} 条磁盘提醒` : '当前未超阈值'}</div></div>`
    ].join('');
  };
  const renderHousekeeping = (state) => {
    const container = document.getElementById('housekeeping-content');
    const countLabel = document.getElementById('housekeeping-count');
    if (!container) return;
    const summary = (state && state.housekeeping) || {};
    const allDirectories = housekeepingDirectories(summary);
    renderHousekeepingAgents(allDirectories);
    const directories = housekeepingVisibleDirectories(summary);
    if (summary.available === false) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">磁盘统计不可用</span><span class="empty-hint">监控进程未启动磁盘扫描，或状态目录不可读。</span></div>';
      if (countLabel) countLabel.textContent = '不可用';
      return;
    }
    // 中文注释：GET 预览已带 Agent / 项目条件，/api/state 的预览始终是全局值。
    const preview = (housekeepingState && housekeepingState.preview) || summary.preview || {};
    renderHousekeepingStats(summary, housekeepingState);
    const reminderBanners = housekeepingReminders(summary, directories).map((reminder) => (
      `<div class="alert-banner ${reminder.level === 'danger' ? 'danger' : 'warn'}">${escapeHtml(reminder.message || reminder.title || '')}</div>`
    )).join('');
    const cards = directories.map((item) => {
      const bytes = Number(item.bytes || 0);
      const sessionBytes = Number(item.session_bytes || 0);
      const sessionShare = bytes > 0 ? Math.min(100, Math.round(sessionBytes / bytes * 100)) : 0;
      const ratio = bytes > 0
        ? `<div class="ratio" title="会话文件占 ${sessionShare}%"><span class="ratio-sessions" style="width:${sessionShare}%"></span><span class="ratio-other" style="width:${100 - sessionShare}%"></span></div>`
        : '';
      const children = (item.top_children || []).slice(0, 4).map((child) => (
        `<span class="chip">${escapeHtml(child.name)} ${escapeHtml(formatDataSize(child.bytes || 0))}</span>`
      )).join('');
      return `<article class="mini-card">
        <div class="mini-card-head">
          <div><div class="mini-card-title">${escapeHtml(item.label || '未知目录')}</div><div class="mini-card-path" title="${escapeHtml(item.path || '')}">${escapeHtml(item.path || '')}</div></div>
          <span class="pill ${item.cleanable ? 'ok' : 'other'}">${item.cleanable ? '可归档' : '仅统计'}</span>
        </div>
        <div class="mini-card-metrics">
          <div><div class="metric-label">占用</div><div class="metric-value">${escapeHtml(formatDataSize(bytes))}</div></div>
          <div><div class="metric-label">会话文件</div><div class="metric-value">${escapeHtml(formatDataSize(sessionBytes))}<div class="cell-sub">${escapeHtml(formatNumber(item.session_files || 0))} 个</div></div></div>
          <div><div class="metric-label">文件总数</div><div class="metric-value">${escapeHtml(formatNumber(item.files || 0))}</div></div>
        </div>
        ${ratio}
        ${children ? `<div class="chip-list">${children}</div>` : ''}
      </article>`;
    }).join('');
    const scanNote = summary.observed_at
      ? `上次扫描 ${formatTime(summary.observed_at)}`
      : '尚未完成扫描';
    // 中文注释：目录明细默认折叠，摘要行直接给出目录数和扫描时间，不必展开也能看到规模。
    const dirsSummary = document.getElementById('housekeeping-dirs-summary');
    if (dirsSummary) dirsSummary.textContent = `按目录统计 · ${directories.length} 个目录 · ${scanNote}`;
    const dirsBody = document.getElementById('housekeeping-dirs-body');
    if (dirsBody) {
      dirsBody.innerHTML = cards ? `<div class="card-grid">${cards}</div>` : '<div class="empty-state"><span class="empty-title">没有需要统计的目录</span></div>';
    }
    // 中文注释：按项目筛选时提示因此被跳过的其他项目文件数。
    const skippedProjectNote = Number(preview.skipped_project || 0) > 0
      ? `<div class="usage-note">按项目筛选：另有 ${escapeHtml(formatNumber(preview.skipped_project))} 个文件因属于其他项目被跳过。</div>`
      : '';
    container.innerHTML = `${reminderBanners}
      <div class="usage-note">按当前条件（${escapeHtml(String(preview.criteria ? preview.criteria.older_than_days : 30))} 天前、非活动）可归档或清理 ${escapeHtml(formatNumber(preview.count || 0))} 个文件（${escapeHtml(formatNumber(preview.sessions || 0))} 个会话），约 ${escapeHtml(formatDataSize(preview.bytes || 0))}；过新跳过 ${escapeHtml(formatNumber(preview.skipped_recent || 0))} 个。</div>
      ${skippedProjectNote}`;
    renderHousekeepingQuick();
  };

  // 中文注释：多个 Agent 共用的项目在各自筛选下都显示，「全部」只计一次。
  const projectUsageVisible = (payload) => {
    const projects = payload && Array.isArray(payload.projects) ? payload.projects : [];
    return housekeepingSelectedProduct
      ? projects.filter((project) => (project.agents || []).includes(housekeepingSelectedProduct))
      : projects;
  };
  const projectUsageTotals = (projects) => {
    const totals = { bytes: 0, safe_bytes: 0, safe_entries: 0, review_bytes: 0, review_entries: 0 };
    projects.forEach((project) => {
      Object.keys(totals).forEach((key) => { totals[key] += Number(project[key] || 0); });
    });
    return totals;
  };
  // 中文注释：顶部「快速释放」：把版本残留、会话和项目目录三类可释放空间并排列出，各给一个跳转入口，
  // 用户不用先滚过目录明细。数字来自已有状态，不触发新的扫描或删除。
  const renderHousekeepingQuick = () => {
    const container = document.getElementById('housekeeping-quick');
    const countLabel = document.getElementById('housekeeping-count');
    if (!container) return;
    const preview = (housekeepingState && housekeepingState.preview) || {};
    const sessionCount = Number(preview.count || 0);
    const sessionBytes = Number(preview.bytes || 0);
    const pkgTotals = (packagesState && packagesState.report && packagesState.report.totals) || {};
    const pkgCount = Number(pkgTotals.removable_count || 0);
    const pkgBytes = Number(pkgTotals.removable_bytes || 0);
    const pkgCleanable = Boolean(packagesState && packagesState.cleanup_enabled);
    // 中文注释：项目目录只把「可安全清理」计入合计，需确认的部分不算可释放。
    const projectScanned = Boolean(projectUsageState && projectUsageState.scanned);
    const projectTotals = projectUsageTotals(projectUsageVisible(projectUsageState));
    if (countLabel) {
      // 中文注释：包残留保持全局；选中 Agent 时顶部合计只计该 Agent 的会话和项目。
      const quickBytes = sessionBytes + projectTotals.safe_bytes + (housekeepingSelectedProduct ? 0 : pkgBytes);
      const quickCount = sessionCount + projectTotals.safe_entries + (housekeepingSelectedProduct ? 0 : pkgCount);
      countLabel.textContent = `可释放约 ${formatDataSize(quickBytes)} · ${formatNumber(quickCount)} 项`;
    }
    if (!housekeepingState && !packagesState && !projectUsageState) {
      container.innerHTML = '';
      return;
    }
    const packageAction = pkgCount && pkgCleanable ? '查看并清理' : '查看';
    const sessionAction = sessionCount ? '查看并处理' : '查看';
    container.innerHTML = `<div class="hk-quick-item">
        <div class="hk-quick-label">旧版本包</div>
        <div class="hk-quick-value">${escapeHtml(formatDataSize(pkgBytes))}</div>
        <div class="cell-sub">${escapeHtml(formatNumber(pkgCount))} 份可清理 · 清理后下次升级会重新下载</div>
        <a class="btn mini" href="#packages-block">${packageAction}</a>
      </div>
      <div class="hk-quick-item">
        <div class="hk-quick-label">旧会话</div>
        <div class="hk-quick-value">${escapeHtml(formatDataSize(sessionBytes))}</div>
        <div class="cell-sub">${escapeHtml(formatNumber(sessionCount))} 个符合当前条件 · 归档后可恢复</div>
        <a class="btn mini" href="#housekeeping-actions">${sessionAction}</a>
      </div>
      <div class="hk-quick-item">
        <div class="hk-quick-label">项目目录</div>
        <div class="hk-quick-value">${projectScanned ? escapeHtml(formatDataSize(projectTotals.safe_bytes)) : '尚未扫描'}</div>
        <div class="cell-sub">${projectScanned ? `${escapeHtml(formatNumber(projectTotals.safe_entries))} 项可安全清理 · 另有 ${escapeHtml(formatDataSize(projectTotals.review_bytes))} 需确认` : '手动扫描后显示缓存和运行结果'}</div>
        <a class="btn mini" href="#project-usage-block">${projectScanned ? '查看' : '前往扫描'}</a>
      </div>`;
  };
  const renderHousekeepingActions = () => {
    const container = document.getElementById('housekeeping-actions');
    if (!container) return;
    if (!housekeepingState) {
      container.innerHTML = '';
      renderHousekeepingQuick();
      return;
    }
    const payload = housekeepingState;
    const preview = payload.preview || {};
    const files = Array.isArray(preview.files) ? preview.files : [];
    const archives = Array.isArray(payload.archives) ? payload.archives : [];
    // 中文注释：选中项目时展示该项目的全部会话（含状态与行级操作），
    // 否则只列出符合当前条件、可批量处理的会话。
    const projectSessions = Array.isArray(payload.project_sessions) ? payload.project_sessions : null;
    const selectedProject = housekeepingCriteria().project;
    const sessionButtons = (path) => `<button class="btn mini" type="button" data-hk-action="archive" data-hk-session="${escapeHtml(path)}">归档</button> <button class="btn mini danger" type="button" data-hk-action="clean" data-hk-session="${escapeHtml(path)}">清理</button>`;
    let tableTitle = '待处理会话';
    let tableMeta = `${escapeHtml(formatNumber(preview.count || 0))} 个文件 · ${escapeHtml(formatNumber(preview.sessions || 0))} 个会话 · ${escapeHtml(formatDataSize(preview.bytes || 0))}`;
    let table = '';
    // 中文注释：两个列表共用一个分页器；默认保持后端「体积 × 闲置时长」降序，
    // 点击表头后在前端按列排序（原始数组不动，取消排序可回到默认顺序）。
    const rawSource = projectSessions || files;
    const source = housekeepingSortKey
      ? [...rawSource].sort((left, right) => {
          let result = 0;
          if (housekeepingSortKey === 'modified') result = Number(left.modified_at || 0) - Number(right.modified_at || 0);
          else if (housekeepingSortKey === 'size') result = Number(left.size || 0) - Number(right.size || 0);
          else if (housekeepingSortKey === 'project') result = String(left.project || '').localeCompare(String(right.project || ''));
          else if (housekeepingSortKey === 'path') result = String(left.path || '').localeCompare(String(right.path || ''));
          return result * housekeepingSortDir;
        })
      : rawSource;
    // 中文注释：可排序表头；当前排序列带箭头，数字列保持右对齐。
    const hkSortHeader = (label, key, numeric) => {
      const active = housekeepingSortKey === key;
      const classes = `${numeric ? 'num ' : ''}sortable${active ? ' sorted' : ''}`;
      const arrow = active ? (housekeepingSortDir === 1 ? ' ▲' : ' ▼') : '';
      return `<th class="${classes}" data-hk-sort="${key}">${label}${arrow}</th>`;
    };
    const pageSize = 10;
    const maxPage = Math.max(0, Math.ceil(source.length / pageSize) - 1);
    housekeepingTablePage = Math.min(Math.max(0, housekeepingTablePage), maxPage);
    const pageItems = source.slice(housekeepingTablePage * pageSize, (housekeepingTablePage + 1) * pageSize);
    const pager = source.length > pageSize
      ? `<div class="table-actions"><button class="btn" type="button" data-hk-page="-1" ${housekeepingTablePage === 0 ? 'disabled' : ''}>上一页</button><span class="muted">第 ${housekeepingTablePage + 1} / ${maxPage + 1} 页 · 共 ${escapeHtml(formatNumber(source.length))} 个</span><button class="btn" type="button" data-hk-page="1" ${housekeepingTablePage >= maxPage ? 'disabled' : ''}>下一页</button></div>`
      : '';
    if (projectSessions) {
      tableTitle = `项目 ${selectedProject} 的会话`;
      tableMeta = `共 ${escapeHtml(formatNumber(projectSessions.length))} 个 · 符合当前条件 ${escapeHtml(formatNumber(preview.count || 0))} 个`;
      const projectRows = pageItems.map((item) => {
        const state = item.archive_state || {};
        const status = state.eligible
          ? '<span class="pill ok">可归档</span>'
          : `<span class="pill other">${escapeHtml(state.reason || '暂不可归档')}</span>`;
        return `<tr>
      <td><div class="cell-main">${escapeHtml(formatTime(item.modified_at))}</div><div class="cell-sub">${escapeHtml(String(item.session_id || '').slice(0, 12))}</div></td>
      <td><span class="truncate" title="${escapeHtml(item.path || '')}">${escapeHtml(item.path || '')}</span></td>
      <td class="num">${escapeHtml(formatDataSize(item.size || 0))}</td>
      <td>${status}</td>
      <td>${state.eligible ? sessionButtons(item.path || '') : ''}</td>
    </tr>`;
      }).join('');
      table = projectRows
        ? `<div class="table-wrap"><table class="tight"><thead><tr>${hkSortHeader('最后修改', 'modified')}${hkSortHeader('会话文件', 'path')}${hkSortHeader('大小', 'size', true)}<th>状态</th><th>操作</th></tr></thead><tbody>${projectRows}</tbody></table></div>${pager}`
        : '<div class="empty-state"><span class="empty-title">该项目下没有会话文件</span></div>';
    } else {
      const rows = pageItems.map((item) => `<tr>
      <td><div class="cell-main">${escapeHtml(formatTime(item.modified_at))}</div><div class="cell-sub">${escapeHtml(String(item.session_id || '').slice(0, 12))}</div></td>
      <td><span class="truncate" title="${escapeHtml(item.project || '')}">${escapeHtml(item.project || '未知项目')}</span></td>
      <td><span class="truncate" title="${escapeHtml(item.path || '')}">${escapeHtml(item.path || '')}</span></td>
      <td class="num">${escapeHtml(formatDataSize(item.size || 0))}</td>
      <td>${sessionButtons(item.path || '')}</td>
    </tr>`).join('');
      table = rows
        ? `<div class="table-wrap"><table class="tight"><thead><tr>${hkSortHeader('最后修改', 'modified')}${hkSortHeader('项目', 'project')}${hkSortHeader('会话文件', 'path')}${hkSortHeader('大小', 'size', true)}<th>操作</th></tr></thead><tbody>${rows}</tbody></table></div>${pager}`
        : '<div class="empty-state"><span class="empty-title">当前条件下没有可处理的会话</span><span class="empty-hint">放宽保留天数或降低体积下限再试。</span></div>';
    }
    const archiveCards = archives.map((item) => `<article class="mini-card">
      <div class="mini-card-head">
        <div><div class="mini-card-title">${escapeHtml(String(item.archive || '').split('/').pop() || '')}</div><div class="mini-card-path">${escapeHtml(item.created_at ? formatTime(item.created_at) : '时间未知')}</div></div>
        <button class="btn mini" type="button" data-housekeeping-restore="${escapeHtml(String(item.archive || '').split('/').pop() || '')}">恢复到原路径</button>
      </div>
      <div class="mini-card-metrics">
        <div><div class="metric-label">文件数</div><div class="metric-value">${escapeHtml(item.count === null || item.count === undefined ? '—' : formatNumber(item.count))}</div></div>
        <div><div class="metric-label">归档大小</div><div class="metric-value">${escapeHtml(formatDataSize(item.bytes || 0))}</div></div>
      </div>
      ${typeof item.original_bytes === 'number' ? `<div class="usage-note">原始 ${escapeHtml(formatDataSize(item.original_bytes))} → 归档 ${escapeHtml(formatDataSize(item.bytes || 0))}，节省 ${escapeHtml(formatDataSize(item.saved_bytes || 0))}</div>` : ''}
    </article>`).join('');
    container.innerHTML = `<div class="account-subtitle"><span>${escapeHtml(tableTitle)}</span><span class="muted">${tableMeta}</span></div>
      <div class="usage-note">归档会先打包 tar.gz 并写 manifest，校验通过后才删除原文件，可随时恢复；直接清理不可撤销。活动会话、10 分钟内改动过的文件会始终跳过。<br>列表按体积 × 闲置时长排序，最久未用且占用最大的排在最前。</div>
      ${table}
      ${archives.length ? `<details class="hk-details"><summary>已有归档 · ${escapeHtml(formatNumber(archives.length))} 份</summary><div class="card-grid compact-grid">${archiveCards}</div></details>` : ''}`;
    renderHousekeepingQuick();
    container.querySelectorAll('[data-hk-session]').forEach((button) => {
      button.addEventListener('click', () => {
        const path = button.dataset.hkSession || '';
        const action = button.dataset.hkAction || 'archive';
        if (!path) return;
        if (action === 'clean') {
          if (!window.confirm(`确认直接删除这个会话文件？删除不可撤销，建议先归档。用量统计和提问索引会保留，提问原文仍在本机。\n${path}`)) return;
        } else if (!window.confirm(`确认把这个会话压缩归档（tar.gz）并删除原文件？可在「磁盘与会话管理」里恢复。用量统计和提问索引会保留，提问原文仍在本机。\n${path}`)) return;
        manageSession(action, path);
      });
    });
    container.querySelectorAll('[data-hk-page]').forEach((button) => {
      button.addEventListener('click', () => {
        housekeepingTablePage += Number(button.dataset.hkPage || 0);
        renderHousekeepingActions();
      });
    });
    container.querySelectorAll('[data-hk-sort]').forEach((header) => {
      header.addEventListener('click', () => {
        const key = header.dataset.hkSort || '';
        if (housekeepingSortKey === key) {
          housekeepingSortDir = -housekeepingSortDir;
        } else {
          housekeepingSortKey = key;
          // 中文注释：时间/大小默认降序（最新、最大在前），文本列默认升序。
          housekeepingSortDir = key === 'project' || key === 'path' ? 1 : -1;
        }
        housekeepingTablePage = 0;
        renderHousekeepingActions();
      });
    });
    container.querySelectorAll('[data-housekeeping-restore]').forEach((button) => {
      button.addEventListener('click', () => {
        const name = button.dataset.housekeepingRestore || '';
        if (!window.confirm(`确认从归档 ${name} 恢复会话文件到原始路径？`)) return;
        mutateHousekeeping('restore', { archive: name });
      });
    });
  };
  // 中文注释：按项目聚合的归档入口 + 项目筛选下拉；响应里没有 projects 字段时保持现状。
  const renderHousekeepingProjects = (projects) => {
    if (!Array.isArray(projects)) return;
    const select = document.getElementById('housekeeping-project');
    if (select) {
      const current = select.value;
      select.innerHTML = '<option value="">全部项目</option>' + projects.map((item) => (
        `<option value="${escapeHtml(item.project)}">${escapeHtml(item.project)} — ${escapeHtml(formatNumber(item.files || 0))} 个文件 / ${escapeHtml(formatDataSize(item.bytes || 0))}</option>`
      )).join('');
      // 中文注释：刷新后保留选中值；项目已消失则回退「全部项目」。
      select.value = projects.some((item) => item.project === current) ? current : '';
    }
    const container = document.getElementById('housekeeping-projects');
    if (!container) return;
    if (!projects.length) {
      container.innerHTML = '';
      return;
    }
    // 中文注释：默认只展示占用最大的前 5 个项目，其余折叠。
    const visible = housekeepingProjectsExpanded ? projects : projects.slice(0, 5);
    const cards = visible.map((item) => `<article class="mini-card">
      <div class="mini-card-head">
        <div><div class="mini-card-title truncate" title="${escapeHtml(item.project)}">${escapeHtml(item.project)}</div><div class="mini-card-path">${escapeHtml(formatTime(item.oldest_at))} → ${escapeHtml(formatTime(item.newest_at))}</div></div>
      </div>
      <div class="mini-card-metrics">
        <div><div class="metric-label">会话文件</div><div class="metric-value">${escapeHtml(formatNumber(item.files || 0))}</div></div>
        <div><div class="metric-label">占用</div><div class="metric-value">${escapeHtml(formatDataSize(item.bytes || 0))}</div></div>
        ${item.selected_files !== undefined ? `<div><div class="metric-label">符合当前条件</div><div class="metric-value">${escapeHtml(formatNumber(item.selected_files))}<div class="cell-sub">${escapeHtml(formatDataSize(item.selected_bytes || 0))}</div></div></div>` : ''}
      </div>
      <div class="mini-card-actions"><button class="btn mini warn" type="button" data-housekeeping-project="${escapeHtml(item.project)}">压缩归档</button><button class="btn mini danger" type="button" data-housekeeping-project-clean="${escapeHtml(item.project)}">直接清理</button></div>
    </article>`).join('');
    const hiddenCount = projects.length - visible.length;
    const toggle = projects.length > 5
      ? `<div class="table-actions"><button id="housekeeping-projects-toggle" class="btn" type="button">${housekeepingProjectsExpanded ? '收起其余项目' : `展开其余 ${escapeHtml(formatNumber(hiddenCount))} 个项目`}</button></div>`
      : '';
    container.innerHTML = `<div class="account-subtitle"><span>按项目（会话文件）归档</span><span class="muted">${escapeHtml(formatNumber(projects.length))} 个项目</span></div><div class="card-grid compact-grid">${cards}</div>${toggle}`;
    container.querySelectorAll('[data-housekeeping-project]').forEach((button) => {
      button.addEventListener('click', () => {
        const project = button.dataset.housekeepingProject || '';
        if (!project) return;
        if (!window.confirm(housekeepingProjectAllConfirm('archive', project))) return;
        mutateHousekeeping('archive', { project, all_sessions: true });
      });
    });
    container.querySelectorAll('[data-housekeeping-project-clean]').forEach((button) => {
      button.addEventListener('click', () => {
        const project = button.dataset.housekeepingProjectClean || '';
        if (!project) return;
        if (!window.confirm(housekeepingProjectAllConfirm('clean', project))) return;
        mutateHousekeeping('clean', { project, all_sessions: true });
      });
    });
    document.getElementById('housekeeping-projects-toggle')?.addEventListener('click', () => {
      housekeepingProjectsExpanded = !housekeepingProjectsExpanded;
      renderHousekeepingProjects(projects);
    });
  };
  // 项目目录占用：手动扫描项目工作目录，分类、预览并确认删除中间结果。
  let projectUsageSequence = 0;
  let projectUsagePolling = false;
  const projectUsageValue = (id, fallback) => {
    const element = document.getElementById(id);
    if (!element) return fallback;
    const number = Number(String(element.value || '').trim());
    return Number.isFinite(number) ? number : fallback;
  };
  const projectUsageCriteria = () => ({
    mode: (document.getElementById('project-usage-mode')?.value || 'older_than'),
    days: Math.max(1, Math.round(projectUsageValue('project-usage-days', 30))),
    keep: Math.max(1, Math.round(projectUsageValue('project-usage-keep', 5)))
  });
  const projectUsageKindLabel = (kind) => ({
    cache: '可重新生成的缓存',
    suspected: '疑似运行结果',
    uncertain: '不确定',
    protected: '受保护'
  }[kind] || kind || '');
  const projectUsageStateText = (state) => {
    if (!state) return '尚未扫描';
    if (state.state === 'running') {
      const total = Number(state.projects_total || 0);
      return `正在扫描 ${Number(state.projects_done || 0)} / ${total}`;
    }
    if (state.state === 'cancelled') return '扫描已取消';
    if (state.state === 'partial') return '扫描未完成，结果可能不完整';
    if (state.state === 'done') return '扫描完成';
    if (state.state === 'failed') return `扫描失败：${state.error || '未知原因'}`;
    return '尚未扫描';
  };
  // 中文注释：扫描状态写在独立位置，不覆盖删除结果和还没处理的预览。
  const projectUsageScanNote = (text) => {
    const container = document.getElementById('project-usage-scan-note');
    if (!container) return;
    container.innerHTML = text
      ? `<div class="alert-banner ${text.includes('失败') ? 'danger' : 'info'} action-result">${escapeHtml(text)}</div>`
      : '';
  };
  const projectUsageNote = (text) => {
    const container = document.getElementById('project-usage-preview');
    if (!container) return;
    container.innerHTML = `<div class="alert-banner ${text.includes('失败') ? 'danger' : 'info'} action-result">${escapeHtml(text)}</div>`;
  };
  const renderProjectUsagePreview = (preview) => {
    const container = document.getElementById('project-usage-preview');
    if (!container) return;
    if (!preview || !Array.isArray(preview.items) || preview.items.length === 0) {
      container.innerHTML = '<div class="usage-note">当前筛选条件下没有可删除的子项。</div>';
      return;
    }
    const rows = preview.items.map((item) => `<label class="pu-preview-item">
      <input type="checkbox" data-pu-item="${escapeHtml(item.path)}" data-pu-size="${Number(item.size || 0)}">
      <span class="mono truncate" title="${escapeHtml(item.path)}">${escapeHtml(item.path)}</span>
      <span class="muted">${escapeHtml(formatDataSize(item.size || 0))} · ${escapeHtml(formatTime(item.modified_at))}</span>
    </label>`).join('');
    const totalBytes = preview.items.reduce((sum, item) => sum + Number(item.size || 0), 0);
    container.innerHTML = `<div class="account-subtitle"><span>预览：${escapeHtml(preview.path || '')}</span><span class="muted">候选 ${escapeHtml(formatNumber(preview.items.length))} 项 · ${escapeHtml(formatDataSize(totalBytes))}；勾选后才会删除</span></div>
      ${preview.whole ? '<div class="usage-note">整目录预览：删除后不可撤销。</div>' : '<div class="usage-note">默认不勾选；只删除你勾选的项目。</div>'}
      <div class="pu-preview-list">${rows}</div>
      <div class="table-actions"><span class="muted" id="project-usage-selected">已选 0 项 · 0 B</span><button class="btn danger" id="project-usage-delete-button" type="button" disabled>删除已选</button></div>`;
    // 中文注释：候选表和项目卡片都可能离预览区较远，预览后滚动到可见位置。
    container.scrollIntoView?.({ block: 'nearest' });
    const updateSelected = () => {
      const checked = Array.from(container.querySelectorAll('[data-pu-item]:checked'));
      const bytes = checked.reduce((sum, item) => sum + Number(item.dataset.puSize || 0), 0);
      const label = document.getElementById('project-usage-selected');
      if (label) label.textContent = `已选 ${checked.length} 项 · ${formatDataSize(bytes)}`;
      const button = document.getElementById('project-usage-delete-button');
      if (button) button.disabled = checked.length === 0;
    };
    container.querySelectorAll('[data-pu-item]').forEach((box) => box.addEventListener('change', updateSelected));
    document.getElementById('project-usage-delete-button')?.addEventListener('click', async () => {
      const checked = Array.from(container.querySelectorAll('[data-pu-item]:checked'));
      if (!checked.length) return;
      const paths = checked.map((item) => item.dataset.puItem || '');
      const bytes = checked.reduce((sum, item) => sum + Number(item.dataset.puSize || 0), 0);
      const detail = paths.slice(0, 8).join('\n');
      if (!window.confirm(`确认直接删除以下 ${checked.length} 项（${formatDataSize(bytes)}）？\n${detail}${paths.length > 8 ? '\n…' : ''}\n删除不可撤销，受保护内容会被再次拒绝。`)) return;
      // 中文注释：令牌只能用一次，删除期间再次点击会用报错盖掉结果。
      const deleteButton = document.getElementById('project-usage-delete-button');
      if (deleteButton) deleteButton.disabled = true;
      try {
        const response = await fetch('/api/project-usage', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ action: 'delete', token: preview.token, items: paths, confirm: true })
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(payload.message || payload.error || `HTTP ${response.status}`);
        const failed = (payload.failed || []).length;
        const skipped = (payload.skipped || []).length;
        container.innerHTML = '';
        projectUsageNote(`已删除 ${payload.deleted_count || 0} 项，实际释放 ${formatDataSize(payload.freed_bytes || 0)}${failed ? `；${failed} 项失败` : ''}${skipped ? `；${skipped} 项跳过` : ''}。`);
        await refreshProjectUsage();
        startProjectUsageScan([preview.project]);
      } catch (error) {
        projectUsageNote(`删除失败：${error.message}`);
      }
    });
  };
  const previewProjectUsage = async (project, path, whole = false) => {
    const criteria = projectUsageCriteria();
    try {
      const response = await fetch('/api/project-usage', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          action: 'preview', project, path, whole,
          mode: criteria.mode, days: criteria.days, keep: criteria.keep
        })
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.message || payload.error || `HTTP ${response.status}`);
      renderProjectUsagePreview(payload);
    } catch (error) {
      projectUsageNote(`预览失败：${error.message}`);
    }
  };
  const startProjectUsageScan = async (projects) => {
    projectUsageScanNote('');
    try {
      const response = await fetch('/api/project-usage', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'scan', projects })
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.message || payload.error || `HTTP ${response.status}`);
      if (projectUsageState && payload.state) projectUsageState.state = payload.state;
      renderProjectUsage(projectUsageState);
      await pollProjectUsage();
    } catch (error) {
      projectUsageScanNote(`扫描失败：${error.message}`);
    }
  };
  const pollProjectUsage = async () => {
    if (projectUsagePolling) return;
    projectUsagePolling = true;
    const button = document.getElementById('project-usage-cancel-button');
    if (button) button.disabled = false;
    const deadline = Date.now() + 5 * 60 * 1000;
    let sequence = projectUsageSequence;
    try {
      while (Date.now() < deadline) {
        await new Promise((resolve) => window.setTimeout(resolve, 700));
        sequence = ++projectUsageSequence;
        const response = await fetch('/api/project-usage', { cache: 'no-store' });
        const payload = await response.json().catch(() => ({}));
        if (sequence !== projectUsageSequence) continue;
        if (!response.ok) throw new Error(payload.message || `HTTP ${response.status}`);
        projectUsageState = payload;
        projectUsageScanNote('');
        renderProjectUsage(payload);
        if (!payload.state || payload.state.state !== 'running') return;
      }
      projectUsageScanNote('扫描仍在后台执行，可稍后刷新查看。');
    } catch (error) {
      if (sequence === projectUsageSequence) projectUsageScanNote(`扫描状态读取失败：${error.message}`);
    } finally {
      projectUsagePolling = false;
      if (button) button.disabled = true;
    }
  };
  const refreshProjectUsage = async () => {
    const sequence = ++projectUsageSequence;
    try {
      const response = await fetch('/api/project-usage', { cache: 'no-store' });
      if (sequence !== projectUsageSequence) return;
      const payload = await response.json().catch(() => ({}));
      // 中文注释：解析响应正文时也可能发生新刷新，旧响应不能覆盖新的项目结果。
      if (sequence !== projectUsageSequence) return;
      if (!response.ok) throw new Error(payload.message || `HTTP ${response.status}`);
      projectUsageState = payload;
      projectUsageScanNote('');
      renderProjectUsage(payload);
      // 中文注释：打开页面时扫描可能已在后台执行，接着轮询直到结束。
      if (payload.state && payload.state.state === 'running') pollProjectUsage();
    } catch (error) {
      if (sequence !== projectUsageSequence) return;
      if (projectUsageState) {
        renderProjectUsage(projectUsageState);
        projectUsageScanNote(`扫描状态读取失败：${error.message}`);
        return;
      }
      const container = document.getElementById('project-usage-content');
      if (container) container.innerHTML = `<div class="empty-state"><span class="empty-title">项目占用读取失败</span><span class="empty-hint">${escapeHtml(error.message)}</span></div>`;
    }
  };
  const markProjectUsage = async (project, path, unmark) => {
    try {
      const response = await fetch('/api/project-usage', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: unmark ? 'unmark' : 'mark', project, path })
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.message || payload.error || `HTTP ${response.status}`);
      await refreshProjectUsage();
      projectUsageNote(payload.marked ? '已标记为中间结果，可以预览后删除。' : '已取消标记。');
    } catch (error) {
      projectUsageNote(`标记失败：${error.message}`);
    }
  };
  const projectUsageAdviceLabel = (entry) => {
    if (entry.advice === 'safe') return '可安全清理';
    if (entry.advice !== 'review') return '保留';
    if (entry.complete === false) return '需确认 · 未扫完';
    return entry.recent ? '需确认 · 10 分钟内有写入' : '需确认';
  };
  const projectUsageAgentChips = (agents) => (Array.isArray(agents) && agents.length
    ? `<div class="chip-list">${agents.map((agent) => `<span class="chip">${escapeHtml(housekeepingProductLabel(agent))}</span>`).join('')}</div>`
    : '');
  const projectUsagePreviewButtons = (project, entry) => {
    const whole = `<button class="btn mini warn" type="button" data-pu-whole="${escapeHtml(entry.path)}" data-pu-project="${escapeHtml(project)}">预览整目录</button>`;
    return entry.is_dir
      ? `${whole} <button class="btn mini" type="button" data-pu-preview="${escapeHtml(entry.path)}" data-pu-project="${escapeHtml(project)}">选择子项</button>`
      : whole;
  };
  const bindProjectUsagePreview = (container) => {
    container.querySelectorAll('[data-pu-preview]').forEach((button) => {
      button.addEventListener('click', () => previewProjectUsage(button.dataset.puProject || '', button.dataset.puPreview || '', false));
    });
    container.querySelectorAll('[data-pu-whole]').forEach((button) => {
      button.addEventListener('click', () => previewProjectUsage(button.dataset.puProject || '', button.dataset.puWhole || '', true));
    });
  };
  // 中文注释：后端候选是全局前 50 条；选中 Agent 时从可见项目重新取，避免小项目被挤掉。
  const projectUsageCandidates = (payload, projects) => {
    if (!housekeepingSelectedProduct) return Array.isArray(payload.candidates) ? payload.candidates : [];
    return projects.flatMap((project) => (project.entries || [])
      .filter((entry) => entry.deletable && !entry.covered)
      .map((entry) => ({ ...entry, project: project.path, project_name: project.name, agents: project.agents })))
      .sort((left, right) => Number(right.bytes || 0) - Number(left.bytes || 0))
      .slice(0, 50);
  };
  const projectUsageAnalysis = (payload, projects, totals) => {
    const candidates = projectUsageCandidates(payload, projects);
    const total = totals.safe_entries + totals.review_entries;
    const rows = candidates.map((entry) => `<tr>
        <td><span class="truncate" title="${escapeHtml(entry.path)}">${escapeHtml(entry.relative_path || entry.name || '')}</span><div class="cell-sub" title="${escapeHtml(entry.project || '')}">${escapeHtml(entry.project_name || entry.project || '')}</div></td>
        <td>${escapeHtml((entry.agents || []).map(housekeepingProductLabel).join(' · ') || '—')}</td>
        <td><span class="pill ${entry.advice === 'safe' ? 'ok' : 'warn'}">${escapeHtml(projectUsageAdviceLabel(entry))}</span></td>
        <td class="num">${escapeHtml(formatDataSize(entry.bytes || 0))}</td>
        <td>${escapeHtml(entry.last_modified ? formatTime(entry.last_modified) : '—')}</td>
        <td>${escapeHtml(entry.reason || '')}</td>
        <td>${projectUsagePreviewButtons(entry.project || '', entry)}</td>
      </tr>`).join('');
    return `<div class="account-subtitle"><span>可删除分析</span><span class="muted package-summary">${candidates.length < total ? `按体积列出前 ${escapeHtml(formatNumber(candidates.length))} / ${escapeHtml(formatNumber(total))} 项` : `共 ${escapeHtml(formatNumber(total))} 项`}</span></div>
      <div class="hk-quick">
        <div class="hk-quick-item"><div class="hk-quick-label">可安全清理</div><div class="hk-quick-value">${escapeHtml(formatDataSize(totals.safe_bytes))}</div><div class="cell-sub">${escapeHtml(formatNumber(totals.safe_entries))} 项缓存 · 删除后可重新生成</div></div>
        <div class="hk-quick-item"><div class="hk-quick-label">需确认</div><div class="hk-quick-value">${escapeHtml(formatDataSize(totals.review_bytes))}</div><div class="cell-sub">${escapeHtml(formatNumber(totals.review_entries))} 项运行结果或刚写入的内容 · 删除前请核对</div></div>
      </div>
      ${rows ? `<div class="table-wrap"><table class="tight"><thead><tr><th>目录</th><th>Agent</th><th>建议</th><th class="num">大小</th><th>最后修改</th><th>说明</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="empty-state"><span class="empty-title">没有可以删除的内容</span><span class="empty-hint">受保护和未确认用途的目录在下方项目卡片里说明原因。</span></div>'}`;
  };
  const renderProjectUsage = (payload) => {
    const container = document.getElementById('project-usage-content');
    const summary = document.getElementById('project-usage-summary');
    const analysis = document.getElementById('project-usage-analysis');
    renderHousekeepingAgents(housekeepingDirectories((latestState && latestState.housekeeping) || {}));
    renderHousekeepingQuick();
    if (!container) return;
    if (analysis) analysis.innerHTML = '';
    if (!payload || payload.available === false) {
      if (summary) summary.textContent = '不可用';
      container.innerHTML = '<div class="empty-state"><span class="empty-title">该运行模式不支持项目占用扫描</span><span class="empty-hint">请以 daemon 模式运行。</span></div>';
      return;
    }
    const state = payload.state || {};
    const allProjects = Array.isArray(payload.projects) ? payload.projects : [];
    const projects = projectUsageVisible(payload);
    const totals = projectUsageTotals(projects);
    const scanButton = document.getElementById('project-usage-scan-button');
    if (scanButton) scanButton.disabled = payload.writable === false;
    if (summary) {
      summary.textContent = `${projectUsageStateText(state)} · 合计 ${formatDataSize(totals.bytes)} · 可删除 ${formatDataSize(totals.safe_bytes + totals.review_bytes)}`;
    }
    const wsl = payload.wsl || {};
    const wslNote = document.getElementById('project-usage-wsl');
    const hasEntries = projects.some((project) => (project.entries || []).length > 0);
    const hasVirtualDisk = projects.some((project) => (project.entries || []).some((entry) => (entry.location || {}).kind === 'wsl_vhd'));
    if (wslNote) {
      if (wsl.is_wsl && hasVirtualDisk) {
        wslNote.hidden = false;
        wslNote.innerHTML = `${escapeHtml(wsl.notice || '')}<br>${(wsl.steps || []).map((step, index) => `${index + 1}. ${escapeHtml(step)}`).join('<br>')}`;
      } else if (wsl.is_wsl && hasEntries) {
        wslNote.hidden = false;
        wslNote.textContent = '项目位于 Windows 盘符，删除后对应盘直接释放，不需要压缩 WSL 虚拟磁盘。';
      } else {
        wslNote.hidden = true;
      }
    }
    // 中文注释：删除后的局部重扫不清空页面，其他项目的结果继续可看。
    if (state.state === 'running' && !(state.partial_scan && payload.scanned)) {
      container.innerHTML = `<div class="empty-state"><span class="empty-title">正在扫描项目目录…</span><span class="empty-hint">${escapeHtml(projectUsageStateText(state))}。扫描可以随时取消。</span></div>`;
      return;
    }
    if (allProjects.length && !projects.length) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">该 Agent 没有关联的项目</span><span class="empty-hint">切换到「全部 Agent」查看其他项目。</span></div>';
      return;
    }
    if (!projects.length) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">还没有发现项目</span><span class="empty-hint">打开过会话或使用用量索引后再扫描，也可以手动添加项目目录。</span></div>';
      return;
    }
    const cards = projects.map((project) => {
      const entries = Array.isArray(project.entries) ? project.entries : [];
      const rows = entries.filter((entry) => !entry.covered).map((entry) => {
        const location = entry.location || {};
        const actions = entry.deletable ? [projectUsagePreviewButtons(project.path, entry)] : [];
        if (entry.kind === 'uncertain') {
          actions.push(`<button class="btn mini" type="button" data-pu-mark="${escapeHtml(entry.path)}" data-pu-project="${escapeHtml(project.path)}">标记为中间结果</button>`);
        } else if (entry.marked && entry.kind === 'suspected') {
          actions.push(`<button class="btn mini" type="button" data-pu-unmark="${escapeHtml(entry.path)}" data-pu-project="${escapeHtml(project.path)}">取消标记</button>`);
        }
        return `<tr>
          <td><span class="truncate" title="${escapeHtml(entry.path)}">${escapeHtml((entry.nested && entry.relative_path) || entry.name || '')}</span>${location.note ? `<div class="cell-sub">${escapeHtml(location.note)}</div>` : ''}</td>
          <td><span class="pill ${entry.deletable ? 'warn' : 'other'}">${escapeHtml(projectUsageKindLabel(entry.kind))}</span>${entry.advice ? `<div class="cell-sub">${escapeHtml(projectUsageAdviceLabel(entry))}</div>` : ''}</td>
          <td class="num">${escapeHtml(formatDataSize(entry.bytes || 0))}</td>
          <td>${escapeHtml(entry.last_modified ? formatTime(entry.last_modified) : '—')}</td>
          <td><span class="truncate" title="${escapeHtml(entry.reason || '')}">${escapeHtml(entry.reason || '')}</span></td>
          <td>${actions.join(' ')}</td>
        </tr>`;
      }).join('');
      const status = [];
      if (project.read_only) status.push('<span class="pill danger">只读</span>');
      if (project.complete === false) status.push('<span class="pill warn">未扫完</span>');
      if (project.outdated) status.push('<span class="pill warn">上次扫描结果</span>');
      return `<article class="mini-card">
        <div class="mini-card-head">
          <div><div class="mini-card-title truncate" title="${escapeHtml(project.path)}">${escapeHtml(project.name || project.path)}</div><div class="mini-card-path">${escapeHtml(project.path)}</div></div>
          <div>${status.join(' ')}</div>
        </div>
        ${projectUsageAgentChips(project.agents)}
        <div class="mini-card-metrics">
          <div><div class="metric-label">占用</div><div class="metric-value">${escapeHtml(formatDataSize(project.bytes || 0))}</div></div>
          <div><div class="metric-label">文件</div><div class="metric-value">${escapeHtml(formatNumber(project.files || 0))}</div></div>
          <div><div class="metric-label">最后修改</div><div class="metric-value" style="font-size:calc(15px * var(--font-scale, 1))">${escapeHtml(project.last_modified ? formatTime(project.last_modified) : '—')}</div></div>
        </div>
        ${rows ? `<div class="table-wrap"><table class="tight"><thead><tr><th>目录</th><th>分类</th><th class="num">大小</th><th>最后修改</th><th>说明</th><th>操作</th></tr></thead><tbody>${rows}</tbody></table></div>` : '<div class="empty-state"><span class="empty-title">没有可直接处理的子目录</span></div>'}
        ${project.nested_truncated ? '<div class="usage-note">嵌套目录较多，只列出体积最大的一部分。</div>' : ''}
      </article>`;
    }).join('');
    const extra = Array.isArray(payload.extra) ? payload.extra : [];
    const extraRows = extra.map((item) => `<tr><td>${escapeHtml(item.label || '')}</td><td><span class="mono truncate">${escapeHtml(item.path || '')}</span></td><td class="num">${escapeHtml(formatDataSize(item.bytes || 0))}</td><td>${escapeHtml(item.outdated ? '上次扫描结果' : (item.complete === false ? '未扫完' : '只显示大小'))}</td></tr>`).join('');
    container.innerHTML = `<div class="card-grid">${cards}</div>
      ${extra.length ? `<details class="hk-details"><summary>其他位置 · 只显示大小</summary><div class="table-wrap"><table class="tight"><thead><tr><th>位置</th><th>路径</th><th class="num">大小</th><th>说明</th></tr></thead><tbody>${extraRows}</tbody></table></div></details>` : ''}`;
    if (analysis) {
      analysis.innerHTML = payload.scanned ? projectUsageAnalysis(payload, projects, totals) : '';
      bindProjectUsagePreview(analysis);
    }
    bindProjectUsagePreview(container);
    container.querySelectorAll('[data-pu-mark]').forEach((button) => {
      button.addEventListener('click', () => markProjectUsage(button.dataset.puProject || '', button.dataset.puMark || '', false));
    });
    container.querySelectorAll('[data-pu-unmark]').forEach((button) => {
      button.addEventListener('click', () => markProjectUsage(button.dataset.puProject || '', button.dataset.puUnmark || '', true));
    });
  };
  document.getElementById('project-usage-scan-button')?.addEventListener('click', () => startProjectUsageScan());
  document.getElementById('project-usage-cancel-button')?.addEventListener('click', async () => {
    try {
      const response = await fetch('/api/project-usage', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'cancel' })
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.message || payload.error || `HTTP ${response.status}`);
      projectUsageScanNote('已请求取消扫描。');
    } catch (error) {
      projectUsageScanNote(`取消失败：${error.message}`);
    }
  });
  document.getElementById('project-usage-add-button')?.addEventListener('click', async () => {
    const path = window.prompt('输入项目目录的绝对路径（扫描前会归并到 Git 根）：', '');
    if (!path) return;
    try {
      const response = await fetch('/api/project-usage', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'add', path })
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.message || payload.error || `HTTP ${response.status}`);
      projectUsageNote('已添加项目，点击「扫描项目占用」查看大小。');
      await refreshProjectUsage();
    } catch (error) {
      projectUsageNote(`添加失败：${error.message}`);
    }
  });
  // 包与版本残留：只统计 agent 自更新留下的多版本副本，标明哪些是旧版本。
  // 清理默认可执行（每次仍需勾选 + 确认）；`--no-package-cleanup` 启动时不提供。
  let packagesBusy = false;
  const renderPackages = (payload) => {
    const container = document.getElementById('packages-content');
    const summaryLabel = document.getElementById('packages-summary');
    if (!container) return;
    packagesState = payload || null;
    renderHousekeepingQuick();
    if (!payload || payload.available === false) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">该运行模式不支持统计版本残留</span><span class="empty-hint">请在 daemon 模式下查看。</span></div>';
      if (summaryLabel) summaryLabel.textContent = '不可用';
      return;
    }
    const report = payload.report || {};
    const entries = Array.isArray(report.entries) ? report.entries : [];
    const totals = report.totals || {};
    if (summaryLabel) {
      summaryLabel.textContent = totals.removable_bytes > 0
        ? `可释放 ${formatDataSize(totals.removable_bytes)} · ${formatNumber(totals.removable_count)} / ${formatNumber(totals.count)} 份`
        : `${formatNumber(totals.count)} 份副本 · 暂无可清理项`;
    }
    if (!entries.length) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">没有发现多版本残留</span><span class="empty-hint">agent 自更新后每个版本会留一份完整副本，这里会列出已不再使用的旧版本。</span></div>';
      return;
    }
    const removable = entries.filter((item) => item.removable);
    const rows = entries.map((item) => {
      const size = escapeHtml(formatDataSize(item.bytes || 0));
      const version = item.version ? escapeHtml(String(item.version)) : '<span class="muted">—</span>';
      const status = item.removable
        ? '<span class="pill warn">可清理</span>'
        : `<span class="pill other">${escapeHtml(String(item.reason || '保留'))}</span>`;
      const checkbox = item.removable && payload.cleanup_enabled
        ? `<input type="checkbox" data-package-item="${escapeHtml(String(item.path))}" checked>`
        : '';
      return `<tr>
        <td>${checkbox}</td>
        <td><div class="cell-main">${escapeHtml(String(item.label || ''))} · ${version}</div><div class="cell-sub">${escapeHtml(String(item.target_label || ''))}</div></td>
        <td><span class="truncate" title="${escapeHtml(String(item.path))}">${escapeHtml(String(item.path))}</span></td>
        <td class="num">${size}</td>
        <td>${status}</td>
      </tr>`;
    }).join('');
    const actions = payload.cleanup_enabled
      ? `<div class="package-actions"><button id="packages-clean-button" class="btn danger" type="button" ${removable.length ? '' : 'disabled'}>清理选中的旧版本</button><span class="muted">正在使用的版本不会被删除；删除后下次升级会重新下载。</span></div>`
      : '<div class="package-actions"><span class="muted">清理已关闭：daemon 启动时带了 --no-package-cleanup。</span></div>';
    container.innerHTML = `<div class="table-wrap"><table class="tight"><thead><tr><th></th><th>版本</th><th>路径</th><th class="num">占用</th><th>状态</th></tr></thead><tbody>${rows}</tbody></table></div>${actions}`;
    document.getElementById('packages-clean-button')?.addEventListener('click', cleanPackages);
  };
  const refreshPackages = async (refresh) => {
    if (packagesBusy) return;
    packagesBusy = true;
    try {
      const response = await fetch(`/api/packages${refresh ? '?refresh=1' : ''}`, { cache: 'no-store' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      renderPackages(await response.json());
    } catch (error) {
      const container = document.getElementById('packages-content');
      if (container) container.innerHTML = `<div class="empty-state"><span class="empty-title">版本残留统计失败</span><span class="empty-hint">${escapeHtml(error.message)}</span></div>`;
    } finally {
      packagesBusy = false;
    }
  };
  const cleanPackages = async () => {
    const container = document.getElementById('packages-content');
    const items = Array.from(document.querySelectorAll('[data-package-item]'))
      .filter((box) => box.checked)
      .map((box) => box.dataset.packageItem || '')
      .filter((item) => item);
    if (!items.length) {
      window.alert('请先勾选要清理的旧版本。');
      return;
    }
    const bytes = (packagesState && packagesState.report && Array.isArray(packagesState.report.entries))
      ? packagesState.report.entries.filter((item) => items.includes(String(item.path))).reduce((sum, item) => sum + Number(item.bytes || 0), 0)
      : 0;
    if (!window.confirm(`确认删除 ${items.length} 份旧版本副本，释放约 ${formatDataSize(bytes)}？\n删除不可撤销；正在使用的版本不受影响。`)) return;
    try {
      const response = await fetch('/api/packages', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'clean', items, confirm: true }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.message || payload.error || `HTTP ${response.status}`);
      if (payload.report) renderPackages({ available: true, cleanup_enabled: true, report: payload.report });
      if (container && Array.isArray(payload.skipped) && payload.skipped.length) {
        const note = document.createElement('div');
        note.className = 'usage-note';
        note.textContent = `${payload.skipped.length} 项已跳过：${payload.skipped.map((item) => item.reason).join('；')}`;
        container.prepend(note);
      }
    } catch (error) {
      if (container) {
        const note = document.createElement('div');
        note.className = 'usage-note';
        note.textContent = `清理失败：${error.message}`;
        container.prepend(note);
      }
    }
  };

  const changeHousekeepingAgent = () => {
    const select = document.getElementById('housekeeping-agent');
    housekeepingSelectedProduct = select ? String(select.value || '').trim() : '';
    const project = document.getElementById('housekeeping-project');
    if (project) project.value = '';
    housekeepingTablePage = 0;
    if (projectUsageState) renderProjectUsage(projectUsageState);
    refreshHousekeeping();
  };
  const refreshHousekeeping = async () => {
    const requestSequence = ++housekeepingRequestSequence;
    const criteria = housekeepingCriteria();
    const button = document.getElementById('housekeeping-scan-button');
    if (button) {
      button.disabled = true;
      button.classList.add('is-spinning');
    }
    try {
      const projectQuery = criteria.project ? `&project=${encodeURIComponent(criteria.project)}` : '';
      const productQuery = criteria.product ? `&product=${encodeURIComponent(criteria.product)}` : '';
      const response = await fetch(`/api/housekeeping?days=${criteria.days}&min_size_mb=${criteria.min_size_mb}&refresh=1${productQuery}${projectQuery}`, { cache: 'no-store' });
      if (requestSequence !== housekeepingRequestSequence) return;
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      if (requestSequence !== housekeepingRequestSequence) return;
      housekeepingState = payload;
      renderHousekeepingProjects(housekeepingState.projects);
      if (latestState) renderHousekeeping(latestState);
      renderHousekeepingActions();
      if (typeof renderHousekeepingBundles === 'function') renderHousekeepingBundles(housekeepingState);
      refreshPackages(true);
      refreshFresh();
    } catch (error) {
      if (requestSequence !== housekeepingRequestSequence) return;
      const container = document.getElementById('housekeeping-content');
      if (container) container.innerHTML = `<div class="empty-state"><span class="empty-title">磁盘扫描失败</span><span class="empty-hint">${escapeHtml(error.message)}</span></div>`;
    } finally {
      if (requestSequence === housekeepingRequestSequence && button) {
        button.disabled = false;
        button.classList.remove('is-spinning');
      }
    }
  };
  const housekeepingNote = (text) => {
    const container = document.getElementById('housekeeping-actions');
    if (!container) return null;
    const note = document.createElement('div');
    note.className = 'alert-banner info action-result';
    note.id = 'housekeeping-task-note';
    const previous = document.getElementById('housekeeping-task-note');
    if (previous) {
      previous.replaceWith(note);
    } else {
      container.prepend(note);
    }
    note.textContent = text;
    return note;
  };
  const housekeepingActionLabel = (action) => {
    if (action === 'archive') return '归档';
    if (action === 'clean') return '清理';
    if (action === 'export' || action === 'export_all') return '打包';
    if (action === 'import' || action === 'import_bundle') return '解压';
    return action || '任务';
  };
  const housekeepingPhaseLabel = (phase, action) => {
    const exporting = action === 'export' || action === 'export_all';
    const importing = action === 'import' || action === 'import_bundle';
    if (phase === 'hash') return '计算校验摘要';
    if (phase === 'compress') return exporting ? '打包压缩' : '压缩';
    if (phase === 'verify') return importing || exporting ? '校验迁移包' : '校验归档';
    if (phase === 'extract') return '解压写入';
    if (phase === 'delete') return '删除原文件';
    return '准备文件清单';
  };
  const housekeepingExportAllConfirm = () => '确认把所有项目中可处理的会话打包成迁移包？原文件会保留，不会被删除或修改；包内包含完整对话正文，请妥善保管。活动会话和 10 分钟内写入的文件会跳过；OpenCode 和项目源码目录不包含在内。打包在后台执行。';
  const housekeepingImportConfirm = (name) => `确认把迁移包 ${name} 解压到本机对应的 Agent 目录？已有文件和活动中的文件会跳过、不覆盖，会话里的工作目录不会被改写；本机没有对应目标或无法唯一匹配的 Agent 会跳过并报告。`;
  const renderHousekeepingBundles = (payload) => {
    const container = document.getElementById('housekeeping-bundles-list');
    const summary = document.getElementById('housekeeping-bundle-summary');
    if (!container) return;
    const bundles = Array.isArray(payload && payload.bundles) ? payload.bundles : [];
    if (summary) {
      summary.textContent = bundles.length
        ? `${formatNumber(bundles.length)} 份迁移包`
        : '还没有迁移包';
    }
    if (!bundles.length) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">还没有迁移包</span><span class="empty-hint">点击「一键打包所有项目」生成迁移包，原文件会保留。</span></div>';
      return;
    }
    const cards = bundles.map((item) => {
      const name = String(item.name || item.bundle || '').split(/[\\/]/).pop() || '';
      const count = item.count === null || item.count === undefined ? '—' : formatNumber(item.count);
      const sessions = item.sessions === null || item.sessions === undefined ? '—' : formatNumber(item.sessions);
      return `<article class="mini-card">
        <div class="mini-card-head">
          <div><div class="mini-card-title">${escapeHtml(name)}</div><div class="mini-card-path">${escapeHtml(item.created_at ? formatTime(item.created_at) : '时间未知')}</div></div>
          <button class="btn mini warn" type="button" data-housekeeping-import="${escapeHtml(name)}">解压到本机</button>
        </div>
        <div class="mini-card-metrics">
          <div><div class="metric-label">文件数</div><div class="metric-value">${escapeHtml(count)}</div></div>
          <div><div class="metric-label">会话数</div><div class="metric-value">${escapeHtml(sessions)}</div></div>
          <div><div class="metric-label">包大小</div><div class="metric-value">${escapeHtml(formatDataSize(item.bytes || 0))}</div></div>
        </div>
        ${typeof item.original_bytes === 'number' ? `<div class="usage-note">原始 ${escapeHtml(formatDataSize(item.original_bytes))} → 迁移包 ${escapeHtml(formatDataSize(item.bytes || 0))}</div>` : ''}
      </article>`;
    }).join('');
    container.innerHTML = `<div class="card-grid compact-grid">${cards}</div>`;
    container.querySelectorAll('[data-housekeeping-import]').forEach((button) => {
      button.addEventListener('click', () => {
        const name = button.dataset.housekeepingImport || '';
        if (!name) return;
        if (!window.confirm(housekeepingImportConfirm(name))) return;
        mutateHousekeeping('import_bundle', { bundle: name });
      });
    });
  };
  // 中文注释：归档结果带 saved_bytes 时报告实际减少的占用；清理和旧响应沿用「释放」文案。
  const housekeepingDoneText = (label, result) => {
    const failed = Array.isArray(result.failed) ? result.failed : [];
    const failedNote = failed.length
      ? `；${failed.length} 个文件失败，已保留：${failed.slice(0, 3).map((item) => item.path).join('、')}${failed.length > 3 ? '…' : ''}`
      : '';
    if (result.action === 'export') {
      const skipped = [];
      if (Number(result.skipped_active || 0)) skipped.push(`活动 ${formatNumber(result.skipped_active)} 个`);
      if (Number(result.skipped_recent || 0)) skipped.push(`过新 ${formatNumber(result.skipped_recent)} 个`);
      if (Number(result.skipped_changed || 0)) skipped.push(`打包期间变化 ${formatNumber(result.skipped_changed)} 个`);
      const skippedNote = skipped.length ? `，跳过 ${skipped.join('、')}` : '';
      if (!result.bundle) return `打包完成：没有可打包的会话文件，未生成迁移包${skippedNote}。`;
      return `打包完成：${result.sessions || 0} 个会话 / ${result.count || 0} 个文件（原始 ${formatDataSize(result.bytes || 0)}），生成迁移包 ${String(result.bundle).split('/').pop()}（${formatDataSize(result.archive_bytes || 0)}），原文件已保留${skippedNote}。`;
    }
    if (result.action === 'import') {
      return `解压完成：成功 ${result.imported || 0} 个文件（${formatDataSize(result.imported_bytes || 0)}），已存在 ${result.skipped_existing || 0} 个，活动中 ${result.skipped_active || 0} 个，未映射 ${result.skipped_unmapped || 0} 个，失败 ${failed.length} 个。`;
    }
    if (result.action === 'archive' && result.archive && typeof result.saved_bytes === 'number') {
      const ratio = result.deleted_bytes ? Math.round(((result.archive_bytes || 0) / result.deleted_bytes) * 100) : 0;
      return `归档完成：实际删除 ${result.deleted || 0} 个文件（计划 ${result.count || 0} 个），原始 ${formatDataSize(result.deleted_bytes || 0)}，压缩后 ${formatDataSize(result.archive_bytes || 0)}，实际减少磁盘占用 ${formatDataSize(result.saved_bytes)}（压缩率 ${ratio}%），归档 ${String(result.archive).split('/').pop()}${failedNote}。`;
    }
    return `${label}完成：实际删除 ${result.deleted || 0} 个文件（计划 ${result.count || 0} 个），实际释放 ${formatDataSize(result.deleted_bytes || 0)}${result.archive ? `，归档 ${String(result.archive).split('/').pop()}` : ''}${failedNote}。`;
  };
  const pollHousekeepingTask = async (taskId, action, report) => {
    const label = housekeepingActionLabel(action);
    const show = report || housekeepingNote;
    const deadline = Date.now() + 30 * 60 * 1000;
    while (Date.now() < deadline) {
      await new Promise((resolve) => window.setTimeout(resolve, 800));
      let payload = null;
      try {
        const response = await fetch(`/api/housekeeping?task=${taskId}`, { cache: 'no-store' });
        if (!response.ok) throw new Error(`HTTP ${response.status}`);
        payload = await response.json();
      } catch (error) {
        show(`${label}进度查询失败：${error.message}`, 'danger');
        return;
      }
      const task = payload.task;
      if (!task) {
        await refreshHousekeeping();
        show(`${label}任务已结束（任务记录已被清理）。`, 'info');
        return;
      }
      const progress = task.progress || {};
      if (task.state === 'running') {
        const phase = housekeepingPhaseLabel(progress.phase, action);
        const percent = progress.total ? Math.round((progress.done / progress.total) * 100) : 0;
        show(`${label}进行中：${phase} ${progress.done}/${progress.total}（${percent}%），已处理 ${formatDataSize(progress.bytes_done || 0)} / ${formatDataSize(progress.total_bytes || 0)}。`, 'info');
        continue;
      }
      if (task.state === 'failed') {
        await refreshHousekeeping();
        show(`${label}失败：${task.error || '未知原因'}`, 'danger');
        return;
      }
      const result = task.result || {};
      const detail = housekeepingDoneText(label, result);
      await refreshHousekeeping();
      show(detail, 'info');
      return;
    }
    await refreshHousekeeping();
    show(`${label}仍在后台执行，可稍后刷新查看结果。`, 'info');
  };
  const mutateHousekeeping = async (action, body) => {
    const criteria = housekeepingCriteria();
    const container = document.getElementById('housekeeping-actions');
    const background = action === 'archive' || action === 'clean' || action === 'export_all' || action === 'import_bundle';
    try {
      const response = await fetch('/api/housekeeping', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, days: criteria.days, min_size_mb: criteria.min_size_mb, product: criteria.product || undefined, project: criteria.project || undefined, confirm: true, async: background, ...body })
      });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.message || `HTTP ${response.status}`);
      if (background && payload.task) {
        const label = housekeepingActionLabel(payload.task.action || action);
        housekeepingNote(`${label}已提交到后台执行…`);
        await pollHousekeepingTask(payload.task.id, payload.task.action || action);
        return;
      }
      housekeepingState = { ...payload };
      renderHousekeepingProjects(housekeepingState.projects);
      if (latestState) renderHousekeeping(latestState);
      renderHousekeepingActions();
      if (typeof renderHousekeepingBundles === 'function') renderHousekeepingBundles(housekeepingState);
      if (action === 'restore') {
        const skipped = (payload.result.skipped || []).length;
        const failed = (payload.result.failed || []).length;
        const conflictNote = skipped || failed
          ? `已跳过 ${skipped} 个已存在或活动中的文件，失败 ${failed} 个。`
          : '';
        housekeepingNote(`已恢复 ${payload.result.restored} 个会话文件到 ${payload.result.destination}。${conflictNote}`);
      } else {
        housekeepingNote(housekeepingDoneText(action === 'archive' ? '归档' : '清理', payload.result || {}));
      }
    } catch (error) {
      if (container) container.innerHTML = `<div class="empty-state"><span class="empty-title">操作失败</span><span class="empty-hint">${escapeHtml(error.message)}</span></div>`;
    }
  };
  const housekeepingAgentConfirmNote = (product) => (
    product ? `\n仅处理 Agent ${housekeepingProductLabel(product)}，其他 Agent 的会话不受影响。` : ''
  );
  // 中文注释：归档/清理的确认文案按是否选中项目分整句，便于整句翻译（词序不同）。
  const housekeepingConfirm = (action, criteria) => {
    const agentNote = housekeepingAgentConfirmNote(criteria.product);
    if (action === 'archive') {
      return (criteria.project
        ? `确认把项目 ${criteria.project} 下、${criteria.days} 天前、非活动的会话压缩归档（tar.gz）并删除原文件？归档在后台执行，可在本页恢复。用量统计和提问索引会保留，提问原文仍在本机。`
        : `确认把 ${criteria.days} 天前、非活动的会话压缩归档（tar.gz）并删除原文件？归档在后台执行，可在本页恢复。用量统计和提问索引会保留，提问原文仍在本机。`) + agentNote;
    }
    return (criteria.project
      ? `确认直接删除项目 ${criteria.project} 下、${criteria.days} 天前、非活动的会话文件？删除在后台执行且不可撤销，建议先归档。用量统计和提问索引会保留，提问原文仍在本机。`
      : `确认直接删除 ${criteria.days} 天前、非活动的会话文件？删除在后台执行且不可撤销，建议先归档。用量统计和提问索引会保留，提问原文仍在本机。`) + agentNote;
  };
  const requestHousekeepingArchive = () => {
    const criteria = housekeepingCriteria();
    if (!window.confirm(housekeepingConfirm('archive', criteria))) return;
    mutateHousekeeping('archive');
  };
  // 中文注释：项目卡片的一键操作覆盖该项目全部非活动会话，不看保留天数与体积下限。
  const housekeepingProjectAllConfirm = (action, project) => (
    (action === 'archive'
      ? `确认把项目 ${project} 下的全部非活动会话压缩归档（tar.gz）并删除原文件？不看保留天数与体积下限；活动会话与 10 分钟内写入的文件仍会跳过。归档在后台执行，可在本页恢复。用量统计和提问索引会保留，提问原文仍在本机。`
      : `确认直接删除项目 ${project} 下的全部非活动会话文件？不看保留天数与体积下限；活动会话与 10 分钟内写入的文件仍会跳过。删除在后台执行且不可撤销，建议先归档。用量统计和提问索引会保留，提问原文仍在本机。`)
    + housekeepingAgentConfirmNote(housekeepingSelectedProduct)
  );
  // 中文注释：磁盘与会话管理表格里的行级归档/清理，进度提示写回本区域。
  const manageSession = async (action, path) => {
    housekeepingNote(action === 'archive' ? '正在归档会话…' : '正在清理会话…');
    try {
      const response = await fetch('/api/housekeeping', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action, session: path, confirm: true, async: true })
      });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.message || `HTTP ${response.status}`);
      if (payload.task) {
        await pollHousekeepingTask(payload.task.id, action);
        return;
      }
      await refreshHousekeeping();
    } catch (error) {
      housekeepingNote(action === 'archive' ? `归档该会话失败：${error.message}` : `清理该会话失败：${error.message}`);
    }
  };
  // 单会话归档的进度显示在各页共用的顶部关注区，并从这里跳到磁盘页。
  const archiveNotice = (text, level) => {
    // 中文注释：单独一个容器，避免被每 5 秒的 renderAlerts 覆盖。
    const container = document.getElementById('session-notice');
    if (!container) return;
    let note = document.getElementById('session-archive-note');
    if (!note) {
      note = document.createElement('div');
      note.id = 'session-archive-note';
      container.append(note);
    }
    note.className = `alert-row ${level === 'danger' ? 'danger' : 'warn'}`;
    note.innerHTML = `<span class="alert-accent" aria-hidden="true"></span><div class="alert-body"><div class="alert-title">${escapeHtml(text)}</div><div class="alert-detail">来自活动会话表的「归档此会话」，归档文件可在磁盘与会话管理里恢复。</div></div><a class="alert-link" href="/disk">查看磁盘与会话管理</a>`;
  };
  const archiveSession = async (path) => {
    archiveNotice('正在归档会话…', 'warn');
    try {
      const response = await fetch('/api/housekeeping', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'archive', session: path, confirm: true, async: true })
      });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.message || `HTTP ${response.status}`);
      if (payload.task) {
        await pollHousekeepingTask(payload.task.id, 'archive', archiveNotice);
      }
      refreshFresh();
    } catch (error) {
      archiveNotice(`归档该会话失败：${error.message}`, 'danger');
    }
  };
  // 中文注释：旧额度保留真实观测时间，用灰色标签解释刷新失败原因。
  const quotaStaleBadge = (quotas, now = Date.now() / 1000) => {
    const stale = quotas.filter((quota) => quota.metadata?.stale === '1');
    if (!stale.length) return '';
    const reasons = {
      credentials_expired: '凭据已过期或续期失败，显示上次成功读取的额度',
      rate_limited: '额度接口限流，退避期间显示上次成功读取的额度',
      app_server_unavailable: 'Codex App Server 不可用，显示本地日志中的旧额度，实际用量可能更高',
      unavailable: '额度接口暂不可用，显示上次成功读取的额度'
    };
    const oldest = stale.reduce((a, b) => Number(a.observed_at) <= Number(b.observed_at) ? a : b);
    const minutes = Math.max(0, Math.floor((now - Number(oldest.observed_at)) / 60));
    const reason = reasons[oldest.metadata.stale_reason] || reasons.unavailable;
    return `<span class="quota-badge" title="${escapeHtml(reason)}">${minutes} 分钟前</span>`;
  };
  // 中文注释：账号卡片上的刷新按钮只放图标，避免把账号名（可能含中文）写进按钮。
  const accountRefreshButton = () => `<button class="account-refresh" type="button" data-account-refresh aria-label="Refresh" title="Refresh"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 11a8 8 0 0 0-14.7-4L4 9"/><path d="M4 4v5h5"/><path d="M4 13a8 8 0 0 0 14.7 4L20 15"/><path d="M20 20v-5h-5"/></svg></button>`;
  // 中文注释：账号卡片可以拖动换位。瀑布流里自由坐标没有意义，只记录先后顺序，
  // 和主题、侧栏一样存在浏览器本地。
  const ACCOUNT_ORDER_STORAGE_KEY = 'a-token-monitor-account-order';
  let unsavedAccountOrder = null;
  let accountDragActive = false;
  let pendingAccountState = null;
  const readAccountOrder = () => {
    if (unsavedAccountOrder) return unsavedAccountOrder;
    if (typeof window === 'undefined') return [];
    try {
      const saved = JSON.parse(window.localStorage.getItem(ACCOUNT_ORDER_STORAGE_KEY));
      return Array.isArray(saved) ? saved : [];
    } catch (error) {
      return [];
    }
  };
  const writeAccountOrder = (names) => {
    if (typeof window === 'undefined') return;
    try {
      window.localStorage.setItem(ACCOUNT_ORDER_STORAGE_KEY, JSON.stringify(names));
      unsavedAccountOrder = null;
    } catch (error) {
      // 隐私模式下写不了 localStorage：本页仍按新顺序显示，只是刷新页面后不记忆。
      unsavedAccountOrder = names;
    }
  };
  // 已保存的账号按保存顺序排在前面，新账号按原顺序追加；已经消失的名字忽略。
  const orderAccountNames = (names, saved) => {
    const known = [...new Set(Array.isArray(saved) ? saved : [])].filter((name) => names.includes(name));
    return known.concat(names.filter((name) => !known.includes(name)));
  };
  // 中文注释：账号卡片只要有一条额度窗口就算「有额度」，包括凭据过期时保留的
  // 上次成功读取的旧窗口。归属规则和 renderAccounts 里 accountQuotas 的过滤一致：
  // quota.account 缺省时归到 codex。
  const accountHasQuotaWindows = (name, quotas) => {
    const list = Array.isArray(quotas) ? quotas : [];
    return list.some((quota) => quota
      && (quota.account || 'codex') === name
      && Array.isArray(quota.windows)
      && quota.windows.length > 0);
  };
  // 中文注释：有额度窗口的账号卡片排在前面，只统计用量的排后面；组内仍然服从
  // 拖动保存的顺序，没保存过的新账号按原顺序追加。跨组拖动不会生效，松手后
  // 卡片会立刻回到本组位置。
  const orderAccountNamesByQuota = (names, saved, quotas) => {
    const ordered = orderAccountNames(names, saved);
    const withWindows = [];
    const withoutWindows = [];
    ordered.forEach((name) => {
      (accountHasQuotaWindows(name, quotas) ? withWindows : withoutWindows).push(name);
    });
    return withWindows.concat(withoutWindows);
  };
  // 中文注释：最近一次画过的账号状态。拖动松手或键盘换位后用它重画，
  // 跨组拖动的卡片马上回到本组，不用等下一次定时刷新。
  let lastAccountState = null;
  const refreshAccountCardOrder = () => {
    const state = pendingAccountState || lastAccountState;
    pendingAccountState = null;
    if (state) renderAccounts(state);
  };
  const accountDragHandle = () => `<button class="account-drag-handle" type="button" data-account-drag aria-label="拖动调整卡片位置" title="拖动调整卡片位置"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><circle cx="9" cy="6" r="1.6"/><circle cx="15" cy="6" r="1.6"/><circle cx="9" cy="12" r="1.6"/><circle cx="15" cy="12" r="1.6"/><circle cx="9" cy="18" r="1.6"/><circle cx="15" cy="18" r="1.6"/></svg></button>`;
  const accountCards = (container) => [...container.querySelectorAll('.account-block')];
  const saveAccountCardOrder = (container) => writeAccountOrder(accountCards(container).map((card) => card.dataset.accountName));
  // 把 card 挪到 reference 之前（null 表示末尾）。只移动其他卡片，card 本身原地不动：
  // 节点一旦移出 DOM，把手上的指针捕获和键盘焦点都会丢。
  const moveAccountCard = (card, reference) => {
    const parent = card.parentElement;
    const cards = [...parent.children];
    const from = cards.indexOf(card);
    const to = reference ? cards.indexOf(reference) : cards.length;
    if (to === from || to === from + 1) return false;
    if (to > from) {
      cards.slice(from + 1, to).forEach((other) => parent.insertBefore(other, card));
    } else {
      const next = card.nextElementSibling;
      cards.slice(to, from).forEach((other) => parent.insertBefore(other, next));
    }
    return true;
  };
  const startAccountDrag = (event, container, handle) => {
    if (accountDragActive || event.button !== 0) return;
    const card = handle.closest('.account-block');
    if (!card) return;
    event.preventDefault();
    accountDragActive = true;
    handle.setPointerCapture(event.pointerId);
    card.classList.add('is-dragging');
    const startY = event.clientY;
    let x = event.clientX;
    let y = event.clientY;
    let scrolling = false;
    let lastTarget = null;
    let frame = 0;
    const place = () => {
      const target = document.elementFromPoint(x, y)?.closest('.account-block');
      if (!target || target === card || !container.contains(target)) {
        lastTarget = null;
        return;
      }
      // 换位后列会重新平衡，指针可能还压在同一张卡片上；离开它之前不再换，避免来回跳。
      if (target === lastTarget) return;
      const box = target.getBoundingClientRect();
      const before = y < box.top + box.height / 2;
      if (moveAccountCard(card, before ? target : target.nextElementSibling)) lastTarget = target;
    };
    // 触屏上把手禁用了原生滚动，单列时卡片又很高，贴近上下边缘要代为滚动页面。
    const autoScroll = () => {
      const step = y < 72 ? -12 : (y > window.innerHeight - 72 ? 12 : 0);
      if (scrolling && step) {
        window.scrollBy({ top: step, behavior: 'instant' });
        place();
      }
      frame = window.requestAnimationFrame(autoScroll);
    };
    const onMove = (moveEvent) => {
      x = moveEvent.clientX;
      y = moveEvent.clientY;
      // 把手本身可能就在视口边缘，指针真正挪动过才开始自动滚动。
      scrolling = scrolling || Math.abs(y - startY) > 8;
      place();
    };
    const finish = () => {
      if (!accountDragActive) return;
      accountDragActive = false;
      window.cancelAnimationFrame(frame);
      handle.removeEventListener('pointermove', onMove);
      ['pointerup', 'pointercancel', 'lostpointercapture'].forEach((type) => handle.removeEventListener(type, finish));
      card.classList.remove('is-dragging');
      saveAccountCardOrder(container);
      refreshAccountCardOrder();
    };
    handle.addEventListener('pointermove', onMove);
    ['pointerup', 'pointercancel', 'lostpointercapture'].forEach((type) => handle.addEventListener(type, finish));
    frame = window.requestAnimationFrame(autoScroll);
  };
  const moveAccountCardByKey = (event, container, handle) => {
    const offset = { ArrowUp: -1, ArrowLeft: -1, ArrowDown: 1, ArrowRight: 1 }[event.key];
    if (!offset) return;
    event.preventDefault();
    const card = handle.closest('.account-block');
    const neighbor = offset < 0 ? card?.previousElementSibling : card?.nextElementSibling;
    if (!neighbor) return;
    moveAccountCard(card, offset < 0 ? neighbor : neighbor.nextElementSibling);
    saveAccountCardOrder(container);
    // 中文注释：换位后立刻按分组重排，跨组的卡片会马上回到本组位置。
    const name = card?.dataset?.accountName;
    refreshAccountCardOrder();
    // 中文注释：重排会换掉把手节点，滚动要用新节点，否则键盘用户会失去位置感。
    const moved = accountCards(container).find((item) => item.dataset.accountName === name);
    moved?.querySelector?.('[data-account-drag]')?.scrollIntoView?.({ block: 'nearest' });
  };
  const renderAccounts = (state) => {
    // 中文注释：记下最近一次画过的状态，拖动松手后用它重画（跨组拖动立刻归位）。
    lastAccountState = state;
    // 中文注释：拖动中重绘会把正在拖的卡片换掉，先记下最新状态，松手后补画。
    if (accountDragActive) {
      pendingAccountState = state;
      return;
    }
    const container = document.getElementById('account-list');
    const quotas = Array.isArray(state.quotas) ? state.quotas : [];
    const sessions = Array.isArray(state.sessions) ? state.sessions : [];
    const configuredAccounts = Array.isArray(state.accounts) ? state.accounts : [];
    // 中文注释：账号区展示所有已知账号，而不是只展示带额度窗口的订阅。额度接口
    // 暂时不可用，或 provider 本身没有额度概念时，账号卡片仍然可见，只显示用量与
    // 活动会话；否则某个账号会随额度读取结果时隐时现。
    const names = [...new Set([
      ...configuredAccounts.map((account) => account.name),
      ...quotas.map((quota) => quota.account || 'codex'),
      ...sessions.map((session) => session.account || 'codex')
    ])];
    document.getElementById('quota-source').textContent = names.length ? `${names.length} 个账号` : '暂无账号';
    const accountCount = document.getElementById('account-section-count');
    if (accountCount) accountCount.textContent = names.length ? `${names.length} 个账号` : '暂无账号';
    // 中文注释：CSS 按卡片数限制瀑布流列数。
    container.dataset.count = String(names.length);
    if (names.length === 0) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">暂无账号</span><span class="empty-hint">还没有配置任何 agent 数据目录，可在设置页添加扫描目录。</span></div>';
      return;
    }
    // 中文注释：定时重绘会换掉把手节点，记下焦点所在账号，画完交还给键盘用户。
    const focusedName = document.activeElement?.closest?.('[data-account-drag]')?.closest('.account-block')?.dataset.accountName;
    container.innerHTML = orderAccountNamesByQuota(names, readAccountOrder(), quotas).map((name) => {
      const account = configuredAccounts.find((item) => item.name === name) || {};
      const accountQuotas = quotas.filter((quota) => (quota.account || 'codex') === name);
      const accountSessions = sessions.filter((session) => (session.account || 'codex') === name);
      const accountCounts = account.counts || {};
      const profiles = (account.profiles || []).map(accountProfileLabel).filter((profile) => profile).join(' · ');
      // 中文注释：展示值与额度对比页 _prepare_accounts 同序：展示名优先，原始 account_id 只放 title。
      // 否则 Claude/Grok/Command Code 会在这里显示哈希，额度对比页却显示邮箱。
      const accountDisplay = account.display_name || account.name || name || account.account_id || '';
      const accountIdTitle = account.account_id && account.account_id !== accountDisplay
        ? ` title="${escapeHtml(account.account_id)}"`
        : '';
      const product = accountProductLabel(account);
      const plans = distinctSorted(accountQuotas.map((quota) => planLabel(quota.plan_type)).concat([planLabel(account.plan_type)]));
      const subscription = plans.length ? `${product} · ${plans.join(' / ')}` : product;
      const activeCount = accountCounts.active ?? accountSessions.length;
      const accountSource = accountQuotas.map((quota) => quota.source).filter((source) => source).join(' · ');
      const speedNoteText = speedNote(account.speed);
      const autoReset = account.banked_resets_auto;
      const hasAutoReset = Boolean(autoReset && autoReset.count != null);
      const autoUnavailable = Boolean(autoReset && autoReset.count == null);
      const autoCount = hasAutoReset ? Number(autoReset.count) : 0;
      const autoExpiry = hasAutoReset && autoReset.nearest_expires_at
        ? formatResetExpiry(autoReset.nearest_expires_at, true)
        : '';
      const autoSource = product;
      const autoBatches = hasAutoReset && Array.isArray(autoReset.batches) ? autoReset.batches : [];
      const bankedReset = account.banked_resets;
      const bankedResetExpiry = bankedReset && bankedReset.nearest_expires_at
        ? formatResetExpiry(bankedReset.nearest_expires_at, true)
        : '';
      const bankedResetText = hasAutoReset
        ? `重置卡 ${autoCount} 张（${autoSource} 自动读取）${autoExpiry ? ` · 最近 ${autoExpiry} 过期` : ''}`
        : (bankedReset && bankedReset.count
          ? `重置卡 ${bankedReset.count} 张${bankedResetExpiry ? ` · 最近 ${bankedResetExpiry} 过期` : ''}`
          : '');
      const bankedResetBadgeClass = !hasAutoReset && bankedReset && (bankedReset.level === 'warn' || bankedReset.level === 'expired')
        ? ` quota-badge ${bankedReset.level === 'expired' ? 'danger' : 'warn'}`
        : '';
      const bankedResetMeta = bankedResetText
        ? ` · <span class="${bankedResetBadgeClass.trim() || 'muted'}">${escapeHtml(bankedResetText)}</span>`
        : '';
      const resetKey = account.banked_reset_key || {};
      const resetProduct = resetKey.product || '';
      const resetAccountKey = resetKey.account_key || '';
      const resetItems = Array.isArray(account.banked_reset_items) ? account.banked_reset_items : [];
      const resetCount = bankedReset && bankedReset.count != null ? bankedReset.count : resetItems.length;
      // 中文注释：日期放在标题行而不是 .account-meta 里——后者有 line-clamp 2，会被前面的
      // Account ID、Profile、来源截掉，自动捕获的过期时间就看不到了。
      const resetCountLabel = hasAutoReset
        ? (autoExpiry
          ? `自动 ${autoCount} 张 · 最近 ${autoExpiry} 过期 · 手动 ${resetCount} 张`
          : `自动 ${autoCount} 张 · 手动 ${resetCount} 张`)
        : (autoUnavailable
          ? `自动：接口不提供 · 手动 ${resetCount} 张`
          : `${resetCount} 张`);
      const autoPeriodTitle = autoBatches
        .filter((batch) => formatResetPeriod(batch))
        .map((batch) => `${formatResetPeriod(batch)} · ${batch.count} 张`)
        .join('\n');
      const resetCountTitle = autoUnavailable
        ? 'Claude Code 的 OAuth 接口不返回重置卡（服务端标记不可读取），请在管理重置卡里手动录入'
        : (autoPeriodTitle ? `自动读取的有效期：\n${autoPeriodTitle}` : '');
      const resetsWritable = state.banked_resets_writable !== false && Boolean(resetProduct && resetAccountKey);
      const resetManageTitle = resetsWritable
        ? '管理重置卡'
        : (resetProduct && resetAccountKey
          ? 'Dashboard 开放到了非本机地址，重置卡只读；请在本机修改。'
          : '还没有可设置的账号');
      const resetSection = `<div class="account-subtitle"><span>重置卡</span><span class="account-subtitle-actions"><span class="muted"${resetCountTitle ? ` title="${escapeHtml(resetCountTitle)}"` : ''}>${escapeHtml(resetCountLabel)}</span><button class="btn mini" type="button" data-banked-reset-open data-product="${escapeHtml(resetProduct)}" data-account-key="${escapeHtml(resetAccountKey)}"${resetsWritable ? '' : ' disabled'} title="${escapeHtml(resetManageTitle)}">管理重置卡</button></span></div>`;
      return `<article class="account-block" data-account-name="${escapeHtml(name)}">
        <div class="account-heading">
          <div class="account-identity"><div class="account-avatar" aria-hidden="true" title="${escapeHtml(subscription)}">${escapeHtml(subscriptionInitials(subscription))}</div><div><div class="account-label">订阅</div><h3 class="account-title">${escapeHtml(subscription)}</h3><div class="account-meta">Account ID：<span class="mono"${accountIdTitle}>${escapeHtml(accountDisplay)}</span>${profiles ? ` · Profile：${escapeHtml(profiles)}` : ''}${accountSource ? ` · 来源：${escapeHtml(accountSource)}` : ''}${bankedResetMeta}</div></div></div>
          <div class="account-side">
            <div class="account-actions">${accountDragHandle()}${speedBadge(account.speed)}${accountRefreshButton()}</div>
            <span class="account-speed-note" title="${escapeHtml(speedNoteText)}">${escapeHtml(speedNoteText)}</span>
            <span class="account-activity">${escapeHtml(activeCount)} 个活动</span>
          </div>
        </div>
        ${bankedReset && (bankedReset.level === 'warn' || bankedReset.level === 'expired')
          ? `<div class="alert-banner ${bankedReset.level === 'expired' ? 'danger' : 'warn'}">${bankedReset.level === 'expired' ? '重置卡已过期' : '重置卡即将过期'}：最近一张 ${escapeHtml(formatResetExpiry(bankedReset.nearest_expires_at))} 过期，共 ${escapeHtml(bankedReset.count)} 张，可在本账号卡片管理。</div>`
          : ''}
        ${resetSection}
        <div class="account-subtitle"><span>额度窗口 ${quotaStaleBadge(accountQuotas)}</span><span class="muted">${accountQuotas.length} 个窗口</span></div>
        <div class="quota-rows-block">${renderQuotaRows(accountQuotas)}</div>
        <div class="account-subtitle"><span>活动会话</span><span class="muted">${activeCount} 个活动</span></div>
        ${renderSessionTable(accountSessions, name)}
      </article>`;
    }).join('');
    container.querySelectorAll('[data-archive-session]').forEach((button) => {
      button.addEventListener('click', () => {
        const path = button.dataset.archiveSession || '';
        if (!path) return;
        if (!window.confirm(`确认把这个会话压缩归档（tar.gz）并删除原文件？可在「磁盘与会话管理」里恢复。\n${path}`)) return;
        archiveSession(path);
      });
    });
    container.querySelectorAll('[data-session-toggle]').forEach((button) => {
      button.addEventListener('click', () => {
        const key = button.dataset.sessionToggle || '';
        const wrap = button.previousElementSibling;
        const willExpand = !expandedSessionTables.has(key);
        if (willExpand) {
          expandedSessionTables.add(key);
        } else {
          expandedSessionTables.delete(key);
        }
        if (wrap) wrap.style.display = willExpand ? '' : 'none';
        button.setAttribute('aria-expanded', String(willExpand));
        const rows = wrap ? wrap.querySelectorAll('tbody tr').length : 0;
        button.textContent = willExpand ? '收起会话列表' : `展开 ${rows} 个活动会话`;
      });
    });
    container.querySelectorAll('[data-account-refresh]').forEach((button) => {
      button.addEventListener('click', () => {
        loadState('/api/state?refresh=1', button, { timeoutMs: STATE_REFRESH_TIMEOUT_MS });
      });
    });
    container.querySelectorAll('[data-banked-reset-open]').forEach((button) => {
      button.addEventListener('click', () => openBankedResetDialog(button));
    });
    container.querySelectorAll('[data-account-drag]').forEach((handle) => {
      handle.addEventListener('pointerdown', (event) => startAccountDrag(event, container, handle));
      handle.addEventListener('keydown', (event) => moveAccountCardByKey(event, container, handle));
    });
    if (focusedName !== undefined) {
      accountCards(container).find((card) => card.dataset.accountName === focusedName)
        ?.querySelector('[data-account-drag]')?.focus({ preventScroll: true });
    }
  };
  // 中文注释：重置卡编辑表单放在 account-list 外的单例浮层里，避免 5 秒刷新冲掉正在输入的内容。
  const bankedResetDialog = () => document.getElementById('banked-reset-dialog');
  const bankedResetItemsForAccount = (payload, product, accountKey) => {
    const accounts = payload && Array.isArray(payload.accounts) ? payload.accounts : [];
    const match = accounts.find((item) => item && item.product === product && item.account_key === accountKey);
    if (match && Array.isArray(match.items)) return match.items;
    const stateAccounts = latestState && Array.isArray(latestState.accounts) ? latestState.accounts : [];
    const stateMatch = stateAccounts.find((item) => {
      const key = item && item.banked_reset_key;
      return key && key.product === product && key.account_key === accountKey;
    });
    return stateMatch && Array.isArray(stateMatch.banked_reset_items) ? stateMatch.banked_reset_items : [];
  };
  const bankedResetAutoForAccount = (product, accountKey) => {
    const stateAccounts = latestState && Array.isArray(latestState.accounts) ? latestState.accounts : [];
    const match = stateAccounts.find((item) => {
      const key = item && item.banked_reset_key;
      return key && key.product === product && key.account_key === accountKey;
    });
    return match && match.banked_resets_auto ? match.banked_resets_auto : null;
  };
  const renderBankedResetDialog = ({ product, accountKey, displayName, items, writable, autoReset }) => {
    const dialog = bankedResetDialog();
    const body = document.getElementById('banked-reset-dialog-body');
    const title = document.getElementById('banked-reset-dialog-title');
    if (!dialog || !body) return;
    dialog.dataset.product = product || '';
    dialog.dataset.accountKey = accountKey || '';
    dialog.dataset.displayName = displayName || '';
    if (title) {
      title.textContent = displayName ? `管理重置卡 · ${displayName}` : '管理重置卡';
    }
    const rows = (Array.isArray(items) ? items : []).map((item) => `<tr data-reset-id="${escapeHtml(item.id || '')}">
        <td>${escapeHtml(formatResetExpiry(item.expires_at))}</td>
        <td>${escapeHtml(item.note || '')}</td>
        <td><button class="btn mini danger banked-reset-remove" type="button"${writable ? '' : ' disabled'}>删除</button></td>
      </tr>`).join('');
    const table = rows
      ? `<div class="table-wrap"><table class="tight"><thead><tr><th>过期时间</th><th>备注</th><th></th></tr></thead><tbody>${rows}</tbody></table></div>`
      : '<div class="empty-state"><span class="empty-title">还没有重置卡</span></div>';
    // 中文注释：自动捕获的重置卡来自 CLI 额度 metadata，最近过期时间也一并带出来；
    // 手动记录只用于到期提醒，两边不混在一起，免得把自动数据误删。
    const autoExpiryDate = autoReset && autoReset.nearest_expires_at
      ? formatResetExpiry(autoReset.nearest_expires_at)
      : '';
    const autoHint = autoReset && autoReset.count != null
      ? `CLI 已提供 ${autoReset.count} 张${autoExpiryDate ? `，最近一张 ${autoExpiryDate} 过期` : ''}，手动记录只用于到期提醒`
      : (autoReset && autoReset.count == null
        ? 'Claude Code 的 OAuth 接口不返回重置卡（服务端标记不可读取），请在管理重置卡里手动录入'
        : '该 CLI 不提供重置卡数据，只能手动录入');
    const autoBatchRows = (autoReset && Array.isArray(autoReset.batches) ? autoReset.batches : [])
      .map((batch) => `<tr><td>${escapeHtml(formatResetPeriod(batch))}</td><td>${escapeHtml(batch.count)}</td></tr>`)
      .join('');
    const autoTable = autoBatchRows
      ? `<p class="quota-note">自动读取的重置卡</p><div class="table-wrap"><table class="tight"><thead><tr><th>有效期（时间段）</th><th>张数</th></tr></thead><tbody>${autoBatchRows}</tbody></table></div>`
      : '';
    const locked = writable ? '' : '<p class="quota-note">Dashboard 开放到了非本机地址，重置卡只读；请在本机修改。</p>';
    const form = writable
      ? `<div class="banked-reset-form">
          <label class="field"><span class="field-label">过期时间</span><input class="banked-reset-date" type="datetime-local" step="60"></label>
          <label class="field wide"><span class="field-label">备注</span><input class="banked-reset-note" type="text" maxlength="80" placeholder="备注（最多 80 字，可留空）"></label>
          <button class="btn mini primary banked-reset-add" type="button">新增重置卡</button>
        </div>`
      : '';
    body.innerHTML = `<p class="quota-note">${escapeHtml(autoHint)}</p>${autoTable}${locked}${table}${form}<div id="banked-reset-result"></div>`;
  };
  const openBankedResetDialog = (button) => {
    const dialog = bankedResetDialog();
    if (!dialog) return;
    const product = button.dataset.product || '';
    const accountKey = button.dataset.accountKey || '';
    const stateAccounts = latestState && Array.isArray(latestState.accounts) ? latestState.accounts : [];
    const account = stateAccounts.find((item) => {
      const key = item && item.banked_reset_key;
      return key && key.product === product && key.account_key === accountKey;
    }) || {};
    const writable = latestState && latestState.banked_resets_writable !== false;
    renderBankedResetDialog({
      product,
      accountKey,
      displayName: account.name || account.display_name || accountKey,
      items: Array.isArray(account.banked_reset_items) ? account.banked_reset_items : [],
      writable,
      autoReset: account.banked_resets_auto || null
    });
    if (typeof dialog.showModal === 'function') dialog.showModal();
    else dialog.setAttribute('open', '');
  };
  const postBankedReset = async (body) => {
    const response = await fetch('/api/banked-resets', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body)
    });
    const payload = await response.json();
    if (!response.ok) throw new Error(payload.message || `HTTP ${response.status}`);
    return payload;
  };
  const applyBankedResetPayload = (payload, notice) => {
    const dialog = bankedResetDialog();
    const product = dialog ? dialog.dataset.product : '';
    const accountKey = dialog ? dialog.dataset.accountKey : '';
    const writable = payload && payload.writable !== false;
    const displayName = (dialog && dialog.dataset.displayName) || accountKey;
    renderBankedResetDialog({
      product,
      accountKey,
      displayName,
      items: bankedResetItemsForAccount(payload, product, accountKey),
      writable,
      autoReset: bankedResetAutoForAccount(product, accountKey)
    });
    const box = document.getElementById('banked-reset-result');
    if (box) box.innerHTML = `<div class="usage-note">${escapeHtml(notice)}</div>`;
    refresh();
  };
  const addBankedReset = async () => {
    const dialog = bankedResetDialog();
    const result = document.getElementById('banked-reset-result');
    if (!dialog) return;
    const expiresAt = dialog.querySelector('.banked-reset-date')?.value || '';
    const note = dialog.querySelector('.banked-reset-note')?.value || '';
    if (!expiresAt) {
      if (result) result.innerHTML = '<div class="empty-state"><span class="empty-title">请先选择过期时间</span></div>';
      return;
    }
    try {
      const payload = await postBankedReset({
        action: 'add',
        product: dialog.dataset.product,
        account_key: dialog.dataset.accountKey,
        expires_at: expiresAt,
        note
      });
      applyBankedResetPayload(payload, '已保存');
    } catch (error) {
      if (result) result.innerHTML = `<div class="empty-state"><span class="empty-title">新增重置卡失败</span><span class="empty-hint">${escapeHtml(error.message)}</span></div>`;
    }
  };
  const removeBankedReset = async (button) => {
    const dialog = bankedResetDialog();
    const row = button.closest('[data-reset-id]');
    const result = document.getElementById('banked-reset-result');
    if (!dialog || !row) return;
    try {
      const payload = await postBankedReset({
        action: 'remove',
        product: dialog.dataset.product,
        account_key: dialog.dataset.accountKey,
        id: row.dataset.resetId
      });
      applyBankedResetPayload(payload, '已删除');
    } catch (error) {
      if (result) result.innerHTML = `<div class="empty-state"><span class="empty-title">删除重置卡失败</span><span class="empty-hint">${escapeHtml(error.message)}</span></div>`;
    }
  };
  const bindBankedResetDialog = () => {
    const dialog = bankedResetDialog();
    if (!dialog || dialog.dataset.bound === '1') return;
    dialog.dataset.bound = '1';
    dialog.addEventListener('click', (event) => {
      const node = event.target && event.target.nodeType === 1 ? event.target : event.target && event.target.parentElement;
      if (!node || typeof node.closest !== 'function') return;
      if (event.target === dialog) dialog.close();
      const addButton = node.closest('.banked-reset-add');
      if (addButton) addBankedReset();
      const removeButton = node.closest('.banked-reset-remove');
      if (removeButton) removeBankedReset(removeButton);
    });
    dialog.querySelector('[data-banked-reset-close]')?.addEventListener('click', () => dialog.close());
  };
  // 运行健康徽标：读取 state.health，可点击展开未正常组件的明细。
  const healthStatusMeta = {
    ok: { label: '正常', className: 'ok' },
    starting: { label: '启动中', className: 'starting' },
    degraded: { label: '部分降级', className: 'degraded' },
    failed: { label: '异常', className: 'failed' }
  };
  const healthComponentStatusLabel = { ok: '正常', starting: '启动中', degraded: '数据过期', failed: '失败' };
  const unhealthyComponents = (health) => {
    const components = health && Array.isArray(health.components) ? health.components : [];
    return components.filter((component) => component && component.status !== 'ok');
  };
  const renderHealthPanel = () => {
    const panel = document.getElementById('health-detail');
    if (!panel) return;
    const unhealthy = unhealthyComponents(latestHealthState);
    if (!unhealthy.length) {
      panel.innerHTML = '';
      panel.style.display = 'none';
      return;
    }
    const items = unhealthy.map((component) => {
      const statusLabel = healthComponentStatusLabel[component.status] || component.status || '未知';
      const successAt = component.last_success_at ? `${formatRelativeTime(component.last_success_at)}（${formatTime(component.last_success_at)}）` : '从未成功';
      const errorNote = component.last_error ? `<div class="cell-sub">${escapeHtml(component.last_error)}</div>` : '';
      return `<li><strong>${escapeHtml(component.label || component.key)}</strong> · ${escapeHtml(statusLabel)} · 上次成功 ${escapeHtml(successAt)}${errorNote}</li>`;
    }).join('');
    panel.innerHTML = `<div>以下组件未处于正常状态：</div><ul>${items}</ul>`;
  };
  const renderHealth = (state) => {
    const badge = document.getElementById('health-indicator');
    const panel = document.getElementById('health-detail');
    if (!badge) return;
    latestHealthState = state && state.health && typeof state.health === 'object' ? state.health : null;
    if (!latestHealthState || !latestHealthState.overall) {
      badge.style.display = 'none';
      badge.setAttribute('aria-expanded', 'false');
      if (panel) {
        panel.innerHTML = '';
        panel.style.display = 'none';
      }
      return;
    }
    const meta = healthStatusMeta[latestHealthState.overall] || healthStatusMeta.failed;
    badge.className = `health-badge ${meta.className}`;
    badge.innerHTML = `<span class="health-dot"></span><span>${escapeHtml(meta.label)}</span>`;
    badge.style.display = '';
    badge.title = `运行健康：${meta.label}（点击查看组件明细）`;
    if (panel && panel.style.display !== 'none') {
      renderHealthPanel();
      if (panel.innerHTML) {
        panel.style.display = 'block';
      }
    }
  };
  // 中文注释：版本更新提醒。顶栏按钮常驻：没检查过显示「检查更新」，检查过没有新版本
  // 显示「已是最新」，发现新版本时变青色高亮（每个版本只高亮一次，「忽略此版本」
  // 只取消高亮、不隐藏信息）。点开面板会显示缓存结果，缓存过期时顺手再查一次。
  const UPDATE_DISMISS_KEY = 'a-token-monitor-update-dismissed-version';
  let latestUpdateState = null;
  let updateChecking = false;
  const updateElement = (id) => document.getElementById(id);
  const closeUpdatePanel = () => {
    const badge = updateElement('update-indicator');
    const panel = updateElement('update-detail');
    if (badge) badge.setAttribute('aria-expanded', 'false');
    if (panel) panel.style.display = 'none';
  };
  const setUpdateBadge = (label, version, highlighted) => {
    const badge = updateElement('update-indicator');
    if (!badge) return;
    const labelElement = updateElement('update-indicator-label');
    if (labelElement) labelElement.textContent = label;
    const versionElement = updateElement('update-indicator-version');
    if (versionElement) versionElement.textContent = version;
    badge.classList.toggle('is-new', Boolean(highlighted));
    badge.classList.toggle('is-busy', updateChecking);
  };
  const renderUpdatePanel = (update) => {
    const panel = updateElement('update-detail');
    if (!panel) return;
    const data = update && typeof update === 'object' ? update : {};
    const latest = String(data.latest_version || '');
    const current = String(data.current_version || '');
    const available = Boolean(data.update_available) && Boolean(latest);
    const known = Boolean(data.checked_at);
    const headline = updateElement('update-headline');
    if (headline) headline.textContent = available ? '发现新版本' : (known ? '已是最新' : '尚未检查更新');
    const latestElement = updateElement('update-latest');
    if (latestElement) latestElement.textContent = (available || known) ? `v${available ? latest : current}` : '';
    const currentElement = updateElement('update-current');
    if (currentElement) currentElement.textContent = `v${current}`;
    const upgrade = data.upgrade || {};
    const kindElement = updateElement('update-kind');
    if (kindElement) kindElement.textContent = upgrade.label ? ` · ${upgrade.label}` : '';
    const commandRow = updateElement('update-command-row');
    if (commandRow) commandRow.style.display = available ? '' : 'none';
    const commandElement = updateElement('update-command');
    if (commandElement) commandElement.textContent = String(upgrade.command || '');
    const link = updateElement('update-link');
    if (link) link.href = data.release_url || link.href;
    const repository = updateElement('update-repository');
    if (repository) repository.href = data.homepage || repository.href;
    const dismiss = updateElement('update-dismiss');
    if (dismiss) dismiss.style.display = available ? '' : 'none';
    const statusLabel = updateElement('update-status-label');
    const statusValue = updateElement('update-status-value');
    if (statusLabel && statusValue) {
      if (data.last_error) {
        statusLabel.textContent = '检查失败';
        statusValue.textContent = String(data.last_error);
      } else if (known) {
        statusLabel.textContent = '上次检查';
        statusValue.textContent = formatTime(data.checked_at);
      } else {
        statusLabel.textContent = '从未检查';
        statusValue.textContent = '';
      }
    }
  };
  const renderUpdate = (state) => {
    const badge = updateElement('update-indicator');
    if (!badge) return;
    const update = (state && state.update && typeof state.update === 'object') ? state.update : {};
    latestUpdateState = update;
    const latest = String(update.latest_version || '');
    const available = Boolean(update.update_available) && Boolean(latest);
    if (available) {
      const dismissed = window.localStorage.getItem(UPDATE_DISMISS_KEY) === latest;
      setUpdateBadge('新版本', `v${latest}`, !dismissed && !updateChecking);
    } else if (update.checked_at) {
      setUpdateBadge('已是最新', '', false);
    } else {
      setUpdateBadge('检查更新', '', false);
    }
    const panel = updateElement('update-detail');
    if (panel && panel.style.display !== 'none') renderUpdatePanel(update);
  };
  const copyUpdateCommand = async () => {
    const target = updateElement('update-command');
    const button = updateElement('update-copy');
    const command = target ? String(target.textContent || '') : '';
    if (!command) return;
    let copied = false;
    try {
      if (navigator.clipboard && window.isSecureContext !== false) {
        await navigator.clipboard.writeText(command);
        copied = true;
      }
    } catch (error) {
      copied = false;
    }
    if (!copied && target) {
      // 中文注释：http 页面可能拿不到剪贴板权限，退回到选中文本让用户自己复制。
      const selection = window.getSelection();
      if (selection) {
        const range = document.createRange();
        range.selectNodeContents(target);
        selection.removeAllRanges();
        selection.addRange(range);
      }
    }
    if (button) {
      button.textContent = copied ? '已复制' : '复制失败，请手动复制';
      window.setTimeout(() => { button.textContent = '复制命令'; }, 2000);
    }
  };
  const checkForUpdate = async () => {
    const button = updateElement('update-check');
    if (updateChecking) return;
    updateChecking = true;
    if (button) {
      button.disabled = true;
      button.textContent = '正在检查…';
    }
    setUpdateBadge('正在检查…', '', false);
    renderUpdatePanel(latestUpdateState || {});
    try {
      await fetch('/api/update', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ action: 'check' }),
      });
    } catch (error) {
      // 中文注释：检查失败不改状态，下面的刷新会读回服务端记录的错误。
    }
    window.setTimeout(() => {
      updateChecking = false;
      if (button) {
        button.disabled = false;
        button.textContent = '立即检查';
      }
      refreshFresh();
    }, 1500);
  };
  const dismissUpdate = () => {
    const latest = latestUpdateState ? String(latestUpdateState.latest_version || '') : '';
    if (latest) window.localStorage.setItem(UPDATE_DISMISS_KEY, latest);
    // 中文注释：只取消高亮，面板里仍然能看到版本和升级命令。
    setUpdateBadge('新版本', `v${latest}`, false);
    renderUpdatePanel(latestUpdateState || {});
  };
  const toggleUpdatePanel = () => {
    const badge = updateElement('update-indicator');
    const panel = updateElement('update-detail');
    if (!badge || !panel) return;
    if (panel.style.display !== 'none') {
      closeUpdatePanel();
      return;
    }
    // 中文注释：两块明细面板不同时展开，避免顶栏下面叠两层。
    const healthPanel = updateElement('health-detail');
    const healthBadge = updateElement('health-indicator');
    if (healthPanel) healthPanel.style.display = 'none';
    if (healthBadge) healthBadge.setAttribute('aria-expanded', 'false');
    renderUpdatePanel(latestUpdateState || {});
    panel.style.display = 'block';
    badge.setAttribute('aria-expanded', 'true');
    // 中文注释：人工点开就是「我要知道现在有没有新版本」：缓存过期就顺手查一次。
    if (!latestUpdateState || latestUpdateState.stale) checkForUpdate();
  };

  let refreshInFlight = false;
  let stateLoadFailures = 0;
  // 中文注释：状态渲染与请求分离，全局刷新和账号卡片的强制刷新复用同一套更新逻辑。
  const applyState = (state) => {
    latestState = state;
    // 中文注释：服务端给出的生效时区（手动设置优先），页面上的时间显示、
    // 「今天」的判定都按它来。
    const timezone = state && state.timezone ? state.timezone : null;
    activeTimeZone = timezone && timezone.intl_zone ? timezone.intl_zone : null;
    const counts = state.counts || {};
    const accounts = Array.isArray(state.accounts) ? state.accounts : [];
    document.getElementById('active-count').textContent = counts.active ?? 0;
    document.getElementById('process-count').textContent = counts.process_backed ?? 0;
    document.getElementById('quota-window-count').textContent = Array.isArray(state.quotas) ? state.quotas.reduce((total, quota) => total + (Array.isArray(quota.windows) ? quota.windows.length : 0), 0) : 0;
    document.getElementById('accounts-online').textContent = accounts.length;
    if (!latestUsageState) document.getElementById('spend-count').textContent = '按需加载';
    const speed = state.speed || {};
    const speedTotals = speed.totals || {};
    const speedValue = document.getElementById('speed-count');
    if (speedValue) {
      speedValue.innerHTML = Number(speedTotals.tps || 0) > 0
        ? `${Math.round(Number(speedTotals.tps || 0))}<span class="kpi-unit">tps</span>`
        : '—';
    }
    const speedTtft = document.getElementById('speed-ttft');
    if (speedTtft) speedTtft.textContent = formatTtft(speedTotals.ttft_ms);
    const trafficTotals = (state.traffic && state.traffic.totals) || {};
    const uploadBurst = document.getElementById('upload-burst-count');
    const uploadAlerts = document.getElementById('upload-alert-count');
    if (uploadBurst) uploadBurst.textContent = formatDataSize(trafficTotals.burst_bytes || 0);
    if (uploadAlerts) {
      const alertHistory = state.alert_history || {};
      uploadAlerts.textContent = alertHistory.available ? (alertHistory.unread ?? 0) : (trafficTotals.alert_count ?? 0);
    }
    document.getElementById('service-sync').textContent = `已同步 ${formatTime(state.updated_at)}`;
    document.getElementById('service-state').textContent = '监控服务在线';
    renderHealth(state);
    document.querySelectorAll('.status-dot').forEach((dot) => dot.classList.remove('error'));
    renderAccounts(state);
    renderTraffic(state);
    renderHousekeeping(state);
    renderUpdate(state);
    renderSectionSummaries(state);
    renderAlerts();
    // 中文注释：只在告警页刷新历史列表；切到其他页面后不再请求。
    // 全局未读数来自 state.alert_history.unread，不受影响。
    if (alertHistoryState && currentPageId() === 'alert-history') refreshAlertHistory();
    document.getElementById('error').style.display = 'none';
  };
  const loadState = async (url, button, options = {}) => {
    // 中文注释：慢请求期间不叠加轮询，避免旧响应覆盖新状态。
    if (refreshInFlight) return;
    refreshInFlight = true;
    const timeoutMs = Number(options.timeoutMs) > 0 ? Number(options.timeoutMs) : STATE_POLL_TIMEOUT_MS;
    const isPoll = Boolean(options.poll);
    const controller = new AbortController();
    const timeout = window.setTimeout(() => {
      controller.abort(new DOMException('TimeoutError', 'TimeoutError'));
    }, timeoutMs);
    if (button) {
      button.disabled = true;
      button.classList.add('is-spinning');
      button.setAttribute('aria-busy', 'true');
    }
    try {
      const response = await fetch(url, { cache: 'no-store', signal: controller.signal });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      applyState(await response.json());
      stateLoadFailures = 0;
    } catch (error) {
      stateLoadFailures += 1;
      const timedOut = Boolean(
        error && (error.name === 'TimeoutError' || error.name === 'AbortError')
      );
      const seconds = Math.round(timeoutMs / 1000);
      const message = timedOut
        ? `请求超时（${seconds} 秒），将自动重试`
        : `读取监控状态失败：${error && error.message ? error.message : error}`;
      // 中文注释：轮询偶发一次失败时保留上次画面；连续失败或手动刷新才弹出错误。
      if (!isPoll || stateLoadFailures >= 2) {
        const box = document.getElementById('error');
        box.textContent = message;
        box.style.display = 'block';
        document.getElementById('service-state').textContent = '监控服务连接异常';
        document.getElementById('service-sync').textContent = '同步失败';
        document.querySelectorAll('.status-dot').forEach((dot) => dot.classList.add('error'));
      }
    } finally {
      window.clearTimeout(timeout);
      refreshInFlight = false;
      if (button) {
        button.disabled = false;
        button.classList.remove('is-spinning');
        button.removeAttribute('aria-busy');
      }
    }
  };
  const refresh = () => loadState('/api/state', document.getElementById('refresh-button'), { poll: true });
  // 中文注释：手动刷新，以及等异步任务结束后的刷新，要跳过服务端状态缓存：
  // 任务进行中的轮询可能刚缓存了旧状态。fresh=1 不清额度网络缓存。
  const refreshFresh = () => loadState('/api/state?fresh=1', document.getElementById('refresh-button'), { timeoutMs: STATE_REFRESH_TIMEOUT_MS });
  document.getElementById('refresh-button')?.addEventListener('click', refreshFresh);
  updateElement('update-indicator')?.addEventListener('click', toggleUpdatePanel);
  updateElement('update-copy')?.addEventListener('click', copyUpdateCommand);
  updateElement('update-check')?.addEventListener('click', checkForUpdate);
  updateElement('update-dismiss')?.addEventListener('click', dismissUpdate);
  document.getElementById('health-indicator')?.addEventListener('click', () => {
    const badge = document.getElementById('health-indicator');
    const panel = document.getElementById('health-detail');
    if (!badge || !panel) return;
    const expanded = panel.style.display !== 'none';
    if (expanded) {
      panel.style.display = 'none';
      badge.setAttribute('aria-expanded', 'false');
      return;
    }
    renderHealthPanel();
    const visible = Boolean(panel.innerHTML);
    panel.style.display = visible ? 'block' : 'none';
    badge.setAttribute('aria-expanded', String(visible));
    if (visible) closeUpdatePanel();
  });
  document.getElementById('usage-load-button')?.addEventListener('click', refreshUsage);
  document.getElementById('insights-load-button')?.addEventListener('click', refreshInsights);
  document.getElementById('alert-history-load-button')?.addEventListener('click', () => {
    alertHistoryPage = 0;
    refreshAlertHistory();
  });
  ['alert-range-filter', 'alert-level-filter', 'alert-kind-filter', 'alert-ack-filter'].forEach((id) => {
    document.getElementById(id)?.addEventListener('change', () => {
      alertHistoryPage = 0;
      refreshAlertHistory();
    });
  });
  document.getElementById('alert-keyword-filter')?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      alertHistoryPage = 0;
      refreshAlertHistory();
    }
  });
  document.getElementById('alert-ack-all-button')?.addEventListener('click', () => mutateAlerts('ack', { all: true }));
  document.getElementById('alert-clear-button')?.addEventListener('click', clearAlertHistory);
  let promptSearchPage = 0;
  const promptSearchLimit = 50;
  const promptSearchValue = (id) => {
    const element = document.getElementById(id);
    return element ? String(element.value || '') : '';
  };
  const promptSearchQuery = () => {
    const params = new URLSearchParams();
    const keyword = promptSearchValue('prompt-search-keyword').trim();
    if (keyword) params.set('q', keyword);
    const product = promptSearchValue('prompt-search-product');
    if (product) params.set('product', product);
    params.set('days', promptSearchValue('prompt-search-range') || '90');
    const project = promptSearchValue('prompt-search-project').trim();
    if (project) params.set('project', project);
    params.set('limit', String(promptSearchLimit));
    params.set('offset', String(promptSearchPage * promptSearchLimit));
    return params.toString();
  };
  const promptExcerptHtml = (excerpt, highlights) => {
    const text = String(excerpt || '');
    const ranges = (Array.isArray(highlights) ? highlights : [])
      .map((item) => (Array.isArray(item) ? [Number(item[0]), Number(item[1])] : null))
      .filter((item) => item && item[1] > item[0] && item[0] >= 0 && item[0] < text.length)
      .sort((left, right) => left[0] - right[0]);
    let html = '';
    let cursor = 0;
    ranges.forEach((range) => {
      const start = Math.max(range[0], cursor);
      const end = Math.min(range[1], text.length);
      if (end <= start) return;
      html += escapeHtml(text.slice(cursor, start));
      html += `<mark>${escapeHtml(text.slice(start, end))}</mark>`;
      cursor = end;
    });
    html += escapeHtml(text.slice(cursor));
    return html;
  };
  const renderPromptSearch = (payload) => {
    const container = document.getElementById('prompt-search-content');
    const countLabel = document.getElementById('prompt-search-count');
    if (!container) return;
    if (!payload || payload.available === false) {
      const disabled = payload && payload.reason === 'content_disabled';
      const title = disabled ? '内容开关未打开' : '提问索引还不可用';
      const hint = disabled
        ? '提问原文只在本机、并且打开内容开关后才会显示，展示前已脱敏。<a href="/settings#content-settings">可到设置页打开</a>'
        : '请确认本机状态目录可用。';
      container.innerHTML = `<div class="empty-state"><span class="empty-title">${title}</span><span class="empty-hint">${hint}</span></div>`;
      if (countLabel) countLabel.textContent = title;
      return;
    }
    const results = Array.isArray(payload.results) ? payload.results : [];
    const total = Number(payload.total || 0);
    if (countLabel) countLabel.textContent = formatNumber(total) + ' 条提问';
    const indexing = payload.indexing || {};
    const progress = indexing.complete === false ? '索引进行中' : '';
    const totalPages = Math.max(1, Math.ceil(total / promptSearchLimit));
    if (results.length === 0 && promptSearchPage > 0 && total > 0) {
      promptSearchPage = totalPages - 1;
      refreshPromptSearch();
      return;
    }
    if (results.length === 0) {
      container.innerHTML = '<div class="empty-state"><span class="empty-title">没有符合条件的提问</span><span class="empty-hint">换一个关键词，或等索引写完后再检索。</span></div>';
      return;
    }
    const rows = results.map((item) => {
      const when = formatTime(item.ts);
      const project = item.cwd || '';
      const session = item.session_id || '';
      const label = item.product_label || item.product || '';
      const missing = item.source_missing ? '<span class="pill other">原会话已清理或归档</span>' : '';
      return `<article class="prompt-hit"><div class="cell-main">${promptExcerptHtml(item.excerpt, item.highlights)}</div><div class="cell-sub"><span class="chip">${escapeHtml(label)}</span><span class="mono">${escapeHtml(when)}</span><span>${escapeHtml(project)}</span><span class="mono muted">${escapeHtml(session)}</span>${missing}</div></article>`;
    }).join('');
    const pager = totalPages > 1
      ? `<div class="table-actions"><button class="btn" type="button" data-prompt-page="prev" ${promptSearchPage <= 0 ? 'disabled' : ''}>上一页</button><button class="btn" type="button" data-prompt-page="next" ${promptSearchPage + 1 >= totalPages ? 'disabled' : ''}>下一页</button></div>`
      : '';
    const banner = progress ? `<div class="empty-hint">${progress}</div>` : '';
    container.innerHTML = banner + rows + pager;
    container.querySelectorAll('[data-prompt-page]').forEach((button) => {
      button.addEventListener('click', () => {
        if (button.dataset.promptPage === 'prev') promptSearchPage = Math.max(0, promptSearchPage - 1);
        else promptSearchPage += 1;
        refreshPromptSearch();
      });
    });
  };
  const refreshPromptSearch = async () => {
    const container = document.getElementById('prompt-search-content');
    const button = document.getElementById('prompt-search-load-button');
    if (button) {
      button.disabled = true;
      button.classList.add('is-spinning');
    }
    try {
      const response = await fetch(`/api/prompts/search?${promptSearchQuery()}`, { cache: 'no-store' });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      renderPromptSearch(await response.json());
    } catch (error) {
      if (container) container.innerHTML = `<div class="empty-state">提问检索失败：${escapeHtml(error.message)}</div>`;
    } finally {
      if (button) {
        button.disabled = false;
        button.classList.remove('is-spinning');
      }
    }
  };
  document.getElementById('prompt-search-load-button')?.addEventListener('click', () => {
    promptSearchPage = 0;
    refreshPromptSearch();
  });
  document.getElementById('prompt-search-refresh-button')?.addEventListener('click', () => {
    promptSearchPage = 0;
    refreshPromptSearch();
  });
  ['prompt-search-range', 'prompt-search-product'].forEach((id) => {
    document.getElementById(id)?.addEventListener('change', () => {
      promptSearchPage = 0;
      refreshPromptSearch();
    });
  });
  ['prompt-search-keyword', 'prompt-search-project'].forEach((id) => {
    document.getElementById(id)?.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') {
        promptSearchPage = 0;
        refreshPromptSearch();
      }
    });
  });
  document.getElementById('usage-search-load-button')?.addEventListener('click', () => {
    usageSearchPage = 0;
    refreshUsageSearch();
  });
  document.getElementById('usage-search-refresh-button')?.addEventListener('click', () => {
    usageSearchPage = 0;
    refreshUsageSearch();
  });
  document.querySelectorAll('[data-usage-search-group]').forEach((tab) => {
    tab.addEventListener('click', () => {
      usageSearchGroup = tab.dataset.usageSearchGroup || 'session';
      document.querySelectorAll('[data-usage-search-group]').forEach((item) => item.classList.toggle('selected', item === tab));
      usageSearchPage = 0;
      refreshUsageSearch();
    });
  });
  ['usage-search-range', 'usage-search-model', 'usage-search-account', 'usage-search-sort', 'usage-search-from', 'usage-search-to'].forEach((id) => {
    document.getElementById(id)?.addEventListener('change', () => {
      usageSearchPage = 0;
      refreshUsageSearch();
    });
  });
  document.getElementById('usage-search-keyword')?.addEventListener('keydown', (event) => {
    if (event.key === 'Enter') {
      usageSearchPage = 0;
      refreshUsageSearch();
    }
  });
  document.getElementById('housekeeping-scan-button')?.addEventListener('click', refreshHousekeeping);
  document.getElementById('housekeeping-preview-button')?.addEventListener('click', refreshHousekeeping);
  document.getElementById('housekeeping-archive-button')?.addEventListener('click', requestHousekeepingArchive);
  document.getElementById('housekeeping-export-all-button')?.addEventListener('click', () => {
    if (!window.confirm(housekeepingExportAllConfirm())) return;
    mutateHousekeeping('export_all', {});
  });
  document.getElementById('housekeeping-clean-button')?.addEventListener('click', () => {
    const criteria = housekeepingCriteria();
    if (!window.confirm(housekeepingConfirm('clean', criteria))) return;
    mutateHousekeeping('clean');
  });
  document.getElementById('housekeeping-agent')?.addEventListener('change', changeHousekeepingAgent);
  ['housekeeping-days', 'housekeeping-min-size', 'housekeeping-project'].forEach((id) => {
    document.getElementById(id)?.addEventListener('change', () => {
      housekeepingTablePage = 0;
      refreshHousekeeping();
    });
  });
  const quotaDash = (value) => value === null || value === undefined || value === '' ? '—' : value;
  const quotaPercent = (value) => value === null || value === undefined ? '—' : `${Number(value).toFixed(1)}%`;
  const quotaRatio = (value) => value === null || value === undefined ? '—' : `${Number(value).toFixed(2)}x`;
  const quotaProjectionLabels = {
    exhausted: '已用尽',
    before_reset: '重置前会用尽',
    after_reset: '能撑到重置',
    unknown: '暂不预测'
  };
  const quotaSourceLabels = {
    live: '实时采样',
    backfill_codex: '会话回填',
    backfill_grok_sparse: '稀疏回填'
  };
  // 中文注释：曲线图用账号专用的系列色，不再借用 --violet 等主题强调色：
  // themes.css 会把 --violet 改成主题色（sky/midnight 等于蓝，forest 等于绿），
  // 6 个以内的账号也会撞色。
  const QUOTA_PALETTE = [
    'var(--series-1)', 'var(--series-2)', 'var(--series-3)', 'var(--series-4)',
    'var(--series-5)', 'var(--series-6)', 'var(--series-7)', 'var(--series-8)',
    'var(--series-9)', 'var(--series-10)', 'var(--series-11)', 'var(--series-12)'
  ];
  const quotaHasValue = (value) => value !== null && value !== undefined;
  const quotaClamp = (value) => Math.min(100, Math.max(0, Number(value) || 0));
  const quotaAccountId = (item) => `${item.product}|${item.account_key}`;
  const quotaAccountName = (item) => `${item.product_label || item.product} · ${item.display_name || item.account_key}`;
  const quotaShortTime = (seconds, period) => {
    if (!quotaHasValue(seconds)) return '—';
    // 中文注释：额度重置时间按生效时区显示；Intl 的 formatToParts 才能拿到
    // 指定时区里的月、日和时分。
    const moment = new Date(Number(seconds) * 1000);
    const options = timeZoneOptions();
    const dayParts = new Intl.DateTimeFormat('en-US', { ...options, month: '2-digit', day: '2-digit' }).formatToParts(moment);
    const month = (dayParts.find((part) => part.type === 'month') || {}).value || '00';
    const day = (dayParts.find((part) => part.type === 'day') || {}).value || '00';
    const short = `${month}/${day}`;
    if (period !== '5h') return short;
    const timeParts = new Intl.DateTimeFormat('en-US', { ...options, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).formatToParts(moment);
    const hours = (timeParts.find((part) => part.type === 'hour') || {}).value || '00';
    const minutes = (timeParts.find((part) => part.type === 'minute') || {}).value || '00';
    return `${short} ${hours}:${minutes}`;
  };
  // 中文注释：同一个账号在三张图和性价比柱状图里用同一种颜色。颜色按账号 id
  // 排序后的序号分配，而不是按数据出现顺序：这样切 5h/周 标签、刷新数据后
  // 同一账号不会换色。调色板用完以后用黄金角在色环上取色，账号再多也不重色。
  const quotaSeriesColor = (index) => {
    if (index < QUOTA_PALETTE.length) return QUOTA_PALETTE[index];
    const hue = (index * 137.508) % 360;
    return `hsl(${hue.toFixed(1)} 72% 58%)`;
  };
  const quotaColorMap = (rows, cycles) => {
    const ids = new Set();
    [...rows, ...cycles].forEach((item) => ids.add(quotaAccountId(item)));
    const colors = new Map();
    [...ids].sort().forEach((id, index) => colors.set(id, quotaSeriesColor(index)));
    return colors;
  };
  const quotaPaceLevel = (row) => {
    if (row.projection_status === 'before_reset' || row.projection_status === 'exhausted') return 'danger';
    const ratio = Number(row.pace_ratio);
    if (!Number.isFinite(ratio) || row.pace_ratio === null) return 'ok';
    if (ratio > 1.5) return 'danger';
    return ratio > 1 ? 'warn' : 'ok';
  };
  const quotaNoteBadges = (row) => {
    const notes = Array.isArray(row.notes) ? row.notes.filter(Boolean) : [];
    return notes.map((item) => `<span class="quota-badge">${escapeHtml(item)}</span>`).join('');
  };
  const quotaPaceChart = (rows, period) => {
    const active = rows.filter((row) => quotaHasValue(row.used_percent));
    const idle = rows.filter((row) => !quotaHasValue(row.used_percent));
    const lines = active.map((row) => {
      const level = quotaPaceLevel(row);
      const used = quotaClamp(row.used_percent);
      const elapsed = quotaHasValue(row.elapsed_percent) ? quotaClamp(row.elapsed_percent) : null;
      const marker = elapsed === null ? '' : `<i class="quota-pace-marker" style="left:${elapsed}%"></i>`;
      const parts = [quotaPercent(row.used_percent)];
      if (quotaHasValue(row.pace_ratio)) parts.push(quotaRatio(row.pace_ratio));
      const projection = quotaProjectionLabels[row.projection_status];
      if (row.projection_status === 'before_reset' || row.projection_status === 'exhausted') {
        parts.push(quotaHasValue(row.projected_exhausted_at) && row.projection_status === 'before_reset'
          ? `${projection} ${quotaShortTime(row.projected_exhausted_at, '5h')}`
          : projection);
      }
      const title = `${quotaAccountName(row)} · 已用 ${quotaPercent(row.used_percent)} · 时间进度 ${quotaPercent(row.elapsed_percent)}`;
      return `<div class="quota-pace-row ${level}" title="${escapeHtml(title)}">
        <div class="quota-pace-name"><strong>${escapeHtml(row.product_label || row.product)}</strong><span>${escapeHtml(row.display_name || row.account_key)}</span></div>
        <div class="quota-pace-track"><span class="quota-pace-fill ${level}" style="width:${used}%"></span>${marker}</div>
        <div class="quota-pace-value">${escapeHtml(parts.join(' · '))}</div>
        <div class="quota-pace-badges"><span class="quota-badge">${escapeHtml(row.plan_label || row.plan || '—')}</span>${quotaNoteBadges(row)}</div>
      </div>`;
    }).join('');
    const idleLines = idle.map((row) => `<div class="quota-pace-idle" title="${escapeHtml(quotaAccountName(row))}">
        <span class="quota-pace-idle-name">${escapeHtml(quotaAccountName(row))}</span>
        <span class="quota-badge">${escapeHtml(row.plan_label || row.plan || '—')}</span>${quotaNoteBadges(row)}
      </div>`).join('');
    const legend = `<div class="quota-legend">
        <span><i class="quota-swatch ok"></i>节奏正常</span><span><i class="quota-swatch warn"></i>略快</span><span><i class="quota-swatch danger"></i>过快</span>
        <span><i class="quota-swatch marker"></i>时间进度</span>
      </div>`;
    const periodNote = period === '5h' ? '<div class="quota-note">5 小时窗口不计算回本倍数</div>' : '';
    return `<div class="quota-chart"><h3 class="quota-chart-title">当前窗口进度</h3>${active.length ? legend : ''}<div class="quota-pace-list">${lines}</div>${idleLines ? `<div class="quota-pace-idle-list">${idleLines}</div>` : ''}${periodNote}</div>`;
  };
  const quotaBarGroup = (rows, colors, key, label, format, reference) => {
    const values = rows.map((row) => (quotaHasValue(row[key]) ? Number(row[key]) : null));
    const peak = Math.max(...values.map((value) => value || 0), reference || 0);
    const scale = peak > 0 ? peak * 1.08 : 1;
    const refLine = reference ? `<i class="quota-value-ref" style="left:${reference / scale * 100}%"><em>回本线 ${reference}x</em></i>` : '';
    const lines = rows.map((row, index) => {
      const value = values[index];
      const color = colors.get(quotaAccountId(row));
      const bar = value === null
        ? '<span class="quota-value-empty">样本不足</span>'
        : `<span class="quota-value-fill" style="width:${Math.max(1.5, value / scale * 100)}%;background:${color}"></span>`;
      return `<div class="quota-value-row" title="${escapeHtml(quotaAccountName(row))}">
        <span class="quota-value-name">${escapeHtml(quotaAccountName(row))}</span>
        <div class="quota-value-track">${bar}${refLine}</div>
        <span class="quota-value-num">${value === null ? '—' : escapeHtml(format(value))}</span>
      </div>`;
    }).join('');
    return `<div class="quota-value-group"><h4>${escapeHtml(label)}</h4>${lines}</div>`;
  };
  const quotaValueChart = (rows, colors, period) => {
    const comparable = rows.filter((row) => !row.no_window && !row.missing_snapshot);
    const hasPrice = comparable.some((row) => quotaHasValue(row.usd_per_percent));
    const hasPayback = period === 'week' && comparable.some((row) => quotaHasValue(row.payback_multiple));
    if (!hasPrice && !hasPayback) return '';
    const groups = [quotaBarGroup(comparable, colors, 'usd_per_percent', '每 1% 额度', (value) => formatUsdCompact(value), 0)];
    if (period === 'week') groups.push(quotaBarGroup(comparable, colors, 'payback_multiple', '回本倍数', (value) => `${value.toFixed(2)}x`, 1));
    return `<div class="quota-chart"><h3 class="quota-chart-title">性价比</h3><div class="quota-value-groups">${groups.join('')}</div></div>`;
  };
  const quotaPeakScale = (peak) => {
    if (!(peak > 0)) return 1;
    // 中文注释：留 10% 顶部余量后取整到好读的数，四等分刻度不会出现零碎小数。
    const target = peak * 1.1;
    const magnitude = 10 ** Math.floor(Math.log10(target));
    const step = [1, 1.2, 1.6, 2, 2.4, 3, 4, 5, 6, 8].find((value) => value * magnitude >= target) || 10;
    return step * magnitude;
  };
  const quotaHistoryMetrics = [
    {
      key: 'max_used_percent',
      title: '额度使用率',
      scale: () => 100,
      tick: (value) => `${value}%`,
      hollow: (item) => item.incomplete || item.settled === 'pending',
      hollowLabel: '空心＝采样不完整/待结算',
      tip: (item) => [quotaPercent(item.max_used_percent), quotaHasValue(item.cost_usd) ? formatUsdCompact(item.cost_usd) : '—'],
      flags: (item) => [item.incomplete ? '采样不完整' : '', item.live_usage ? '进行中' : item.settled === 'pending' ? '待结算' : '']
    },
    {
      key: 'tokens',
      title: '每窗口消耗 Token',
      emptyText: '暂无已结算的 Token 数据',
      scale: quotaPeakScale,
      // 中文注释：刻度去掉多余的小数零，窄屏大字号下才放得进左边距。
      tick: (value) => formatTokens(value).replace(/\.?0+(?=[KMB]$)/, ''),
      hollow: (item) => item.live_usage,
      hollowLabel: '空心＝进行中',
      tip: (item) => [`${formatNumber(item.tokens)} tokens`],
      flags: (item) => [item.live_usage ? '进行中' : '']
    },
    {
      key: 'cost_usd',
      title: '每窗口 API 等价美元',
      emptyText: '暂无已结算的美元数据',
      scale: quotaPeakScale,
      tick: (value) => formatUsdCompact(value).replace(/\.00$/, ''),
      hollow: (item) => item.live_usage,
      hollowLabel: '空心＝进行中',
      tip: (item) => [formatUsdCompact(item.cost_usd)],
      flags: (item) => [item.live_usage ? '进行中' : '']
    }
  ];
  const quotaHistoryTitle = (period) => (period === '5h' ? '最近 12 个 5 小时窗口' : '最近 8 周');
  const quotaHistoryEmpty = (title, text) => `<div class="quota-chart"><h3 class="quota-chart-title">${title}</h3><div class="empty-state">${text}</div></div>`;
  const quotaLineChart = (cycles, colors, period, payload, metric) => {
    const title = `${quotaHistoryTitle(period)} · ${metric.title}`;
    // 中文注释：SVG 的 viewBox 直接使用容器实际像素宽度，避免宽屏下整张图
    // 被等比放大，连带坐标字、圆点和线宽一起变粗。
    const compact = typeof window.matchMedia === 'function' && window.matchMedia('(max-width: 720px)').matches;
    const host = document.getElementById('quota-compare-history');
    const hostWidth = host && Number(host.clientWidth) > 0 ? Number(host.clientWidth) : 0;
    const chartPadding = compact ? 26 : 34;
    const width = Math.max(320, hostWidth ? hostWidth - chartPadding : (compact ? 320 : 640));
    const height = compact ? 180 : 210;
    // 中文注释：三张图共用同一个左边距，横轴上下对齐；宽度按最大字号下的美元刻度留。
    const left = compact ? 58 : 66;
    const right = 12;
    const top = compact ? 10 : 12;
    const bottom = compact ? 22 : 26;
    const plotW = Math.max(1, width - left - right);
    const plotH = Math.max(1, height - top - bottom);
    const rawSince = payload ? payload.history_since : null;
    const rawUpdated = payload ? payload.updated_at : null;
    const historySince = quotaHasValue(rawSince) && Number.isFinite(Number(rawSince))
      ? Number(rawSince) : NaN;
    const updatedAt = quotaHasValue(rawUpdated) && Number.isFinite(Number(rawUpdated))
      ? Number(rawUpdated) : NaN;
    if (Number.isFinite(historySince) || Number.isFinite(updatedAt)) {
      // 中文注释：后端已经卡过时间下限；前端再按同一区间兜底过滤一次，
      // 避免旧缓存 payload 里 8 周以前的账号把横轴重新拉长。
      cycles = cycles.filter((item) => {
        const value = Number(item.cycle_start);
        if (!Number.isFinite(value)) return false;
        if (Number.isFinite(historySince) && value < historySince) return false;
        if (Number.isFinite(updatedAt) && value > updatedAt + 1) return false;
        return true;
      });
    }
    const times = cycles.map((item) => Number(item.cycle_start)).filter((value) => Number.isFinite(value));
    if (!times.length) return quotaHistoryEmpty(title, '还没有历史周期');
    // 中文注释：null 表示没有数据（未结算或未计价），不能当 0 画。
    const hasMetric = (item) => quotaHasValue(item[metric.key]) && Number.isFinite(Number(item[metric.key]));
    const values = cycles.filter(hasMetric).map((item) => Number(item[metric.key]));
    if (!values.length) return quotaHistoryEmpty(title, metric.emptyText || '还没有历史周期');
    const yMax = metric.scale(Math.max(...values));
    const dataMin = Math.min(...times);
    const dataMax = Math.max(...times);
    let minT = Number.isFinite(historySince) ? historySince : dataMin;
    let maxT = Number.isFinite(updatedAt) && updatedAt > minT ? updatedAt : dataMax;
    if (maxT < minT) {
      minT = dataMin;
      maxT = dataMax;
    }
    const xOf = (value) => (maxT === minT ? left + plotW / 2 : left + (Number(value) - minT) / (maxT - minT) * plotW);
    const yOf = (value) => top + plotH - Math.min(yMax, Math.max(0, Number(value))) / yMax * plotH;
    const grid = [0, 0.25, 0.5, 0.75, 1].map((ratio) => {
      const tick = Number((yMax * ratio).toPrecision(12));
      return `<line class="quota-hline" x1="${left}" x2="${width - right}" y1="${yOf(tick)}" y2="${yOf(tick)}"/><text class="quota-axis" x="${left - 6}" y="${yOf(tick) + 3.5}" text-anchor="end">${escapeHtml(metric.tick(tick))}</text>`;
    }).join('');
    let tickValues = [];
    if (maxT === minT) {
      tickValues = [minT];
    } else if (period === '5h') {
      const labelCount = Math.max(2, Math.min(6, Math.floor(plotW / 110)));
      tickValues = Array.from({ length: labelCount }, (_, index) => (
        minT + (maxT - minT) * index / (labelCount - 1)
      ));
    } else {
      // 中文注释：周视图按 7 天对齐刻度；标签会重叠时隔一个显示。
      const weekly = [];
      for (let value = minT; value <= maxT + 1; value += 7 * 86400) weekly.push(value);
      if (!weekly.length) weekly.push(minT);
      const maxLabels = Math.max(3, Math.floor(plotW / 46));
      const stride = Math.max(1, Math.ceil(weekly.length / maxLabels));
      tickValues = weekly.filter((value, index) => index % stride === 0);
    }
    const xTicks = tickValues.map((value, index, list) => `<text class="quota-axis" x="${xOf(value).toFixed(1)}" y="${height - 7}" text-anchor="${list.length === 1 ? 'middle' : index === 0 ? 'start' : index === list.length - 1 ? 'end' : 'middle'}">${escapeHtml(quotaShortTime(value, period))}</text>`).join('');
    const groups = new Map();
    cycles.forEach((item) => {
      const id = quotaAccountId(item);
      if (!groups.has(id)) groups.set(id, { name: quotaAccountName(item), points: [] });
      groups.get(id).points.push(item);
    });
    const periodSeconds = period === '5h' ? 5 * 3600 : 7 * 86400;
    const series = [...groups.entries()].map(([id, group]) => {
      const color = colors.get(id) || QUOTA_PALETTE[0];
      const points = group.points
        .filter((item) => Number.isFinite(Number(item.cycle_start)))
        .sort((a, b) => Number(a.cycle_start) - Number(b.cycle_start));
      // 中文注释：同一账号中间断档超过 1.5 个周期时拆成多段，不跨空白连线。
      const segments = [];
      let segment = [];
      points.forEach((item) => {
        if (!hasMetric(item)) {
          if (segment.length) segments.push(segment);
          segment = [];
          return;
        }
        if (segment.length) {
          const previous = Number(segment[segment.length - 1].cycle_start);
          if (Number(item.cycle_start) - previous > periodSeconds * 1.5) {
            segments.push(segment);
            segment = [];
          }
        }
        segment.push(item);
      });
      if (segment.length) segments.push(segment);
      const lines = segments.filter((items) => items.length > 1).map((items) => {
        const path = items.map((item) => `${xOf(item.cycle_start).toFixed(1)},${yOf(item[metric.key]).toFixed(1)}`).join(' ');
        return `<polyline class="quota-line" style="stroke:${color}" points="${path}"/>`;
      }).join('');
      const dots = points.filter(hasMetric).map((item) => {
        const hollow = metric.hollow(item);
        const flags = [...metric.flags(item), quotaSourceLabels[item.source] || ''].filter(Boolean).join(' · ');
        const tip = `${group.name}\n${[formatTime(item.cycle_start), ...metric.tip(item)].join(' · ')}${flags ? `\n${flags}` : ''}`;
        return `<circle class="quota-dot${hollow ? ' hollow' : ''}" cx="${xOf(item.cycle_start).toFixed(1)}" cy="${yOf(item[metric.key]).toFixed(1)}" r="3" style="${hollow ? 'fill:var(--panel);' : `fill:${color};`}stroke:${color}"><title>${escapeHtml(tip)}</title></circle>`;
      }).join('');
      return lines + dots;
    }).join('');
    const entries = [...groups.entries()].filter(([, group]) => group.points.some(hasMetric));
    const legend = entries.map(([id, group]) => `<span title="${escapeHtml(group.name)}"><i class="quota-swatch" style="background:${colors.get(id) || QUOTA_PALETTE[0]}"></i><span class="quota-legend-label">${escapeHtml(group.name)}</span></span>`).join('');
    const legendClass = entries.length > 4 ? 'quota-legend quota-legend-dense' : 'quota-legend';
    return `<div class="quota-chart"><h3 class="quota-chart-title">${title}</h3>
      <div class="${legendClass}">${legend}<span><i class="quota-swatch hollow"></i><span class="quota-legend-label">${metric.hollowLabel}</span></span></div>
      <svg class="quota-history-svg" width="${width}" height="${height}" viewBox="0 0 ${width} ${height}" role="img" aria-label="${title}">${grid}${xTicks}${series}</svg></div>`;
  };
  const quotaHistoryChart = (cycles, colors, period, payload) => {
    if (!cycles.length) return quotaHistoryEmpty(quotaHistoryTitle(period), '还没有历史周期');
    return quotaHistoryMetrics.map((metric) => quotaLineChart(cycles, colors, period, payload, metric)).join('');
  };
  const quotaDetailTable = (rows, openState) => {
    const body = rows.map((row) => {
      const payback = quotaHasValue(row.payback_multiple) ? `${Number(row.payback_multiple).toFixed(2)}x` : '—';
      const usd = (value) => (quotaHasValue(value) ? escapeHtml(formatUsdCompact(value)) : '—');
      return `<tr>
          <td>${escapeHtml(row.product_label || row.product)}<div class="cell-sub">${escapeHtml(row.display_name || row.account_key)}</div><div class="quota-badges">${quotaNoteBadges(row)}</div></td>
          <td>${escapeHtml(row.plan_label || row.plan || '—')}</td>
          <td>${quotaPercent(row.used_percent)}</td>
          <td>${quotaPercent(row.elapsed_percent)}</td>
          <td>${quotaRatio(row.pace_ratio)}</td>
          <td>${escapeHtml(quotaProjectionLabels[row.projection_status] || '暂不预测')}<div class="cell-sub">${escapeHtml(formatTime(row.projected_exhausted_at))}</div></td>
          <td>${quotaDash(quotaHasValue(row.tokens) ? formatNumber(row.tokens) : null)}</td>
          <td>${usd(row.cost_usd)}</td>
          <td>${usd(row.usd_per_percent)}</td>
          <td>${usd(row.full_window_usd)}</td>
          <td>${payback}</td>
        </tr>`;
    }).join('');
    return `<details class="quota-detail"${openState ? ' open' : ''}><summary>查看明细表</summary><div class="table-wrap"><table class="tight usage-table"><thead><tr>
        <th>账号</th><th>套餐</th><th>已用</th><th>时间已过</th><th>消耗速度</th><th>预计耗尽</th>
        <th>窗口 tokens</th><th>窗口内美元</th><th>每 1% 额度</th><th>用满窗口</th><th>回本倍数</th>
      </tr></thead><tbody>${body}</tbody></table></div></details>`;
  };
  const renderQuotaCompare = (payload) => {
    const current = document.getElementById('quota-compare-current');
    const charts = document.getElementById('quota-compare-charts');
    const history = document.getElementById('quota-compare-history');
    const detail = document.getElementById('quota-compare-detail');
    const countLabel = document.getElementById('quota-compare-count');
    if (!current || !history) return;
    const rows = Array.isArray(payload && payload.rows) ? payload.rows : [];
    const cycles = Array.isArray(payload && payload.history) ? payload.history : [];
    const period = payload && payload.period === 'week' ? 'week' : '5h';
    lastQuotaComparePayload = payload;
    if (countLabel) countLabel.textContent = `${rows.length} 个账号`;
    const colors = quotaColorMap(rows, cycles);
    const wasOpen = Boolean(detail && detail.querySelector('details[open]'));
    if (!rows.length) {
      current.innerHTML = '<div class="empty-state">还没有可对比的订阅账号</div>';
      if (charts) charts.innerHTML = '';
      if (detail) detail.innerHTML = '';
    } else {
      current.innerHTML = quotaPaceChart(rows, period);
      if (charts) charts.innerHTML = quotaValueChart(rows, colors, period);
      if (detail) detail.innerHTML = quotaDetailTable(rows, wasOpen);
    }
    history.innerHTML = quotaHistoryChart(cycles, colors, period, payload);
  };
  const redrawQuotaHistory = () => {
    const history = document.getElementById('quota-compare-history');
    const payload = lastQuotaComparePayload;
    if (!history || !payload) return;
    const rows = Array.isArray(payload.rows) ? payload.rows : [];
    const cycles = Array.isArray(payload.history) ? payload.history : [];
    const period = payload.period === 'week' ? 'week' : '5h';
    history.innerHTML = quotaHistoryChart(cycles, quotaColorMap(rows, cycles), period, payload);
  };
  // 中文注释：窗口宽度变化后按实际像素重画历史图；只在额度对比页可见时
  // 触发，150ms 防抖，避免拖动窗口时反复重排。
  window.addEventListener('resize', () => {
    if (quotaResizeTimer) window.clearTimeout(quotaResizeTimer);
    quotaResizeTimer = window.setTimeout(() => {
      quotaResizeTimer = 0;
      if (document.hidden || currentPageId() !== 'quota-compare' || !lastQuotaComparePayload) return;
      redrawQuotaHistory();
    }, 150);
  });
  const refreshQuotaCompare = async () => {
    const current = document.getElementById('quota-compare-current');
    try {
      const response = await fetch(`/api/quota-compare?period=${encodeURIComponent(quotaComparePeriod)}`, { cache: 'no-store' });
      const payload = await response.json();
      if (!response.ok) throw new Error(payload.message || `HTTP ${response.status}`);
      renderQuotaCompare(payload);
    } catch (error) {
      if (current) current.innerHTML = `<div class="empty-state">读取额度对比失败: ${escapeHtml(error.message)}</div>`;
    }
  };
  document.getElementById('quota-compare-refresh')?.addEventListener('click', refreshQuotaCompare);
  document.querySelectorAll('[data-quota-period]').forEach((tab) => {
    tab.addEventListener('click', () => {
      quotaComparePeriod = tab.dataset.quotaPeriod || '5h';
      document.querySelectorAll('[data-quota-period]').forEach((item) => item.classList.toggle('selected', item === tab));
      refreshQuotaCompare();
    });
  });
  document.querySelectorAll('[data-insights-days]').forEach((tab) => {
    tab.addEventListener('click', () => {
      insightsPeriodDays = tab.dataset.insightsDays || '';
      document.querySelectorAll('[data-insights-days]').forEach((item) => item.classList.toggle('selected', item === tab));
      latestInsightsState = null;
      refreshInsights();
    });
  });
  document.addEventListener('click', (event) => {
    if (event.defaultPrevented || event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    const node = event.target && event.target.nodeType === 1 ? event.target : event.target && event.target.parentElement;
    const link = node && node.closest ? node.closest('a[href]') : null;
    if (!link || (link.target && link.target !== '_self')) return;
    let url;
    try {
      url = new URL(link.getAttribute('href'), window.location.href);
    } catch (error) {
      return;
    }
    if (url.origin !== window.location.origin) return;
    const id = pageIdFromLocation(url.pathname, url.hash);
    if (!id || id === 'settings') return;
    event.preventDefault();
    const nextHash = scrollHashForLocation(url.pathname, url.hash);
    if (id === currentPageId() && !nextHash) {
      window.scrollTo(0, 0);
      return;
    }
    showPage(id, { push: true, hash: nextHash });
  });
  window.addEventListener('popstate', () => applyLocation({ replace: false }));
  applyLocation({ replace: true });
__THEME_SCRIPT__
  bindBankedResetDialog();
  refresh();
  ensureSectionLoaded(currentPageId());
  mainRefreshTimer = window.setInterval(refresh, 5000);
  // 中文注释：标签页隐藏时暂停自动刷新和索引轮询，回到前台立即补一次刷新。
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      if (mainRefreshTimer) {
        window.clearInterval(mainRefreshTimer);
        mainRefreshTimer = 0;
      }
      if (usagePollTimer) {
        window.clearTimeout(usagePollTimer);
        usagePollTimer = 0;
        usagePollSuspended = true;
      }
      if (insightsPollTimer) {
        window.clearTimeout(insightsPollTimer);
        insightsPollTimer = 0;
        insightsPollSuspended = true;
      }
      return;
    }
    if (!mainRefreshTimer) mainRefreshTimer = window.setInterval(refresh, 5000);
    refresh();
    if (usagePollSuspended) {
      usagePollSuspended = false;
      refreshUsage();
    }
    if (insightsPollSuspended) {
      insightsPollSuspended = false;
      refreshInsights();
    }
  });
