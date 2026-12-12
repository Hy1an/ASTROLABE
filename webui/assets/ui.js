// @ts-check
//  Dialogs: Native Top-Layer <dialog> + Exit & Light-Dismiss Fallbacks
/** @type {boolean | undefined} */
let _supportsDisplayTransition;
function canTransitionDisplay() {
  if (_supportsDisplayTransition !== undefined) return _supportsDisplayTransition;
  if (!window.CSS?.supports?.('transition-behavior', 'allow-discrete') || !document.body) {
    return false;
  }
  const probe = document.createElement('div');
  probe.style.cssText = 'transition: display 1s allow-discrete !important; display: block;';
  document.body.appendChild(probe);
  getComputedStyle(probe).display;
  probe.style.display = 'none';
  _supportsDisplayTransition = getComputedStyle(probe).display === 'block';
  probe.remove();
  return _supportsDisplayTransition;
}
function supportsTopLayerExit() {
  return window.CSS?.supports?.('overlay', 'auto') && canTransitionDisplay();
}
/**
 * 关闭顶层原生 <dialog>（兼容不支持离散属性过渡的浏览器）。
 * @param {HTMLDialogElement | null} dialog
 * @returns {Promise<void>}
 */
async function closeTopLayer(dialog) {
  if (!dialog || !dialog.open) return;
  if (!supportsTopLayerExit()) {
    dialog.setAttribute('data-closing', '');
    const animations = dialog.getAnimations({ subtree: true });
    if (animations.length > 0) {
      await Promise.race([
        Promise.allSettled(animations.map(a => a.finished)),
        new Promise(r => setTimeout(r, 400)),
      ]);
    }
    if (!dialog.hasAttribute('data-closing')) return;
    dialog.removeAttribute('data-closing');
  }
  if (dialog.open) dialog.close();
}

// 初始化所有 <dialog> 的取消动画拦截、returnValue 重置以及 Safari closedby 回退
(function initNativeDialogs() {
  /** @type {NodeListOf<HTMLDialogElement>} */
  const dialogs = document.querySelectorAll('dialog.m3-dialog');
  /**
   * @param {PointerEvent} e
   * @param {HTMLDialogElement} dialog
   * @returns {boolean}
   */
  const outside = (e, dialog) => {
    const r = dialog.getBoundingClientRect();
    return e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom;
  };
  dialogs.forEach(dialog => {
    dialog.addEventListener('cancel', (event) => {
      event.preventDefault();
      closeTopLayer(dialog);
    });
    dialog.addEventListener('close', () => {
      dialog.returnValue = '';
      dialog.removeAttribute('data-closing');
      if (dialog.id === 'dialog-day-drilldown') currentDrilldownDay = null;
      if (dialog.id === 'dialog-trade-detail') currentDetailTradeId = null;
    });
    if (!('closedBy' in HTMLDialogElement.prototype) && dialog.getAttribute('closedby') === 'any') {
      let pressedOutside = false;
      dialog.addEventListener('pointerdown', (e) => { pressedOutside = outside(e, dialog); });
      dialog.addEventListener('pointerup', (e) => {
        if (pressedOutside && outside(e, dialog)) closeTopLayer(dialog);
      });
    }
  });
})();

/**
 * 打开指定 ID 的原生模态框。
 * @param {string} id
 * @returns {void}
 */
function openModalDialog(id) {
  const d = /** @type {HTMLDialogElement | null} */ (document.getElementById(id));
  if (!d) return;
  d.removeAttribute('data-closing');
  if (!d.open) d.showModal();
}

/**
 * 打开单日交易下钻模态框。
 * @param {string} dayStr
 * @returns {void}
 */
