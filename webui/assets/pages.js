// @ts-check
//  Render: Open Trades
//  Render: Entry Signal Diagnostics
/** @type {boolean} */
let gSigHistTradedOnly = false;
/** @type {boolean} */
let gSigHistShowAll = false;

function toggleSigHistTraded() {
  gSigHistTradedOnly = !gSigHistTradedOnly;
  renderSignalHistory(gSignalHistory);
}
function toggleSigHistAll() {
  gSigHistShowAll = !gSigHistShowAll;
  renderSignalHistory(gSignalHistory);
}

/**
 * 渲染当前 4H 突破信号扫描页。
 * @param {SignalSnapshot | null} d
 * @returns {void}
 */
function renderSignal(d) {
  const listEl = document.getElementById('signal-list');
  const sumEl = document.getElementById('signal-summary');
  if (!listEl) return;
  const rawPairs = (d && Array.isArray(d.pairs)) ? d.pairs : [];
  if (!rawPairs.length) {
    if (sumEl) sumEl.innerHTML = '';
    listEl.innerHTML = '<div class="muted" style="padding:24px;text-align:center">暂无信号数据（Freqtrade 接口未连通）</div>';
    return;
  }
  // 按最接近开仓的顺序排列：enter -> wait_breakout (距突破最近) -> no_trend (距突破最近) -> error
  const rank = s => s === 'enter' ? 0 : s === 'wait_breakout' ? 1 : s === 'no_trend' ? 2 : 3;
  const pairs = [...rawPairs].sort((a, b) => {
    const dRank = rank(a.signal) - rank(b.signal);
    if (dRank !== 0) return dRank;
    const ag = a.gap_pct == null ? 999 : a.gap_pct;
    const bg = b.gap_pct == null ? 999 : b.gap_pct;
    return ag - bg;
  });

  const okTrend = pairs.filter(p => p.trend_ok).length;
  const sigCount = pairs.filter(p => p.signal === 'enter').length;
  const fresh = pairs.filter(p => p.age_hours != null && p.age_hours <= 12).length;
  const statCard = (label, value, tone) => `
    <div class="m3-card" style="padding:14px 16px">
      <div style="font-size:11px;letter-spacing:.4px;text-transform:uppercase;color:var(--text-tertiary);margin-bottom:6px">${label}</div>
      <div style="font-family:'Google Sans',sans-serif;font-size:22px;font-weight:700" class="${tone || ''}">${value}</div>
    </div>`;
  if (sumEl) sumEl.innerHTML =
    statCard('趋势成立 (EMA20>EMA60)', okTrend + ' / ' + pairs.length, okTrend > 0 ? 'pos' : '') +
    statCard('入场信号成立', sigCount + ' 个', sigCount > 0 ? 'pos' : '') +
    statCard('K 线新鲜 (<12h)', fresh + ' / ' + pairs.length, fresh === pairs.length ? 'pos' : 'neg') +
    statCard('周期 / 更新时间', '4H · ' + (d.updated ? d.updated.slice(11, 16) + ' UTC' : '--'), '');

  const rowHtml = pairs.map(p => {
    if (p.signal === 'error') {
      return `<tr><td><strong>${escHtml(p.pair)}</strong></td><td colspan="6" class="muted">数据异常：${escHtml(p.error || '--')}</td></tr>`;
    }
    const gap = p.gap_pct;
    const gapTxt = gap == null ? '--' : (gap > 0 ? '还差 ' + gap.toFixed(2) + '%' : '已突破 ' + Math.abs(gap).toFixed(2) + '%');
    const gapCls = gap == null ? '' : (gap > 0 ? 'neu' : 'pos');
    const badge = p.signal === 'enter'
      ? '<span class="m3-badge badge-green">信号成立</span>'
      : p.signal === 'wait_breakout'
        ? '<span class="m3-badge badge-yellow">等突破</span>'
        : '<span class="m3-badge badge-gray">趋势未成立</span>';
    const trendTxt = p.trend_ok ? '<span class="pos">✓ 多头排列</span>' : '<span class="neg">✗ 未排列</span>';
    // 按价格量级选小数位（DOGE 这类低价币用 2 位会失真）
    const pd = v => { const n = Math.abs(Number(v) || 0); return n >= 100 ? 2 : n >= 1 ? 3 : 5; };
    const dev = p.dev_ema20_pct;
    const devTxt = dev == null ? '--' : (dev >= 0 ? '+' : '') + dev.toFixed(2) + '%';
    return `<tr>
      <td><strong>${escHtml(p.pair)}</strong></td>
      <td>${fmt(p.close, pd(p.close))}</td>
      <td>${fmt(p.ema20, pd(p.ema20))} / ${fmt(p.ema60, pd(p.ema60))}</td>
      <td>${fmt(p.hh20, pd(p.hh20))}</td>
      <td class="${gapCls}">${gapTxt}</td>
      <td class="${dev == null ? '' : (dev >= 0 ? 'pos' : 'neg')}">${devTxt}</td>
      <td>${trendTxt} ${badge}</td>
    </tr>`;
  }).join('');

  listEl.innerHTML = `
    <div class="m3-table-wrap">
      <table style="width:100%">
        <thead><tr>
          <th>交易对</th><th>最新收盘</th><th>EMA20 / EMA60</th><th>前 20 根最高价</th><th>距突破</th><th>距 EMA20</th><th>状态</th>
        </tr></thead>
        <tbody>${rowHtml}</tbody>
      </table>
    </div>
    <div class="muted" style="font-size:11px;margin-top:10px">入场规则：${escHtml(d.rule || '')}；数据源 Freqtrade /api/v1/pair_candles（4H，按距突破优先级排序）</div>`;
}

