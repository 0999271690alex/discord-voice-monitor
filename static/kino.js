/* Кінозал: пошук у каталозі, очікування входу через ЛС, плеєр і спільний перегляд. */
var KINO_SEEK_BACK = 5, KINO_SEEK_FWD = 15;   // крок перемотки в плеєрі, секунд: стрілки, мультимедійні кнопки телефона
function kinoSeekSteps(seekBy) {
  function move(dir) { seekBy(dir < 0 ? -KINO_SEEK_BACK : KINO_SEEK_FWD); }
  if ('mediaSession' in navigator) {
    try { navigator.mediaSession.setActionHandler('seekbackward', function () { move(-1); }); } catch (e) {}
    try { navigator.mediaSession.setActionHandler('seekforward', function () { move(1); }); } catch (e) {}
  }
  return move;
}

// Гучність і «без звуку» — одні на всі плеєри сайту: kino-vol (0…1) і kino-muted. Зберігаємо лише те, що змінила людина:
// власне відновлення теж дає volumechange, але стан тоді збігається з тим, що ми щойно виставили.
// native — плеєр зі стандартними кнопками браузера: на телефоні в них нема повзунка, тож гучність там не занижуємо.
function kinoVolume(v, native) {
  function get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }
  function put(k, x) { try { localStorage.setItem(k, x); } catch (e) {} }
  var x = parseFloat(get('kino-vol')), off = get('kino-muted') === '1';
  x = isFinite(x) ? Math.max(0, Math.min(1, x)) : 1;
  if (x === 0) {                                      // повзунок у нулі — це «без звуку», а не тиша, яку нема чим повернути
    x = 1; off = true; put('kino-vol', '1'); put('kino-muted', '1');
  }
  if (!(native && window.matchMedia && matchMedia('(pointer: coarse)').matches)) v.volume = x;
  v.muted = off;
  var vol = v.volume, muted = v.muted;                // iPhone гучність не міняє: памʼятаємо справжню, а не бажану
  v.addEventListener('volumechange', function () {
    if (v.volume !== vol) { vol = v.volume; put('kino-vol', String(vol)); }
    if (v.muted !== muted) { muted = v.muted; put('kino-muted', muted ? '1' : '0'); }
  });
}

// Значки й дрібні помічники своєї панелі плеєра (фільм/серія та роздача).
function kinoPanelKit() {
  function svg(d, cls) {
    return '<svg class="kp-ic' + (cls ? ' ' + cls : '') + '" viewBox="0 0 24 24" aria-hidden="true" focusable="false">' + d + '</svg>';
  }
  function seekIcon(sec, back) {
    return svg('<g' + (back ? '' : ' transform="matrix(-1,0,0,1,24,0)"') + '><path d="M5 9a8 8 0 11-1 5M5 4v5h5"/></g>' +
      '<text x="12.5" y="16" text-anchor="middle">' + sec + '</text>');
  }
  var IC = {
    play: svg('<path d="M7 5l12 7-12 7z" class="kp-fill"/>', 'kp-i-play'),
    pause: svg('<path d="M8 5v14M16 5v14" class="kp-thick"/>', 'kp-i-pause'),
    vol: svg('<path d="M4 9v6h4l5 4V5L8 9z"/><path d="M16 9a4 4 0 010 6M19 7a8 8 0 010 10"/>', 'kp-i-vol'),
    mute: svg('<path d="M4 9v6h4l5 4V5L8 9z"/><path d="M17 9.500l5 5M22 9.500l-5 5"/>', 'kp-i-mute'),
    ear: svg('<path d="M4 15v-3a8 8 0 0116 0v3"/><rect x="3" y="14" width="4" height="6" rx="1.500"/><rect x="17" y="14" width="4" height="6" rx="1.500"/>'),
    duo: svg('<circle cx="9" cy="8" r="3.200"/><path d="M3 20c0-4 2.500-6 6-6s6 2 6 6"/><path d="M15.500 5a3.200 3.200 0 010 6M17 14.300c2.600.6 4 2.700 4 5.700"/>', 'kp-i-duo'),
    one: svg('<circle cx="12" cy="8" r="3.500"/><path d="M5 20c0-4 3-6 7-6s7 2 7 6"/>', 'kp-i-one'),
    gear: svg('<path d="M19.34 10.03L22.27 10.37V13.63L19.34 13.97L18.58 15.8L20.41 18.11L18.11 20.41L15.8 18.58L13.97 19.34L13.63 22.27H10.37L10.03 19.34L8.2 18.58L5.89 20.41L3.59 18.11L5.42 15.8L4.66 13.97L1.73 13.63V10.37L4.66 10.03L5.42 8.2L3.59 5.89L5.89 3.59L8.2 5.42L10.03 4.66L10.37 1.73H13.63L13.97 4.66L15.8 5.42L18.11 3.59L20.41 5.89L18.58 8.2Z"/><circle cx="12" cy="12" r="3.200"/>'),
    pip: svg('<rect x="3" y="5" width="18" height="14" rx="2"/><rect x="12" y="12" width="7" height="5" class="kp-fill"/>'),
    fs: svg('<path d="M4 9V4h5M15 4h5v5M20 15v5h-5M9 20H4v-5"/>', 'kp-i-fs'),
    fsx: svg('<path d="M9 4v5H4M15 4v5h5M15 20v-5h5M9 20v-5H4"/>', 'kp-i-fsx'),
    ep: svg('<path d="M4 4h16v16H4zM8 4v16M16 4v16M4 9h4M4 15h4M16 9h4M16 15h4"/>')
  };
  function el(tag, cls, html) {
    var x = document.createElement(tag);
    if (cls) x.className = cls;
    if (html) x.innerHTML = html;
    return x;
  }
  function btn(cls, label, html) {
    var b = el('button', cls, html);
    b.type = 'button';
    if (label) { b.setAttribute('aria-label', label); b.title = label; }
    return b;
  }
  function attr(x, name, value) { if (x.getAttribute(name) !== value) x.setAttribute(name, value); }
  function text(x, value) { if (x.textContent !== value) x.textContent = value; }
  function show(x, on) { if (x.hidden === !!on) x.hidden = !on; }
  return { IC: IC, seekIcon: seekIcon, el: el, btn: btn, attr: attr, text: text, show: show };
}

