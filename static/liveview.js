(function () {
  'use strict';
  var root = document.getElementById('overview-live');
  if (!root) return;
  var tabs = root.querySelector('.ov-tabs');
  var buttons = tabs.querySelectorAll('button');
  var more = root.querySelector('.ov-more');
  var selected = 'all', expanded = false, limit = 6;

  function paint() {
    var rows = root.querySelectorAll('.ov-events li'), count = 0;
    for (var i = 0; i < rows.length; i++) {
      var match = selected === 'all' || rows[i].getAttribute('data-kind') === selected;
      if (match) count++;
      rows[i].hidden = !match || (!expanded && count > limit);
      rows[i].className = rows[i].className.replace(' ov-last', '');
    }
    for (var j = rows.length - 1; j >= 0; j--) {          // лінія стрічки кінчається на останній видимій події
      if (!rows[j].hidden) { rows[j].className += ' ov-last'; break; }
    }
    root.querySelector('.ov-feed .ov-empty').hidden = count > 0;
    if (count <= limit && document.activeElement === more) {
      tabs.querySelector('[aria-pressed="true"]').focus();
    }
    more.hidden = count <= limit;
    more.setAttribute('aria-expanded', String(expanded));
    more.textContent = expanded ? 'Згорнути' : 'Показати ще';
  }

  function filter() {
    selected = this.getAttribute('data-kind');
    expanded = false;
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].setAttribute('aria-pressed', String(buttons[i] === this));
    }
    paint();
  }
  for (var i = 0; i < buttons.length; i++) buttons[i].addEventListener('click', filter);
  tabs.hidden = false;
  more.addEventListener('click', function () {
    expanded = !expanded;
    paint();
  });
  paint();

  // Keep the controls, open details and current keyboard target in the DOM.
  function update(html) {
    var next = new DOMParser().parseFromString(html, 'text/html').getElementById('overview-live');
    if (!next) return;
    ['.ov-head p', '.ov-head small', '.ov-online h2 span', '.ov-channels', '.ov-events'].forEach(function (selector) {
      var old = root.querySelector(selector), fresh = next.querySelector(selector);
      if (!old.contains(document.activeElement) && fresh) old.replaceWith(fresh);
    });
    var memory = root.querySelector('.ov-memory'), fresh = next.querySelector('.ov-memory');
    if (!memory && fresh) root.querySelector('.ov-side').appendChild(fresh);
    if (memory && !memory.contains(document.activeElement) && !memory.querySelector('details').open) {
      if (fresh) memory.replaceWith(fresh);
      else memory.remove();
    }
    paint();
  }

  function schedule() { window.setTimeout(refresh, 60000); }
  function refresh() {
    if (document.hidden) return schedule();
    fetch('/overview/live', {credentials: 'same-origin', cache: 'no-store', redirect: 'error'})
      .then(function (res) { if (res.ok) return res.text(); })
      .then(function (html) { if (html) update(html); })
      .then(schedule, schedule);
  }
  if (window.fetch && root.replaceWith) schedule();
}());