/**
 * 渲染历史入场信号回放表。
 * @param {SignalHistory | null} h
 * @returns {void}
 */
function renderSignalHistory(h) {
  const el = document.getElementById('signal-history');
  if (!el) return;
  const allRows = (h && Array.isArray(h.rows)) ? h.rows : [];
  const filtered = gSigHistTradedOnly ? allRows.filter(r => r.traded) : allRows;
  const visible = gSigHistShowAll ? filtered : filtered.slice(0, 50);
  const meta = h
    ? `<button class="m3-chip ${gSigHistTradedOnly ? 'active' : ''}" onclick="toggleSigHistTraded()">${gSigHistTradedOnly ? '只看已成交 ✓' : '仅看已成交'}</button>
       ${filtered.length > 50 ? `<button class="m3-chip ${gSigHistShowAll ? 'active' : ''}" onclick="toggleSigHistAll()">${gSigHistShowAll ? '收起至 50 条' : `展开全部 ${filtered.length} 条`}</button>` : ''}
       <span class="m3-badge badge-gray">近 ${h.days} 天 ${h.count} 次信号</span>
       <span class="m3-badge ${h.traded_count > 0 ? 'badge-green' : 'badge-yellow'}">成交 ${h.traded_count} 笔</span>`
    : '';
  const head = `<div class="section-title-bar" style="flex-wrap:wrap;gap:8px">
      <div class="section-title"><span class="material-symbols-outlined" style="color:var(--google-yellow)">history</span> 历史信号回放</div>
      <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">${meta}</div>
    </div>`;
  if (!visible.length) {
    const emptyMsg = allRows.length
      ? '当前筛选条件下暂无已成交信号记录'
      : `近 ${h?.days ?? 30} 天没有出现过入场信号 —— 策略一次都没被触发，不是漏单`;
    el.innerHTML = head + `<div class="muted" style="padding:28px;text-align:center">${emptyMsg}</div>`;
    return;
  }
  const pd = v => { const n = Math.abs(Number(v) || 0); return n >= 100 ? 2 : n >= 1 ? 3 : 5; };
  const body = visible.map(r => {
    const t = String(r.ts || '').replace('T', ' ').replace('Z', '');
    return `<tr>
      <td style="font-family:'Roboto Mono',monospace">${escHtml(t)}</td>
      <td><strong>${escHtml(r.pair)}</strong></td>
      <td>${fmt(r.close, pd(r.close))}</td>
      <td>${r.traded ? '<span class="m3-badge badge-green">已成交 #' + escHtml(r.trade_id) + '</span>' : '<span class="m3-badge badge-gray">未成交</span>'}</td>
      <td class="muted" style="font-size:12px">${escHtml(r.reason || '--')}</td>
    </tr>`;
  }).join('');
  el.innerHTML = head + `
    <div class="m3-table-wrap">
      <table style="width:100%">
        <thead><tr><th>信号时间 (UTC)</th><th>交易对</th><th>触发收盘价</th><th>是否成交</th><th>说明</th></tr></thead>
        <tbody>${body}</tbody>
      </table>
    </div>
    <div class="muted" style="font-size:11px;margin-top:10px">${h.engine_start ? '引擎启动：' + escHtml(h.engine_start) + '；' : ''}当前展示 ${visible.length}/${filtered.length} 条；信号取自策略自算 enter_long 列，成交与否按 trades 表开仓时间 ±4H 匹配。</div>`;
}

/**
 * 渲染当前持仓卡片与止损安全垫标尺。
 * @param {TradeRecord[] | undefined} live
 * @param {TradeRecord[] | undefined} db
 * @returns {void}
 */
