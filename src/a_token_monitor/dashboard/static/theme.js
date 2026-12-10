  // 主题：跟随系统 / 白天 / 夜间，选择存 localStorage，切换不需要刷新页面。
  // 每种明暗模式另有多套配色，存在 a-token-monitor-theme-light / -dark。
  const THEME_STORAGE_KEY = 'a-token-monitor-theme';
  const THEME_MODES = ['system', 'light', 'dark'];
  const THEME_LABELS = { system: '跟随系统', light: '白天', dark: '夜间' };
  const THEME_PALETTES = {
    light: [
      {id: 'default', label: '默认'},
      {id: 'paper', label: '暖纸'},
      {id: 'mint', label: '薄荷'},
      {id: 'sky', label: '晴空'},
      {id: 'rose', label: '樱粉'}
    ],
    dark: [
      {id: 'default', label: '默认'},
      {id: 'midnight', label: '午夜蓝'},
      {id: 'forest', label: '森林'},
      {id: 'mocha', label: '摩卡'},
      {id: 'contrast', label: '高对比黑'}
    ]
  };
  const PALETTE_STORAGE_KEYS = { light: 'a-token-monitor-theme-light', dark: 'a-token-monitor-theme-dark' };
  const paletteSession = { light: null, dark: null };
  const themeQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: light)') : null;
  const paletteIds = (mode) => (THEME_PALETTES[mode] || []).map((item) => item.id);
  const readThemeMode = () => {
    try {
      const stored = window.localStorage.getItem(THEME_STORAGE_KEY);
      return THEME_MODES.includes(stored) ? stored : 'system';
    } catch (error) {
      return 'system';
    }
  };
  const readPalette = (mode) => {
    const ids = paletteIds(mode);
    if (ids.includes(paletteSession[mode])) return paletteSession[mode];
    try {
      const stored = window.localStorage.getItem(PALETTE_STORAGE_KEYS[mode]);
      return ids.includes(stored) ? stored : 'default';
    } catch (error) {
      return 'default';
    }
  };
  const resolvedTheme = (mode) => (mode === 'system'
    ? (themeQuery && themeQuery.matches ? 'light' : 'dark')
    : mode);
  const applyTheme = () => {
    const mode = readThemeMode();
    const resolved = resolvedTheme(mode);
    const palette = readPalette(resolved);
    const root = document.documentElement;
    root.dataset.theme = resolved;
    root.dataset.themeMode = mode;
    root.dataset.palette = palette;
    const label = document.getElementById('theme-label');
    if (label) label.textContent = THEME_LABELS[mode];
    const toggle = document.getElementById('theme-toggle');
    if (toggle) {
      toggle.title = `主题：${THEME_LABELS[mode]}（点击切换）`;
      toggle.setAttribute('aria-label', `切换主题，当前${THEME_LABELS[mode]}`);
    }
    const countLabel = document.getElementById('theme-count');
    if (countLabel) {
      const current = (THEME_PALETTES[resolved] || []).find((item) => item.id === palette);
      if (current) countLabel.textContent = current.label;
    }
  };
  const setPalette = (mode, id) => {
    const ids = paletteIds(mode);
    const next = ids.includes(id) ? id : 'default';
    paletteSession[mode] = next;
    try {
      window.localStorage.setItem(PALETTE_STORAGE_KEYS[mode], next);
    } catch (error) {
      // 隐私模式下写不了 localStorage：本次仍然生效，只是不记忆。
    }
    applyTheme();
  };
  const cycleTheme = () => {
    const mode = readThemeMode();
    const next = THEME_MODES[(THEME_MODES.indexOf(mode) + 1) % THEME_MODES.length];
    try {
      window.localStorage.setItem(THEME_STORAGE_KEY, next);
    } catch (error) {
      // 隐私模式下写不了 localStorage：本次仍然生效，只是不记忆。
    }
    applyTheme();
  };
  document.getElementById('theme-toggle')?.addEventListener('click', cycleTheme);
  if (themeQuery && themeQuery.addEventListener) {
    themeQuery.addEventListener('change', () => {
      if (readThemeMode() === 'system') applyTheme();
    });
  }
  window.tokenMonitorTheme = {
    palettes: THEME_PALETTES,
    readPalette,
    setPalette,
    resolved: () => resolvedTheme(readThemeMode())
  };
  applyTheme();
