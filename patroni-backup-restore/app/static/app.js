// No inline scripts (the Content-Security-Policy forbids them): behaviour hangs off data- attributes.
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
    confirmInput.value = "";
    go.disabled = true;
    bootstrap.Modal.getOrCreateInstance(modalEl).show();
  });
  modalEl.addEventListener("shown.bs.modal", function () { confirmInput.focus(); });
  confirmInput.addEventListener("input", function () {
    go.disabled = confirmInput.value.trim() !== confirmInput.getAttribute("data-expect");
  });
  document.getElementById("target_time").addEventListener("input", function (e) { e.target.classList.remove("is-invalid"); });
  form.addEventListener("submit", function () { go.disabled = true; });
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
