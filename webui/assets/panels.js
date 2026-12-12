// @ts-check
//  Accessible Copy Button (Invoker Command + Fallback)
/** @type {WeakMap<Element, ReturnType<typeof setTimeout>>} */
const _copyTimers = new WeakMap();
function _legacyCopy(text) {
  const field = Object.assign(document.createElement('textarea'), { value: text });
  field.setAttribute('readonly', '');
  field.style.cssText = 'position:fixed;inset-block-start:0;opacity:0';
  document.body.append(field);
  field.select();
  try { return document.execCommand('copy'); } finally { field.remove(); }
}
function _reportCopy(button, ok) {
  const tip = button.nextElementSibling;
  const ic = button.querySelector('.material-symbols-outlined');
  clearTimeout(_copyTimers.get(button));
  button.removeAttribute('data-copied');
  button.removeAttribute('data-failed');
  if (tip) tip.textContent = '';
  button.setAttribute(ok ? 'data-copied' : 'data-failed', '');
  if (ic) ic.textContent = ok ? 'check' : 'close';
  if (tip) requestAnimationFrame(() => { tip.textContent = ok ? '已复制' : '复制失败'; });
  _copyTimers.set(button, setTimeout(() => {
    button.removeAttribute('data-copied');
    button.removeAttribute('data-failed');
    if (ic) ic.textContent = 'content_copy';
    if (tip) tip.textContent = '';
  }, 2000));
}
async function _copyFromTarget(button, target) {
  const text = target?.dataset?.copy ?? (target?.matches?.('input, textarea') ? target.value : target?.innerText?.trim() || '');
  if (!text) return;
  try {
    await navigator.clipboard.writeText(text);
    _reportCopy(button, true);
  } catch {
    _reportCopy(button, _legacyCopy(text));
  }
}
if ('CommandEvent' in window) {
  document.addEventListener('command', (/** @type {any} */ event) => {
    if (event.command === '--copy') _copyFromTarget(event.source, event.target);
  }, true);
} else {
  document.addEventListener('click', (event) => {
    const targetEl = event.target instanceof Element ? event.target : null;
    const button = targetEl?.closest('button[command="--copy"]');
    if (!button) return;
    const target = document.getElementById(button.getAttribute('commandfor') || '');
    if (target) _copyFromTarget(button, target);
  });
}

/**
 * 渲染风控水位、冻结校验、P5 验收与农场提案面板。
 * @param {AstrolabeStatus | null} status
 * @returns {void}
 */
