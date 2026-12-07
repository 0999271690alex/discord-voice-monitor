/* Кінозал: пошук у каталозі, очікування входу через ЛС, плеєр і спільний перегляд. */
(function () {
  'use strict';
  if (window.KinoTV) {                  // у програмі — лише кінозал, без решти сайту
    document.documentElement.classList.add('app');
    if (window.KinoTV.isTv()) document.documentElement.classList.add('tv');
    document.addEventListener('DOMContentLoaded', function () {
      document.querySelectorAll('a.brand').forEach(function (a) { a.href = '/kino'; });
    });
  }

  // ── Пошук у каталозі ──────────────────────────────────────────────────────
  var q = document.getElementById('kq');
  if (q) {
    q.addEventListener('input', function () {
      var v = q.value.trim().toLowerCase(), any = false;
      document.querySelectorAll('#kgrid .k-cell').forEach(function (a) {
        var ok = !v || a.dataset.name.indexOf(v) >= 0;
        a.hidden = !ok;
        if (ok) any = true;
      });
      var none = document.getElementById('knone');
      if (none) none.hidden = any;
    });
  }

  // ── Керування: вибір серій, підтвердження видалення ───────────────────────
  document.querySelectorAll('.k-all').forEach(function (all) {
    var boxes = document.querySelectorAll('input[name="ep"][data-season="' + all.dataset.season + '"]');
    all.addEventListener('change', function () { boxes.forEach(function (b) { b.checked = all.checked; }); count(); });
    boxes.forEach(function (b) {
      b.addEventListener('change', function () {
        var on = 0; boxes.forEach(function (x) { if (x.checked) on++; });
        all.checked = on === boxes.length; all.indeterminate = on > 0 && on < boxes.length; count();
      });
    });
  });
  function count() {
    var el = document.getElementById('kpicksum');
    if (!el) return;
    var n = 0, b = 0;
    document.querySelectorAll('input[name="ep"]:checked').forEach(function (x) { n++; b += +x.dataset.size || 0; });
    var gb = b / 1073741824;
    el.textContent = 'вибрано серій: ' + n + ' · ' + gb.toFixed(1).replace('.', ',') + ' ГБ';
  }
  count();
  document.querySelectorAll('form.k-del').forEach(function (f) {
    f.addEventListener('submit', function (e) { if (!confirm('Видалити з кінозалу? Файли зітруться.')) e.preventDefault(); });
  });

  // ── Очікування підтвердження входу ────────────────────────────────────────
  var kw = document.getElementById('kwait');
  if (kw) {
    var msg = document.getElementById('kwaitmsg');
    var tick = function () {
      fetch('/kino/login/check', { cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (d) {
        if (d.state === 'ok') { location.href = d.next === '/' ? '/' : '/kino'; return; }
        if (d.state === 'no') { msg.textContent = 'Вхід відхилено в Discord.'; return; }
        if (d.state === 'expired') { msg.textContent = 'Час вийшов — спробуй ще раз.'; return; }
        setTimeout(tick, 2000);
      }).catch(function () { setTimeout(tick, 4000); });
    };
    setTimeout(tick, 2000);
  }

  // ── Плеєр ─────────────────────────────────────────────────────────────────
  var kp = document.getElementById('kp');
  if (!kp) return;
  if (window.KinoTV) {                  // програма для телевізора: грає власний програвач Android
    kp.textContent = '';
    var tvb = document.createElement('button');
    tvb.type = 'button';
    tvb.className = 'k-tvplay';
    tvb.textContent = '▶ Дивитись';
    tvb.addEventListener('click', function () { window.KinoTV.play(+kp.dataset.iid, +kp.dataset.n); });
    kp.appendChild(tvb);
    tvb.focus();
    return;
  }
  var v = document.getElementById('kv');
  var src = kp.dataset.src, iid = +kp.dataset.iid, n = +kp.dataset.n;
  var dur0 = +kp.dataset.dur, resume = +kp.dataset.resume, me = kp.dataset.me, nextN = kp.dataset.next;
  var over = document.getElementById('kover'), overText = document.getElementById('kovertext');
  var goBtn = document.getElementById('kgo'), toastEl = document.getElementById('ktoast');
  var aSel = document.getElementById('kaudio'), sSel = document.getElementById('ksubs');
  var roomBtn = document.getElementById('kroom'), peersEl = document.getElementById('kpeers');
  var hls = null;
  var nativeHls = !!v.canPlayType('application/vnd.apple.mpegurl');

  function hevcOk() {
    if (nativeHls) return true;
    var MS = window.ManagedMediaSource || window.MediaSource;
    if (!MS || !MS.isTypeSupported) return false;
    return MS.isTypeSupported('video/mp4; codecs="hvc1.1.6.L120.90"') || MS.isTypeSupported('video/mp4; codecs="hev1.1.6.L120.90"');
  }
  if (kp.dataset.hevc === '1' && !hevcOk()) document.getElementById('khevc').hidden = false;

  var toastTimer = 0;
  function toast(text) {
    toastEl.textContent = text;
    toastEl.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toastEl.hidden = true; }, 3500);
  }
  function fmt(s) {
    s = Math.max(0, Math.floor(s));
    var h = Math.floor(s / 3600), m = Math.floor(s / 60) % 60, x = s % 60;
    return (h ? h + ':' + String(m).padStart(2, '0') : m) + ':' + String(x).padStart(2, '0');
  }

  // джерело відео
  if (window.Hls && window.Hls.isSupported()) {
    hls = new window.Hls({ enableWorker: false, startPosition: resume > 0 ? resume : -1, maxBufferLength: 40,
                           backBufferLength: 60, capLevelToPlayerSize: false });
    hls.loadSource(src);
    hls.attachMedia(v);
    hls.on(window.Hls.Events.ERROR, function (e, d) {
      if (!d.fatal) return;
      if (d.type === window.Hls.ErrorTypes.NETWORK_ERROR) { toast('Мережа гальмує — пробую ще…'); hls.startLoad(); }
      else if (d.type === window.Hls.ErrorTypes.MEDIA_ERROR) { hls.recoverMediaError(); }
      else { toast('Не вдалося відтворити — спробуй VLC'); }
    });
    hls.on(window.Hls.Events.AUDIO_TRACKS_UPDATED, function () { pickAudio(); });
  } else if (nativeHls) {
    v.src = src;
    v.addEventListener('loadedmetadata', function () { if (resume > 0 && !st) v.currentTime = resume; pickAudio(); }, { once: true });
  } else {
    toast('Браузер не вміє HLS — відкрий у VLC');
  }

  // озвучка й субтитри (запам'ятовуємо вибір для фільму)
  var aKey = 'kino-a-' + iid, sKey = 'kino-s-' + iid;
  if (aSel.options.length < 2) aSel.parentNode.hidden = true;
  if (sSel.options.length < 2) sSel.parentNode.hidden = true;
  function setAudio(i) {
    if (hls) { if (hls.audioTracks.length > i) hls.audioTrack = i; }
    else if (v.audioTracks) { for (var k = 0; k < v.audioTracks.length; k++) v.audioTracks[k].enabled = (k === i); }
  }
  function pickAudio() {
    var saved = localStorage.getItem(aKey);
    if (saved !== null && aSel.querySelector('option[value="' + saved + '"]')) { aSel.value = saved; setAudio(+saved); }
    else if (hls && hls.audioTrack >= 0) aSel.value = String(hls.audioTrack);
  }
  aSel.addEventListener('change', function () { localStorage.setItem(aKey, aSel.value); setAudio(+aSel.value); });
  function setSubs(i) {
    for (var k = 0; k < v.textTracks.length; k++) v.textTracks[k].mode = (k === i) ? 'showing' : 'disabled';
  }
  var sSaved = localStorage.getItem(sKey);
  if (sSaved !== null && sSel.querySelector('option[value="' + sSaved + '"]')) sSel.value = sSaved;
  setSubs(+sSel.value);
  v.textTracks.addEventListener && v.textTracks.addEventListener('change', function () {
    var on = -1;
    for (var k = 0; k < v.textTracks.length; k++) if (v.textTracks[k].mode === 'showing') on = k;
    sSel.value = String(on);
  });
  sSel.addEventListener('change', function () { localStorage.setItem(sKey, sSel.value); setSubs(+sSel.value); });

  // позиція: зберігаємо кожні 15 с і при паузі/закритті
  var lastSave = 0;
  function save(force) {
    var d = isFinite(v.duration) && v.duration > 0 ? v.duration : dur0;
    if (!d || v.currentTime < 5) return;
    var now = Date.now();
    if (!force && now - lastSave < 15000) return;
    lastSave = now;
    var body = JSON.stringify({ iid: iid, n: n, pos: Math.min(v.currentTime, d), dur: d });
    if (force && navigator.sendBeacon) navigator.sendBeacon('/kino/api/pos', new Blob([body], { type: 'application/json' }));
    else fetch('/kino/api/pos', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body, keepalive: true }).catch(function () {});
  }
  v.addEventListener('timeupdate', function () { save(false); });
  window.addEventListener('pagehide', function () { save(true); });
  document.addEventListener('visibilitychange', function () { if (document.hidden) save(true); });

  // наступна серія
  v.addEventListener('ended', function () {
    save(true);
    var href = kp.dataset.nextHref || (nextN ? '/kino/' + iid + '?n=' + nextN : '');
    if (!href) return;
    toast('Наступна серія за 5 секунд…');
    setTimeout(function () { location.href = href; }, 5000);
  });

  // ── Спільний перегляд ─────────────────────────────────────────────────────
  // Сервер — джерело правди: {playing, pos}. Свої дії шлемо туди, чужі — застосовуємо.
  var room = localStorage.getItem('kino-solo') !== '1';
  var ws = null, st = null, rtt = 0, blocked = false, retry = 0, pingTimer = 0, who = [];

  function expected() {
    if (!st) return 0;
    return st.pos + (st.playing ? (performance.now() - st.recv) / 1000 : 0);
  }
  function send(o) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }
  function local(type) {               // своя дія: одразу оновлюємо стан, щоб не «відскакувало»
    if (!room || !st) return;
    st = { playing: type === 'play' ? true : type === 'pause' ? false : st.playing, pos: v.currentTime, recv: performance.now() };
    send({ t: type, pos: v.currentTime });
  }
  function tryPlay() {
    var p = v.play();
    if (p && p.catch) p.catch(function () {
      blocked = true;
      overText.textContent = 'Інші вже дивляться — натисни, щоб приєднатись';
      over.hidden = false;
    });
  }
  function apply() {
    if (!st || v.readyState < 1) return;
    var exp = expected();
    if (Math.abs(v.currentTime - exp) > 1.0) v.currentTime = exp;
    if (st.playing && v.paused && !blocked) tryPlay();
    else if (!st.playing && !v.paused) v.pause();
    if (!st.playing) v.playbackRate = 1;
  }
  v.addEventListener('loadedmetadata', apply);
  goBtn.addEventListener('click', function () {
    over.hidden = true;
    blocked = false;
    if (st) v.currentTime = expected();
    v.play();
  });

  v.addEventListener('play', function () { if (room && st && !st.playing) local('play'); over.hidden = true; blocked = false; });
  v.addEventListener('pause', function () { save(true); if (room && st && st.playing && !v.ended) local('pause'); });
  v.addEventListener('seeked', function () { if (room && st && Math.abs(v.currentTime - expected()) > 1.5) local('seek'); });

  setInterval(function () {             // підгонка: якщо розійшлись — плавно або стрибком
    if (!room || !st || v.seeking || v.readyState < 2) return;
    var d = v.currentTime - expected();
    if (st.playing) {
      if (v.paused) { if (!blocked) tryPlay(); return; }
      if (Math.abs(d) > 1.5) { v.currentTime = expected(); v.playbackRate = 1; }
      else if (Math.abs(d) > 0.3) v.playbackRate = d > 0 ? 0.95 : 1.05;
      else v.playbackRate = 1;
    } else {
      if (!v.paused) v.pause();
      if (Math.abs(d) > 0.5) v.currentTime = expected();
    }
  }, 1000);

  function showPeers(list) {
    peersEl.textContent = '';
    if (!room) return;
    list.forEach(function (p) {
      var img = document.createElement('img');
      img.src = p.ava; img.alt = p.name; img.title = p.name; img.width = 26; img.height = 26;
      peersEl.appendChild(img);
    });
    if (list.length < 2) {
      var s = document.createElement('span');
      s.className = 'muted small';
      s.textContent = 'поки сам(-а) — кинь посилання друзям';
      peersEl.appendChild(s);
    }
  }

  function onMsg(e) {
    var d;
    try { d = JSON.parse(e.data); } catch (x) { return; }
    if (d.t === 'pong') { rtt = performance.now() - d.c; return; }
    if (d.t !== 'state') return;
    var pos = d.pos + (d.playing ? rtt / 2000 : 0);
    st = { playing: d.playing, pos: pos, recv: performance.now() };
    var names = d.who.map(function (p) { return p.id; });
    if (d.why === 'join' || d.why === 'leave') {
      d.who.forEach(function (p) { if (who.length && who.indexOf(p.id) < 0 && p.id !== me) toast('👋 ' + p.name + ' приєднується'); });
      who.forEach(function (id) { if (names.indexOf(id) < 0) toast('🚪 Хтось вийшов'); });
    } else if (d.by && d.by !== "0" && d.by !== me) {
      if (d.why === 'pause') toast('⏸ ' + d.byName + ' — пауза');
      else if (d.why === 'play') toast('▶ ' + d.byName + ' — далі');
      else if (d.why === 'seek') toast('⏩ ' + d.byName + ' → ' + fmt(d.pos));
    }
    who = names;
    showPeers(d.who);
    apply();
  }

  function connect() {
    if (!room || !window.WebSocket) return;
    ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/kino/ws/' + iid + '/' + n);
    ws.onopen = function () {
      retry = 0;
      send({ t: 'hello', pos: v.currentTime > 1 ? v.currentTime : resume });
      send({ t: 'ping', c: performance.now() });
      clearInterval(pingTimer);
      pingTimer = setInterval(function () { send({ t: 'ping', c: performance.now() }); }, 10000);
    };
    ws.onmessage = onMsg;
    ws.onclose = function (e) {
      clearInterval(pingTimer);
      ws = null;
      if (!room || e.code === 4403) return;
      retry = Math.min(retry + 1, 6);
      setTimeout(connect, 1000 * retry);
    };
  }
  function setRoom(on) {
    room = on;
    localStorage.setItem('kino-solo', on ? '0' : '1');
    roomBtn.setAttribute('aria-pressed', on ? 'true' : 'false');
    roomBtn.textContent = on ? '👥 Разом' : '👤 Сам(-а)';
    if (on) connect();
    else { st = null; if (ws) ws.close(); v.playbackRate = 1; over.hidden = true; showPeers([]); }
  }
  roomBtn.addEventListener('click', function () { setRoom(!room); });
  setRoom(room);
})();