function renderOpenTrades(live, db) {
  const container = document.getElementById('open-trades-list');
  const trades = Array.isArray(live) && live.length ? live : (Array.isArray(db) ? db : []);
  if (!trades.length) {
    container.innerHTML = `
      <div style="padding:48px;text-align:center">
        <span class="material-symbols-outlined" style="font-size:42px;color:var(--text-tertiary);margin-bottom:10px">task_alt</span>
        <div style="font-family:'Google Sans',sans-serif;font-size:16px;font-weight:600;color:var(--text-secondary)">当前无在持仓位</div>
        <div style="font-size:12px;color:var(--text-tertiary);margin-top:4px">4H 策略正在持续扫描 OKX 25 对现货突破信号</div>
      </div>`;
    return;
  }

  // 顶部持仓概览：总浮动盈亏 / 平均收益率 / 占用保证金
  const totalPnl = trades.reduce((s, t) => s + (t.profit_abs ?? t.unrealized_profit ?? 0), 0);
  const totalStake = trades.reduce((s, t) => s + (parseFloat(String(t.stake_amount ?? '')) || 0), 0);
  const avgPct = trades.reduce((s, t) => s + ((t.profit_ratio ?? (t.profit_pct ? t.profit_pct / 100 : 0)) * 100), 0) / trades.length;
  const maxOpen = parseInt(String(gStatus?.engine?.max_open_trades ?? ''), 10) || 4;
  const statCard = (label, value, tone) => `
    <div class="m3-card" style="padding:14px 16px">
      <div style="font-size:11px;letter-spacing:.4px;text-transform:uppercase;color:var(--text-tertiary);margin-bottom:6px">${label}</div>
      <div style="font-family:'Google Sans',sans-serif;font-size:22px;font-weight:700" class="${tone || ''}">${value}</div>
    </div>`;
  const summaryHtml = `
    <div class="grid g4" style="margin-bottom:16px">
      ${statCard('在持仓位', trades.length + ' / ' + maxOpen + ' 仓', '')}
      ${statCard('总浮动盈亏', gPrivacyMode ? '•••• U' : (totalPnl >= 0 ? '+' : '') + totalPnl.toFixed(4) + ' U', cls(totalPnl))}
      ${statCard('平均收益率', gPrivacyMode ? '••••' : (avgPct >= 0 ? '+' : '') + avgPct.toFixed(2) + '%', cls(avgPct))}
      ${statCard('占用保证金', gPrivacyMode ? '•••• U' : totalStake.toFixed(2) + ' U', '')}
    </div>`;
  container.innerHTML = summaryHtml + trades.map(t => {
    const pnl = t.profit_abs ?? t.unrealized_profit ?? 0;
    const pct = (t.profit_ratio ?? (t.profit_pct ? t.profit_pct / 100 : 0)) * 100;
    const dur = t.open_date ? timeSince(t.open_date) : '--';
    const openRate = parseFloat(String(t.open_rate ?? '')) || 0;
    const currentRate = parseFloat(String(t.current_rate || t.close_rate || (openRate * (1 + pct / 100)))) || openRate;
    const stopLoss = parseFloat(String(t.stop_loss || t.stop_loss_abs || (openRate * 0.97))) || (openRate * 0.97);

    const safeCurrent = currentRate > 0 ? currentRate : (openRate > 0 ? openRate : 1);
    const safeStop = stopLoss > 0 ? stopLoss : (safeCurrent * 0.97);
    const buffer = ((safeCurrent - safeStop) / safeCurrent * 100);
    const bufferPct = isNaN(buffer) ? '0.00' : buffer.toFixed(2);
    const range = Math.max((openRate * 1.05) - safeStop, safeCurrent * 0.01);
    const rawPin = ((safeCurrent - safeStop) / range) * 100;
    const pinPos = isNaN(rawPin) ? 50 : Math.max(5, Math.min(95, rawPin)).toFixed(1);

    return `
      <button type="button" class="open-trade-card clickable-row" onclick="openTradeDetailById('${escHtml(t.trade_id || t.id)}')" title="点击查看在持订单详情报告">
        <div class="open-trade-header">
          <div>
            <div class="open-trade-pair-title">
              <span>${escHtml(t.pair)}</span>
              <span class="m3-badge ${t.is_short ? 'badge-red' : 'badge-green'}">${t.is_short ? '做空 SHORT' : '做多 LONG'}</span>
              <span class="m3-badge badge-gray">已持仓 ${escHtml(dur)}</span>
            </div>
            <div style="font-size:12px;color:var(--text-tertiary);margin-top:4px">
              开仓价: <strong style="color:var(--text-primary)">${fmt(openRate, 6)}</strong> · 最新价: <strong style="color:var(--google-cyan)">${fmt(currentRate, 6)}</strong> · 本金: <strong>${gPrivacyMode ? '•••• USDT' : fmt(t.stake_amount || 4.0, 2) + ' USDT'}</strong>
            </div>
          </div>
          <div style="text-align:right">
            <div style="font-family:'Google Sans',sans-serif;font-size:20px;font-weight:700" class="${cls(pnl)}">${gPrivacyMode ? '•••• U' : (pnl>=0?'+':'')+fmt(pnl, 4)+' U'}</div>
            <div style="font-size:12px;font-weight:600" class="${cls(pct)}">${pct>=0?'+':''}${pct.toFixed(2)}%</div>
          </div>
        </div>

        <!-- 止损安全垫标尺 -->
        <div class="m3-safety-box">
          <div style="display:flex;justify-content:space-between;font-size:11px">
            <span style="color:var(--google-red)">🛑 硬止损线: ${fmt(stopLoss, 6)} (-3.0%)</span>
            <span style="color:var(--google-green)">🛡️ 安全垫距离: +${bufferPct}%</span>
            <span style="color:var(--text-tertiary)">开仓基准: ${fmt(openRate, 6)}</span>
          </div>
          <div class="m3-safety-track">
            <div class="m3-safety-safe-zone"></div>
            <div class="m3-safety-indicator" style="left:${pinPos}%" title="当前标记价格: ${escHtml(currentRate)}"></div>
          </div>
          <div style="display:flex;justify-content:space-between;font-size:11px;color:var(--text-tertiary)">
            <span>触发止损</span>
            <span>开仓线</span>
            <span>当前价格</span>
          </div>
        </div>
      </button>
    `;
  }).join('');
}

//  Render: Calendar Heatmap & Daily Details (Clean Week Structure)
function changeCalMonth(delta) {
  calSelectedDate.setDate(1);
  calSelectedDate.setMonth(calSelectedDate.getMonth() + delta);
  renderCalendarHeatmap(gDaily);
}
function resetCalMonth() {
  calSelectedDate = new Date();
  renderCalendarHeatmap(gDaily);
}