(function () {
  // смуга фільму: колір постера (CSP не дає inline-стилів — ставимо змінну з JS)
  var hero = document.getElementById('khero');
  if (hero && /^#[0-9a-f]{6}$/i.test(hero.dataset.tint || '')) hero.style.setProperty('--tint', hero.dataset.tint);

  // трейлер на сторінці без плеєра (роздачі роздавача) — плеєрна версія нижче ще й ставить відео на паузу
  var tr0 = document.getElementById('ktrailer');
  if (tr0 && !document.getElementById('kp')) tr0.addEventListener('click', function () {
    var f = document.createElement('iframe');
    f.referrerPolicy = 'strict-origin-when-cross-origin';
    f.src = 'https://www.youtube-nocookie.com/embed/' + encodeURIComponent(tr0.dataset.yt) + '?autoplay=1&rel=0';
    f.title = 'Трейлер';
    f.className = 'k-trframe';
    f.allow = 'autoplay; encrypted-media; picture-in-picture; fullscreen';
    f.allowFullscreen = true;
    tr0.replaceWith(f);
  });

  'use strict';
  if (window.KinoTV) {                  // у програмі — лише кінозал, без решти сайту
    document.documentElement.classList.add('app');
    if (window.KinoTV.isTv()) document.documentElement.classList.add('tv');
    document.addEventListener('DOMContentLoaded', function () {
      document.querySelectorAll('a.brand').forEach(function (a) { a.href = '/kino'; });
    });
    // шапки сайту в програмі нема — своя кнопка «назад» (на ТБ до неї — стрілкою ▲ з верху сторінки)
    if (location.pathname !== '/kino') {
      var back = document.createElement('a');
      back.className = 'k-btn k-appback';
      back.href = '/kino';
      back.textContent = '← Назад';
      back.addEventListener('click', function (e) {
        if (history.length > 1) { e.preventDefault(); history.back(); }
      });
      var host = document.querySelector('main') || document.body;
      host.insertBefore(back, host.firstChild);
    }
  }

  // ── Оновлення програми (сторінка /kino/app у самій програмі, з версії 1.2) ──
  var upd = document.getElementById('kupd');
  if (upd && window.KinoTV && window.KinoTV.update) {
    var updS = document.getElementById('kupds');
    window.kinoUpd = function (text, done) {      // програма повідомляє, як іде
      if (updS) updS.textContent = text;
      upd.disabled = !done;
    };
    upd.addEventListener('click', function () { upd.disabled = true; window.KinoTV.update(); });
    upd.focus();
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
    // пульт: ↓ або OK у полі пошуку — одразу на перший знайдений постер (не треба виходити з поля «Назад»)
    q.addEventListener('keydown', function (e) {
      if (e.key !== 'ArrowDown' && e.key !== 'Enter') return;
      var first = Array.prototype.find.call(document.querySelectorAll('#kgrid .k-cell'), function (c) { return !c.hidden; });
      var link = first && first.querySelector('.k-film');
      if (link) { e.preventDefault(); q.blur(); link.focus(); }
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
    f.addEventListener('submit', function (e) { if (!confirm(f.dataset.confirm || 'Видалити з кінозалу? Файли зітруться.')) e.preventDefault(); });
  });

  // ── Очікування підтвердження входу ────────────────────────────────────────
  var kw = document.getElementById('kwait');
  if (kw) {
    var msg = document.getElementById('kwaitmsg');
    var tick = function () {
      fetch('/kino/login/check', { cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (d) {
        if (d.state === 'ok') { location.href = d.next === '/' ? '/' : '/kino'; return; }
        if (d.state === 'no') { msg.textContent = 'Вхід відхилено в Discord.'; setTimeout(function () { location.reload(); }, 800); return; }
        if (d.state === 'expired') { msg.textContent = 'Час вийшов — спробуй ще раз.'; setTimeout(function () { location.reload(); }, 800); return; }
        setTimeout(tick, 2000);
      }).catch(function () { setTimeout(tick, 4000); });
    };
    setTimeout(tick, 2000);
  }

  // ── Керування: живий прогрес, Толока з попередженням, «зачекай» на кнопках ─
  var kitems = document.getElementById('kitems');
  if (kitems && kitems.querySelector('[data-state="meta"],[data-state="downloading"],[data-state="processing"]')) {
    var poll = function () {
      fetch('/kino/api/progress', { cache: 'no-store' }).then(function (r) { return r.json(); }).then(function (d) {
        var busy = false, changed = false;
        (d.items || []).forEach(function (it) {
          var li = kitems.querySelector('[data-id="' + it.id + '"]');
          if (!li) return;
          if (li.dataset.state !== it.state) { changed = true; return; }
          var st = li.querySelector('.k-st'), bar = li.querySelector('.k-pbar'), i = bar && bar.querySelector('i');
          if (st) { st.textContent = it.text; if (it.title) st.title = it.title; else st.removeAttribute('title'); }
          if (bar) { bar.hidden = !it.bar; bar.classList.toggle('paused', !!it.paused); i.className = 'w' + Math.max(0, Math.min(100, it.pct)); }
          if (['meta', 'downloading', 'processing'].indexOf(it.state) >= 0) busy = true;
        });
        if (changed) { location.reload(); return; }           // готово / помилка — оновити кнопки
        if (busy) setTimeout(poll, 5000);
      }).catch(function () { setTimeout(poll, 15000); });
    };
    setTimeout(poll, 5000);
  }
  document.querySelectorAll('a.k-tl').forEach(function (a) {
    a.addEventListener('click', function (e) {
      if (localStorage.getItem('kino-tl-ok') === '1') return;
      e.preventDefault();
      var li = a.closest('li'), old = li.querySelector('.k-tlwarn');
      if (old) { old.remove(); return; }
      var box = document.createElement('div');
      box.className = 'k-tlwarn';
      box.setAttribute('role', 'alert');
      var p = document.createElement('p');
      p.textContent = '🔒 Толока показує роздачі лише залогіненим. Якщо ти не увійшов на toloka.to — побачиш сторінку входу.';
      var go = document.createElement('a');
      go.href = a.href; go.target = '_blank'; go.rel = 'noopener noreferrer'; go.className = 'k-btn'; go.textContent = 'Відкрити Толоку';
      var no = document.createElement('button');
      no.type = 'button'; no.className = 'k-x'; no.textContent = 'Скасувати';
      var lab = document.createElement('label');
      var cb = document.createElement('input');
      cb.type = 'checkbox';
      lab.appendChild(cb); lab.appendChild(document.createTextNode(' більше не питати'));
      go.addEventListener('click', function () { if (cb.checked) localStorage.setItem('kino-tl-ok', '1'); box.remove(); });
      no.addEventListener('click', function () { box.remove(); });
      var row = document.createElement('div');
      row.className = 'k-tlrow';
      row.appendChild(go); row.appendChild(no); row.appendChild(lab);
      box.appendChild(p); box.appendChild(row);
      li.appendChild(box);
      go.focus();
    });
  });
  document.querySelectorAll('form.k-get, form.k-find').forEach(function (f) {
    f.addEventListener('submit', function () {
      var b = f.querySelector('button[type=submit]');
      if (!b) return;
      setTimeout(function () {                      // після відправки — щоб форма встигла піти
        b.disabled = true;
        b.textContent = f.classList.contains('k-find') ? 'Шукаю…' : f.closest('.kn-wt') ? 'Беру…' : 'Беру торент…';
        if (!f.classList.contains('k-find')) {
          document.querySelectorAll('form.k-get button').forEach(function (x) { x.disabled = true; });
          var li = f.closest('li, .kn-wt');
          if (li) li.classList.add('k-picked');
        }
      }, 0);
    });
  });

  // ── Рулетка бажаного: барабан крутиться і зупиняється на тому, що випало ──
  var reel = document.getElementById('kreel'), won = document.getElementById('kwon');
  if (reel) {
    var names = [];
    try { names = JSON.parse(reel.dataset.names || '[]'); } catch (x) { names = []; }
    var slot = reel.querySelector('span') || reel.appendChild(document.createElement('span'));
    var spin = function (target, done) {
      if (!names.length) { if (done) done(); return; }
      reel.hidden = false;
      reel.classList.add('on');
      var steps = 26 + Math.floor(Math.random() * 8), k = 0;
      var tick = function () {
        k++;
        slot.textContent = (k >= steps && target) ? target : names[Math.floor(Math.random() * names.length)];
        if (k >= steps) { reel.classList.remove('on'); reel.classList.add('stop'); if (done) done(); return; }
        setTimeout(tick, 40 + Math.pow(k / steps, 3) * 380);   // сповільнюється під кінець
      };
      tick();
    };
    if (won) {                                   // щойно прокрутили — показати, як випало
      won.hidden = true;
      spin(won.dataset.title, function () { won.hidden = false; won.classList.add('k-pop'); });
    }
    var rf = document.getElementById('krollf');
    if (rf) rf.addEventListener('submit', function (e) {
      if (rf.dataset.go) return;
      e.preventDefault();
      rf.querySelector('button').disabled = true;
      rf.querySelector('button').textContent = 'Крутиться…';
      rf.dataset.go = '1';
      spin(null, function () { rf.submit(); });
    });
  }

  // «відкрити у VLC» на Android: intent:// — Chrome сам відкриє VLC, а якщо його нема — Play Маркет
  if (/Android/i.test(navigator.userAgent)) {
    var vl = document.querySelectorAll('a[href^="vlc://"]');
    for (var vi = 0; vi < vl.length; vi++) {
      var tu = vl[vi].getAttribute('href').slice(6), m = /^(https?):\/\/(.+)$/.exec(tu);
      if (m) vl[vi].setAttribute('href', 'intent://' + m[2] + '#Intent;scheme=' + m[1] +
        ';type=video/*;package=org.videolan.vlc;end');
    }
  }

  // Роздача в програмі 1.7+: оригінал грає рідний програвач, кімната «Разом» своя для роздачі
  var sps = document.querySelectorAll('.k-seedplay');
  for (var si = 0; si < sps.length; si++) {
    sps[si].addEventListener('click', function () {
      if (window.KinoTV && window.KinoTV.playSeed) window.KinoTV.playSeed(this.dataset.h, +this.dataset.i);
    });
  }
  if (sps.length && window.KinoTV && window.KinoTV.isTv()) sps[0].focus();

  // ── Плеєр ─────────────────────────────────────────────────────────────────
  var kp = document.getElementById('kp');
  if (!kp) return;
  if (window.KinoTV) {                  // програма для телевізора: грає власний програвач Android
    kp.textContent = '';
    var tvb = document.createElement('button');
    tvb.type = 'button';
    tvb.className = 'k-tvplay';
    tvb.innerHTML = '<svg class="kn-ic" width="18" height="18" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7 4l13 8-13 8z"/></svg>Дивитись';
    tvb.addEventListener('click', function () { window.KinoTV.play(+kp.dataset.iid, +kp.dataset.n); });
    kp.appendChild(tvb);
    tvb.focus();
    return;
  }
  var v = document.getElementById('kv');
  if (v) kinoVolume(v, true);
  var src = kp.dataset.src, iid = +kp.dataset.iid, n = +kp.dataset.n;
  var dur0 = +kp.dataset.dur, resume = +kp.dataset.resume, me = kp.dataset.me, nextN = kp.dataset.next;
  // Автоматичний перехід кімнати починає наступну серію спочатку, а не зі збереженої особистої позиції.
  // Вже зайнята кімната все одно поверне власну позицію при підключенні.
  try {
    var pageUrl = new URL(location.href);
    if (pageUrl.searchParams.get('next_room') === '1') {
      resume = 0;
      pageUrl.searchParams.delete('next_room');
      history.replaceState(history.state, '', pageUrl.pathname + pageUrl.search + pageUrl.hash);
    }
  } catch (x) {}
  // Вийшли з повного екрана після зміни серії без переходу — сторінку перезавантажили (див. leftFs): стаємо на те саме місце.
  var fsBack = null;
  try {
    fsBack = JSON.parse(sessionStorage.getItem('kino-fs-back') || 'null');
    sessionStorage.removeItem('kino-fs-back');
  } catch (x) {}
  if (fsBack && (fsBack.u !== location.pathname + location.search || !(Date.now() - fsBack.at < 30000))) fsBack = null;
  if (fsBack && fsBack.t > 0) resume = fsBack.t;
  var rejoinPlay = !!(fsBack && fsBack.play);   // сам у кімнаті: сервер її вже забув і створить з нашого hello — «грає», не пауза
  // Серія без виходу з повного екрана (swapEpisode унизу):
  var switching = null;               // адреса серії, яку саме вантажимо в той самий <video>
  var switchHref = '';                // вона ж для звичайного переходу, якщо в плеєрі не вийде
  var epGen = 0;                      // номер серії в плеєрі: відповіді й таймери попередньої відкидаються
  var switched = false;               // решта сторінки вже від іншої серії — після повного екрана перезавантажити
  var shownUrl = location.pathname + location.search;   // адреса серії, що зараз у плеєрі
  var nextTimer = 0;                  // відлік «Наступна серія за 5 секунд»
  var over = document.getElementById('kover'), overText = document.getElementById('kovertext');
  var goBtn = document.getElementById('kgo'), toastEl = document.getElementById('ktoast');
  var aSel = document.getElementById('kaudio'), sSel = document.getElementById('ksubs');
  var roomBtn = document.getElementById('kroom'), peersEl = document.getElementById('kpeers');   // roomBtn — група «Разом / Сам(-а)»
  var modeBtns = document.querySelectorAll('button[data-room]');
  var followsEpisodes = true, followBtn = document.getElementById('kfollow');
  try { followsEpisodes = localStorage.getItem('kino-follow-episodes') !== '0'; } catch (x) {}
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

  // ── Реакції: вилітають у всіх, хто дивиться разом; пишуться в теплову карту ──
  var flies = document.getElementById('kflies'), reactBar = document.getElementById('kreacts');
  var heat = document.getElementById('kheat');
  function fly(e, name) {
    if (!flies) return;
    var el = document.createElement('span');
    el.className = 'k-fly';
    el.textContent = e;
    if (name) { var nm = document.createElement('small'); nm.textContent = name; el.appendChild(nm); }
    el.style.left = (6 + Math.random() * 82) + '%';
    el.style.setProperty('--dx', (Math.random() * 80 - 40).toFixed(0) + 'px');
    el.style.setProperty('--rot', (Math.random() * 50 - 25).toFixed(0) + 'deg');
    flies.appendChild(el);
    setTimeout(function () { el.remove(); }, 3200);
  }
  function bump(pos) {                     // жива теплова карта: стовпчик росте одразу
    if (!heat) return;
    var d = +heat.dataset.dur, nb = +heat.dataset.buckets;
    if (!d) return;
    var cells = heat.querySelectorAll('.k-hb'), i = Math.min(nb - 1, Math.max(0, Math.floor(pos / (d / nb))));
    var c = cells[i];
    if (!c) return;
    c.dataset.c = String(+c.dataset.c + 1);
    var peak = 1;
    cells.forEach(function (x) { peak = Math.max(peak, +x.dataset.c); });
    cells.forEach(function (x) {
      var k = +x.dataset.c, lvl = k ? Math.max(1, Math.round(8 * k / peak)) : 0;
      x.className = 'k-hb h' + lvl;
    });
  }
  var lastReact = 0;
  function react(e) {
    var now = performance.now();
    if (now - lastReact < 350) return;     // не частіше ~3 на секунду
    lastReact = now;
    if (room && ws && ws.readyState === 1) {
      ws.send(JSON.stringify({ t: 'react', e: e }));       // сервер розішле всім, і нам теж
    } else {
      fly(e, '');
      bump(v.currentTime);
      fetch('/kino/api/react', { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ iid: iid, n: n, pos: v.currentTime, e: e }) }).catch(function () {});
    }
  }
  if (reactBar) {
    var emojis = [];
    reactBar.querySelectorAll('button[data-e]').forEach(function (b) {
      emojis.push(b.dataset.e);
      b.addEventListener('click', function () { react(b.dataset.e); });
    });
    document.addEventListener('keydown', function (ev) {
      if (ev.target && /INPUT|SELECT|TEXTAREA/.test(ev.target.tagName)) return;
      if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
      var k = ev.key >= '1' && ev.key <= '9' ? +ev.key - 1 : -1;
      if (k >= 0 && emojis[k]) { ev.preventDefault(); react(emojis[k]); }
    });
    var fsBtn = document.getElementById('kfs');
    if (fsBtn) {
      if (!kp.requestFullscreen) fsBtn.hidden = true;
      var toggleFs = function () {
        if (document.fullscreenElement) document.exitFullscreen().catch(function () {});
        else kp.requestFullscreen().catch(function () {});
      };
      fsBtn.addEventListener('click', toggleFs);
    }
  }
  // Повний екран (наша кнопка #kfs АБО вбудована кнопка Chrome на самому відео): коли мишка спокійна 3 с і відео грає,
  // ховаємо емодзі й саму вбудовану панель Chrome — вона сама ховається не завжди (мишка над нею, пауза мишкою).
  // Панель ховає CSS (.k-idle → video::-webkit-media-controls), а НЕ v.controls=false: коли на весь екран саме відео,
  // Chrome усе одно показує панель, а зміна атрибута лише будить її — вона ховалась сама і за 0,5 с поверталась назавжди.
  (function () {
    var idleT = 0, mouseDown = false, hidAt = 0, lx = -1, ly = -1;
    function inFs() { return document.fullscreenElement === kp || document.fullscreenElement === v; }
    document.addEventListener('pointerdown', function () { mouseDown = true; }, true);
    document.addEventListener('pointerup', function () { mouseDown = false; }, true);
    document.addEventListener('pointercancel', function () { mouseDown = false; }, true);
    window.addEventListener('blur', function () { mouseDown = false; });
    var wake = function () {
      kp.classList.remove('k-idle');
      clearTimeout(idleT);
      if (inFs()) idleT = setTimeout(function () {
        if (v.paused) return;
        if (mouseDown) { wake(); return; }       // тягнуть повзунок — не ховати, перевірити знову за 3 с
        hidAt = Date.now();
        kp.classList.add('k-idle');
      }, 3000);
    };
    // після ховання Chrome може слати «фальшиву» mousemove з тими самими координатами (змінилась розмітка) — її ігноруємо
    kp.addEventListener('mousemove', function (e) {
      if (e.clientX === lx && e.clientY === ly) return;
      lx = e.clientX; ly = e.clientY;
      if (Date.now() - hidAt < 250) return;
      wake();
    }, { passive: true });
    ['pointerdown', 'touchstart'].forEach(function (e) { kp.addEventListener(e, wake, { passive: true }); });
    document.addEventListener('fullscreenchange', function () { mouseDown = false; wake(); });
    // клавіші пробіл/k/←/→ глушаться вище в capture-фазі й до kp не доходять — будимо панель тут
    window.addEventListener('keydown', function () { if (inFs()) wake(); }, true);   // window-capture спрацьовує раніше за будь-які обробники на document
    v.addEventListener('pause', wake);
    v.addEventListener('play', wake);
  })();
  if (heat) heat.parentNode.addEventListener('click', function (ev) {   // клік по карті — туди
    var b = ev.target.closest('[data-t]');
    if (!b) return;
    v.currentTime = +b.dataset.t;
    if (v.paused) v.play().catch(function () {});
    kp.scrollIntoView({ behavior: 'smooth', block: 'center' });
  });

  // джерело відео
  // swFail: поки йде перемикання якості, фатальна помилка нового джерела не «лікується», а скасовує перемикання
  var swFail = null;
  function startHls(url, startPos) {
    if (hls) { try { hls.destroy(); } catch (x) {} hls = null; }
    var h = hls = new window.Hls({ enableWorker: false, startPosition: startPos > 0 ? startPos : -1, maxBufferLength: 40,
                                   backBufferLength: 60, capLevelToPlayerSize: false });
    h.loadSource(url);
    h.attachMedia(v);
    h.on(window.Hls.Events.ERROR, function (e, d) {
      if (h !== hls) return;
      if (d && (d.details === 'bufferSeekOverHole' || d.details === 'bufferAppendNoProgress'))
        diag('hole', +d.hole || 0, d.details);     // дірка в буфері (відкинутий сегмент): у журнал сервера
      if (!d.fatal) return;
      plErr++;
      if (swFail) { swFail('hls'); return; }
      if (d.type === window.Hls.ErrorTypes.NETWORK_ERROR) { toast('Мережа гальмує — пробую ще…'); h.startLoad(); }
      else if (d.type === window.Hls.ErrorTypes.MEDIA_ERROR) { h.recoverMediaError(); }
      else { toast('Не вдалося відтворити — спробуй VLC'); }
    });
    h.on(window.Hls.Events.AUDIO_TRACKS_UPDATED, function () { pickAudio(); });
    h.on(window.Hls.Events.FRAG_LOADED, function (e, d) {      // для діагностики зависань: останній завантажений фрагмент
      if (d && d.frag && h === hls && typeof d.frag.sn === 'number') lastFrag = 'F' + d.frag.sn;
    });
  }
  function attach() {                   // джерело поточної серії: і на щойно відкритій сторінці, і після зміни серії в плеєрі
    if (window.Hls && window.Hls.isSupported()) {
      startHls(src, resume);
    } else if (nativeHls) {
      v.src = src;
      v.addEventListener('loadedmetadata', function () { if (resume > 0 && !st) v.currentTime = resume; pickAudio(); }, { once: true });
    } else {
      toast('Браузер не вміє HLS — відкрий у VLC');
    }
  }
  attach();

  // озвучка й субтитри (запам'ятовуємо вибір для фільму)
  var aKey, sKey, aNameKey, sNameKey;
  function prefKeys() {
    aKey = 'kino-a-' + iid; sKey = 'kino-s3-' + iid;     // s3: порядок доріжок змінено (Forced першим) — старі збережені номери не підходять
    aNameKey = 'kino-a2-' + iid; sNameKey = 'kino-s4-' + iid;
  }
  prefKeys();
  function showSels() {
    aSel.parentNode.hidden = aSel.options.length < 2;
    sSel.parentNode.hidden = sSel.options.length < 2;
  }
  showSels();
  function setAudio(i) {
    if (hls) { if (hls.audioTracks.length > i) hls.audioTrack = i; }
    else if (v.audioTracks) { for (var k = 0; k < v.audioTracks.length; k++) v.audioTracks[k].enabled = (k === i); }
  }
  // Озвучку теж зберігаємо НАЗВОЮ (kino-a2-), а не номером: порядок доріжок у серіях різний. Запасний підбір не перезаписує збережене.
  function audioLabel(i) { var o = aSel.querySelector('option[value="' + i + '"]'); return o ? o.textContent : ''; }
  function audioFind(name) {                     // та сама назва → та сама без «| студія» → та сама мова
    if (!name) return null;
    var opts = [].slice.call(aSel.options);
    var base = function (s) { return s.split(' | ')[0]; }, lang = function (s) { return s.split(' · ')[0]; };
    var hit = opts.filter(function (o) { return o.textContent === name; })[0] ||
              opts.filter(function (o) { return base(o.textContent) === base(name); })[0] ||
              opts.filter(function (o) { return lang(o.textContent) === lang(name); })[0];
    return hit ? hit.value : null;
  }
  function pickAudio() {
    var saved = null;
    try {
      saved = localStorage.getItem(aNameKey);
      if (saved === null) {                      // старий запис номером — переводимо в назву один раз
        var old = localStorage.getItem(aKey);
        if (old !== null && aSel.querySelector('option[value="' + old + '"]')) { saved = audioLabel(old); localStorage.setItem(aNameKey, saved); }
      }
    } catch (x) {}
    var hit = saved ? audioFind(saved) : null;
    if (hit !== null) { aSel.value = hit; setAudio(+hit); }
    else if (hls && hls.audioTrack >= 0) aSel.value = String(hls.audioTrack);
  }
  aSel.addEventListener('change', function () {
    try { localStorage.setItem(aNameKey, audioLabel(aSel.value)); } catch (x) {}
    setAudio(+aSel.value);
  });
  // Вибір субтитрів зберігаємо НАЗВОЮ доріжки, а не номером: у серіалу набір і порядок доріжок різний від серії до серії
  // (k8: у с.1 №2 — «English · Forced», в інших — «Українська · Full»), і номер вмикав то повні, то майже порожні «Forced».
  var subsWant = -1;
  function subsLabel(i) { var o = sSel.querySelector('option[value="' + i + '"]'); return o ? o.textContent : ''; }
  function subsFind(name) {                      // та сама назва → та сама без «| студія» → та сама мова, повні раніше за Forced
    if (!name) return null;
    var opts = [].slice.call(sSel.options).filter(function (o) { return +o.value >= 0; });
    var base = function (s) { return s.split(' | ')[0]; }, lang = function (s) { return s.split(' · ')[0]; };
    var forced = function (o) { return /forced|написи|signs|примусов/i.test(o.textContent); };
    var hit = opts.filter(function (o) { return o.textContent === name; })[0] ||
              opts.filter(function (o) { return base(o.textContent) === base(name); })[0] ||
              opts.filter(function (o) { return lang(o.textContent) === lang(name) && !forced(o); })[0] ||
              opts.filter(function (o) { return lang(o.textContent) === lang(name); })[0];
    return hit ? hit.value : null;
  }
  function subsSave(i) {
    try { localStorage.setItem(sNameKey, i >= 0 ? subsLabel(i) : ''); } catch (x) {}
  }
  function setSubs(i) {
    subsWant = i;
    for (var k = 0; k < v.textTracks.length; k++) v.textTracks[k].mode = (k === i) ? 'showing' : 'disabled';
  }
  function pickSubs() {
    var sSaved = null;
    try {
      sSaved = localStorage.getItem(sNameKey);
      if (sSaved === null) {                       // старий запис номером (s3) — переводимо в назву один раз
        var old = localStorage.getItem(sKey);
        if (old !== null && sSel.querySelector('option[value="' + old + '"]')) { sSaved = +old >= 0 ? subsLabel(old) : ''; localStorage.setItem(sNameKey, sSaved); }
      }
    } catch (x) {}
    var sPick = sSaved ? subsFind(sSaved) : null;
    if (sPick !== null) sSel.value = sPick;
    setSubs(+sSel.value);
  }
  pickSubs();
  v.textTracks.addEventListener && v.textTracks.addEventListener('change', function () {
    var on = -1;
    for (var k = 0; k < v.textTracks.length; k++) if (v.textTracks[k].mode === 'showing' && sSel.querySelector('option[value="' + k + '"]')) on = k;
    sSel.value = String(on);
    // доріжку змінили не ми, а меню «CC» самого Chrome (на весь екран наш список не видно) — теж запам'ятати
    if (on !== subsWant) { subsWant = on; subsSave(on); }
  });
  sSel.addEventListener('change', function () { subsSave(+sSel.value); setSubs(+sSel.value); });

  // скільки справді переглянуто: 10-секундні шматки, де відео грало хоча б 5 с (перемотка не рахується)
  var segAcc = {}, segDone = [], lastT = null;
  v.addEventListener('timeupdate', function () {
    var t = v.currentTime;
    if (lastT !== null && !v.paused && !v.seeking) {
      var dt = t - lastT;
      if (dt > 0 && dt < 2) {
        var b = Math.floor(lastT / 10);
        segAcc[b] = (segAcc[b] || 0) + dt;
        if (segAcc[b] >= 5 && segDone.indexOf(b) < 0) segDone.push(b);
      }
    }
    lastT = t;
  });
  v.addEventListener('seeking', function () { lastT = null; });

  // Замір для сторінки «Хто дивиться»: запас наперед, швидкість завантаження (як її бачить hls.js), якість і
  // скільки було фатальних помилок з минулого разу. Їде разом із позицією — окремих запитів нема.
  var plErr = 0;
  v.addEventListener('error', function () { plErr++; });
  function playerStat() {
    var o = {}, t = v.currentTime || 0, b = v.buffered;
    for (var i = 0; i < b.length; i++) if (t >= b.start(i) - 0.5 && t <= b.end(i)) o.buf = Math.max(0, Math.round(b.end(i) - t));
    if (hls && lastFrag && hls.bandwidthEstimate > 0) o.kbit = Math.round(hls.bandwidthEstimate / 1000);
    if (v.videoHeight) o.h = v.videoHeight;
    if (plErr) { o.err = plErr; plErr = 0; }
    return o;
  }

  // позиція: зберігаємо кожні 15 с і при паузі/закритті
  var lastSave = 0;
  function save(force) {
    var d = isFinite(v.duration) && v.duration > 0 ? v.duration : dur0;
    if (!d || v.currentTime < 2) return;      // хоч пару секунд глянув — уже глядач
    var now = Date.now();
    if (!force && now - lastSave < 15000) return;
    lastSave = now;
    var body = JSON.stringify({ iid: iid, n: n, pos: Math.min(v.currentTime, d), dur: d, seen: segDone, pl: playerStat() });
    if (force && navigator.sendBeacon) navigator.sendBeacon('/kino/api/pos', new Blob([body], { type: 'application/json' }));
    else fetch('/kino/api/pos', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body, keepalive: true }).catch(function () {});
  }
  v.addEventListener('timeupdate', function () { save(false); });
  window.addEventListener('pagehide', function () { save(true); });
  document.addEventListener('visibilitychange', function () { if (document.hidden) save(true); });

  // заставка серіалу: сервер знайшов однаковий звук на початку серій — пропонуємо перескочити
  // (у кімнаті це звичайна перемотка, тож перескакують усі разом)
  var skipBtn = document.getElementById('kskip');
  var intro = null;                     // [звідки, до] заставки поточної серії
  function readIntro() {
    var x = (kp.dataset.intro || '').split(',').map(Number);
    intro = x.length === 2 && x[1] > x[0] ? x : null;
  }
  readIntro();
  if (skipBtn) {
    v.addEventListener('timeupdate', function () {
      if (!intro) return;
      var t = v.currentTime;
      skipBtn.hidden = !(t >= intro[0] - 1 && t < intro[1] - 1);
    });
    skipBtn.addEventListener('click', function () {
      if (!intro) return;
      v.currentTime = intro[1];
      skipBtn.hidden = true;
      if (v.paused) v.play();
    });
  }

  // трейлер: YouTube вантажимо лише після кліку (і в режимі без кук)
  var tr = document.getElementById('ktrailer');
  if (tr) tr.addEventListener('click', function () {
    var f = document.createElement('iframe');
    // YouTube відмовляє вбудованому плеєру без Referer (помилка 153), а сайт за замовчуванням його не шле
    // (Referrer-Policy: same-origin). Тут віддаємо лише адресу сайту, без шляху сторінки.
    f.referrerPolicy = 'strict-origin-when-cross-origin';
    f.src ='https://www.youtube-nocookie.com/embed/' + encodeURIComponent(tr.dataset.yt) + '?autoplay=1&rel=0';
    f.title = 'Трейлер';
    f.className = 'k-trframe';
    f.allow = 'autoplay; encrypted-media; picture-in-picture; fullscreen';
    f.allowFullscreen = true;
    if (!v.paused) v.pause();
    tr.replaceWith(f);
  });

  // ⭐ наша оцінка: голос без перезавантаження (відео не зупиняється)
  var rateEl = document.getElementById('krate');
  if (rateEl) rateEl.addEventListener('click', function (ev) {
    var b = ev.target.closest('button[data-s]');
    if (!b) return;
    fetch('/kino/api/rate', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ iid: +rateEl.dataset.iid, n: +rateEl.dataset.n, s: +b.dataset.s, tmdb: rateEl.dataset.tmdb }) })
      .then(function (r) { return r.json(); })
      .then(function (d) { if (d.ok && d.html) rateEl.innerHTML = d.html; })
      .catch(function () {});
  });

  // наступна серія: кнопка з'являється на титрах (останні ~40–90 с)
  var nextBtn = document.getElementById('knext'), nextEl = nextBtn;   // nextEl — та сама кнопка на всі серії в плеєрі
  v.addEventListener('timeupdate', function () {
    if (!nextBtn) return;
    var d = isFinite(v.duration) && v.duration > 0 ? v.duration : dur0;
    // сервер знайшов титри (однакова музика в кінці серій) — з них; ні — останні ~40–90 с
    var from = +kp.dataset.outro || d - Math.min(90, Math.max(40, d * 0.025));
    nextBtn.hidden = !(d > 120 && v.currentTime >= from - 1 && !v.ended);
  });
  if (nextBtn) nextBtn.addEventListener('click', function () { save(true); });
  document.querySelectorAll('.k-nextcard').forEach(function (c) {   // праворуч (ТБ/ПК) і під плеєром (телефон)
    c.addEventListener('click', function () { save(true); });
  });
  // ⏭ системна «наступна»: клавіша на клавіатурі, кнопка в медіапанелі браузера/Windows і на екрані блокування
  // телефону — працює й у браузерному повному екрані, куди сайт своїх кнопок додати не може
  function nextHrefNow() { return kp.dataset.nextHref || (nextN ? '/kino/' + iid + '?n=' + nextN : ''); }
  function bindNextTrack() {
    if (!('mediaSession' in navigator)) return;
    var href = nextHrefNow();
    try {
      navigator.mediaSession.setActionHandler('nexttrack', href ? function () { goEpisode(href); } : null);
    } catch (e) {}
  }
  bindNextTrack();

  // ⧉ Поверх інших програм (картинка в картинці): Chrome/Edge — requestPictureInPicture, Safari — webkit
  var pipBtn = document.getElementById('kpip');
  var pipStd = !!(document.pictureInPictureEnabled && v.requestPictureInPicture);
  var pipWk = typeof v.webkitSetPresentationMode === 'function' &&
    (!v.webkitSupportsPresentationMode || v.webkitSupportsPresentationMode('picture-in-picture'));
  function pipOn() { return pipStd ? document.pictureInPictureElement === v : v.webkitPresentationMode === 'picture-in-picture'; }
  function pipGo(on) {
    try {
      if (pipStd) return on ? v.requestPictureInPicture() : document.exitPictureInPicture();
      if (pipWk) v.webkitSetPresentationMode(on ? 'picture-in-picture' : 'inline');
    } catch (e) {}
  }
  if (pipBtn && (pipStd || pipWk)) {
    pipBtn.hidden = false;
    v.setAttribute('autopictureinpicture', '');          // Safari/Chrome: самі у віконце, коли йдеш на головний екран
    pipBtn.addEventListener('click', function () {
      try { localStorage.setItem('kpip', '1'); } catch (e) {}
      var p = pipGo(!pipOn());
      if (p && p.catch) p.catch(function () { toast('Браузер не дав відкрити віконце'); });
    });
    document.addEventListener('visibilitychange', function () {
      var want = false;
      try { want = localStorage.getItem('kpip') === '1'; } catch (e) {}
      if (document.hidden && want && !v.paused && !pipOn()) {
        var p = pipGo(true);
        if (p && p.catch) p.catch(function () {});
      }
    });
  }
  var stepAt = -1e9;                                    // крок стрілкою чи кнопкою телефона: у кімнату йде завжди, хоч і короткий
  var seekStep = kinoSeekSteps(function (delta) {
    var end = isFinite(v.duration) && v.duration > 0 ? v.duration : dur0;
    if (v.readyState && end > 0) { stepAt = performance.now(); v.currentTime = Math.max(0, Math.min(v.currentTime + delta, end)); }
  });
  // клавіші в плеєрі: пробіл (і k) — пауза/далі, ← — назад на 5 с, → — вперед на 15 с; працює з будь-якого місця сторінки, навіть якщо фокус лишився на кнопці чи посиланні
  document.addEventListener('keydown', function (e) {
    if (e.altKey || e.ctrlKey || e.metaKey || e.shiftKey) return;
    var tag = (e.target || {}).tagName || '';
    if (/INPUT|SELECT|TEXTAREA/.test(tag) || (e.target && e.target.isContentEditable)) return;
    if (e.target && e.target.closest && e.target.closest('.k-qual, .k-spd, .kp-menu')) return;   // меню самі обробляють стрілки й пробіл
    var inPanel = !!(e.target && e.target.closest && e.target.closest('.kp-ui'));
    if (inPanel && tag === 'BUTTON' && (e.key === ' ' || e.key === 'Spacebar')) return;        // пробіл тисне вибрану кнопку панелі
    if (e.key === 'ArrowLeft' || e.key === 'ArrowRight') {
      e.preventDefault();
      e.stopPropagation();                            // обробити до нативних кнопок Chrome
      seekStep(e.key === 'ArrowLeft' ? -1 : 1);
    } else if ((e.key === ' ' || e.key === 'Spacebar' || e.key === 'k')) {
      e.preventDefault();
      e.stopPropagation();
      if (v.paused) { var pr = v.play(); if (pr && pr.catch) pr.catch(function () {}); } else v.pause();
    }
  }, true);
  function mediaTitle(ttl) {                            // назва у віконці, шторці й на екрані блокування
    if (!('mediaSession' in navigator)) return;
    try {
      if (window.MediaMetadata) navigator.mediaSession.metadata = new MediaMetadata({ title: ttl.trim(), artist: 'Кінозал' });
    } catch (e) {}
  }
  mediaTitle((document.querySelector('.k-hero h1, .k-h1') || {}).textContent || document.title);

  // наступна серія
  var autoNextRequested = false, autoNextMoving = false, autoNextTimer = 0;
  function requestAutoNext(attempt) {
    if (autoNextMoving || !room || !followsEpisodes || !v.ended) { autoNextRequested = false; return; }
    send({ t: 'auto_next' });
    if (attempt >= 6) {
      autoNextRequested = false;
      var fb = nextHrefNow();
      if (fb) {                                          // запасний варіант: сервер відмовив — йдемо самі, як без «разом»
        toast('Не вдалося перейти разом. Наступна серія за 5 секунд…');
        clearTimeout(nextTimer);
        nextTimer = setTimeout(function () { nextTimer = 0; if (v.ended && !autoNextMoving) moveTo(fb); }, 5000);
      } else toast('Не вдалося перейти разом. Наступну серію можна вибрати вручну.');
      return;
    }
    autoNextTimer = setTimeout(function () { requestAutoNext(attempt + 1); }, 2500);
  }
  v.addEventListener('ended', function () {
    if (switching) return;
    if (rateEl) { rateEl.classList.add('k-pulse'); rateEl.scrollIntoView({ behavior: 'smooth', block: 'center' }); }
    save(true);
    var href = nextHrefNow();
    if (!href) return;
    if (room && followsEpisodes) {
      if (autoNextRequested) return;
      autoNextRequested = true;
      requestAutoNext(0);
      return;
    }
    toast('Наступна серія за 5 секунд…');
    clearTimeout(nextTimer);
    nextTimer = setTimeout(function () { nextTimer = 0; moveTo(href); }, 5000);
  });

  // ── Спільний перегляд ─────────────────────────────────────────────────────
  // Сервер — джерело правди: {playing, pos}. Свої дії шлемо туди, чужі — застосовуємо.
  var room = localStorage.getItem('kino-solo') !== '1';
  var ws = null, st = null, rtt = 0, blocked = false, retry = 0, pingTimer = 0, who = [];
  if (followBtn) followBtn.addEventListener('click', function () {
    followsEpisodes = !followsEpisodes;
    try { localStorage.setItem('kino-follow-episodes', followsEpisodes ? '1' : '0'); } catch (x) {}
    refreshFollow();
    if (room) send({ t: 'follow_episodes', enabled: followsEpisodes });
  });
  function refreshFollow() {
    if (!followBtn) return;
    followBtn.hidden = !room;
    followBtn.setAttribute('aria-pressed', followsEpisodes ? 'true' : 'false');
  }
  // Стрибок, який зробив сам плеєр (щоб наздогнати інших), — не дія людини: його не розсилаємо.
  // Поки нове місце довантажується, спільна позиція тікає вперед — тому стрибаємо з запасом
  // і не женемося за нею знову, доки попередній стрибок не доїхав (інакше картинка висне по колу).
  var jumping = false, lastJump = 0, lead = 1, jumpTo = 0;
  // Перемикання якості (версії файлу): плеєр сам міняє джерело й повертається на те саме місце. Це не дія людини:
  // у кімнату не шлемо seek/pause/play, підгонка не женеться за кімнатою, поки нове джерело вантажиться.
  // swUntil — «хвіст» після переходу: запізнілі seeking/seeked/play від самого перемикання теж не людські.
  var swBusy = false, swUntil = 0;
  function swQuiet() { return swBusy || !!switching || performance.now() < swUntil; }
  function jump(t, ahead) {
    if (ahead) {
      lead = performance.now() - lastJump < 15000 ? Math.min(lead * 2, 8) : 1;
      t += lead;
    }
    var d = isFinite(v.duration) && v.duration > 0 ? v.duration - 1 : t;
    t = Math.max(0, Math.min(t, d));
    if (Math.abs(t - v.currentTime) < 0.05) return;     // стрибка не буде → не буде й 'seeked': не лишаємо прапор «наш стрибок»
    jumping = true;
    jumpTo = t;
    lastJump = performance.now();
    v.currentTime = t;
  }

  function expected() {
    if (!st) return 0;
    return st.pos + (st.playing ? (performance.now() - st.recv) / 1000 * (st.rate || 1) : 0);
  }
  function send(o) { if (ws && ws.readyState === 1) { ws.send(JSON.stringify(o)); return true; } return false; }
  function goEpisode(href) {
    var dest;
    try { dest = new URL(href, location.href); } catch (x) { return; }
    var match = dest.origin === location.origin && /^\/kino\/(\d+)$/.exec(dest.pathname);
    var target = match && Number(match[1]), ep = dest.searchParams.get('n');
    if (!match || ep === null || !/^\d+$/.test(ep) || (+target === iid && +ep === n)) return;
    save(true);
    var url = dest.pathname + dest.search + dest.hash;
    if (room && send({ t: 'episode_change', iid: +target, n: +ep })) {
      setTimeout(function () { moveTo(url); }, 150);
    } else moveTo(url);
  }
  // Перехід на іншу серію: на весь екран — у тому самому плеєрі, інакше звичайним переходом (як і було).
  function moveTo(href) {
    var u;
    try { u = new URL(href, location.href); } catch (x) { return; }
    var m = /^\/kino\/(\d+)$/.exec(u.pathname), ep = u.searchParams.get('n');
    if (isFs() && window.fetch && window.DOMParser && m && /^\d+$/.test(ep || '')) {
      if (+m[1] !== iid || +ep !== n) swapEpisode(u, +m[1], +ep);
    } else leave(u.pathname + u.search + u.hash);
  }
  var leaving = false;                  // звичайний перехід уже почався — стару сторінку не перезавантажуємо (leftFs)
  function leave(href) { leaving = true; location.href = href; }
  document.addEventListener('click', function (ev) {
    if (ev.defaultPrevented || ev.button !== 0 || ev.ctrlKey || ev.metaKey || ev.shiftKey || ev.altKey) return;
    var a = ev.target.closest && ev.target.closest('a.k-ep2, a.kn-eprow, a.k-nextcard, a#knext');
    if (!a) return;
    if (kp.dataset.series === '1') { ev.preventDefault(); goEpisode(a.href); return; }
    // фільм із кількох частин: посилання звичайні, і лише кнопка в плеєрі на весь екран веде далі без переходу
    if (a.id === 'knext' && isFs()) { ev.preventDefault(); save(true); moveTo(a.href); }
  }, true);
  // для нового вигляду (kino2.js): картка кінця серії шле подію всій кімнаті; false — дивишся сам
  window.knRoomSend = function (o) { if (!room || !ws || ws.readyState !== 1) return false; send(o); return true; };
  // Діагностика для сервера: коли плеєр чекав завантаження або стрибав — щоб знайти, звідки підвисання
  var lastDiag = 0;
  function diag(kind, val, why) {
    if (!room || performance.now() - lastDiag < 2000) return;
    lastDiag = performance.now();
    send({ t: 'diag', k: kind, v: Math.round(val * 10) / 10, w: String(why || '').slice(0, 20), pos: Math.round(v.currentTime) });
  }
  // Зависання (waiting → playing) довше 1 с: у журнал сервера з картиною буфера — «стоїть там, де кінчається скачане».
  // seek — зависання після перемотки (людина чи кімната), stall — саме посеред перегляду. Початкове завантаження
  // (до першого playing) і перемикання якості не рахуємо. Не частіше 1 разу на 5 с і 20 разів за перегляд.
  var stFrom = 0, stSeek = false, stSnap = null, stSent = 0, stLast = -1e9, started = false, lastFrag = '';
  function bufInfo() {
    var parts = [], edge = 0, ct = v.currentTime || 0, b = v.buffered;
    try {
      for (var i = 0; i < b.length && i < 6; i++) {
        var s = b.start(i), e = b.end(i);
        parts.push(Math.round(s) + '-' + Math.round(e));
        if (ct >= s - 0.1 && ct <= e + 0.1 && e - ct <= 0.5) edge = 1;
      }
    } catch (x) {}
    return { b: parts.join('|') || '0-0', e: edge };
  }
  function stallSnap() {
    var s = bufInfo(), q = null;
    try { q = v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality() : null; } catch (x) {}
    s.f = q ? (q.droppedVideoFrames | 0) + '/' + (q.totalVideoFrames | 0) : '';
    s.pos = Math.round(v.currentTime || 0);
    s.rs = v.readyState; s.ns = v.networkState;
    var h = '';
    if (hls) { try { h = 'L' + hls.currentLevel + (lastFrag ? '/' + lastFrag : ''); } catch (x) {} }
    s.h = h;
    return s;
  }
  function stallSend(secs, kind, s) {
    var now = performance.now();
    if (stSent >= 20 || now - stLast < 5000) return;
    stSent++; stLast = now;
    var o = { k: kind, v: Math.round(secs * 10) / 10, w: 'buffer', pos: s.pos, b: s.b, e: s.e, rs: s.rs, ns: s.ns };
    if (s.f) o.f = s.f;
    if (s.h && /^[A-Za-z0-9\/:.\-]{1,24}$/.test(s.h)) o.h = s.h;
    if (room && ws && ws.readyState === 1) { o.t = 'diag'; send(o); return; }
    if (room) return;
    var d = isFinite(v.duration) && v.duration > 0 ? v.duration : dur0;
    if (!d || v.currentTime < 2) return;
    try {
      fetch('/kino/api/pos', { method: 'POST', headers: { 'Content-Type': 'application/json' }, keepalive: true,
        body: JSON.stringify({ iid: iid, n: n, pos: Math.min(v.currentTime, d), dur: d, dg: o }) }).catch(function () {});
    } catch (x) {}
  }
  v.addEventListener('waiting', function () {
    if (!started || stFrom || swQuiet() || document.hidden) return;     // у фоновій вкладці не міряємо
    stFrom = performance.now();
    stSeek = !!(v.seeking || jumping);
    stSnap = stallSnap();
  });
  v.addEventListener('seeking', function () { if (stFrom) stSeek = true; });
  v.addEventListener('playing', function () {
    var first = !started;
    started = true;
    if (!stFrom || first) { stFrom = 0; return; }
    var w = (performance.now() - stFrom) / 1000, kind = stSeek ? 'seek' : 'stall', s = stSnap;
    stFrom = 0; stSnap = null;
    if (w > 1.0 && s && !document.hidden && !swQuiet()) stallSend(w, kind, s);
  });
  function stallDrop() { stFrom = 0; stSnap = null; }
  v.addEventListener('pause', stallDrop);
  v.addEventListener('ended', stallDrop);
  v.addEventListener('emptied', function () { stallDrop(); started = false; });
  function local(type) {               // своя дія: одразу оновлюємо стан, щоб не «відскакувало»
    if (!room || !st) return;
    st = { playing: type === 'play' ? true : type === 'pause' ? false : st.playing, pos: v.currentTime, recv: performance.now(), rate: st.rate || 1 };
    if (send({ t: type, pos: v.currentTime })) { mineN++; mineT = performance.now(); }   // не дійшло — й відлуння не буде
  }
  // Свої дії ще летять до сервера: стани, які він розіслав ДО них (і відлуння попередніх своїх), уже застарілі —
  // інакше перемотка «відскакувала» на старе місце (смуга Chrome ставить паузу на мить, і її відлуння тягло назад).
  // Сервер шле стани по черзі, тож усе, що прийшло до відлуння останньої своєї дії, вона й так перекриває.
  var mineN = 0, mineT = 0, myCid = 0;
  function stale(d) {
    if (mineN && performance.now() - mineT > 4000) mineN = 0;       // відлуння загубилось — не чекаємо вічно
    if (!mineN) return false;
    // своє відлуння — за id з'єднання (cid): той самий акаунт може сидіти й на ПК, і на ТВ, і в другій вкладці,
    // а їхні дії не наші. Старий сервер cid не шле — тоді, як і раніше, за автором.
    var mine = myCid && d.cid != null ? d.cid === myCid : d.by === me;
    var echo = mine && (d.why === 'play' || d.why === 'pause' || d.why === 'seek');
    if (echo) mineN--;
    return !echo || mineN > 0;
  }
  function tryPlay() {
    var p = v.play();
    if (p && p.catch) p.catch(function () {
      blocked = true;
      overText.textContent = 'Інші вже дивляться — натисни, щоб приєднатись';
      over.hidden = false;
    });
  }
  // Розійшлись на кілька секунд — НЕ стрибаємо (стрибок = нове місце вантажиться = картинка на секунду застигає),
  // а плавно доганяємо швидкістю 0,9–1,1×. Стрибок — лише коли далеко або людина сама перемотала / поставила паузу.
  var FAR = 4;
  // Швидкість: спільна в кімнаті (1–2×). Плавне доганяння рахуємо від неї (±5–10 %). lastSet — що виставили ми самі,
  // щоб відрізнити від швидкості, яку людина змінила в меню браузера.
  var lastSet = 1, lastLoadAt = 0;
  var rateBtn = document.getElementById('kspeed');
  function rateOf() { return (room && st && st.rate) || 1; }
  function setPR(x) { lastSet = x; if (Math.abs(v.playbackRate - x) > 1e-6) v.playbackRate = x; }
  function rateShow() {
    if (!rateBtn) return;
    var r = room ? rateOf() : v.playbackRate || 1, best = rateBtn.options[0], bd = 9;
    for (var k = 0; k < rateBtn.options.length; k++) {
      var dd = Math.abs(+rateBtn.options[k].value - r);
      if (dd < bd) { bd = dd; best = rateBtn.options[k]; }
    }
    rateBtn.value = best.value;
  }
  function sendRate(r) {
    if (room && st) {
      if (!send({ t: 'rate', rate: r })) { rateShow(); return; }
      st.pos = expected(); st.recv = performance.now(); st.rate = r;     // свою зміну показуємо одразу
      v.defaultPlaybackRate = r; setPR(r);
    } else { v.defaultPlaybackRate = r; setPR(r); }
    rateShow();
  }
  if (rateBtn) rateBtn.addEventListener('change', function () { sendRate(parseFloat(rateBtn.value) || 1); });
  ['loadstart', 'loadedmetadata', 'emptied'].forEach(function (ev) { v.addEventListener(ev, function () { lastLoadAt = performance.now(); }); });
  v.addEventListener('ratechange', function () {      // швидкість із меню браузера → теж на всю кімнату
    var r = v.playbackRate;
    if (Math.abs(r - lastSet) < 1e-6) return;           // це наша підгонка
    if (!room || !st || swBusy || swQuiet() || v.readyState < 2 || performance.now() - lastLoadAt < 1500) { if (!room) rateShow(); return; }
    sendRate(Math.min(2, Math.max(0.5, Math.round(r * 20) / 20)));
  });
  function apply(why) {
    if (!st || v.readyState < 1 || swQuiet()) return;
    var exp = expected();
    var act = why === 'play' || why === 'pause' || why === 'seek' || !st.playing;
    if (Math.abs(v.currentTime - exp) > (act ? 1.0 : FAR)) {
      diag('jump', v.currentTime - exp, why || 'apply');
      jump(exp + (st.playing ? 1 : 0), false);         // +1 с на довантаження
    }
    if (st.playing && v.paused && !blocked) tryPlay();
    else if (!st.playing && !v.paused) v.pause();
    v.defaultPlaybackRate = rateOf(); setPR(rateOf());
    rateShow();
  }
  v.addEventListener('loadedmetadata', function () { apply('load'); });
  goBtn.addEventListener('click', function () {
    over.hidden = true;
    blocked = false;
    if (st) jump(expected() + (st.playing ? 1 : 0), false);
    v.play();
  });

  // Це перемотка людини, а не відставання (буфер, плавне доганяння до 4 с, медіа-клавіша): перемотка завжди дає
  // подію seeking, і вона саме зараз або щойно була. Відставання seek слати не повинно — його сервер приймає завжди
  // і відкотив би всю кімнату.
  var seekingAt = -1e9;
  v.addEventListener('seeking', function () { seekingAt = performance.now(); });
  // Старт на особистому «продовжити»: hls.js (startPosition) чи нативний плеєр сам ставить плеєр на resume — уже ПІСЛЯ
  // loadedmetadata, коли стан кімнати міг прийти. Це не перемотка людини: раніше вона йшла в кімнату як seek і тягнула
  // всіх на мою особисту позицію (20.12: друг зайшов — кімната з 0 стрибнула на його 330 с). Вікно — лише до першого
  // canplay: стартовий стрибок завжди раніше (до нього на новому місці нема даних), далі всі перемотки — людські.
  var startSeek = resume > 0;
  function isStartSeek() { return startSeek && Math.abs(v.currentTime - resume) < 3; }
  v.addEventListener('canplay', function () { startSeek = false; });
  function movedByUser() {
    return !jumping && !swQuiet() && !isStartSeek() && (v.seeking || performance.now() - seekingAt < 800) && Math.abs(v.currentTime - expected()) > 1.5;
  }
  v.addEventListener('play', function () {
    if (room && st && !st.playing && !swBusy) { if (movedByUser()) local('seek'); local('play'); }
    over.hidden = true; blocked = false;
  });
  v.addEventListener('pause', function () {
    if (swBusy || switching) return;                    // пауза від самого перемикання джерела (чи серії) — не людська
    save(true);
    if (room && st && st.playing && !v.ended) {
      // Смуга Chrome ставить паузу й перемотує майже разом: подія pause приходить, коли currentTime вже НОВИЙ. Без цього
      // кімната отримувала «пауза на новому місці» без перемотки, сервер вважав її застарілою (розбіжність >2 с, коли в кімнаті
      // є ще хтось) і лишав старе місце — перемотка на ПК «не бралась» або йшла лише в себе.
      if (movedByUser()) local('seek');
      local('pause');
    }
  });
  v.addEventListener('seeked', function () {
    if (swQuiet()) { jumping = false; return; }          // повернення на місце після зміни версії — не перемотка людини
    if (isStartSeek()) {                                // плеєр сам став на «продовжити»: у кімнаті — на місце кімнати
      startSeek = false; jumping = false;
      if (room && st) apply('start');
      return;
    }
    if (jumping) {                                      // це плеєр сам наздоганяв — не людина; але лише якщо місце збігається
      jumping = false;                                  // й стрибок свіжий: інакше це справжня перемотка людини
      if (performance.now() - lastJump < 8000 && Math.abs(v.currentTime - jumpTo) < 2.5) return;
    }
    var step = performance.now() - stepAt < 15000; stepAt = -1e9;
    if (room && st && (step || Math.abs(v.currentTime - expected()) > 1.5)) local('seek');
  });

  setInterval(function () {             // підгонка: якщо розійшлись — плавно або стрибком
    if (!room || !st || v.seeking || v.readyState < 2 || swQuiet()) return;
    var d = v.currentTime - expected();
    if (st.playing) {
      if (v.paused) { if (!blocked) tryPlay(); return; }
      var R = rateOf();
      if (Math.abs(d) > FAR) {
        if (performance.now() - lastJump < 4000) return;   // попередній стрибок ще вантажиться
        setPR(R);
        diag('jump', d, 'tick');
        jump(expected(), d < 0);
      }
      else if (Math.abs(d) > 1.0) setPR(R * (d > 0 ? 0.9 : 1.1));
      else if (Math.abs(d) > 0.3) setPR(R * (d > 0 ? 0.95 : 1.05));
      else setPR(R);
    } else {
      if (!v.paused) v.pause();
      if (Math.abs(d) > 0.5) jump(expected(), false);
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

  var histEl = document.getElementById('khist');
  var HIST = { pause: ['⏸', 'пауза'], play: ['▶', 'далі'], seek: ['⏩', 'перемотка'], rate: ['⚡', 'швидкість'] };
  function showHist(list) {
    if (!histEl) return;
    histEl.hidden = !room || !list.length;
    var pauses = list.filter(function (h) { return h.t === 'pause'; }).length;
    histEl.querySelector('summary').textContent = 'Хто що тиснув: ' + list.length + (pauses ? ' · пауз ' + pauses : '');
    var ol = histEl.querySelector('ol');
    ol.textContent = '';
    list.slice().reverse().forEach(function (h) {
      var k = HIST[h.t] || ['•', h.t], li = document.createElement('li');
      var at = new Date(h.at * 1000);
      li.textContent = k[0] + ' ' + h.name + ' — ' + k[1] + (h.t === 'rate' && h.rate ? ' ×' + String(h.rate).replace('.', ',') : '') + ' на ' + fmt(h.pos) + ' · о ' +
        String(at.getHours()).padStart(2, '0') + ':' + String(at.getMinutes()).padStart(2, '0');
      ol.appendChild(li);
    });
  }

  // «Перевірити швидкість всім» — блок під кнопками кімнати (kinospeed.js)
  var spd = window.knRoomSpeed && window.WebSocket && roomBtn && roomBtn.parentNode ? window.knRoomSpeed({
    after: roomBtn.parentNode, send: function (o) { return send(o); }, toast: toast,
    playing: function () { return !v.paused && !v.ended; }, me: function () { return me; }, iid: function () { return iid; }
  }) : null;

  function onMsg(e) {
    var d;
    try { d = JSON.parse(e.data); } catch (x) { return; }
    if (spd && spd.on(d)) return;
    if (d.t === 'pong') { rtt = performance.now() - d.c; return; }
    if (d.t === 'welcome') { myCid = d.cid; return; }
    if (d.t === 'rate_unsupported') { toast('У когось у кімнаті стара версія, тому швидкість перегляду не змінити. Хай оновить сайт або програму.'); return; }
    if (d.t === 'drop') { if (mineN) mineN--; return; }          // сервер відкинув дію (забагато за 5 с) — відлуння не чекаємо
    if (d.t === 'react') { fly(d.e, d.by === me ? '' : d.name); bump(d.pos); return; }
    if (d.t === 'auto_next_unsupported') {
      clearTimeout(autoNextTimer);
      autoNextRequested = false;
      toast('Хтось у кімнаті користується старою версією програвача.');
      return;
    }
    if (d.t === 'auto_next' || d.t === 'episode_change') {
      var targetIid = Number(d.iid), targetN = Number(d.n);
      if (!room || !followsEpisodes || autoNextMoving || !Number.isSafeInteger(targetIid) || targetIid <= 0 ||
          !Number.isSafeInteger(targetN) || targetN < 0) return;
      autoNextMoving = true;
      clearTimeout(autoNextTimer);
      save(true);
      moveTo('/kino/' + targetIid + '?n=' + targetN + (d.t === 'auto_next' ? '&next_room=1' : ''));
      return;
    }
    if (d.t === 'end') { document.dispatchEvent(new CustomEvent('kn-end', { detail: d })); return; }
    if (d.t !== 'state') return;
    var old = stale(d);
    var rate = d.rate > 0 ? d.rate : 1;
    var pos = d.pos + (d.playing ? rtt / 2000 * rate : 0);
    if (!old) st = { playing: d.playing, pos: pos, recv: performance.now(), rate: rate };
    var names = d.who.map(function (p) { return p.id; });
    if (d.why === 'join' || d.why === 'leave') {
      d.who.forEach(function (p) { if (who.length && who.indexOf(p.id) < 0 && p.id !== me) toast('👋 ' + p.name + ' приєднується'); });
      who.forEach(function (id) { if (names.indexOf(id) < 0) toast('🚪 Хтось вийшов'); });
    } else if (d.by && d.by !== "0" && d.by !== me) {
      if (d.why === 'pause') toast('⏸ ' + d.byName + ' — пауза');
      else if (d.why === 'play') toast('▶ ' + d.byName + ' — далі');
      else if (d.why === 'seek') toast('⏩ ' + d.byName + ' → ' + fmt(d.pos));
      else if (d.why === 'rate') toast('⚡ ' + d.byName + ' — швидкість ×' + String(rate).replace('.', ','));
    }
    who = names;
    showPeers(d.who);
    showHist(d.hist || []);
    if (!old) apply(d.why);
  }

  // Телефон через мобільний інтернет часом не помічає, що з'єднання вже мертве (сайт перезапустився, змінилась
  // мережа) — і висить поза кімнатою до тайм-ауту. Тому: тиша 25 с — перепідключаємось самі; повернулись у вкладку
  // чи з'явилась мережа — одразу; між спробами — не довше 3 с.
  // Тиша рахується від пінгу без відповіді: у прихованій вкладці таймер іде раз на хвилину, і без цього кожна його
  // спроба бачила «тишу 60 с» і рвала живе з'єднання — решта щодві хвилини читала «вийшов» і «приєднується».
  var lastMsg = 0, pingAt = 0, retryTimer = 0;
  function ping() { if (!pingAt) pingAt = performance.now(); send({ t: 'ping', c: performance.now() }); }
  // code 1000 — людина сама вийшла з кімнати; без коду — перепідключення (сервер чекає довше, перш ніж сказати «вийшов»)
  function drop(code) {                // покинути з'єднання, не чекаючи, поки браузер його закриє
    clearInterval(pingTimer);
    if (ws) { ws.onclose = ws.onmessage = ws.onopen = null; try { if (code) ws.close(code); else ws.close(); } catch (x) {} }
    ws = null;
    mineN = 0;                          // відлуння зі старого з'єднання вже не прийдуть
    myCid = 0;                          // нове з'єднання — новий id
  }
  function again(ms) {
    clearTimeout(retryTimer);
    retryTimer = setTimeout(connect, ms);
  }
  function connect() {
    if (!room || !window.WebSocket || switching) return;   // поки міняється серія, ні в стару, ні в нову кімнату
    if (ws && ws.readyState <= 1) return;
    drop();
    var s = ws = new WebSocket((location.protocol === 'https:' ? 'wss://' : 'ws://') + location.host + '/kino/ws/' + iid + '/' + n);
    s.onopen = function () {
      retry = 0;
      lastMsg = performance.now();
      pingAt = 0;
      if (spd) spd.reset();
      send({ t: 'hello', pos: v.currentTime > 1 ? v.currentTime : resume, playing: !!(st ? st.playing : rejoinPlay),
        auto_next_v1: true, rate_v1: true, speed_v1: !!spd, follow_episodes: followsEpisodes });
      rejoinPlay = false;
      ping();
      clearInterval(pingTimer);
      pingTimer = setInterval(function () {
        if (pingAt && performance.now() - pingAt > 15000 && performance.now() - lastMsg > 25000) { drop(); again(0); return; }
        ping();
      }, 10000);
    };
    s.onmessage = function (e) { lastMsg = performance.now(); pingAt = 0; onMsg(e); };
    s.onclose = function (e) {
      if (ws !== s) return;
      clearInterval(pingTimer);
      ws = null;
      if (!room || e.code === 4403) return;
      retry = Math.min(retry + 1, 3);
      again(1000 * retry);
    };
  }
  document.addEventListener('visibilitychange', function () {
    if (document.visibilityState !== 'visible' || !room) return;
    if (!ws || ws.readyState > 1 || performance.now() - lastMsg > 15000) { drop(); again(0); }
  });
  window.addEventListener('online', function () { if (room) { drop(); again(0); } });
  function setRoom(on) {
    room = on;
    localStorage.setItem('kino-solo', on ? '0' : '1');
    Array.prototype.forEach.call(modeBtns, function (b) {
      b.setAttribute('aria-pressed', (b.getAttribute('data-room') === '1') === on ? 'true' : 'false');
    });
    refreshFollow();
    if (spd) spd.show(on);
    if (on) connect();
    else { st = null; clearTimeout(retryTimer); drop(1000); v.defaultPlaybackRate = 1; setPR(1); rateShow(); over.hidden = true; showPeers([]); showHist([]); }
  }
  var mine = resume;
  v.addEventListener('timeupdate', function () { if (!v.paused && v.getClientRects().length) mine = v.currentTime; });
  Array.prototype.forEach.call(modeBtns, function (b) {
    b.addEventListener('click', function () {
      var on = b.getAttribute('data-room') === '1';
      if (on === room) return;
      setRoom(on);
      if (!on && b.closest('.kn-htx')) { v.pause(); if (v.readyState) v.currentTime = mine; }
    });
  });
  setRoom(room);
  if (fsBack && fsBack.play && !room) autoPlay();       // сам: після перезавантаження грати далі (у кімнаті це вирішує вона)

  // ── Якість: версії одного фільму (файли однакової тривалості). Кнопка є лише коли їх ≥ 2 ──────────────────
  // Перемикання: запам'ятали місце й «грає/пауза», замінили джерело, повернулись на те саме місце. У кімнату нічого не шлемо.
  var vers = [], verPrimary = 0, verBox = null, verBtn = null, verMenu = null;
  function verPick(id) { for (var k = 0; k < vers.length; k++) if (vers[k].iid === id) return vers[k]; return null; }
  function verShort(x) { return x && x.quality && !/^Якість/.test(x.quality) ? x.quality : ''; }
  function verRefresh() {
    var c = verPick(iid), q = verShort(c);
    verBtn.querySelector('span').textContent = 'Якість' + (q ? ': ' + q : '');
    verBtn.title = c ? 'Якість відео: ' + c.label : 'Якість відео';
    var items = verMenu.querySelectorAll('.k-veritem');
    for (var k = 0; k < items.length; k++) items[k].setAttribute('aria-checked', +items[k].dataset.iid === iid ? 'true' : 'false');
  }
  function verOpen(on) {
    if (!verMenu || verMenu.hidden === !on) return;
    verMenu.hidden = !on;
    verBtn.setAttribute('aria-expanded', on ? 'true' : 'false');
    if (on) {
      verMenu.classList.remove('k-r');                                        // біля правого краю — розкривається вліво
      var r = verMenu.getBoundingClientRect();
      if (r.right > window.innerWidth - 8) verMenu.classList.add('k-r');
      var cur = verMenu.querySelector('.k-veritem[aria-checked="true"]') || verMenu.querySelector('.k-veritem');
      if (cur) cur.focus();
    }
  }
  // «Назад» пульта (програма питає window.knBack): відкрите меню — закрити
  function verHookBack() {
    var old = window.knBack;
    if (typeof old !== 'function' || old.kverHooked) return;
    window.knBack = function () {
      if (verMenu && !verMenu.hidden) { verOpen(false); verBtn.focus(); return true; }
      return old.apply(this, arguments);
    };
    window.knBack.kverHooked = true;
  }
  // Завантажити джерело й дочекатись, що воно стоїть на потрібному місці. cb(true/false)
  function loadAt(url, pos, wantPlay, cb) {
    var done = false, t0 = performance.now(), poll = 0, gen = epGen;
    function onNativeErr() { end(false); }
    function end(ok) {
      if (done) return;
      done = true;
      clearInterval(poll);
      v.removeEventListener('error', onNativeErr);
      if (gen !== epGen) return;                          // уже інша серія — це перемикання ні до чого
      swFail = null;
      cb(ok);
    }
    swFail = function () { end(false); };
    if (window.Hls && window.Hls.isSupported()) startHls(url, pos);
    else {
      v.addEventListener('error', onNativeErr);
      v.src = url;
      v.addEventListener('loadedmetadata', function () { try { if (gen === epGen && pos > 0) v.currentTime = pos; } catch (x) {} }, { once: true });
    }
    if (wantPlay) { var p = v.play(); if (p && p.catch) p.catch(function () {}); }
    poll = setInterval(function () {
      if (gen !== epGen) return end(false);
      if (v.readyState >= (wantPlay ? 3 : 2) && !v.seeking && Math.abs(v.currentTime - pos) < 3) end(true);
      else if (performance.now() - t0 > 25000) end(false);
    }, 150);
  }
  function switchTo(x, manual) {
    if (swBusy || !x || x.iid === iid) return;
    var prev = verPick(iid), oldSrc = src, oldIid = iid;
    var pos = (v.readyState >= 1 && v.currentTime > 0.5) ? v.currentTime : (resume > 0 ? resume : 0);
    var wasPlaying = !v.paused && !v.ended;
    swBusy = true;
    toast('Перемикаю: ' + (verShort(x) || x.label) + '…');
    function finish(play) {
      var gen = epGen;
      if (play && v.paused) { var p = v.play(); if (p && p.catch) p.catch(function () {}); }
      setTimeout(function () { if (gen !== epGen) return; swBusy = false; swUntil = performance.now() + 1200; }, play ? 500 : 0);
    }
    loadAt(x.src, pos, wasPlaying, function (ok) {
      if (ok) {
        src = x.src; iid = x.iid;
        kp.dataset.iid = String(x.iid); kp.dataset.src = x.src;
        if (x.dur > 0) dur0 = x.dur;
        if (manual) { try { localStorage.setItem('kino-ver-' + verPrimary, String(x.iid)); } catch (e) {} }
        verRefresh();
        toast('Якість: ' + x.label);
        finish(wasPlaying);
        return;
      }
      toast('Не вдалося перемкнути — лишаю ' + (prev ? (verShort(prev) || prev.label) : 'попередню') + '…');
      loadAt(oldSrc, pos, wasPlaying, function (ok2) {
        iid = oldIid;
        if (!ok2) toast('Не вдалося відновити відео — онови сторінку');
        finish(wasPlaying);
      });
    });
  }
  function verBuild(list, slow) {       // slow — дивляться не з дому: запамʼятоване 4K тоді саме не вмикаємо
    var ctl = document.querySelector('.k-ctl');
    if (!ctl || verBox) return;
    vers = list;
    verBox = document.createElement('span');
    verBox.className = 'k-qual';
    verBox.id = 'kver';
    verBtn = document.createElement('button');
    verBtn.type = 'button';
    verBtn.className = 'k-btn k-verbtn';
    verBtn.id = 'kverbtn';
    verBtn.setAttribute('aria-haspopup', 'true');
    verBtn.setAttribute('aria-expanded', 'false');
    verBtn.setAttribute('aria-controls', 'kvermenu');
    verBtn.appendChild(document.createElement('span'));
    verMenu = document.createElement('div');
    verMenu.className = 'k-vermenu';
    verMenu.id = 'kvermenu';
    verMenu.setAttribute('role', 'menu');
    verMenu.setAttribute('aria-label', 'Якість відео');
    verMenu.hidden = true;
    vers.forEach(function (x) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'k-veritem';
      b.setAttribute('role', 'menuitemradio');
      b.setAttribute('aria-checked', 'false');
      b.dataset.iid = String(x.iid);
      b.textContent = x.label;
      verMenu.appendChild(b);
    });
    verBox.appendChild(verBtn);
    verBox.appendChild(verMenu);
    var before = document.getElementById('kpip');
    if (before && before.parentNode === ctl) ctl.insertBefore(verBox, before); else ctl.appendChild(verBox);
    verRefresh();
    verHookBack();
    verBtn.addEventListener('click', function () { verHookBack(); verOpen(verMenu.hidden); });
    verMenu.addEventListener('click', function (ev) {
      var b = ev.target.closest && ev.target.closest('.k-veritem');
      if (!b) return;
      verOpen(false);
      verBtn.focus();
      switchTo(verPick(+b.dataset.iid), true);
    });
    verBox.addEventListener('keydown', function (ev) {
      var k = ev.key, items = verMenu.querySelectorAll('.k-veritem'), at = Array.prototype.indexOf.call(items, document.activeElement);
      if (k === 'Escape' || k === 'Esc') {
        if (verMenu.hidden) return;
        ev.preventDefault(); ev.stopPropagation(); verOpen(false); verBtn.focus();
      } else if (k === 'Tab') {
        verOpen(false);
      } else if (verMenu.hidden) {
        return;                                                                // закрите меню — стрілки лишаються навігації сторінки/ТВ
      } else if (k === 'ArrowDown' || k === 'ArrowUp' || k === 'Home' || k === 'End') {
        ev.preventDefault(); ev.stopPropagation();
        var to = k === 'Home' ? 0 : k === 'End' ? items.length - 1 : (at < 0 ? 0 : (at + (k === 'ArrowDown' ? 1 : items.length - 1)) % items.length);
        items[to].focus();
      } else if (k === 'ArrowLeft' || k === 'ArrowRight') {
        ev.stopPropagation();                                                  // не перемотка відео
      }
    });
    var saved = null;
    try { saved = localStorage.getItem('kino-ver-' + verPrimary); } catch (e) {}
    var want = saved !== null ? verPick(+saved) : null;
    if (want && want.iid !== iid && !(slow && want.quality === '4K')) {
      switchTo(want, false);
      var gen = epGen;
      setTimeout(function () { if (gen === epGen && iid !== want.iid) { try { localStorage.removeItem('kino-ver-' + verPrimary); } catch (e) {} } }, 60000);   // не вдалось — не повторювати щоразу
    }
  }
  document.addEventListener('click', function (ev) { if (verMenu && !verMenu.hidden && !verBox.contains(ev.target)) verOpen(false); });
  function loadVersions() {
    if (!window.fetch) return;
    var gen = epGen;
    fetch('/kino/api/versions/' + iid + '/' + n, { credentials: 'same-origin', headers: { 'Accept': 'application/json' } })
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (gen !== epGen || !d || !d.versions || d.versions.length < 2) return;
        var list = d.versions.filter(function (x) { return x && typeof x.iid === 'number' && typeof x.src === 'string' && x.src.charAt(0) === '/'; });
        if (list.length < 2) return;
        verPrimary = +d.primary || list[0].iid;
        verBuild(list, !!d.slow);
      })
      .catch(function () {});
  }
  loadVersions();
  function dropVersions() {             // кнопка «Якість» і перемикання, що могло йти, — від старої серії
    if (verBox) verBox.remove();
    verBox = verBtn = verMenu = null; vers = []; verPrimary = 0;
    swBusy = false; swUntil = 0; swFail = null;
  }

  // ── Серія без виходу з повного екрана ─────────────────────────────────────────────────────────────
  // Перехід на нову сторінку браузер завжди закінчує виходом з повного екрана, а назад без кліку не пустить. Тому на весь
  // екран (наш #kp чи саме відео — кнопкою Chrome, на iPhone — рідний програвач) наступну серію вантажимо в той самий
  // <video>: дані беремо зі сторінки серії, адресу міняємо через history, кімнату перепідключаємо. Решта сторінки (назва,
  // опис, список серій, оцінка) лишається від старої, тож після виходу з повного екрана перезавантажуємо її з того самого
  // місця. Не вдалося — звичайний перехід, як і було.
  function isFs() {
    var f = document.fullscreenElement || document.webkitFullscreenElement;
    return f === kp || f === v || !!v.webkitDisplayingFullscreen;
  }
  function autoPlay() {
    var p = v.play();
    if (p && p.catch) p.catch(function (e) { if (e && e.name === 'NotAllowedError') toast('Натисни ▶, щоб пустити відео'); });
  }
  function swapEpisode(u, toIid, toN) {
    var url = '/kino/' + toIid + '?n=' + toN;
    if (switching === url) return;
    var gen = ++epGen, fromStart = u.searchParams.get('next_room') === '1';
    save(true);                                           // місце старої серії — поки в плеєрі ще вона
    switching = url;
    // стара серія: таймери, кімната (виходимо одразу, щоб не лишити там «привида»), перемикання якості, відео
    clearTimeout(nextTimer); nextTimer = 0;
    clearTimeout(autoNextTimer); autoNextRequested = false; autoNextMoving = true;
    clearTimeout(retryTimer); drop(1000); st = null; who = [];
    dropVersions();
    v.pause();
    over.hidden = true; blocked = false;
    if (nextBtn) nextBtn.hidden = true;
    if (skipBtn) skipBtn.hidden = true;
    switchHref = u.pathname + u.search + u.hash;
    var full = function () { if (gen === epGen) { epGen++; leave(switchHref); } };
    var slow = setTimeout(full, 12000);
    fetch(url, { credentials: 'same-origin' })
      .then(function (r) {
        if (!r.ok || new URL(r.url).pathname !== '/kino/' + toIid) throw new Error('page');
        return r.text();
      })
      .then(function (html) {
        clearTimeout(slow);
        if (gen !== epGen) return;
        var doc = new DOMParser().parseFromString(html, 'text/html'), np = doc.getElementById('kp');
        // нема плеєра, віддали іншу серію (цієї вже нема) чи H.265, який тут не грає, — звичайний перехід
        if (!np || np.dataset.iid !== String(toIid) || np.dataset.n !== String(toN) || (np.dataset.hevc === '1' && !hevcOk())) return full();
        takeEpisode(doc, np, url, fromStart);
      })
      .catch(function () { clearTimeout(slow); full(); });
  }
  function takeOptions(sel, from) {
    sel.textContent = '';
    if (from) [].slice.call(from.options).forEach(function (o) { sel.appendChild(document.importNode(o, true)); });
  }
  function takeNext(doc) {              // кнопка «Наступна серія» на плеєрі: ті самі вузли, нові дані
    var nb = doc.getElementById('knext');
    if (!nb) { if (nextEl) nextEl.remove(); nextBtn = null; return; }
    if (!nextEl) {                      // відкрита спершу серія була останньою — кнопки на сторінці ще не було
      nextEl = document.importNode(nb, true);
      nextEl.classList.add('kn-nextbtn');                 // те саме, що kino2.js робить із кнопкою сторінки
      nextEl.textContent = 'Дивитись наступну серію ➜';
      nextEl.addEventListener('click', function () { save(true); });
      v.addEventListener('ended', function () { if (nextBtn) nextBtn.hidden = false; });
    }
    nextEl.setAttribute('href', nb.getAttribute('href'));
    nextEl.title = nb.dataset.label ? nb.dataset.label + (nb.dataset.name ? ' · ' + nb.dataset.name : '') : '';
    nextEl.hidden = true;
    if (!nextEl.parentNode) kp.insertBefore(nextEl, flies);
    nextBtn = nextEl;
  }
  function takeEpisode(doc, np, url, fromStart) {
    var nv = doc.getElementById('kv');
    if (hls) { try { hls.destroy(); } catch (x) {} hls = null; }     // спершу геть старе відео, потім міняємо доріжки
    history.replaceState(history.state, '', location.pathname + '?n=' + n);       // «Назад» — саме на попередню серію
    history.pushState(null, '', url);
    switched = true; shownUrl = url;
    ['src', 'iid', 'n', 'resume', 'dur', 'hevc', 'next', 'nextHref', 'series', 'intro', 'outro', 'title', 'label'].forEach(function (k) {
      if (np.dataset[k] === undefined) delete kp.dataset[k]; else kp.dataset[k] = np.dataset[k];
    });
    src = np.dataset.src; iid = +np.dataset.iid; n = +np.dataset.n;
    dur0 = +np.dataset.dur; nextN = np.dataset.next; resume = fromStart ? 0 : +np.dataset.resume;
    // субтитри (<track> у відео) і списки озвучки та субтитрів під плеєром — нової серії
    [].slice.call(v.querySelectorAll('track')).forEach(function (t) { t.remove(); });
    [].slice.call(nv.querySelectorAll('track')).forEach(function (t) { v.appendChild(document.importNode(t, false)); });
    takeOptions(aSel, doc.getElementById('kaudio'));
    takeOptions(sSel, doc.getElementById('ksubs'));
    prefKeys(); showSels();
    // лічильники, прапорці й швидкість — як на щойно відкритій сторінці (гучність лишається на тому ж <video>)
    segAcc = {}; segDone = []; lastT = null; lastSave = 0;
    jumping = false; lastJump = 0; lead = 1; jumpTo = 0; seekingAt = -1e9; startSeek = resume > 0; mine = resume;
    stFrom = 0; stSeek = false; stSnap = null; stSent = 0; stLast = -1e9; started = false; lastFrag = ''; lastDiag = 0; retry = 0;
    v.defaultPlaybackRate = 1; setPR(1);
    readIntro();
    takeNext(doc);
    peersEl.textContent = ''; showHist([]);
    document.title = doc.title;
    mediaTitle((doc.querySelector('.k-hero h1, .k-h1') || {}).textContent || doc.title);
    bindNextTrack();
    switching = null; autoNextMoving = false;
    attach();
    pickSubs();
    rateShow();
    if (room) connect();                 // кімната сама скаже, грати чи стояти (і з якого місця)
    else autoPlay();
    loadVersions();
    leftFs();                            // поки вантажилось, із повного екрана могли вже вийти
  }
  var leftT = 0;
  function leftFs() {
    if (leaving || (!switched && !switching)) return;
    clearTimeout(leftT);
    leftT = setTimeout(function () {     // трохи чекаємо: вихід у віконце «Поверх» чи швидке повернення на весь екран
      if (leaving || (!switched && !switching) || isFs() || document.hidden || pipOn()) return;
      if (switching) { epGen++; leave(switchHref); return; }          // наступна ще вантажиться — звичайний перехід
      if (nextTimer || autoNextRequested) return leftFs();            // ось-ось перейдемо далі — зачекаємо
      switched = false;
      save(true);
      try {
        sessionStorage.setItem('kino-fs-back', JSON.stringify({ u: location.pathname + location.search,
          t: v.ended ? 0 : v.currentTime, play: !v.paused && !v.ended, at: Date.now() }));
        history.scrollRestoration = 'manual';
      } catch (x) {}
      location.reload();
    }, 400);
  }
  ['fullscreenchange', 'webkitfullscreenchange', 'visibilitychange'].forEach(function (e) { document.addEventListener(e, leftFs); });
  ['webkitendfullscreen', 'leavepictureinpicture', 'webkitpresentationmodechanged'].forEach(function (e) { v.addEventListener(e, leftFs); });
  window.addEventListener('popstate', function () {      // «Назад»/«Вперед» на іншу серію (не просто #якір)
    if ((switched || switching) && location.pathname + location.search !== shownUrl) location.reload();
  });
  window.addEventListener('pageshow', function (e) {     // сторінку повернули з кешу браузера
    if (!e.persisted) return;
    leaving = false;
    if (switched || switching) location.reload();         // плеєр лишився посеред іншої серії — беремо сторінку наново
  });

  // ── Своя панель плеєра ────────────────────────────────────────────────────────────────────────────────────────
  // На весь екран виводимо #kp, тож кнопки «Пропустити заставку» й «Наступна серія» лишаються видні. Джерело правди —
  // ті самі списки й кнопки під плеєром: панель лише ставить у них значення / тисне їх. Без JS і на ТВ їх видно,
  // а рідні кнопки <video> лишаються.
  function buildPanel() {
    var ctl = document.querySelector('.k-ctl');
    function mq(q) { return !!(window.matchMedia && window.matchMedia(q).matches); }
    var coarse = mq('(pointer: coarse)');
    var kit = kinoPanelKit(), IC = kit.IC, seekIcon = kit.seekIcon, el = kit.el, btn = kit.btn;
    var attr = kit.attr, text = kit.text, show = kit.show;
    function playNow() { var p = v.play(); if (p && p.catch) p.catch(function () {}); }
    function toggle() { if (v.paused) playNow(); else v.pause(); }
    function length() { return isFinite(v.duration) && v.duration > 0 ? v.duration : dur0; }

    var ui = el('div', 'kp-ui');
    var pip = btn('kp-b kp-pip kp-fade', 'Віконце поверх інших програм', IC.pip);
    var title = el('div', 'kp-title kp-fade');
    var mid = el('div', 'kp-mid');
    var back = btn('kp-b kp-skip', 'Назад на ' + KINO_SEEK_BACK + ' секунд', seekIcon(KINO_SEEK_BACK, true));
    var big = btn('kp-big', 'Відтворити', IC.play);
    var fwd = btn('kp-b kp-skip', 'Уперед на ' + KINO_SEEK_FWD + ' секунд', seekIcon(KINO_SEEK_FWD, false));
    mid.appendChild(back); mid.appendChild(big); mid.appendChild(fwd);
    var bar = el('div', 'kp-bar kp-fade');
    var play = btn('kp-b kp-play', 'Відтворити', IC.play + IC.pause);
    var box = el('div', 'kp-box');
    var tlrow = el('div', 'kp-tlrow');
    var tl = el('div', 'kp-tl', '<div class="kp-track"><i class="kp-buf"></i><i class="kp-pos"></i></div><div class="kp-tip" hidden></div>');
    tl.tabIndex = 0;
    tl.setAttribute('role', 'slider');
    tl.setAttribute('aria-label', 'Перемотка');
    tl.setAttribute('aria-valuemin', '0');
    var bufBar = tl.querySelector('.kp-buf'), posBar = tl.querySelector('.kp-pos'), tip = tl.querySelector('.kp-tip');
    tlrow.appendChild(tl);
    var mute = btn('kp-b kp-mute', 'Вимкнути звук', IC.vol + IC.mute);
    var vol = el('input', 'kp-vol');
    vol.type = 'range'; vol.min = '0'; vol.max = '100'; vol.step = '5';
    vol.setAttribute('aria-label', 'Гучність');
    var time = el('span', 'kp-time');
    var gap = el('span', 'kp-gap');
    var cc = btn('kp-b kp-cc', 'Субтитри', '<span>CC</span>');
    var ear = btn('kp-b kp-ear', 'Озвучка', IC.ear);
    var gear = btn('kp-b kp-gear', 'Налаштування', IC.gear);
    var full = btn('kp-b kp-fs', 'На весь екран', IC.fs + IC.fsx);
    var mode = el('div', 'kp-mode');
    mode.setAttribute('role', 'group');
    mode.setAttribute('aria-label', 'Як дивитись');
    var modes = [['1', 'Разом', IC.duo], ['0', 'Сам(-а)', IC.one]].map(function (m) {
      var b = btn('', m[1], m[2] + '<span>' + m[1] + '</span>');
      b.title = m[0] === '1' ? 'Разом: пауза, перемотка й старт — у всіх однаково' : 'Сам(-а): твої пауза й перемотка — лише в тебе';
      b.addEventListener('click', function () {
        var real = ctl && ctl.querySelector('button[data-room="' + m[0] + '"]');
        if (real) real.click();
        sync();
      });
      mode.appendChild(b);
      return b;
    });
    [cc, ear, gear].forEach(function (b) { b.setAttribute('aria-haspopup', 'true'); b.setAttribute('aria-expanded', 'false'); });
    [tlrow, mute, vol, time, gap, cc, ear, mode, gear, full].forEach(function (x) { box.appendChild(x); });
    bar.appendChild(play); bar.appendChild(box);
    var menu = el('div', 'kp-menu kp-fade');
    menu.setAttribute('role', 'menu');
    menu.id = 'kpmenu';
    menu.hidden = true;
    var spin = el('div', 'kp-spin');
    spin.setAttribute('aria-hidden', 'true');
    [title, pip, mid, spin, bar, menu].forEach(function (x) { ui.appendChild(x); });

    // ── масштаб картинки ──
    var ZOOMS = [1, 1.15, 1.3], zoom = 1;
    try { zoom = +localStorage.getItem('kino-zoom') || 1; } catch (x) {}
    if (ZOOMS.indexOf(zoom) < 0) zoom = 1;
    function setZoom(z) {
      zoom = z;
      v.style.transform = z === 1 ? '' : 'scale(' + z + ')';
      try { localStorage.setItem('kino-zoom', String(z)); } catch (x) {}
      liftCues();
    }
    // Субтитри не мають ховатись під панеллю чи за краєм збільшеної картинки: піднімаємо весь їхній шар (CSS бере
    // --kp-lift; Chrome, Edge, Safari). Самі репліки не чіпаємо — Chrome від зміни cue.line лишає на екрані старі.
    var barH = 64;
    function liftCues() {
      var lift = (1 - 1 / zoom) / 2 * kp.clientHeight;
      if (!kp.classList.contains('kp-hide')) lift += barH / zoom;
      kp.style.setProperty('--kp-lift', Math.round(lift) + 'px');
    }

    // ── ховання ──
    var idleT = 0, dragging = false, lx = -1, ly = -1, tapHidden = false, ptr = 'mouse', clickT = 0, closedByClick = false;
    var firstClick = null;                                      // перший клік по відео: коли був і чи стояла тоді пауза
    function alive() { return kp.classList.contains('k-ui'); }  // панель не зібралась — її обробники мовчать
    function focusInside() {
      var a = document.activeElement;
      if (!a || !(ui.contains(a) || a === skipBtn || a === nextEl)) return false;
      try { return a.matches(':focus-visible'); } catch (x) { return false; }
    }
    function setHidden(on) {
      if (kp.classList.contains('kp-hide') === on) return;
      kp.classList.toggle('kp-hide', on);
      liftCues();
    }
    function hideNow() {
      if (v.paused || !menu.hidden || dragging || focusInside()) return false;
      setHidden(true);
      return true;
    }
    function poke() {
      setHidden(false);
      clearTimeout(idleT);
      idleT = setTimeout(function () { if (!hideNow() && !v.paused) poke(); }, 3000);
    }

    // ── меню ──
    var kind = '', view = '', opener = null, drawn = '';
    // усе, що видно в меню: перемальовуємо лише коли це змінилось — інакше кнопка зникає з-під пальця посеред кліку
    function signature() {
      var parts = [kind, view, !!room, zoom, sSel.value, aSel.value, sSel.innerHTML, aSel.innerHTML, rateBtn ? rateBtn.value : '',
        followBtn ? followBtn.getAttribute('aria-pressed') : ''];
      if (verMenu) [].forEach.call(verMenu.querySelectorAll('.k-veritem'), function (x) { parts.push(x.textContent + x.getAttribute('aria-checked')); });
      return parts.join('|');
    }
    function refill() { if (!menu.hidden && signature() !== drawn) fill(); }
    function closeMenu(refocus) {
      if (menu.hidden) return;
      var had = menu.contains(document.activeElement);         // фокус був у меню (з клавіатури) — повертаємо на кнопку
      menu.hidden = true;
      kp.classList.remove('kp-menuopen');
      if (opener) { opener.setAttribute('aria-expanded', 'false'); if (refocus && had) opener.focus(); }
      kind = view = ''; opener = null;
      poke();
    }
    function head(label) { menu.appendChild(el('div', 'kp-mh')).textContent = label; }
    function item(label, role, key, pick) {
      var b = btn('kp-item', '', '');
      b.appendChild(el('span', 'kp-lb')).textContent = label;
      b.setAttribute('role', role);
      b.setAttribute('data-k', key);
      b.addEventListener('click', pick);
      menu.appendChild(b);
      return b;
    }
    function option(label, checked, key, pick) {
      var b = item(label, 'menuitemradio', key, pick);
      b.setAttribute('aria-checked', checked ? 'true' : 'false');
      return b;
    }
    // інший список у тому самому меню; фокус переносимо лише тому, хто ходить клавіатурою (click без миші має detail 0)
    function go(next, e, focusKey) {
      view = next;
      fill();
      menu.scrollTop = 0;
      if (e.detail) return;
      var to = (focusKey && menu.querySelector('[data-k="' + focusKey + '"]')) ||
        menu.querySelector('[role="menuitemradio"][aria-checked="true"]') || menu.querySelector('.kp-item');
      if (to) to.focus();
    }
    function navRow(label, value, next) {
      var b = item(label, 'menuitem', 'nav-' + next, function (e) { go(next, e); });
      b.setAttribute('aria-haspopup', 'true');
      b.appendChild(el('span', 'kp-val')).textContent = value + ' ›';
    }
    function backRow(label, from) {
      var b = item('‹ ' + label, 'menuitem', 'back', function (e) { go('', e, 'nav-' + from); });
      b.classList.add('kp-back');
    }
    function selectList(label, sel, key, offText) {
      head(label);
      [].forEach.call(sel.options, function (o) {
        option(+o.value < 0 ? offText : o.textContent, o.value === sel.value, key + o.value, function () {
          sel.value = o.value;
          sel.dispatchEvent(new Event('change'));
          closeMenu(true);
          sync();
        });
      });
    }
    function gearList() {
      var q = verMenu ? [].slice.call(verMenu.querySelectorAll('.k-veritem')) : [];
      var speed = room ? 'Швидкість (для всіх)' : 'Швидкість';
      if (view === 'qual' && q.length) {
        backRow('Якість', 'qual');
        q.forEach(function (real) {
          option(real.textContent, real.getAttribute('aria-checked') === 'true', 'q' + real.getAttribute('data-iid'),
            function () { closeMenu(true); real.click(); });
        });
      } else if (view === 'speed' && rateBtn) {
        backRow(speed, 'speed');
        [].forEach.call(rateBtn.options, function (o) {
          option(o.textContent, o.value === rateBtn.value, 'r' + o.value, function (e) {
            rateBtn.value = o.value;
            rateBtn.dispatchEvent(new Event('change'));
            go('', e, 'nav-speed');
          });
        });
      } else if (view === 'zoom') {
        backRow('Масштаб', 'zoom');
        ZOOMS.forEach(function (z) {
          option(Math.round(z * 100) + '%', z === zoom, 'z' + z, function (e) { setZoom(z); go('', e, 'nav-zoom'); });
        });
      } else {
        if (q.length) {
          var cur = verShort(verPick(iid));
          navRow('Якість', cur || 'Вибрати', 'qual');
        }
        if (rateBtn && rateBtn.selectedIndex >= 0) navRow(speed, rateBtn.options[rateBtn.selectedIndex].textContent, 'speed');
        navRow('Масштаб', Math.round(zoom * 100) + '%', 'zoom');
        if (followBtn && kp.dataset.series === '1') {          // і в «Сам(-а)»: вибір запамʼятовується на «Разом»
          var on = followBtn.getAttribute('aria-pressed') === 'true';
          var f = item('Переходити разом', 'menuitemcheckbox', 'follow', function () { followBtn.click(); fill(); });
          f.setAttribute('aria-checked', on ? 'true' : 'false');
          f.firstChild.appendChild(el('small', 'kp-hint')).textContent = 'Хтось перемкне серію — перемкнеться й у тебе';
          if (!room) f.firstChild.appendChild(el('small', 'kp-hint')).textContent = 'Діє в режимі «Разом»';
          f.appendChild(el('span', 'kp-val')).textContent = on ? 'Увімкнено' : 'Вимкнено';
          if (kp.classList.contains('kp-narrow')) menu.insertBefore(f, menu.firstChild);   // на телефоні — одразу видно, без прокрутки
        }
      }
    }
    function fill() {
      var a = document.activeElement, had = a && menu.contains(a) ? a.getAttribute('data-k') : null, top = menu.scrollTop;
      drawn = signature();
      menu.textContent = '';
      if (kind === 'cc') selectList('Субтитри', sSel, 's', 'Без субтитрів');
      else if (kind === 'ear') selectList('Озвучка', aSel, 'a', '');
      else gearList();
      if (had) {
        var again = menu.querySelector('[data-k="' + had + '"]');
        if (again) again.focus();
      }
      menu.scrollTop = top;
    }
    function openMenu(k, from, e) {
      if (kind === k) { closeMenu(true); return; }
      closeMenu(false);
      kind = k; opener = from;
      menu.hidden = false;
      kp.classList.add('kp-menuopen');
      from.setAttribute('aria-expanded', 'true');
      fill();
      menu.scrollTop = 0;
      poke();
      var cur = menu.querySelector('[role="menuitemradio"][aria-checked="true"]') || menu.querySelector('.kp-item');
      if (cur && !e.detail) cur.focus();
    }
    cc.addEventListener('click', function (e) { openMenu('cc', cc, e); });
    ear.addEventListener('click', function (e) { openMenu('ear', ear, e); });
    gear.addEventListener('click', function (e) { openMenu('gear', gear, e); });
    menu.addEventListener('keydown', function (e) {
      var k = e.key, items = [].slice.call(menu.querySelectorAll('.kp-item')), at = items.indexOf(document.activeElement);
      var step = k === 'ArrowDown' || k === 'ArrowRight' ? 1 : k === 'ArrowUp' || k === 'ArrowLeft' ? -1 : 0;
      if (step && items.length) {
        e.preventDefault(); e.stopPropagation();
        items[at < 0 ? 0 : (at + step + items.length) % items.length].focus();
      } else if (k === 'Tab') {
        closeMenu(true);
      }
    });
    document.addEventListener('keydown', function (e) {
      if (alive() && (e.key === 'Escape' || e.key === 'Esc') && !menu.hidden) { e.preventDefault(); e.stopPropagation(); closeMenu(true); }
    }, true);
    document.addEventListener('pointerdown', function (e) {
      closedByClick = false;
      if (menu.hidden || menu.contains(e.target) || (opener && opener.contains(e.target))) return;
      closeMenu(false);
      closedByClick = true;                                     // цей клік лише закрив меню — паузу не ставить
    }, true);

    // ── мишка не лишає фокуса: пробіл і стрілки далі керують плеєром, панель ховається. Фокус — лише з клавіатури ──
    ui.addEventListener('mousedown', function (e) {
      if (e.target.closest && e.target.closest('button')) e.preventDefault();
    });
    kp.addEventListener('pointerdown', function (e) {
      var a = document.activeElement;
      if (a && a !== e.target && (ui.contains(a) || a === skipBtn || a === nextEl) && !a.contains(e.target)) a.blur();
    }, true);
    if (skipBtn) skipBtn.addEventListener('mousedown', function (e) { if (alive()) e.preventDefault(); });
    var volHeld = false;
    function volDone() { if (volHeld) { volHeld = false; vol.blur(); } }
    vol.addEventListener('pointerdown', function () { volHeld = true; });
    window.addEventListener('pointerup', volDone);
    window.addEventListener('pointercancel', volDone);

    // ── кнопки ──
    play.addEventListener('click', toggle);
    function restore(paused) { if (v.paused !== paused) { if (paused) v.pause(); else playNow(); } }
    big.addEventListener('click', function (e) {
      // другий клік подвійного кліку по відео влучив у велику ▶ (вона зʼявилась після першого) — це «на весь екран»
      if (e.detail && firstClick && performance.now() - firstClick.at < 600) {
        clearTimeout(clickT);
        restore(firstClick.paused);
        firstClick = null;
        toggleFull();
        return;
      }
      toggle();
    });
    back.addEventListener('click', function () { seekStep(-1); poke(); });
    fwd.addEventListener('click', function () { seekStep(1); poke(); });
    mute.addEventListener('click', function () {
      if (v.muted || v.volume === 0) { if (v.volume === 0) v.volume = 1; v.muted = false; } else v.muted = true;
    });
    vol.addEventListener('input', function () {
      v.volume = +vol.value / 100;
      v.muted = v.volume === 0;
    });
    pip.addEventListener('click', function () { if (pipBtn) pipBtn.click(); });
    function fsElement() { return document.fullscreenElement || document.webkitFullscreenElement || null; }
    var fsCall = kp.requestFullscreen || kp.webkitRequestFullscreen;
    function toggleFull() {
      var p;
      try {
        if (fsElement()) p = (document.exitFullscreen || document.webkitExitFullscreen).call(document);
        else if (fsCall) p = fsCall.call(kp);
        else if (v.webkitEnterFullscreen) v.webkitEnterFullscreen();     // iPhone: на весь екран уміє лише саме відео
      } catch (x) { toast('Браузер не дав відкрити на весь екран'); return; }
      if (p && p.then) p.then(function () {
        var o = window.screen && window.screen.orientation;
        if (coarse && fsElement() && o && o.lock) { var l = o.lock('landscape'); if (l && l.catch) l.catch(function () {}); }
      }, function () { toast('Браузер не дав відкрити на весь екран'); });
    }
    show(full, !!(fsCall || v.webkitEnterFullscreen));
    full.addEventListener('click', toggleFull);
    document.addEventListener('keydown', function (e) {
      if (!alive() || e.altKey || e.ctrlKey || e.metaKey || e.shiftKey || (e.key !== 'f' && e.code !== 'KeyF')) return;
      var t = e.target || {};
      if (/TEXTAREA|SELECT/.test(t.tagName || '') || (t.tagName === 'INPUT' && t.type !== 'range') || t.isContentEditable) return;
      if (!v.getClientRects().length) return;                   // плеєр ще схований за банером
      e.preventDefault();
      toggleFull();
    });

    // ── клік і дотик по відео ──
    v.addEventListener('pointerdown', function (e) { ptr = e.pointerType || 'mouse'; tapHidden = kp.classList.contains('kp-hide'); });
    v.addEventListener('click', function (e) {
      if (!alive()) return;
      if (closedByClick) { closedByClick = false; return; }
      if (ptr === 'touch' || ptr === 'pen') {
        if (tapHidden || v.paused) poke(); else { clearTimeout(idleT); hideNow(); }
        return;
      }
      poke();
      clearTimeout(clickT);
      if (e.detail > 1) return;                                 // подвійний клік — на весь екран, без паузи всій кімнаті
      firstClick = { at: performance.now(), paused: v.paused };
      // у «Разом» чекаємо довше: повільний подвійний клік не повинен смикати паузу всім
      var wantPause = !v.paused;                              // намір на мить кліку: чужа пауза за ці пів секунди його не перевертає
      clickT = setTimeout(function () { restore(wantPause); }, room ? 500 : 220);
    });
    v.addEventListener('dblclick', function () {
      if (!alive() || ptr === 'touch' || ptr === 'pen') return;
      clearTimeout(clickT);
      if (firstClick && performance.now() - firstClick.at < 1500) restore(firstClick.paused);   // перший клік устиг спрацювати
      firstClick = null;
      toggleFull();
    });

    // ── смуга перемотки: тягнемо лише картинку смуги, а місце міняємо один раз, коли відпустили ──
    var dragAt = 0;
    function atX(x) {
      var r = tl.querySelector('.kp-track').getBoundingClientRect();
      return Math.max(0, Math.min(1, r.width ? (x - r.left) / r.width : 0));
    }
    function paint() {
      var d = length(), t = dragging ? dragAt : v.currentTime || 0, end = 0, b = v.buffered;
      for (var i = 0; i < b.length; i++) if (b.start(i) <= t + 0.5 && b.end(i) > end) end = b.end(i);
      posBar.style.width = (d > 0 ? Math.min(100, t / d * 100) : 0) + '%';
      bufBar.style.width = (d > 0 ? Math.min(100, end / d * 100) : 0) + '%';
      text(time, fmt(t) + ' / ' + fmt(d));
      attr(tl, 'aria-valuemax', String(Math.floor(d)));
      attr(tl, 'aria-valuenow', String(Math.floor(t)));
      attr(tl, 'aria-valuetext', fmt(t) + ' з ' + fmt(d));
    }
    function seekTo(t) {
      var d = length();
      if (!v.readyState || !(d > 0)) return;
      v.currentTime = Math.max(0, Math.min(t, d));
    }
    function hover(x) {
      var d = length(), k = atX(x), r = tl.getBoundingClientRect();
      if (!(d > 0)) return;
      tip.hidden = false;
      tip.textContent = fmt(k * d);
      var half = tip.offsetWidth / 2;
      tip.style.left = Math.max(half, Math.min(r.width - half, x - r.left)) + 'px';
    }
    tl.addEventListener('pointerdown', function (e) {
      if (e.button > 0 || !(length() > 0)) return;
      e.preventDefault();
      dragging = true;
      dragAt = atX(e.clientX) * length();
      try { tl.setPointerCapture(e.pointerId); } catch (x) {}
      poke(); paint(); hover(e.clientX);
    });
    tl.addEventListener('pointermove', function (e) {
      if (dragging) { dragAt = atX(e.clientX) * length(); paint(); poke(); }
      hover(e.clientX);
    });
    tl.addEventListener('pointerup', function (e) {
      if (!dragging) return;
      dragging = false;
      seekTo(atX(e.clientX) * length());
      tip.hidden = e.pointerType !== 'mouse';
      poke(); paint();
    });
    tl.addEventListener('pointercancel', function () { dragging = false; tip.hidden = true; poke(); paint(); });
    tl.addEventListener('pointerleave', function () { if (!dragging) tip.hidden = true; });
    tl.addEventListener('keydown', function (e) {
      if (e.key !== 'Home' && e.key !== 'End') return;
      e.preventDefault();
      seekTo(e.key === 'Home' ? 0 : Math.max(0, length() - 5));
    });

    // ── стан ──
    function sync() {
      var paused = v.paused, silent = v.muted || v.volume === 0, inRoom = !!room;
      kp.classList.toggle('kp-paused', paused);
      attr(play, 'aria-label', paused ? 'Відтворити' : 'Пауза');
      attr(play, 'title', paused ? 'Відтворити' : 'Пауза');
      kp.classList.toggle('kp-silent', silent);
      attr(mute, 'aria-label', silent ? 'Увімкнути звук' : 'Вимкнути звук');
      attr(mute, 'title', silent ? 'Увімкнути звук' : 'Вимкнути звук');
      var shown = String(silent ? 0 : Math.round(v.volume * 100));
      if (vol.value !== shown) vol.value = shown;
      show(cc, sSel.options.length > 1);
      attr(cc, 'data-on', +sSel.value >= 0 ? '1' : '0');
      show(ear, aSel.options.length > 1);
      modes.forEach(function (b, i) { attr(b, 'aria-pressed', (i === 0) === inRoom ? 'true' : 'false'); });
      show(mode, !!ctl && !!ctl.querySelector('button[data-room]'));
      show(pip, !!pipBtn && !pipBtn.hidden);
      text(title, [kp.dataset.title, kp.dataset.label].filter(Boolean).join(' · '));
      var fsOn = !!fsElement();
      kp.classList.toggle('kp-isfs', fsOn);
      attr(full, 'aria-label', fsOn ? 'Вийти з повного екрана' : 'На весь екран');
      attr(full, 'title', fsOn ? 'Вийти з повного екрана' : 'На весь екран');
      paint();
    }

    // ── кружечок «вантажиться» ──
    function busy(on) { kp.classList.toggle('kp-busy', on); }
    ['waiting', 'seeking'].forEach(function (n) { v.addEventListener(n, function () { busy(true); }); });
    ['playing', 'canplay', 'seeked', 'loadeddata', 'emptied', 'ended', 'error'].forEach(function (n) {
      v.addEventListener(n, function () { busy(false); });
    });
    v.addEventListener('progress', function () { if (v.readyState >= 3 && !v.seeking) busy(false); });

    // ── три ширини: одна смуга; смуга перемотки окремим рядком; вузький телефон ──
    var size = '';
    function layout() {
      var w = kp.clientWidth;
      if (!w) return;
      var next = w >= 900 ? '' : w >= (coarse ? 560 : 660) ? 'kp-two' : 'kp-two kp-narrow';
      if (next !== size) {
        size = next;
        kp.classList.toggle('kp-two', !!next);
        kp.classList.toggle('kp-narrow', next.indexOf('narrow') >= 0);
        var narrow = next.indexOf('narrow') >= 0;
        if (next) box.insertBefore(play, box.children[1]); else bar.insertBefore(play, box);
        if (narrow) { tlrow.appendChild(time); ui.insertBefore(mute, mid); }
        else { box.insertBefore(mute, vol); box.insertBefore(time, gap); }
        mute.classList.toggle('kp-fade', narrow);
      }
      var h = bar.offsetHeight;
      if (h) { barH = h + (kp.classList.contains('kp-narrow') ? 4 : 12); kp.style.setProperty('--kp-bar', barH + 'px'); }
      liftCues();
    }

    ['play', 'playing', 'pause', 'ended', 'emptied', 'volumechange', 'durationchange', 'progress', 'seeked', 'loadedmetadata'].forEach(function (n) {
      v.addEventListener(n, sync);
    });
    v.addEventListener('timeupdate', function () { if (!kp.classList.contains('kp-hide')) paint(); });
    v.addEventListener('play', poke);
    v.addEventListener('pause', poke);
    aSel.addEventListener('change', sync);
    sSel.addEventListener('change', sync);
    if (v.textTracks.addEventListener) v.textTracks.addEventListener('change', sync);
    // кімнату, «Переходити разом», списки нової серії й «Якість» міняє решта плеєра — дивимось за тими самими вузлами
    if (window.MutationObserver) {
      var watch = new MutationObserver(function () { sync(); refill(); });
      [aSel, sSel].forEach(function (x) { watch.observe(x, { childList: true }); });
      if (ctl) watch.observe(ctl, { subtree: true, childList: true, attributes: true, attributeFilter: ['aria-pressed', 'aria-checked', 'hidden'] });
    }
    v.addEventListener('ratechange', function () { setTimeout(refill, 0); });
    ['fullscreenchange', 'webkitfullscreenchange'].forEach(function (n) {
      document.addEventListener(n, function () {
        if (!fsElement()) { try { window.screen.orientation.unlock(); } catch (x) {} }
        sync(); layout(); poke();
      });
    });
    kp.addEventListener('pointermove', function (e) {
      if (e.pointerType === 'touch' || (e.clientX === lx && e.clientY === ly)) return;
      lx = e.clientX; ly = e.clientY;
      poke();
    });
    kp.addEventListener('pointerdown', function (e) { if (e.target !== v) poke(); });
    ui.addEventListener('focusin', poke);
    window.addEventListener('keydown', poke, true);

    kp.appendChild(ui);
    kp.classList.add('k-ui');
    if (kp.parentNode.classList.contains('kn-pl')) kp.parentNode.classList.add('kp-wide');
    v.removeAttribute('controls');
    if (ctl) {
      ctl.classList.add('kp-off');
      [rateBtn, aSel, sSel].forEach(function (x) { if (x) x.parentNode.classList.add('kp-dup'); });
    }
    v.style.transform = zoom === 1 ? '' : 'scale(' + zoom + ')';
    if (window.ResizeObserver) new window.ResizeObserver(layout).observe(kp);
    window.addEventListener('resize', layout);
    sync();
    layout();
    poke();
  }
  if (v && !document.documentElement.classList.contains('tv') && window.PointerEvent && window.Event && typeof Event === 'function') {
    try { buildPanel(); }
    catch (x) {                                             // щось не так — лишаємо звичайний плеєр з його кнопками
      v.controls = true;
      kp.classList.remove('k-ui');
      kp.parentNode.classList.remove('kp-wide');
      v.style.transform = '';
      var ctlx = document.querySelector('.k-ctl');
      if (ctlx) {
        ctlx.classList.remove('kp-off');
        [].forEach.call(ctlx.querySelectorAll('.kp-dup'), function (d) { d.classList.remove('kp-dup'); });
      }
      var half = kp.querySelector('.kp-ui');
      if (half) half.remove();
      if (window.console) console.error(x);
    }
  }
})();

