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
    var buttons = root.querySelectorAll('.m-play, .m-lplay, .m-addl');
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
      finish('Сайт не відповів. Перевір чергу в Діскорді: якщо треку там нема, спробуй ще раз.', false);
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

  var picksBox = null, panelBox = null, arrowsApi = null, byKey = {};

  function cardSig(section) { return [section.title, section.subtitle || '', section.cover || ''].join('\n'); }
  function trackSig(section) {
    return section.tracks.map(function (track) { return track.id; }).join(',');
  }

  function fillCard(pick, section) {
    pick.textContent = '';
    image(pick, section.cover, 'm-pick-cover');
    add(pick, 'span', 'm-pick-title', section.title);
    if (section.subtitle) add(pick, 'span', 'm-pick-sub', section.subtitle);
    pick.setAttribute('data-sig', cardSig(section));
  }

  function fillPanel(section) {
    panelBox.textContent = '';
    panelBox.setAttribute('data-sig', trackSig(section));
    section.tracks.forEach(function (track) {
      var row = add(panelBox, 'div', 'm-row');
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
      // «＋ У плейлист» обробляє musiclists.js (делегування кліків на .m-addl)
      var plus = add(row, 'button', 'm-addl');
      plus.hidden = true;   // показує musiclists.js, як і в історії та топі
      plus.type = 'button';
      plus.dataset.token = track.id;
      plus.title = 'Додати в плейлист';
      plus.dataset.title = track.title;
      plus.setAttribute('aria-label', 'У плейлист: ' + track.title);
      add(plus, 'span', '', '＋').setAttribute('aria-hidden', 'true');
      add(plus, 'span', 'm-addl-t', ' У плейлист');
    });
  }

  function openKey() {
    var active = picksBox && picksBox.querySelector('[aria-expanded=true]');
    return active ? active.getAttribute('data-key') : '';
  }

  // Згортає панель; focusPick = true повертає фокус на картку (клавіатура).
  function collapse(focusPick) {
    var active = picksBox && picksBox.querySelector('[aria-expanded=true]');
    if (!active) return;
    active.setAttribute('aria-expanded', 'false');
    panelBox.hidden = true;
    panelBox.textContent = '';
    panelBox.removeAttribute('data-sig');
    if (focusPick) active.focus();
  }

  function newCard(section) {
    var pick = document.createElement('button');
    pick.className = 'm-pick';
    pick.type = 'button';
    pick.setAttribute('data-key', section.key || section.title);
    pick.setAttribute('aria-expanded', 'false');
    pick.setAttribute('aria-controls', panelBox.id);
    fillCard(pick, section);
    pick.addEventListener('click', function () {
      var key = pick.getAttribute('data-key');
      var wasOpen = pick.getAttribute('aria-expanded') === 'true';
      collapse(false);
      if (wasOpen || !byKey[key]) return;
      pick.setAttribute('aria-expanded', 'true');
      panelBox.hidden = false;
      fillPanel(byKey[key]);
    });
    return pick;
  }

  // Перший виклик будує карусель, наступні (перепит) лише додають нове й оновлюють змінене:
  // відкрита панель, фокус і прокрутка лишаються на місці.
  function showSections(data) {
    var sections = (data.sections || []).filter(function (section) {
      return section.tracks && section.tracks.length;
    });
    if (!sections.length) {
      if (!picksBox) feed.textContent = data.text || 'Добірок поки нема. Онови сторінку за хвилину.';
      return picksBox ? picksBox.children.length : 0;
    }
    if (!picksBox) {
      feed.textContent = '';
      picksBox = add(feed, 'div', 'm-picks');
      picksBox.setAttribute('role', 'region');
      picksBox.setAttribute('aria-roledescription', 'карусель');
      picksBox.setAttribute('aria-label', 'Добірки від YouTube Music');
      panelBox = add(feed, 'div', 'm-panel');
      panelBox.id = 'm-tracks';
      panelBox.hidden = true;
      arrowsApi = arrows(picksBox);
    }
    byKey = {};
    sections.forEach(function (section) { byKey[section.key || section.title] = section; });
    var cards = {}, i, node;
    for (i = picksBox.children.length - 1; i >= 0; i--) {
      node = picksBox.children[i];
      var key = node.getAttribute('data-key');
      if (!byKey[key]) {
        if (node.getAttribute('aria-expanded') === 'true') collapse(false);
        picksBox.removeChild(node);
      } else {
        cards[key] = node;
      }
    }
    var ref = picksBox.firstChild;
    sections.forEach(function (section) {
      var k = section.key || section.title, card = cards[k];
      if (!card) {
        card = newCard(section);
        picksBox.insertBefore(card, ref);
      } else if (card === ref) {
        ref = ref.nextSibling;
      } else {
        picksBox.insertBefore(card, ref);
      }
      if (card.getAttribute('data-sig') !== cardSig(section)) fillCard(card, section);
      if (card.getAttribute('aria-expanded') === 'true' && panelBox.getAttribute('data-sig') !== trackSig(section)) fillPanel(section);
    });
    if (arrowsApi) arrowsApi.update();
    return sections.length;
  }

  // Клавіатура: ←/→ між картками, Escape згортає відкриту добірку.
  if (feed) {
    feed.addEventListener('keydown', function (event) {
      var key = event.key, target = event.target;
      if (key === 'Escape' || key === 'Esc') {
        if (picksBox && picksBox.querySelector('[aria-expanded=true]') && !event.defaultPrevented) {
          event.preventDefault();
          collapse(true);
        }
      } else if ((key === 'ArrowLeft' || key === 'ArrowRight' || key === 'Left' || key === 'Right') &&
                 target.classList && target.classList.contains('m-pick')) {
        var sibling = (key === 'ArrowLeft' || key === 'Left') ? target.previousElementSibling : target.nextElementSibling;
        if (sibling) {
          event.preventDefault();
          sibling.focus();
        }
      }
    });
  }

  // Стрілки каруселі: прокрутка майже на ширину видимої частини, на краях вимкнені.
  function arrows(picks) {
    var head = document.querySelector('#m-auto .m-auto-head');
    if (!head) return null;
    var box = add(head, 'div', 'm-arrows');
    var prev = add(box, 'button', 'm-arrow', '‹');
    var next = add(box, 'button', 'm-arrow', '›');
    prev.type = next.type = 'button';
    prev.setAttribute('aria-label', 'Попередні добірки');
    next.setAttribute('aria-label', 'Наступні добірки');
    var frame = 0;
    function update() {
      frame = 0;
      var max = picks.scrollWidth - picks.clientWidth;
      var focused = document.activeElement;
      prev.disabled = picks.scrollLeft <= 1;
      next.disabled = picks.scrollLeft >= max - 1;
      // Кнопка в фокусі стала вимкненою: фокус не губимо, а переносимо на сусідню.
      if (focused === next && next.disabled && !prev.disabled) prev.focus();
      else if (focused === prev && prev.disabled && !next.disabled) next.focus();
      box.hidden = max <= 1;
    }
    function queue() { if (!frame) frame = (window.requestAnimationFrame || setTimeout)(update, 16); }
    function go(sign) {
      var step = Math.max(picks.clientWidth * 0.85, 120) * sign;
      var calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (picks.scrollBy) picks.scrollBy({left: step, behavior: calm ? 'auto' : 'smooth'});
      else picks.scrollLeft += step;
    }
    prev.addEventListener('click', function () { go(-1); });
    next.addEventListener('click', function () { go(1); });
    picks.addEventListener('scroll', queue, {passive: true});
    window.addEventListener('resize', queue);
    update();
    setTimeout(update, 400);   // після завантаження обкладинок і шрифтів
    return {update: update};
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
      if (!url) {
        if (/^https?:\/\/\S+$/i.test(text)) notify('Це не схоже на посилання на музику.');
        return;
      }
      event.preventDefault();
      pending = text;
      confirmText.textContent = 'Додати посилання з ' + url.hostname.replace(/^www\./, '') + ' в чергу?' +
        (isPlaylist(url) ? ' Плейлист додасться цілком.' : '');
      if (confirmBox.hidden) returnTo = document.activeElement;
      confirmBox.hidden = false;
      document.getElementById('m-confirm-no').focus();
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
      var who = document.createElement('a');
      who.className = 'who';
      if (/^\d{1,20}$/.test(String(data.requester.id))) who.href = '/u/' + data.requester.id;
      if (data.requester.avatar) {
        var face = new Image();
        face.alt = '';
        face.width = face.height = 32;
        face.decoding = 'async';
        face.addEventListener('error', function () { if (face.parentNode) face.parentNode.removeChild(face); });
        face.src = data.requester.avatar;
        who.appendChild(face);
      }
      var label = document.createElement('span');
      label.textContent = data.requester.name;
      label.title = data.requester.name;
      who.appendChild(label);
      by.appendChild(who);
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
    var target = event.target;
    // Кнопки плейлистів (.m-lplay) обробляє musiclists.js; тут лише ▶ з id історії/топу або токеном добірки.
    if (target.classList.contains('m-play') && !target.disabled && !target.closest('.m-list') &&
        (target.dataset.id || target.dataset.token)) play(target);
  });
  var controls = root.querySelectorAll('.m-play, .m-hint');
  for (var i = 0; i < controls.length; i++) controls[i].hidden = false;
  var auto = document.getElementById('m-auto');
  var RETRY_AFTER = [10000, 15000];   // перепити за ≈10 с і ≈25 с від відкриття сторінки, якщо добірок менше, ніж треба
  function loadPicks(attempt) {
    fetch('/music/picks', {cache: 'no-store'}).then(function (response) {
      return response.json();
    }).then(function (data) {
      var count = showSections(data);
      if ((data.partial || (data.total && count < data.total)) && attempt < RETRY_AFTER.length) {
        setTimeout(function () { loadPicks(attempt + 1); }, RETRY_AFTER[attempt]);
      }
    }).catch(function () {
      if (!picksBox) feed.textContent = 'Добірки від YouTube Music не завантажились. Спробуй оновити сторінку за хвилину.';
      if (attempt < RETRY_AFTER.length) setTimeout(function () { loadPicks(attempt + 1); }, RETRY_AFTER[attempt]);
    });
  }
  if (feed && auto) {
    auto.hidden = false;
    loadPicks(0);
  }
}());