function openDayDrilldown(dayStr) {
  currentDrilldownDay = dayStr;
  const title = document.getElementById('drilldown-title');
  const body = document.getElementById('drilldown-body');

  title.textContent = `${dayStr} 交易与执行下钻`;
  const dayTrades = gHistory.filter(t => (t.close_date || '').startsWith(dayStr));
  const dayStats = gDaily.find(d => d.day === dayStr);

  const totPnl = dayStats ? (dayStats.pnl || 0) : dayTrades.reduce((s,t)=>s+(t.close_profit_abs ?? t.profit_abs ?? 0), 0);
  const totalCount = dayStats ? (dayStats.trades || 0) : dayTrades.length;
  const winCount = dayStats ? (dayStats.wins || 0) : dayTrades.filter(t => (t.close_profit_abs ?? t.profit_abs ?? 0) > 0).length;
  const wr = totalCount > 0 ? (winCount / totalCount * 100).toFixed(1) : '--';

  let html = `
    <div class="grid g3" style="margin-bottom:16px">
      <div style="background:var(--md-sys-color-surface-container-high);padding:12px;border-radius:var(--radius-md)">
        <div style="font-size:11px;color:var(--text-tertiary)">当日净收益</div>
        <div style="font-family:'Google Sans',sans-serif;font-size:18px;font-weight:700" class="${cls(totPnl)}">${gPrivacyMode ? '•••• U' : (totPnl>=0?'+':'')+totPnl.toFixed(4)+' U'}</div>
      </div>
      <div style="background:var(--md-sys-color-surface-container-high);padding:12px;border-radius:var(--radius-md)">
        <div style="font-size:11px;color:var(--text-tertiary)">成交笔数</div>
        <div style="font-family:'Google Sans',sans-serif;font-size:18px;font-weight:700">${totalCount} 笔</div>
      </div>
      <div style="background:var(--md-sys-color-surface-container-high);padding:12px;border-radius:var(--radius-md)">
        <div style="font-size:11px;color:var(--text-tertiary)">当日胜率</div>
        <div style="font-family:'Google Sans',sans-serif;font-size:18px;font-weight:700" class="${parseFloat(wr)>=50?'pos':(wr==='--'?'zero':'neg')}">${wr}%</div>
      </div>
    </div>
  `;

  if (dayTrades.length === 0) {
    if (dayStats && dayStats.trades > 0) {
      html += `<div class="muted" style="padding:28px;text-align:center;line-height:1.8">
        <div>当日汇总记录显示有 <strong>${dayStats.trades}</strong> 笔成交，但由于当前视图仅加载了近 <strong>${gDays}</strong> 天明细。</div>
        <div style="margin-top:12px">
          <button type="button" class="m3-chip active" onclick="loadMoreDaysAndDrilldown('${escHtml(dayStr)}', 90)">
            <span class="material-symbols-outlined" aria-hidden="true">history</span> 立即扩展载入近 90 天完整明细
          </button>
        </div>
      </div>`;
    } else {
      html += '<div class="muted" style="padding:24px;text-align:center">当日无闭仓成交记录 ☕</div>';
    }
  } else {
    html += `
      <div class="m3-table-wrap" tabindex="0" role="region" aria-label="当日交易下钻表">
        <table>
          <thead>
            <tr><th scope="col">标的</th><th scope="col">平仓时间</th><th scope="col">开仓价/平仓价</th><th scope="col">收益率%</th><th scope="col">净盈亏</th><th scope="col">原因</th></tr>
          </thead>
          <tbody>
            ${dayTrades.map(t => {
              const p = t.close_profit_abs ?? t.profit_abs ?? 0;
              const pct = (t.close_profit ?? 0) * 100;
              return `<tr class="clickable-row" onclick="openTradeDetailById('${escHtml(t.id)}')">
                <td class="mono"><strong>${escHtml(t.pair)}</strong></td>
                <td class="muted">${escHtml(dt(t.close_date))}</td>
                <td>${fmt(t.open_rate,4)} → ${fmt(t.close_rate,4)}</td>
                <td class="${cls(pct)}"><strong>${pct>=0?'+':''}${pct.toFixed(2)}%</strong></td>
                <td class="${cls(p)}"><strong>${gPrivacyMode ? '••••' : (p>=0?'+':'')+fmt(p,4)}</strong></td>
                <td><span class="m3-badge badge-gray">${escHtml(t.exit_reason || '--')}</span></td>
              </tr>`;
            }).join('')}
          </tbody>
        </table>
      </div>
    `;
  }

  body.innerHTML = html;
  openModalDialog('dialog-day-drilldown');
}

