/* ===========================================================================
 * 拾穗 · 采集探针 v0.2
 *
 * 相比 v0.1 的变化：
 *  1) 选择器不再硬编码 —— 支持「点一下校准」，把你在页面上指定的标题/作者
 *     元素记成「相对视频元素的路径」，抖音改版也能当场重校。
 *  2) 直播（duration = Infinity）单独处理，只记停留时长。
 *  3) 暴露 __gleanDetect()，扩展弹窗可直接显示「当前识别到的是什么」。
 *  4) 全程只读页面，不改变抖音任何行为，不发任何额外网络请求。
 * =========================================================================== */
(function () {
  'use strict';
  if (window.__GLEAN_PROBE__) return;
  window.__GLEAN_PROBE__ = true;

  var CFG = Object.assign({
    endpoint: null,
    tickMs: 400,
    debug: false
  }, window.GLEAN_CONFIG || {});

  var POL = {
    skipMedia: 3,
    minMedia: 6,
    minCompletion: 0.2,
    minVisibleRatio: 0.8,
    shortVideo: 20,
    high: 0.68,
    mid: 0.42
  };

  // ---------- 工具 ----------
  function now() { return performance.now(); }
  function r2(x) { return Math.round((x || 0) * 100) / 100; }
  function hash(s) {
    var h = 5381, i = s.length;
    while (i) h = (h * 33) ^ s.charCodeAt(--i);
    return (h >>> 0).toString(36);
  }
  function txt(el) { return (el && el.textContent || '').replace(/\s+/g, ' ').trim(); }
  function log() {
    if (CFG.debug && console.debug) console.debug.apply(console, ['[glean]'].concat([].slice.call(arguments)));
  }

  // ---------- 校准信息（由 popup 写入 chrome.storage） ----------
  var cal = { title: null, author: null };

  function loadCalibration(cb) {
    if (typeof chrome === 'undefined' || !chrome.storage || !chrome.storage.local) return cb();
    chrome.storage.local.get({ calibration: null }, function (d) {
      var c = d && d.calibration;
      if (c && c.host === location.host) cal = { title: c.title || null, author: c.author || null };
      cb();
    });
  }

  function upFrom(video, steps) {
    var el = video;
    for (var i = 0; i < steps && el; i++) el = el.parentElement;
    return el;
  }

  function queryCalibrated(video, spec) {
    if (!spec || !spec.sel) return null;
    try {
      var root = upFrom(video, spec.up || 0);
      if (root) {
        var hit = root.querySelector(spec.sel);
        if (hit && txt(hit)) return hit;
      }
      var abs = document.querySelector(spec.sel);
      if (abs && txt(abs)) return abs;
    } catch (e) {}
    return null;
  }

  // ---------- 页面上下文 ----------
  function idFromUrl() {
    try {
      var u = new URL(location.href);
      var m = u.searchParams.get('modal_id');
      if (m && /^\d{6,}$/.test(m)) return m;
      var p = u.pathname.match(/\/(?:video|note)\/(\d{6,})/);
      if (p) return p[1];
    } catch (e) {}
    return null;
  }

  function cleanDocTitle(t) {
    return (t || '').replace(/\s*[-—|·]\s*抖音.*$/, '').replace(/^抖音\s*/, '').trim();
  }

  function defaultTitle(scope) {
    var el = (scope || document).querySelector(TITLE_SEL);
    if (el && txt(el)) return el;
    var og = document.querySelector('meta[property="og:title"]');
    if (og && og.content) {
      var t = cleanDocTitle(og.content);
      if (t && t !== '抖音') return { textContent: t };
    }
    return null;
  }

  function defaultAuthor(scope) {
    var el = (scope || document).querySelector(AUTHOR_SEL);
    if (el && txt(el)) return el;
    return null;
  }

  function areaOf(r) {
    var w = Math.max(0, Math.min(r.right, innerWidth) - Math.max(r.left, 0));
    var h = Math.max(0, Math.min(r.bottom, innerHeight) - Math.max(r.top, 0));
    return w * h;
  }
  function inViewport(v) {
    var r = v.getBoundingClientRect();
    return r.width > 0 && r.bottom > 0 && r.top < innerHeight;
  }
  function pickLargest(list) {
    list.sort(function (a, b) { return areaOf(b.getBoundingClientRect()) - areaOf(a.getBoundingClientRect()); });
    return list[0] || null;
  }

  function activeVideo() {
    var vids = [].slice.call(document.querySelectorAll('video')).filter(function (v) { return v.getClientRects().length; });
    if (!vids.length) return null;
    var playing = vids.filter(function (v) { return !v.paused && !v.ended && v.readyState >= 2; });
    if (attached && playing.indexOf(attached) >= 0) return attached;
    if (playing.length) return pickLargest(playing);
    if (attached && vids.indexOf(attached) >= 0 && !attached.ended && inViewport(attached)) return attached;
    return pickLargest(vids.filter(inViewport));
  }

  var TITLE_SEL = '[data-e2e="video-desc"],[data-e2e="feed-video-desc"],[data-e2e="video-title"],[data-e2e="note-desc"]';
  var AUTHOR_SEL = 'a[href*="/user/"],[data-e2e="video-author"],[data-e2e="user-name"]';

  /* 卡片作用域：从视频往上找「第一个真的含有标题或作者元素」的祖先。
     不能用「有文本就算」——视频容器本身就有文本，会把作用域收得太窄，
     结果退化成全页面取第一个标题，把小明的标题安到小红头上。 */
  function findScope(v) {
    var probe = v, list = [];
    for (var i = 0; i < 8; i++) {
      probe = probe.parentElement;
      if (!probe || probe === document.body) break;
      list.push(probe);
    }
    for (var j = 0; j < list.length; j++) {
      if (list[j].querySelector(TITLE_SEL) || list[j].querySelector(AUTHOR_SEL)) return list[j];
    }
    return list[list.length - 1] || document;
  }

  function contextOf(v) {
    var scope = findScope(v);

    var titleEl = queryCalibrated(v, cal.title) || defaultTitle(scope);
    var authorEl = queryCalibrated(v, cal.author) || defaultAuthor(scope);

    var title = txt(titleEl) || '';
    var author = txt(authorEl) || '';
    if (!title) title = cleanDocTitle(document.title);

    var vid = idFromUrl();
    if (!vid) {
      var holder = v.closest('[data-e2e-vid],[data-vid],[data-id]');
      if (holder) vid = holder.getAttribute('data-e2e-vid') || holder.getAttribute('data-vid') || holder.getAttribute('data-id');
    }
    if (!vid) {
      var link = (scope || document).querySelector('a[href*="/video/"]');
      if (link) {
        var m = (link.getAttribute('href') || '').match(/\/video\/(\d{6,})/);
        if (m) vid = m[1];
      }
    }
    if (!vid) vid = title ? 'h:' + hash(title) : null;

    var dur = isFinite(v.duration) && v.duration > 0 ? v.duration : 0;
    return {
      item_id: vid,
      title: title,
      author: author,
      duration: dur,
      kind: dur ? 'video' : 'live'
    };
  }

  // ---------- 会话状态机 ----------
  var session = null;
  var attached = null;
  var lastMT = null;
  var lastTick = now();
  var sysIdle = false;
  var seq = 0;
  var dbg = [];

  function minMediaFor(dur) {
    if (!dur) return POL.minMedia;
    return Math.min(POL.minMedia, Math.max(1.5, dur * 0.5));
  }

  function mergeIntervals(segs) {
    if (!segs || !segs.length) return [];
    var a = segs.slice().sort(function (x, y) { return x.s - y.s; });
    var out = [{ s: a[0].s, e: a[0].e }];
    for (var i = 1; i < a.length; i++) {
      var last = out[out.length - 1];
      if (a[i].s <= last.e + 0.05) last.e = Math.max(last.e, a[i].e);
      else out.push({ s: a[i].s, e: a[i].e });
    }
    return out;
  }

  function openSeg(mt) {
    if (!session) return;
    var segs = session.segments;
    var last = segs[segs.length - 1];
    if (!last || mt > last.e + 0.6 || mt < last.s - 0.3) segs.push({ s: mt, e: mt });
    else if (mt > last.e) last.e = mt;
  }

  function addMedia(d, mt) {
    session.media_played += d;
    if (mt > session.max_position) session.max_position = mt;
    openSeg(mt);
    var last = session.segments[session.segments.length - 1];
    if (last && last.e < mt) last.e = mt;
  }

  function pushDbg(mt, d, kind) {
    dbg.push([r2(mt), r2(d), kind]);
    if (dbg.length > 40) dbg.shift();
  }

  function start(ctx) {
    session = {
      session_seq: ++seq,
      item_id: ctx.item_id,
      title: ctx.title,
      author: ctx.author,
      url: location.href,
      duration: ctx.duration,
      kind: ctx.kind,
      media_played: 0,
      wall_clock: 0,
      visible_seconds: 0,
      max_position: 0,
      loops: 0,
      rate_sum: 0,
      rate_n: 0,
      muted_seconds: 0,
      rewinds: 0,
      skipped_head: 0,
      exit_position: 0,
      segments: [],
      union_played: 0,
      _frames: 0,
      started_at: new Date().toISOString()
    };
    lastMT = null;
    log('start', ctx.item_id, ctx.title);
  }

  function credit(mt) {
    if (!session) return;
    var dur = session.duration;

    if (lastMT === null) {
      if (mt > 1.5) session.skipped_head = 1;
      lastMT = mt;
      openSeg(mt);
      return;
    }

    var d = mt - lastMT;
    if (d > 0 && d <= 1.2) {
      addMedia(d, mt);
      if (CFG.debug) pushDbg(mt, d, 'play');
    } else if (d >= 1.2) {
      lastMT = mt;
      openSeg(mt);
      if (CFG.debug) pushDbg(mt, d, 'jump');
    } else if (d < 0) {
      if (dur && lastMT > dur * 0.55 && mt < dur * 0.45) {
        session.loops++;
        if (CFG.debug) pushDbg(mt, d, 'loop');
      } else if (d < -1) {
        session.rewinds++;
        if (CFG.debug) pushDbg(mt, d, 'rewind');
      }
      lastMT = mt;
      openSeg(mt);
    }
    lastMT = mt;
    session.exit_position = mt;
  }

  function onFrame(v, md) {
    if (!session || attached !== v) return;
    credit(md.mediaTime);
    session._frames++;
    if (session._frames % 30 === 0) {
      try {
        var r = v.played, u = 0;
        for (var i = 0; i < r.length; i++) u += (r.end(i) - r.start(i));
        session.union_played = u;
      } catch (e) {}
    }
  }

  function ensureVideo(v) {
    if (attached === v) return;
    attached = v;
    lastMT = null;
    if (!v.requestVideoFrameCallback) {
      v.addEventListener('timeupdate', function () {
        if (attached === v) credit(v.currentTime);
      });
      return;
    }
    var loop = function (t, md) {
      if (attached !== v) return;
      onFrame(v, md);
      if (v.requestVideoFrameCallback) v.requestVideoFrameCallback(loop);
    };
    v.requestVideoFrameCallback(loop);
  }

  function tick() {
    var t = now();
    var dt = Math.min((t - lastTick) / 1000, 5);
    lastTick = t;

    var v = activeVideo();
    if (!v) return;
    ensureVideo(v);

    var ctx = contextOf(v);
    if (!ctx.item_id) return;

    if (session && session.item_id !== ctx.item_id) {
      if (v.paused || v.ended) return;   // 滚动/缓冲抖动不算切换
      flush('switch');
    }
    if (!session) {
      if (v.paused || v.currentTime <= 0) return;
      start(ctx);
    } else {
      if (!session.duration && ctx.duration) {
        session.duration = ctx.duration;
        session.kind = 'video';
      }
      if (!session.title && ctx.title) session.title = ctx.title;
      if (!session.author && ctx.author) session.author = ctx.author;
    }

    var playing = !v.paused && !v.ended;
    var visible = document.visibilityState === 'visible' && document.hasFocus();

    if (playing) {
      session.wall_clock += dt;
      if (visible && !sysIdle) session.visible_seconds += dt;
      if (v.muted || v.volume === 0) session.muted_seconds += dt;
      var rate = v.playbackRate || 1;
      session.rate_sum += rate * dt;
      session.rate_n += dt;
    }
  }

  function finalize(s, reason) {
    var dur = s.duration || 0;
    var merged = mergeIntervals(s.segments);
    var covered = merged.reduce(function (acc, g) { return acc + Math.max(0, g.e - g.s); }, 0);
    if (dur) covered = Math.min(covered, dur);

    var completion = dur > 0 ? covered / dur : 0;
    var visibleRatio = s.wall_clock > 0 ? Math.min(1, s.visible_seconds / s.wall_clock) : 0;
    var avgRate = s.rate_n > 0 ? s.rate_sum / s.rate_n : 1;
    var loops = Math.min(s.loops, 20);
    var replay = Math.min(loops, 2) / 2;
    var rewind = s.rewinds > 0 ? 1 : 0;

    var w = dur > 0 && dur < POL.shortVideo
      ? { c: 0.25, m: 0.35, l: 0.25, r: 0.15 }
      : { c: 0.45, m: 0.25, l: 0.15, r: 0.15 };

    var denom = dur ? Math.min(30, Math.max(5, dur * 0.6)) : 60;
    var mediaPart = Math.min(s.media_played / denom, 1);
    var attention = w.c * completion + w.m * mediaPart + w.l * replay + w.r * rewind;

    var need = minMediaFor(dur);
    var verdict;
    if (s.media_played < POL.skipMedia && s.media_played < need) verdict = 'skipped';
    else if (s.media_played < need || (dur && completion < POL.minCompletion) || visibleRatio < POL.minVisibleRatio) verdict = 'weak';
    else if (attention >= POL.high) verdict = 'high';
    else if (attention >= POL.mid) verdict = 'mid';
    else verdict = 'weak';

    if (verdict === 'weak' && dur && completion >= 0.92 && s.media_played >= 8) verdict = 'mid';

    return {
      session_seq: s.session_seq,
      item_id: s.item_id,
      title: s.title,
      author: s.author,
      url: s.url,
      kind: s.kind,
      duration: r2(dur),
      media_played: r2(s.media_played),
      wall_clock: r2(s.wall_clock),
      visible_seconds: r2(s.visible_seconds),
      visible_ratio: r2(visibleRatio),
      max_position: r2(s.max_position),
      completion: r2(completion),
      loops: loops,
      avg_rate: r2(avgRate),
      muted_ratio: r2(s.wall_clock ? Math.min(1, s.muted_seconds / s.wall_clock) : 0),
      rewinds: s.rewinds,
      skipped_head: s.skipped_head,
      exit_position: r2(s.exit_position),
      union_played: r2(s.union_played),
      attention: r2(attention),
      verdict: verdict,
      segments: merged.map(function (g) { return [r2(g.s), r2(g.e)]; }),
      started_at: s.started_at,
      ended_at: new Date().toISOString(),
      flush_reason: reason
    };
  }

  // ---------- 传输 ----------
  function transport(rec) {
    if (CFG.endpoint) {
      fetch(CFG.endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(rec),
        keepalive: true
      }).catch(function () {});
    } else if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.id) {
      chrome.runtime.sendMessage({ type: 'glean/record', payload: rec }, function () {
        if (chrome.runtime.lastError) { /* background 会自己排队 */ }
      });
    }
  }

  function flush(reason) {
    if (!session) return;
    var s = session;
    session = null;
    lastMT = null;
    if (s.media_played < 0.3 && !s.wall_clock) return;
    var rec = finalize(s, reason);
    log('flush', reason, rec.item_id, rec.verdict, rec.media_played);
    transport(rec);
    try { document.dispatchEvent(new CustomEvent('glean:record', { detail: rec })); } catch (e) {}
  }

  // ---------- 校准：点一下标记标题/作者 ----------
  var picking = null;

  function cssPath(el, root) {
    var parts = [];
    var cur = el;
    while (cur && cur !== root && cur.nodeType === 1) {
      var tag = cur.tagName.toLowerCase();
      if (cur.dataset && cur.dataset.e2e) { parts.unshift('[data-e2e="' + cur.dataset.e2e + '"]'); return parts.join(' > '); }
      var idx = 1, sib = cur;
      while ((sib = sib.previousElementSibling)) if (sib.tagName === cur.tagName) idx++;
      parts.unshift(tag + ':nth-of-type(' + idx + ')');
      cur = cur.parentElement;
      if (parts.length > 8) break;
    }
    return parts.join(' > ');
  }

  function startPick(which) {
    if (picking) stopPick();
    var v = activeVideo();
    if (!v) { toast('页面上没有正在播放的视频，先播一个再校准', true); return; }
    picking = { which: which, video: v };

    var mask = document.createElement('div');
    mask.style.cssText = 'position:fixed;inset:0;z-index:2147483646;cursor:crosshair;background:rgba(20,30,26,.18);';
    var box = document.createElement('div');
    box.style.cssText = 'position:fixed;z-index:2147483647;pointer-events:none;border:2px solid #2f7a66;border-radius:3px;background:rgba(47,122,102,.14);display:none;';
    var tip = document.createElement('div');
    tip.style.cssText = 'position:fixed;left:50%;top:18px;transform:translateX(-50%);z-index:2147483647;background:#1e5b4d;color:#fff;font:13px/1.5 -apple-system,"Microsoft YaHei",sans-serif;padding:8px 14px;border-radius:4px;box-shadow:0 6px 24px rgba(0,0,0,.3);pointer-events:none;';
    tip.textContent = '点选这条视频的「' + (which === 'title' ? '标题' : '作者名') + '」，按 Esc 取消';
    document.body.appendChild(mask);
    document.body.appendChild(box);
    document.body.appendChild(tip);

    picking.mask = mask; picking.box = box; picking.tip = tip;

    mask.addEventListener('mousemove', function (e) {
      mask.style.pointerEvents = 'none';
      var el = document.elementFromPoint(e.clientX, e.clientY);
      mask.style.pointerEvents = 'auto';
      if (!el) return;
      var r = el.getBoundingClientRect();
      box.style.display = 'block';
      box.style.left = r.left + 'px'; box.style.top = r.top + 'px';
      box.style.width = r.width + 'px'; box.style.height = r.height + 'px';
    }, true);

    mask.addEventListener('click', function (e) {
      e.preventDefault(); e.stopPropagation();
      mask.style.pointerEvents = 'none';
      var el = document.elementFromPoint(e.clientX, e.clientY);
      mask.style.pointerEvents = 'auto';
      if (!el) return;

      var video = picking.video;
      var root = el;
      while (root && root !== document.body && !root.contains(video)) root = root.parentElement;
      if (!root || root === document.body) root = el.parentElement || el;

      var up = 0, cur = video;
      while (cur && cur !== root) { cur = cur.parentElement; up++; }

      finishPick(picking.which, { up: up, sel: cssPath(el, root), text: txt(el).slice(0, 40) });
    }, true);

    picking.onKey = function (e) { if (e.key === 'Escape') { stopPick(); toast('已取消'); } };
    document.addEventListener('keydown', picking.onKey, true);
  }

  function finishPick(which, spec) {
    stopPick();
    if (!spec || !spec.sel) { toast('没识别到元素，再试一次', true); return; }
    cal[which] = spec;

    if (typeof chrome !== 'undefined' && chrome.storage && chrome.storage.local) {
      chrome.storage.local.get({ calibration: null }, function (d) {
        var c = d.calibration || {};
        c.host = location.host;
        c[which] = spec;
        chrome.storage.local.set({ calibration: c }, function () {
          toast('已记住' + (which === 'title' ? '标题' : '作者') + '位置：' + spec.text);
        });
      });
    } else {
      toast('已记住：' + spec.text);
    }
  }

  function stopPick() {
    if (!picking) return;
    try {
      picking.mask && picking.mask.remove();
      picking.box && picking.box.remove();
      picking.tip && picking.tip.remove();
      document.removeEventListener('keydown', picking.onKey, true);
    } catch (e) {}
    picking = null;
  }

  function toast(msg, bad) {
    var d = document.createElement('div');
    d.style.cssText = 'position:fixed;left:50%;bottom:32px;transform:translateX(-50%);z-index:2147483647;' +
      'background:' + (bad ? '#8a3a2f' : '#1e5b4d') + ';color:#fff;font:13px/1.5 -apple-system,"Microsoft YaHei",sans-serif;' +
      'padding:10px 16px;border-radius:4px;box-shadow:0 8px 28px rgba(0,0,0,.35);max-width:70vw;';
    d.textContent = msg;
    document.body.appendChild(d);
    setTimeout(function () { d.style.transition = 'opacity .4s'; d.style.opacity = '0'; }, 2600);
    setTimeout(function () { d.remove(); }, 3200);
  }

  // ---------- 事件 ----------
  setInterval(tick, CFG.tickMs);

  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState === 'visible') lastTick = now();
  });
  window.addEventListener('pagehide', function () { flush('pagehide'); });
  window.addEventListener('beforeunload', function () { flush('unload'); });

  if (typeof chrome !== 'undefined' && chrome.runtime && chrome.runtime.id) {
    setInterval(function () {
      chrome.runtime.sendMessage({ type: 'glean/idle' }, function (res) {
        if (chrome.runtime.lastError) return;
        if (res) sysIdle = !!res.idle;
      });
    }, 10000);

    chrome.runtime.onMessage.addListener(function (msg, sender, respond) {
      if (!msg || !msg.type) return;
      if (msg.type === 'glean/pick') { startPick(msg.which === 'author' ? 'author' : 'title'); respond({ ok: true }); return true; }
      if (msg.type === 'glean/detect') { respond(detect()); return true; }
      if (msg.type === 'glean/flush') { flush('manual'); respond({ ok: true }); return true; }
      if (msg.type === 'glean/recal') {
        cal = { title: null, author: null };
        if (chrome.storage && chrome.storage.local) chrome.storage.local.remove('calibration');
        respond({ ok: true });
        return true;
      }
    });
  }

  // ---------- 诊断 ----------
  function detect() {
    var v = activeVideo();
    if (!v) {
      return {
        ok: false, host: location.host, url: location.href, docTitle: document.title,
        videos: document.querySelectorAll('video').length, note: '页面上没有可见的 video 元素'
      };
    }
    var ctx = contextOf(v);
    return {
      ok: true, host: location.host, url: location.href, docTitle: document.title,
      item_id: ctx.item_id, title: ctx.title, author: ctx.author, kind: ctx.kind,
      duration: r2(v.duration), playing: !v.paused, muted: v.muted, rate: v.playbackRate,
      videos: document.querySelectorAll('video').length,
      calibrated: { title: !!cal.title, author: !!cal.author },
      session: session ? { media_played: r2(session.media_played) } : null
    };
  }
  window.__gleanDetect = detect;

  window.__gleanLive = function () {
    if (!session) return null;
    var merged = mergeIntervals(session.segments);
    var cov = merged.reduce(function (a, g) { return a + Math.max(0, g.e - g.s); }, 0);
    if (session.duration) cov = Math.min(cov, session.duration);
    return {
      item_id: session.item_id,
      title: session.title,
      media_played: r2(session.media_played),
      timeline: r2(session.max_position),
      duration: r2(session.duration),
      completion: session.duration ? r2(cov / session.duration) : 0,
      loops: session.loops,
      rewinds: session.rewinds,
      avg_rate: r2(session.rate_n ? session.rate_sum / session.rate_n : 1),
      visible_ratio: session.wall_clock ? r2(Math.min(1, session.visible_seconds / session.wall_clock)) : 0,
      segments: merged.map(function (g) { return [r2(g.s), r2(g.e)]; }),
      deltas: dbg.slice(-8)
    };
  };
  window.__gleanFlush = function () { flush('manual'); };

  // 调试钩子（也用于自动化测试校准流程）
  window.__gleanPick = startPick;
  window.__gleanCal = function () { return cal; };

  loadCalibration(function () { log('calibration', cal); });
})();
