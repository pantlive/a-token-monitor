  // 侧栏折叠：桌面宽度下收成只显示图标的窄栏，选择存 localStorage，刷新和换页后保持。
  // 首屏的 data-sidebar 由 sidebar-boot.html 预置；这里负责按钮文案、悬停提示和切换。
  {
    const SIDEBAR_STORAGE_KEY = 'a-token-monitor-sidebar';
    const SIDEBAR_COLLAPSED = 'collapsed';
    const sidebarRoot = document.documentElement;
    const sidebarToggle = document.getElementById('sidebar-toggle');
    const readSidebarCollapsed = () => {
      try {
        return window.localStorage.getItem(SIDEBAR_STORAGE_KEY) === SIDEBAR_COLLAPSED;
      } catch (error) {
        return false;
      }
    };
    const isSidebarCollapsed = () => sidebarRoot.dataset.sidebar === SIDEBAR_COLLAPSED;
    const applySidebar = () => {
      const collapsed = isSidebarCollapsed();
      if (sidebarToggle) {
        const label = collapsed ? '展开侧栏' : '收起侧栏';
        sidebarToggle.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
        sidebarToggle.title = label;
        sidebarToggle.setAttribute('aria-label', label);
      }
      // 折叠后链接文字被视觉隐藏，用 title 给鼠标悬停提示；此时语言替换已完成。
      document.querySelectorAll('.sidebar-link').forEach((link) => {
        if (collapsed) {
          const text = (link.querySelector('span')?.textContent || '').trim();
          if (text) link.title = text;
        } else {
          link.removeAttribute('title');
        }
      });
    };
    const setSidebarCollapsed = (collapsed) => {
      if (collapsed) sidebarRoot.dataset.sidebar = SIDEBAR_COLLAPSED;
      else delete sidebarRoot.dataset.sidebar;
      applySidebar();
    };
    const toggleSidebar = () => {
      const next = !isSidebarCollapsed();
      try {
        window.localStorage.setItem(SIDEBAR_STORAGE_KEY, next ? SIDEBAR_COLLAPSED : 'expanded');
      } catch (error) {
        // 隐私模式下写不了 localStorage：本次仍然生效，只是不记忆。
      }
      setSidebarCollapsed(next);
    };
    sidebarToggle?.addEventListener('click', toggleSidebar);
    window.tokenMonitorSidebar = { toggle: toggleSidebar, isCollapsed: isSidebarCollapsed };
    // 预置脚本没跑成时按存储补一次，再统一刷新按钮和悬停提示。
    setSidebarCollapsed(isSidebarCollapsed() || readSidebarCollapsed());
  }
