// @ts-check
//  Chart Defaults & Helpers
/**
 * 格式化坐标轴 USDT 数值。
 * @param {number | string} v
 * @returns {string}
 */
function fmtAxisU(v) {
  const n = Number(v);
  if (!Number.isFinite(n)) return '';
  const r = Math.abs(n) < 1e-9 ? 0 : Number(n.toFixed(2));
  return `${r} U`;
}
function _areaGrad(ctx, isPos, h = 260) {
  const g = ctx.createLinearGradient(0, 0, 0, h);
  if (isPos) {
    g.addColorStop(0, 'rgba(52, 211, 153, 0.28)');
    g.addColorStop(1, 'rgba(52, 211, 153, 0.01)');
  } else {
    g.addColorStop(0, 'rgba(251, 113, 133, 0.28)');
    g.addColorStop(1, 'rgba(251, 113, 133, 0.01)');
  }
  return g;
}
/** @type {Record<string, string>} */
const _chartSigs = {};
/**
 * 销毁并清理指定图表实例。
 * @param {string} id
 * @returns {void}
 */
function destroyChart(id) {
  if (chartInstances[id]) { chartInstances[id].destroy(); delete chartInstances[id]; }
  delete _chartSigs[id];
}

const _darkSchemeQuery = window.matchMedia?.('(prefers-color-scheme: dark)');
let _themeProbe = null;
function resolveCssColor(name, fb) {
  try {
    if (!_themeProbe && document.body) {
      _themeProbe = document.createElement('span');
      _themeProbe.setAttribute('aria-hidden', 'true');
      _themeProbe.style.cssText = 'position:fixed;left:-9999px;top:-9999px;visibility:hidden;pointer-events:none;';
      document.body.appendChild(_themeProbe);
    }
    if (_themeProbe) {
      _themeProbe.style.color = `var(${name}, ${fb})`;
      const computed = getComputedStyle(_themeProbe).color;
      if (computed) return computed;
    }
  } catch {}
  return fb;
}
/**
 * 解析当前主题色板。
 * @returns {ChartTheme}
 */
function getChartTheme() {
  const isDark = _darkSchemeQuery ? _darkSchemeQuery.matches : true;
  const v = resolveCssColor;
  return {
    key: isDark ? 'dark' : 'light',
    surface: v('--md-sys-color-surface', isDark ? '#1e1f20' : '#ffffff'),
    outline: v('--md-sys-color-outline', isDark ? 'rgba(255,255,255,0.12)' : 'rgba(60,64,67,0.22)'),
    textPrimary: v('--text-primary', isDark ? '#e3e3e3' : '#1f1f1f'),
    textSecondary: v('--text-secondary', isDark ? '#c4c7c5' : '#444746'),
    grid: v('--chart-grid', isDark ? 'rgba(255,255,255,0.05)' : 'rgba(60,64,67,0.09)'),
    tick: v('--chart-tick', isDark ? '#8e918f' : '#5f6368'),
    green: v('--google-green', isDark ? '#81c995' : '#137333'),
    red: v('--google-red', isDark ? '#f28b82' : '#c5221f'),
    purple: v('--google-purple', isDark ? '#d7aefb' : '#7627bb'),
    fillPos: v('--chart-fill-pos', isDark ? 'rgba(129,201,149,0.14)' : 'rgba(19,115,51,0.14)'),
    fillNeg: v('--chart-fill-neg', isDark ? 'rgba(242,139,130,0.14)' : 'rgba(197,34,31,0.14)'),
    fillPurple: v('--chart-fill-purple', isDark ? 'rgba(215,174,251,0.14)' : 'rgba(118,39,187,0.14)'),
    barPos: v('--chart-bar-pos', isDark ? 'rgba(129,201,149,0.78)' : 'rgba(19,115,51,0.78)'),
    barNeg: v('--chart-bar-neg', isDark ? 'rgba(242,139,130,0.78)' : 'rgba(197,34,31,0.78)'),
    barBlue: v('--chart-bar-blue', isDark ? 'rgba(138,180,248,0.72)' : 'rgba(26,115,232,0.72)'),
    mutedLine: v('--chart-muted-line', isDark ? '#5f6368' : '#80868b'),
    palette: isDark
      ? ['#8ab4f8', '#81c995', '#fdd663', '#f28b82', '#d7aefb', '#78d9ec', '#ffb74d', '#4db6ac']
      : ['#1a73e8', '#137333', '#f9ab00', '#c5221f', '#7627bb', '#007b83', '#e37400', '#00897b'],
  };
}
function getChartDefaults(t = getChartTheme()) {
  return {
    plugins: {
      legend: { display: false },
      tooltip: {
        backgroundColor: t.surface,
        borderColor: t.outline,
        borderWidth: 1,
        titleColor: t.textSecondary,
        bodyColor: t.textPrimary,
        titleFont: { family: 'Google Sans Text', size: 12 },
        bodyFont: { family: 'Roboto Mono', size: 13, weight: '600' },
        padding: 12,
        cornerRadius: 10,
        boxPadding: 6
      }
    },
    scales: {
      x: { grid: { color: t.grid, drawBorder: false }, ticks: { color: t.tick, font: { family: 'Google Sans Text', size: 11 } } },
      y: { grid: { color: t.grid, drawBorder: false }, ticks: { color: t.tick, font: { family: 'Google Sans Text', size: 11 } } }
    },
    animation: { duration: 400, easing: 'easeOutQuart' },
    responsive: true,
    maintainAspectRatio: false
  };
}
// 系统深/浅色主题运行时切换时，自动重建 Chart.js 画布使网格/文字/提示框同步更新
if (_darkSchemeQuery?.addEventListener) {
  _darkSchemeQuery.addEventListener('change', () => {
    Object.keys(_chartSigs).forEach(k => delete _chartSigs[k]);
    try { renderMiniEquity(gEquity); } catch {}
    try { renderEquityChart(); } catch {}
    try { renderDailyChart(); } catch {}
    try { renderPairs(gPairs); } catch {}
  });
}