// Довідка /kino/quality: на ПК усі розділи розгорнуті, а зміст збоку підсвічує поточний; на телефоні — по одному розділу;
// ТВ (html.tv) лишається як було (незалежні розділи). Якір (#seeding, #res…) відкриває свій розділ.
(function () {
  var secs = [].slice.call(document.querySelectorAll('.kg-sec'));
  if (!secs.length) return;
  var mq = window.matchMedia ? window.matchMedia('(min-width: 1100px)') : null;
  var links = [].slice.call(document.querySelectorAll('.kg-nav a'));
  function isTv() { return document.documentElement.classList.contains('tv'); }
  function wide() { return !!(mq && mq.matches) && !isTv(); }
  function sync() {                        // ПК: усе розгорнуто, summary «мертві» (ні кліку, ні Tab); інакше як звичайні
    var w = wide();
    document.documentElement.classList.toggle('kg-wide', w);
    secs.forEach(function (d) {
      var s = d.firstElementChild;
      if (!s) return;
      if (w) { d.open = true; s.setAttribute('tabindex', '-1'); } else s.removeAttribute('tabindex');
    });
  }
  function show(d) {                       // відкрити розділ; на телефоні решту закрити
    if (!wide() && !isTv()) secs.forEach(function (o) { if (o !== d) o.open = false; });
    d.open = true;
  }
  var forced = null;                       // розділ із якоря/кліку: підсвічується, навіть якщо його не докрутити до порогу
  function byHash() {
    var id = '', d;
    try { id = decodeURIComponent(location.hash.slice(1)); } catch (e) { return; }
    d = id && document.getElementById(id);
    if (d && d.tagName === 'DETAILS' && d.classList.contains('kg-sec')) { forced = d.id; show(d); d.scrollIntoView(); }
  }
  secs.forEach(function (d) {
    d.addEventListener('toggle', function () {
      if (wide()) { if (!d.open) d.open = true; return; }                       // на ПК згортати нічого
      if (d.open && !isTv()) secs.forEach(function (o) { if (o !== d && o.open) o.open = false; });
    });
  });
  document.addEventListener('click', function (e) {   // посилання «що це» всередині довідки, навіть якщо адреса та сама
    var a = e.target.closest ? e.target.closest('a[href^="#"]') : null;
    if (!a || !a.closest('.kg-doc')) return;
    var d = document.getElementById(a.getAttribute('href').slice(1));
    if (d && d.classList.contains('kg-sec')) { show(d); forced = d.id; }
  });
  ['wheel', 'touchstart', 'keydown'].forEach(function (n) { addEventListener(n, function () { forced = null; }, { passive: true }); });
  var cur = null, tick = false;
  function mark() {
    tick = false;
    if (!links.length || !wide()) return;
    var id = secs[0].id, i, bottom = innerHeight + window.pageYOffset >= document.documentElement.scrollHeight - 4;
    if (bottom) id = forced || secs[secs.length - 1].id;
    else for (i = 0; i < secs.length; i++) { if (secs[i].getBoundingClientRect().top <= 140) id = secs[i].id; else break; }
    if (id === cur) return;
    cur = id;
    links.forEach(function (a) {
      if (a.getAttribute('href') === '#' + id) a.setAttribute('aria-current', 'true'); else a.removeAttribute('aria-current');
    });
  }
  function onScroll() { if (!tick) { tick = true; (window.requestAnimationFrame || setTimeout)(mark); } }
  addEventListener('scroll', onScroll, { passive: true });
  addEventListener('resize', function () { sync(); onScroll(); });
  if (mq && mq.addEventListener) mq.addEventListener('change', function () { sync(); onScroll(); });
  addEventListener('hashchange', function () { byHash(); onScroll(); });
  if (!wide() && !isTv()) secs.forEach(function (d) { d.open = false; });   // сервер віддає відкритими (для читання без JS)
  sync(); byHash(); mark();
})();

