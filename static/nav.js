/* Розкривні пункти меню («🎮 Ігри ▾», «Ще ▾»): одночасно відкритий лише один;
   закриваються кліком поза меню або Esc. */
(function () {
  'use strict';
  var all = Array.prototype.slice.call(document.querySelectorAll('.nav .more'));
  if (!all.length) return;
  all.forEach(function (d) {
    d.addEventListener('toggle', function () {
      if (!d.open) return;
      all.forEach(function (o) { if (o !== d) o.open = false; });
      var m = d.querySelector('.more-menu'), vw = document.documentElement.clientWidth;
      m.style.left = '0'; m.style.right = 'auto';             // спершу — від лівого краю пункту
      var r = m.getBoundingClientRect();
      if (r.right > vw - 8) { m.style.left = 'auto'; m.style.right = '0'; }
      r = m.getBoundingClientRect();
      if (r.left < 8) { m.style.left = (8 - d.getBoundingClientRect().left) + 'px'; m.style.right = 'auto'; }
    });
  });
  document.addEventListener('click', function (e) {
    all.forEach(function (d) { if (d.open && !d.contains(e.target)) d.open = false; });
  });
  document.addEventListener('keydown', function (e) {
    if (e.key !== 'Escape') return;
    all.forEach(function (d) { if (d.open) { d.open = false; d.querySelector('summary').focus(); } });
  });
})();