//  Render: KPIs
/**
 * 渲染首页 KPI 卡片。
 * @param {AstrolabeSummary | null} s
 * @param {TradeRecord[] | undefined} liveOpen
 * @returns {void}
 */
function renderKPIs(s, liveOpen) {
  const sSafe = s || { total_pnl: 0, wins: 0, total: 0, profit_factor: null, expectancy: null, max_drawdown: 0, open: 0 };
  const pnl = sSafe.total_pnl ?? 0;
  const wins = sSafe.wins ?? 0;
  const total = sSafe.total ?? 0;
  const losses = total - wins;
  const wr = total > 0 ? (wins / total * 100).toFixed(1) : '--';
  const pf = sSafe.profit_factor != null ? parseFloat(sSafe.profit_factor).toFixed(2) : '--';
  const exp = sSafe.expectancy != null ? parseFloat(sSafe.expectancy).toFixed(4) : '--';
  const mdd = sSafe.max_drawdown ?? 0;
  const openCount = sSafe.open ?? (Array.isArray(liveOpen) ? liveOpen.length : 0);

  const pnlEl = document.getElementById('kpi-total-pnl');
  if (pnlEl) {
    pnlEl.className = 'kpi-num ' + cls(pnl);
    if (pnlEl._animId) {
      cancelAnimationFrame(pnlEl._animId);
      pnlEl._animId = null;
    }
    if (gPrivacyMode) {
      pnlEl.textContent = '•••• U';
    } else {
      const hasVal = pnlEl.dataset.hasVal === '1';
      const prevPnl = parseFloat(pnlEl.textContent.replace('+', '').replace(' U', '')) || 0;
      if (hasVal && Math.abs(prevPnl - pnl) > 0.0001) {
        animateValue('kpi-total-pnl', prevPnl, pnl);
      } else {
        pnlEl.textContent = (pnl >= 0 ? '+' : '') + Number(pnl).toFixed(4) + ' U';
      }
      pnlEl.dataset.hasVal = '1';
    }
  }

  const rPnlEl = document.getElementById('kpi-recent-pnl');
  if (rPnlEl) {
    rPnlEl.className = 'm3-badge ' + (pnl > 0 ? 'badge-green' : pnl < 0 ? 'badge-red' : 'badge-gray');
    rPnlEl.textContent = gPrivacyMode ? '••••' : ((pnl >= 0 ? '+' : '') + Number(pnl).toFixed(4) + ' U');
  }

  const wrEl = document.getElementById('kpi-winrate');
  if (wrEl) {
    wrEl.className = 'kpi-num ' + (parseFloat(wr) >= 50 ? 'pos' : wr === '--' ? 'zero' : 'neg');
    wrEl.textContent = wr === '--' ? '--' : wr + '%';
  }
  const wEl = document.getElementById('kpi-wins'); if (wEl) wEl.textContent = String(wins);
  const lEl = document.getElementById('kpi-losses'); if (lEl) lEl.textContent = String(losses);
  const tEl = document.getElementById('kpi-total'); if (tEl) tEl.textContent = String(total);

  // Profit Factor & Expectancy
  const pfEl = document.getElementById('kpi-pf');
  if (pfEl) {
    pfEl.className = 'kpi-num ' + (parseFloat(pf) >= 1.5 ? 'pos' : parseFloat(pf) >= 1.0 ? 'neu' : 'neg');
    pfEl.textContent = pf;
  }
  const expEl = document.getElementById('kpi-expectancy');
  if (expEl) {
    expEl.className = cls(exp);
    expEl.textContent = gPrivacyMode ? '••••' : ((parseFloat(exp) >= 0 ? '+' : '') + exp + ' U');
  }

  const mddEl = document.getElementById('kpi-mdd');
  if (mddEl) mddEl.textContent = gPrivacyMode ? '•••• U' : (parseFloat(String(mdd)).toFixed(4) + ' U');
  const startingBal = (gStatus?.balance?.starting_balance || gStatus?.balance?.total || 100.0);
  const mddPct = (Math.abs(mdd) / startingBal * 100).toFixed(2);
  const mddPctEl = document.getElementById('kpi-mdd-pct');
  if (mddPctEl) mddPctEl.textContent = '-' + mddPct + '% (阈值 10%)';

  const opEl = document.getElementById('kpi-open');
  if (opEl) opEl.textContent = openCount + ' 仓';
  const badge = document.getElementById('open-count-badge');
  if (badge) {
    if (openCount > 0) {
      badge.textContent = String(openCount);
      badge.style.display = 'inline-flex';
    } else {
      badge.style.display = 'none';
    }
  }

  const opPnlEl = document.getElementById('kpi-open-pnl');
  if (opPnlEl) {
    if (Array.isArray(liveOpen) && liveOpen.length > 0) {
      let totFloat = 0;
      liveOpen.forEach(t => { totFloat += (t.profit_abs || t.unrealized_profit || 0); });
      opPnlEl.innerHTML = `<span class="m3-badge ${totFloat>=0?'badge-green':'badge-red'}">${gPrivacyMode ? '•••• 浮动' : (totFloat>=0?'+':'')+totFloat.toFixed(4)+' U 浮动'}</span>`;
    } else {
      opPnlEl.textContent = '暂无在持仓位';
    }
  }
}