function renderRisk(status) {
  const risk = status?.risk || {};
  const freeze = status?.freeze || {};
  const p5 = status?.p5 || {};
  const audit = status?.audit || {};
  const p5Prog = status?.p5_progress || {};
  const host = status?.host || {};
  const drift = status?.drift || {};
  const farmGaps = status?.farm_gaps || {};
  const proposals = status?.proposals || [];
  const sigLedger = status?.signal_ledger || {};

  const num = (v, fb = 0) => {
    const n = Number(v);
    return Number.isFinite(n) ? n : fb;
  };

  // Risk meters (严格使用 real 数值，禁止 || 伪造非零占比)
  const meters = document.getElementById('risk-meters');
  const singleLimit = num(risk.single_stake_limit, num(freeze.stake_amount, 4.0));
  const maxOpen = num(risk.max_open_trades, num(freeze.max_open_trades, 4));
  const openCnt = num(risk.open_trades_count, 0);
  const totalLimit = num(risk.total_exposure_limit, singleLimit * maxOpen);
  const dailyLimit = num(risk.daily_loss_limit, 0.03);
  const ddLimit = num(risk.max_drawdown_limit, 0.10);

  const wallet = num(status?.balance?.starting_balance, num(freeze.dry_run_wallet, 100));
  const posRatio = num(risk.position_ratio, 0);
  const expRatio = num(risk.exposure_ratio, 0);
  const loss24h = num(risk.loss_24h_ratio, 0);
  const curDd = num(risk.current_drawdown, 0);
  const expMax = wallet > 0 ? Math.max(0.16, totalLimit / wallet) : 0.16;

  const riskItems = [
    {
      label: `并发持仓槽位 (${openCnt}/${maxOpen} 仓 · 单仓上限 ${singleLimit.toFixed(0)}U)`,
      val: maxOpen > 0 ? openCnt / maxOpen : posRatio,
      max: 1,
      fmt: () => `${openCnt}/${maxOpen} 仓 (${(posRatio * 100).toFixed(1)}% 单仓)`,
      cls: v => v > 0.8 ? 'red' : v > 0.6 ? 'yellow' : 'green',
    },
    {
      label: `总风险敞口使用率 (上限 ${totalLimit >= 100 ? totalLimit.toFixed(0) : totalLimit.toFixed(1)} USDT / ${wallet.toFixed(0)}U)`,
      val: expRatio,
      max: expMax,
      fmt: v => `${(v * 100).toFixed(1)}% (${num(risk.used_capital, 0).toFixed(2)}U)`,
      cls: v => v > expMax * 0.85 ? 'red' : v > expMax * 0.62 ? 'yellow' : 'blue',
    },
    {
      label: `24小时亏损熔断警戒 (日亏上限 ${(dailyLimit * 100).toFixed(0)}%)`,
      val: loss24h,
      max: dailyLimit,
      fmt: v => `${(v * 100).toFixed(2)}% / ${(dailyLimit * 100).toFixed(0)}%`,
      cls: v => v > dailyLimit * 0.7 ? 'red' : v > dailyLimit * 0.4 ? 'yellow' : 'green',
    },
    {
      label: `最大回撤熔断闸门 (硬止损 ${(ddLimit * 100).toFixed(0)}%)`,
      val: curDd,
      max: ddLimit,
      fmt: v => `${(v * 100).toFixed(2)}% / ${(ddLimit * 100).toFixed(0)}%`,
      cls: v => v > ddLimit * 0.7 ? 'red' : v > ddLimit * 0.4 ? 'yellow' : 'purple',
    },
  ];
  meters.innerHTML = riskItems.map(item => {
    const rawPct = (item.val / (item.max || 1)) * 100;
    const pct = Math.max(0, Math.min(100, isNaN(rawPct) ? 0 : rawPct)).toFixed(1);
    const tone = item.cls(item.val);
    const fillClass = tone === 'red' ? 'fill-red' : tone === 'yellow' ? 'fill-yellow' : tone === 'purple' ? 'fill-purple' : tone === 'blue' ? 'fill-blue' : 'fill-green';
    return `<div class="m3-progress-wrap">
      <div class="m3-progress-labels">
        <span>${escHtml(item.label)}</span>
        <span class="${tone === 'red' ? 'neg' : tone === 'yellow' ? 'neu' : 'pos'}">${escHtml(item.fmt(item.val))}</span>
      </div>
      <div class="m3-progress-track"><div class="m3-progress-fill ${fillClass}" style="width:${pct}%"></div></div>
    </div>`;
  }).join('');

  const fEl = document.getElementById('freeze-info');
  const stratSha = freeze.strategy_sha256 || freeze.sha256 || '--';
  const cfgSha = freeze.config_sha256 || '';
  const pairsList = Array.isArray(freeze.pairs) ? freeze.pairs : [];
  const makeCopyHtml = (id, val, label) => {
    const s = String(val || '--');
    const short = escHtml(s.slice(0, 20)) + (s.length > 20 ? '…' : '');
    if (s === '--') return short;
    return `<span class="copy-wrap"><span id="${id}" data-copy="${escHtml(s)}" title="${escHtml(s)}">${short}</span><button type="button" class="copy-button" command="--copy" commandfor="${id}" aria-label="${escHtml(label)}"><span class="material-symbols-outlined" aria-hidden="true" style="font-size:15px">content_copy</span></button><span class="copy-tip" role="status"></span></span>`;
  };
  const freezeEntries = [
    ['策略名称', escHtml(freeze.strategy || 'EmaBreakout')],
    ['冻结版本', escHtml((freeze.version || 'v4.6') + (freeze.frozen_at ? ` · ${dt(freeze.frozen_at, true)}` : ' (递归实测闭环)'))],
    ['预热柱线数', escHtml((freeze.startup_candle_count || 399) + ' 根 4H K线')],
    ['标的白名单', pairsList.length ? `${pairsList.length} 对: <span title="${escHtml(pairsList.join(', '))}">${escHtml(pairsList.slice(0, 6).join(', '))}${pairsList.length > 6 ? ' …' : ''}</span>` : '25 对 OKX 现货白名单'],
    ['单仓限额', escHtml(`${freeze.stake_amount || 4.0} USDT (${freeze.dry_run_wallet || 100}U 本金 · 最大并发 ${freeze.max_open_trades || 4} 仓)`)],
    ['硬止损 / 手续费', escHtml(`${freeze.stoploss ? (freeze.stoploss * 100).toFixed(1) + '%' : '-3.0%'} / ${freeze.fee ? (freeze.fee * 100).toFixed(2) + '%' : '0.15%'}`)],
    ['策略校验码 (SHA-256)', makeCopyHtml('freeze-strat-sha', stratSha, '复制策略 SHA-256 校验码')],
    ...(cfgSha ? [['配置校验码 (Config)', makeCopyHtml('freeze-cfg-sha', cfgSha, '复制配置 SHA-256 校验码')]] : []),
  ];
  fEl.innerHTML = freezeEntries.map(([k, v]) =>
    `<div class="m3-stat-row"><span class="stat-lbl">${k}</span><span class="stat-val" style="font-family:'Roboto Mono',monospace;font-size:12px">${v}</span></div>`
  ).join('');

  const p5El = document.getElementById('p5-info');
  const maxLag = audit.max_lag_hours;
  const lagBadge = maxLag == null
    ? '<span class="muted">未验证（缺审计产物）</span>'
    : (maxLag <= 4.5
      ? `<span class="pos">新鲜 (最大延迟 ${maxLag}h)</span>`
      : `<span class="neg">偏慢 (最大延迟 ${maxLag}h)</span>`);
  const p5Cycle = p5.last_cycle || p5.generated_at;
  const p5St = String(p5.status || 'UNKNOWN').toUpperCase();
  const p5StCls = (p5St === 'PASS' || p5St === 'PASSED') ? 'badge-green'
    : (p5St === 'WARN' || p5St === 'STALE') ? 'badge-yellow'
    : p5St === 'UNKNOWN' ? 'badge-gray' : 'badge-red';
  const p5Entries = [
    ['小时探针状态', `<span class="m3-badge ${p5StCls}">${escHtml(p5St)}</span>`],
    ['最近检查周期', p5Cycle ? `${escHtml(dt(p5Cycle))} <span class="muted">(${escHtml(timeSince(p5Cycle))})</span>` : '--'],
    ['验证标的数', `${num(p5.verified_pairs, 0)} 个交易对全量对齐${p5.weeks_running != null ? ` · 已跑 ${Number(p5.weeks_running).toFixed(2)} 周` : ''}`],
    ['漂移告警 (Drift)', p5.drift_detected == null ? '<span class="muted">未验证（缺产物）</span>' : (p5.drift_detected ? '<span class="neg">检测到漂移</span>' : '<span class="pos">零漂移 (一致)</span>')],
    ['行情柱体新鲜度', lagBadge],
  ];
  p5El.innerHTML = p5Entries.map(([k, v]) =>
    `<div class="m3-stat-row"><span class="stat-lbl">${k}</span><span class="stat-val">${v}</span></div>`
  ).join('');

  const auditEl = document.getElementById('audit-info');
  const auditSt = String(audit.status || 'UNKNOWN').toUpperCase();
  const auditCls = (auditSt === 'PASSED' || auditSt === 'PASS' || auditSt === 'OK') ? 'badge-green'
    : (auditSt === 'WARN' || auditSt === 'STALE') ? 'badge-yellow'
    : auditSt === 'UNKNOWN' ? 'badge-gray' : 'badge-red';
  const auditTs = audit.last_audit || audit.generated_at;
  const fc = audit.finding_counts || {};
  const fcText = Object.keys(fc).length ? ` (OK ${fc.ok || 0} / WARN ${fc.warn || 0} / FAIL ${fc.fail || 0})` : '';
  const auditEntries = [
    ['日审巡检状态', `<span class="m3-badge ${auditCls}">${escHtml(auditSt)}</span><span class="muted" style="font-size:11px">${escHtml(fcText)}</span>`],
    ['K线空洞与可交易标的', `${audit.gaps_count == null ? '--' : num(audit.gaps_count, 0)} 个空洞 · ${num(audit.tradable_pairs, num(audit.pairs_audited, 25))}/${num(audit.pairs_audited, 25)} 对可交易`],
    ['异地灾备同步', `<span class="m3-badge badge-${status?.digest?.status === 'HEALTHY' ? 'green' : 'gray'}">${escHtml(status?.digest?.backup_jp_status || '未知（缺 digest）')}</span>`],
    ['Hermes 只读沙盒', '<span class="pos">受限只读 · 无写权限 · 无 sudo</span>'],
    ['最近审计时间', auditTs ? `${escHtml(dt(auditTs))} <span class="muted">(${escHtml(timeSince(auditTs))})</span>` : '--'],
  ];
  auditEl.innerHTML = auditEntries.map(([k, v]) =>
    `<div class="m3-stat-row"><span class="stat-lbl">${k}</span><span class="stat-val">${v}</span></div>`
  ).join('');

  const progEl = document.getElementById('p5-progress-box');
  const progBadge = document.getElementById('p5-progress-badge');
  if (progEl) {
    const cr = p5Prog.criteria || {};
    const critKeys = [
      ['1_weeks_12', '运行周期 ≥ 12 周'],
      ['2_trades_30', '闭环成交 ≥ 30 笔'],
      ['3_ci_lower_ge_0', 'Bootstrap 收益下界 ≥ 0'],
      ['4_halves_no_loss', '前后半段均不亏损'],
      ['5_baseline_compare', '对比买入持有/等权基线'],
    ];
    const passCnt = critKeys.filter(([k]) => cr[k]?.pass).length;
    if (progBadge) {
      progBadge.textContent = p5Prog.all_pass ? '5/5 全部达标' : `${passCnt}/5 已达标`;
      progBadge.className = 'm3-badge ' + (p5Prog.all_pass ? 'badge-green' : passCnt > 0 ? 'badge-yellow' : 'badge-gray');
    }
    const funnel = p5.funnel && typeof p5.funnel === 'object' ? p5.funnel : null;
    const critRows = critKeys.map(([k, label]) => {
      const c = cr[k] || {};
      const ok = !!c.pass;
      const badge = ok ? '<span class="m3-badge badge-green">PASS</span>' : '<span class="m3-badge badge-gray">待累积</span>';
      let extra = '';
      const val = c.value ?? c.actual;
      if (k === '1_weeks_12' && val != null) extra = `${val} / ${c.target ?? 12} 周`;
      else if (k === '2_trades_30' && val != null) extra = `${val} / ${c.target ?? 30} 笔`;
      else if (c.ci_lo != null) extra = `CI下界 ${(Number(c.ci_lo) * 100).toFixed(2)}%`;
      else if (val != null) extra = String(val);
      else if (c.reason) extra = String(c.reason).slice(0, 28);
      return `<div class="m3-stat-row"><span class="stat-lbl">${escHtml(label)}</span><span class="stat-val">${extra ? `<span class="muted" style="font-size:11px;margin-right:6px">${escHtml(extra)}</span>` : ''}${badge}</span></div>`;
    }).join('');
    const cov14 = p5.coverage_14d;
    const gateNote = p5.gate_overall ? `<div style="margin-top:6px;font-size:11px;color:var(--text-tertiary)">综合结论: ${escHtml(p5.gate_overall)}${cov14 ? ` · 14日覆盖率 离线 ${cov14.offline_pct ?? '--'}%` : ''}</div>` : '';
    const funnelHtml = funnel ? `<div style="margin-top:10px;padding-top:10px;border-top:1px solid var(--md-sys-color-outline-variant);font-size:11px;color:var(--text-secondary)">
      <div style="margin-bottom:6px;font-weight:600;color:var(--text-primary)">信号漏斗累计 (${escHtml(p5Prog.as_of ? timeSince(p5Prog.as_of) : '--')}):</div>
      <div style="display:flex;flex-wrap:wrap;gap:6px">
        ${Object.entries(funnel).map(([fk, fv]) => `<span class="m3-badge badge-gray">${escHtml(fk)}: ${escHtml(fv)}</span>`).join('')}
      </div>${gateNote}
    </div>` : gateNote;
    progEl.innerHTML = Object.keys(cr).length
      ? critRows + funnelHtml
      : '<div class="muted" style="padding:18px;text-align:center">暂无 p5_progress.json 验收进度数据</div>';
  }

  const hostEl = document.getElementById('host-ops-box');
  const hostBadge = document.getElementById('host-ops-badge');
  if (hostEl) {
    const hasHost = host && Object.keys(host).length > 0;
    const rcOk = host.selfcheck_rc === 0;
    if (hostBadge) {
      hostBadge.textContent = hasHost ? (rcOk ? '自检通过 (rc=0)' : `自检异常 (rc=${host.selfcheck_rc ?? '?'})`) : '仅实盘可见';
      hostBadge.className = 'm3-badge ' + (!hasHost ? 'badge-gray' : rcOk ? 'badge-green' : 'badge-red');
    }
    if (!hasHost) {
      hostEl.innerHTML = '<div class="muted" style="padding:18px;text-align:center">暂无 host_snapshot.json 主机快照</div>';
    } else {
      const disk = host.disk || {};
      const mem = host.memory || {};
      const memUsedPct = (mem.total_mb && mem.available_mb != null)
        ? Math.round((1 - mem.available_mb / mem.total_mb) * 100) : null;
      const containers = Array.isArray(host.containers) ? host.containers : [];
      const hostRows = [
        ['引擎 / 网关状态', `${escHtml(host.engine_status || '--')} · Hermes: ${escHtml(host.hermes_gateway || '--')}`],
        ['容器运行状态', containers.length ? containers.map(c => `<span class="m3-badge ${String(c.status).includes('Up') ? 'badge-green' : 'badge-red'}" style="margin-left:4px">${escHtml(c.name)}</span>`).join('') : '--'],
        ['磁盘占用 (/ , /srv)', `根分区 ${disk.root_used_pct ?? '--'}% · /srv ${disk.srv_used_pct ?? '--'}% (剩余 ${disk.srv_free_gb ?? '--'} GB)`],
        ['内存 / 连续运行', `可用 ${mem.available_mb ?? '--'} / ${mem.total_mb ?? '--'} MB${memUsedPct != null ? ` (已用 ${memUsedPct}%)` : ''} · Uptime ${host.uptime_days ?? '--'} 天`],
        ['最近快照时间', host.generated_at ? `${escHtml(dt(host.generated_at))} <span class="muted">(${escHtml(timeSince(host.generated_at))})</span>` : '--'],
      ];
      hostEl.innerHTML = hostRows.map(([k, v]) =>
        `<div class="m3-stat-row"><span class="stat-lbl">${k}</span><span class="stat-val" style="font-size:12px">${v}</span></div>`
      ).join('');
    }
  }

  const driftEl = document.getElementById('drift-scan-box');
  const driftBadge = document.getElementById('drift-badge');
  if (driftEl) {
    const hasDrift = drift && Object.keys(drift).length > 0;
    const alarms = Array.isArray(drift.ph_alarms) ? drift.ph_alarms.length : num(drift.ph_alarms, 0);
    const dst = String(drift.status_now || 'INSUFFICIENT_DATA');
    if (driftBadge) {
      driftBadge.textContent = hasDrift ? `${dst}${alarms ? ` · 告警 ${alarms}` : ''}` : '暂无扫描';
      driftBadge.className = 'm3-badge ' + (!hasDrift ? 'badge-gray' : alarms > 0 || dst.includes('DEAD') ? 'badge-red' : dst.includes('ALIVE') ? 'badge-green' : 'badge-yellow');
    }
    if (!hasDrift) {
      driftEl.innerHTML = '<div class="muted" style="padding:18px;text-align:center">暂无 drift_scan.json 扫描数据</div>';
    } else {
      const lw = drift.last_window || {};
      const deadCnt = Array.isArray(drift.dead_segments) ? drift.dead_segments.length : num(drift.dead_segments, 0);
      const aliveCnt = Array.isArray(drift.alive_segments) ? drift.alive_segments.length : num(drift.alive_segments, 0);
      const lastAlarm = Array.isArray(drift.ph_alarms) && drift.ph_alarms.length ? drift.ph_alarms[drift.ph_alarms.length - 1] : null;
      const driftRows = [
        ['当前机制状态', `<span class="m3-badge ${alarms > 0 ? 'badge-yellow' : 'badge-blue'}">${escHtml(dst)}</span>${deadCnt ? ` <span class="muted" style="font-size:11px">(失活段 ${deadCnt} / 活跃段 ${aliveCnt})</span>` : ''}`],
        ['独立样本数 / 窗口', `${drift.n_independent ?? 0} 笔 (滑动窗口 N=${drift.window ?? 30})`],
        ['最近窗口均值 / 95% CI', lw.mean != null ? `${(Number(lw.mean) * 100).toFixed(2)}% [${lw.ci_lo != null ? (Number(lw.ci_lo) * 100).toFixed(2) + '%' : '--'}, ${lw.ci_hi != null ? (Number(lw.ci_hi) * 100).toFixed(2) + '%' : '--'}]` : '样本不足，等待累积'],
        ['Page-Hinkley 变点告警', alarms > 0 ? `<span class="neu">${alarms} 次历史告警${lastAlarm ? ` (末次 ${escHtml(lastAlarm)})` : ''}</span>` : '<span class="pos">0 次告警</span>'],
        ['扫描基准时间', drift.as_of ? `${escHtml(dt(drift.as_of))} <span class="muted">(${escHtml(timeSince(drift.as_of))})</span>` : '--'],
      ];
      driftEl.innerHTML = driftRows.map(([k, v]) =>
        `<div class="m3-stat-row"><span class="stat-lbl">${k}</span><span class="stat-val" style="font-size:12px">${v}</span></div>`
      ).join('');
    }
  }

  // Farm Gaps, Signal Ledger & Proposals
  const fpEl = document.getElementById('farm-propose-box');
  const fpBadge = document.getElementById('farm-propose-badge');
  if (fpEl) {
    const propCount = Array.isArray(proposals) ? proposals.length : 0;
    const gapsObj = farmGaps && typeof farmGaps === 'object' ? farmGaps : {};
    const totals = sigLedger?.totals || null;
    const indep = sigLedger?.independent || null;
    const cands = Array.isArray(gapsObj.candidates) ? gapsObj.candidates : [];
    const candCount = gapsObj.candidates_count ?? cands.length;
    const gapCtx = gapsObj.context || {};
    if (fpBadge) {
      fpBadge.textContent = `候选 ${candCount} · 提案 ${propCount}`;
      fpBadge.className = 'm3-badge ' + (propCount > 0 ? 'badge-purple' : 'badge-gray');
    }
    const ledgerVal = totals
      ? `全量 ${totals.signals} 笔 (胜率 ${(Number(totals.winrate || 0) * 100).toFixed(1)}% · ${Number(totals.profit_abs || 0).toFixed(1)}U)${indep ? ` ｜ 独立 ${indep.signals} 笔` : ''}`
      : (sigLedger && Object.keys(sigLedger).length ? '已就绪' : '暂无');
    const gapsVal = candCount > 0
      ? `${candCount} 个候选 (队列 ${gapCtx.queue_depth ?? 0}/${gapCtx.max_queue ?? 5} · 今日 ${gapCtx.today_accepted ?? 0}/${gapCtx.max_per_day ?? 2})`
      : (Object.keys(gapsObj).length ? '已扫描 · 0 候选' : '暂无');
    const candPills = cands.length ? `<div style="display:flex;flex-wrap:wrap;gap:6px;margin:8px 0">
      ${cands.map(c => `<span class="m3-badge badge-blue" title="${escHtml(c.hypothesis || '')}">${escHtml(c.rule || '')} ${escHtml(c.gap_id || '')}</span>`).join('')}
    </div>` : '';
    const propRows = (Array.isArray(proposals) ? proposals.slice(-4).reverse() : []).map(p => {
      const pSt = p.action || p.status || p.verdict || p.outcome || 'recorded';
      const stCls = String(pSt).includes('accept') ? 'badge-green' : String(pSt).includes('reject') ? 'badge-red' : 'badge-purple';
      return `<div class="m3-stat-row"><span class="stat-lbl" title="${escHtml(p.reason || p.note || '')}">${escHtml(p.id || p.title || p.theme || dt(p.ts))}${p.kind ? ` <span class="muted">(${escHtml(p.kind)}${p.pairs ? ' · ' + escHtml(p.pairs) + '对' : ''})</span>` : ''}</span><span class="stat-val"><span class="m3-badge ${stCls}">${escHtml(pSt)}</span></span></div>`;
    }).join('');
    const ledgerRow = `<div class="m3-stat-row"><span class="stat-lbl">信号基准台账 (signal_ledger)</span><span class="stat-val" style="font-size:12px">${escHtml(ledgerVal)}</span></div>`;
    const gapsRow = `<div class="m3-stat-row"><span class="stat-lbl">研究空白扫描 (farm_gaps)</span><span class="stat-val" style="font-size:12px">${escHtml(gapsVal)}</span></div>`;
    fpEl.innerHTML = ledgerRow + gapsRow + candPills + (propRows || '<div class="muted" style="padding:10px 0;font-size:12px">暂无 AI 自研提案记录</div>');
  }
}

