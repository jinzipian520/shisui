/* 拾穗 · 弹窗逻辑 */
const $ = id => document.getElementById(id);
let lastDetect = null;

async function activeTab() {
  const [tab] = await chrome.tabs.query({ active: true, currentWindow: true });
  return tab;
}

function sendToTab(tabId, msg) {
  return new Promise(resolve => {
    chrome.tabs.sendMessage(tabId, msg, res => {
      if (chrome.runtime.lastError) return resolve(null);
      resolve(res);
    });
  });
}

function renderDetect(d) {
  const host = d && d.host ? d.host : '';
  const isDy = /douyin\.com$/.test(host);
  if (!d) {
    $('detect').innerHTML = '<div class="row"><span>状态</span><span class="v warn">当前标签页没有探针</span></div>' +
      '<div class="row"><span>建议</span><span class="v">打开 douyin.com 后重试</span></div>';
    return;
  }
  if (!d.ok) {
    $('detect').innerHTML =
      '<div class="row"><span>状态</span><span class="v warn">没有可见视频</span></div>' +
      '<div class="row"><span>视频元素</span><span class="v">' + d.videos + ' 个</span></div>' +
      '<div class="row"><span>页面标题</span><span class="v">' + esc(d.docTitle || '') + '</span></div>' +
      (d.note ? '<div class="row"><span>说明</span><span class="v">' + esc(d.note) + '</span></div>' : '');
    return;
  }
  const titleBad = !d.title || /^抖音/.test(d.title) || !isDy;
  $('detect').innerHTML =
    '<div class="row"><span>标题</span><span class="v' + (titleBad ? ' warn' : '') + '">' + esc(d.title || '未识别') + '</span></div>' +
    '<div class="row"><span>作者</span><span class="v' + (d.author ? '' : ' warn') + '">' + esc(d.author || '未识别') + '</span></div>' +
    '<div class="row"><span>视频 ID</span><span class="v">' + esc(String(d.item_id || '—')) + '</span></div>' +
    '<div class="row"><span>时长 / 类型</span><span class="v">' +
      (d.kind === 'live' ? '直播' : d.duration + 's') +
      (d.playing ? ' · 播放中' : ' · 暂停') + '</span></div>' +
    '<div class="row"><span>已校准</span><span class="v">' +
      (d.calibrated && (d.calibrated.title || d.calibrated.author)
        ? (d.calibrated.title ? '标题 ' : '') + (d.calibrated.author ? '作者' : '')
        : '未校准（用默认规则）') + '</span></div>';
}

function esc(s) {
  return String(s == null ? '' : s).replace(/[<>&"]/g, m => ({ '<': '&lt;', '>': '&gt;', '&': '&amp;', '"': '&quot;' }[m]));
}

async function refreshStatus() {
  const st = await chrome.runtime.sendMessage({ type: 'glean/status' });
  const dot = $('dot'), label = $('st');
  if (st && st.port) {
    dot.className = 'dot ok';
    label.textContent = '已连接 :' + st.port;
    const s = st.stats || {};
    $('kTotal').textContent = s.total != null ? s.total : '—';
    $('kHigh').textContent = s.high != null ? s.high : '—';
    $('kToday').textContent = st.savedToday != null ? st.savedToday : '—';
  } else {
    dot.className = 'dot bad';
    label.textContent = '未连接本机';
    $('kTotal').textContent = '—';
    $('kHigh').textContent = '—';
    $('kToday').textContent = st && st.pending != null ? st.pending + ' 待传' : '—';
  }
  return st;
}

async function refreshDetect() {
  const tab = await activeTab();
  if (!tab || !tab.id) return renderDetect(null);
  const d = await sendToTab(tab.id, { type: 'glean/detect' });
  lastDetect = d;
  renderDetect(d);
}

(async function init() {
  const st = await refreshStatus();
  await refreshDetect();

  $('pickTitle').addEventListener('click', async () => {
    const tab = await activeTab();
    const r = await sendToTab(tab.id, { type: 'glean/pick', which: 'title' });
    if (!r) {
      $('st').textContent = '当前页没有探针';
      return;
    }
    window.close();   // 关掉弹窗，回到页面去点
  });

  $('pickAuthor').addEventListener('click', async () => {
    const tab = await activeTab();
    await sendToTab(tab.id, { type: 'glean/pick', which: 'author' });
    window.close();
  });

  $('open').addEventListener('click', () => {
    chrome.runtime.sendMessage({ type: 'glean/openDashboard' });
  });

  $('copy').addEventListener('click', async () => {
    const payload = {
      at: new Date().toISOString(),
      server: st,
      detect: lastDetect,
      ua: navigator.userAgent
    };
    await navigator.clipboard.writeText(JSON.stringify(payload, null, 1));
    $('copy').textContent = '已复制';
    setTimeout(() => { $('copy').textContent = '复制诊断'; }, 1500);
  });
})();
