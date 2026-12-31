/* Новий вигляд кінозалу: пошук «у нас + TMDB» поверх сторінки, трейлер на місці банера,
   варіанти з Толоки на сторінці з TMDB, «Ще» закривається кліком повз. */
/* Старі WebView (Chrome < 51): NodeList.forEach нема */
if (window.NodeList && !NodeList.prototype.forEach) NodeList.prototype.forEach = Array.prototype.forEach;

(function () {
  'use strict';

  var collectionNode = document.querySelector('[data-seed-collection]');
  if (collectionNode && window.fetch) {
    var collectionHash = collectionNode.getAttribute('data-seed-collection'), collectionTries = 0;
    function checkCollection() {
      if (++collectionTries > 20) return;
      fetch('/kino/api/seed-collection/' + encodeURIComponent(collectionHash), { credentials: 'same-origin' })
        .then(function (r) { if (!r.ok) throw new Error('unavailable'); return r.json(); })
        .then(function (data) {
          if (data.html) collectionNode.innerHTML = data.html;
          if (data.pending) window.setTimeout(checkCollection, 1500);
        }).catch(function () {});
    }
    window.setTimeout(checkCollection, 500);
  }

  // «Частини» франшизи: TMDB відповів не одразу — довантажуємо блок (кеш на сервері, тож зазвичай з 1-го разу).
  var franchiseNode = document.querySelector('[data-franchise]');
  if (franchiseNode && window.fetch) {
    var franchiseId = franchiseNode.getAttribute('data-franchise'), franchiseTries = 0;
    function checkFranchise() {
      if (++franchiseTries > 20) return;
      fetch('/kino/api/franchise/' + encodeURIComponent(franchiseId), { credentials: 'same-origin' })
        .then(function (r) { if (!r.ok) throw new Error('unavailable'); return r.json(); })
        .then(function (data) {
          if (data.html) franchiseNode.innerHTML = data.html;
          if (data.pending) window.setTimeout(checkFranchise, 1500);
        }).catch(function () {});
    }
    window.setTimeout(checkFranchise, 500);
  }

  // Оцінка може прийти після показу сторінки, якщо OMDb відповідає повільно.
  var imdbNode = document.querySelector('[data-imdb-rating]');
  if (imdbNode && window.fetch) {
    var imdbId = imdbNode.getAttribute('data-imdb-rating'), imdbTries = 0;
    function checkImdb() {
      if (++imdbTries > 65) return;
      fetch('/kino/api/imdb-rating/' + encodeURIComponent(imdbId), { credentials: 'same-origin' })
        .then(function (r) { if (!r.ok) throw new Error('unavailable'); return r.json(); })
        .then(function (data) {
          if (typeof data.rating === 'number' && isFinite(data.rating)) {
            // IMDb замінює запасну оцінку TMDB, а не стає поруч із нею
            var tmdbRate = imdbNode.parentNode.querySelector('.k-rate[title^="Оцінка на TMDB"]');
            var rateText = 'IMDb ' + data.rating.toFixed(1).replace('.', ',');
            if (tmdbRate) { tmdbRate.textContent = rateText; tmdbRate.title = 'Оцінка на IMDb'; return; }
            imdbNode.textContent = ' · ' + rateText;
            imdbNode.hidden = false;
          } else if (data.pending) {
            window.setTimeout(checkImdb, 1500);
          }
        }).catch(function () {});
    }
    window.setTimeout(checkImdb, 500);
  }

  // ── пошук ──
  var sov = document.getElementById('knsov');
  var q = document.getElementById('knq');
  var res = document.getElementById('knres');
  var timer = 0, seq = 0, last = '';
  var kb = sov ? sov.querySelector('.kn-kbd') : null;      // ТВ: власна екранна клавіатура замість системної
  var mode = 'search', subAction = '', subLabel = 'Шукати', lang = 'uk', postField = '', postCsrf = '';

  // Розкладки: 9 клавіш у ряду (ТВ). Решта рядів — службові клавіші.
  var LAY = {
    uk: ['абвгґдеєж', 'зиіїйклмн', 'опрстуфхц', "чшщьюя'-."],
    en: ['abcdefghi', 'jklmnopqr', "stuvwxyz'", "-._@/:,!?"],
    num: ['123456789', "0.-_@'/:+&", '!?,;()=%#']
  };
  // екранування для вставки в innerHTML/атрибути: значення з localStorage і запит недовірені (одна функція на весь файл)
  function ea(s) { return String(s).replace(/[&<>"']/g, function (ch) { return ch === '&' ? '&amp;' : ch === '<' ? '&lt;' : ch === '>' ? '&gt;' : ch === '"' ? '&quot;' : '&#39;'; }); }
  function build(l) {
    lang = l;
    kb.setAttribute('data-lang', l);
    var rows = LAY[l], h = '', i, j, first = true;
    for (i = 0; i < rows.length; i++) {
      h += '<div class="kn-kr">';
      for (j = 0; j < rows[i].length; j++) {
        h += '<button type="button" class="kn-key" data-k="' + ea(rows[i].charAt(j)) + '"' + (first ? ' data-first' : '') + '>' +
          ea(rows[i].charAt(j)) + '</button>';
        first = false;
      }
      h += '</div>';
    }
    var o = l === 'uk' ? ['num', '123', 'en', 'EN'] : l === 'en' ? ['num', '123', 'uk', 'УКР'] : ['uk', 'АБВ', 'en', 'EN'];
    h += '<div class="kn-kr"><button type="button" class="kn-key kn-w2" data-k="lang:' + o[0] + '">' + o[1] + '</button>' +
      '<button type="button" class="kn-key kn-w4" data-k="space">пробіл</button>' +
      '<button type="button" class="kn-key kn-w2" data-k="del">⌫ стерти</button>' +
      '<button type="button" class="kn-key" data-k="lang:' + o[2] + '">' + o[3] + '</button></div>';
    if (mode === 'submit' || mode === 'post') h += '<div class="kn-kr kn-ksubr"><button type="button" class="kn-btn kn-pri kn-ksub" data-k="go">' + ea(subLabel) + '</button></div>';
    kb.innerHTML = h;
  }
  function keyEl(k) { return kb.querySelector('[data-k="' + k + '"]'); }
  function recent() {
    try {
      var l = JSON.parse(localStorage.getItem('knrecent') || '[]');
      return Array.isArray(l) ? l.filter(function (x) { return typeof x === 'string' && x; }) : [];
    } catch (x) { return []; }
  }
  function remember(v) {
    v = (v || '').trim();
    if (v.length < 2) return;
    if (!kb && /magnet:|toloka\.to|\.torrent\b|^https?:\/\//i.test(v)) return;   // сайт: посилання — не назва, в історію не йде
    try {
      var lv = v.toLowerCase();
      var l = recent().filter(function (x) { return kb ? x !== v : String(x).toLowerCase() !== lv; });
      l.unshift(v);
      localStorage.setItem('knrecent', JSON.stringify(l.slice(0, kb ? 4 : 8)));
    } catch (x) { /* без сховища */ }
  }
  function hintHtml() {
    if (mode === 'post') return '<p class="kn-hint">Набери свій нік у Discord і натисни «' + ea(subLabel) + '». Регістр не важливий.</p>';
    if (mode === 'submit') return '<p class="kn-hint">Набери назву й натисни «' + ea(subLabel) + '».</p>';
    var r = recent(), h = '<p class="kn-hint">Почни вводити назву — покажу, що є в нас і на TMDB.</p>';
    if (!r.length) return h;
    h = '<h3 class="kn-slbl">Нещодавні пошуки</h3>';
    for (var i = 0; i < r.length; i++) {
      h += '<a class="kn-r kn-rec" href="#" data-q="' + ea(r[i]) + '"><span class="kn-rt"><b>' + ea(r[i]) + '</b></span><span class="kn-go" aria-hidden="true">↵</span></a>';
    }
    return h;
  }

  function openSearch(text, opts) {
    if (!sov) return false;
    opts = opts || {};
    window.knOpener = document.activeElement;
    sov.hidden = false;
    if (kb) {
      mode = opts.mode || 'search';
      subAction = opts.action || '';
      subLabel = opts.label || 'Шукати';
      postField = opts.field || '';
      postCsrf = opts.csrf || '';
      sov.setAttribute('data-mode', mode);
      var v = text;
      if (v === undefined || v === null || v === '') { try { v = mode === 'search' ? sessionStorage.getItem('knsq') || '' : ''; } catch (x) { v = ''; } }
      q.value = v;
      build(opts.lang || 'uk');
      last = '\u0000';
      if (mode === 'search') { if (q.value.trim().length >= 2) run(); else res.innerHTML = hintHtml(); }
      else res.innerHTML = hintHtml();
      setTimeout(function () { if (window.knFocusEl) window.knFocusEl(kb.querySelector('[data-first]')); }, 0);
      return true;
    }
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
    if (v.length < 2) { res.innerHTML = kb ? hintHtml() : '<p class="kn-hint">Введи хоча б дві літери.</p>'; return; }
    var my = ++seq;
    res.setAttribute('aria-busy', 'true');
    fetch('/kino/api/find?q=' + encodeURIComponent(v), { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) { if (my === seq) { res.innerHTML = j.html || ''; res.scrollTop = 0; res.removeAttribute('aria-busy'); } })
      .catch(function () { if (my === seq) res.innerHTML = '<p class="kn-hint">Пошук не відповідає — спробуй ще раз.</p>'; });
  }
  window.knOpenKbd = openSearch;
  if (sov) {
    if (kb) {
      kb.addEventListener('click', function (e) {
        var b = e.target.closest ? e.target.closest('button[data-k]') : null;
        if (!b) return;
        var k = b.getAttribute('data-k');
        if (k.indexOf('lang:') === 0) {
          var from = lang;
          build(k.slice(5));
          var back = keyEl('lang:' + from) || kb.querySelector('[data-first]');
          if (window.knFocusEl) window.knFocusEl(back);
          return;
        }
        if (k === 'go') {
          var t = q.value.trim();
          if (t && mode === 'post') {                         // вхід за ніком: POST із CSRF (не в адресі)
            var f = document.createElement('form'), i1 = document.createElement('input'), i2 = document.createElement('input');
            f.method = 'post'; f.action = subAction;
            i1.type = 'hidden'; i1.name = 'csrf'; i1.value = postCsrf;
            i2.type = 'hidden'; i2.name = postField || 'q'; i2.value = t;
            f.appendChild(i1); f.appendChild(i2); document.body.appendChild(f);
            HTMLFormElement.prototype.submit.call(f);
            return;
          }
          if (t) location.href = subAction + (subAction.indexOf('?') < 0 ? '?' : '&') + 'q=' + encodeURIComponent(t);
          return;
        }
        if (k === 'del') q.value = q.value.slice(0, -1);
        else if (k === 'space') { if (q.value && q.value.slice(-1) !== ' ') q.value += ' '; }
        else if (q.value.length < 100) q.value += k;
        try { sessionStorage.setItem('knsq', mode === 'search' ? q.value : ''); } catch (x) { /* без сховища */ }
        clearTimeout(timer);
        if (mode === 'search') timer = setTimeout(run, 250);
      });
      res.addEventListener('click', function (e) {
        var r = e.target.closest ? e.target.closest('.kn-rec') : null;
        if (r) {                                              // «Нещодавні пошуки»: підставити
          e.preventDefault();
          q.value = r.getAttribute('data-q');
          try { sessionStorage.setItem('knsq', q.value); } catch (x) { /* без сховища */ }
          run();
          return;
        }
        if (e.target.closest && e.target.closest('a.kn-r')) remember(q.value);
      });
    } else {
      q.addEventListener('input', function () { clearTimeout(timer); timer = setTimeout(run, 280); });
      res.addEventListener('click', function (e) { if (e.target.closest && e.target.closest('a.kn-r')) remember(q.value); });   // сайт: та сама історія, що й на «Пошуку»
    }
    sov.addEventListener('click', function (e) { if (e.target.closest('[data-close]')) closeSearch(); });
    sov.querySelector('form').addEventListener('submit', function (e) {
      var first = res.querySelector('a.kn-r:not(.kn-rec)');
      if (!kb) remember(q.value);
      e.preventDefault();
      if (first && !kb) location.href = first.href;
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !sov.hidden) closeSearch();
      if (e.key === '/' && sov.hidden && !kb && !/INPUT|TEXTAREA/.test(document.activeElement.tagName)) { e.preventDefault(); openSearch(); }
    });
    document.querySelectorAll('[data-kn=search]').forEach(function (el) {
      if (el.tagName === 'INPUT') {
        el.addEventListener('focus', function () { var t = el.value; el.blur(); openSearch(t); });
      } else {
        el.addEventListener('click', function (e) { if (openSearch()) e.preventDefault(); });
      }
    });
    // поле-кнопка на сторінках (Пошук, Додати фільм): відкриває ту саму клавіатуру
    document.querySelectorAll('[data-kbd]').forEach(function (el) {
      el.addEventListener('click', function (e) {
        e.preventDefault();
        var m = el.getAttribute('data-kbd');
        openSearch(el.getAttribute('data-q') || '', m === 'search' ? {} : { mode: m === 'post' ? 'post' : 'submit', action: el.getAttribute('data-action'),
          label: el.getAttribute('data-label') || 'Шукати', lang: el.getAttribute('data-lang') || 'uk',
          field: el.getAttribute('data-field') || '', csrf: el.getAttribute('data-csrf') || '' });
      });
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

  // ── рядки, що гортаються (добірки, актори, «Схоже»): згасання справа, поки є що гортати ──
  var rowsX = document.querySelectorAll('.kn-rowx, .kn-fadex');   // .kn-fadex — лише згасання (без «прилипання» карток)
  if (rowsX.length) {
    var fadeRow = function (el) {
      el.classList.toggle('kn-more-r', el.scrollWidth - el.clientWidth - el.scrollLeft > 1);
    };
    rowsX.forEach(function (el) {
      el.addEventListener('scroll', function () { fadeRow(el); }, { passive: true });
      fadeRow(el);
    });
    var fadeAll = function () { rowsX.forEach(fadeRow); };
    window.knFadeRows = fadeAll;                       // вкладки (інший блок) перераховують згасання після показу
    window.addEventListener('resize', fadeAll);
    window.addEventListener('load', fadeAll);          // шрифти й картинки довантажились — ширини змінились
  }

  // ── оцінка 1–10: після перемальовування блоку (kino.js) фокус повертається на ту саму цифру ──
  var rateBox = document.getElementById('krate');
  if (rateBox && window.MutationObserver) {
    var rateWant = null, rateAt = 0;
    rateBox.addEventListener('click', function (e) {
      var b = e.target.closest ? e.target.closest('button[data-s]') : null;
      if (b) { rateWant = b.getAttribute('data-s'); rateAt = Date.now(); }
    }, true);
    new MutationObserver(function () {
      if (rateWant === null) return;
      var want = rateWant; rateWant = null;
      if (Date.now() - rateAt > 8000) return;
      var nb = rateBox.querySelector('button[data-s="' + want + '"]');
      if (nb) nb.focus();
    }).observe(rateBox, { childList: true });
  }

  // ── варіанти з Толоки на сторінці з TMDB ──
  var rels = document.getElementById('knrels');
  if (rels) {
    var u = '/kino/api/trels?q=' + encodeURIComponent(rels.dataset.q) + (rels.dataset.y ? '&y=' + rels.dataset.y : '') + '&s=1'
      + (document.querySelector('form[data-knlist="add"]') ? '&l=1' : '');
    fetch(u, { credentials: 'same-origin' })
      .then(function (r) { return r.json(); })
      .then(function (j) { rels.innerHTML = j.html || ''; if (typeof j.ua === 'boolean') listButton(j.ua); })
      .catch(function () { rels.innerHTML = '<p class="kn-hint">Толока не відповідає — спробуй оновити сторінку.</p>'; });
  }
  // фільму ще нема в списку: коли на Толоці нічого з українською — кнопка банера стає «Повідомити, коли зʼявиться»
  function listButton(ua) {
    var f = document.querySelector('form[data-knlist="add"]');
    if (!f) return;
    var add = f.querySelector('.kn-face-add'), wait = f.querySelector('.kn-face-wait');
    add.hidden = !ua;
    wait.hidden = ua;
    f.querySelector('input[name="wait"]').value = ua ? '0' : '1';
    f.querySelector('button').setAttribute('aria-label', (ua ? add : wait).querySelector('.kn-lt-long').textContent);
  }
})();

/* «Пошук» (лише сайт, не ТВ): підказки під час набору, історія запитів (localStorage 'knrecent' — та сама, що в спливаючому пошуку),
   вставлене посилання на роздачу одразу дає рядок «Качати». Повна сторінка результатів (Enter / «Шукати») працює як і раніше. */
(function () {
  'use strict';
  var root = document.getElementById('knfind');
  if (!root) return;                                      // розмітка є лише в сайті; ТВ її не отримує
  var inp = root.querySelector('input[name=q]'), form = inp && inp.form;
  var wrap = document.getElementById('knsgw'), sg = document.getElementById('knsg'), ext = document.getElementById('knsgx');
  var live = document.getElementById('knfl'), pg = document.getElementById('knpg'), st = document.getElementById('knst');
  var hist = document.getElementById('knhist');
  if (!inp || !form || !wrap || !sg || !ext || !live || !pg) return;
  var KEY = 'knrecent', MAX = 8, onResults = root.getAttribute('data-empty') !== '1';
  var BAD = root.getAttribute('data-bad') || '';           // текст повідомлення — з сервера, в одному місці
  var timer = 0, seq = 0, ctl = null, idx = -1;
  var RX_LINKISH = /magnet:|toloka\.to|\.torrent\b|^https?:\/\//i;
  var RX_LINKS = [/magnet:\?[^\s<>"'`]+/i, /https?:\/\/(?:www\.)?toloka\.to\/(?:t\d+|viewtopic\.php\?(?:\S*?&)?t=\d+)/i,
    /https?:\/\/[^\s<>"'`]+\.torrent(?:\?[^\s<>"'`]*)?/i];

  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }
  function norm(v) { v = v.trim(); return /^(?:www\.)?toloka\.to\//i.test(v) ? 'https://' + v : v; }
  function linkOf(v) { for (var i = 0; i < RX_LINKS.length; i++) { var m = RX_LINKS[i].exec(v); if (m) return m[0]; } return ''; }
  function isLinkish(v) { return RX_LINKISH.test(v); }
  function url(v) { return '/kino/find?q=' + encodeURIComponent(v); }
  function say(t) { if (st) st.textContent = t; }          // прихований статус для скрінрідера

  // ── історія ──
  function load() {
    try { var l = JSON.parse(localStorage.getItem(KEY) || '[]'); return Array.isArray(l) ? l.filter(function (x) { return typeof x === 'string' && x; }) : []; }
    catch (x) { return []; }
  }
  function save(l) { try { localStorage.setItem(KEY, JSON.stringify(l.slice(0, MAX))); } catch (x) { /* без сховища — працюємо без історії */ } }
  function remember(v) {
    v = (v || '').trim();
    if (v.length < 2 || isLinkish(v)) return;
    var lv = v.toLowerCase();
    var l = load().filter(function (x) { return x.toLowerCase() !== lv; });
    l.unshift(v);
    save(l);
  }
  function forget(v) { save(load().filter(function (x) { return x !== v; })); }

  function opts() { return [].slice.call(sg.querySelectorAll('a.kn-r')); }
  function closeSg() {
    wrap.hidden = true; sg.textContent = ''; ext.textContent = ''; idx = -1;
    inp.setAttribute('aria-expanded', 'false'); inp.removeAttribute('aria-activedescendant');
  }
  function openSg() { wrap.hidden = false; inp.setAttribute('aria-expanded', 'true'); }
  function decorate() {                                   // ролі для скрінрідера; індекс підсвіченого скидаємо
    var o = opts();
    for (var i = 0; i < o.length; i++) { o[i].id = 'knsg-o' + i; o[i].setAttribute('role', 'option'); o[i].tabIndex = -1; o[i].setAttribute('aria-selected', 'false'); }
    [].forEach.call(sg.querySelectorAll('.kn-rg'), function (g) {
      var h = g.querySelector('h3'); g.setAttribute('role', 'group');
      if (h) { g.setAttribute('aria-label', h.textContent); h.setAttribute('aria-hidden', 'true'); }
    });
    idx = -1; inp.removeAttribute('aria-activedescendant');
  }
  function pick(i) {
    var o = opts();
    if (!o.length) return;
    if (idx >= 0 && o[idx]) { o[idx].classList.remove('sel'); o[idx].setAttribute('aria-selected', 'false'); }
    idx = i < 0 ? o.length - 1 : i >= o.length ? 0 : i;
    o[idx].classList.add('sel'); o[idx].setAttribute('aria-selected', 'true');
    inp.setAttribute('aria-activedescendant', o[idx].id);
    if (o[idx].scrollIntoView) o[idx].scrollIntoView({ block: 'nearest' });
  }

  function clearBtn() {
    var b = el('button', 'kn-fclr', 'Очистити історію');
    b.type = 'button'; b.setAttribute('aria-label', 'Очистити історію пошуку');
    b.addEventListener('click', function (e) { e.preventDefault(); save([]); renderHist(); inp.focus(); });
    return b;
  }
  function chipRow(v) {                                    // порожній стан: чіп + окрема кнопка ✕ (поза listbox)
    var li = el('div', 'kn-fhr'), a = el('a', 'kn-chip', v), x = el('button', 'kn-chx', '✕');
    a.href = url(v);
    x.type = 'button'; x.title = 'Прибрати з історії'; x.setAttribute('aria-label', 'Прибрати «' + v + '» з історії');
    x.addEventListener('click', function (e) { e.preventDefault(); forget(v); renderInline(); inp.focus(); });
    li.appendChild(a); li.appendChild(x);
    return li;
  }
  function renderInline() {
    var l = load();
    hist.textContent = ''; hist.hidden = true;
    if (!l.length) return;
    var head = el('div', 'kn-fhh'); head.appendChild(el('h3', '', 'Нещодавні пошуки')); head.appendChild(clearBtn());
    var ul = el('div', 'kn-fhl'); l.forEach(function (v) { ul.appendChild(chipRow(v)); });
    hist.appendChild(head); hist.appendChild(ul); hist.hidden = false;
  }
  function renderDrop() {                                  // не залежить від activeElement: його викликає і ✕
    var l = load();
    sg.textContent = ''; ext.textContent = '';
    if (!l.length) { closeSg(); return; }
    var g = el('div', 'kn-rg');
    g.appendChild(el('h3', '', 'Нещодавні пошуки'));
    l.forEach(function (v) {
      var a = el('a', 'kn-r kn-rec'), t = el('span', 'kn-rt'), x = el('span', 'kn-chx', '✕');
      a.href = url(v); a.setAttribute('data-q', v);
      t.appendChild(el('b', '', v)); a.appendChild(t);
      x.title = 'Прибрати з історії'; x.setAttribute('aria-hidden', 'true'); x.setAttribute('data-x', v);
      a.appendChild(x);
      g.appendChild(a);
    });
    sg.appendChild(g); ext.appendChild(clearBtn());
    decorate(); openSg();
    say('Нещодавні пошуки: ' + l.length + '. Delete прибирає підсвічений запис.');
  }
  function renderHist() {
    if (!onResults) renderInline();                        // порожній стан: чіпи під полем
    else if (!inp.value.trim() && document.activeElement === inp) renderDrop();   // сторінка з результатами: список при фокусі на порожньому полі
  }

  // ── підказки ──
  function showLive(node) { live.textContent = ''; live.appendChild(node); pg.hidden = true; }
  function hideLive() { live.textContent = ''; pg.hidden = false; }   // aria-live-регіон лишається в дереві, міняється лише вміст
  function suggest(v) {
    var my = ++seq;
    if (ctl) { try { ctl.abort(); } catch (x) { /* ok */ } }
    ctl = window.AbortController ? new AbortController() : null;
    var o = { credentials: 'same-origin' };
    if (ctl) o.signal = ctl.signal;
    fetch('/kino/api/find?q=' + encodeURIComponent(v), o)
      .then(function (r) { if (!r.ok) throw new Error('http'); return r.json(); })
      .then(function (j) {
        if (my !== seq || inp.value.trim() !== v) return;
        sg.textContent = ''; ext.textContent = '';
        var box = el('div'); box.innerHTML = j.html || '';   // розмітку екранує сервер (esc); запит сюди не підставляється
        while (box.firstChild) sg.appendChild(box.firstChild);
        var n = sg.querySelectorAll('a.kn-r').length;
        var all = el('a', 'kn-r kn-rall'), t = el('span', 'kn-rt'), go = el('span', 'kn-go', '↵');
        all.href = url(v); t.appendChild(el('b', '', 'Усі результати для «' + v + '»')); t.appendChild(el('small', '', 'разом із роздачами на Толоці'));
        go.setAttribute('aria-hidden', 'true');
        all.appendChild(t); all.appendChild(go);
        sg.appendChild(all);
        decorate(); openSg();
        say(n ? 'Знайдено підказок: ' + n : 'Підказок немає');
      })
      .catch(function () { if (my === seq) closeSg(); });   // мережа/сервер — тихо ховаємо
  }
  function trels(v, link) {
    var my = ++seq;
    if (ctl) { try { ctl.abort(); } catch (x) { /* ok */ } }
    ctl = window.AbortController ? new AbortController() : null;
    var o = { credentials: 'same-origin' };
    if (ctl) o.signal = ctl.signal;
    var g = el('div', 'kn-rg kn-tol'), box = el('div', 'kn-rels');
    g.appendChild(el('h3', '', 'Роздачі на Толоці'));
    box.appendChild(el('p', 'kn-hint', 'Перевіряю посилання…'));
    g.appendChild(box); showLive(g);
    fetch('/kino/api/trels?q=' + encodeURIComponent(link), o)
      .then(function (r) { if (!r.ok) throw new Error('http'); return r.json(); })
      .then(function (j) { if (my === seq) box.innerHTML = j.html || ''; })
      .catch(function () { if (my === seq) { box.textContent = ''; box.appendChild(el('p', 'kn-hint', 'Не вдалося перевірити посилання. Спробуй ще раз за хвилину.')); } });
  }
  function onInput() {
    clearTimeout(timer);
    var v = norm(inp.value);
    if (!v) { seq++; closeSg(); hideLive(); renderHist(); return; }
    if (isLinkish(v)) {
      closeSg();
      timer = setTimeout(function () {
        var l = linkOf(v);
        if (!l) { seq++; showLive(el('p', 'kn-hint', BAD)); return; }
        trels(v, l);
      }, 250);
      return;
    }
    if (live.firstChild) hideLive();
    if (v.length < 2) { seq++; closeSg(); return; }
    timer = setTimeout(function () { suggest(v); }, 250);
  }

  inp.addEventListener('input', onInput);
  inp.addEventListener('focus', function () {
    var v = inp.value.trim();
    if (!v) renderHist();
    else if (!isLinkish(v) && v.length >= 2 && wrap.hidden && sg.firstChild) openSg();
  });
  inp.addEventListener('keydown', function (e) {
    var k = e.key, o = opts();
    if (k === 'ArrowDown' || k === 'ArrowUp') {
      if (wrap.hidden) { if (!inp.value.trim()) renderHist(); if (wrap.hidden) return; }
      e.preventDefault(); pick(k === 'ArrowDown' ? idx + 1 : idx - 1);
    } else if (k === 'Enter') {
      if (!wrap.hidden && idx >= 0 && o[idx]) {
        e.preventDefault();
        var a = o[idx];
        remember(a.classList.contains('kn-rec') ? a.getAttribute('data-q') : inp.value);
        location.href = a.getAttribute('href');
      }
    } else if (k === 'Delete' && !wrap.hidden && idx >= 0 && o[idx] && o[idx].classList.contains('kn-rec')) {
      e.preventDefault();
      forget(o[idx].getAttribute('data-q')); renderDrop();
    } else if ((k === 'Escape' || k === 'Esc') && !wrap.hidden) {
      e.preventDefault(); closeSg();
    }
  });
  form.addEventListener('submit', function () { remember(inp.value); });
  sg.addEventListener('click', function (e) {
    var a = e.target.closest ? e.target.closest('a.kn-r') : null;
    if (!a) return;
    if (a.classList.contains('kn-rec')) {
      if (e.target.closest('.kn-chx')) { e.preventDefault(); e.stopPropagation(); forget(a.getAttribute('data-q')); renderDrop(); inp.focus(); return; }   // ✕ в списку: прибрати й перемалювати
      remember(a.getAttribute('data-q'));
    } else remember(inp.value);
  });
  pg.addEventListener('click', function (e) { if (e.target.closest && e.target.closest('a.kn-r')) remember(inp.value); });
  document.addEventListener('click', function (e) { if (!wrap.hidden && !root.querySelector('.kn-fw').contains(e.target)) closeSg(); });
  live.addEventListener('submit', function (e) {          // не двічі «Качати»
    var f = e.target;
    setTimeout(function () { [].forEach.call(f.querySelectorAll('button'), function (b) { b.disabled = true; }); }, 0);
  });
  window.addEventListener('pageshow', function (e) {      // Назад із bfcache: кнопки «Качати» знову активні
    if (e.persisted) [].forEach.call(root.querySelectorAll('form button:disabled'), function (b) { b.disabled = false; });
  });
  if (!onResults) renderInline();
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
      // «Разом» прямо з опису: якщо в кімнаті вже грає, відео піде в ще схованому плеєрі — тоді показуємо його
      var tog = stage.querySelector('.kn-htx button[data-room="1"]'), vid = document.getElementById('kv');
      if (tog && vid) tog.addEventListener('click', function () {
        var once = function () { vid.removeEventListener('play', once); if (!stage.classList.contains('playing')) show(false); };
        vid.addEventListener('play', once);
      });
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
      if (window.knFadeRows) window.knFadeRows();         // ряд у щойно показаній вкладці: раніше мав scrollWidth 0
      if (window.knScrlRefresh) window.knScrlRefresh();      // блок прокрутки ловить фокус, лише коли є що гортати
    };
    tabs.forEach(function (t, i) {
      t.addEventListener('click', function () { pick(t.dataset.tab); });
      t.addEventListener('keydown', function (e) {
        var d = e.key === 'ArrowRight' ? 1 : e.key === 'ArrowLeft' ? -1 : 0;
        if (!d) return;
        e.preventDefault();
        var j = i + d;
        if (document.documentElement.classList.contains('tv')) { if (j < 0 || j >= tabs.length) return; }   // ТВ: на краю стоїмо
        else j = (j + tabs.length) % tabs.length;
        pick(tabs[j].dataset.tab, true);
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
  // сайт (не ТВ): Esc закриває відкрите меню «⋯» / «Ще» і повертає фокус на кнопку (на ТВ це робить knBack)
  document.addEventListener('keydown', function (e) {
    if ((e.key !== 'Escape' && e.key !== 'Esc') || document.documentElement.classList.contains('tv')) return;
    var d = document.querySelector('details.kn-more[open], details.kn-dots[open]');
    if (d) { d.open = false; var s = d.querySelector('summary'); if (s) s.focus(); }
  });
})();

/* Сторінка фільму (не ТВ): опис у «Про фільм» ховаємо, лише коли банер показує його повністю — не обрізаний і не
   схований під плеєром. Коли двох описів нема, «Наша оцінка» й факти стають поруч (kino2.css, від 1100 px). */
(function () {
  'use strict';
  var pane = document.querySelector('.kn-film #knpane-about');
  var about = pane && pane.querySelector('.kn-about');
  if (!about) return;
  var ov = document.querySelector('#knstage .kn-ov'), lead = about.querySelector('.kn-lead');
  var rate = document.getElementById('krate');
  var box = lead && lead.parentNode.children.length === 1 ? lead.parentNode : lead;   // без гасла ховаємо всю колонку
  var sync = function () {
    var full = !!ov && ov.clientHeight > 0 && ov.scrollHeight <= ov.clientHeight + 1;
    if (box) box.classList.toggle('kn-dup', full);
    var alone = !lead || full;
    about.classList.toggle('kn-solo', alone);
    pane.classList.toggle('kn-two', alone && !!rate);
  };
  sync();
  if (ov && window.ResizeObserver) new ResizeObserver(sync).observe(ov);   // ширина, ▶ (банер зник), «‹ До опису»
  window.addEventListener('resize', sync);
  window.addEventListener('load', sync);
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(sync);   // інший шрифт — інша кількість рядків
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

/* ТВ у програмі (html.tv, новий вигляд): власний рух фокусу пультом замість вбудованої просторової навігації WebView.
   Правила (макети tv/README.md, розділ 2): цілі фокуса — лише те, що має дію; ←/→ у межах рядка, на краю стоїмо;
   ↑/↓ — найближчий рядок з «пам'яттю стовпця»; ↑ з верхнього рядка — у смугу меню (на пункт поточного розділу),
   ↓ зі смуги — туди, звідки пішли; прокрутка тримає фокус ≥ 96 px від верху й ≥ 48 px від низу, перший екран — з верху;
   довгий текст у блоці .kn-scrl гортається всередині; шари (меню, пошук, діалог) замикають фокус.
   «Назад» пульта програма питає через window.knBack(): шар → закрити; прокручено → нагору на початковий елемент;
   Афіша → «ще раз, щоб вийти»; інакше false (програма йде на попередню сторінку).
   ES5: без стрілок, let/const, NodeList.forEach, scrollTo({behavior}) без перевірки. */
(function () {
  'use strict';
  var root = document.documentElement, body = document.body;
  var tv = root.classList.contains('tv') || !!(window.KinoTV && window.KinoTV.isTv && window.KinoTV.isTv());
  if (!tv || !body || !body.classList.contains('kn-body')) return;
  root.classList.add('tv');

  var FOC = 'a[href], button:not([disabled]), summary, input:not([type=hidden]):not([disabled]), select, textarea, [tabindex]';
  var TOP = 96, BOTTOM = 48;          // поля при прокручуванні до фокуса (px)
  var colX = null;                    // «пам'ять стовпця» для ↑/↓
  var lastMain = null;                // куди повертатись із смуги меню
  var exitAt = 0;                     // Афіша: час першого «Назад» (друге за 2 с — вихід)
  var reduce = !!(window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches);
  var smooth = !reduce && 'scrollBehavior' in root.style;
  var main = document.querySelector('.kn-main');
  if (!main) return;

  function each(list, fn) { for (var i = 0; i < list.length; i++) fn(list[i], i); }
  function shown(el) {
    if (!el || !el.getBoundingClientRect || el.closest('[hidden]')) return false;
    var d = el.closest('details:not([open])');
    if (d && el.parentNode !== d) return false;           // вміст закритого details (але не його summary)
    var r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
  }
  function layer() {                                      // відкритий «шар» поверх сторінки — фокус лише в ньому
    return document.querySelector('.k-oldapp .k-oldapp-box') ||     // банер «стара програма» — фокус лише в ньому
      document.querySelector('dialog[open]') ||
      document.querySelector('.kn-sov:not([hidden]) .kn-sbox') ||
      document.querySelector('details.kn-more[open] .kn-box') ||
      document.querySelector('details.kn-dots[open] .kn-menu');
  }
  function zoneOf(el) {
    return layer() || (el && el.closest('.kn-rail')) || main;
  }
  function items(zone) {
    var out = [];
    if (zone) each(zone.querySelectorAll(FOC), function (el) {
      if (el.getAttribute('tabindex') !== '-1' && shown(el)) out.push(el);
    });
    return out;
  }
  function mid(r) { return { x: r.left + r.width / 2, y: r.top + r.height / 2 }; }
  function focusEl(el) { try { el.focus({ preventScroll: true }); } catch (x) { el.focus(); } }
  function maxY() { return Math.max(0, root.scrollHeight - window.innerHeight); }
  var aimY = 0;                       // куди веде останнє прокручування: поки плавне не доїхало, pageYOffset показує старе
  function scrollToY(y) {
    y = Math.max(0, Math.min(maxY(), y));
    aimY = y;
    if (smooth) window.scrollTo({ top: y, behavior: 'smooth' }); else window.scrollTo(0, y);
  }
  function canDown() { return window.pageYOffset + window.innerHeight < root.scrollHeight - 2; }

  // Те, що лише пояснює (не дія), не є ціллю фокуса: «?» біля заголовка тощо
  each(document.querySelectorAll('.kn-q'), function (el) { el.setAttribute('tabindex', '-1'); });

  function pick(cur, dir, list) {
    var c = cur.getBoundingClientRect(), cm = mid(c), best = null, bd = 1e9;
    if (dir === 'L' || dir === 'R') {
      each(list, function (el) {
        if (el === cur || el.contains(cur) || cur.contains(el)) return;
        var r = el.getBoundingClientRect();
        var ov = Math.min(r.bottom, c.bottom) - Math.max(r.top, c.top);
        if (ov < Math.min(r.height, c.height) * 0.5) return;          // лише той самий рядок
        var d = dir === 'R' ? r.left - c.right : c.left - r.right;
        if (d < -4) return;
        if (d < bd) { bd = d; best = el; }
      });
      if (!best && layer()) {                                   // шар із двома колонками різної висоти (клавіатура → результати)
        var by = 1e9;
        each(list, function (el) {
          if (el === cur || el.contains(cur) || cur.contains(el)) return;
          var r2 = el.getBoundingClientRect();
          if ((dir === 'R' ? r2.left - c.right : c.left - r2.right) < -4) return;
          var dy = Math.abs(mid(r2).y - cm.y);
          if (dy < by) { by = dy; best = el; }
        });
      }
      return best;
    }
    var down = dir === 'D', near = null, gap = 1e9;
    each(list, function (el) {                                         // найближчий рядок у напрямку
      if (el === cur || el.contains(cur) || cur.contains(el)) return;
      var r = el.getBoundingClientRect();
      var g = down ? r.top - c.bottom : c.top - r.bottom;
      if (g < -4) return;
      if (g < gap) { gap = g; near = r; }
    });
    if (!near) return null;
    var x = colX === null ? cm.x : colX;
    each(list, function (el) {                                         // у ньому — найближчий до «стовпця»
      if (el === cur || el.contains(cur) || cur.contains(el)) return;
      var r = el.getBoundingClientRect();
      // Картки різної висоти можуть перекривати наступний рядок: не повертайся
      // до такої картки, коли вже рухаємося вниз (і навпаки для руху вгору).
      var directionalGap = down ? r.top - c.bottom : c.top - r.bottom;
      if (directionalGap < -4) return;
      if (Math.min(r.bottom, near.bottom) - Math.max(r.top, near.top) <= 0) return;
      var d = Math.abs(mid(r).x - x);
      if (d < bd) { bd = d; best = el; }
    });
    if (best) best.knGap = gap;
    return best;
  }

  // Пілюлі сезонів («Серії»): перемикаються на фокус — список серій під ними змінюється
  each(document.querySelectorAll('.kn-spill'), function (p) {
    function sel() {
      var s = p.getAttribute('data-sea');
      each(document.querySelectorAll('.kn-spill'), function (o) { o.classList.toggle('on', o === p); });
      each(document.querySelectorAll('.kn-sealist'), function (l) { l.hidden = l.getAttribute('data-sea') !== s; });
    }
    p.addEventListener('focus', sel);
    p.addEventListener('click', sel);
  });
  // Рядок із позначкою data-toast (напр. прибрана роздача в рейтингу) — не веде нікуди, лише пояснює
  main.addEventListener('click', function (e) {
    var t = e.target.closest ? e.target.closest('[data-toast]') : null;
    if (t) { e.preventDefault(); toast(t.getAttribute('data-toast')); }
  });
  // Власний діалог підтвердження замість confirm(): незворотне (видалити) — фокус на «Скасувати», зворотне — на головній (правило 13)
  function confirmDlg(f) {
    var opener = document.activeElement;
    var rev = f.hasAttribute('data-tvconfirm');
    var d = document.createElement('dialog');
    d.className = 'kn-dlg kn-cdlg';
    d.setAttribute('aria-labelledby', 'kncd-h');
    d.innerHTML = '<h2 id="kncd-h"></h2><p></p><div class="kn-dlgb"><button type="button" class="kn-btn kn-ghost" data-no></button>' +
      '<button type="button" class="kn-btn kn-pri" data-yes></button></div>';
    d.querySelector('h2').textContent = rev ? (f.getAttribute('data-tvok') || 'Підтвердити') + '?' : 'Видалити?';
    d.querySelector('p').textContent = f.getAttribute('data-tvconfirm') || f.getAttribute('data-confirm') || 'Видалити з кінозалу? Файли зітруться.';
    d.querySelector('[data-no]').textContent = 'Скасувати';
    d.querySelector('[data-yes]').textContent = f.getAttribute('data-tvok') || 'Видалити';
    d.querySelector(rev ? '[data-yes]' : '[data-no]').setAttribute('data-first', '1');
    body.appendChild(d);
    function done() { if (d.parentNode) d.parentNode.removeChild(d); if (opener && shown(opener)) go(opener); }
    d.addEventListener('close', done);
    d.querySelector('[data-no]').addEventListener('click', function () { if (d.close) d.close(); else done(); });
    d.querySelector('[data-yes]').addEventListener('click', function () {
      f.knOk = true;
      if (d.close) d.close();
      HTMLFormElement.prototype.submit.call(f);
    });
    if (d.showModal) d.showModal(); else d.setAttribute('open', '');
    go(d.querySelector('[data-first]'));
  }
  document.addEventListener('submit', function (e) {
    var f = e.target;
    if (!f || !f.getAttribute || f.knOk) return;
    if (!(f.hasAttribute('data-tvconfirm') || f.hasAttribute('data-confirm') || (f.classList && f.classList.contains('k-del')))) return;
    e.preventDefault();
    e.stopImmediatePropagation();                         // kino.js не покаже системний confirm()
    confirmDlg(f);
  }, true);

  // ── блок довгого тексту (.kn-scrl, tabindex=0, фіксована висота): ↓/↑ спершу гортають усередині ──
  function scrlMark(el) {                                  // підказка «є ще вниз / вгору» (тінь у css)
    var max = el.scrollHeight - el.clientHeight;
    if (el.clientHeight > 0) {                             // видимий блок: фокус лише там, де є що гортати
      if (max > 2) el.setAttribute('tabindex', '0');
      else if (document.activeElement !== el) el.removeAttribute('tabindex');
    }
    el.classList.toggle('kn-sd', el.scrollTop < max - 2);
    el.classList.toggle('kn-su', el.scrollTop > 2);
  }
  function scrlStep(el, dir) {
    var max = el.scrollHeight - el.clientHeight, st = Math.max(48, Math.round(el.clientHeight * 0.75));
    if (dir === 'D' && el.scrollTop < max - 2) { el.scrollTop = Math.min(max, el.scrollTop + st); scrlMark(el); return true; }
    if (dir === 'U' && el.scrollTop > 2) { el.scrollTop = Math.max(0, el.scrollTop - st); scrlMark(el); return true; }
    return false;
  }
  function scrlMarkAll() { each(document.querySelectorAll('.kn-scrl'), scrlMark); }
  window.knScrlRefresh = scrlMarkAll;
  scrlMarkAll();

  function lastTarget() { var l = items(main); return l.length ? l[l.length - 1] : null; }
  function reveal(el) {
    aimY = window.pageYOffset;
    if (el.closest('.kn-rail') && !layer()) { scrollToY(0); return; }
    var L = layer();
    if (L) {                                              // вікно/меню поверх — сторінку не крутимо, лише сам шар
      if (L.scrollHeight > L.clientHeight + 2) {
        var lr = L.getBoundingClientRect(), er0 = el.getBoundingClientRect();
        if (er0.top < lr.top + 8) L.scrollTop -= lr.top + 8 - er0.top;
        else if (er0.bottom > lr.bottom - 8) L.scrollTop += er0.bottom - lr.bottom + 8;
      }
      var res = el.closest('.kn-res');                    // колонка результатів пошуку: гортається за фокусом
      if (res && res.scrollHeight > res.clientHeight + 2) {
        var sr = res.getBoundingClientRect(), es = el.getBoundingClientRect();
        if (el === items(res)[0]) res.scrollTop = 0;      // перший — разом із заголовком групи
        else if (es.top < sr.top + 8) res.scrollTop -= sr.top + 8 - es.top;
        else if (es.bottom > sr.bottom - 8) res.scrollTop += es.bottom - sr.bottom + 8;
      }
      return;
    }
    var row = el.closest('.kn-row, .kn-tabs, .kn-lrow');    // полиця, що гортається вбік: фокус ≥ 48 px від країв
    if (row) {
      var rr = row.getBoundingClientRect(), er = el.getBoundingClientRect();
      if (er.left < rr.left + 48) row.scrollLeft -= rr.left + 48 - er.left;
      else if (er.right > rr.right - 48) row.scrollLeft += er.right - rr.right + 48;
    }
    var r = el.getBoundingClientRect(), abs = r.top + window.pageYOffset, H = window.innerHeight;
    if (window.pageYOffset > 0 && !row) {                                           // уже внизу й крок ←/→ у останньому рядку — лишаємось внизу
      var lt = lastTarget();
      if (lt && abs - maxY() >= TOP && Math.abs(lt.getBoundingClientRect().top + window.pageYOffset - abs) < 8) { scrollToY(maxY()); return; }
    }
    if (abs < H * 0.5 || abs + r.height < H * 0.62 || abs + r.height <= H - 8) { scrollToY(0); return; }       // перший екран — завжди з верху (видно меню)
    if (el === lastTarget() && abs - maxY() >= TOP) { scrollToY(maxY()); return; }   // найнижчий: щоб було видно «Це все»; під вкладками довгий текст — тоді ні, бо вкладка поїхала б за екран
    if (r.top < TOP) scrollToY(abs - TOP);
    else if (r.bottom > H - BOTTOM) scrollToY(abs + Math.min(r.height, H - TOP - BOTTOM) - H + BOTTOM);
  }
  function go(el) {
    if (!el) return;
    focusEl(el);
    reveal(el);
    if (el.classList.contains('kn-scrl')) scrlMark(el);
    if (!el.closest('.kn-rail') && !layer()) lastMain = el;
    var rows = document.querySelectorAll('.kn-row');        // ряд, з якого пішли, не лишаємо зсунутим убік
    for (var i = 0; i < rows.length; i++) { if (rows[i].scrollLeft && !rows[i].contains(el)) rows[i].scrollLeft = 0; }
  }
  window.knFocusEl = function (el) { if (el) go(el); };
  function navTarget() {                                  // поточний пункт смуги, інакше — найлівіший
    var on = document.querySelector('.kn-rail .kn-i.on');
    if (on && shown(on)) return on;
    var best = null, bx = 1e9;
    each(document.querySelectorAll('.kn-rail .kn-i'), function (el) {
      if (!shown(el) || el.getAttribute('tabindex') === '-1') return;
      var x = el.getBoundingClientRect().left;
      if (x < bx) { bx = x; best = el; }
    });
    return best;
  }
  function firstMain() {                                  // початковий фокус: [data-start] → ▶ → перший у списку
    var sel = ['.kn-main [data-start]', '#knplay', '.k-seedplay', '.kn-live', '.kn-cont', '.kn-big', '.kn-main .kn-card'];
    for (var i = 0; i < sel.length; i++) {
      var el = document.querySelector(sel[i]);
      if (el && shown(el) && main.contains(el)) return el;
    }
    return items(main)[0];
  }
  // Початковий фокус без стрибка сторінки: що вміщається на перший екран — лишаємо зверху (видно меню); далекий — не скролимо
  function goFirst(el) { go(el); }
  function firstIn(L) { return L.querySelector('[data-first]') || items(L)[0]; }   // у діалозі — безпечна кнопка (правило 13)

  // Історія (до етапу «Рейтинг»): запис без посилання й кнопки — теж зупинка фокуса, щоб дійти до низу
  each(document.querySelectorAll('.kn-main .kn-hi'), function (li) {
    if (!li.querySelector(FOC)) li.tabIndex = 0;
  });

  var KEYS = { ArrowUp: 'U', ArrowDown: 'D', ArrowLeft: 'L', ArrowRight: 'R', Up: 'U', Down: 'D', Left: 'L', Right: 'R' };
  var CODES = { 37: 'L', 38: 'U', 39: 'R', 40: 'D' };
  window.addEventListener('keydown', function (e) {
    if ((e.key === 'Escape' || e.key === 'Esc') && !e.defaultPrevented && window.knBack()) { e.preventDefault(); return; }
    if ((e.key === 'Enter' || e.keyCode === 13) && !e.defaultPrevented && document.activeElement &&
        document.activeElement.tagName === 'INPUT' && /^(radio|checkbox)$/.test(document.activeElement.type)) {
      e.preventDefault(); document.activeElement.click(); return;           // OK на радіо/прапорці (Chrome сам реагує лише на пробіл)
    }
    var dir = KEYS[e.key] || CODES[e.keyCode];
    if (!dir || e.defaultPrevented || e.altKey || e.ctrlKey || e.metaKey) return;
    var cur = document.activeElement, tag = cur && cur.tagName;
    if (tag === 'SELECT') return;
    if ((tag === 'INPUT' || tag === 'TEXTAREA') && !cur.readOnly && (dir === 'L' || dir === 'R')) return;   // курсор у полі
    e.preventDefault();                                   // вимикає вбудовану навігацію WebView і прокрутку
    var L = layer();
    if (!cur || cur === body || cur === root || !shown(cur)) {
      var fm = L ? firstIn(L) : (lastMain && shown(lastMain) ? lastMain : firstMain());
      if (!fm && !L) {
        if (dir === 'D') { if (canDown()) scrollToY(window.pageYOffset + window.innerHeight * 0.4); }
        else if (dir === 'U') { if (window.pageYOffset > 0) scrollToY(window.pageYOffset - window.innerHeight * 0.4); else go(navTarget()); }
        return;
      }   // на сторінці без дій — гортаємо/йдемо в меню, не глухий кут
      go(fm); return;
    }
    if (L && !L.contains(cur)) { go(firstIn(L)); return; }           // меню щойно відкрилось
    if (cur.classList.contains('kn-scrl') && (dir === 'U' || dir === 'D') && scrlStep(cur, dir)) return;
    var zone = zoneOf(cur), next = pick(cur, dir, items(zone));
    if (dir === 'L' || dir === 'R') {
      var chips = !next && cur.closest('.kn-version-list');     // кнопки версій не влізли в рядок — ←/→ ідуть по всіх
      if (chips) { chips = items(chips); next = chips[chips.indexOf(cur) + (dir === 'R' ? 1 : -1)] || null; }
      if (next) { colX = mid(next.getBoundingClientRect()).x; go(next); }
      return;                                             // край рядка: стоїмо, нікуди не «вистрибуємо»
    }
    if (zone === main) {
      var far = next && next.knGap > window.innerHeight * 0.8;
      if (dir === 'U') {
        // прогорнули довгий текст і фокус лишився вгорі за екраном: ↑ вертає потроху, а не стрибком
        if (window.pageYOffset > 0 && cur.getBoundingClientRect().bottom < TOP &&
            (!next || next.getBoundingClientRect().bottom < TOP)) { scrollToY(window.pageYOffset - window.innerHeight * 0.4); return; }
        if (!next) { colX = null; go(navTarget()); return; }          // з верху сторінки — у смугу меню
        if (far && next.getBoundingClientRect().bottom < TOP && window.pageYOffset > 0) {
          scrollToY(window.pageYOffset - window.innerHeight * 0.4); return;   // довгий текст між кнопками
        }
      } else if ((!next || (far && next.getBoundingClientRect().top > window.innerHeight - BOTTOM)) && canDown()) {
        scrollToY(window.pageYOffset + window.innerHeight * 0.4); return;
      }
    } else if (!L && zone.closest && zone.closest('.kn-rail') && dir === 'D') {      // зі смуги (не з відкритого меню «Ще»)
      go(lastMain && shown(lastMain) ? lastMain : firstMain()); return;
    }
    if (next) go(next);
  });

  // «⋯» і «Ще»: відкрив — фокус на перший пункт; закрив — назад на кнопку
  each(document.querySelectorAll('details.kn-more, details.kn-dots'), function (d) {
    d.addEventListener('toggle', function () {
      var a = document.activeElement;
      if (d.open) {
        var its = items(d.querySelector('.kn-box, .kn-menu')), f = its[0];
        if (d.classList.contains('kn-dots')) {            // «⋯»: початковий фокус — на безпечному пункті (посилання), а не на «Прибрати з Улюбленого»
          for (var i = 0; i < its.length; i++) {
            if (its[i].tagName === 'A' && !(its[i].classList && its[i].classList.contains('kn-danger'))) { f = its[i]; break; }
          }
        }
        if (f) focusEl(f);
      }
      else if (d.contains(a) || a === body) focusEl(d.querySelector('summary'));
    });
  });

  function toast(t) {
    var d = document.querySelector('.kn-toast');
    if (!d) { d = document.createElement('div'); d.className = 'kn-toast'; d.setAttribute('role', 'status'); body.appendChild(d); }
    d.textContent = t;
    clearTimeout(d.knT);
    d.knT = setTimeout(function () { if (d.parentNode) d.parentNode.removeChild(d); }, 2200);
  }

  // «Назад» пульта: програма спершу питає сторінку; true — сторінка впоралась сама
  window.knBack = function () {
    if (document.querySelector('.k-oldapp')) return true;         // банер «стара програма»: «Назад» його не оминає
    var dlg = document.querySelector('dialog[open]');
    if (dlg) { dlg.close(); return true; }
    var sov = document.querySelector('.kn-sov:not([hidden])');
    if (sov) {
      var x = sov.querySelector('button[data-close]');
      if (x) x.click(); else sov.hidden = true;
      go(window.knOpener && shown(window.knOpener) ? window.knOpener : document.querySelector('.kn-rail a[data-kn=search]'));
      return true;
    }
    var d = document.querySelector('details.kn-more[open], details.kn-dots[open]');
    if (d) { d.open = false; focusEl(d.querySelector('summary')); return true; }
    var gm = document.querySelector('.kn-gm.kn-open'), gb = gm && gm.querySelector('.kn-gb');   // «Жанри» на Добірках
    if (gb) { gm.classList.remove('kn-open'); gb.setAttribute('aria-expanded', 'false'); focusEl(gb); return true; }
    var tr = document.getElementById('kntrbox'), trx = document.getElementById('kntrx');
    if (tr && !tr.hidden && trx) { trx.click(); return true; }
    var a = document.activeElement, inRail = !!(a && a.closest && a.closest('.kn-rail')), st = firstMain();
    var home = location.pathname === '/kino' || location.pathname === '/kino/';
    if (!inRail && (window.pageYOffset > 0 || (home && a !== st))) {     // прокручено: нагору, на початковий елемент (не на меню)
      colX = null;
      var back = window.pageYOffset;
      if (back > 0) { window.scrollTo(0, 0); }
      go(st);
      // буває, що сторінка сама відкривається трохи прокрученою до start-елемента: тоді «Назад» нічого не змінив
      // і має спрацювати далі, інакше з такої сторінки не вийти
      if (a !== st || Math.abs(aimY - back) > 2) return true;
    }
    if (home) {                                           // Афіша: перше «Назад» — підказка, друге за 2 с — вихід
      if (Date.now() - exitAt < 2000) return false;
      exitAt = Date.now();
      toast('Натисни «Назад» ще раз, щоб вийти з програми');
      return true;
    }
    return false;
  };

  // фокус, з якого пішли зі сторінки, — повернути після «Назад»
  var KEY = 'knf:' + location.pathname + location.search;
  function store(k, v) { try { if (v === null) sessionStorage.removeItem(k); else sessionStorage.setItem(k, v); } catch (x) { /* без сховища */ } }
  function load(k) { try { return sessionStorage.getItem(k); } catch (x) { return null; } }
  function remember() {
    var a = document.activeElement;
    if (a && main.contains(a) && a.getAttribute && a.getAttribute('href')) store(KEY, rowKey(a) + '	' + Date.now());
  }
  // Ключ рядка: href + номер рядка (data-ri) — однакові href у різних днях Історії не плутаються
  function rowKey(a) { return a.getAttribute('href') + (a.getAttribute('data-ri') ? '#' + a.getAttribute('data-ri') : ''); }
  function pruneKeys() {                                    // протухлі запам'ятовані фокуси (> 1 год) прибираємо
    try {
      for (var i = sessionStorage.length - 1; i >= 0; i--) {
        var k = sessionStorage.key(i);
        if (k && k.indexOf('knf:') === 0 && Date.now() - (+(sessionStorage.getItem(k) || '').split('	')[1] || 0) > 3600000) sessionStorage.removeItem(k);
      }
    } catch (x) { /* без сховища */ }
  }
  window.addEventListener('pagehide', remember);
  // Повертаємо фокус лише коли сюди ВЕРНУЛИСЬ («Назад» програми) або сторінку перезавантажено (після рідного плеєра):
  // звичайний перехід за посиланням (меню, пілюля) не має підхоплювати давній запис.
  function navType() {
    try {
      var e = performance.getEntriesByType && performance.getEntriesByType('navigation')[0];
      if (e && e.type) return e.type === 'back_forward' ? 2 : e.type === 'reload' ? 1 : 0;
      return performance.navigation ? performance.navigation.type : 0;
    } catch (x) { return 0; }
  }
  // Пілюля-фільтр, що перезавантажує сторінку: після завантаження фокус — на ній (вона вже вибрана), правило 11
  main.addEventListener('click', function (e) {
    var p = e.target.closest ? e.target.closest('.kn-pills a[href], .kn-seg a[href]') : null;
    if (p) store('knpill', p.getAttribute('href') + '|' + Date.now());
  });

  // OK на рядку/картці з data-iid (або data-h) — одразу в рідний плеєр програми (KinoTV.play / playSeed), без проміжної сторінки;
  // без програми (немає методів) — звичайний перехід по href. Фокус запам'ятовуємо: після плеєра сторінка перезавантажується.
  main.addEventListener('click', function (e) {
    var c = e.target.closest ? e.target.closest('a[data-iid], a[data-h]') : null, K = window.KinoTV;
    if (!c || !K || c.id === 'knlive' || c.classList.contains('kn-live')) return;     // картки друзів — нижче, своєю логікою
    var iid = c.getAttribute('data-iid'), h = c.getAttribute('data-h');
    if (iid && K.play) { e.preventDefault(); remember(); lastPlay = c; lastPlayT = Date.now(); K.play(+iid, +c.getAttribute('data-n')); }
    else if (h && K.playSeed) { e.preventDefault(); remember(); lastPlay = c; lastPlayT = Date.now(); K.playSeed(h, +c.getAttribute('data-i')); }
  });
  // Повернулись із рідного плеєра (та сама сторінка, WebView міг загубити фокус) — фокус на тому, з чого входили
  var lastPlay = null, lastPlayT = 0;
  function backFromPlayer() {
    if (!lastPlay) return;
    var a = document.activeElement;
    if ((!a || a === body || a === root) && shown(lastPlay)) { go(lastPlay); lastPlay = null; }
  }
  window.addEventListener('keydown', function () { if (Date.now() - lastPlayT > 500) lastPlay = null; }, true);   // пульт знову в роботі — не відновлюємо
  document.addEventListener('visibilitychange', function () { if (document.visibilityState === 'visible') setTimeout(backFromPlayer, 60); });
  window.addEventListener('focus', function () { setTimeout(backFromPlayer, 60); });

  // Початковий фокус — ніколи не на смузі меню. Сторінка фільму/роздачі: ▶ (#knplay) — завжди він, навіть якщо
  // kino.js уже поставив фокус на .k-seedplay чи кнопку плеєра (ми ставимо після load — виграємо детерміновано).
  function start() {
    if (document.querySelector('.k-oldapp')) return;              // фокус уже в банері
    pruneKeys();
    var h = (load(KEY) || '').split('	')[0], el = null, pill = (load('knpill') || '').split('|');
    store('knpill', null);
    if (pill[0] && Date.now() - (+pill[1] || 0) < 6000) h = pill[0];          // щойно натиснута пілюля
    else if (navType() === 0) h = null;                                       // новий перехід — не відновлюємо
    if (h) {
      each(main.querySelectorAll('a[href]'), function (a) { if (!el && (rowKey(a) === h || (h.indexOf('#') < 0 && a.getAttribute('href') === h)) && shown(a)) el = a; });
      store(KEY, null);
    }
    if (el) { go(el); return; }
    var play = document.getElementById('knplay');
    if (play && shown(play)) { go(play); return; }
    var a = document.activeElement;
    if (a && a !== body && a !== root && shown(a) && main.contains(a)) { lastMain = a; return; }   // сторінка вже вибрала (оновлення програми тощо)
    goFirst(firstMain());
  }
  if (document.readyState === 'complete') setTimeout(start, 80);
  else window.addEventListener('load', function () { setTimeout(start, 80); });
  window.addEventListener('pageshow', function (e) { if (e.persisted) setTimeout(start, 80); });

  // ── Вхід: початково — аватарка того, хто входив на цьому ТВ останнім; очікування — зворотні відліки ──
  each(main.querySelectorAll('.kn-av'), function (b) {
    b.addEventListener('click', function () { try { localStorage.setItem('knlastuid', b.getAttribute('data-u')); } catch (x) { /* без сховища */ } });
  });
  (function () {
    var last = ''; try { last = localStorage.getItem('knlastuid') || ''; } catch (x) { last = ''; }
    if (!/^[0-9]+$/.test(last)) last = '';
    var av = last ? main.querySelector('.kn-av[data-u="' + last + '"]') : null;
    if (av) setTimeout(function () { if (shown(av)) go(av); }, 120);
    var ttl = main.querySelector('[data-ttl]'), cd = main.querySelector('button[data-cd]'), cdt = main.querySelector('[data-cdt]');
    if (!ttl && !cd) return;
    var t0 = Date.now(), tl = ttl ? +ttl.getAttribute('data-ttl') : 0, cl = cd ? +cd.getAttribute('data-cd') : 0;
    function fmt(n) { return Math.floor(n / 60) + ':' + (n % 60 < 10 ? '0' : '') + (n % 60); }
    var iv = setInterval(function () {
      var d = Math.floor((Date.now() - t0) / 1000);
      if (ttl) { var l = Math.max(0, tl - d); ttl.textContent = fmt(l); if (!l) { clearInterval(iv); location.reload(); } }
      if (cd) {
        var c = Math.max(0, cl - d);
        if (cdt) cdt.textContent = fmt(c);
        if (!c && cd.disabled) { cd.disabled = false; cd.removeAttribute('data-cd'); if (cdt && cdt.parentNode) cdt.parentNode.removeChild(cdt); cd.innerHTML = 'Надіслати ще раз'; }
      }
    }, 1000);
  })();

  // ── «Зараз дивляться друзі»: OK — одразу в плеєр програми і в ту саму кімнату; оновлення кожні 15 с ──
  var live = document.getElementById('knlive');
  if (!live) return;
  live.addEventListener('click', function (e) {
    var c = e.target.closest ? e.target.closest('.kn-live') : null, K = window.KinoTV;
    if (!c || !K) return;
    if (c.getAttribute('data-iid') && K.play) { e.preventDefault(); remember(); lastPlay = c; lastPlayT = Date.now(); K.play(+c.getAttribute('data-iid'), +c.getAttribute('data-n')); }
    else if (c.getAttribute('data-h') && K.playSeed) { e.preventDefault(); remember(); lastPlay = c; lastPlayT = Date.now(); K.playSeed(c.getAttribute('data-h'), +c.getAttribute('data-i')); }
  });
  function patch(j) {
    var tmp = document.createElement('div');
    tmp.innerHTML = j.html || '';
    var row = live.querySelector('.kn-lrow'), nrow = tmp.querySelector('.kn-lrow');
    var a = document.activeElement, had = live.contains(a);
    if (!row || !nrow) {                                   // з «ніхто не дивиться» в картки чи навпаки
      if (!row && !nrow) return;
      live.innerHTML = j.html || '';
      live.classList.toggle('kn-lempty', !nrow);
      if (had) go(firstMain());
      return;
    }
    var old = {}, keep = {};
    each(row.querySelectorAll('.kn-live'), function (c) { old[c.getAttribute('data-key')] = c; });
    each(nrow.querySelectorAll('.kn-live'), function (n) {
      var k = n.getAttribute('data-key'), o = old[k];
      keep[k] = 1;
      if (!o) { row.appendChild(n); return; }
      if (o.innerHTML !== n.innerHTML) o.innerHTML = n.innerHTML;     // той самий вузол — фокус не злітає
      o.className = n.className;
    });
    var gone = null;
    each(row.querySelectorAll('.kn-live'), function (c) {
      if (keep[c.getAttribute('data-key')]) return;
      if (c === a) gone = c.nextElementSibling || c.previousElementSibling;
      if (c.parentNode) c.parentNode.removeChild(c);
    });
    if (gone && keep[gone.getAttribute('data-key')]) go(gone);
    else if (had && !live.contains(document.activeElement)) go(firstMain());
  }
  var busy = false, stopped = false;
  setInterval(function () {
    if (stopped || busy || (document.visibilityState && document.visibilityState !== 'visible')) return;
    busy = true;
    var rel = setTimeout(function () { busy = false; }, 10000);   // завислий запит не зупиняє оновлення
    fetch('/kino/api/live', { credentials: 'same-origin' })
      .then(function (r) { if (r.status === 403) { stopped = true; } return r.ok ? r.json() : null; })
      .then(function (j) { clearTimeout(rel); busy = false; if (j) patch(j); })
      .catch(function () { clearTimeout(rel); busy = false; });
  }, 15000);
})();

// ── «Зараз дивляться друзі» поза режимом ТВ: оновлення раз на 15 с ──
(function () {
  var live = document.getElementById('knlive');
  if (!live || document.documentElement.classList.contains('tv')) return;
  var K = window.KinoTV;
  if (K) {
    live.parentElement.addEventListener('click', function (e) {
      var card = e.target.closest ? e.target.closest('.kn-live, .kn-cont') : null;
      if (!card) return;
      var iid = card.getAttribute('data-iid'), hash = card.getAttribute('data-h');
      if (iid && K.play) {
        e.preventDefault();
        K.play(+iid, +card.getAttribute('data-n'));
      } else if (hash && K.playSeed) {
        e.preventDefault();
        K.playSeed(hash, +card.getAttribute('data-i'));
      }
    });
  }
  var busy = false, stopped = false;
  setInterval(function () {
    if (stopped || busy || (document.visibilityState && document.visibilityState !== 'visible')) return;
    busy = true;
    var rel = setTimeout(function () { busy = false; }, 10000);
    fetch('/kino/api/live', { credentials: 'same-origin' })
      .then(function (r) { if (r.status === 403) { stopped = true; } return r.ok ? r.json() : null; })
      .then(function (j) {
        clearTimeout(rel); busy = false;
        if (!j) return;
        var fa = document.activeElement, fk = null, fv = false;          // клавіатурний фокус не губимо при оновленні
        if (fa && live.contains(fa)) {
          fv = fa.classList.contains('kn-lvoice');
          var cell = fa.closest('[data-key]');
          fk = cell ? cell.getAttribute('data-key') : null;
        }
        live.innerHTML = j.html || '';
        if (fk) {
          var all = live.querySelectorAll('[data-key]');
          for (var q = 0; q < all.length; q++) {
            if (all[q].getAttribute('data-key') !== fk) continue;
            var t = fv ? all[q].querySelector('.kn-lvoice') : (all[q].classList.contains('kn-live') ? all[q] : all[q].querySelector('.kn-live'));
            if (t && t.focus) t.focus({ preventScroll: true });
            break;
          }
        }
        var empty = !j.keys || !j.keys.length;
        if (empty) live.classList.add('kn-lempty'); else live.classList.remove('kn-lempty');
      })
      .catch(function () { clearTimeout(rel); busy = false; });
  }, 15000);
})();

// ── Вихід: забуваємо, хто останній тиснув аватарку на цьому пристрої ──
document.addEventListener('click', function (e) {
  var a = e.target && e.target.closest ? e.target.closest('a[href="/logout"]') : null;
  if (a) { try { localStorage.removeItem('knlastuid'); } catch (x) { /* без сховища */ } }
}, true);

// ── «Жанри · Бета»: випадний список. Без цього скрипта на сторінці лишається звичайний список посилань ──
(function () {
  'use strict';
  var box = document.querySelector('[data-genres]');
  if (!box) return;
  var btn = box.querySelector('.kn-gb'), list = box.querySelector('.kn-gl');
  if (!btn || !list) return;
  var links = list.querySelectorAll('a');
  box.classList.add('kn-js');
  var gt = box.querySelector('.kn-gt');
  if (gt) gt.setAttribute('aria-hidden', 'true');

  function setOpen(on, focusFirst) {
    box.classList[on ? 'add' : 'remove']('kn-open');
    btn.setAttribute('aria-expanded', on ? 'true' : 'false');
    if (on && focusFirst && links.length) {
      var cur = list.querySelector('a[aria-current]');
      (cur || links[0]).focus();
    }
  }
  function isOpen() { return box.classList.contains('kn-open'); }
  function move(from, step) {
    var i = -1, n = links.length;
    for (var k = 0; k < n; k++) if (links[k] === from) i = k;
    var next = step === 'first' ? 0 : step === 'last' ? n - 1 : i + step;
    if (next < 0) next = 0;
    if (next > n - 1) next = n - 1;
    links[next].focus();
  }

  btn.addEventListener('click', function () { setOpen(!isOpen(), false); });
  btn.addEventListener('keydown', function (e) {
    if (e.key === 'ArrowDown' || e.key === 'Down') { e.preventDefault(); setOpen(true, true); }
    else if (e.key === 'Escape' || e.key === 'Esc') { setOpen(false); }
  });
  list.addEventListener('keydown', function (e) {
    var k = e.key, t = e.target;
    if (k === 'Escape' || k === 'Esc') { e.preventDefault(); setOpen(false); btn.focus(); }
    else if (k === 'ArrowDown' || k === 'Down') { e.preventDefault(); move(t, 1); }
    else if (k === 'ArrowUp' || k === 'Up') { e.preventDefault(); move(t, -1); }
    else if (k === 'ArrowRight' || k === 'Right') { e.preventDefault(); move(t, 1); }
    else if (k === 'ArrowLeft' || k === 'Left') { e.preventDefault(); move(t, -1); }
    else if (k === 'Home') { e.preventDefault(); move(t, 'first'); }
    else if (k === 'End') { e.preventDefault(); move(t, 'last'); }
  });
  document.addEventListener('click', function (e) { if (isOpen() && !box.contains(e.target)) setOpen(false); });
  box.addEventListener('focusout', function (e) {
    var to = e.relatedTarget;
    if (isOpen() && to && !box.contains(to)) setOpen(false);
  });
})();

// «📎 Додати .torrent файлом» на сторінці Пошуку: файл іде з пристрою людини (сайт торента може бути за Cloudflare)
(function () {
  var btn = document.getElementById('knfbtn'), inp = document.getElementById('knfile'), msg = document.getElementById('knfmsg');
  if (!btn || !inp) return;
  var busy = false;
  function say(t) { if (msg) msg.textContent = t; }
  btn.addEventListener('click', function () { if (!busy) inp.click(); });
  inp.addEventListener('change', function () {
    var f = inp.files && inp.files[0];
    inp.value = '';
    if (!f || busy) return;
    if (!/\.torrent$/i.test(f.name) || f.size > 5 * 1024 * 1024) { say('Потрібен файл .torrent (до 5 МБ).'); return; }
    busy = true; btn.disabled = true; say('Читаю файл…');
    fetch('/kino/manage/add-file', { method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/x-bittorrent', 'X-CSRF': inp.dataset.csrf || '' }, body: f })
      .then(function (r) { return r.json().catch(function () { return { ok: false, error: 'Сервер відповів не так, як чекали.' }; }); })
      .then(function (d) {
        if (d && d.ok && /^\/kino\/manage\/\d+$/.test(d.url || '')) { say('Додано — відкриваю…'); location.href = d.url; return; }
        if (d && d.dup && /^\/kino\/manage\/\d+$/.test(d.url || '') && msg) {        // уже є в кінозалі — даємо посилання на нього
          msg.textContent = 'ℹ️ ' + (d.error || 'Цей торент вже є в кінозалі') + ' · ';
          var a = document.createElement('a'); a.href = d.url; a.textContent = 'Відкрити в кінозалі'; msg.appendChild(a);
          busy = false; btn.disabled = false; return;
        }
        say('❌ ' + ((d && d.error) || 'Не вдалось додати.'));
        if (d && d.url === '/kino/space') { setTimeout(function () { location.href = '/kino/space'; }, 1500); return; }
        busy = false; btn.disabled = false;
      })
      .catch(function () { say('❌ Немає зв\'язку з сервером. Спробуй ще раз.'); busy = false; btn.disabled = false; });
  });
})();
