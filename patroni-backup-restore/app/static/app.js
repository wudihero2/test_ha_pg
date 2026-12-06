// No inline scripts (the Content-Security-Policy forbids them): behaviour hangs off data- attributes.
// Shared dialogs keep secondary forms out of the main page.
var recordDetail = document.getElementById('record-detail');
if (recordDetail) {
  recordDetail.addEventListener('show.bs.modal', function (event) {
    var button = event.relatedTarget;
    var source = button && document.getElementById(button.dataset.detailSource);
    if (!source) { event.preventDefault(); return; }
    var text = source.content.textContent;
    if (button.hasAttribute('data-detail-json')) {
      try { text = JSON.stringify(JSON.parse(text), null, 2); } catch (_) { /* Keep plain text readable. */ }
    }
    recordDetail.querySelector('.modal-title').textContent = button.dataset.detailTitle;
    recordDetail.querySelector('[data-detail-text]').textContent = text;
  });
  recordDetail.addEventListener('hidden.bs.modal', function () {
    recordDetail.querySelector('[data-detail-text]').textContent = '';
  });
}
document.querySelectorAll('[data-form-dialog]').forEach(function (dialog) {
  dialog.addEventListener('shown.bs.modal', function () {
    var input = dialog.querySelector('input:not([type=hidden]):not(:disabled), select:not(:disabled), textarea:not(:disabled)');
    if (input) input.focus();
  });
  dialog.addEventListener('hidden.bs.modal', function () {
    dialog.querySelectorAll('input[type=password], input[type=file], [data-sensitive], [data-expect]').forEach(function (input) {
      input.value = '';
      input.dispatchEvent(new Event('input', { bubbles: true }));
    });
    dialog.querySelectorAll('input[type=checkbox][name=confirm]').forEach(function (input) { input.checked = false; });
  });
  if (dialog.hasAttribute('data-open-dialog')) bootstrap.Modal.getOrCreateInstance(dialog).show();
});
document.querySelectorAll('[data-membership-preview]').forEach(function (preview) {
  var form = preview.closest('form');
  function update() {
    var role = form.elements.role.value, member = form.elements.member.value;
    preview.textContent = role && member
      ? preview.dataset[form.elements.mode.value].replace(/\{(role|member)\}/g, function (_, key) { return key === 'role' ? role : member; })
      : preview.dataset.empty;
  }
  form.addEventListener('change', update);
  update();
});
document.addEventListener("change", function (e) {
  if (e.target.hasAttribute("data-autosubmit")) e.target.form.submit();
});
document.querySelectorAll('[data-bs-toggle="tooltip"]').forEach(function (el) {
  new bootstrap.Tooltip(el);
});

// ── restore form ──────────────────────────────────────────────────────
(function () {
  var form = document.getElementById("restore-form");
  if (!form) return;
  var i18n = document.getElementById("i18n").dataset;

  function ttype() {
    var r = form.querySelector("[data-target-type]:checked");
    return r ? r.value : "time";
  }
  function sync() {
    var k = ttype();
    form.querySelectorAll("[data-show-for]").forEach(function (row) {
      row.hidden = row.getAttribute("data-show-for") !== k;
    });
  }
  form.addEventListener("change", function (e) {
    if (e.target.hasAttribute("data-target-type")) sync();
  });
  sync();

  var modalEl = document.getElementById("confirm-modal");
  var confirmInput = document.getElementById("confirm");
  var go = document.getElementById("confirm-go");
  form.querySelector("[data-open-confirm]").addEventListener("click", function () {
    var k = ttype(), target;
    if (k === "time") {
      var v = document.getElementById("target_time").value;
      if (!v) { document.getElementById("target_time").focus(); document.getElementById("target_time").classList.add("is-invalid"); return; }
      target = v.replace("T", " ");
    } else if (k === "immediate") {
      var sel = document.getElementById("backup_set");
      target = i18n.backup + " " + (sel.value || "—");
    } else {
      target = i18n.latest;
    }
    document.getElementById("sum-target").textContent = target;
    document.getElementById("sum-node").textContent = document.getElementById("node").value;
    document.getElementById("sum-keep").textContent = document.getElementById("keep_old").checked ? i18n.yes : i18n.no;
    var reason = document.getElementById("reason");
    if (reason.value.trim().length < 5) { reason.classList.add("is-invalid"); reason.focus(); return; }
    document.getElementById("sum-reason").textContent = reason.value.trim();
    var em = document.getElementById("emergency");
    var emergency = !!em && (em.type === "hidden" || em.checked);
    document.getElementById("sum-mode-request").hidden = emergency;
    document.getElementById("sum-mode-emergency").hidden = !emergency;
    go.textContent = go.getAttribute(emergency ? "data-label-emergency" : "data-label-request");
    confirmInput.value = "";
    go.disabled = true;
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
  });
  modalEl.addEventListener("shown.bs.modal", function () { confirmInput.focus(); });
  confirmInput.addEventListener("input", function () {
    go.disabled = confirmInput.value.trim() !== confirmInput.getAttribute("data-expect");
  });
  document.getElementById("target_time").addEventListener("input", function (e) { e.target.classList.remove("is-invalid"); });
  document.getElementById("reason").addEventListener("input", function (e) { e.target.classList.remove("is-invalid"); });
  form.addEventListener("submit", function () { go.disabled = true; });
})();