//  Render: Balance & Risk Watermark
/**
 * 渲染余额与资金使用率卡片。
 * @param {AstrolabeStatus | null} status
 * @returns {void}
 */
function renderBalance(status) {
  const bal = status?.balance;
  const eng = status?.engine;
  if (bal && !bal.error) {
    // 兼容 Freqtrade 按币种嵌套的余额结构（currencies[]）
    const _cur = Array.isArray(bal.currencies) ? bal.currencies : [];
    const _row = _cur.find(c => c.currency === 'USDT') || _cur[0] || {};
    const balTotal = bal.total ?? _row.balance;
    const balFree = bal.free ?? _row.free;
    const balUsed = bal.used ?? _row.used;
    document.getElementById('bal-total').textContent = gPrivacyMode ? '•••• USDT' : fmt(balTotal, 4) + ' USDT';
    document.getElementById('bal-free').textContent = gPrivacyMode ? '•••• USDT' : fmt(balFree, 4) + ' USDT';
    document.getElementById('bal-used').textContent = gPrivacyMode ? '•••• USDT' : fmt(balUsed, 4) + ' USDT';
    const pnl = bal.profit_all_coin ?? bal.profit_closed_coin ?? 0;
    const pEl = document.getElementById('bal-pnl');
    pEl.className = 'stat-val ' + cls(pnl);
    pEl.textContent = gPrivacyMode ? '•••• USDT' : (pnl >= 0 ? '+' : '') + parseFloat(String(pnl)).toFixed(4) + ' USDT';

    const used = balUsed || 0;
    const singleStake = parseFloat(String(status?.risk?.single_stake_limit ?? '')) || parseFloat(String(status?.freeze?.stake_amount ?? '')) || 4.0;
    const maxOpen = parseInt(String(status?.risk?.max_open_trades || status?.freeze?.max_open_trades || ''), 10) || 4;
    const limit = parseFloat(String(status?.risk?.total_exposure_limit ?? '')) || (singleStake * maxOpen) || 16.0;
    const fmtLimit = limit >= 100 ? limit.toFixed(0) : limit.toFixed(1).replace(/\.0$/, '');
    const fmtStake = singleStake >= 10 ? singleStake.toFixed(0) : singleStake.toFixed(1);
    const limitLabelEl = document.getElementById('used-limit-label');
    if (limitLabelEl) limitLabelEl.textContent = `资金使用率 (上限 ${fmtLimit} USDT)`;
    const stakeBadgeEl = document.getElementById('open-stake-badge');
    if (stakeBadgeEl) stakeBadgeEl.textContent = `单仓 ${fmtStake} USDT`;
    const rawUsedPct = (used / limit) * 100;
    const usedPctNum = Math.max(0, Math.min(100, isNaN(rawUsedPct) ? 0 : rawUsedPct));
    const usedPct = usedPctNum.toFixed(1);
    document.getElementById('used-pct-label').textContent = `${usedPct}% (${gPrivacyMode ? '•••• / •••• U' : used.toFixed(2) + ' / ' + fmtLimit + ' U'})`;
    const bar = document.getElementById('used-pct-bar');
    bar.style.width = usedPct + '%';
    bar.className = 'm3-progress-fill ' + (usedPctNum > 80 ? 'fill-red' : usedPctNum > 50 ? 'fill-yellow' : '');
  } else {
    document.getElementById('bal-total').textContent = '--';
    document.getElementById('bal-free').textContent = '--';
    document.getElementById('bal-used').textContent = '--';
    const pEl = document.getElementById('bal-pnl');
    pEl.className = 'stat-val neg';
    pEl.textContent = gIsMock ? '--' : '等待实盘连接 (8899)';
    document.getElementById('used-pct-label').textContent = gIsMock ? '--' : '接口未连通';
    const bar = document.getElementById('used-pct-bar');
    bar.style.width = '0%';
    bar.className = 'm3-progress-fill';
  }

  const verTag = gStatus?.freeze?.version || 'v4.6';
  const hBadge = document.getElementById('header-freeze-badge');
  if (hBadge) hBadge.textContent = `${verTag} FREEZE`;
  if (eng && !eng.error) {
    const stateEl = document.getElementById('engine-state');
    const state = eng.state ?? 'running';
    stateEl.innerHTML = `<span class="m3-badge badge-${state==='running'?'green':'yellow'}">${state.toUpperCase()} (dry-run)</span>`;
    document.getElementById('engine-strategy').textContent = (eng.strategy || 'EmaBreakout') + ` (${verTag})`;
  } else {
    const stateEl = document.getElementById('engine-state');
    stateEl.innerHTML = `<span class="m3-badge badge-red">DISCONNECTED</span>`;
    document.getElementById('engine-strategy').textContent = gIsMock ? `EmaBreakout (${verTag})` : '实盘未接入 · 请检查 8899 端口';
  }
}