async function loadMoreDaysAndDrilldown(dayStr, d = 90) {
  setDays(d);
  showSnackbar(`正在载入近 ${d} 天明细并重新下钻...`, 'history');
  await refresh();
  openDayDrilldown(dayStr);
}

function closeDayDrilldown() {
  currentDrilldownDay = null;
  closeTopLayer(/** @type {HTMLDialogElement | null} */ (document.getElementById('dialog-day-drilldown')));
}

/**
 * 按订单 ID 打开交易详情弹窗。
 * @param {string | number} tradeId
 * @returns {void}
 */
function openTradeDetailById(tradeId) {
  currentDetailTradeId = tradeId;
  // 类型安全查找：优先历史记录，次级持仓记录
  let t = gHistory.find(x => String(x.id) === String(tradeId));
  if (!t && gOpenData) {
    const liveList = gOpenData.live || [];
    const dbList = gOpenData.db || [];
    t = liveList.find(x => String(x.trade_id || x.id) === String(tradeId)) ||
        dbList.find(x => String(x.id) === String(tradeId));
  }
  if (!t) {
    showSnackbar('未检索到该订单详情', 'info');
    return;
  }
  const title = document.getElementById('trade-detail-title');
  const body = document.getElementById('trade-detail-body');

  const tid = t.trade_id || t.id;
  title.textContent = `订单 #${tid} · ${t.pair}`;
  const pnl = t.close_profit_abs ?? t.profit_abs ?? t.unrealized_profit ?? 0;
  const pct = (t.close_profit ?? (t.profit_ratio ? t.profit_ratio : (t.profit_pct ? t.profit_pct / 100 : 0))) * 100;
  const fees = ((t.fee_open || 0) + (t.fee_close || 0));
  const isHolding = !t.close_date;

  body.innerHTML = `
    <div style="background:var(--md-sys-color-surface-container-high);padding:16px;border-radius:var(--radius-md);margin-bottom:14px;display:flex;justify-content:space-between;align-items:center">
      <div>
        <div style="font-family:'Roboto Mono',monospace;font-size:18px;font-weight:700;color:var(--google-blue)">${escHtml(t.pair)}</div>
        <div style="font-size:12px;color:var(--text-tertiary);margin-top:2px">
          状态: <span class="m3-badge ${isHolding ? 'badge-yellow' : 'badge-blue'}">${isHolding ? '在持中 (HOLDING)' : escHtml(t.exit_reason || '已平仓')}</span>
        </div>
      </div>
      <div style="text-align:right">
        <div style="font-family:'Google Sans',sans-serif;font-size:22px;font-weight:700" class="${cls(pnl)}">${gPrivacyMode ? '•••• U' : (pnl>=0?'+':'')+fmt(pnl,4)+' U'}${isHolding ? ' (浮动)' : ''}</div>
        <div style="font-size:13px;font-weight:600" class="${cls(pct)}">${pct>=0?'+':''}${pct.toFixed(2)}%</div>
      </div>
    </div>
    <div class="m3-stat-row"><span class="stat-lbl">开仓时间</span><span class="stat-val">${escHtml(dt(t.open_date, true))}</span></div>
    <div class="m3-stat-row"><span class="stat-lbl">${isHolding ? '当前持仓时长' : '平仓时间'}</span><span class="stat-val">${escHtml(isHolding ? timeSince(t.open_date) : dt(t.close_date, true))}</span></div>
    <div class="m3-stat-row"><span class="stat-lbl">开仓价格</span><span class="stat-val mono">${fmt(t.open_rate, 6)} USDT</span></div>
    <div class="m3-stat-row"><span class="stat-lbl">${isHolding ? '当前最新价格' : '平仓价格'}</span><span class="stat-val mono">${fmt(t.current_rate || t.close_rate, 6)} USDT</span></div>
    <div class="m3-stat-row"><span class="stat-lbl">成交数量</span><span class="stat-val">${fmt(t.amount, 6)}</span></div>
    <div class="m3-stat-row"><span class="stat-lbl">保证金占用 (Stake)</span><span class="stat-val">${gPrivacyMode ? '•••• USDT' : fmt(t.stake_amount || 4.0, 2) + ' USDT'}</span></div>
    <div class="m3-stat-row"><span class="stat-lbl">单边手续费合计</span><span class="stat-val">${gPrivacyMode ? '•••• USDT' : fmt(fees, 4) + ' USDT'}</span></div>
    <div class="m3-stat-row"><span class="stat-lbl">方向模式</span><span class="stat-val">${t.is_short ? '做空 (SHORT)' : '做多 (LONG)'}</span></div>
  `;
  openModalDialog('dialog-trade-detail');
}