// ── Роздача в браузері: «Разом» з ТВ і телефонами. Картинка 1:1, звук сервер перетворює на льоту ─────────
(function () {
  var box = document.getElementById('ksw');
  if (!box || window.KinoTV) return;
  var v = document.getElementById('kswv'), go = document.getElementById('kswgo'), msg = document.getElementById('kswmsg');
  var ctl = document.getElementById('kswctl'), bPlay = document.getElementById('kswplay'), bar = document.getElementById('kswbar');
  var tEl = document.getElementById('kswtime'), dEl = document.getElementById('kswdur'), aud = document.getElementById('kswaud');
  var epSel = document.getElementById('kswep'), full = document.getElementById('kswfull');
  var peersEl = document.getElementById('kswpeers'), qEl = document.getElementById('kswq'), toastEl = document.getElementById('kswtoast');
  var h = box.dataset.h, eps = JSON.parse(box.dataset.eps || '[]');
  var info = null, cur = eps.length ? eps[0].i : 0, off = 0, aIdx = null, me = '';
  var requested = location.search.match(/[?&]i=(\d+)(?:&|$)/);
  if (requested && eps.some(function (e) { return e.i === +requested[1]; })) cur = +requested[1];
  var ws = null, wsGen = 0, st = null, rtt = 0, first = true, who = {}, retry = 0, pend = '', holdWait = false;
  var loading = false, lastJump = 0, ignoreUntil = 0, dragging = false, waitFrom = 0, lastDiag = 0, skipTo = 0;
  var target = 0, announce = false, loadStart = 0, loadDur = 3;   // перемотка: куди, чи моя, скільки готувалось (с, середнє)
  var FAR = 4, HOLD = 3, cid = Math.random().toString(36).slice(2, 10);
  var panel = null, blocked = false;   // своя панель (не на ТВ); blocked — браузер не дав пустити звук без кліку

  function fmt(t) {
    t = Math.max(0, Math.floor(t || 0));
    var hh = Math.floor(t / 3600), m = Math.floor(t % 3600 / 60), s = t % 60;
    return (hh ? hh + ':' + (m < 10 ? '0' : '') : '') + m + ':' + (s < 10 ? '0' : '') + s;
  }
  function toast(t) {
    toastEl.textContent = t; toastEl.hidden = false;
    clearTimeout(toast.t); toast.t = setTimeout(function () { toastEl.hidden = true; }, 3500);
  }
  function say(t) { msg.textContent = t; msg.hidden = !t; ctlH(); }
  function needClick(e) { if (e && e.name === 'NotAllowedError') { blocked = true; say('Натисни ▶, щоб пустити звук'); } }
  function now() { return performance.now(); }
  var blackSaid = false;
  function vdesc(d) {
    return d.vcodec + ' (' + d.res + (d.dv ? ', Dolby Vision' : d.hdr ? ', HDR' : '') + ')';
  }
  // Справжня назва кнопки VLC на цій сторінці: старий вигляд — картка праворуч, новий — у меню «⋯».
  // Файл ще качається — кнопки нема, тоді просто «у VLC».
  function vlcWhere() {
    var a = document.querySelector('a[download="rozdacha.m3u"]');
    if (!a) return 'у VLC';
    var t = a.textContent.replace(/\s*\(.*$/, '');
    return 'у VLC («' + t + '»' + (a.closest && a.closest('.kn-menu') ? ' у меню «⋯»' : '') + ')';
  }
  var NOPIC_TAIL = ' або в нашій програмі на ТВ чи телефоні.';
  // Точніша перевірка, ніж canPlayType: роздільність, бітрейт і HDR (4K HDR часто «ніби можна», а кадрів нема).
  // Відповідь: 'ok'; 'hdr' — без HDR тягне (HDR на SDR-екрані: буде бліде, але грає); 'no' — каже, що не тягне
  // (буває хибно: Firefox/Safari і HEVC), тож це лише попередження з кнопкою «Спробувати все одно».
  function canDecode(d) {
    var mc = navigator.mediaCapabilities;
    if (!mc || !mc.decodingInfo || !d.vtype || !d.w) return Promise.resolve('ok');
    function cfg(hdr) {
      var c = {type: 'file', video: {contentType: d.vtype, width: d.w, height: d.h,
        bitrate: d.vbr || 20000000, framerate: d.fps || 24}};
      if (hdr) { c.video.transferFunction = d.hdr; c.video.colorGamut = 'rec2020'; }
      return c;
    }
    function ask(hdr) {
      return mc.decodingInfo(cfg(hdr)).then(function (r) { return !!r.supported; }, function () { return true; });
    }
    var check = ask(!!d.hdr).then(function (ok) {
      if (ok) return 'ok';
      if (!d.hdr) return 'no';
      return ask(false).then(function (sdr) { return sdr ? 'hdr' : 'no'; });
    });
    // деякі браузери decodingInfo так і не відповідають — за 3 с вважаємо «ok» (далі підстрахує сторож чорного екрана)
    return Promise.race([check, new Promise(function (res) { setTimeout(function () { res('ok'); }, 3000); })]);
  }
  // Сторож: звук іде, а кадрів 0 — браузер «погодився», але картинку не декодує.
  // Рахуємо лише справжній час, коли вкладка на екрані й відео грає (у фоні / з заблокованим телефоном
  // браузер кадри не декодує — це не поломка). Кадри з'явились пізніше — прибираємо повідомлення.
  var blackT = 0, blackAcc = 0;
  function tabShown() { return !document.visibilityState || document.visibilityState === 'visible'; }
  document.addEventListener('visibilitychange', function () { blackAcc = 0; blackT = 0; });
  v.addEventListener('timeupdate', function () {
    if (!info) return;
    var q = v.getVideoPlaybackQuality ? v.getVideoPlaybackQuality() : null;
    var t = now(), dt = blackT ? t - blackT : 0;
    blackT = t;
    if (v.videoWidth > 0 && (!q || q.totalVideoFrames > 0)) {
      blackAcc = 0;
      if (blackSaid) { blackSaid = false; say(''); }
      return;
    }
    if (loading || v.paused || !tabShown()) { blackAcc = 0; return; }
    blackAcc += Math.min(dt, 1000);
    if (blackSaid || blackAcc < 5000) return;
    blackSaid = true;
    say('Звук іде, а картинки нема — цей браузер не може показати ' + vdesc(info) + '. Відкрий ' + vlcWhere() + ' або в програмі на ТВ чи телефоні.');
  });
  function pos() { return loading ? target : off + (v.currentTime || 0); }
  // Стан кімнати. hold — скільки секунд позиція ще стоїть (усі довантажують перемотку), далі їде.
  function mk(playing, p, hold) { return {playing: playing, pos: p, recv: now(), hold: hold || 0}; }
  function expectedIn(sec) {                           // де буде кімната через sec секунд
    if (!st) return 0;
    return st.pos + (st.playing ? Math.max(0, (now() - st.recv) / 1000 + sec - st.hold) : 0);
  }
  function expected() { return expectedIn(0); }
  function holdLeft() { return st && st.playing ? st.hold - (now() - st.recv) / 1000 : 0; }
  function alone() { for (var id in who) if (id !== me) return false; return true; }
  function isAct(w) { return w === 'play' || w === 'pause' || w === 'seek'; }
  function play_() {
    var p = v.play();
    if (p && p.catch) p.catch(needClick);
  }
  function ignore(ms) { ignoreUntil = now() + ms; }
  function ignoring() { return now() < ignoreUntil; }
  function send(o) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(o)); }
  function diag(k, val, w) {
    if (now() - lastDiag < 2000) return;
    lastDiag = now();
    send({t: 'diag', k: k, v: Math.round(val * 10) / 10, w: w || 'seedweb', pos: Math.round(pos())});
  }

  // Потік з місця t: сервер знаходить ключовий кадр ≤ t, звідти ffmpeg і починає; решту (t − кадр) домотуємо тут.
  // ann — моя перемотка (кімнаті вже сказали в seekTo). Сам у кімнаті — сервер не чекає, поки вантажусь, тож
  // коли відео стартує, ще раз кажемо, звідки насправді пішло (інакше кімната «поїхала б» уперед на час завантаження).
  function load(t, play, ann) {
    t = Math.max(0, Math.min(t, info.dur - 1));
    loading = true; lastJump = now(); ignore(2500); skipTo = 0; target = t; announce = !!ann; loadStart = now();
    blackAcc = 0; blackT = 0;
    var gen = ++load.gen;
    if (panel) panel.sync();
    fetch(info.base + '/seek?t=' + t.toFixed(2), {credentials: 'same-origin'}).then(function (r) { return r.json(); })
      .then(function (d) {
        if (gen !== load.gen) return;                   // поки шукали кадр, перемотали ще раз — цей запит застарів
        var kf = typeof d.kf === 'number' ? d.kf : t;
        off = kf; skipTo = Math.max(0, t - kf);
        v.preload = 'auto';                            // з preload=none перемотка на паузі зависала: Chrome не тягнув потік
        v.src = info.base + '/live.mp4?t=' + kf.toFixed(3) + (aIdx != null ? '&a=' + aIdx : '') + '&c=' + cid;
        v.playbackRate = 1;
        var p = play ? v.play() : null;
        if (p && p.catch) p.catch(needClick);
      }).catch(function () { loading = false; say('Сервер не відповів — спробуй ще раз'); });
  }
  load.gen = 0;
  function ready() {                                   // відео вже з нового місця
    loading = false;
    loadDur = 0.6 * loadDur + 0.4 * Math.min(20, (now() - loadStart) / 1000);   // справжні 5–18 с — середнє, не стеля
    lastJump = now();                                  // сторож стрибків — від моменту, коли відео вже пішло
    if (announce) {
      announce = false;
      if (st && alone() && Math.abs(pos() - expected()) > 1) { st = mk(st.playing, pos(), 0); send({t: 'seek', pos: pos()}); }
    }
    if (pend) { var w = pend; pend = ''; apply(w); }   // стан, що прийшов, поки вантажилось, — тепер застосовуємо
    if (panel) panel.sync();
  }
  v.addEventListener('loadedmetadata', function () { if (skipTo < 0.3) ready(); });
  function skip() {                                   // домотати від ключового кадру, коли вже скачалось
    if (!loading || skipTo < 0.3 || !v.buffered.length) return;
    if (v.buffered.end(v.buffered.length - 1) >= skipTo + 0.5) {
      v.currentTime = skipTo; skipTo = 0; ready();
    }
  }
  // і по timeupdate: після перемотки на паузі Chrome присипляє завантаження, а «progress» після «грати» вже не приходить
  v.addEventListener('progress', skip);
  v.addEventListener('timeupdate', skip);
  v.addEventListener('waiting', function () { if (!loading && !ignoring() && st && st.playing) waitFrom = now(); });
  v.addEventListener('playing', function () {
    blocked = false;
    if (!blackSaid) say('');
    if (waitFrom) { var w = (now() - waitFrom) / 1000; if (w > 0.3) diag('stall', w, 'seedweb'); }
    waitFrom = 0;
  });
  // замір для «Хто дивиться»: швидкість потоку браузер не показує, лише запас наперед
  setInterval(function () {
    if (!info || loading || v.paused || !v.buffered.length) return;
    send({t: 'stat', pl: {buf: Math.max(0, Math.round(v.buffered.end(v.buffered.length - 1) - v.currentTime)), h: v.videoHeight || 0}});
  }, 15000);
  v.addEventListener('error', function () {
    if (!info) return;
    diag('stall', 99, 'seedweb-err');
    say('Потік обірвався — пробую ще раз…');
    setTimeout(function () { load(pos(), st ? st.playing : true); }, 2000);
  });
  // Події самого <video> лише міняють значок. Кімнаті кажемо тільки про дії людини (кнопка ▶, клік по відео,
  // пробіл/k): кінець файлу, обрив потоку, навушники чи системна медіакнопка теж дають 'pause' — і ставили на паузу всіх.
  v.addEventListener('play', function () { bPlay.setAttribute('data-v', 'pause'); });
  v.addEventListener('pause', function () { bPlay.setAttribute('data-v', 'play'); });

  function userAct(t) {
    if (!st || (t === 'play') === st.playing) return;
    st = mk(t === 'play', pos(), 0);
    send({t: t, pos: pos()});
  }
  function toggle() {
    if (!info) return;
    holdWait = false;
    if (v.paused) { userAct('play'); play_(); } else { userAct('pause'); v.pause(); }
  }
  function seekTo(t) {
    if (!info) return;
    t = Math.max(0, Math.min(t, info.dur - 1));
    var play = st ? st.playing : !v.paused;
    if (st) {                     // кажемо кімнаті одразу: інші вантажать те саме місце разом зі мною, кімната чекає HOLD с
      st = mk(play, t, play && !alone() ? HOLD : 0);
      send({t: 'seek', pos: t});
    }
    load(t, play, true);
  }

  var seekStep = kinoSeekSteps(function (delta) {
    wake();
    seekTo(pos() + delta);
  });
  bPlay.addEventListener('click', toggle);
  bar.addEventListener('input', function () { dragging = true; tEl.textContent = fmt(bar.value / 1000 * info.dur); });
  bar.addEventListener('change', function () { dragging = false; wake(); seekTo(bar.value / 1000 * info.dur); });
  full.addEventListener('click', function () {        // на весь екран — разом з кнопками (пауза, гучність, серії)
    if (panel) { panel.full(); return; }
    if (document.fullscreenElement) document.exitFullscreen(); else if (box.requestFullscreen) box.requestFullscreen();
  });
  // гучність: свої кнопки плеєра роздачі (у <video> тут нема стандартних). Запам'ятовується між сторінками.
  var mute = document.getElementById('kswmute'), vol = document.getElementById('kswvol');
  function volShow() {
    var off = v.muted || v.volume === 0;
    mute.setAttribute('data-v', off ? 'off' : v.volume < 0.5 ? 'lo' : 'hi');
    mute.setAttribute('aria-pressed', off ? 'true' : 'false');
    mute.setAttribute('aria-label', off ? 'Увімкнути звук' : 'Вимкнути звук');
    vol.value = String(Math.round((v.muted ? 0 : v.volume) * 100));
  }
  function volSet(x) {
    x = Math.max(0, Math.min(1, x));
    v.volume = x; v.muted = x === 0;                   // запамʼятає kinoVolume
    volShow();
  }
  if (mute && vol) {
    v.volume = 0.5;
    if (v.volume !== 0.5) vol.hidden = true;           // iPhone: гучність лише кнопками телефона — лишаємо кнопку звуку
    kinoVolume(v);
    volShow();
    vol.addEventListener('input', function () { volSet(vol.value / 100); });
    mute.addEventListener('click', function () {
      if (v.muted || v.volume === 0) { v.muted = false; if (v.volume === 0) v.volume = 0.5; } else v.muted = true;
      volShow();
    });
    v.addEventListener('volumechange', volShow);
  }
  // ── Кнопки поверх відео, як у звичайних плеєрах: під час перегляду ховаються через 3 с без руху/дотику/клавіш
  // (разом з курсором); видно, поки пауза, тягнемо повзунок або (лише на ТБ) фокус пульта всередині кнопок.
  var idleT = 0, wakeTap = false, isTv = document.documentElement.classList.contains('tv');
  function isIdle() { return box.classList.contains('k-idle'); }
  function ctlH() {                                    // повідомлення — над кнопками, а не під ними
    if (panel) { panel.sync(); return; }               // своя панель рахує висоту сама
    var hid = ctl.hidden || (isIdle() && getComputedStyle(ctl).position === 'absolute');
    box.style.setProperty('--kswh', hid ? '0px' : ctl.offsetHeight + 'px');
  }
  function focusInCtl() {
    if (!isTv) return false;                         // на ПК і телефоні фокус на кнопці не тримає панель: ховається через 3 с, будь-яка клавіша чи рух повертає
    var a = document.activeElement;
    if (!a || a === document.body || !ctl.contains(a)) return false;
    try { return a.matches(':focus-visible'); } catch (e) { return true; }   // старий рушій — краще не ховати
  }
  function sleep() {
    idleT = 0;
    if (!info || v.paused || dragging || (panel ? panel.holds() : focusInCtl())) { idleT = setTimeout(sleep, 3000); return; }
    box.classList.add('k-idle'); if (panel) panel.hide(true); else ctlH();
  }
  function wake() {                                    // true — кнопки були сховані
    var was = isIdle();
    if (was) { box.classList.remove('k-idle'); if (panel) panel.hide(false); else ctlH(); }
    clearTimeout(idleT); idleT = setTimeout(sleep, 3000);
    return was;
  }
  function wakeEv(e) {
    if (panel && e.type === 'pointerdown') panel.down(e, isIdle());
    // дотик по схованих кнопках лише показує їх, а не ставить на паузу (миша — показала вже рухом)
    if (wake() && e.type !== 'mousemove' && e.pointerType !== 'mouse') {
      wakeTap = true; setTimeout(function () { wakeTap = false; }, 700);
    }
  }
  box.addEventListener('mousemove', wakeEv);
  box.addEventListener('pointerdown', wakeEv, true);
  box.addEventListener('touchstart', wakeEv, true);
  document.addEventListener('keydown', function (e) {
    if (!info) return;
    if (wake() && isTv) { e.preventDefault(); e.stopPropagation(); }   // ТБ: перша кнопка пульта лише показує панель
  }, true);
  ctl.addEventListener('focusin', function () { wake(); });
  document.addEventListener('fullscreenchange', ctlH);
  window.addEventListener('resize', ctlH);
  v.addEventListener('pause', wake);
  v.addEventListener('play', wake);
  v.addEventListener('click', function (e) {
    if (panel) { wakeTap = false; panel.videoClick(e); return; }
    if (wakeTap) { wakeTap = false; return; }
    toggle();
  });
  document.addEventListener('keydown', function (e) {
    if (!info || /INPUT|SELECT|TEXTAREA/.test((e.target || {}).tagName || '') || (e.target && e.target.closest && e.target.closest('.k-spd'))) return;
    if (panel && (e.ctrlKey || e.metaKey || e.altKey || (e.key === ' ' && e.target.tagName === 'BUTTON'))) return;   // пробіл на кнопці панелі тисне її
    if (e.key === ' ' || e.key === 'k') { e.preventDefault(); toggle(); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); seekStep(1); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); seekStep(-1); }
    else if (e.key === 'f' || (panel && e.code === 'KeyF')) full.click();
    else if (e.key === 'm' && mute) mute.click();
    else if (e.key === 'ArrowUp' && vol) { e.preventDefault(); volSet((v.muted ? 0 : v.volume) + 0.1); }
    else if (e.key === 'ArrowDown' && vol) { e.preventDefault(); volSet((v.muted ? 0 : v.volume) - 0.1); }
  });
  aud.addEventListener('change', function () { aIdx = +aud.value; load(pos(), st ? st.playing : !v.paused); });
  if (epSel) {
    eps.forEach(function (e) { var o = document.createElement('option'); o.value = e.i; o.textContent = e.l; epSel.appendChild(o); });
    epSel.value = cur;
    epSel.addEventListener('change', function () { cur = +epSel.value; start(); });
  }

  // ── Кімната: той самий протокол, що в програмі й кінозалі ──
  var spd = window.knRoomSpeed ? window.knRoomSpeed({
    after: peersEl, send: function (o) { if (!ws || ws.readyState !== 1) return false; send(o); return true; }, toast: toast,
    playing: function () { return !v.paused && !v.ended; }, me: function () { return me; }, iid: function () { return 0; }
  }) : null;
  if (spd) spd.show(false);                              // з'являється, коли людина в кімнаті (натиснула «Дивитись тут»)
  function connect() {
    var gen = ++wsGen;
    if (ws) { ws.onclose = ws.onmessage = ws.onopen = null; try { ws.close(); } catch (x) {} }
    ws = new WebSocket(location.origin.replace(/^http/, 'ws') + info.ws);
    ws.onopen = function () {
      if (gen !== wsGen) return;
      retry = 0;
      if (spd) { spd.reset(); spd.show(true); }
      send({t: 'hello', pos: pos(), speed_v1: !!spd}); ping();
    };
    ws.onmessage = function (e) { if (gen === wsGen) onMsg(JSON.parse(e.data)); };
    ws.onclose = function (e) {
      if (gen !== wsGen) return;
      ws = null; st = null; v.playbackRate = 1;
      if (e.code === 4403) { peersEl.textContent = 'Разом зараз недоступно — дивишся сам(-а)'; return; }
      retry = Math.min(retry + 1, 6); setTimeout(function () { if (gen === wsGen) connect(); }, 1000 * retry);
    };
  }
  function ping() { send({t: 'ping', c: now()}); }
  setInterval(ping, 10000);
  function onMsg(d) {
    if (d.t === 'pong') { rtt = now() - d.c; return; }
    if (spd && spd.on(d)) return;
    if (d.t !== 'state') return;
    var half = (rtt > 0 ? rtt : 150) / 2000;           // першої відповіді на ping ще нема — типова затримка
    st = {playing: d.playing, pos: d.pos, recv: now(), hold: (+d.hold || 0) - half};
    var list = d.who || [], ids = {}, names = [];
    list.forEach(function (p) {
      ids[p.id] = 1; if (p.id !== me) names.push(p.name);
      if (!first && !who[p.id] && p.id !== me) toast('👋 ' + p.name + ' приєднується');
    });
    who = ids;
    peersEl.textContent = names.length ? '👥 Дивишся разом з: ' + names.join(', ') : '👤 Поки сам(-а) — хто відкриє цю роздачу (ТВ, телефон, комп), буде разом';
    if (!first && d.by && d.by !== '0' && d.by !== me) {
      if (d.why === 'pause') toast('⏸ ' + d.byName + ' — пауза');
      else if (d.why === 'play') toast('▶ ' + d.byName + ' — далі');
      else if (d.why === 'seek') toast('⏩ ' + d.byName + ' перемотує');
    }
    if (first) {
      first = false;
      if (list.filter(function (p) { return !p.away; }).length <= 1 && !d.playing) {           // сам — стартуємо; дивився раніше — з того ж місця
        var from = st.pos < 1 && info.resume > 0 ? info.resume : st.pos;
        if (from !== st.pos) toast('▶ Продовжуємо з ' + fmt(from));
        st = mk(true, from, 0); send({t: from !== d.pos ? 'seek' : 'play', pos: from});
        if (from !== d.pos) send({t: 'play', pos: from});
        load(from, true, true);                        // коли відео стартує — уточнимо кімнаті місце (ready)
        return;
      }
      // кімната вже грає: поки вантажусь (2–18 с), вона поїде далі — стартуємо з запасом на завантаження
      load(st.playing ? expectedIn(loadDur + 0.5) : st.pos, st.playing);
      return;
    }
    apply(d.by === me && loading ? 'echo' : d.why);    // відгук на мою ж перемотку — не привід ще раз стрибати
  }
  // Кімната стоїть (hold — усі вантажать нове місце), а я вже поїхав — чекаю на паузі, щоб рушити разом.
  function waitHold(d) {
    if (d > 0.3 && (holdLeft() > 0 || holdWait)) {
      holdWait = true;
      if (!v.paused) { ignore(600); v.pause(); }
      clearTimeout(waitHold.t);
      waitHold.t = setTimeout(function () { if (holdWait) apply('echo'); }, Math.max(100, (Math.max(0, holdLeft()) + d - 0.2) * 1000));
      return true;
    }
    if (holdWait) { holdWait = false; if (v.paused && !v.ended) play_(); }
    return false;
  }
  function apply(why) {
    if (!st) return;
    if (loading) { if (isAct(why) || !isAct(pend)) pend = why || 'echo'; if (st && st.playing && v.paused && v.readyState > 1) play_(); return; }   // решту — в ready()
    var act = isAct(why) || !st.playing;
    var d = pos() - expected();
    if (Math.abs(d) > (act ? 1.5 : FAR) && (act || now() - lastJump > 4000)) {
      diag('jump', d, why || 'seedweb');
      holdWait = false;
      load(st.playing ? expectedIn(loadDur + 0.5) : expected(), st.playing);
      return;
    }
    ignore(600);
    if (st.playing) {
      if (!waitHold(d) && v.paused && !v.ended) play_();
    } else {
      holdWait = false;
      if (!v.paused) v.pause();
      v.playbackRate = 1;
    }
  }
  setInterval(function () {                             // раз на секунду: час, повзунок, плавна підгонка
    if (!info) return;
    var p = pos();
    if (!dragging) { tEl.textContent = fmt(p); bar.value = Math.round(p / info.dur * 1000); }
    if (!st || loading || v.readyState < 3) return;
    var d = p - expected();
    if (st.playing) {
      if (v.paused && !holdWait) return;   // зупинилось не з нашої волі (кінець файлу, навушники, медіакнопка) — не женемо
      if (waitHold(d)) return;
      if (Math.abs(d) > FAR) {
        if (now() - lastJump > 4000) { v.playbackRate = 1; diag('jump', d, 'tick'); load(expectedIn(loadDur + 0.5), true); }
      }
      else if (Math.abs(d) > 2) v.playbackRate = d > 0 ? 0.8 : 1.25;
      else if (Math.abs(d) > 0.3) v.playbackRate = d > 0 ? 0.95 : 1.05;
      else v.playbackRate = 1;
    } else if (!v.paused) { holdWait = false; ignore(600); v.pause(); }
  }, 1000);

  var startGen = 0, OPEN_FAIL = 'Не вдалося відкрити — спробуй ще раз або відкрий у VLC.';
  function start() {
    var sg = ++startGen;                               // перемкнули серію, поки чекали відповідь, — стару відкидаємо
    wsGen++; if (ws) ws.close(); ws = null; st = null; first = true; who = {};
    info = null; load.gen++; v.removeAttribute('src'); v.load();   // і недороблену перемотку старої серії — теж
    off = 0; loading = false; target = 0; skipTo = 0; pend = '';     // позиція старої серії не має потрапити в кімнату нової (hello шле pos())
    blocked = false;
    say('Готую…');
    fetch('/kino/api/seedweb/' + h + '/' + cur, {credentials: 'same-origin'}).then(function (r) {
      if (!r.ok) throw new Error(r.status); return r.json();
    }).then(function (d) {
      if (sg !== startGen) return null;
      return canDecode(d).then(function (ok) { d.ok = ok; return d; });
    }).then(function (d) {
      if (!d || sg !== startGen) return;
      info = null; blackSaid = false; go.hidden = true;
      // Перевірка: чи потягне цей браузер картинку (її не перестискаємо). Кодека не знає зовсім — не пускаємо.
      if (!d.vtype || !v.canPlayType(d.vtype)) {
        ctl.hidden = true;
        say('Цей браузер не може показати картинку ' + vdesc(d) + '. Відкрий ' + vlcWhere() + NOPIC_TAIL);
        return;
      }
      // mediaCapabilities каже «не може» (4K/HDR) — часто помиляється, тож лише попереджаємо
      if (d.ok === 'no') {
        ctl.hidden = true;
        say('Схоже, цей браузер не може показати ' + vdesc(d) + ' — може бути чорний екран. Надійніше ' + vlcWhere() +
            ' або в програмі на ТВ чи телефоні.');
        var tryB = document.createElement('button');
        tryB.type = 'button'; tryB.className = 'k-btn k-swtry'; tryB.textContent = 'Спробувати все одно';
        tryB.addEventListener('click', function () {
          if (sg !== startGen) return;
          say('');
          try { begin(d); } catch (e) { info = null; ctl.hidden = true; say(OPEN_FAIL); go.hidden = false; }
        });
        msg.appendChild(document.createTextNode(' '));
        msg.appendChild(tryB);
        return;
      }
      begin(d);
    }).catch(function () { if (sg !== startGen) return; say(OPEN_FAIL); go.hidden = false; });
  }
  function begin(d) {
    info = d; me = d.me; aIdx = d.a; blackSaid = false;
    aud.textContent = '';
    d.audio.forEach(function (a) {
      var o = document.createElement('option'); o.value = a.index; o.textContent = a.label; aud.appendChild(o);
    });
    if (d.a != null) aud.value = d.a;
    dEl.textContent = fmt(d.dur);
    var conv = d.audio.filter(function (a) { return a.index === d.a && a.conv; }).length;
    qEl.textContent = '🎞 Картинка — оригінал 1:1 (' + d.vcodec + ', ' + d.res + ', без перестискання). 🔊 Звук — ' +
      (conv ? 'перетворюється на льоту в AAC 2.0 ' + d.aac + ' кбіт/с, щоб браузер грав.' : 'як є.') +
      ' Перемотка — 1–2 с (сервер готує потік з нового місця).' +
      (d.ok === 'hdr' ? ' ⚠️ HDR тут може виглядати блідо — для кращих кольорів відкрий у VLC.' : '');
    go.hidden = true; ctl.hidden = false; say('');
    wake();
    connect();
  }

  // ── Своя панель, як у плеєрі фільму (ті самі класи .kp-*). Джерело правди — старі кнопки й списки в #kswctl:
  // панель лише тисне їх і ставить у них значення. На ТВ (html.tv) її нема. ──
  function buildPanel() {
    var scr = v.parentNode, kit = kinoPanelKit(), IC = kit.IC, seekIcon = kit.seekIcon, el = kit.el, btn = kit.btn;
    var attr = kit.attr, text = kit.text, show = kit.show;
    var coarse = !!(window.matchMedia && window.matchMedia('(pointer: coarse)').matches);
    var ui = el('div', 'kp-ui');
    var title = el('div', 'kp-title kp-fade');
    var mid = el('div', 'kp-mid');
    var back = btn('kp-b kp-skip', 'Назад на ' + KINO_SEEK_BACK + ' секунд', seekIcon(KINO_SEEK_BACK, true));
    var big = btn('kp-big', 'Відтворити', IC.play);
    var fwd = btn('kp-b kp-skip', 'Уперед на ' + KINO_SEEK_FWD + ' секунд', seekIcon(KINO_SEEK_FWD, false));
    mid.appendChild(back); mid.appendChild(big); mid.appendChild(fwd);
    var strip = el('div', 'kp-bar kp-fade');
    var play = btn('kp-b kp-play', 'Відтворити', IC.play + IC.pause);
    var cont = el('div', 'kp-box');
    var tlrow = el('div', 'kp-tlrow');
    var tl = el('div', 'kp-tl', '<div class="kp-track"><i class="kp-buf"></i><i class="kp-pos"></i></div><div class="kp-tip" hidden></div>');
    tl.tabIndex = 0;
    tl.setAttribute('role', 'slider');
    tl.setAttribute('aria-label', 'Перемотка');
    tl.setAttribute('aria-valuemin', '0');
    var bufBar = tl.querySelector('.kp-buf'), posBar = tl.querySelector('.kp-pos'), tip = tl.querySelector('.kp-tip');
    tlrow.appendChild(tl);
    var pmute = btn('kp-b kp-mute', 'Вимкнути звук', IC.vol + IC.mute);
    var pvol = el('input', 'kp-vol');
    pvol.type = 'range'; pvol.min = '0'; pvol.max = '100'; pvol.step = '5';
    pvol.setAttribute('aria-label', 'Гучність');
    var time = el('span', 'kp-time');
    var gap = el('span', 'kp-gap');
    var ear = btn('kp-b kp-ear', 'Озвучка', IC.ear);
    var epb = btn('kp-b kp-eps', 'Серія', IC.ep);
    var pfull = btn('kp-b kp-fs', 'На весь екран', IC.fs + IC.fsx);
    [ear, epb].forEach(function (b) { b.setAttribute('aria-haspopup', 'true'); b.setAttribute('aria-expanded', 'false'); });
    [tlrow, pmute, pvol, time, gap, ear, epb, pfull].forEach(function (x) { cont.appendChild(x); });
    strip.appendChild(play); strip.appendChild(cont);
    var menu = el('div', 'kp-menu kp-fade');
    menu.setAttribute('role', 'menu');
    menu.hidden = true;
    var spin = el('div', 'kp-spin');
    spin.setAttribute('aria-hidden', 'true');
    [title, mid, spin, strip, menu].forEach(function (x) { ui.appendChild(x); });

    var barH = 64, drag = false, dragAt = 0, waiting = false, opener = null;
    var tapHidden = false, ptr = 'mouse', clickT = 0, closedByClick = false, firstClick = null;
    function length() { return info ? info.dur : 0; }
    function isPaused() { return loading ? blocked || !!(st && !st.playing) : v.paused; }
    function holds() {                                   // коли панель не ховати: меню, тягнуть смугу, фокус з клавіатури
      var a = document.activeElement;
      if (!menu.hidden || drag) return true;
      if (!a || !ui.contains(a)) return false;
      try { return a.matches(':focus-visible'); } catch (x) { return false; }
    }
    function hide(on) {
      scr.classList.toggle('kp-hide', on);
      box.style.setProperty('--kswh', ctl.hidden || on ? '0px' : barH + 'px');
    }

    // ── меню: озвучка й серії ──
    function closeMenu(refocus) {
      if (menu.hidden) return;
      var had = menu.contains(document.activeElement);
      menu.hidden = true;
      scr.classList.remove('kp-menuopen');
      opener.setAttribute('aria-expanded', 'false');
      if (refocus && had) opener.focus();
      opener = null;
      wake();
    }
    function fill() {
      var sel = opener === ear ? aud : epSel;
      menu.textContent = '';
      menu.appendChild(el('div', 'kp-mh')).textContent = opener === ear ? 'Озвучка' : 'Серія';
      [].forEach.call(sel.options, function (o) {
        var b = btn('kp-item', '', '');
        b.appendChild(el('span', 'kp-lb')).textContent = o.textContent;
        b.setAttribute('role', 'menuitemradio');
        b.setAttribute('aria-checked', o.value === sel.value ? 'true' : 'false');
        b.addEventListener('click', function () {
          var same = o.value === sel.value;
          closeMenu(true);
          if (same) return;                              // та сама — потік не перезапускаємо
          sel.value = o.value;
          sel.dispatchEvent(new Event('change'));
          sync();
        });
        menu.appendChild(b);
      });
    }
    function openMenu(from, e) {
      if (opener === from) { closeMenu(true); return; }
      closeMenu(false);
      opener = from;
      menu.hidden = false;
      scr.classList.add('kp-menuopen');
      from.setAttribute('aria-expanded', 'true');
      fill();
      var cur = menu.querySelector('[aria-checked="true"]') || menu.querySelector('.kp-item');
      menu.scrollTop = 0;
      if (cur) menu.scrollTop = Math.max(0, cur.offsetTop - menu.clientHeight / 2);   // довгий список серій — вибрана на видноті
      if (cur && !e.detail) cur.focus();
      wake();
    }
    ear.addEventListener('click', function (e) { openMenu(ear, e); });
    epb.addEventListener('click', function (e) { openMenu(epb, e); });
    menu.addEventListener('keydown', function (e) {
      var k = e.key, items = [].slice.call(menu.querySelectorAll('.kp-item')), at = items.indexOf(document.activeElement);
      var step = k === 'ArrowDown' || k === 'ArrowRight' ? 1 : k === 'ArrowUp' || k === 'ArrowLeft' ? -1 : 0;
      if (step && items.length) {
        e.preventDefault(); e.stopPropagation();
        items[at < 0 ? 0 : (at + step + items.length) % items.length].focus();
      } else if (k === 'Tab') closeMenu(true);
    });
    document.addEventListener('keydown', function (e) {
      if (panel && (e.key === 'Escape' || e.key === 'Esc') && !menu.hidden) { e.preventDefault(); e.stopPropagation(); closeMenu(true); }
    }, true);
    document.addEventListener('pointerdown', function (e) {
      closedByClick = false;
      if (menu.hidden || menu.contains(e.target) || opener.contains(e.target)) return;
      closeMenu(false);
      closedByClick = true;                              // цей клік лише закрив меню — паузу не ставить
    }, true);

    // ── мишка не лишає фокуса: пробіл і стрілки далі керують плеєром ──
    ui.addEventListener('mousedown', function (e) {
      if (e.target.closest && e.target.closest('button')) e.preventDefault();
    });
    scr.addEventListener('pointerdown', function (e) {
      var a = document.activeElement;
      if (a && a !== e.target && ui.contains(a) && !a.contains(e.target)) a.blur();
    }, true);
    var volHeld = false;
    function volDone() { if (volHeld) { volHeld = false; pvol.blur(); } }
    pvol.addEventListener('pointerdown', function () { volHeld = true; });
    window.addEventListener('pointerup', volDone);
    window.addEventListener('pointercancel', volDone);

    // ── кнопки ──
    play.addEventListener('click', toggle);
    big.addEventListener('click', function (e) {
      // другий клік подвійного кліку по відео влучив у велику ▶ — це «на весь екран»
      if (e.detail && firstClick && now() - firstClick.at < 600) {
        clearTimeout(clickT);
        restore(firstClick.paused);
        firstClick = null;
        toggleFull();
        return;
      }
      toggle();
    });
    back.addEventListener('click', function () { seekStep(-1); });
    fwd.addEventListener('click', function () { seekStep(1); });
    pmute.addEventListener('click', function () { mute.click(); });
    pvol.addEventListener('input', function () { volSet(pvol.value / 100); });
    function fsElement() { return document.fullscreenElement || document.webkitFullscreenElement || null; }
    // iPhone на весь екран уміє лише саме відео з рідними кнопками, а з потоком, що перезапускається, вони не працюють
    var fsCall = scr.requestFullscreen || scr.webkitRequestFullscreen;
    function toggleFull() {
      var p;
      try {
        if (fsElement()) p = (document.exitFullscreen || document.webkitExitFullscreen).call(document);
        else if (fsCall) p = fsCall.call(scr);
      } catch (x) { toast('Браузер не дав відкрити на весь екран'); return; }
      if (p && p.then) p.then(function () {
        var o = window.screen && window.screen.orientation;
        if (coarse && fsElement() && o && o.lock) { var l = o.lock('landscape'); if (l && l.catch) l.catch(function () {}); }
      }, function () { toast('Браузер не дав відкрити на весь екран'); });
    }
    show(pfull, !!fsCall);
    pfull.addEventListener('click', function () { full.click(); });

    // ── клік і дотик по відео ──
    function restore(paused) { if (v.paused !== paused) toggle(); }   // через toggle — кімната теж дізнається
    function videoClick(e) {
      if (!info) return;
      if (closedByClick) { closedByClick = false; return; }
      if (ptr === 'touch' || ptr === 'pen') {
        if (tapHidden || v.paused) wake(); else if (!holds()) { clearTimeout(idleT); box.classList.add('k-idle'); hide(true); }
        return;
      }
      wake();
      clearTimeout(clickT);
      if (e.detail > 1) return;                          // подвійний клік — на весь екран, без паузи всій кімнаті
      firstClick = { at: now(), paused: v.paused };
      var want = !v.paused;                              // намір на мить кліку: чужа пауза за ці пів секунди його не перевертає
      clickT = setTimeout(function () { restore(want); }, alone() ? 220 : 500);
    }
    v.addEventListener('dblclick', function () {
      if (!info || ptr === 'touch' || ptr === 'pen') return;
      clearTimeout(clickT);
      if (firstClick && now() - firstClick.at < 1500) restore(firstClick.paused);
      firstClick = null;
      toggleFull();
    });

    // ── смуга перемотки: тягнемо лише картинку смуги, а місце міняємо один раз, коли відпустили ──
    function atX(x) {
      var r = tl.querySelector('.kp-track').getBoundingClientRect();
      return Math.max(0, Math.min(1, r.width ? (x - r.left) / r.width : 0));
    }
    function paint() {
      var d = length(), t = !d ? 0 : drag ? dragAt : pos(), end = 0, b = v.buffered;
      if (d && !loading) {                               // потік почато з off — буфер рахуємо від нього
        for (var i = 0; i < b.length; i++) if (off + b.start(i) <= t + 0.5 && off + b.end(i) > end) end = off + b.end(i);
      }
      posBar.style.width = (d > 0 ? Math.min(100, t / d * 100) : 0) + '%';
      bufBar.style.width = (d > 0 ? Math.min(100, end / d * 100) : 0) + '%';
      text(time, fmt(t) + ' / ' + fmt(d));
      attr(tl, 'aria-valuemax', String(Math.floor(d)));
      attr(tl, 'aria-valuenow', String(Math.floor(t)));
      attr(tl, 'aria-valuetext', fmt(t) + ' з ' + fmt(d));
    }
    function jump(t) { wake(); seekTo(t); }
    function hover(x) {
      var d = length(), k = atX(x), r = tl.getBoundingClientRect();
      if (!(d > 0)) return;
      tip.hidden = false;
      tip.textContent = fmt(k * d);
      var half = tip.offsetWidth / 2;
      tip.style.left = Math.max(half, Math.min(r.width - half, x - r.left)) + 'px';
    }
    function release() { drag = false; dragging = false; }
    tl.addEventListener('pointerdown', function (e) {
      if (e.button > 0 || !(length() > 0)) return;
      e.preventDefault();
      drag = dragging = true;                            // dragging — рушій не чіпає повзунок і не ховає кнопки
      dragAt = atX(e.clientX) * length();
      try { tl.setPointerCapture(e.pointerId); } catch (x) {}
      wake(); paint(); hover(e.clientX);
    });
    tl.addEventListener('pointermove', function (e) {
      if (drag) { dragAt = atX(e.clientX) * length(); paint(); wake(); }
      hover(e.clientX);
    });
    tl.addEventListener('pointerup', function (e) {
      if (!drag) return;
      release();
      tip.hidden = e.pointerType !== 'mouse';
      jump(atX(e.clientX) * length()); paint();
    });
    tl.addEventListener('pointercancel', function () { release(); tip.hidden = true; wake(); paint(); });
    tl.addEventListener('pointerleave', function () { if (!drag) tip.hidden = true; });
    tl.addEventListener('keydown', function (e) {
      if (e.key !== 'Home' && e.key !== 'End') return;
      e.preventDefault();
      jump(e.key === 'Home' ? 0 : Math.max(0, length() - 5));
    });

    // ── стан ──
    function sync() {
      var paused = isPaused(), silent = v.muted || v.volume === 0;
      show(ui, !ctl.hidden);
      if (ctl.hidden) closeMenu(false);
      scr.classList.toggle('kp-paused', paused);
      scr.classList.toggle('kp-noinfo', !info);
      scr.classList.toggle('kp-busy', !!info && ((loading && !blocked) || (waiting && !v.paused)));
      attr(play, 'aria-label', paused ? 'Відтворити' : 'Пауза');
      attr(play, 'title', paused ? 'Відтворити' : 'Пауза');
      scr.classList.toggle('kp-silent', silent);
      attr(pmute, 'aria-label', silent ? 'Увімкнути звук' : 'Вимкнути звук');
      attr(pmute, 'title', silent ? 'Увімкнути звук' : 'Вимкнути звук');
      var shown = String(silent ? 0 : Math.round(v.volume * 100));
      if (pvol.value !== shown) pvol.value = shown;
      show(pvol, !vol.hidden);
      show(ear, aud.options.length > 1);
      show(epb, !!epSel && epSel.options.length > 1);
      var ep = eps.length > 1 && eps.filter(function (x) { return x.i === cur; })[0];
      text(title, ep ? ep.l : '');
      var fsOn = !!fsElement();
      scr.classList.toggle('kp-isfs', fsOn);
      attr(pfull, 'aria-label', fsOn ? 'Вийти з повного екрана' : 'На весь екран');
      attr(pfull, 'title', fsOn ? 'Вийти з повного екрана' : 'На весь екран');
      layout();
      paint();
    }

    // ── три ширини, як у панелі фільму ──
    var size = '';
    function layout() {
      var w = scr.clientWidth;
      if (!w) return;
      var next = w >= 900 ? '' : w >= (coarse ? 560 : 660) ? 'kp-two' : 'kp-two kp-narrow';
      if (next !== size) {
        size = next;
        var narrow = next.indexOf('narrow') >= 0;
        scr.classList.toggle('kp-two', !!next);
        scr.classList.toggle('kp-narrow', narrow);
        if (next) cont.insertBefore(play, cont.children[1]); else strip.insertBefore(play, cont);
        if (narrow) { tlrow.appendChild(time); ui.insertBefore(pmute, mid); }
        else { cont.insertBefore(pmute, pvol); cont.insertBefore(time, gap); }
        pmute.classList.toggle('kp-fade', narrow);
      }
      var hgt = strip.offsetHeight;
      if (hgt) { barH = hgt + (scr.classList.contains('kp-narrow') ? 4 : 12); scr.style.setProperty('--kp-bar', barH + 'px'); }
      box.style.setProperty('--kswh', ctl.hidden || scr.classList.contains('kp-hide') ? '0px' : barH + 'px');
    }

    ['play', 'playing', 'pause', 'ended', 'emptied', 'volumechange', 'progress', 'loadedmetadata'].forEach(function (n) {
      v.addEventListener(n, function () { if (n !== 'progress') waiting = false; sync(); });
    });
    ['waiting', 'seeking'].forEach(function (n) { v.addEventListener(n, function () { waiting = true; sync(); }); });
    ['canplay', 'seeked', 'error'].forEach(function (n) { v.addEventListener(n, function () { waiting = false; sync(); }); });
    v.addEventListener('timeupdate', function () { if (!scr.classList.contains('kp-hide')) paint(); });
    aud.addEventListener('change', sync);
    ['fullscreenchange', 'webkitfullscreenchange'].forEach(function (n) {
      document.addEventListener(n, function () {
        if (!fsElement()) { try { window.screen.orientation.unlock(); } catch (x) {} }
        sync(); wake();
      });
    });
    ui.addEventListener('focusin', function () { wake(); });

    scr.appendChild(ui);
    scr.classList.add('k-ui');
    box.classList.add('kp-on');
    if (box.parentNode.classList.contains('kn-pl')) box.parentNode.classList.add('kp-wide');
    if (window.ResizeObserver) new window.ResizeObserver(layout).observe(scr);
    window.addEventListener('resize', layout);
    return {
      sync: sync, holds: holds, hide: hide, full: toggleFull, videoClick: videoClick,
      down: function (e, hidden) { ptr = e.pointerType || 'mouse'; tapHidden = hidden; }
    };
  }
  if (!isTv && window.PointerEvent && window.Event && typeof Event === 'function') {
    try { panel = buildPanel(); panel.sync(); }
    catch (x) {                                          // щось не так — лишаються старі кнопки
      panel = null;
      v.parentNode.classList.remove('k-ui');
      box.classList.remove('kp-on');
      var half = v.parentNode.querySelector('.kp-ui');
      if (half) half.remove();
      if (window.console) console.error(x);
    }
  }
  go.addEventListener('click', start);
})();

