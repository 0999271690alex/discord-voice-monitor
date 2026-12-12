/* «Тест швидкості» кінозалу: 3 потоки по XHR (працює і в старих WebView), ~8 с, підсумок словами. Без ES6. */
(function () {
  'use strict';
  var root = document.getElementById('knsp');
  var btn = document.getElementById('knspgo');
  if (!root || !btn) return;
  var val = document.getElementById('knspv');
  var bar = document.getElementById('knspb');
  var msg = document.getElementById('knspm');
  var T1080 = parseFloat(root.getAttribute('data-1080')) || 8;
  var T4K = parseFloat(root.getAttribute('data-4k')) || 25;
  var DURATION = 8000;
  var busy = false;

  function fmt(v) { return (Math.round(v * 10) / 10).toFixed(1).replace('.', ','); }
  function say(t) { msg.textContent = t; }

  function post(url, data, cb) {
    var x = new XMLHttpRequest();
    x.open('POST', url, true);
    x.setRequestHeader('Content-Type', 'application/json');
    x.timeout = 15000;
    x.onload = function () {
      var j = null;
      try { j = JSON.parse(x.responseText); } catch (e) { j = null; }
      cb(x.status, j);
    };
    x.onerror = x.ontimeout = function () { cb(0, null); };
    x.send(JSON.stringify(data));
  }

  function verdict(m) {
    if (m >= T4K) return 'Вистачить і на 4K, і на 1080p.';
    if (m >= T1080) return 'На 1080p вистачить. Для 4K замало.';
    if (m >= 3) return 'Для 1080p замало: фільм може підвисати. Вмикай нижчу якість.';
    return 'Повільно: фільм, скоріш за все, підвисатиме.';
  }

  function finish(text) {
    busy = false;
    btn.disabled = false;
    btn.textContent = 'Перевірити ще раз';
    say(text);
  }

  function run() {
    if (busy) return;
    busy = true;
    btn.disabled = true;
    val.textContent = '—';
    bar.style.width = '0%';
    say('Готуємось…');
    post('/kino/speed/start', {}, function (st, j) {
      if (!j || !j.ok) {
        finish(j && j.msg ? j.msg : (st === 0 ? 'Нема зв’язку з сайтом. Спробуй ще раз.' : 'Не вдалось почати тест.'));
        return;
      }
      measure(j);
    });
  }

  function measure(job) {
    var xs = [], loaded = [], done = [], i;
    var t0 = 0, ended = false, timer = null, hist = [];
    for (i = 0; i < job.streams; i++) { loaded.push(0); done.push(false); }
    say('Міряємо…');

    function total() { var s = 0, k; for (k = 0; k < loaded.length; k++) s += loaded[k]; return s; }

    function end(failed) {
      if (ended) return;
      ended = true;
      clearInterval(timer);
      var k, bytes = total(), ms = t0 ? Date.now() - t0 : 0;
      for (k = 0; k < xs.length; k++) { try { xs[k].abort(); } catch (e) { /* вже закрито */ } }
      if (!t0 || bytes < 256 * 1024 || ms < 300) {
        finish(failed || 'Замало даних для виміру. Спробуй ще раз.');
        return;
      }
      var mbps = bytes * 8 / (ms / 1000) / 1e6;
      say('Рахуємо…');
      post('/kino/speed/result', { tid: job.tid, mbps: mbps, bytes: bytes, ms: ms }, function (st, j) {
        var m = (j && j.ok) ? j.mbps : (st === 0 || st >= 500 ? mbps : 0);
        if (!m) { finish((j && j.msg) || 'Не вдалось зберегти результат.'); return; }
        val.textContent = fmt(m);
        bar.style.width = '100%';
        finish(verdict(m));
      });
    }

    function open(k) {
      var x = new XMLHttpRequest();
      x.open('GET', '/kino/speed/dl?t=' + encodeURIComponent(job.tid) + '&mb=' + job.mb + '&i=' + k, true);
      x.responseType = 'arraybuffer';
      x.timeout = 15000;
      x.onprogress = function (e) {
        if (!t0 && e.loaded > 0) t0 = Date.now();
        loaded[k] = e.loaded;
      };
      x.onload = function () {
        if (x.status !== 200) { loaded[k] = 0; done[k] = true; check(x.status); return; }
        loaded[k] = job.mb * 1024 * 1024;
        done[k] = true;
        check(200);
      };
      x.onerror = x.ontimeout = function () { done[k] = true; check(0); };
      xs.push(x);
      x.send();
    }

    function check(status) {
      var all = true, k;
      for (k = 0; k < done.length; k++) if (!done[k]) all = false;
      if (all) end(status === 200 ? null : (status === 429 ? 'Забагато перевірок. Спробуй пізніше.' : 'Тест перервався. Спробуй ще раз.'));
    }

    timer = setInterval(function () {
      if (ended) return;
      var now = Date.now(), b = total();
      hist.push([now, b]);
      while (hist.length > 1 && now - hist[0][0] > 1200) hist.shift();
      if (hist.length > 1 && t0) {
        var a = hist[0], dt = (now - a[0]) / 1000;
        if (dt > 0) val.textContent = fmt((b - a[1]) * 8 / dt / 1e6);
      }
      var el = t0 ? now - t0 : 0;
      bar.style.width = Math.min(100, Math.round(100 * el / DURATION)) + '%';
      if (el >= DURATION) end(null);
    }, 250);

    for (i = 0; i < job.streams; i++) open(i);
  }

  btn.addEventListener('click', run);
})();