// ── type-the-name confirmations outside the restore modal (approve) ────
document.querySelectorAll("input[data-expect][data-enables]").forEach(function (inp) {
  var btn = document.getElementById(inp.getAttribute("data-enables"));
  inp.addEventListener("input", function () { btn.disabled = inp.value.trim() !== inp.getAttribute("data-expect"); });
});
// ── buttons that ask first (no inline onclick under the CSP) ───────────
document.addEventListener("submit", function (e) {
  var msg = e.target.getAttribute("data-confirm");
  if (msg && !window.confirm(msg)) e.preventDefault();
});
// ── a pending request: reload when someone approves / rejects it ──────
(function () {
  var root = document.getElementById("job");
  if (!root || root.getAttribute("data-status") !== "pending") return;
  var id = root.getAttribute("data-job");
  function check() {
    fetch("/api/jobs/" + id + "?after=999999999", { credentials: "same-origin" })
      .then(function (r) { return r.json(); })
      .then(function (d) { if (d.status !== "pending") location.reload(); else setTimeout(check, 8000); })
      .catch(function () { setTimeout(check, 15000); });
  }
  setTimeout(check, 8000);
})();

// ── job progress: poll the job API while it runs ──────────────────────
(function () {
  var root = document.getElementById("job");
  if (!root || root.getAttribute("data-status") !== "running") return;
  var id = root.getAttribute("data-job");
  var last = parseInt(root.getAttribute("data-last"), 10) || 0;
  var logEl = document.getElementById("log");

  function cls(line) {
    if (line.indexOf("ERROR") === 0 || line.indexOf("ROLLBACK") === 0) return " cc-log-err";
    if (line.indexOf("WARNING") === 0) return " cc-log-warn";
    if (line.indexOf("──") === 0) return " cc-log-step";
    return "";
  }
  function stepHtml(li, s) {
    li.className = "cc-step cc-step-" + s.status;
    li.querySelector(".cc-step-st").textContent = s.status_label;
    li.querySelector(".cc-step-time").textContent = s.finished || s.started || "";
    li.querySelector(".cc-step-note").textContent = s.note || "";
  }
  function addStep(s) {
    var li = document.createElement("li");
    li.setAttribute("data-key", s.key);
    li.innerHTML = '<span class="cc-step-dot"></span><div class="cc-step-body"><div class="cc-step-title"></div>' +
      '<div class="cc-step-meta"><span class="cc-step-st"></span><span class="cc-step-time"></span></div><div class="cc-step-note"></div></div>';
    li.querySelector(".cc-step-title").textContent = s.label;
    document.getElementById("steps").appendChild(li);
    return li;
  }

  function poll() {
    fetch("/api/jobs/" + id + "?after=" + last, { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error(r.status); return r.json(); })
      .then(function (d) {
        var stick = logEl.scrollTop + logEl.clientHeight >= logEl.scrollHeight - 20;
        d.log.forEach(function (l) {
          var span = document.createElement("span");
          span.className = "cc-log-line" + cls(l.line);
          var ts = document.createElement("span");
          ts.className = "cc-log-ts";
          ts.textContent = (l.at || "").slice(11);
          span.appendChild(ts);
          span.appendChild(document.createTextNode(l.line));
          logEl.appendChild(span);
          last = l.seq;
        });
        if (stick && d.log.length) logEl.scrollTop = logEl.scrollHeight;
        d.steps.forEach(function (s) {
          var li = document.querySelector('#steps [data-key="' + s.key + '"]') || addStep(s);
          stepHtml(li, s);
        });
        var st = document.querySelector("#job-status .cc-jst");
        st.className = "cc-jst cc-jst-" + d.status;
        st.textContent = d.status_label;
        if (d.status !== "running") {
          document.getElementById("job-live").hidden = true;
          document.getElementById("job-finished").textContent = d.finished_at || "—";
          var msg = document.getElementById("job-message");
          msg.className = "alert py-2 mb-0 mt-3 " + (d.status === "succeeded" ? "alert-success" : (d.status === "warning" ? "alert-warning" : "alert-danger"));
          msg.textContent = d.message || d.status_label;
          msg.hidden = false;
          return;
        }
        setTimeout(poll, 1500);
      })
      .catch(function () { setTimeout(poll, 4000); });
  }
  logEl.scrollTop = logEl.scrollHeight;
  setTimeout(poll, 1000);
})();


// Move dropdowns outside scrollable tables so their forms are never clipped.
document.querySelectorAll('.cc-funnel').forEach(function (button) {
  var menu = button.nextElementSibling;
  var home = menu.parentNode;
  var dropdown = new bootstrap.Dropdown(button, {
    autoClose: 'outside',
    popperConfig: function (config) {
      return Object.assign({}, config, {strategy: 'fixed'});
    }
  });
  button.addEventListener('show.bs.dropdown', function () { document.body.appendChild(menu); });
  button.addEventListener('hidden.bs.dropdown', function () { home.appendChild(menu); });
  menu.addEventListener('keydown', function (event) {
    if (event.key === 'Escape') {
      event.preventDefault();
      event.stopPropagation();
      dropdown.hide();
      button.focus();
    }
  });
});

// Passwords must not survive history navigation or a page cache restore.
['pagehide', 'pageshow'].forEach(function (event) {
  window.addEventListener(event, function () {
    document.querySelectorAll('[data-sensitive]').forEach(function (input) { input.value = ''; });
  });
});
