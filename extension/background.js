/* 拾穗 · 采集探针 background (MV3 service worker)
 * - 自动发现本机服务端口（8731–8740）
 * - 转发记录、断线排队、失败重试
 * - 给弹窗提供状态与统计
 */

const PORTS = [8731, 8732, 8733, 8734, 8735, 8736, 8737, 8738, 8739, 8740];
let activePort = null;
let lastIdle = 'active';
let savedToday = 0;

chrome.idle.setDetectionInterval(60);
chrome.idle.queryState(60, s => { lastIdle = s || 'active'; });
chrome.idle.onStateChanged.addListener(s => { lastIdle = s; });

function url(port, path) {
  return 'http://127.0.0.1:' + port + path;
}

async function probePort(port) {
  try {
    const ctl = new AbortController();
    const t = setTimeout(() => ctl.abort(), 800);
    const r = await fetch(url(port, '/api/ping'), { signal: ctl.signal, cache: 'no-store' });
    clearTimeout(t);
    if (!r.ok) return null;
    const j = await r.json();
    return j && j.app ? port : null;
  } catch (e) {
    return null;
  }
}

async function discoverPort(force) {
  if (activePort && !force) return activePort;
  for (const p of PORTS) {
    const hit = await probePort(p);
    if (hit) {
      activePort = hit;
      chrome.storage.local.set({ activePort: hit });
      setBadgeStyle('ok');
      return hit;
    }
  }
  activePort = null;
  chrome.storage.local.set({ activePort: null });
  setBadgeStyle('err');
  return null;
}

function setBadgeStyle(kind) {
  if (kind === 'err') {
    chrome.action.setBadgeBackgroundColor({ color: '#8a3a2f' });
    chrome.action.setBadgeText({ text: '!' });
    chrome.action.setTitle({ title: '拾穗：本机服务未启动（请先运行 Glean.exe）' });
  } else {
    chrome.action.setBadgeBackgroundColor({ color: '#1e5b4d' });
    chrome.action.setTitle({ title: '拾穗：采集正常' });
  }
}

function enqueue(rec) {
  chrome.storage.local.get({ queue: [] }, d => {
    const q = d.queue || [];
    q.push(rec);
    if (q.length > 300) q.shift();
    chrome.storage.local.set({ queue: q });
  });
}

async function post(rec, retried) {
  let port = await discoverPort(false);
  if (!port) { enqueue(rec); return false; }
  try {
    const r = await fetch(url(port, '/ingest'), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(rec)
    });
    if (!r.ok) throw new Error('HTTP ' + r.status);
    savedToday++;
    chrome.action.setBadgeText({ text: String(savedToday) });
    return true;
  } catch (e) {
    if (!retried) {
      await discoverPort(true);
      return post(rec, true);
    }
    enqueue(rec);
    setBadgeStyle('err');
    return false;
  }
}

async function drain() {
  const d = await chrome.storage.local.get({ queue: [] });
  const q = d.queue || [];
  if (!q.length) return;
  await chrome.storage.local.set({ queue: [] });
  for (const rec of q) await post(rec);
}

setInterval(drain, 20000);
setInterval(() => discoverPort(true), 60000);
chrome.runtime.onStartup.addListener(() => { discoverPort(true).then(drain); });
chrome.runtime.onInstalled.addListener(() => { discoverPort(true); });

chrome.runtime.onMessage.addListener((msg, sender, respond) => {
  if (!msg || !msg.type) return;

  if (msg.type === 'glean/record') {
    post(msg.payload).then(ok => respond({ ok }));
    return true;
  }

  if (msg.type === 'glean/idle') {
    respond({ idle: lastIdle !== 'active' });
    return true;
  }

  if (msg.type === 'glean/status') {
    (async () => {
      const port = await discoverPort(true);
      let stats = null;
      if (port) {
        try {
          const r = await fetch(url(port, '/api/records?limit=1'));
          const j = await r.json();
          stats = j.stats;
        } catch (e) {}
      }
      const st = await chrome.storage.local.get({ queue: [] });
      respond({ port, stats, pending: (st.queue || []).length, savedToday });
    })();
    return true;
  }

  if (msg.type === 'glean/openDashboard') {
    (async () => {
      const port = await discoverPort(true);
      if (port) chrome.tabs.create({ url: url(port, '/') });
      respond({ ok: !!port });
    })();
    return true;
  }
});
