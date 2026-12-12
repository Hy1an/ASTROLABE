// @ts-check
/** @type {number} */
let gDays = 30;
/** @type {boolean} */
let gIsMock = (window.__ASTROLABE_DEFAULT_MODE__ === 'live') ? false : true;
try {
  const savedMode = localStorage.getItem('astrolabe_mode');
  if (savedMode !== null) gIsMock = (savedMode === 'mock');
} catch(e){}
/** @type {boolean} */
let gPrivacyMode = false;
try {
  gPrivacyMode = localStorage.getItem('astrolabe_privacy') === '1';
} catch(e){}
/** @type {'cum' | 'daily'} */
let equityMode = 'cum';
/** @type {AstrolabeStatus | null} */
let gStatus = null;
/** @type {DailyStat[]} */
let gDaily = [];
/** @type {EquityPoint[]} */
let gEquity = [];
/** @type {PairStat[]} */
let gPairs = [];
/** @type {TradeRecord[]} */
let gHistory = [];
/** @type {AlertItem[]} */
let gAlertsRaw = [];
/** @type {OpenTradesPayload | null} */
let gOpenData = null;
/** @type {AstrolabeSummary | null} */
let gSummary = null;
/** @type {AgentSnapshot | null} */
let gAgentData = null;
/** @type {IntelItem[] | null} */
let gIntelData = null;
/** @type {DecisionItem[] | null} */
let gDecisionsData = null;
/** @type {SignalSnapshot | null} */
let gSignalData = null;
/** @type {SignalHistory | null} */
let gSignalHistory = null;
/** @type {string | null} */
let currentDrilldownDay = null;
/** @type {string | number | null} */
let currentDetailTradeId = null;

/** @type {Record<string, ChartInstance>} */
let chartInstances = {};
/** @type {number} */
let countdownSec = 30;
/** @type {boolean} */
let isAutoRefreshActive = true;
/** @type {Date} */
let calSelectedDate = new Date();
/** @type {number} */
let histPage = 1;
const HIST_PAGE_SIZE = 25;

//  Snackbar (Toast) Notification
/** @type {ReturnType<typeof setTimeout> | null} */
let snackbarTimeout = null;
/**
 * 弹出底部瞬态通知条。
 * @param {string} msg
 * @param {string} [icon]
 * @returns {void}
 */
function showSnackbar(msg, icon='info') {
  // 有模态 <dialog> 打开时，背景页面处于 inert 状态，不在背后弹出瞬态提示
  if (document.querySelector('dialog.m3-dialog[open]:not([data-closing])')) return;
  const sb = document.getElementById('m3-snackbar');
  const txt = document.getElementById('snackbar-msg');
  const ic = document.getElementById('snackbar-icon');
  if (!sb || !txt) return;
  txt.textContent = msg;
  if (ic) ic.textContent = icon;
  sb.classList.add('show');
  if (snackbarTimeout) clearTimeout(snackbarTimeout);
  snackbarTimeout = setTimeout(() => {
    sb.classList.remove('show');
  }, 2800);
}

//  Privacy Mode (Streamer Mode - 0ms Instant Sync)
function applyPrivacyUI() {
  const btn = document.getElementById('privacy-toggle');
  const icon = document.getElementById('privacy-icon');
  if (btn) btn.classList.toggle('active', gPrivacyMode);
  if (icon) icon.textContent = gPrivacyMode ? 'visibility_off' : 'visibility';
  if (document.body) document.body.classList.toggle('privacy-active', gPrivacyMode);
}