// ── ТБ: клавіатура на екрані — лише після OK на полі ───────────────────────────
// Пульт, проходячи стрілками повз поле пошуку (чи autofocus), не має відкривати клавіатуру на пів екрана.
// Поле «замкнене» (readOnly), поки на ньому не натиснули OK/Enter чи не клацнули; пішли з поля — знову замкнене.
// Поля, що readonly за задумом (посилання для VLC тощо), не чіпаємо: наші позначені data-kb.
(function () {
  if (!document.documentElement.classList.contains('tv')) return;
  var armed = null, refocus = false, baseH = 0, shrunk = false;
  function textish(el) {
    if (!el || !el.tagName) return false;
    if (el.tagName === 'TEXTAREA') return true;
    if (el.tagName !== 'INPUT') return false;
    return /^(text|search|email|url|tel|password|number)$/.test((el.getAttribute('type') || 'text').toLowerCase());
  }
  function ours(el) { return el.hasAttribute('data-kb'); }
  function lock(el) {
    if (!textish(el) || (el.readOnly && !ours(el))) return;     // readonly у самій розмітці — так і лишаємо
    el.setAttribute('data-kb', '1');
    el.readOnly = true;
    if (armed === el) armed = null;
  }
  function bounce(el) {                     // перефокус: так WebView відкриває/ховає клавіатуру для нового readOnly
    refocus = true;
    el.blur();
    setTimeout(function () { el.focus(); refocus = false; }, 30);
  }
  function arm(el) {
    armed = el; el.readOnly = false;
    baseH = window.innerHeight; shrunk = false;
    bounce(el);
    setTimeout(function () { try { var n = el.value.length; el.setSelectionRange(n, n); } catch (x) {} }, 40);
  }
  function lockAll(root) {
    var list = (root || document).querySelectorAll ? (root || document).querySelectorAll('input, textarea') : [];
    for (var i = 0; i < list.length; i++) lock(list[i]);
    if (root && root.tagName) lock(root);
  }
  lockAll();
  var a0 = document.activeElement;
  if (textish(a0) && ours(a0)) bounce(a0);           // autofocus уже встиг відкрити клавіатуру — ховаємо
  if (window.MutationObserver) new MutationObserver(function (ms) {
    for (var i = 0; i < ms.length; i++) for (var j = 0; j < ms[i].addedNodes.length; j++) {
      var nd = ms[i].addedNodes[j];
      if (nd.nodeType === 1) lockAll(nd);
    }
  }).observe(document.body, { childList: true, subtree: true });
  document.addEventListener('focusin', function (e) {
    var t = e.target;
    if (refocus || t === armed || !textish(t) || t.readOnly) return;
    lock(t);                                          // поле, якого ще не бачили (динамічне), — замикаємо одразу
    if (t.readOnly) bounce(t);
  }, true);
  document.addEventListener('focusout', function (e) {
    if (!refocus && textish(e.target) && ours(e.target)) lock(e.target);
  }, true);
  // capture на document — раніше за обробники самого поля (#kq: ↓/Enter → перший постер; форма пошуку)
  document.addEventListener('keydown', function (e) {
    var t = e.target, k = e.keyCode;
    if (!textish(t) || !ours(t)) return;
    if (t.readOnly && (k === 13 || k === 23)) {       // OK на замкненому полі — лише відкрити клавіатуру
      e.preventDefault(); e.stopPropagation(); if (e.stopImmediatePropagation) e.stopImmediatePropagation();
      if (!e.repeat) arm(t);
    } else if (!t.readOnly && (k === 27 || k === 4 || e.key === 'Escape' || e.key === 'GoBack')) {
      e.preventDefault(); e.stopPropagation(); if (e.stopImmediatePropagation) e.stopImmediatePropagation();
      lock(t); bounce(t);                             // сховати клавіатуру, фокус лишається на полі
    }
  }, true);
  document.addEventListener('click', function (e) {
    var t = e.target;
    if (textish(t) && ours(t) && t.readOnly) arm(t);
  }, true);
  // «Назад» на пульті закриває клавіатуру сам (сторінка цього не бачить) — помічаємо по тому, що екран знову повний
  window.addEventListener('resize', function () {
    if (!armed || document.activeElement !== armed) return;
    if (window.innerHeight < baseH - 100) shrunk = true;
    else if (shrunk && window.innerHeight >= baseH - 20) lock(armed);
  });
})();