/**
 * 渲染 AI 决策台账列表（支持状态筛选与连续 skip 折叠）。
 * @param {DecisionItem[] | null} decisions
 * @returns {void}
 */
function renderDecisions(decisions) {
  const el = document.getElementById('decisions-list');
  const sumBadge = document.getElementById('decision-summary-badge');
  const raw = Array.isArray(decisions) ? decisions : [];
  const evalCount = raw.filter(d => d.status === 'evaluated').length;
  const skipCount = raw.length - evalCount;
  if (sumBadge) {
    sumBadge.textContent = `总 ${raw.length} · 评估 ${evalCount} · 跳过 ${skipCount}`;
    sumBadge.className = 'm3-badge ' + (evalCount > 0 ? 'badge-green' : 'badge-gray');
  }
  if (!raw.length) {
    el.innerHTML = '<div class="muted" style="padding:24px;text-align:center">暂无策略决策记录</div>';
    return;
  }

  const filterStatus = /** @type {HTMLSelectElement | null} */ (document.getElementById('decision-filter-status'))?.value || 'all';
  const dedup = /** @type {HTMLInputElement | null} */ (document.getElementById('decision-dedup'))?.checked ?? true;
  let list = raw.filter(d => filterStatus === 'all' ? true : (d.status || 'skipped') === filterStatus);
  if (!list.length) {
    el.innerHTML = '<div class="muted" style="padding:24px;text-align:center">当前筛选条件下暂无决策记录</div>';
    return;
  }

  // 合并连续完全一致的 skipped 记录，避免"未配置模型"刷屏掩盖有效决策
  const groups = [];
  for (const d of list) {
    const key = d.status !== 'evaluated' ? `${d.menu || ''}|${d.pair || ''}|${d.status || ''}|${d.choice || ''}|${d.reason || ''}` : null;
    const prev = groups[groups.length - 1];
    if (dedup && key && prev && prev._key === key) {
      prev._count += 1;
      prev._firstTs = prev._firstTs || d.ts;
      prev._lastTs = d.ts;
    } else {
      groups.push({ ...d, _key: key, _count: 1, _firstTs: d.ts, _lastTs: d.ts });
    }
  }

  el.innerHTML = groups.map(d => {
    const isEval = d.status === 'evaluated';
    const tagClass = isEval ? 'badge-green' : 'badge-gray';
    const confPct = (d.confidence === null || d.confidence === undefined) ? null : Math.round(d.confidence * 100);
    const subject = d.pair || d.menu || '全局';
    const modelName = (d.model && d.model !== 'none') ? d.model : '未配置模型';
    const timeLabel = d._count > 1 && d._firstTs !== d._lastTs
      ? `${dt(d._lastTs)} ～ ${dt(d._firstTs)}`
      : dt(d.ts);
    return `
      <div class="decision-card" style="background:var(--md-sys-color-surface-container);border:1px solid var(--md-sys-color-outline-variant);border-radius:var(--radius-md);padding:14px 16px;margin-bottom:12px">
        <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;flex-wrap:wrap;gap:6px">
          <div style="font-family:'Roboto Mono',monospace;font-size:14px;font-weight:700;display:flex;align-items:center;gap:8px;color:var(--google-cyan);flex-wrap:wrap">
            <span>${escHtml(subject)}</span>
            <span class="m3-badge ${tagClass}">${isEval ? '突破确认 (EVALUATED)' : '滤网拦截 (SKIPPED)'}</span>
            ${d._count > 1 ? `<span class="m3-badge badge-yellow">合并相同 ×${d._count}</span>` : ''}
            ${d.choice ? `<span class="m3-badge badge-blue">${escHtml(d.choice)}</span>` : ''}
          </div>
          <div style="font-size:11px;color:var(--text-tertiary)">
            <span>${escHtml(timeLabel)}</span> · <span>延迟 ${d.latency_ms ? escHtml(d.latency_ms) + 'ms' : '--'}</span>
          </div>
        </div>
        <div style="font-size:13px;color:var(--text-secondary);background:var(--md-sys-color-surface-container-high);padding:10px 12px;border-radius:var(--radius-sm);margin:8px 0;line-height:1.5;border-left:3px solid ${isEval ? 'var(--google-green)' : 'var(--google-blue)'};white-space:pre-wrap;word-break:break-word">
          ${escHtml(d.reason || '--')}
        </div>
        <div style="display:flex;justify-content:space-between;align-items:center;font-size:11px;color:var(--text-tertiary);margin-top:6px;flex-wrap:wrap;gap:6px">
          <span>模型评估: <strong>${escHtml(modelName)}</strong></span>
          <span>置信度: <strong class="${confPct !== null && confPct > 70 ? 'pos' : 'neu'}">${confPct === null ? '--' : confPct + '%'}</strong></span>
          <span class="m3-badge badge-blue">只读沙盒 · 测方位不掌舵</span>
        </div>
      </div>
    `;
  }).join('');
}