//  Render: Charts & Day of Week
/**
 * 渲染概览页迷你资金曲线。
 * @param {EquityPoint[]} eq
 * @returns {void}
 */
function renderMiniEquity(eq) {
  const th = getChartTheme();
  const baseOpts = getChartDefaults(th);
  const sig = `mini:${th.key}:${eq?.length || 0}:${eq?.[eq?.length - 1]?.cum ?? ''}:${gPrivacyMode}`;
  if (chartInstances['mini-equity'] && _chartSigs['mini-equity'] === sig) return;
  destroyChart('mini-equity');
  _chartSigs['mini-equity'] = sig;
  const cvs = /** @type {HTMLCanvasElement | null} */ (document.getElementById('chart-mini-equity'));
  const ctx = cvs?.getContext('2d');
  if (!ctx) return;
  if (!eq || !eq.length) {
    chartInstances['mini-equity'] = new Chart(ctx, {
      type: 'line',
      data: { labels: ['基准', '当前'], datasets: [{ data: [0, 0], borderColor: th.mutedLine, borderWidth: 1.5, borderDash: [4, 4], pointRadius: 0 }] },
      options: {
        ...baseOpts,
        scales: {
          x: { grid: { display: false }, ticks: { color: th.tick } },
          y: { min: -1, max: 1, grid: { color: th.grid }, ticks: { color: th.tick, callback: v => fmtAxisU(v) } }
        },
        plugins: { ...baseOpts.plugins, tooltip: { enabled: false } }
      }
    });
    return;
  }
  const labels = eq.map(e => e.ts?.substring(5,16) || '');
  const data = eq.map(e => e.cum);
  const isPos = data[data.length - 1] >= 0;
  const color = isPos ? th.green : th.red;
  const fill = _areaGrad(ctx, isPos, 240);
  chartInstances['mini-equity'] = new Chart(ctx, {
    type: 'line',
    data: { labels, datasets: [{ data, borderColor: color, backgroundColor: fill,
      borderWidth: 2.2, fill: true, tension: 0.38, pointRadius: 0, pointHoverRadius: 5 }] },
    options: {
      ...baseOpts,
      scales: {
        x: { grid: { display: false }, ticks: { maxTicksLimit: 6, color: th.tick } },
        y: { grid: { color: th.grid }, ticks: { color: th.tick, callback: v => gPrivacyMode ? '•' : fmtAxisU(v) } }
      },
      plugins: { ...baseOpts.plugins,
        tooltip: { ...baseOpts.plugins.tooltip,
          callbacks: { label: c => ' 累计收益: ' + (gPrivacyMode ? '••••' : (c.raw >= 0 ? '+' : '') + c.raw.toFixed(4) + ' U') } } }
    }
  });
}