function togglePrivacyMode() {
  gPrivacyMode = !gPrivacyMode;
  try {
    localStorage.setItem('astrolabe_privacy', gPrivacyMode ? '1' : '0');
  } catch(e){}
  applyPrivacyUI();

  // 1. 杀死正在进行的数值动画防竞争覆盖
  const pnlEl = document.getElementById('kpi-total-pnl');
  if (pnlEl && pnlEl._animId) {
    cancelAnimationFrame(pnlEl._animId);
    pnlEl._animId = null;
  }

  // 2. 0毫秒即时同步重新渲染内存中已拉取的所有模块
  renderCurrentView();

  // 3. 弹窗若正打开则同步更新弹窗内脱敏状态
  const drillDlg = /** @type {HTMLDialogElement | null} */ (document.getElementById('dialog-day-drilldown'));
  if (currentDrilldownDay && drillDlg?.open) {
    openDayDrilldown(currentDrilldownDay);
  }
  const detailDlg = /** @type {HTMLDialogElement | null} */ (document.getElementById('dialog-trade-detail'));
  if (currentDetailTradeId && detailDlg?.open) {
    openTradeDetailById(currentDetailTradeId);
  }

  showSnackbar(gPrivacyMode ? '已开启隐私脱敏模式 (金额已模糊)' : '已关闭隐私脱敏模式', gPrivacyMode ? 'visibility_off' : 'visibility');
}

function renderCurrentView() {
  // 逐模块渲染：单个模块报错不再拖垮整页（例如图表引擎缺失时其他面板照常显示）
  /** @type {Array<[string, () => void]>} */
  const steps = [
    ['实盘诊断', () => renderLiveDiagBanner(gStatus)],
    ['KPI', () => renderKPIs(gSummary, gOpenData?.live)],
    ['余额', () => renderBalance(gStatus)],
    ['迷你资金曲线', () => renderMiniEquity(gEquity)],
    ['资金曲线', () => renderEquityChart()],
    ['日线图', () => renderDailyChart()],
    ['日历', () => renderDailyPage(gDaily)],
    ['持仓', () => renderOpenTrades(gOpenData?.live, gOpenData?.db)],
    ['信号诊断', () => { renderSignal(gSignalData); renderSignalHistory(gSignalHistory); }],
    ['历史', () => renderHistory(gHistory)],
    ['交易对', () => renderPairs(gPairs)],
    ['风控', () => renderRisk(gStatus)],
    ['警报', () => renderAlerts(gAlertsRaw)],
    ['巡检', () => renderAgent(gAgentData?.content)],
    ['情报', () => renderIntel(gIntelData)],
    ['决策', () => renderDecisions(gDecisionsData)],
  ];
  for (const [name, fn] of steps) {
    try { fn(); } catch (e) { console.error('[render] ' + name + ' 失败', e); }
  }
}

const PAGE_IDS = ['overview', 'charts', 'open', 'signal', 'daily-cal', 'history', 'pairs', 'risk', 'decisions', 'intel', 'agent', 'alerts'];

/**
 * 切换主标签页并同步 ARIA / 图表重绘。
 * @param {string} id
 * @param {HTMLElement | null} [el]
 * @returns {void}
 */
function showPage(id, el) {
  const applyPageUpdate = () => {
    document.querySelectorAll('.page').forEach(p => {
      p.classList.remove('active');
      p.removeAttribute('tabindex');
    });
    document.querySelectorAll('.m3-nav-pill').forEach(t => {
      t.classList.remove('active');
      t.removeAttribute('aria-current');
    });
    const target = document.getElementById('page-' + id);
    if (target) {
      target.classList.add('active');
      target.setAttribute('tabindex', '-1');
    }
    if (el) {
      el.classList.add('active');
      el.setAttribute('aria-current', 'page');
      try {
        el.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      } catch {
        el.scrollIntoView();
      }
    }
    return target;
  };

  const finalizePageFocusAndCharts = (target) => {
    // 路由切换后同步将焦点移到新视图容器（仅在当前聚焦了非导航区域元素或快捷键切换时平滑引导）
    if (target && (!el || !el.matches(':focus'))) {
      try { target.focus({ preventScroll: true }); } catch {}
    }
    Object.values(chartInstances).forEach(chart => {
      try {
        if (chart && chart.canvas && chart.canvas.offsetParent !== null) {
          chart.resize();
        }
      } catch {}
    });
  };

  const reduceMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
  let targetEl = null;
  if (!document.startViewTransition || reduceMotion) {
    targetEl = applyPageUpdate();
    requestAnimationFrame(() => finalizePageFocusAndCharts(targetEl));
    return;
  }
  const vt = document.startViewTransition(() => {
    targetEl = applyPageUpdate();
  });
  vt.finished.finally(() => finalizePageFocusAndCharts(targetEl));
}