/**
 * 渲染月度收益日历热力图。
 * @param {DailyStat[]} daily
 * @returns {void}
 */
function renderCalendarHeatmap(daily) {
  const container = document.getElementById('calendar-cells');
  const monthLabel = document.getElementById('cal-current-month');
  if (!container) return;

  const y = calSelectedDate.getFullYear();
  const m = calSelectedDate.getMonth();
  monthLabel.textContent = `${y} 年 ${m + 1} 月`;

  const dailyMap = {};
  (daily || []).forEach(d => {
    if (d.day) dailyMap[d.day] = d;
  });

  const firstDay = new Date(y, m, 1);
  const lastDay = new Date(y, m + 1, 0);
  const totalDays = lastDay.getDate();

  // 周一到周日 0~6
  let startCol = firstDay.getDay() - 1;
  if (startCol === -1) startCol = 6;

  // 构建严格的按周划分数组：每周 7 个元素 (null 或 {d, dayStr})
  const weeks = [];
  let currentWeek = [];

  // 前置空白
  for (let i = 0; i < startCol; i++) {
    currentWeek.push(null);
  }

  for (let d = 1; d <= totalDays; d++) {
    const dayStr = `${y}-${String(m + 1).padStart(2, '0')}-${String(d).padStart(2, '0')}`;
    currentWeek.push({ d, dayStr });
    if (currentWeek.length === 7) {
      weeks.push(currentWeek);
      currentWeek = [];
    }
  }

  // 末尾补齐并入栈
  if (currentWeek.length > 0) {
    while (currentWeek.length < 7) {
      currentWeek.push(null);
    }
    weeks.push(currentWeek);
  }

  // 渲染每一周：7 个日期格 + 1 个周汇总格，严格对应 8 列
  let html = '';
  weeks.forEach(week => {
    let weekPnl = 0;
    let weekTrades = 0;
    let weekWins = 0;

    // 渲染 7 天
    week.forEach(dayInfo => {
      if (!dayInfo) {
        html += '<div class="m3-cal-day-cell empty"></div>';
      } else {
        const info = dailyMap[dayInfo.dayStr];
        if (info) {
          const pnl = info.pnl || 0;
          weekPnl += pnl;
          weekTrades += (info.trades || 0);
          weekWins += (info.wins || 0);

          let styleClass = '';
          if (pnl > 0.15) styleClass = 'cal-win-high';
          else if (pnl > 0) styleClass = 'cal-win-low';
          else if (pnl < -0.10) styleClass = 'cal-loss-high';
          else if (pnl < 0) styleClass = 'cal-loss-low';

          const wr = info.win_rate ?? (info.trades > 0 ? (info.wins / info.trades * 100).toFixed(0) : 0);
          html += `
            <button type="button" class="m3-cal-day-cell ${styleClass}" onclick="openDayDrilldown('${escHtml(dayInfo.dayStr)}')" title="点击查看 ${escHtml(dayInfo.dayStr)} 交易下钻明细">
              <div class="m3-cal-date">${dayInfo.d}</div>
              <div style="font-family:'Google Sans',sans-serif;font-size:13px;font-weight:700;text-align:right" class="${cls(pnl)}">${gPrivacyMode ? '••••' : (pnl >= 0 ? '+' : '') + pnl.toFixed(2)}</div>
              <div style="font-size:10px;color:var(--text-tertiary);text-align:right">${info.trades}笔 · ${wr}%胜</div>
            </button>
          `;
        } else {
          html += `
            <button type="button" class="m3-cal-day-cell" onclick="openDayDrilldown('${escHtml(dayInfo.dayStr)}')" title="查看 ${escHtml(dayInfo.dayStr)} 交易明细">
              <div class="m3-cal-date">${dayInfo.d}</div>
              <div style="font-size:10px;color:var(--text-tertiary);text-align:right;margin-top:auto">--</div>
            </button>
          `;
        }
      }
    });

    // 渲染第 8 个 cell：周累计汇总
    const weekWr = weekTrades > 0 ? (weekWins / weekTrades * 100).toFixed(0) : '--';
    const weekPnlStr = gPrivacyMode ? '••••' : (weekPnl > 0 ? '+' : '') + weekPnl.toFixed(2);
    html += `
      <div class="cal-week-total-cell" title="本周累计统计">
        <div class="cal-week-total-label">周汇总</div>
        <div style="font-family:'Google Sans',sans-serif;font-size:13px;font-weight:700;text-align:right" class="${cls(weekPnl)}">
          ${weekPnlStr}
        </div>
        <div style="font-size:10px;color:var(--text-tertiary);text-align:right">${weekTrades}笔 · ${weekWr === '--' ? '--' : weekWr + '%'}</div>
      </div>
    `;
  });

  container.innerHTML = html;
}

/**
 * 渲染日历页与每日收益明细表。
 * @param {DailyStat[]} daily
 * @returns {void}
 */
