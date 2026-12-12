// @ts-check
//  Main Refresh Loop (with isRefreshing guard)
/** @type {boolean} */
let isRefreshing = false;
/**
 * 刷新全部看板数据并重新渲染当前视图。
 * @param {boolean} [isBackground]
 * @returns {Promise<void>}
 */
async function refresh(isBackground = false) {
  if (isRefreshing) return;
  isRefreshing = true;
  countdownSec = 30;
  const cdEl = document.getElementById('refresh-countdown');
  if (cdEl && isAutoRefreshActive) cdEl.textContent = '30s';
  const refBtn = document.getElementById('btn-refresh');
  if (refBtn && !isBackground) {
    refBtn.classList.add('is-loading');
    refBtn.setAttribute('aria-busy', 'true');
  }

  try {
    // 优先走 /api/bundle：隧道下 1 次往返 ≈ 11 次并发请求的一半耗时；后台定时轮询使用 low fetch priority 避免争抢带宽
    /** @type {BundlePayload | null} */
    let bundle = null;
    try { bundle = await api('/api/bundle', { background: isBackground }); } catch (e) { console.warn('[bundle] 失败，回退逐接口', e); }
    if (bundle && !bundle.error && bundle.status) {
      gSummary = bundle.summary ?? null;
      gStatus = bundle.status ?? null;
      gDaily = bundle.daily || [];
      gEquity = bundle.equity || [];
      gPairs = bundle.pairs || [];
      gHistory = bundle.history || [];
      gOpenData = bundle.open || {};
      gAlertsRaw = bundle.alerts || [];
      gAgentData = bundle.agent ?? null;
      gIntelData = bundle.intel ?? null;
      gDecisionsData = bundle.decisions ?? null;
      gSignalData = bundle.signal ?? null;
      gSignalHistory = bundle.signal_history ?? null;
    } else {
      // 回退：逐接口并发拉取（bundle 不可用时看板仍能工作）
      const reqOpts = { background: isBackground };
      const [summary, status, daily, equity, pairs, hist, open, alerts, agent, intel, decisions, sig, sighist] = await Promise.allSettled([
        api('/api/trades/summary', reqOpts),
        api('/api/status', reqOpts),
        api('/api/trades/daily', reqOpts),
        api('/api/trades/equity', reqOpts),
        api('/api/trades/pairs', reqOpts),
        api('/api/trades/history', reqOpts),
        api('/api/trades/open', reqOpts),
        api('/api/alerts', reqOpts),
        api('/api/agent', reqOpts),
        api('/api/intel', reqOpts),
        api('/api/decisions', reqOpts),
        api('/api/signal', reqOpts),
        api('/api/signal/history', reqOpts),
      ]);
      const getVal = r => r.status === 'fulfilled' ? r.value : null;
      gSummary = getVal(summary);
      gStatus = getVal(status);
      gDaily = getVal(daily) || [];
      gEquity = getVal(equity) || [];
      gPairs = getVal(pairs) || [];
      gHistory = getVal(hist) || [];
      gOpenData = getVal(open) || {};
      gAlertsRaw = getVal(alerts) || [];
      gAgentData = getVal(agent);
      gIntelData = getVal(intel);
      gDecisionsData = getVal(decisions);
      gSignalData = getVal(sig);
      gSignalHistory = getVal(sighist);
    }

    const isEngineOk = gIsMock ? true : (gStatus && !gStatus.error && !gStatus.engine?.error && gStatus.ping?.status === 'pong');
    if (!gStatus || gStatus.error) {
      setConnStatus(false, '服务离线');
    } else if (!gIsMock && !isEngineOk) {
      setConnStatus(false, '实盘断开 (8899)');
    } else {
      setConnStatus(true, gIsMock ? '在线 (仿真)' : '实盘在线');
    }

    // 全量同步渲染所有模块
    renderCurrentView();

  } catch (e) {
    setConnStatus(false, '连接异常');
    console.error('刷新失败', e);
  } finally {
    isRefreshing = false;
    if (refBtn) {
      refBtn.classList.remove('is-loading');
      refBtn.removeAttribute('aria-busy');
    }
  }
}

// 导航栏横向滚动边缘渐隐提示（不支持 scroll-driven animation 时以 IntersectionObserver 哨兵优雅降级）
(function initNavScrollHints() {
  const nav = document.querySelector('.m3-nav-bar');
  if (!nav || window.CSS?.supports?.('animation-timeline', 'scroll()')) return;
  const start = document.createElement('span');
  const end = document.createElement('span');
  start.setAttribute('aria-hidden', 'true');
  end.setAttribute('aria-hidden', 'true');
  start.style.cssText = 'min-inline-size:1px;min-block-size:1px;flex:none;';
  end.style.cssText = 'min-inline-size:1px;min-block-size:1px;flex:none;';
  nav.prepend(start);
  nav.append(end);
  const obs = new IntersectionObserver(entries => {
    for (const entry of entries) {
      nav.classList.toggle(entry.target === start ? 'more-start' : 'more-end', !entry.isIntersecting);
    }
  }, { root: nav, threshold: 0.99 });
  obs.observe(start);
  obs.observe(end);
})();

// 页面切到后台时暂停轮询，回到前台立即刷新一次（省流量、省电）
document.addEventListener('visibilitychange', () => {
  if (!document.hidden && isAutoRefreshActive) refresh(true);
});

setInterval(() => {
  if (!isAutoRefreshActive) return;
  if (document.hidden) return;
  countdownSec--;
  if (countdownSec <= 0) {
    countdownSec = 30;
    refresh(true);
  } else {
    const el = document.getElementById('refresh-countdown');
    if (el) el.textContent = countdownSec + 's';
  }
}, 1000);

// Initial Load: 立即初始化隐私模式UI、模式状态与拉取首屏
applyPrivacyUI();
applyModeUI();
refresh();
