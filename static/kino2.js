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
