(function () {
  'use strict';
  // Власні плейлисти на сторінці «Музика». Усі дані з сервера виводяться через textContent, без innerHTML.
  var root = document.querySelector('.music[data-csrf]');
  var mineBox = document.getElementById('m-lists-mine');
  if (!root || !root.dataset.csrf || !window.fetch || !mineBox) return;
  var mineSec = document.getElementById('m-lists');
  var friendsSec = document.getElementById('m-friends');
  var friendsBox = document.getElementById('m-lists-friends');
  var notice = document.getElementById('m-notice');
  var state = {mine: [], friends: [], items: {}, open: {}, limits: {lists: 20, items: 200, name: 40}};
  var timer, inflight = false, focusKey = '';

  function notify(message) {
    clearTimeout(timer);
    notice.textContent = message;
    timer = setTimeout(function () { notice.textContent = ''; }, 5000);
  }

  function el(parent, tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text) node.textContent = text;
    if (parent) parent.appendChild(node);
    return node;
  }
  function button(parent, cls, text, label, key) {
    var node = el(parent, 'button', cls, text);
    node.type = 'button';
    if (label) node.setAttribute('aria-label', label);
    if (key) node.setAttribute('data-fk', key);
    return node;
  }
  function tracksWord(n) {
    if (n % 10 === 1 && n % 100 !== 11) return 'трек';
    return (n % 10 >= 2 && n % 10 <= 4 && Math.floor(n % 100 / 10) !== 1) ? 'треки' : 'треків';
  }
  function cover(parent, url) {
    var span = el(parent, 'span', 'm-cover m-list-cover');
    span.setAttribute('aria-hidden', 'true');
    if (url) {
      var img = new Image();
      img.alt = '';
      img.decoding = 'async';
      img.addEventListener('load', function () { span.textContent = ''; span.appendChild(img); span.classList.add('m-img'); });
      img.src = url;
    }
    return span;
  }

  // ─── Запити ───
  function api(action, payload) {
    payload.csrf = root.dataset.csrf;
    return fetch('/music/lists/' + action, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
    }).then(function (response) {
      return response.json();
    }).catch(function () {
      return {ok: false, text: 'Сайт не відповів. Перевір звʼязок і спробуй ще раз.'};
    });
  }
  function getJson(url) {
    return fetch(url, {cache: 'no-store'}).then(function (response) {
      return response.json().then(function (data) { data.status = response.status; return data; });
    }).catch(function () { return {ok: false, status: 0}; });
  }
  // Один запит за раз: повторні кліки під час відповіді ігноруються.
  function act(action, payload, done) {
    if (inflight) return;
    inflight = true;
    api(action, payload).then(function (result) {
      inflight = false;
      if (result.text) notify(result.text);
      if (result.ok) merge(result);
      if (done) done(result);
    });
  }

  function merge(result) {
    var summary = result.list;
    if (result.id && !summary) {                                  // видалено
      state.mine = state.mine.filter(function (item) { return item.id !== result.id; });
      state.friends = state.friends.filter(function (item) { return item.id !== result.id; });
      delete state.items[result.id];
      delete state.open[result.id];
      return render();
    }
    if (!summary) return;
    var found = false;
    state.mine = state.mine.map(function (item) {
      if (item.id !== summary.id) return item;
      found = true;
      return summary;
    });
    if (!found && summary.mine) state.mine.push(summary);
    if (summary.items) {
      state.items[summary.id] = summary.items;
      summary.count = summary.items.length;
    }
    delete summary.items;
    render();
  }

  function load() {
    return getJson('/music/lists').then(function (data) {
      if (!data.ok) {
        mineSec.hidden = false;
        mineBox.textContent = data.status === 403 ? 'Сесія завершилась. Онови сторінку й увійди через Діскорд знову.'
          : 'Плейлисти не завантажились. Онови сторінку за хвилину.';
        return;
      }
      state.mine = data.mine;
      state.friends = data.friends;
      state.limits = data.limits || state.limits;
      render();
    });
  }
  function loadItems(id, then) {
    getJson('/music/lists/' + id).then(function (data) {
      if (data.ok && data.list) {
        state.items[id] = data.list.items;
      } else {
        notify(data.text || 'Плейлист не відкрився. Онови сторінку.');
        state.open[id] = false;
      }
      render();
      if (then) then();
    });
  }

  // ─── Малювання ───
  function render() {
    var active = document.activeElement, key = focusKey || (active && active.getAttribute && active.getAttribute('data-fk')) || '';
    focusKey = '';
    mineSec.hidden = false;
    mineBox.textContent = '';
    if (!state.mine.length) {
      el(mineBox, 'p', 'm-muted', 'Плейлистів ще нема. Натисни «＋ Новий плейлист» або додай трек кнопкою «＋ У плейлист».');
    }
    state.mine.forEach(function (item) { drawList(mineBox, item); });
    friendsBox.textContent = '';
    friendsSec.hidden = !state.friends.length;
    state.friends.forEach(function (item) { drawList(friendsBox, item); });
    if (key) restoreFocus(key);
  }
  function restoreFocus(key) {
    var node = root.querySelector('[data-fk="' + key + '"]');
    if (!node || node.disabled) {
      var alt = key.indexOf('up') === 0 ? 'dn' + key.slice(2) : key.indexOf('dn') === 0 ? 'up' + key.slice(2) : '';
      node = alt && root.querySelector('[data-fk="' + alt + '"]');
      if (!node || node.disabled) node = null;
    }
    if (node) node.focus();
  }

  function drawList(parent, item) {
    var open = !!state.open[item.id];
    var card = el(parent, 'div', 'm-list' + (open ? ' is-open' : ''));
    var head = el(card, 'div', 'm-list-head');
    var toggle = button(head, 'm-list-toggle', '', '', 't' + item.id);
    toggle.setAttribute('aria-expanded', open ? 'true' : 'false');
    toggle.setAttribute('aria-controls', 'm-list-' + item.id);
    cover(toggle, item.cover);
    var text = el(toggle, 'span', 'm-list-text');
    el(text, 'span', 'm-list-name', item.name);
    var meta = item.count + ' ' + tracksWord(item.count);
    if (item.source) meta += ' · з YouTube';
    meta += item.mine ? (item.shared ? ' · бачать друзі' : ' · тільки ти') : ' · від ' + item.author;
    el(text, 'span', 'm-list-meta', meta);
    el(toggle, 'span', 'm-list-caret', open ? '▴' : '▾').setAttribute('aria-hidden', 'true');
    var all = button(head, 'm-lplay m-lplay-all', '▶ Усе', 'Усе: увімкнути плейлист ' + item.name, 'all' + item.id);
    all.title = 'Увімкнути весь плейлист';
    all.disabled = !item.count;
    all.addEventListener('click', function () { playList(item.id, null, all); });
    toggle.addEventListener('click', function () {
      focusKey = 't' + item.id;
      state.open[item.id] = !open;
      if (!open) { render(); loadItems(item.id); } else { render(); }
    });
    var panel = el(card, 'div', 'm-list-panel');
    panel.id = 'm-list-' + item.id;
    panel.hidden = !open;
    if (open) drawPanel(panel, item);
  }

  function drawPanel(panel, item) {
    var items = state.items[item.id];
    if (!items) { el(panel, 'p', 'm-muted', 'Завантажую…'); return; }
    if (item.mine) {
      var bar = el(panel, 'div', 'm-list-bar');
      button(bar, 'm-chip', 'Перейменувати', 'Перейменувати плейлист: ' + item.name, 'ren' + item.id)
        .addEventListener('click', function () { renameDialog(item); });
      var share = button(bar, 'm-chip' + (item.shared ? ' is-on' : ''), 'Показати друзям', '', 'sh' + item.id);
      if (item.shared) el(share, 'span', '', ' ✓').setAttribute('aria-hidden', 'true');
      share.setAttribute('aria-pressed', item.shared ? 'true' : 'false');
      share.setAttribute('aria-label', 'Показати друзям: ' + item.name);
      share.addEventListener('click', function () {
        focusKey = 'sh' + item.id;
        act('share', {list: item.id, shared: !item.shared});
      });
      button(bar, 'm-chip m-chip-danger', 'Видалити', 'Видалити плейлист: ' + item.name, 'del' + item.id)
        .addEventListener('click', function () { deleteDialog(item); });
    } else {
      var by = el(panel, 'p', 'm-list-by', 'Автор: ');
      var link = el(by, 'a', '', item.author);
      if (/^\d{1,20}$/.test(String(item.author_id))) link.href = '/u/' + item.author_id;
      if (item.can_delete) {                                      // лише адмін і лише для показаного імпорту з YouTube
        var adminBar = el(panel, 'div', 'm-list-bar');
        button(adminBar, 'm-chip m-chip-danger', 'Видалити', 'Видалити плейлист: ' + item.name, 'del' + item.id)
          .addEventListener('click', function () { deleteDialog(item); });
      }
    }
    if (!items.length) {
      el(panel, 'p', 'm-muted', item.mine ? 'У плейлисті ще нема треків. Додай їх кнопкою «＋ У плейлист» біля треку в добірках або історії.' : 'У плейлисті нема треків.');
      return;
    }
    items.forEach(function (track, index) {
      var row = el(panel, 'div', 'm-row m-list-row');
      el(row, 'span', 'm-rank', String(index + 1));
      var label = el(row, 'div', 'm-title', track.title);
      if (track.artist) el(label, 'small', '', track.artist);
      var acts = el(row, 'div', 'm-acts');
      var play = button(acts, 'm-lplay', '▶', 'Увімкнути в Діскорді: ' + track.title, 'p' + track.id);
      play.title = 'Увімкнути в Діскорді';
      play.addEventListener('click', function () { playList(item.id, track.id, play); });
      if (!item.mine) return;
      var up = button(acts, 'm-sq', '↑', 'Посунути вище в плейлисті: ' + track.title, 'up' + track.id);
      var down = button(acts, 'm-sq', '↓', 'Посунути нижче в плейлисті: ' + track.title, 'dn' + track.id);
      var del = button(acts, 'm-sq m-sq-danger', '✕', 'Прибрати з плейлиста: ' + track.title, 'x' + track.id);
      up.title = 'Вище';
      down.title = 'Нижче';
      del.title = 'Прибрати з плейлиста';
      up.disabled = index === 0;
      down.disabled = index === items.length - 1;
      function moved(result) { if (result.ok) notify('Посунуто: ' + track.title); }
      up.addEventListener('click', function () { focusKey = 'up' + track.id; act('move', {list: item.id, item: track.id, dir: -1}, moved); });
      down.addEventListener('click', function () { focusKey = 'dn' + track.id; act('move', {list: item.id, item: track.id, dir: 1}, moved); });
      del.addEventListener('click', function () {
        focusKey = index ? 'x' + items[index - 1].id : 't' + item.id;
        act('remove', {list: item.id, item: track.id});
      });
    });
  }

  // ─── Грати ───
  function playList(id, itemId, btn) {
    if (inflight) { notify("Зачекай, бот ще відповідає."); return; }
    inflight = true;
    var all = root.querySelectorAll('.m-play, .m-lplay, .m-addl');
    for (var i = 0; i < all.length; i++) all[i].disabled = true;
    var started = Date.now();
    var fk = btn && btn.getAttribute('data-fk') || '';
    var payload = {list: id, csrf: root.dataset.csrf};
    if (itemId) payload.item = itemId;
    fetch('/music/lists/play', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)})
      .then(function (response) { return response.json(); })
      .catch(function () { return {ok: false, text: 'Сайт не відповів. Перевір чергу в Діскорді: якщо там нічого не зʼявилось, спробуй ще раз.'}; })
      .then(function (result) {
        inflight = false;
        notify(result.text || 'Перевір чергу в Діскорді.');
        setTimeout(function () {
          for (var j = 0; j < all.length; j++) all[j].disabled = false;
          focusKey = fk;
          render();
        }, Math.max(0, 3100 - (Date.now() - started)));
      });
  }

  // ─── Вікна ───
  var modal = null, lastButton = null;
  // Safari не ставить фокус на кнопку при кліку: запамʼятовуємо, звідки відкрили вікно, щоб повернути фокус.
  root.addEventListener('click', function (event) {
    lastButton = event.target.closest ? event.target.closest('button') : null;
  }, true);
  function closeModal() {
    if (!modal) return;
    var back = modal.back, opener = modal.opener;
    modal = null;
    if (back.parentNode) back.parentNode.removeChild(back);
    if (opener && document.contains(opener) && opener.focus) opener.focus();
  }
  function openModal(title, build) {
    closeModal();
    var back = el(root, 'div', 'm-modal-back');
    var box = el(back, 'div', 'm-modal');
    box.setAttribute('role', 'dialog');
    box.setAttribute('aria-modal', 'true');
    var heading = el(box, 'h2', '', title);
    heading.id = 'm-modal-title';
    box.setAttribute('aria-labelledby', 'm-modal-title');
    modal = {back: back, box: box, opener: lastButton && document.contains(lastButton) ? lastButton : document.activeElement};
    var focusEl = build(box);
    back.addEventListener('mousedown', function (event) { if (event.target === back) closeModal(); });
    focusEl = focusEl || box.querySelector('input, button');
    if (focusEl) focusEl.focus();
  }
  document.addEventListener('keydown', function (event) {
    if (!modal) return;
    if (event.key === 'Escape' || event.key === 'Esc') {
      event.preventDefault();
      event.stopPropagation();
      closeModal();
    } else if (event.key === 'Tab') {
      var nodes = modal.box.querySelectorAll('input, button:not(:disabled)');
      if (!nodes.length) return;
      var first = nodes[0], last = nodes[nodes.length - 1];
      if (event.shiftKey && document.activeElement === first) { event.preventDefault(); last.focus(); }
      else if (!event.shiftKey && document.activeElement === last) { event.preventDefault(); first.focus(); }
    }
  }, true);

  var INVISIBLE = /[\u200B-\u200F\u202A-\u202E\u2060-\u2064\uFEFF]/;
  // opt: {optional, label (підпис кнопки), hint (пояснення), placeholder}
  function nameForm(box, initial, submit, opt) {
    opt = opt || {};
    if (opt.hint) el(box, 'p', 'm-modal-hint', opt.hint);
    var form = el(box, 'form', 'm-modal-form');
    var label = el(form, 'label', '', opt.optional ? 'Назва (можна не вказувати)' : 'Назва');
    var input = el(form, 'input');
    input.id = 'm-modal-name';
    label.htmlFor = input.id;
    input.type = 'text';
    input.maxLength = state.limits.name;
    input.value = initial || '';
    input.placeholder = opt.placeholder || '';
    input.autocomplete = 'off';
    var err = el(form, 'p', 'm-modal-err');
    err.id = 'm-modal-err';
    err.setAttribute('role', 'alert');
    input.setAttribute('aria-describedby', err.id);
    var row = el(form, 'div', 'm-modal-row');
    button(row, 'm-chip m-chip-main', opt.label || 'Зберегти').type = 'submit';
    button(row, 'm-chip', 'Скасувати').addEventListener('click', closeModal);
    form.addEventListener('submit', function (event) {
      event.preventDefault();
      var raw = input.value;
      if (INVISIBLE.test(raw)) { err.textContent = 'Назва містить невидимі символи. Прибери їх.'; input.focus(); return; }
      var name = (raw.normalize ? raw.normalize('NFC') : raw).replace(/\s+/g, ' ').trim();
      if (!name && !opt.optional) { err.textContent = 'Впиши назву плейлиста (до ' + state.limits.name + ' символів).'; input.focus(); return; }
      err.textContent = '';
      submit(name);
    });
    return input;
  }
  function limitText() {
    return 'Плейлистів вже ' + state.limits.lists + ': це максимум. Видали непотрібний або вибери один зі своїх.';
  }
  // «Імпорт з YouTube»: лише посилання, решту (хости, list=, ліміти) перевіряє сервер.
  function importDialog() {
    var imported = state.mine.filter(function (item) { return item.source; }).length;
    var full = state.mine.length >= state.limits.lists ? 'Плейлистів вже ' + state.limits.lists + ': це максимум. Видали непотрібний і спробуй ще раз.'
      : imported >= (state.limits.imports || 10) ? 'Плейлистів з YouTube вже ' + (state.limits.imports || 10) + ': це максимум. Видали непотрібний і спробуй ще раз.' : '';
    if (full) {                                                    // порожній діалог не відкриваємо: причина видна просто в ньому
      openModal('Імпорт з YouTube', function (box) {
        el(box, 'p', '', full);
        var close = button(box, 'm-chip m-chip-main', 'Зрозуміло');
        close.addEventListener('click', closeModal);
        return close;
      });
      return;
    }
    openModal('Імпорт з YouTube', function (box) {
      el(box, 'p', 'm-modal-hint', 'Встав посилання на плейлист YouTube або YouTube Music. Він має бути відкритий для всіх або ' +
        'доступний за посиланням. Візьмемо до ' + state.limits.items + ' треків. Це копія на сьогодні: пізніші зміни на YouTube ' +
        'сюди не потраплять.').id = 'm-import-hint';
      var form = el(box, 'form', 'm-modal-form');
      var label = el(form, 'label', '', 'Посилання на плейлист');
      var input = el(form, 'input');
      input.id = 'm-import-url';
      label.htmlFor = input.id;
      input.type = 'text';
      input.inputMode = 'url';
      input.maxLength = 300;
      input.placeholder = 'youtube.com/playlist?list=…';
      input.autocomplete = 'off';
      input.spellcheck = false;
      input.setAttribute('autocapitalize', 'off');
      var err = el(form, 'p', 'm-modal-err');
      err.id = 'm-import-err';
      err.setAttribute('role', 'alert');
      input.setAttribute('aria-describedby', 'm-import-hint ' + err.id);
      var row = el(form, 'div', 'm-modal-row');
      var submit = button(row, 'm-chip m-chip-main', 'Імпортувати');
      submit.type = 'submit';
      button(row, 'm-chip', 'Скасувати').addEventListener('click', closeModal);
      var busy = false;
      form.addEventListener('submit', function (event) {
        event.preventDefault();
        if (busy) return;
        var url = input.value.trim();
        if (!url) { err.textContent = 'Встав посилання на плейлист.'; input.focus(); return; }
        err.textContent = '';
        if (inflight) { err.textContent = 'Зачекай, попередня дія ще виконується.'; return; }
        busy = inflight = true;
        submit.disabled = true;
        submit.textContent = 'Імпортую…';
        api('import', {url: url}).then(function (result) {
          busy = inflight = false;
          if (!modal || modal.box !== box) { if (result.text) notify(result.text); if (result.ok) merge(result); return; }
          if (!result.ok) {
            submit.disabled = false;
            submit.textContent = 'Імпортувати';
            err.textContent = result.text || 'Не вдалося імпортувати. Спробуй ще раз.';
            input.focus();
            return;
          }
          closeModal();
          notify(result.text);
          state.open[result.list.id] = false;
          focusKey = 't' + result.list.id;
          merge(result);
        });
      });
      return input;
    });
  }
  function newListDialog() {
    if (state.mine.length >= state.limits.lists) { notify(limitText()); return; }
    openModal('Новий плейлист', function (box) {
      return nameForm(box, '', function (name) {
        closeModal();
        act('create', {name: name}, function (result) {
          if (result.ok) { state.open[result.list.id] = true; state.items[result.list.id] = []; focusKey = 't' + result.list.id; render(); }
        });
      }, {label: 'Створити'});
    });
  }
  function renameDialog(item) {
    openModal('Перейменувати плейлист', function (box) {
      return nameForm(box, item.name, function (name) {
        closeModal();
        focusKey = 'ren' + item.id;
        act('rename', {list: item.id, name: name});
      }, {label: 'Зберегти'});
    });
  }
  function deleteDialog(item) {
    openModal('Видалити плейлист?', function (box) {
      el(box, 'p', '', '«' + item.name + '» зникне разом з усіма треками.' +
        (!item.mine ? ' Автор: ' + item.author + '. У автора цей плейлист зникне.' : item.shared ? ' Друзі теж його більше не побачать.' : '') +
        ' Це не можна скасувати.');
      var row = el(box, 'div', 'm-modal-row');
      var yes = button(row, 'm-chip m-chip-danger', 'Видалити плейлист');
      var no = button(row, 'm-chip', 'Скасувати');
      yes.addEventListener('click', function () {
        closeModal();
        focusKey = '';
        act('delete', {list: item.id}, function () { var node = root.querySelector('#m-list-new'); if (node) node.focus(); });
      });
      no.addEventListener('click', closeModal);
      return no;
    });
  }

  // «＋ У плейлист»: source = {play: n} | {token: 'id'} | {now: true}
  function addDialog(source, trackTitle) {
    openModal('Додати в плейлист', function (box) {
      if (trackTitle) el(box, 'p', 'm-modal-sub', trackTitle);
      function added(result) {
        if (result.ok && result.list && state.open[result.list.id]) loadItems(result.list.id);
      }
      if (state.mine.length) {
        var list = el(box, 'div', 'm-modal-list');
        state.mine.forEach(function (item) {
          var choice = button(list, 'm-modal-choice', '');
          var full = item.count >= state.limits.items;
          choice.disabled = full;
          el(choice, 'span', 'm-list-name', item.name);
          el(choice, 'span', 'm-list-meta', full ? 'заповнений (' + state.limits.items + ' з ' + state.limits.items + ')' : item.count + ' ' + tracksWord(item.count));
          choice.addEventListener('click', function () {
            closeModal();
            var payload = {list: item.id};
            for (var key in source) payload[key] = source[key];
            act('add', payload, added);
          });
        });
      }
      if (state.mine.length >= state.limits.lists) {
        el(box, 'p', 'm-muted', limitText());
        button(box, 'm-chip', 'Закрити').addEventListener('click', closeModal);
        return;
      }
      el(box, 'p', 'm-modal-or', state.mine.length ? 'Або створи новий:' : 'Плейлистів ще нема. Створи перший:');
      var input = nameForm(box, '', function (name) {
        closeModal();
        act('create', {name: name}, function (result) {
          if (!result.ok) return;
          var payload = {list: result.list.id};
          for (var key in source) payload[key] = source[key];
          setTimeout(function () { act('add', payload, added); }, 0);
        });
      }, {label: 'Створити й додати'});
      return state.mine.length ? null : input;
    });
  }

  function saveQueueDialog() {
    openModal('Зберегти чергу як плейлист', function (box) {
      var d = new Date(), pad = function (n) { return (n < 10 ? '0' : '') + n; };
      return nameForm(box, '', function (name) {
        closeModal();
        act('save-queue', name ? {name: name} : {}, function (result) {
          if (result.ok) state.open[result.list.id] = false;
        });
      }, {optional: true, label: 'Зберегти чергу', placeholder: 'Черга ' + pad(d.getDate()) + '.' + pad(d.getMonth() + 1),
          hint: 'Збережемо поточний трек і все, що в черзі (до ' + state.limits.items + ').'});
    });
  }

  // ─── Кнопки сторінки ───
  root.addEventListener('click', function (event) {
    var target = event.target.closest ? event.target.closest('.m-addl') : null;
    if (!target) return;
    if (inflight) { notify('Зачекай, бот ще відповідає.'); return; }
    var source = target.dataset.play ? {play: Number(target.dataset.play)} :
      target.dataset.token ? {token: target.dataset.token} : null;
    if (source) addDialog(source, target.dataset.title || '');
  });
  var newButton = document.getElementById('m-list-new');
  if (newButton) newButton.addEventListener('click', newListDialog);
  var importButton = document.getElementById('m-list-import');
  if (importButton) importButton.addEventListener('click', importDialog);

  var nowBox = document.getElementById('m-now');
  var acts = document.getElementById('m-now-acts');
  if (nowBox && acts) {
    var sync = function () { acts.hidden = !nowBox.classList.contains('is-playing'); };
    if (window.MutationObserver) new MutationObserver(sync).observe(nowBox, {attributes: true, attributeFilter: ['class']});
    sync();
    document.getElementById('m-now-add').addEventListener('click', function () {
      if (inflight) { notify('Зачекай, бот ще відповідає.'); return; }
      var current = document.getElementById('m-now-title');
      addDialog({now: true}, current ? current.textContent : '');
    });
    document.getElementById('m-now-save').addEventListener('click', function () {
      if (inflight) { notify('Зачекай, бот ще відповідає.'); return; }
      if (state.mine.length >= state.limits.lists) { notify(limitText()); return; }
      saveQueueDialog();
    });
  }

  function revealPlus() {
    var plus = root.querySelectorAll('.m-addl[hidden]');
    for (var i = 0; i < plus.length; i++) plus[i].hidden = false;
  }
  revealPlus();
  if (window.MutationObserver) new MutationObserver(revealPlus).observe(root, {childList: true, subtree: true});
  load();
}());
