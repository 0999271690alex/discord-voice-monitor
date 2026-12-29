(function () {
  'use strict';
  var dialog = document.getElementById('tour-picture');
  if (!dialog || !dialog.showModal) return;
  var image = dialog.querySelector('img');
  document.querySelector('.tour').addEventListener('click', function (event) {
    var link = event.target.closest('a.tour-zoom');
    if (!link || event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    image.src = link.href;
    image.alt = link.querySelector('img').alt;
    dialog.showModal();
    dialog.scrollTop = dialog.scrollLeft = 0;
  });
  dialog.addEventListener('click', function () { dialog.close(); });
}());
