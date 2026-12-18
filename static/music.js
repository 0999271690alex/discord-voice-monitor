(function () {
  'use strict';
  var root = document.querySelector('.music[data-csrf]');
  if (!root || !root.dataset.csrf || !window.fetch) return;
  var feed = root.querySelector('.m-feed');
  var notice = document.getElementById('m-notice');
  var timer;

  function notify(message) {
    clearTimeout(timer);
    notice.textContent = message;
    timer = setTimeout(function () { notice.textContent = ''; }, 5000);
  }

  var busy = false;
  function lock(value) {
    busy = value;
    var buttons = root.querySelectorAll('.m-play');
    for (var j = 0; j < buttons.length; j++) buttons[j].disabled = value;
  }

  function play(button) {
    var id = button.dataset.id;
    if (!button.hasAttribute('data-personal')) id = Number(id);
    lock(true);
    var started = Date.now();
    button.textContent = '…';
    function finish(message) {
      notify(message);
      setTimeout(function () {
        lock(false);
        button.textContent = '▶';
      }, Math.max(0, 3100 - (Date.now() - started)));
    }
    fetch('/music/play', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({id: id, csrf: root.dataset.csrf})
    }).then(function (response) {
      return response.json();
    }).then(function (result) {
      finish(result.text || 'Перевір чергу в Діскорді.');
    }).catch(function () {
      finish('Немає відповіді. Перевір чергу в Діскорді.');
    });
  }

  function add(parent, tag, cls, text) {
    var node = document.createElement(tag);
    node.className = cls;
    if (text) node.textContent = text;
    parent.appendChild(node);
    return node;
  }

  function showSections(data) {
    var sections = (data.sections || []).filter(function (section) {
      return section.tracks && section.tracks.length;
    });
    feed.textContent = '';
    if (!sections.length) {
      feed.textContent = data.text || 'Поки немає добірок.';
      return;
    }
    var picks = add(feed, 'div', 'm-picks');
    var panel = add(feed, 'div', 'm-panel');
    panel.id = 'm-tracks';
    panel.hidden = true;
    sections.forEach(function (section) {
      var pick = add(picks, 'button', 'm-pick');
      pick.type = 'button';
      add(pick, 'span', 'm-cover').setAttribute('aria-hidden', 'true');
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
          var label = add(row, 'div', 'm-title', track.title);
          add(label, 'small', '', track.artist);
          var button = add(row, 'button', 'm-play', '▶');
          button.type = 'button';
          button.disabled = busy;
          button.dataset.personal = '1';
          button.dataset.id = track.id;
          button.title = 'Увімкнути в Діскорді';
          button.setAttribute('aria-label', button.title + ': ' + track.title);
        });
      });
    });
  }

  root.addEventListener('click', function (event) {
    if (event.target.classList.contains('m-play') && !event.target.disabled) play(event.target);
  });
  var controls = root.querySelectorAll('.m-play, .m-hint');
  for (var i = 0; i < controls.length; i++) controls[i].hidden = false;
  if (feed) {
    feed.parentNode.hidden = false;
    fetch('/music/recommendations', {cache: 'no-store'}).then(function (response) {
      return response.json();
    }).then(showSections).catch(function () {
      feed.textContent = 'Не вдалося завантажити добірки. Спробуй оновити сторінку пізніше.';
    });
  }
}());