function renderEquityChart() {
  const th = getChartTheme();
  const baseOpts = getChartDefaults(th);
  const eq = gEquity;
  const sig = `eq:${th.key}:${equityMode}:${eq?.length || 0}:${eq?.[eq?.length - 1]?.cum ?? ''}:${gPrivacyMode}`;
  if (chartInstances['equity'] && _chartSigs['equity'] === sig) return;
  destroyChart('equity');
  _chartSigs['equity'] = sig;
  const cvs = /** @type {HTMLCanvasElement | null} */ (document.getElementById('chart-equity'));
  const ctx = cvs?.getContext('2d');
  if (!ctx) return;
  if (!eq || !eq.length) {
    chartInstances['equity'] = new Chart(ctx, {
      type: 'line',
      data: { labels: ['监控起点', '当前时刻'], datasets: [{ label: '净收益 (USDT)', data: [0, 0], borderColor: th.mutedLine, borderWidth: 1.5, borderDash: [5, 5], pointRadius: 0 }] },
      options: {
        ...baseOpts,
        scales: {
          x: { ticks: { color: th.tick }, grid: { display: false } },
          y: { min: -1, max: 1, ticks: { color: th.tick, callback: v => fmtAxisU(v) }, grid: { color: th.grid } }
        },
        plugins: {
          ...baseOpts.plugins,
          tooltip: {
            ...baseOpts.plugins.tooltip,
            callbacks: { label: () => ' 暂无已闭仓收益记录 (0.0000 U)' }
          }
        }
      }
    });
    return;
  }
  let labels, data, label, type;
  if (equityMode === 'cum') {
    labels = eq.map(e => e.ts ? e.ts.substring(5, 16) : '');
    data = eq.map(e => e.cum);
    label = '累计收益 (USDT)'; type = 'line';
  } else {
    const byDay = {};
    eq.forEach(e => { const d = (e.ts || '').substring(0,10); byDay[d] = (byDay[d]||0) + (e.pnl||0); });
    labels = Object.keys(byDay).sort();
    data = labels.map(d => byDay[d]);
    label = '单日收益 (USDT)'; type = 'bar';
  }

  if (type === 'line') {
    const last = data[data.length-1] || 0;
    const color = last >= 0 ? th.green : th.red;
    const fill = _areaGrad(ctx, last >= 0, 340);
    chartInstances['equity'] = new Chart(ctx, {
      type: 'line',
      data: { labels, datasets: [{ label, data, borderColor: color, backgroundColor: fill,
        borderWidth: 2.2, fill: true, tension: 0.38, pointRadius: 2, pointHoverRadius: 6 }] },
      options: {
        ...baseOpts,
        scales: {
          x: { ticks: { maxTicksLimit: 12, color: th.tick }, grid: { color: th.grid } },
          y: { ticks: { color: th.tick, callback: v => gPrivacyMode ? '•' : fmtAxisU(v) }, grid: { color: th.grid } }
        },
        plugins: { ...baseOpts.plugins,
          tooltip: { ...baseOpts.plugins.tooltip,
            callbacks: {
              title: items => {
                const idx = items[0]?.dataIndex;
                return eq[idx] ? `${eq[idx].ts} · ${eq[idx].pair || ''}` : '';
              },
              label: c => {
                const idx = c.dataIndex;
                const item = eq[idx];
                const pnlStr = item ? ` (单笔: ${gPrivacyMode ? '••••' : (item.pnl>=0?'+':'') + item.pnl.toFixed(4) + ' U'})` : '';
                return ' ' + label + ': ' + (gPrivacyMode ? '••••' : (c.raw>=0?'+':'') + c.raw.toFixed(4) + ' U') + pnlStr;
              }
            }
          }
        }
      }
    });
  } else {
    const bgColors = data.map(v => v >= 0 ? th.barPos : th.barNeg);
    chartInstances['equity'] = new Chart(ctx, {
      type: 'bar',
      data: { labels, datasets: [{ label, data, backgroundColor: bgColors, borderRadius: 5, barPercentage: 0.68 }] },
      options: {
        ...baseOpts,
        scales: {
          x: { ticks: { maxTicksLimit: 12, color: th.tick }, grid: { display: false } },
          y: { ticks: { color: th.tick, callback: v => gPrivacyMode ? '•' : fmtAxisU(v) }, grid: { color: th.grid } }
        },
        plugins: { ...baseOpts.plugins,
          tooltip: { ...baseOpts.plugins.tooltip,
            callbacks: { label: c => ' ' + label + ': ' + (gPrivacyMode ? '••••' : (c.raw>=0?'+':'') + c.raw.toFixed(4) + ' U') } } }
      }
    });
  }
}