function renderDailyPage(daily) {
  renderCalendarHeatmap(daily);

  const container = document.getElementById('daily-cal-list');
  if (!daily || !daily.length) {
    container.innerHTML = '<div class="muted" style="padding:32px;text-align:center">暂无交易数据 <span class="material-symbols-outlined" style="font-size:16px;vertical-align:-3px">bar_chart</span></div>';
    return;
  }
  const totTrades = daily.reduce((s,d) => s + (d.trades||0), 0);
  const totVol = daily.reduce((s,d) => s + (d.volume||0), 0);
  const totFees = daily.reduce((s,d) => s + (d.fees||0), 0);
  const totPnl = daily.reduce((s,d) => s + (d.pnl||0), 0);
  const maxDay = daily.reduce((prev, curr) => ((prev.pnl || 0) > (curr.pnl || 0) ? prev : curr), daily[0] || { pnl: 0 });
  const minDay = daily.reduce((prev, curr) => ((prev.pnl || 0) < (curr.pnl || 0) ? prev : curr), daily[0] || { pnl: 0 });

  const summaryHtml = `
    <div class="grid g3" style="margin-bottom:16px">
      <div class="m3-card">
        <div class="stat-lbl">总交易量 (USDT) / 手续费</div>
        <div style="font-family:'Google Sans',sans-serif;font-size:16px;font-weight:600;margin-top:4px">${gPrivacyMode ? '••••' : fmt(totVol, 2) + ' / ' + fmt(totFees, 4) + ' U'}</div>
      </div>
      <div class="m3-card">
        <div class="stat-lbl">累计净盈亏 (USDT) / 笔数</div>
        <div class="stat-val ${cls(totPnl)}" style="font-family:'Google Sans',sans-serif;font-size:16px;font-weight:600;margin-top:4px">${gPrivacyMode ? '•••• U' : (totPnl>=0?'+':'')+fmt(totPnl, 4)+' U'} / ${totTrades} 笔</div>
      </div>
      <div class="m3-card">
        <div class="stat-lbl">最佳单日 / 最差单日</div>
        <div style="font-family:'Google Sans',sans-serif;font-size:16px;font-weight:600;margin-top:4px">
          <span class="pos">${gPrivacyMode ? '••••' : (maxDay.pnl>=0?'+':'')+fmt(maxDay.pnl, 2)}</span> / <span class="${cls(minDay.pnl)}">${gPrivacyMode ? '••••' : (minDay.pnl>=0?'+':'')+fmt(minDay.pnl, 2)+' U'}</span>
        </div>
      </div>
    </div>
  `;

  const rows = [...daily].reverse().map(d => {
    const pnl = d.pnl || 0;
    const cum = d.cum_pnl || 0;
    const wr = d.win_rate ?? (d.trades > 0 ? (d.wins / d.trades * 100) : 0);
    return `<tr class="clickable-row" tabindex="0" onclick="openDayDrilldown('${escHtml(d.day)}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openDayDrilldown('${escHtml(d.day)}');}">
      <td style="font-family:'Google Sans',sans-serif;font-weight:600">${escHtml(d.day)}</td>
      <td><strong>${d.trades}</strong> 笔</td>
      <td><span class="pos">${d.wins || 0}</span> / <span class="neg">${d.losses || 0}</span></td>
      <td class="${wr>=50?'pos':'neg'}"><strong>${typeof wr === 'number' ? wr.toFixed(1) : wr}%</strong></td>
      <td>${gPrivacyMode ? '••••' : fmt(d.volume, 2) + ' U'}</td>
      <td class="muted">${gPrivacyMode ? '••••' : fmt(d.fees, 4) + ' U'}</td>
      <td class="${cls(pnl)}" style="font-family:'Google Sans',sans-serif;font-weight:700">${gPrivacyMode ? '••••' : (pnl>=0?'+':'')+fmt(pnl, 4)+' U'}</td>
      <td class="${cls(cum)}" style="font-family:'Google Sans',sans-serif;font-weight:700">${gPrivacyMode ? '••••' : (cum>=0?'+':'')+fmt(cum, 4)+' U'}</td>
    </tr>`;
  }).join('');

  container.innerHTML = summaryHtml + `
    <table>
      <thead>
        <tr>
          <th>日期 (点击下钻)</th><th>成交数</th><th>胜 / 负</th><th>日胜率</th>
          <th>交易量 (USDT)</th><th>手续费</th><th>当日净盈亏</th><th>累计净盈亏</th>
        </tr>
      </thead>
      <tbody>${rows}</tbody>
    </table>
  `;
}

//  Render: History Table with Filter & Pagination
/**
 * 渲染历史成交明细表。
 * @param {TradeRecord[]} trades
 * @param {boolean} [resetPage]
 * @returns {void}
 */
function renderHistory(trades, resetPage = false) {
  // 保持按平仓时间降序排序：最新交易永远置顶
  gHistory = (trades || []).slice().sort((a, b) => (b.close_date || '').localeCompare(a.close_date || ''));
  if (resetPage) histPage = 1;
  applyHistoryFilter();
}

function onHistoryFilterChange() {
  histPage = 1;
  applyHistoryFilter();
}