//  Render: Intel & Agent
let _lastIntelSig = '';
let _lastAgentSig = '';

function syncIntelToggleBtn() {
  const btn = document.getElementById('intel-toggle-all');
  const acc = document.getElementById('intel-accordion');
  if (!btn || !acc) return;
  const items = /** @type {NodeListOf<HTMLDetailsElement>} */ (acc.querySelectorAll(':scope > details.intel-card'));
  const allOpen = items.length > 0 && Array.prototype.every.call(items, d => d.open);
  btn.setAttribute('aria-expanded', String(allOpen));
  btn.textContent = allOpen ? '全部折叠' : '全部展开';
}
function toggleAllIntel() {
  const acc = document.getElementById('intel-accordion');
  const btn = document.getElementById('intel-toggle-all');
  if (!acc || !btn) return;
  const expand = btn.getAttribute('aria-expanded') !== 'true';
  /** @type {NodeListOf<HTMLDetailsElement>} */ (acc.querySelectorAll(':scope > details.intel-card')).forEach(d => { d.open = expand; });
  syncIntelToggleBtn();
}
document.addEventListener('toggle', (event) => {
  if (event.target instanceof Element && event.target.matches('#intel-accordion > details.intel-card')) syncIntelToggleBtn();
}, { capture: true });

/**
 * 渲染情报快报手风琴列表。
 * @param {IntelItem[] | null} intel
 * @returns {void}
 */
