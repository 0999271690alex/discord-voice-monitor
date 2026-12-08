/* Новий вигляд кінозалу: пошук «у нас + TMDB» поверх сторінки, трейлер на місці банера,
   варіанти з Толоки на сторінці з TMDB, «Ще» закривається кліком повз. */
(function () {
  'use strict';

  // ── пошук ──
  var sov = document.getElementById('knsov');
  var q = document.getElementById('knq');
  var res = document.getElementById('knres');
  var timer = 0, seq = 0, last = '';

  function openSearch(text) {
    if (!sov) return false;
    sov.hidden = false;
    if (text) q.value = text;
    q.focus();
    if (q.value.trim().length >= 2) run();
    return true;
  }
  function closeSearch() { if (sov) sov.hidden = true; }
  function run() {
    var v = q.value.trim();
    if (v === last) return;
    last = v;
    if (v.length < 2) { res.innerHTML = '<p class="kn-hint">Введи хоча б дві літери.</p>'; return; }
    var my = ++seq;
    res.setAttribute('aria-busy', 'true');
    fetch('/kino/api/find?q=' + encodeURIComponent(v), { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) { if (my === seq) { res.innerHTML = j.html || ''; res.removeAttribute('aria-busy'); } })
      .catch(function () { if (my === seq) res.innerHTML = '<p class="kn-hint">Пошук не відповідає — спробуй ще раз.</p>'; });
  }
  if (sov) {
    q.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(run, 280); });
    sov.addEventListener('click', function (e) { if (e.target.closest('[data-close]')) closeSearch(); });
    sov.querySelector('form').addEventListener('submit', function (e) {
      var first = res.querySelector('a.kn-r');
      if (first) { e.preventDefault(); location.href = first.href; }
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !sov.hidden) closeSearch();
      if (e.key === '/' && sov.hidden && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) { e.preventDefault(); openSearch(); }
    });
    document.querySelectorAll('[data-kn=search]').forEach(function (el) {
      if (el.tagName === 'INPUT') {
        el.addEventListener('focus', function () { var t = el.value; el.blur(); openSearch(t); });
      } else {
        el.addEventListener('click', function (e) { if (openSearch()) e.preventDefault(); });
      }
    });
  }

  // ── «Ще»: закрити кліком повз ──
  var more = document.querySelector('.kn-more');
  if (more) document.addEventListener('click', function (e) {
    if (more.open && !more.contains(e.target)) more.open = false;
  });

  // ── трейлер на місці банера (YouTube лише після кліку, без кук) ──
  var tr = document.getElementById('kntr'), box = document.getElementById('kntrbox');
  if (tr && box) {
    tr.addEventListener('click', function () {
      var f = document.createElement('iframe');
      f.referrerPolicy = 'strict-origin-when-cross-origin';
      f.src = 'https://www.youtube-nocookie.com/embed/' + encodeURIComponent(tr.dataset.yt) + '?autoplay=1&rel=0';
      f.title = 'Трейлер';
      f.allow = 'autoplay; encrypted-media; picture-in-picture; fullscreen';
      f.allowFullscreen = true;
      box.appendChild(f);
      box.hidden = false;
      document.getElementById('kntrx').focus();
    });
    document.getElementById('kntrx').addEventListener('click', function () {
      var f = box.querySelector('iframe');
      if (f) f.remove();
      box.hidden = true;
      tr.focus();
    });
  }

  // ── варіанти з Толоки на сторінці з TMDB ──
  var rels = document.getElementById('knrels');
  if (rels) {
    var u = '/kino/api/trels?q=' + encodeURIComponent(rels.dataset.q) + (rels.dataset.y ? '&y=' + rels.dataset.y : '');
    fetch(u, { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) { rels.innerHTML = j.html || ''; })
      .catch(function () { rels.innerHTML = '<p class="kn-hint">Толока не відповідає — спробуй оновити сторінку.</p>'; });
  }
})();