function applyHistoryFilter() {
  const q = (/** @type {HTMLInputElement | null} */ (document.getElementById('hist-search'))?.value || '').toLowerCase().trim();
  const resFilter = /** @type {HTMLSelectElement | null} */ (document.getElementById('hist-filter-res'))?.value || 'all';
  const reasonFilter = /** @type {HTMLSelectElement | null} */ (document.getElementById('hist-filter-reason'))?.value || 'all';

  let filtered = gHistory.filter(t => {
    if (q) {
      const matchPair = (t.pair || '').toLowerCase().includes(q);
      const matchId = String(t.id || '').toLowerCase().includes(q);
      const matchReason = (t.exit_reason || '').toLowerCase().includes(q);
      if (!matchPair && !matchId && !matchReason) return false;
    }
    const pnl = t.close_profit_abs ?? t.profit_abs ?? 0;
    if (resFilter === 'win' && pnl <= 0) return false;
    if (resFilter === 'loss' && pnl >= 0) return false;
    if (reasonFilter !== 'all') {
      const r = (t.exit_reason || '').toLowerCase();
      if (!r.includes(reasonFilter)) return false;
    }
    return true;
  });

  const total = filtered.length;
  const countEl = document.getElementById('hist-count');
  if (countEl) countEl.textContent = total + ' 条';

  const maxPage = Math.max(1, Math.ceil(total / HIST_PAGE_SIZE));
  if (histPage > maxPage) histPage = maxPage;
  const pageInfo = document.getElementById('hist-page-info');
  if (pageInfo) pageInfo.textContent = `第 ${histPage} / ${maxPage} 页 (共 ${total} 笔交易)`;
  const btnPrev = /** @type {HTMLButtonElement | null} */ (document.getElementById('hist-btn-prev'));
  if (btnPrev) btnPrev.disabled = (histPage <= 1);
  const btnNext = /** @type {HTMLButtonElement | null} */ (document.getElementById('hist-btn-next'));
  if (btnNext) btnNext.disabled = (histPage >= maxPage);

  const start = (histPage - 1) * HIST_PAGE_SIZE;
  const paged = filtered.slice(start, start + HIST_PAGE_SIZE);

  const tbody = document.getElementById('history-tbody');
  if (!tbody) return;

  if (!paged.length) {
    tbody.innerHTML = `<tr><td colspan="11" class="muted" style="padding:48px;text-align:center">
      <div style="font-size:15px;font-weight:600;color:var(--text-secondary)">当前视图暂无历史成交订单 <span class="material-symbols-outlined" style="font-size:16px;vertical-align:-3px">history</span></div>
      <div style="font-size:12px;color:var(--text-tertiary);margin-top:4px">${gIsMock ? '回测筛选范围内无数据' : '实盘监控已开启，新订单平仓后将自动在此呈现'}</div>
    </td></tr>`;
    return;
  }

  tbody.innerHTML = paged.map(t => {
    const pnl = t.close_profit_abs ?? t.profit_abs ?? 0;
    const pct = (t.close_profit ?? 0) * 100;
    const fees = ((t.fee_open || 0) + (t.fee_close || 0));
    const reason = t.exit_reason || '--';
    const rClass = reason.includes('stop') ? 'badge-red' : reason.includes('roi') ? 'badge-green' : reason.includes('trailing') ? 'badge-blue' : 'badge-gray';
    return `<tr class="clickable-row" tabindex="0" onclick="openTradeDetailById('${escHtml(t.id)}')" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openTradeDetailById('${escHtml(t.id)}');}">
      <td class="muted">${escHtml(t.id)}</td>
      <td class="mono"><strong>${escHtml(t.pair)}</strong></td>
      <td class="muted">${escHtml(dt(t.open_date))}</td>
      <td class="muted">${escHtml(dt(t.close_date))}</td>
      <td>${fmt(t.open_rate, 6)}</td>
      <td>${fmt(t.close_rate, 6)}</td>
      <td class="muted">${fmt(t.amount, 4)}</td>
      <td class="${cls(pct)}"><strong>${pct>=0?'+':''}${pct.toFixed(2)}%</strong></td>
      <td class="${cls(pnl)}"><strong>${gPrivacyMode ? '••••' : (pnl>=0?'+':'')+fmt(pnl, 4)}</strong></td>
      <td class="muted">${gPrivacyMode ? '••••' : fmt(fees, 4)}</td>
      <td><span class="m3-badge ${rClass}">${escHtml(reason)}</span></td>
    </tr>`;
  }).join('');
}

function prevHistPage() {
  if (histPage > 1) { histPage--; applyHistoryFilter(); }
}
function nextHistPage() {
  histPage++; applyHistoryFilter();
}

//  Render: Pairs Ranking & Doughnut Chart (Safe Guard)
/**
 * 渲染标的表现榜单与环形占比图。
 * @param {PairStat[]} pairs
 * @returns {void}
 */