function closeTradeDetail() {
  currentDetailTradeId = null;
  closeTopLayer(/** @type {HTMLDialogElement | null} */ (document.getElementById('dialog-trade-detail')));
}

function openShortcutsDialog() {
  openModalDialog('dialog-shortcuts');
}
function closeShortcutsDialog() {
  closeTopLayer(/** @type {HTMLDialogElement | null} */ (document.getElementById('dialog-shortcuts')));
}

function closeAllOpenDialogs() {
  /** @type {NodeListOf<HTMLDialogElement>} */ (document.querySelectorAll('dialog.m3-dialog[open]')).forEach(d => closeTopLayer(d));
}

//  Keyboard Shortcuts Listener (Protected against Ctrl/Meta & Input Conflict)
window.addEventListener('keydown', (e) => {
  const targetEl = e.target instanceof HTMLElement ? e.target : null;
  const isInput = !!targetEl && (['INPUT', 'SELECT', 'TEXTAREA'].includes(targetEl.tagName) || targetEl.isContentEditable);
  const key = e.key.toUpperCase();

  // ESC 键对打开中的模态框由原生 <dialog> cancel 事件动画关闭；处于输入框时解除焦点
  if (key === 'ESCAPE') {
    if (isInput && targetEl) targetEl.blur();
    return;
  }

  // 有模态框打开时不响应单键全局导航快捷键，防止误切页面
  if (document.querySelector('dialog.m3-dialog[open]')) return;
  if (isInput) return;
  if (e.ctrlKey || e.metaKey || e.altKey) return;

  if (key === 'P') {
    togglePrivacyMode();
  } else if (key === 'R') {
    refresh();
  } else if (key === 'M') {
    toggleMode();
  } else if (key === 'F') {
    toggleFullscreen();
  } else if (e.key === '?' || (e.shiftKey && e.key === '/')) {
    openShortcutsDialog();
  } else if (e.key >= '1' && e.key <= '9') {
    closeAllOpenDialogs();
    const idx = parseInt(e.key, 10) - 1;
    if (idx < PAGE_IDS.length) {
      const navs = document.querySelectorAll('.m3-nav-pill');
      if (navs[idx]) showPage(PAGE_IDS[idx], navs[idx]);
    }
  } else if (e.key === '0') {
    closeAllOpenDialogs();
    const navs = document.querySelectorAll('.m3-nav-pill');
    if (navs[9]) showPage(PAGE_IDS[9], navs[9]);
  } else if (e.key === '-') {
    closeAllOpenDialogs();
    const navs = document.querySelectorAll('.m3-nav-pill');
    if (navs[10]) showPage(PAGE_IDS[10], navs[10]);
  } else if (e.key === '=') {
    closeAllOpenDialogs();
    const navs = document.querySelectorAll('.m3-nav-pill');
    if (navs[11]) showPage(PAGE_IDS[11], navs[11]);
  }
});

