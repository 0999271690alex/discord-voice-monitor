/* Меню «Ще ▾»: закривається кліком поза ним або Esc. */
(function () {
  'use strict';
  var d = document.querySelector('.nav .more');
  if (!d) return;
  document.addEventListener('click', function (e) { if (d.open && !d.contains(e.target)) d.open = false; });
  document.addEventListener('keydown', function (e) {
    if (e.key === 'Escape' && d.open) { d.open = false; d.querySelector('summary').focus(); }
  });
})();