function renderIntel(intel) {
  const el = document.getElementById('intel-list');
  if (!el) return;
  if (!intel || !intel.length) {
    _lastIntelSig = '';
    el.innerHTML = '<div class="muted" style="padding:24px;text-align:center">暂无情报数据</div>';
    syncIntelToggleBtn();
    return;
  }
  // 签名未变时不重建 DOM，保留用户展开状态与滚动位置（避免 270KB 内容每 30 秒卡顿重绘）
  const sig = intel.map(i => `${i.name}:${(i.content || '').length}:${i.meta?.generated_at || ''}`).join('|');
  if (sig === _lastIntelSig) return;
  _lastIntelSig = sig;
  el.innerHTML = '<section class="accordion" id="intel-accordion" aria-label="行情情报归档">' + intel.map((i, idx) => `
    <details class="intel-card"${idx === 0 ? ' open' : ''}>
      <summary>
        <div style="font-family:'Google Sans',sans-serif;font-size:14px;font-weight:600;color:var(--text-primary);display:flex;align-items:center;gap:8px">
          <span class="intel-chevron material-symbols-outlined" aria-hidden="true" style="font-size:18px;color:var(--text-tertiary)">expand_more</span>
          <span class="material-symbols-outlined" aria-hidden="true" style="font-size:18px;color:var(--google-blue)">article</span>
          <span>${escHtml(i.name)}</span>
          ${idx === 0 ? '<span class="m3-badge badge-green">最新</span>' : '<span class="m3-badge badge-gray">历史快报</span>'}
        </div>
        <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
          ${i.meta?.generated_at ? `<span class="muted" style="font-size:11px">${escHtml(dt(i.meta.generated_at))}</span>` : ''}
          ${i.meta && i.meta.model ? `<span class="m3-badge badge-purple">${escHtml(i.meta.model)}</span>` : ''}
        </div>
      </summary>
      ${mdParse(i.content)}
      ${i.meta ? `<div style="font-size:11px;color:var(--text-tertiary);margin-top:12px;padding-top:8px;border-top:1px solid var(--md-sys-color-outline-variant)">生成于: ${escHtml(i.meta.generated_at || '--')} · 新线索: ${escHtml(i.meta.novelty?.new || 0)} 条</div>` : ''}
    </details>
  `).join('') + '</section>';
  syncIntelToggleBtn();
}