function animateValue(id, start, end, duration=450) {
  const obj = document.getElementById(id);
  if (!obj) return;
  if (obj._animId) {
    cancelAnimationFrame(obj._animId);
    obj._animId = null;
  }
  if (gPrivacyMode) {
    obj.textContent = '•••• U';
    return;
  }
  const s = isNaN(start) ? 0 : start;
  const e = isNaN(end) ? 0 : end;
  const startTimestamp = performance.now();
  function step(timestamp) {
    if (gPrivacyMode) {
      obj.textContent = '•••• U';
      obj._animId = null;
      return;
    }
    const progress = Math.min((timestamp - startTimestamp) / duration, 1);
    let cur = s + progress * (e - s);
    if (Math.abs(cur) < 0.00005) cur = 0;
    const val = cur.toFixed(4);
    obj.textContent = (cur > 0 ? '+' : '') + val + ' U';
    if (progress < 1) {
      obj._animId = window.requestAnimationFrame(step);
    } else {
      obj._animId = null;
    }
  }
  obj._animId = window.requestAnimationFrame(step);
}

/**
 * 格式化数字（对微单价币种自动扩展小数位）。
 * @param {number | string | null | undefined} v
 * @param {number} [dec]
 * @returns {string}
 */
function fmt(v, dec=4) {
  if (v == null || v === '') return '--';
  const n = parseFloat(String(v));
  if (isNaN(n)) return '--';
  // 微单价币种智能扩展小数位，防止 PEPE / DOGE 等显示为 0.0000
  if (Math.abs(n) > 0 && Math.abs(n) < 0.001) {
    return n.toFixed(Math.min(8, Math.max(dec, 6)));
  }
  return n.toFixed(dec);
}
/**
 * HTML 特殊字符转义。
 * @param {unknown} s
 * @returns {string}
 */
function escHtml(s) {
  if (s == null) return '';
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}
/**
 * 按 UTC 解析日期字符串或 Date 对象。
 * @param {string | Date | null | undefined} s
 * @returns {Date | null}
 */
function parseUTCDate(s) {
  if (!s) return null;
  if (s instanceof Date) return isNaN(s.getTime()) ? null : s;
  const str = String(s).trim();
  const clean = str.includes('T') ? str : str.replace(' ', 'T');
  const hasTz = clean.endsWith('Z') || clean.includes('+') || (clean.length > 19 && clean.charAt(19) === '-');
  const d = new Date(clean + (hasTz ? '' : 'Z'));
  return isNaN(d.getTime()) ? null : d;
}

/**
 * 根据正负返回语义 CSS 类名。
 * @param {number | string | null | undefined} v
 * @returns {'zero' | 'pos' | 'neg'}
 */
function cls(v) {
  const n = parseFloat(String(v));
  if (isNaN(n) || Math.abs(n) < 0.000001) return 'zero';
  return n > 0 ? 'pos' : 'neg';
}

/**
 * 格式化时间展示。
 * @param {string | Date | null | undefined} s
 * @param {boolean} [withYear]
 * @returns {string}
 */
