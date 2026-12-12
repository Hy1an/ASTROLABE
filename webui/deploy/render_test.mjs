const base = 'http://127.0.0.1:9333';
const v = await (await fetch(base + '/json/version')).json();
const ws = new WebSocket(v.webSocketDebuggerUrl);
let id = 0; const pending = new Map(); const events = [];
ws.addEventListener('message', (e) => {
  const m = JSON.parse(e.data);
  if (m.id && pending.has(m.id)) { pending.get(m.id)(m); pending.delete(m.id); }
  else events.push(m);
});
await new Promise(r => ws.addEventListener('open', r));
const send = (method, params = {}, sessionId) => new Promise(res => { const i = ++id; pending.set(i, res); ws.send(JSON.stringify({ id: i, method, params, sessionId })); });
const t = await send('Target.createTarget', { url: 'about:blank' });
const att = await send('Target.attachToTarget', { targetId: t.result.targetId, flatten: true });
const sid = att.result.sessionId;
await send('Page.enable', {}, sid);
await send('Runtime.enable', {}, sid);
await send('Page.navigate', { url: 'http://127.0.0.1:18765/' }, sid);
await new Promise(r => setTimeout(r, 8000));
const probe = await send('Runtime.evaluate', { expression: `(async () => {
  const snap = () => JSON.stringify({
    conn: document.getElementById('conn-text')?.textContent,
    mode: document.getElementById('mode-text')?.textContent,
    kpiPnl: document.getElementById('kpi-total-pnl')?.textContent,
    bal: document.getElementById('bal-total')?.textContent,
    canvases: document.querySelectorAll('canvas').length,
    dashes: [...document.querySelectorAll('*')].filter(e => e.children.length === 0 && e.textContent.trim() === '--').length,
    bodyLen: document.body.innerText.length
  });
  const live = snap();
  gIsMock = true; applyModeUI(); await refresh();
  const mock = snap();
  return JSON.stringify({ live: JSON.parse(live), mock: JSON.parse(mock) });
})()`, awaitPromise: true, returnByValue: true }, sid);
console.log('RESULT', probe.result?.result?.value ?? JSON.stringify(probe).slice(0, 500));
const errs = events.filter(e => e.method === 'Runtime.exceptionThrown' || (e.method === 'Runtime.consoleAPICalled' && e.params.type === 'error'));
console.log('ERRORS', errs.length, JSON.stringify(errs).slice(0, 1200));
process.exit(0);