/* Сторінка фільму: ▶ відкриває плеєр на місці банера; вкладки; меню «⋯». */
(function () {
  'use strict';
  var stage = document.getElementById('knstage');
  if (stage) {
    stage.classList.add('kn-js');
    var playBtn = document.getElementById('knplay');
    var back = document.getElementById('knplx');
    var show = function (play) {
      stage.classList.add('playing');
      var v = document.getElementById('kv');
      if (play && v) { var p = v.play(); if (p && p.catch) p.catch(function () {}); }
      window.scrollTo({ top: 0 });
    };
    if (!playBtn) {
      // ще качається — кнопки нема
    } else if (window.KinoTV) {                  // ТВ/телефон: ▶ відкриває плеєр програми
      playBtn.addEventListener('click', function () {
        var b = document.querySelector('#kp .k-tvplay, #knpl .k-seedplay');
        if (b) b.click();
      });
      setTimeout(function () { playBtn.focus(); }, 60);
    } else {
      playBtn.addEventListener('click', function () {
        show(true);
        var g = document.getElementById('kswgo');          // роздача в браузері — свій плеєр «Разом»
        if (g && !g.hidden) g.click();
      });
      if (back) back.addEventListener('click', function () {
        var v = document.getElementById('kv');
        if (v && !v.paused) v.pause();
        stage.classList.remove('playing');
      });
      if (/[?&]n=/.test(location.search) || location.hash === '#play') show(false);
      var over = document.getElementById('kover');        // у кімнаті вже дивляться — одразу показати плеєр
      if (over) {
        if (!over.hidden) show(false);
        new MutationObserver(function () { if (!over.hidden) show(false); })
          .observe(over, { attributes: true, attributeFilter: ['hidden'] });
      }
    }
  }
  var tabs = document.querySelectorAll('.kn-tab');
  if (tabs.length) {
    document.body.classList.add('kn-js-tabs');
    var pick = function (k, focus) {
      tabs.forEach(function (t) {
        var on = t.dataset.tab === k;
        t.setAttribute('aria-selected', on ? 'true' : 'false');
        t.tabIndex = on ? 0 : -1;
        if (on && focus) t.focus();
      });
      document.querySelectorAll('.kn-pane').forEach(function (p) { p.hidden = p.dataset.pane !== k; });
    };
    tabs.forEach(function (t, i) {
      t.addEventListener('click', function () { pick(t.dataset.tab); });
      t.addEventListener('keydown', function (e) {
        var d = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
        if (!d) return;
        e.preventDefault();
        pick(tabs[(i + d + tabs.length) % tabs.length].dataset.tab, true);
      });
    });
    pick(tabs[0].dataset.tab);
    // смуга вкладок на телефоні гортається: згасання справа, поки є що гортати; вибрана — у полі зору
    var strip = document.querySelector('.kn-tabs');
    if (strip) {
      var fade = function () {
        var more = strip.scrollWidth - strip.clientWidth - strip.scrollLeft > 1;
        strip.classList.toggle('kn-more-r', more);
      };
      var reveal = function () {
        var on = strip.querySelector('.kn-tab[aria-selected=true]');
        if (!on) return;
        var l = on.offsetLeft - strip.offsetLeft, r = l + on.offsetWidth;
        if (l < strip.scrollLeft) strip.scrollLeft = Math.max(0, l - 16);
        else if (r > strip.scrollLeft + strip.clientWidth) strip.scrollLeft = r - strip.clientWidth + 48;
        fade();
      };
      strip.addEventListener('scroll', fade);
      window.addEventListener('resize', fade);
      window.addEventListener('load', fade);           // шрифти довантажились — ширини змінились
      strip.addEventListener('click', function () { setTimeout(reveal, 0); });
      strip.addEventListener('keyup', reveal);
      reveal();
      fade();
    }
  }
  var dots = document.querySelectorAll('details.kn-dots');
  if (dots.length) document.addEventListener('click', function (e) {
    dots.forEach(function (d) { if (d.open && !d.contains(e.target)) d.open = false; });
  });
})();

/* Кінець серії: кнопка «Дивитись наступну серію ➜» з'являється на титрах (коли — вирішує kino.js) і лишається
   до самого кінця серії. У кімнаті натискання перемикає всіх разом. */
(function () {
  'use strict';
  var nb = document.getElementById('knext'), kp = document.getElementById('kp'), v = document.getElementById('kv');
  if (!nb || !kp || !v || window.KinoTV) return;
  nb.classList.add('kn-nextbtn');
  nb.textContent = 'Дивитись наступну серію ➜';
  if (nb.dataset.label) nb.title = nb.dataset.label + (nb.dataset.name ? ' · ' + nb.dataset.name : '');
  var leaving = false;
  nb.addEventListener('click', function () {
    if (!leaving && window.knRoomSend) window.knRoomSend({ t: 'end', a: 'next' });
    leaving = true;
  });
  document.addEventListener('kn-end', function (e) {
    var d = e.detail || {};
    if (d.by === kp.dataset.me || d.a !== 'next' || leaving) return;
    leaving = true;
    nb.hidden = false;
    nb.textContent = (d.name || 'Хтось') + ' вмикає наступну серію…';
    setTimeout(function () { nb.click(); }, 600);
  });
  v.addEventListener('ended', function () { nb.hidden = false; });   // кінець серії — кнопка лишається
})();

/* «⚠️ Повідомити про проблему» з меню ⋯: вікно з вибором, що не так; власник отримає ЛС від бота з хвилиною. */
(function () {
  'use strict';
  var dlg = document.getElementById('knrep');
  if (!dlg || typeof dlg.showModal !== 'function') return;
  var form = document.getElementById('knrepf'), msg = document.getElementById('knrepmsg'), goBtn = document.getElementById('knrepgo');
  document.querySelectorAll('[data-kn=report]').forEach(function (b) {
    b.addEventListener('click', function () {
      var d = b.closest('details'); if (d) d.open = false;
      msg.hidden = true; goBtn.disabled = false; goBtn.hidden = false;
      dlg.showModal();
    });
  });
  document.getElementById('knrepx').addEventListener('click', function () { dlg.close(); });
  form.addEventListener('submit', function (e) {
    e.preventDefault();
    var v = document.getElementById('kv');
    var kind = form.querySelector('input[name=kind]:checked');
    goBtn.disabled = true;
    fetch('/kino/api/report', { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ kind: kind ? kind.value : 'other', text: form.elements.text.value,
        path: location.pathname + location.search, title: dlg.dataset.title, pos: v ? Math.floor(v.currentTime || 0) : 0 }) })
      .then(function (r) { return r.json(); })
      .then(function (j) {
        msg.textContent = j.msg || (j.ok ? 'Надіслано.' : 'Не вийшло — спробуй ще раз.');
        msg.hidden = false;
        if (j.ok) { goBtn.hidden = true; form.elements.text.value = ''; setTimeout(function () { if (dlg.open) dlg.close(); }, 2500); }
        else goBtn.disabled = false;
      })
      .catch(function () { msg.textContent = 'Нема звʼязку з сайтом — спробуй ще раз.'; msg.hidden = false; goBtn.disabled = false; });
  });
})();