/**
 * 切换查询时间跨度并触发刷新。
 * @param {number} d
 * @param {HTMLElement | null} [el]
 * @returns {void}
 */
function setDays(d, el) {
  gDays = d;
  if (el) {
    const group = el.closest('.m3-segmented-group');
    if (group) group.querySelectorAll('.m3-segmented-btn').forEach(b => b.classList.remove('active'));
    el.classList.add('active');
  }
  const label = document.getElementById('kpi-recent-pnl-label');
  if (label) label.textContent = '近' + (d >= 365 ? '全部' : d + '天');
  showSnackbar(`已切换时间跨度为近 ${d >= 365 ? '全部' : d + ' 天'}`);
  refresh();
}

function applyModeUI() {
  const btn = document.getElementById('mode-toggle');
  const txt = document.getElementById('mode-text');
  const icon = document.getElementById('mode-icon');
  if (gIsMock) {
    if (btn) btn.className = 'm3-chip m3-chip-mode-mock';
    if (txt) txt.textContent = '仿真模式';
    if (icon) icon.textContent = 'science';
  } else {
    if (btn) btn.className = 'm3-chip m3-chip-mode-live';
    if (txt) txt.textContent = '实盘生产';
    if (icon) icon.textContent = 'bolt';
  }
}

function triggerPagePulse() {
  const mainEl = document.querySelector('main');
  if (mainEl) {
    mainEl.classList.remove('m3-fade');
    void mainEl.offsetWidth; // 触发 reflow 重置动画
    mainEl.classList.add('m3-fade');
  }
}

/**
 * 渲染实盘诊断横幅。
 * @param {AstrolabeStatus | null} status
 * @returns {void}
 */
function renderLiveDiagBanner(status) {
  const banner = document.getElementById('live-diag-banner');
  if (!banner) return;
  if (gIsMock) {
    banner.style.display = 'none';
    return;
  }
  banner.style.display = 'block';

  const isEngineOk = !!(status && !status.error && !status.engine?.error && status.ping?.status === 'pong');
  const titleEl = document.getElementById('diag-banner-title');
  const descEl = document.getElementById('diag-banner-desc');
  const iconEl = document.getElementById('diag-banner-icon');
  const actionsEl = document.getElementById('diag-banner-actions');

  if (isEngineOk) {
    banner.className = 'm3-diag-banner state-online';
    if (iconEl) iconEl.textContent = 'cloud_done';
    if (titleEl) titleEl.textContent = '实盘生产直连已建立 · 7×24H 实时监控中';
    if (descEl) descEl.textContent = `Freqtrade REST API (8899) 响应正常 ｜ 策略规范: ${gStatus?.freeze?.version || 'v4.6'} (EmaBreakout) ｜ 资金与持仓均为实盘真实数据`;
    if (actionsEl) {
      actionsEl.innerHTML = `
        <button class="m3-chip" onclick="refresh()" title="重新拉取最新数据"><span class="material-symbols-outlined">refresh</span> 实时刷新</button>
        <button class="m3-chip m3-chip-mode-mock" onclick="toggleMode()" title="切回内置回测仿真"><span class="material-symbols-outlined">science</span> 切回仿真演示</button>
      `;
    }
  } else {
    banner.className = 'm3-diag-banner state-offline';
    if (iconEl) iconEl.textContent = 'cloud_off';
    if (titleEl) titleEl.textContent = '实盘生产模式 · Freqtrade API (8899) 未连通';
    const errMsg = status?.engine?.error || '无法连接 127.0.0.1:8899';
    if (descEl) descEl.textContent = `状态: ${errMsg} ｜ 请确认服务端 freqtrade 容器运行正常，或切换为仿真模式预览界面`;
    if (actionsEl) {
      actionsEl.innerHTML = `
        <button class="m3-chip active" onclick="refresh()" title="重试探测"><span class="material-symbols-outlined">autorenew</span> 重试探测</button>
        <button class="m3-chip m3-chip-mode-mock" onclick="toggleMode()" title="切回内置回测仿真数据集"><span class="material-symbols-outlined">science</span> 一键切回仿真模式</button>
      `;
    }
  }
}