function renderPairs(pairs) {
  const dBadge = document.getElementById('doughnut-badge');
  if (!pairs || !pairs.length) {
    destroyChart('pairs-doughnut');
    if (dBadge) { dBadge.textContent = '利润占比'; dBadge.className = 'm3-badge badge-blue'; }
    const noData = '<div class="muted" style="padding:24px;text-align:center">暂无标的数据 <span class="material-symbols-outlined" style="font-size:16px;vertical-align:-3px">bar_chart</span></div>';
    const pList = document.getElementById('pairs-profit-list'); if (pList) pList.innerHTML = noData;
    const wrList = document.getElementById('pairs-wr-list'); if (wrList) wrList.innerHTML = noData;
    const topList = document.getElementById('top-pairs-list'); if (topList) topList.innerHTML = noData;
    const tbody = document.getElementById('pairs-tbody'); if (tbody) tbody.innerHTML = '<tr><td colspan="8" class="muted" style="padding:24px;text-align:center">暂无标的数据 <span class="material-symbols-outlined" style="font-size:16px;vertical-align:-3px">bar_chart</span></td></tr>';
    return;
  }
  const maxPnl = Math.max(...pairs.map(p => Math.abs(p.pnl || 0)), 0.0001);

  // Doughnut Chart of Profit Breakdown (Safe Guard against all zeros)
  destroyChart('pairs-doughnut');
  const dLabels = pairs.map(p => p.pair);
  let dData = pairs.map(p => Math.max(0, p.pnl || 0));
  const totPos = dData.reduce((a,b)=>a+b, 0);
  if (totPos === 0) {
    // 降级为各标的成交量占比（全为0时安全兜底为1，防Chart.js内部NaN）
    dData = pairs.map(p => (p.volume && p.volume > 0) ? p.volume : 1);
    if (dBadge) { dBadge.textContent = '成交量占比'; dBadge.className = 'm3-badge badge-yellow'; }
  } else {
    if (dBadge) { dBadge.textContent = '利润占比'; dBadge.className = 'm3-badge badge-blue'; }
  }
  const th = getChartTheme();
  const baseOpts = getChartDefaults(th);
  const googlePalette = th.palette;
  const ctxD = /** @type {HTMLCanvasElement | null} */ (document.getElementById('chart-pairs-doughnut'))?.getContext('2d');
  if (!ctxD) return;
  chartInstances['pairs-doughnut'] = new Chart(ctxD, {
    type: 'doughnut',
    data: {
      labels: dLabels,
      datasets: [{
        data: dData,
        backgroundColor: googlePalette.slice(0, pairs.length),
        borderColor: th.surface,
        borderWidth: 2
      }]
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { position: 'bottom', labels: { color: th.textSecondary, font: { family: 'Roboto Mono', size: 11 }, boxWidth: 12 } },
        tooltip: {
          ...baseOpts.plugins.tooltip,
          callbacks: { label: c => ' ' + c.label + ': ' + (gPrivacyMode ? '••••' : (c.raw>=0?'+':'') + c.raw.toFixed(4) + (totPos===0?' U(成交量)':' U')) }
        }
      },
      cutout: '65%'
    }
  });

  const sorted = [...pairs].sort((a, b) => (b.pnl||0) - (a.pnl||0));
  document.getElementById('pairs-profit-list').innerHTML = sorted.map((p, i) => {
    const pnl = p.pnl || 0;
    const barW = (Math.abs(pnl) / maxPnl * 100).toFixed(1);
    const rClass = i === 0 ? 'rank-1' : i === 1 ? 'rank-2' : i === 2 ? 'rank-3' : 'rank-n';
    return `<div class="rank-row">
      <div class="rank-circle ${rClass}">${i+1}</div>
      <div class="rank-name">${p.pair}</div>
      <div class="rank-bar-bg"><div class="rank-bar-val ${pnl<0?'rank-bar-neg':''}" style="width:${barW}%"></div></div>
      <div class="rank-amt ${cls(pnl)}">${gPrivacyMode ? '•••• U' : (pnl>=0?'+':'')+pnl.toFixed(3)+' U'}</div>
    </div>`;
  }).join('');

  // WR ranking (胜率相同时按净利润二级排序稳定防跳动)
  let wrSorted = [...pairs].filter(p => p.trades >= 3);
  const hasMinTrades = wrSorted.length > 0;
  if (!hasMinTrades) {
    wrSorted = [...pairs].filter(p => p.trades > 0);
  }
  wrSorted.sort((a, b) => {
    const wrDiff = (b.win_rate || 0) - (a.win_rate || 0);
    if (Math.abs(wrDiff) > 0.01) return wrDiff;
    return (b.pnl || 0) - (a.pnl || 0);
  });
  const wrListEl = document.getElementById('pairs-wr-list');
  if (wrListEl) {
    if (!wrSorted.length) {
      wrListEl.innerHTML = '<div class="muted" style="padding:16px;text-align:center">暂无满足样本的成交标的 <span class="material-symbols-outlined" style="font-size:16px;vertical-align:-3px">bar_chart</span></div>';
    } else {
      wrListEl.innerHTML = wrSorted.map((p, i) => {
        const wr = p.win_rate || 0;
        const rClass = i === 0 ? 'rank-1' : i === 1 ? 'rank-2' : i === 2 ? 'rank-3' : 'rank-n';
        return `<div class="rank-row">
          <div class="rank-circle ${rClass}">${i+1}</div>
          <div class="rank-name">${p.pair}</div>
          <div class="rank-bar-bg"><div class="rank-bar-val" style="width:${wr.toFixed(1)}%"></div></div>
          <div class="rank-amt ${wr>=50?'pos':(wr===0?'zero':'neg')}">${wr.toFixed(1)}% <span style="font-size:10px;color:var(--text-tertiary)">(${p.trades}笔)</span></div>
        </div>`;
      }).join('');
    }
  }

  document.getElementById('top-pairs-list').innerHTML = sorted.slice(0, 5).map((p, i) => {
    const pnl = p.pnl || 0;
    const wr = p.win_rate || 0;
    return `<div class="rank-row">
      <div class="rank-circle ${['rank-1','rank-2','rank-3','rank-n','rank-n'][i]}">${i+1}</div>
      <div class="rank-name">${p.pair}</div>
      <div class="rank-bar-bg"><div class="rank-bar-val ${pnl<0?'rank-bar-neg':''}" style="width:${(Math.abs(pnl)/maxPnl*100).toFixed(1)}%"></div></div>
      <div style="text-align:right">
        <div class="rank-amt ${cls(pnl)}">${gPrivacyMode ? '••••' : (pnl>=0?'+':'')+pnl.toFixed(3)+' U'}</div>
        <div style="font-size:11px;color:var(--text-tertiary)">${wr}% 胜 (${p.trades}笔)</div>
      </div>
    </div>`;
  }).join('');

  // Matrix Table (附 data-value 支持原生数值/Intl.Collator 排序)
  const pairsTbody = document.getElementById('pairs-tbody');
  pairsTbody.innerHTML = pairs.map(p => {
    const wr = p.win_rate || 0;
    const pnl = p.pnl || 0;
    return `<tr>
      <td class="mono" data-value="${escHtml(p.pair)}"><strong>${escHtml(p.pair)}</strong></td>
      <td data-value="${Number(p.trades || 0)}"><strong>${p.trades}</strong> 笔</td>
      <td data-value="${Number(wr)}">${p.wins} 胜 <span class="m3-badge ${wr>=50?'badge-green':'badge-red'}">${wr}%</span></td>
      <td class="${cls(pnl)}" data-value="${Number(pnl)}"><strong>${gPrivacyMode ? '••••' : (pnl>=0?'+':'')+fmt(pnl, 4)}</strong></td>
      <td data-value="${Number(p.volume || 0)}">${gPrivacyMode ? '••••' : fmt(p.volume, 2) + ' U'}</td>
      <td class="${cls(p.avg_pct)}" data-value="${Number(p.avg_pct || 0)}">${p.avg_pct>=0?'+':''}${(p.avg_pct||0).toFixed(2)}%</td>
      <td class="pos" data-value="${Number(p.best_pct || 0)}">+${(p.best_pct||0).toFixed(2)}%</td>
      <td class="neg" data-value="${Number(p.worst_pct || 0)}">${(p.worst_pct||0).toFixed(2)}%</td>
    </tr>`;
  }).join('');
  // 数据刷新时若已有激活排序列，重新应用同步排序；否则清除旧 aria-sort 标记
  const activeSortTh = /** @type {HTMLTableCellElement | null} */ (document.querySelector('#pairs-table thead th[aria-sort]'));
  if (activeSortTh) {
    const dir = activeSortTh.getAttribute('aria-sort');
    const idx = activeSortTh.cellIndex;
    const type = activeSortTh.dataset.type || 'string';
    applyTableSort(/** @type {HTMLTableElement | null} */ (document.getElementById('pairs-table')), idx, type, dir, false);
  }
}