// Банер для старої версії програми KinoTV: раз на запуск програми: «Оновити» або «Продовжити без оновлення».
// Версію знаємо з User-Agent («KinoTV/1 v16»; старі збірки без номера = 1), останню — з meta kn-app-latest.
(function () {
  var m = /KinoTV\/\d+(?: v(\d+))?/.exec(navigator.userAgent || '');
  var meta = document.querySelector('meta[name="kn-app-latest"]');
  if (!m || !meta) return;
  var mine = m[1] ? +m[1] : 1, latest = +meta.content;
  if (!(latest > mine) || location.pathname === '/kino/app') return;
  try { if (sessionStorage.getItem('kn-oldapp-done') === '1') return; } catch (e) {}
  var wrap = document.createElement('div');
  wrap.className = 'k-oldapp';
  wrap.setAttribute('role', 'alertdialog');
  wrap.setAttribute('aria-modal', 'true');
  wrap.setAttribute('aria-labelledby', 'koldt');
  var box = document.createElement('div');
  box.className = 'k-oldapp-box';
  var h = document.createElement('h2'); h.id = 'koldt'; h.textContent = '⬆️ Є нова версія програми';
  var p = document.createElement('p');
  p.textContent = mine < 17    // спільна швидкість є з 2.6 (17): новішим програмам про неї не кажемо
    ? 'У тебе стара версія програми. У ній не працює спільна швидкість перегляду, і поки ти в кімнаті, іншим теж не вдасться її змінити. Оновлення займе кілька хвилин, вхід і прогрес збережуться.'
    : 'Оновлення займе кілька хвилин, вхід і прогрес збережуться.';
  var upd = document.createElement('a');
  upd.className = 'btn'; upd.href = '/kino/app'; upd.textContent = 'Оновити програму';
  var go = document.createElement('button');
  go.type = 'button'; go.className = 'k-btn'; go.textContent = 'Продовжити без оновлення';
  go.addEventListener('click', function () {
    try { sessionStorage.setItem('kn-oldapp-done', '1'); } catch (e) {}
    wrap.remove();
  });
  var row = document.createElement('div'); row.className = 'k-oldapp-row';
  row.appendChild(upd); row.appendChild(go);
  box.appendChild(h); box.appendChild(p); box.appendChild(row);
  wrap.appendChild(box);
  document.body.appendChild(wrap);
  upd.focus();
})();

/* «Хто дивиться» (/kino/net): раз на 10 с підмінює вміст, якщо він змінився, — без перезавантаження сторінки. */
(function () {
  var box = document.getElementById('knet');
  if (!box || !window.fetch) return;
  var last = '', busy = false, timer = 0;
  function tick() {
    if (document.hidden || busy) return;
    busy = true;
    fetch('/kino/net?part=1', { credentials: 'same-origin' }).then(function (r) {
      if (r.status === 403) clearInterval(timer);          // роль забрали
      return r.ok ? r.text() : '';
    }).then(function (h) {
      busy = false;
      // сторінка входу після редіректу не починається з цього блоку — її не вставляємо
      if (h.indexOf('<div class="knet-body">') === 0 && h !== last) { last = h; box.innerHTML = h; }
    }, function () { busy = false; });
  }
  timer = setInterval(tick, 10000);
  document.addEventListener('visibilitychange', tick);
})();