/**
 * 渲染 ft-agent 巡检报告 Markdown。
 * @param {string | undefined} content
 * @returns {void}
 */
function renderAgent(content) {
  const el = document.getElementById('agent-content');
  if (!el) return;
  if (!content) {
    _lastAgentSig = '';
    el.innerHTML = '<span class="muted">暂无 Agent 巡检晨报</span>';
    return;
  }
  if (content === _lastAgentSig) return;
  _lastAgentSig = content;
  el.innerHTML = mdParse(content);
}

//  Render: Alerts
/**
 * 归一化系统告警等级。
 * @param {AlertItem} a
 * @returns {'error' | 'warn' | 'info'}
 */
function resolveAlertLevel(a) {
  const raw = (a.level || a.severity || '').toLowerCase();
  if (raw.includes('err') || raw.includes('crit') || raw.includes('fatal')) return 'error';
  if (raw.includes('warn')) return 'warn';
  if (raw.includes('info')) return 'info';
  const text = `${a.tag || ''} ${a.message || a.msg || ''}`.toLowerCase();
  if (/kill[-_]?switch|crit|fatal|offline|exception|traceback|failed|\berror\b/.test(text)) return 'error';
  if (/warn|reject|drift|stale|timeout|degraded|mismatch|exceeded/.test(text)) return 'warn';
  return 'info';
}

