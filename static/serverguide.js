(function () {
  'use strict';
  var guide = document.querySelector('.sg');
  if (!guide) return;
  var query = guide.querySelector('input');
  var nav = guide.querySelector('nav');
  var links = nav.querySelectorAll('a');
  var panels = guide.querySelectorAll('section');
  var status = guide.querySelector('[role="status"]');

  function matches(node, term) {
    return node.textContent.toLowerCase().indexOf(term) !== -1;
  }

  function show() {
    var term = query.value.trim().toLowerCase();
    var active = 0;
    var count = 0;
    var i, j;
    for (i = 0; i < links.length; i++) {
      if (links[i].hash === location.hash) active = i;
      links[i].removeAttribute('aria-current');
    }
    if (!term) {
      links[active].setAttribute('aria-current', 'location');
      nav.scrollLeft = links[active].offsetLeft - 6;
    }
    for (i = 0; i < panels.length; i++) {
      var panel = panels[i];
      var flow = panel.querySelector('.sg-flow');
      var faq = panel.querySelectorAll('details');
      var fullTopic = !term || matches(links[i], term);
      flow.hidden = !fullTopic && !matches(flow, term);
      var found = false;
      for (j = 0; j < faq.length; j++) {
        faq[j].hidden = !fullTopic && !matches(faq[j], term);
        if (!faq[j].hidden) found = true;
        faq[j].open = term ? !faq[j].hidden : j === 0;
      }
      panel.querySelector('.sg-sheet h2').hidden = !found;
      panel.hidden = term ? flow.hidden && !found : i !== active;
      if (!panel.hidden) count++;
    }
    status.textContent = !term ? '' : count ? 'Знайдено розділів — ' + count :
      'Збігів немає. Спробуй «голосовий», «роль» або «плейлист».';
  }

  function changeTopic() {
    query.value = '';
    show();
    window.scrollTo(0, 0);
  }
  nav.addEventListener('click', function (event) {
    var link = event.target.closest('a');
    if (link && link.hash === location.hash && !event.ctrlKey && !event.metaKey && !event.shiftKey) {
      event.preventDefault();
      changeTopic();
    }
  });
  window.addEventListener('hashchange', changeTopic);
  query.addEventListener('input', show);
  query.hidden = false;
  guide.classList.add('sg-tabs');
  show();
})();
