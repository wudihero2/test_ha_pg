// PostgreSQL management: role privileges dialog, schema access dialog, live SQL previews.
(function () {
  'use strict';

  // ── role privileges: fetched when the dialog opens ─────────────────
  var roleDialog = document.getElementById('pg-role-privileges');
  if (roleDialog) {
    var roleBox = roleDialog.querySelector('[data-role-privileges]');
    var roleController;
    roleDialog.addEventListener('show.bs.modal', async function (event) {
      var trigger = event.relatedTarget;
      if (!trigger || !trigger.dataset.roleUrl) return;
      if (roleController) roleController.abort();
      var current = roleController = new AbortController();
      roleDialog.querySelector('.modal-title').textContent = trigger.textContent.trim() + ' · ' + trigger.dataset.roleName;
      roleBox.setAttribute('aria-busy', 'true');
      roleBox.textContent = roleBox.dataset.loading;
      try {
        var response = await fetch(trigger.dataset.roleUrl, { credentials: 'same-origin', signal: current.signal, cache: 'no-store' });
        if (!response.ok) throw new Error('failed');
        var doc = new DOMParser().parseFromString(await response.text(), 'text/html');
        var content = doc.querySelector('[data-role-privileges-content]');
        if (!content) throw new Error('failed');
        if (current === roleController) roleBox.replaceChildren(document.importNode(content, true));
      } catch (failure) {
        if (failure.name === 'AbortError' || current !== roleController) return;
        var alert = document.createElement('div');
        alert.className = 'alert alert-danger py-2';
        alert.setAttribute('role', 'alert');
        alert.textContent = roleBox.dataset.failed;
        roleBox.replaceChildren(alert);
      } finally {
        if (current === roleController) roleBox.removeAttribute('aria-busy');
      }
    });
    roleDialog.addEventListener('hidden.bs.modal', function () {
      if (roleController) roleController.abort();
      roleBox.replaceChildren();
    });
  }

  // ── live SQL preview for any dialog form that has one ──────────────
  var SKIP = ['password', 'reason', 'ticket'];
  document.querySelectorAll('[data-pg-preview]').forEach(function (pre) {
    var form = pre.closest('form');
    var timer, controller;
    function show(text, failed) {
      pre.textContent = text;
      pre.classList.toggle('cc-sql-preview-error', !!failed);
    }
    async function refresh() {
      if (controller) controller.abort();
      var current = controller = new AbortController();
      var body = new FormData(form);
      SKIP.forEach(function (k) { body.delete(k); });
      try {
        var response = await fetch(pre.dataset.pgPreview, { method: 'POST', body: body, credentials: 'same-origin', signal: current.signal });
        var data = await response.json();
        if (current !== controller) return;
        if (data.sql) show(data.sql, false);
        else show(pre.dataset.empty + (data.error ? '\n' + data.error : ''), true);
      } catch (failure) {
        if (failure.name !== 'AbortError' && current === controller) show(pre.dataset.empty, true);
      }
    }
    function schedule(event) {
      if (event && event.target && SKIP.indexOf(event.target.name) >= 0) return;
      clearTimeout(timer);
      timer = setTimeout(refresh, 300);
    }
    form.addEventListener('change', schedule);
    form.addEventListener('input', schedule);
    form.addEventListener('pg:refresh', function () { schedule(); });
    var dialog = form.closest('.modal');
    dialog.addEventListener('shown.bs.modal', function () { schedule(); });
    dialog.addEventListener('hidden.bs.modal', function () {
      clearTimeout(timer);
      if (controller) controller.abort();
      show(pre.dataset.empty, false);
    });
  });

  // ── schema access: role preset, schemas of the chosen database ─────
  var access = document.getElementById('pg-access');
  if (!access) return;
  var form = access.querySelector('form');
  var database = form.querySelector('[data-access-database]');
  var box = form.querySelector('[data-access-schemas]');
  var selected = [];
  try { selected = JSON.parse(box.dataset.selected || '[]'); } catch (_) { selected = []; }
  var schemaController;

  function note(text, isError) {
    var el = document.createElement('span');
    el.className = isError ? 'text-danger' : 'cc-help';
    el.textContent = text;
    box.replaceChildren(el);
  }
  async function loadSchemas() {
    if (schemaController) schemaController.abort();
    if (!database.value) { note(box.dataset.empty); return; }
    var current = schemaController = new AbortController();
    note(box.dataset.loading);
    try {
      var url = new URL(database.dataset.schemaUrl, location.origin);
      url.searchParams.set('database', database.value);
      var response = await fetch(url, { credentials: 'same-origin', signal: current.signal, cache: 'no-store' });
      var data = await response.json();
      if (!response.ok || !Array.isArray(data.schemas)) throw new Error('failed');
      if (current !== schemaController) return;
      var labels = data.schemas.map(function (name) {
        var label = document.createElement('label');
        label.className = 'form-check';
        var input = document.createElement('input');
        input.type = 'checkbox'; input.className = 'form-check-input'; input.name = 'schema'; input.value = name;
        input.checked = selected.indexOf(name) >= 0;
        var text = document.createElement('span');
        text.className = 'form-check-label';
        var strong = document.createElement('span');
        strong.className = 'cc-mono'; strong.textContent = name;
        var owner = document.createElement('span');
        owner.className = 'cc-help ms-2'; owner.textContent = box.dataset.owner + ' ' + (data.owners || {})[name];
        text.append(strong, owner);
        label.append(input, text);
        return label;
      });
      if (labels.length) box.replaceChildren.apply(box, labels); else note(box.dataset.empty);
      form.dispatchEvent(new Event('pg:refresh'));
    } catch (failure) {
      if (failure.name !== 'AbortError' && current === schemaController) note(box.dataset.failed, true);
    }
  }
  database.addEventListener('change', function () { selected = []; loadSchemas(); });
  access.addEventListener('show.bs.modal', function (event) {
    var trigger = event.relatedTarget;
    if (!trigger) return;  // reopened after a server error: keep what was posted
    form.reset();
    selected = [];
    if (trigger.dataset.pgRole) form.elements.role.value = trigger.dataset.pgRole;
    loadSchemas();
  });
  if (database.value) loadSchemas();
})();