/**
 * 渲染告警列表与角标计数。
 * @param {AlertItem[]} alerts
 * @returns {void}
 */
function renderAlerts(alerts) {
  gAlertsRaw = alerts || [];
  const list = document.getElementById('alerts-list');
  const badge = document.getElementById('alert-count-badge');
  const countEl = document.getElementById('alert-count');
  const filterLvl = /** @type {HTMLSelectElement | null} */ (document.getElementById('alert-filter-lvl'))?.value || 'all';

  let filtered = gAlertsRaw.filter(a => {
    if (filterLvl === 'all') return true;
    return resolveAlertLevel(a) === filterLvl;
  });

  if (countEl) countEl.textContent = filtered.length + ' 条';
  if (badge) {
    const critCount = gAlertsRaw.filter(a => {
      const lv = resolveAlertLevel(a);
      return lv === 'error' || lv === 'warn';
    }).length;
    if (critCount > 0) {
      badge.textContent = String(critCount);
      badge.style.display = 'inline-flex';
    } else {
      badge.style.display = 'none';
    }
  }

  if (!filtered.length) {
    if (list) list.innerHTML = '<div class="muted" style="padding:32px;text-align:center">暂无匹配的系统警报 ✅</div>';
    return;
  }

  if (list) {
    list.innerHTML = [...filtered].reverse().map(a => {
      const lv = resolveAlertLevel(a);
      const isErr = lv === 'error';
      const isWarn = lv === 'warn';
      const cls2 = isErr ? 'error' : isWarn ? 'warn' : 'info';
      const icon = isErr ? 'error' : isWarn ? 'warning' : 'info';
      const rawMsg = a.message || a.msg || JSON.stringify(a);
      return `
        <div class="m3-alert-item ${cls2}">
          <span class="material-symbols-outlined" style="font-size:20px;margin-top:2px">${icon}</span>
          <div style="flex:1;min-width:0">
            <div style="font-weight:600;white-space:pre-wrap;word-break:break-word;line-height:1.5">${escHtml(rawMsg)}</div>
            <div style="font-size:11px;opacity:0.8;margin-top:4px">等级: ${lv.toUpperCase()} ｜ 标签: ${escHtml(a.tag || 'sys')} ｜ 时间: ${escHtml(dt(a.time || a.ts))}</div>
          </div>
        </div>
      `;
    }).join('');
  }
}

//  Time Helper (UTC Safe)
function timeSince(dateStr) {
  if (!dateStr) return '--';
  const d = parseUTCDate(dateStr);
  if (!d) return dateStr;
  const diff = (Date.now() - d.getTime()) / 1000;
  if (diff <= 5) return '刚刚';
  if (diff < 60) return Math.max(1, Math.round(diff)) + '秒前';
  if (diff < 3600) return Math.round(diff / 60) + '分钟前';
  if (diff >= 86400) {
    const days = Math.floor(diff / 86400);
    const hours = Math.floor((diff % 86400) / 3600);
    return `${days}天${hours}小时`;
  }
  const hours = Math.floor(diff / 3600);
  const mins = Math.round((diff % 3600) / 60);
  return `${hours}小时${mins}分`;
}