const _tableCollator = new Intl.Collator(undefined, { numeric: true, sensitivity: 'base' });
/**
 * 对表格体执行客户端多类型排序。
 * @param {HTMLTableElement | null} table
 * @param {number} colIndex
 * @param {string} type
 * @param {string | null} direction
 * @param {boolean} [announce]
 * @returns {void}
 */
function applyTableSort(table, colIndex, type, direction, announce = true) {
  if (!table || !table.tBodies[0]) return;
  const tbody = table.tBodies[0];
  const rows = [...tbody.rows];
  if (rows.length <= 1) return;
  const factor = direction === 'ascending' ? 1 : -1;
  const keyed = rows.map(row => {
    const cell = row.cells[colIndex];
    const raw = cell?.dataset?.value ?? cell?.textContent?.trim() ?? '';
    return { row, val: type === 'number' ? parseFloat(raw) || 0 : raw };
  });
  keyed.sort((a, b) => factor * (type === 'number' ? (Number(a.val) - Number(b.val)) : _tableCollator.compare(String(a.val), String(b.val))));
  /**
   * @param {HTMLElement} parent
   * @param {HTMLTableRowElement} node
   */
  const moveNode = (parent, node) => {
    if (typeof parent.moveBefore === 'function') parent.moveBefore(node, null);
    else parent.appendChild(node);
  };
  const apply = () => { for (const item of keyed) moveNode(tbody, item.row); };
  const reduceMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)')?.matches;
  if (typeof table.startViewTransition === 'function' && !reduceMotion && keyed.length <= 60) {
    table.startViewTransition(apply);
  } else {
    apply();
  }
  if (announce) {
    const st = document.getElementById('pairs-sort-status');
    const th = table.tHead?.rows[0]?.cells[colIndex];
    if (st && th) st.textContent = `已按${th.textContent.trim()}${direction === 'ascending' ? '升序' : '降序'}排列，共 ${rows.length} 行`;
  }
}

/**
 * 表头按钮触发列排序。
 * @param {HTMLElement} btn
 * @param {string} tableId
 * @returns {void}
 */
function sortTableCol(btn, tableId) {
  const table = /** @type {HTMLTableElement | null} */ (document.getElementById(tableId));
  const th = btn.closest('th');
  if (!table || !th) return;
  const nextDir = th.getAttribute('aria-sort') === 'ascending' ? 'descending' : 'ascending';
  for (const h of table.tHead.rows[0].cells) h.removeAttribute('aria-sort');
  th.setAttribute('aria-sort', nextDir);
  applyTableSort(table, th.cellIndex, th.dataset.type || 'string', nextDir, true);
}

