(function () {
  'use strict';
  var root = document.querySelector('.music[data-csrf]');
  if (!root || !root.dataset.csrf || !window.fetch) return;
  var feed = root.querySelector('.m-feed');
  var notice = document.getElementById('m-notice');
  var timer;
  // Хости, які вміє бот (так само на сервері: musiccontrol.ADD_HOSTS). Це лише підказка, головна перевірка на сайті.
  var HOSTS = ['youtube.com', 'www.youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be',
               'soundcloud.com', 'open.spotify.com'];

  function notify(message) {
    clearTimeout(timer);
    notice.textContent = message;
    timer = setTimeout(function () { notice.textContent = ''; }, 5000);
  }

  var busy = false;
  var addForm = document.getElementById('m-add');
  var addButton = addForm && addForm.querySelector('button');
  function lock(value) {
    busy = value;
    var buttons = root.querySelectorAll('.m-play');
    for (var j = 0; j < buttons.length; j++) buttons[j].disabled = value;
    if (addButton) addButton.disabled = value;
  }

  // Запит до сайту: після відповіді кнопки лишаються вимкненими до 3 с від початку (ліміт сервера).
  function send(url, payload, button, label, done) {
    lock(true);
    var started = Date.now();
    if (button) button.textContent = '…';
    function finish(message, ok) {
      notify(message);
      setTimeout(function () {
        lock(false);
        if (button) button.textContent = label;
      }, Math.max(0, 3100 - (Date.now() - started)));
      if (done) done(ok);
    }
    payload.csrf = root.dataset.csrf;
    fetch(url, {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(payload)
    }).then(function (response) {
      return response.json();
    }).then(function (result) {
      finish(result.text || 'Перевір чергу в Діскорді.', !!result.ok);
      if (result.ok) setTimeout(pollNow, 1500);
    }).catch(function () {
      finish('Сайт не відповів. Глянь чергу в Діскорді: якщо треку там нема, спробуй ще раз.', false);
    });
  }

  function play(button) {
    var id = button.dataset.id;
    if (!button.hasAttribute('data-token')) id = Number(id);
    send('/music/play', {id: id}, button, '▶');
  }

  function add(parent, tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    parent.appendChild(node);
    return node;
  }

  function image(parent, url, cls) {
    // Обкладинка з дозволеного хоста; якщо не завантажилась, лишається градієнтна заглушка.
    var span = add(parent, 'span', cls + ' m-cover');
    span.setAttribute('aria-hidden', 'true');
    if (!url) return span;
    var img = new Image();
    img.alt = '';
    img.decoding = 'async';
    img.addEventListener('load', function () { span.textContent = ''; span.appendChild(img); span.classList.add('m-img'); });
    img.src = url;
    return span;
  }

  function showSections(data) {
    var sections = (data.sections || []).filter(function (section) {
      return section.tracks && section.tracks.length;
    });
    feed.textContent = '';
    if (!sections.length) {
      feed.textContent = data.text || 'Добірок поки нема. Онови сторінку за хвилину.';
      return;
    }
    var picks = add(feed, 'div', 'm-picks');
    var panel = add(feed, 'div', 'm-panel');
    panel.id = 'm-tracks';
    panel.hidden = true;
    sections.forEach(function (section) {
      var pick = add(picks, 'button', 'm-pick');
      pick.type = 'button';
      image(pick, section.cover, 'm-pick-cover');
      add(pick, 'span', 'm-title', section.title);
      pick.setAttribute('aria-expanded', 'false');
      pick.setAttribute('aria-controls', panel.id);
      pick.addEventListener('click', function () {
        var collapse = pick.getAttribute('aria-expanded') === 'true';
        var active = picks.querySelector('[aria-expanded=true]');
        if (active) active.setAttribute('aria-expanded', 'false');
        panel.hidden = collapse;
        panel.textContent = '';
        if (collapse) return;
        pick.setAttribute('aria-expanded', 'true');
        section.tracks.forEach(function (track) {
          var row = add(panel, 'div', 'm-row');
          image(row, track.cover, 'm-thumb');
          var label = add(row, 'div', 'm-title', track.title);
          add(label, 'small', '', track.artist);
          var button = add(row, 'button', 'm-play', '▶');
          button.type = 'button';
          button.disabled = busy;
          button.dataset.token = '1';
          button.dataset.id = track.id;
          button.title = 'Увімкнути в Діскорді';
          button.setAttribute('aria-label', button.title + ': ' + track.title + (track.artist ? ' — ' + track.artist : ''));
        });
      });
    });
  }

  // ─── Додати посилання ───
  var BAD_URL = 'Це не схоже на посилання на музику. Підійде YouTube, SoundCloud або Spotify.';
  function allowed(text) {
    // Те саме, що на сервері (musiccontrol.clean_url): https, хост зі списку, без логіна й порту, не порожній шлях.
    if (!text || text.length > 500 || /\s/.test(text) || /^https:\/\/[^\/?#]*[@:]/i.test(text)) return null;
    try {
      var url = new URL(text);
      if (url.protocol !== 'https:' || url.username || url.password || url.port) return null;
      if (HOSTS.indexOf(url.hostname.toLowerCase()) < 0) return null;
      if ((url.pathname === '/' || url.pathname === '') && !url.search) return null;
      return url;
    } catch (error) {
      return null;
    }
  }
  function isPlaylist(url) {
    // Чисте посилання на плейлист (є list=, нема v=): сервер додасть його цілком. Посилання на трек: лише трек.
    return /youtube\.com$/.test(url.hostname) && url.searchParams.has('list') && !url.searchParams.has('v') &&
      /^\/(playlist|watch)\/?$/.test(url.pathname);
  }

  var input = document.getElementById('m-url');
  function addLink(text) {
    text = (text || '').trim();
    if (!allowed(text)) {
      notify(BAD_URL);
      return;
    }
    send('/music/add', {url: text}, addButton, 'Додати в чергу', function (ok) {
      if (ok && input) input.value = '';
    });
  }
  if (addForm && input) {
    addForm.hidden = false;
    addForm.addEventListener('submit', function (event) {
      event.preventDefault();
      if (!busy) addLink(input.value);
    });
  }

  // Ctrl+V поза полями: підхоплюємо лише посилання з білого списку й питаємо підтвердження.
  var confirmBox = document.getElementById('m-confirm');
  var confirmText = document.getElementById('m-confirm-text');
  var confirmTimer, pending = '', returnTo = null;
  function closeConfirm() {
    clearTimeout(confirmTimer);
    pending = '';
    if (!confirmBox || confirmBox.hidden) return;
    confirmBox.hidden = true;
    if (returnTo && document.contains(returnTo) && returnTo.focus) returnTo.focus();
    returnTo = null;
  }
  if (confirmBox) {
    document.getElementById('m-confirm-yes').addEventListener('click', function () {
      var text = pending;
      closeConfirm();
      if (!busy) addLink(text); else notify('Зачекай кілька секунд і спробуй ще раз.');
    });
    document.getElementById('m-confirm-no').addEventListener('click', closeConfirm);
    document.addEventListener('paste', function (event) {
      var target = event.target;
      if (target && (/^(INPUT|TEXTAREA|SELECT)$/.test(target.tagName) || target.isContentEditable)) return;
      var text = ((event.clipboardData && event.clipboardData.getData('text')) || '').trim();
      var url = allowed(text);
      if (!url) return;
      event.preventDefault();
      pending = text;
      confirmText.textContent = 'Додати посилання з ' + url.hostname.replace(/^www\./, '') + ' в чергу?' +
        (isPlaylist(url) ? ' Плейлист додасться цілком.' : '');
      if (confirmBox.hidden) returnTo = document.activeElement;
      confirmBox.hidden = false;
      document.getElementById('m-confirm-yes').focus();
      clearTimeout(confirmTimer);
      confirmTimer = setTimeout(closeConfirm, 10000);
    });
    document.addEventListener('keydown', function (event) {
      if (event.key === 'Escape' && !confirmBox.hidden) closeConfirm();
    });
  }

  // ─── Зараз грає ───
  var now = document.getElementById('m-now');
  var nowTimer, nowState = null, nowAt = 0, tick;
  function clock(seconds) {
    seconds = Math.max(0, Math.floor(seconds));
    var minutes = Math.floor(seconds / 60), rest = seconds % 60;
    return minutes + ':' + (rest < 10 ? '0' : '') + rest;
  }
  function paintProgress() {
    var bar = document.getElementById('m-now-bar');
    var meta = document.getElementById('m-now-time');
    if (!nowState || !nowState.playing) return;
    var shift = nowState.paused ? 0 : (Date.now() - nowAt) / 1000;
    var elapsed = nowState.elapsed + shift;
    if (nowState.duration) elapsed = Math.min(elapsed, nowState.duration);
    bar.hidden = !nowState.duration;
    if (nowState.duration) bar.value = Math.round(elapsed * 100 / nowState.duration);
    var parts = [nowState.duration ? clock(elapsed) + ' / ' + clock(nowState.duration) : 'наживо'];
    if (nowState.paused) parts.push('на паузі');
    if (nowState.channel) parts.push('#' + nowState.channel);
    if (nowState.listeners) parts.push('Слухачів: ' + nowState.listeners);
    meta.textContent = parts.join(' · ');
  }
  var lastThumb = '';
  function showNow(data) {
    var label = document.getElementById('m-now-label');
    var title = document.getElementById('m-now-title');
    var next = document.getElementById('m-now-next');
    var cover = document.getElementById('m-now-cover');
    var meta = document.getElementById('m-now-time');
    var by = document.getElementById('m-now-who');
    var bar = document.getElementById('m-now-bar');
    nowState = data;
    nowAt = Date.now();
    clearInterval(tick);
    now.hidden = false;
    now.classList.toggle('is-playing', !!data.playing);
    if (!data.playing) {
      label.textContent = data.expired ? 'Сесія завершилась' : data.down ? 'Музичний бот зараз не відповідає' : 'Зараз тихо';
      title.textContent = data.expired ? 'Онови сторінку й увійди через Діскорд знову.' : data.down ? 'Кнопки ▶ можуть не працювати. Спробуй за кілька хвилин.'
        : now.dataset.empty ? 'Встав посилання нижче, щоб запустити музику.' : 'Натисни ▶ біля треку або встав посилання в полі нижче.';
      meta.textContent = '';
      by.textContent = '';
      next.textContent = '';
      bar.hidden = true;
      cover.textContent = '';
      cover.classList.remove('m-img');
      return;
    }
    label.textContent = data.paused ? 'На паузі' : 'Зараз грає';
    title.textContent = data.artist ? data.title + ' — ' + data.artist : data.title;
    next.textContent = data.queue && data.queue.length
      ? 'Далі: ' + data.queue.map(function (item) { return item.title; }).join(' · ') +
        (data.queue_total > data.queue.length ? ' · і ще ' + (data.queue_total - data.queue.length) : '')
      : '';
    if (data.thumb !== lastThumb) {
      lastThumb = data.thumb;
      cover.textContent = '';
      cover.classList.remove('m-img');
      if (data.thumb) {
        var img = new Image();
        img.alt = '';
        img.addEventListener('load', function () {
          if (lastThumb !== data.thumb) return;
          cover.textContent = '';
          cover.appendChild(img);
          cover.classList.add('m-img');
        });
        img.src = data.thumb;
      }
    }
    by.textContent = '';
    if (data.requester) {
      by.appendChild(document.createTextNode(' · додано: '));
      var span = document.createElement('span');
      span.innerHTML = data.requester;  // готовий екранований who() із сервера
      by.appendChild(span);
    }
    paintProgress();
    if (!data.paused) tick = setInterval(paintProgress, 1000);
  }
  function pollNow() {
    clearTimeout(nowTimer);
    if (document.hidden) return;
    fetch('/music/now', {cache: 'no-store'}).then(function (response) {
      if (response.status === 403 || response.redirected) return {playing: false, expired: true};
      return response.json();
    }).then(showNow).catch(function () {
      showNow({playing: false, down: true});
    }).then(function () {
      clearTimeout(nowTimer);
      nowTimer = setTimeout(pollNow, 7000);
    });
  }
  if (now) {
    pollNow();
    document.addEventListener('visibilitychange', function () {
      if (document.hidden) {
        clearTimeout(nowTimer);
        clearInterval(tick);
      } else {
        pollNow();
      }
    });
  }

  root.addEventListener('click', function (event) {
    if (event.target.classList.contains('m-play') && !event.target.disabled) play(event.target);
  });
  var controls = root.querySelectorAll('.m-play, .m-hint');
  for (var i = 0; i < controls.length; i++) controls[i].hidden = false;
  var auto = document.getElementById('m-auto');
  if (feed && auto) {
    auto.hidden = false;
    fetch('/music/picks', {cache: 'no-store'}).then(function (response) {
      return response.json();
    }).then(showSections).catch(function () {
      feed.textContent = 'Добірки YouTube Music зараз не завантажились. Спробуй оновити сторінку за хвилину.';
    });
  }
}());
