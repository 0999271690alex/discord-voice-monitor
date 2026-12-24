/* «Тест швидкості» кінозалу: 3 потоки по XHR (працює і в старих WebView), ~8 с, підсумок словами. Без ES6.
   Той самий вимір — на сторінці /kino/speed і в кімнаті «Разом» («перевірити швидкість всім», window.knRoomSpeed). */
(function () {
  'use strict';
  var DURATION = 8000;

  function fmt(v) { return (Math.round(v * 10) / 10).toFixed(1).replace('.', ','); }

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

  // Один вимір. ui: say(текст), value(Мбіт/с наживо), bar(%), done(r), де r = {ok, mbps, tid} (ok — швидкість порахував
  // сервер) або {ok: false, msg, why, local}; local — клієнтська оцінка, коли сервер не відповів. → функція «спинити».
  function speedTest(ui) {
    var xs = [], timer = null, ended = false, dead = false;
    function stop() {
      var k;
      clearInterval(timer);
      for (k = 0; k < xs.length; k++) { try { xs[k].abort(); } catch (e) { /* вже закрито */ } }
    }
    function done(r) { if (!dead) { dead = true; ui.done(r); } }

    function measure(job) {
      var loaded = [], fin = [], i, t0 = 0, hist = [];
      for (i = 0; i < job.streams; i++) { loaded.push(0); fin.push(false); }
      ui.say('Міряємо…');

      function total() { var s = 0, k; for (k = 0; k < loaded.length; k++) s += loaded[k]; return s; }

      function end(failed, why) {
        if (ended || dead) return;
        ended = true;
        var bytes = total(), ms = t0 ? Date.now() - t0 : 0;
        stop();
        if (!t0 || bytes < 256 * 1024 || ms < 300) {
          done({ ok: false, msg: failed || 'Замало даних для виміру. Спробуй ще раз.', why: why || 'net' });
          return;
        }
        var mbps = bytes * 8 / (ms / 1000) / 1e6;
        ui.say('Рахуємо…');
        post('/kino/speed/result', { tid: job.tid, mbps: mbps, bytes: bytes, ms: ms }, function (st, j) {
          if (j && j.ok) done({ ok: true, mbps: j.mbps, tid: job.tid });
          else done({ ok: false, msg: (j && j.msg) || 'Не вдалось зберегти результат.', why: 'net',
                      local: st === 0 || st >= 500 ? mbps : 0 });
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
          if (x.status !== 200) { loaded[k] = 0; fin[k] = true; check(x.status); return; }
          loaded[k] = job.mb * 1024 * 1024;
          fin[k] = true;
          check(200);
        };
        x.onerror = x.ontimeout = function () { fin[k] = true; check(0); };
        xs.push(x);
        x.send();
      }

      function check(status) {
        var all = true, k;
        for (k = 0; k < fin.length; k++) if (!fin[k]) all = false;
        if (!all) return;
        if (status === 200) end(null);
        else if (status === 429) end('Забагато перевірок. Спробуй пізніше.', 'limit');
        else end('Тест перервався. Спробуй ще раз.', 'net');
      }

      timer = setInterval(function () {
        if (ended || dead) return;
        var now = Date.now(), b = total();
        hist.push([now, b]);
        while (hist.length > 1 && now - hist[0][0] > 1200) hist.shift();
        if (hist.length > 1 && t0) {
          var a = hist[0], dt = (now - a[0]) / 1000;
          if (dt > 0) ui.value((b - a[1]) * 8 / dt / 1e6);
        }
        var el = t0 ? now - t0 : 0;
        ui.bar(Math.min(100, Math.round(100 * el / DURATION)));
        if (el >= DURATION) end(null);
      }, 250);

      for (i = 0; i < job.streams; i++) open(i);
    }

    ui.say('Готуємось…');
    post('/kino/speed/start', {}, function (st, j) {
      if (dead) return;
      if (!j || !j.ok) {
        done({ ok: false, msg: j && j.msg ? j.msg : (st === 0 ? 'Нема зв’язку з сайтом. Спробуй ще раз.' : 'Не вдалось почати тест.'),
               why: (j && j.why) || 'net' });
        return;
      }
      measure(j);
    });
    return function () { dead = true; stop(); };
  }

  // ── Кімната «Разом»: «Перевірити швидкість всім» ──────────────────────────
  // o: after — блок, під яким стати; send(obj) → чи пішло в кімнату; toast(текст); playing() → чи грає фільм;
  // me() → мій id; iid() → яку версію фільму дивлюсь. Без мого натискання «Перевірити» нічого не качається.
  var DATA = 'до 60 МБ';
  var NAMES = { asked: 'чекаємо відповіді', queued: 'чекає черги', testing: 'перевіряємо…', skip: 'пропускає',
                silent: 'немає відповіді', left: 'уже не в кімнаті',
                unsupported: 'з цього пристрою не перевірити — треба відкрити сайт у браузері' };
  var WHY = { limit: 'забагато перевірок, спробуй пізніше', busy: 'сайт був зайнятий, перевірте ще раз',
              net: 'тест перервався', timeout: 'перевірка тривала надто довго' };

  function el(tag, cls, text) {
    var e = document.createElement(tag);
    if (cls) e.className = cls;
    if (text) e.textContent = text;
    return e;
  }
  function button(text, fn, primary) {
    var b = el('button', 'k-btn' + (primary ? ' k-spd-pri' : ''), text);
    b.type = 'button';
    b.addEventListener('click', fn);
    return b;
  }

  function roomSpeed(o) {
    var run = 0, consent = 0, active = false, mine = '', cancel = null, pending = null, opened = 0;
    var box = el('details', 'k-hist k-spd'), sum = el('summary', '', '📶 Швидкість інтернету в кімнаті');
    var msg = el('p', 'k-spd-msg'), list = el('ul', 'k-spd-list');
    var ask = el('div', 'k-spd-ask'), askText = el('p');
    var mineBox = el('div', 'k-spd-row'), startBox = el('div', 'k-spd-row'), confirmBox = el('div', 'k-spd-ask'), warn = el('p');
    var openBtn = button('Перевірити швидкість всім', function () {
      warn.textContent = (o.playing() ? 'Фільм грає: під час перевірки він може пригальмовувати, а результат вийде нижчим. '
        + 'Краще поставити на паузу. ' : '') + 'Кожного спитаємо окремо, перевіряємо по одному (~10 с). Перевірка качає '
        + DATA + ' — на мобільному інтернеті це трафік.';
      confirmBox.hidden = false; startBox.hidden = true;
    });
    function start(me) {
      confirmBox.hidden = true; startBox.hidden = false; msg.textContent = '';
      if (!o.send({ t: 'speed_start', me: me, iid: o.iid() })) { msg.textContent = 'Нема зв’язку з кімнатою. Спробуй ще раз.'; return; }
      consent = me ? -1 : 0;                     // -1: згоду дано, номер перевірки прийде з відповіддю
    }
    var row = el('div', 'k-spd-row');
    row.appendChild(button('Перевірити всіх', function () { start(true); }, true));
    row.appendChild(button('Усіх, крім мене', function () { start(false); }));
    row.appendChild(button('Скасувати', function () { confirmBox.hidden = true; startBox.hidden = false; openBtn.focus(); }));
    confirmBox.appendChild(warn); confirmBox.appendChild(row);
    var askRow = el('div', 'k-spd-row');
    askRow.appendChild(button('Перевірити', function () {
      if (!o.send({ t: 'speed_ok', run: run, iid: o.iid() })) return;
      consent = run; ask.hidden = true;
    }, true));
    askRow.appendChild(button('Не зараз', function () { o.send({ t: 'speed_skip', run: run }); ask.hidden = true; }));
    ask.appendChild(askText); ask.appendChild(askRow);
    var quit = button('Не перевіряти мене', function () { stopTest(); consent = 0; o.send({ t: 'speed_skip', run: run }); });
    mineBox.appendChild(quit);
    startBox.appendChild(openBtn);
    msg.setAttribute('role', 'status');
    ask.hidden = confirmBox.hidden = mineBox.hidden = true;
    [sum, ask, msg, list, mineBox, startBox, confirmBox].forEach(function (x) { box.appendChild(x); });
    o.after.parentNode.insertBefore(box, o.after.nextSibling);

    function stopTest() { if (cancel) cancel(); cancel = null; pending = null; }
    function report() { if (pending && o.send(pending)) pending = null; }

    function test(id) {
      if (cancel || pending) return;
      var live = '';
      msg.textContent = 'Міряємо твій інтернет…';
      cancel = speedTest({
        say: function () {},
        value: function (v) { live = fmt(v); msg.textContent = 'Міряємо твій інтернет… ' + live + ' Мбіт/с'; },
        bar: function () {},
        done: function (r) {
          cancel = null;
          msg.textContent = r.ok ? 'Готово — результат у списку.' : r.msg;
          pending = r.ok ? { t: 'speed_done', run: id, tid: r.tid } : { t: 'speed_fail', run: id, why: r.why };
          report();
        }
      });
    }

    function line(r) {
      if (r.st === 'fail') return 'не перевірено: ' + (WHY[r.why] || WHY.net);
      if (r.st !== 'done') return NAMES[r.st] || r.st;
      var need = r.need ? ' (фільму треба ≈ ' + fmt(r.need) + ' Мбіт/с)' : '';
      var word = r.v === 'ok' ? 'вистачає на цей фільм' : r.v === 'edge' ? 'впритул, може пригальмовувати'
        : r.v === 'low' ? 'замало, фільм підвисатиме' : 'чи вистачить на фільм — невідомо';
      return fmt(r.mbps) + ' Мбіт/с — ' + word + need;
    }

    function show(d) {
      var meId = String(o.me()), my = '', i, r, li;
      if (d.run !== run) { stopTest(); run = d.run; if (consent !== -1) consent = 0; msg.textContent = ''; }
      active = d.active;
      list.textContent = '';
      for (i = 0; i < d.rows.length; i++) {
        r = d.rows[i];
        if (r.id === meId) my = r.st;
        li = el('li', 'k-spd-' + (r.st === 'done' ? r.v : r.st));
        li.appendChild(el('b', '', r.name));
        li.appendChild(el('span', '', line(r)));
        list.appendChild(li);
      }
      if (consent === -1) consent = (my === 'queued' || my === 'testing') ? run : 0;
      if (my !== mine && (my === 'skip' || my === 'silent' || my === 'left')) msg.textContent = '';
      mine = my;
      sum.textContent = '📶 Швидкість інтернету в кімнаті' + (active ? ' · перевіряємо' : '');
      ask.hidden = my !== 'asked';
      if (my === 'asked') {
        consent = 0;
        askText.textContent = (d.by === meId ? 'Перевірити і твій інтернет?' : d.byName + ' перевіряє швидкість усім. Перевірити твій інтернет?')
          + ' Скачається ' + DATA + ' — на мобільному це трафік.' + (o.playing() ? ' Фільм може пригальмувати.' : '');
        if (opened !== run) { opened = run; box.open = true; o.toast('📶 Перевіряємо інтернет — дай відповідь під плеєром'); }
      }
      if (my !== 'testing' && cancel) stopTest();          // сервер уже зняв мою чергу — не качаємо далі
      if (my !== 'testing') pending = null;
      mineBox.hidden = my !== 'queued' && my !== 'testing';
      startBox.hidden = active || !confirmBox.hidden;
      if (active) confirmBox.hidden = true;
      report();
    }

    return {
      on: function (d) {                         // повідомлення кімнати; true — це про швидкість
        if (d.t === 'speed') { show(d); return true; }
        if (d.t === 'speed_go') { if (consent && d.run === consent) test(d.run); return true; }
        if (d.t === 'speed_err') { msg.textContent = d.msg; box.open = true; consent = 0; return true; }
        return false;
      },
      reset: function () {                       // нове з'єднання: стан кімнати прийде заново
        active = false; list.textContent = ''; ask.hidden = mineBox.hidden = confirmBox.hidden = true; startBox.hidden = false;
        sum.textContent = '📶 Швидкість інтернету в кімнаті';
      },
      show: function (on) { box.hidden = !on; if (!on) { stopTest(); consent = 0; this.reset(); msg.textContent = ''; } }
    };
  }
  window.knRoomSpeed = roomSpeed;

  // ── Сторінка /kino/speed ──────────────────────────────────────────────────
  var root = document.getElementById('knsp');
  var btn = document.getElementById('knspgo');
  if (!root || !btn) return;
  var val = document.getElementById('knspv');
  var bar = document.getElementById('knspb');
  var msg = document.getElementById('knspm');
  var T1080 = parseFloat(root.getAttribute('data-1080')) || 8;
  var T4K = parseFloat(root.getAttribute('data-4k')) || 25;
  var busy = false;

  function say(t) { msg.textContent = t; }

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
    speedTest({
      say: say,
      value: function (v) { val.textContent = fmt(v); },
      bar: function (p) { bar.style.width = p + '%'; },
      done: function (r) {
        var m = r.ok ? r.mbps : r.local;
        if (!m) { finish(r.msg); return; }
        val.textContent = fmt(m);
        bar.style.width = '100%';
        finish(verdict(m));
      }
    });
  }

  btn.addEventListener('click', run);
})();