function dt(s, withYear = false) {
  if (!s) return '--';
  const d = parseUTCDate(s);
  if (!d) return String(s);
  /** @type {Intl.DateTimeFormatOptions} */
  const opts = { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' };
  if (withYear) opts.year = 'numeric';
  return d.toLocaleString('zh-CN', opts);
}

function mdParse(text) {
  if (!text) return '';
  let raw = String(text)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;');

  // 先提取围栏代码块（```json ... ```），防止内部的引号、反引号或列表符号被行内正则破坏
  const codeBlocks = [];
  raw = raw.replace(/```([a-zA-Z0-9_-]*)\n([\s\S]*?)```/g, (_, lang, code) => {
    const idx = codeBlocks.length;
    const clean = code.replace(/\n$/, '');
    codeBlocks.push(`<pre class="md-pre"><code>${clean}</code></pre>`);
    return `\n@@CODEBLOCK_${idx}@@\n`;
  });

  // 标题
  raw = raw
    .replace(/^### (.+)$/gm, '<h3>$1</h3>')
    .replace(/^## (.+)$/gm, '<h2>$1</h2>')
    .replace(/^# (.+)$/gm, '<h1>$1</h1>');

  // 粗体与行内代码
  raw = raw
    .replace(/\*\*(.+?)\*\*/g, '<strong>$1</strong>')
    .replace(/`([^`\n]+)`/g, '<code>$1</code>')
    .replace(/^---+$/gm, '<hr>');

  // 连续引用合并为单个 blockquote
  raw = raw.replace(/(?:^&gt; (?:.+)\n?)+/gm, match => {
    const content = match.split('\n')
      .filter(l => l.startsWith('&gt; '))
      .map(l => l.substring(5).trim())
      .join('<br>');
    return `<blockquote>${content}</blockquote>\n`;
  });

  // 连续列表合并并包裹为 <ul class="md-list">
  raw = raw.replace(/(?:^- (.+)\n?)+/gm, match => {
    const items = match.split('\n')
      .filter(l => l.startsWith('- '))
      .map(l => `<li>${l.substring(2).trim()}</li>`)
      .join('');
    return `<ul class="md-list">${items}</ul>\n`;
  });

  // Markdown 表格解析
  raw = raw.replace(/(?:^\|.+?\|\s*\n)+/gm, match => {
    const lines = match.trim().split('\n').filter(l => l.trim().startsWith('|'));
    if (lines.length < 2) return match;
    const isDivider = l => /^\|\s*(:?-+:?\s*\|)+\s*$/.test(l);
    let html = '<table class="md-table">';
    let inHead = true;
    for (let i = 0; i < lines.length; i++) {
      const line = lines[i].trim();
      if (isDivider(line)) {
        inHead = false;
        continue;
      }
      const cols = line.split('|').slice(1, -1).map(c => c.trim());
      if (inHead && i === 0) {
        html += '<thead><tr>' + cols.map(c => `<th>${c}</th>`).join('') + '</tr></thead><tbody>';
      } else {
        html += '<tr>' + cols.map(c => `<td>${c}</td>`).join('') + '</tr>';
      }
    }
    html += '</tbody></table>';
    return html;
  });

  raw = raw.replace(/\n\n/g, '<p></p>').replace(/\n/g, '<br>');
  raw = raw.replace(/@@CODEBLOCK_(\d+)@@/g, (_, idx) => codeBlocks[Number(idx)] || '');
  return `<div class="md-content">${raw}</div>`;
}

/**
 * 拉取 WebUI JSON API（自动附加 days 与 mock 查询参数）。
 * @param {string} ep
 * @param {{ background?: boolean }} [opts]
 * @returns {Promise<any>}
 */
async function api(ep, { background = false } = {}) {
  const sep = ep.includes('?') ? '&' : '?';
  const r = await fetch(ep + sep + 'days=' + gDays + '&mock=' + gIsMock, {
    priority: background ? 'low' : 'auto',
  });
  if (!r.ok) throw new Error(String(r.status));
  return r.json();
}

/**
 * 更新顶部连接状态徽章。
 * @param {boolean} online
 * @param {string} [customText]
 * @returns {void}
 */
function setConnStatus(online, customText) {
  const el = document.getElementById('conn-badge');
  const txt = document.getElementById('conn-text');
  if (el) el.className = online ? 'online' : 'offline';
  if (txt) {
    if (customText) {
      txt.textContent = customText;
    } else {
      txt.textContent = online ? (gIsMock ? '在线 (仿真)' : '实盘在线') : '连接断开';
    }
  }
}