function renderDailyChart() {
  const th = getChartTheme();
  const baseOpts = getChartDefaults(th);
  const daily = gDaily;
  const lastD = daily?.[daily?.length - 1];
  const sig = `daily:${th.key}:${daily?.length || 0}:${lastD?.day || ''}:${lastD?.pnl ?? ''}:${lastD?.trades ?? ''}:${gPrivacyMode}`;
  if (chartInstances['daily'] && _chartSigs['daily'] === sig) return;
  destroyChart('daily'); destroyChart('volume'); destroyChart('winrate'); destroyChart('dow');
  _chartSigs['daily'] = sig;
  if (!daily || !daily.length) {
    ['chart-daily', 'chart-volume', 'chart-winrate', 'chart-dow'].forEach(id => {
      const cvs = /** @type {HTMLCanvasElement | null} */ (document.getElementById(id));
      if (cvs) {
        const ctx = cvs.getContext('2d');
        if (ctx) ctx.clearRect(0, 0, cvs.width, cvs.height);
      }
    });
    const _h = document.getElementById('daily-empty'); if (_h) _h.style.display = 'flex';
    return;
  }
  const _hint = document.getElementById('daily-empty'); if (_hint) _hint.style.display = 'none';
  const labels = daily.map(d => d.day?.substring(5));
  const pnls = daily.map(d => d.pnl || 0);
  const vols = daily.map(d => d.trades || 0);
  // 无成交日留空，避免曲线从 0% 起步造成误读
  const wrs = daily.map(d => d.trades > 0 ? (d.wins / d.trades * 100) : null);
  const bgColors = pnls.map(v => v >= 0 ? th.barPos : th.barNeg);

  const ctx1 = /** @type {HTMLCanvasElement | null} */ (document.getElementById('chart-daily'))?.getContext('2d');
  if (!ctx1) return;
  chartInstances['daily'] = new Chart(ctx1, {
    type: 'bar',
    data: { labels, datasets: [{ data: pnls, backgroundColor: bgColors, borderRadius: 5, barPercentage: 0.68 }] },
    options: {
      ...baseOpts,
      scales: {
        x: { ticks: { color: th.tick }, grid: { display: false } },
        y: { ticks: { color: th.tick, callback: v => gPrivacyMode ? '•' : fmtAxisU(v) }, grid: { color: th.grid } }
      },
      plugins: { ...baseOpts.plugins,
        tooltip: { ...baseOpts.plugins.tooltip,
          callbacks: { label: c => ' 当日净收益: ' + (gPrivacyMode ? '••••' : (c.raw>=0?'+':'') + c.raw.toFixed(4) + ' U') } } }
    }
  });

  const ctx2 = /** @type {HTMLCanvasElement | null} */ (document.getElementById('chart-volume'))?.getContext('2d');
  if (!ctx2) return;
  chartInstances['volume'] = new Chart(ctx2, {
    type: 'bar',
    data: { labels, datasets: [{ data: vols, backgroundColor: th.barBlue, borderRadius: 6 }] },
    options: {
      ...baseOpts,
      plugins: { ...baseOpts.plugins,
        tooltip: { ...baseOpts.plugins.tooltip,
          callbacks: { label: c => ' 成交次数: ' + c.raw + ' 笔' } } }
    }
  });

  const ctx3 = /** @type {HTMLCanvasElement | null} */ (document.getElementById('chart-winrate'))?.getContext('2d');
  if (!ctx3) return;
  chartInstances['winrate'] = new Chart(ctx3, {
    type: 'line',
    data: { labels, datasets: [{
      data: wrs, borderColor: th.purple, backgroundColor: th.fillPurple,
      borderWidth: 2.5, fill: true, tension: 0.35, pointRadius: 3, pointHoverRadius: 6,
      spanGaps: true, pointBackgroundColor: th.purple }] },
    options: {
      ...baseOpts,
      scales: {
        x: { ticks: { color: th.tick }, grid: { color: th.grid } },
        y: { min: 0, max: 100, ticks: { color: th.tick, callback: v => v + '%' }, grid: { color: th.grid } }
      },
      plugins: { ...baseOpts.plugins,
        tooltip: { ...baseOpts.plugins.tooltip,
          callbacks: { label: c => c.raw == null ? ' 当日无成交' : ' 当日胜率: ' + c.raw.toFixed(1) + '%' } } }
    }
  });

  // Day of Week 星期收益分布 (标准本地时间防时区偏移)
  const dowNames = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
  const dowPnl = [0, 0, 0, 0, 0, 0, 0];
  daily.forEach(d => {
    if (d.day) {
      const parts = d.day.split('-');
      if (parts.length === 3) {
        const dtObj = new Date(parseInt(parts[0], 10), parseInt(parts[1], 10) - 1, parseInt(parts[2], 10));
        const dayIdx = dtObj.getDay();
        dowPnl[dayIdx] += (d.pnl || 0);
      }
    }
  });

  // 调整为周一至周日顺序: 1, 2, 3, 4, 5, 6, 0
  const dowOrder = [1, 2, 3, 4, 5, 6, 0];
  const dowLabels = dowOrder.map(i => dowNames[i]);
  const dowData = dowOrder.map(i => dowPnl[i]);
  const dowBgColors = dowData.map(v => v >= 0 ? th.barPos : th.barNeg);

  const ctx4 = /** @type {HTMLCanvasElement | null} */ (document.getElementById('chart-dow'))?.getContext('2d');
  if (!ctx4) return;
  chartInstances['dow'] = new Chart(ctx4, {
    type: 'bar',
    data: { labels: dowLabels, datasets: [{ data: dowData, backgroundColor: dowBgColors, borderRadius: 5, barPercentage: 0.68 }] },
    options: {
      ...baseOpts,
      scales: {
        x: { ticks: { color: th.tick }, grid: { display: false } },
        y: { ticks: { color: th.tick, callback: v => gPrivacyMode ? '•' : fmtAxisU(v) }, grid: { color: th.grid } }
      },
      plugins: { ...baseOpts.plugins,
        tooltip: { ...baseOpts.plugins.tooltip,
          callbacks: { label: c => ' 累计收益: ' + (gPrivacyMode ? '••••' : (c.raw>=0?'+':'') + c.raw.toFixed(4) + ' U') } } }
    }
  });
}

