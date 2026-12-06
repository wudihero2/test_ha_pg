// Object privileges dialog: one object (row button) or several (batch button), chosen inside the dialog.
(function () {
  'use strict';
  var grant = document.getElementById('pg-object-privileges');
  if (!grant) return;
  var form = grant.querySelector('form');
  var count = grant.querySelector('[data-pg-selected-count]');
  function boxes() { return Array.from(form.querySelectorAll('[name=object_id]')); }
  function updateCount() {
    var n = boxes().filter(function (b) { return b.checked; }).length;
    count.textContent = count.dataset.format.replace('{}', n);
  }
  grant.addEventListener('show.bs.modal', function (event) {
    var trigger = event.relatedTarget;
    if (!trigger) return; // Server validation keeps posted fields in the reopened dialog.
    form.reset();
    form.elements.role.value = '';
    form.elements.mode.value = 'grant';
    form.querySelectorAll('[name=privilege]').forEach(function (input) { input.checked = false; });
    boxes().forEach(function (b) { b.checked = b.value === trigger.dataset.pgObjectId; });
    updateCount();
  });
  grant.querySelectorAll('[data-pg-select]').forEach(function (button) {
    button.addEventListener('click', function () {
      var all = button.dataset.pgSelect === 'all';
      boxes().forEach(function (b) { b.checked = all; });
      updateCount();
      form.dispatchEvent(new Event('change'));
    });
  });
  form.addEventListener('change', updateCount);
  updateCount();
})();
