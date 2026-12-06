// Load account forms only when requested; keep the list URL and its filters.
(function () {
  'use strict';
  var dialog = document.getElementById('account-editor');
  if (!dialog) return;
  var content = dialog.querySelector('[data-account-content]');
  var title = dialog.querySelector('.modal-title');
  var controller, saving = false, generation = 0;

  function focusForm() {
    if (!dialog.classList.contains('show')) return;
    var view = content.querySelector('[data-editor-view]:not([hidden])');
    var first = view && view.querySelector('input:not([type=hidden]), select, button');
    if (first) first.focus();
  }
  function updateTitle() {
    var editor = content.querySelector('[data-account-editor]');
    if (editor) title.textContent = editor.dataset.title;
  }
  function showError() {
    var error = content.querySelector('[data-editor-error]');
    if (!error) {
      error = document.createElement('div');
      error.className = 'alert alert-danger';
      error.setAttribute('role', 'alert');
      error.setAttribute('data-editor-error', '');
      content.prepend(error);
    }
    error.textContent = content.dataset.failure;
  }
  async function request(url, form) {
    if (controller) controller.abort();
    controller = new AbortController();
    var version = ++generation;
    saving = !!form;
    var body = form ? new FormData(form) : null;
    var controls = Array.from(dialog.querySelectorAll('button, input, select')).filter(function (el) { return !el.disabled; });
    if (saving) controls.forEach(function (el) { el.disabled = true; });
    content.setAttribute('aria-busy', 'true');
    try {
      var response = await fetch(url, { method: form ? 'POST' : 'GET', body: body,
        credentials: 'same-origin', signal: controller.signal, cache: 'no-store' });
      if (version !== generation) return;
      if (response.ok && (response.headers.get('content-type') || '').includes('application/json')) {
        var result = await response.json();
        if (!result.saved) throw new Error('Unexpected response');
        if (location.pathname === content.dataset.listUrl) location.reload();
        else location.assign(content.dataset.listUrl);
        return;
      }
      var parsed = new DOMParser().parseFromString(await response.text(), 'text/html');
      if (version !== generation) return;
      var editor = parsed.querySelector('[data-account-editor]');
      if (!editor) throw new Error('Missing account editor');
      content.replaceChildren(editor);
      updateTitle();
      focusForm();
    } catch (error) {
      if (error.name !== 'AbortError' && version === generation) showError();
    } finally {
      if (version === generation) {
        saving = false;
        controls.forEach(function (el) { el.disabled = false; });
        content.removeAttribute('aria-busy');
      }
    }
  }
  dialog.addEventListener('show.bs.modal', function (event) {
    var trigger = event.relatedTarget;
    if (trigger && trigger.dataset.accountUrl) {
      content.textContent = content.dataset.loading;
      request(trigger.dataset.accountUrl);
    } else updateTitle();
  });
  dialog.addEventListener('shown.bs.modal', focusForm);
  dialog.addEventListener('hide.bs.modal', function (event) { if (saving) event.preventDefault(); });
  dialog.addEventListener('hidden.bs.modal', function () {
    generation++;
    if (controller) controller.abort();
    content.replaceChildren();
    content.removeAttribute('aria-busy');
  });
  dialog.addEventListener('submit', function (event) {
    event.preventDefault();
    if (!saving) request(event.target.action, event.target);
  });
  dialog.addEventListener('click', function (event) {
    var button = event.target.closest('[data-editor-show]');
    if (!button) return;
    content.querySelectorAll('[data-editor-view]').forEach(function (view) {
      view.hidden = view.dataset.editorView !== button.dataset.editorShow;
    });
    focusForm();
  });
  updateTitle();
})();