function toggleMode() {
  gIsMock = !gIsMock;
  try {
    localStorage.setItem('astrolabe_mode', gIsMock ? 'mock' : 'live');
  } catch(e){}
  applyModeUI();
  if (gIsMock) {
    showSnackbar('已切换为回测仿真模式 (展示高保真回测数据)', 'science');
  } else {
    showSnackbar('已切换为实盘生产模式 (直连 8899 端口与数据库)', 'bolt');
  }
  triggerPagePulse();
  refresh();
}

/**
 * 切换累计/单日资金曲线视图。
 * @param {'cum' | 'daily'} m
 * @param {HTMLElement | null} [el]
 * @returns {void}
 */
function setEquityMode(m, el) {
  equityMode = m;
  if (el) {
    const group = el.closest('.m3-segmented-group');
    if (group) group.querySelectorAll('.m3-segmented-btn').forEach(b => b.classList.remove('active'));
    el.classList.add('active');
  }
  renderEquityChart();
}

function toggleFullscreen() {
  const isFs = !!(document.fullscreenElement || document.webkitFullscreenElement);
  if (!isFs) {
    const el = document.documentElement;
    const req = el.requestFullscreen || el.webkitRequestFullscreen || el.msRequestFullscreen;
    if (req) {
      req.call(el).catch(() => {});
      showSnackbar('已进入全屏大屏模式', 'fullscreen');
    }
  } else {
    const exit = document.exitFullscreen || document.webkitExitFullscreen || document.msExitFullscreen;
    if (exit) {
      exit.call(document).catch(() => {});
      showSnackbar('已退出全屏模式', 'fullscreen_exit');
    }
  }
}

function updateFullscreenIcon() {
  const isFs = !!(document.fullscreenElement || document.webkitFullscreenElement);
  const icon = document.getElementById('fullscreen-icon');
  if (icon) icon.textContent = isFs ? 'fullscreen_exit' : 'fullscreen';
}
document.addEventListener('fullscreenchange', updateFullscreenIcon);
document.addEventListener('webkitfullscreenchange', updateFullscreenIcon);

function toggleAutoRefresh() {
  isAutoRefreshActive = !isAutoRefreshActive;
  const toggleBtn = document.getElementById('auto-refresh-toggle');
  if (toggleBtn) toggleBtn.setAttribute('aria-pressed', String(isAutoRefreshActive));
  const label = document.getElementById('refresh-countdown');
  const icon = document.getElementById('refresh-icon');
  if (!isAutoRefreshActive) {
    if (label) {
      label.textContent = '暂停';
      label.style.color = 'var(--google-yellow)';
    }
    if (icon) {
      icon.textContent = 'pause_circle';
      icon.style.color = 'var(--google-yellow)';
    }
    showSnackbar('已暂停自动刷新', 'pause');
  } else {
    countdownSec = 30;
    if (label) {
      label.textContent = countdownSec + 's';
      label.style.color = '';
    }
    if (icon) {
      icon.textContent = 'schedule';
      icon.style.color = 'var(--google-blue)';
    }
    showSnackbar('已开启自动刷新 (30s)', 'play_arrow');
  }
}

function exportTrades() {
  if (gPrivacyMode) {
    if (!confirm('【隐私脱敏提示】当前已开启隐私脱敏模式。导出的 CSV 文件将包含真实交易金额，是否确认继续下载？')) {
      return;
    }
  }
  showSnackbar('正在准备历史成交明细 CSV 下载...', 'download');
  window.location.href = '/api/export/trades.csv?days=' + gDays + '&mock=' + gIsMock;
}
function exportDaily() {
  if (gPrivacyMode) {
    if (!confirm('【隐私脱敏提示】当前已开启隐私脱敏模式。导出的 CSV 文件将包含真实每日收益，是否确认继续下载？')) {
      return;
    }
  }
  showSnackbar('正在准备每日绩效报表 CSV 下载...', 'download');
  window.location.href = '/api/export/daily.csv?days=' + gDays + '&mock=' + gIsMock;
}

