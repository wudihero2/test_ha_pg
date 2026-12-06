// Credentials stay in this form only until the transfer finishes; never use browser storage.
(function () {
  var root = document.getElementById("database-s3");
  if (!root) return;
  var forms = root.querySelectorAll("[data-s3-form]");

  function clearCredentials(form) {
    form.querySelectorAll("[data-s3-credential]").forEach(function (field) { field.value = ""; });
  }
  function clearAll() { forms.forEach(clearCredentials); }
  window.addEventListener("pagehide", clearAll);
  window.addEventListener("pageshow", clearAll);

  forms.forEach(function (form) {
    var fieldset = form.querySelector("fieldset");
    var message = form.querySelector("[data-s3-message]");
    var select = form.elements.object_key;
    var listing = form.querySelector("[data-s3-list]");
    var inFlight = false;
    var truncated = false;
    var dialog = form.closest('[data-form-dialog]');
    if (dialog) {
      dialog.addEventListener('hide.bs.modal', function (event) {
        if (inFlight) event.preventDefault();
      });
      dialog.addEventListener('hidden.bs.modal', function () {
        clearCredentials(form);
        resetList();
        message.hidden = true;
      });
    }

    function show(text, kind) {
      message.textContent = text;
      message.className = "alert alert-" + kind + " mt-3 mb-0 text-break";
      message.hidden = false;
    }
    function resetList() {
      if (!select) return;
      select.replaceChildren(new Option(root.dataset.choose, ""));
      form.elements.etag.value = "";
      form.elements.confirm.checked = false;
    }
    form.querySelectorAll("[data-s3-location]").forEach(function (field) {
      field.addEventListener("input", resetList);
    });
    if (select) select.addEventListener("change", function () {
      form.elements.etag.value = select.selectedOptions[0].dataset.etag || "";
      form.elements.confirm.checked = false;
      if (!truncated) message.hidden = !!select.value;
    });

    async function send(listOnly) {
      if (inFlight || fieldset.disabled) return;
      var payload = new URLSearchParams(new FormData(form));
      if (listOnly) resetList();
      else clearCredentials(form);
      inFlight = true;
      fieldset.disabled = true;
      show(root.dataset.wait, "info");
      try {
        var response = await fetch(listOnly ? "/database/minio/list" : form.action, {
          method: "POST", body: payload, credentials: "same-origin", cache: "no-store"
        });
        payload.delete("access_key");
        payload.delete("secret_key");
        payload.delete("session_token");
        if (response.redirected) { clearAll(); window.location.assign(response.url); return; }
        if (!(response.headers.get("Content-Type") || "").includes("application/json")) {
          throw new Error(root.dataset.failed);
        }
        var data = await response.json();
        if (!response.ok) throw new Error(data.error || root.dataset.failed);
        if (data.redirect) { clearAll(); window.location.assign(data.redirect); return; }
        if (listOnly) {
          truncated = data.truncated;
          data.files.forEach(function (file) {
            var date = file.modified ? new Date(file.modified).toLocaleString() : "";
            var option = new Option(file.key + " · " + (file.size / 1024).toFixed(1) + " KiB · " + date, file.key);
            option.dataset.etag = file.etag;
            select.add(option);
          });
          if (!data.files.length) show(data.truncated ? root.dataset.truncated : root.dataset.empty, "warning");
          else show(data.truncated ? root.dataset.truncated : root.dataset.choose, "info");
        } else {
          show(data.message + " " + data.location, "success");
        }
      } catch (error) {
        clearCredentials(form);
        show(error.message || root.dataset.failed, "danger");
      } finally {
        payload.delete("access_key");
        payload.delete("secret_key");
        payload.delete("session_token");
        inFlight = false;
        fieldset.disabled = false;
      }
    }

    if (listing) listing.addEventListener("click", function () {
      var fields = form.querySelectorAll("[data-s3-credential], [name=bucket], [name=prefix]");
      for (var field of fields) { if (!field.reportValidity()) return; }
      send(true);
    });
    form.addEventListener("submit", function (event) {
      event.preventDefault();
      if (form.reportValidity()) send(false);
    });
  });
})();
