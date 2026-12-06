// Adapted from cdc-console's page tour: explain visible controls without activating them.
(function () {
  var start = document.querySelector('[data-tour-start]');
  if (!start) return;
  var ui = null, list = [], index = 0, frame = null, previousInert = [], origin;

  function visible(target) {
    var style = getComputedStyle(target);
    return target.getClientRects().length && style.visibility !== 'hidden' && style.display !== 'none';
  }
  function steps() {
    var seen = new Set();
    return Array.from(document.querySelectorAll('[data-tour]')).filter(function (target) {
      var order = target.dataset.tour;
      if (seen.has(order) || !visible(target) || target.closest('.modal, .dropdown-menu') || !target.dataset.tourText) return false;
      seen.add(order);
      return true;
    }).sort(function (a, b) { return Number(a.dataset.tour) - Number(b.dataset.tour); });
  }
  function element(tag, className, parent, text) {
    var node = document.createElement(tag);
    node.className = className;
    if (text) node.textContent = text;
    if (tag === 'button') node.type = 'button';
    parent.appendChild(node);
    return node;
  }
  function place() {
    frame = null;
    if (!ui) return;
    var rect = list[index].getBoundingClientRect(), pad = 5, edge = 8;
    var width = document.documentElement.clientWidth, height = window.innerHeight;
    var left = Math.max(2, rect.left - pad), top = Math.max(2, rect.top - pad);
    var right = Math.min(width - 2, rect.right + pad), bottom = Math.min(height - 2, rect.bottom + pad);
    Object.assign(ui.ring.style, { left: left + 'px', top: top + 'px',
      width: Math.max(0, right - left) + 'px', height: Math.max(0, bottom - top) + 'px' });
    var ph = ui.pop.offsetHeight, pw = ui.pop.offsetWidth;
    var popupTop = rect.bottom + pad + 12;
    if (popupTop + ph > height - edge) popupTop = rect.top - pad - 12 - ph;
    ui.pop.style.top = Math.max(edge, Math.min(popupTop, height - ph - edge)) + 'px';
    ui.pop.style.left = Math.max(edge, Math.min(rect.left, width - pw - edge)) + 'px';
  }
  function schedulePlace() {
    if (frame === null) frame = requestAnimationFrame(place);
  }
  function render() {
    ui.text.textContent = list[index].dataset.tourText;
    ui.count.textContent = (index + 1) + ' / ' + list.length;
    ui.prev.disabled = index === 0;
    ui.next.textContent = index === list.length - 1 ? start.dataset.done : start.dataset.next;
    place();
  }
  function go(next) {
    if (next < 0) return;
    if (next >= list.length) return close();
    index = next;
    list[index].scrollIntoView({ block: 'center', inline: 'nearest', behavior: 'instant' });
    render();
    ui.next.focus({ preventScroll: true });
  }
  function resize() {
    if (!ui) return;
    var current = list[index];
    list = steps();
    if (!list.length) return close();
    var found = list.indexOf(current);
    index = found >= 0 ? found : Math.min(index, list.length - 1);
    render();
  }
  function key(event) {
    if (!ui) return;
    if (!['Escape', 'ArrowRight', 'ArrowLeft', 'Tab'].includes(event.key)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.key === 'Escape') close();
    else if (event.key === 'ArrowRight') go(index + 1);
    else if (event.key === 'ArrowLeft') go(index - 1);
    else {
      var buttons = Array.from(ui.pop.querySelectorAll('button:not(:disabled)'));
      var position = buttons.indexOf(document.activeElement);
      buttons[(position + (event.shiftKey ? -1 : 1) + buttons.length) % buttons.length].focus();
    }
  }
  function close() {
    if (!ui) return;
    if (frame !== null) cancelAnimationFrame(frame);
    frame = null;
    ui.root.remove();
    ui = null;
    previousInert.forEach(function (item) { item.node.inert = item.value; });
    previousInert = [];
    document.removeEventListener('keydown', key, true);
    window.removeEventListener('resize', resize);
    window.removeEventListener('scroll', schedulePlace, true);
    window.scrollTo({ left: origin.x, top: origin.y, behavior: 'instant' });
    start.focus({ preventScroll: true });
  }
  start.hidden = !steps().length;
  start.addEventListener('click', function () {
    if (ui || document.querySelector('.modal.show, .offcanvas.show')) return;
    list = steps();
    if (!list.length) return;
    origin = { x: window.scrollX, y: window.scrollY };
    var root = element('div', 'cc-tour', document.body);
    element('div', 'cc-tour-block', root);
    var ring = element('div', 'cc-tour-ring', root);
    ring.setAttribute('aria-hidden', 'true');
    var pop = element('div', 'cc-tour-pop', root);
    pop.setAttribute('role', 'dialog');
    pop.setAttribute('aria-modal', 'true');
    pop.setAttribute('aria-labelledby', 'cc-tour-title');
    pop.setAttribute('aria-describedby', 'cc-tour-text');
    var head = element('div', 'cc-tour-head', pop);
    element('h2', 'cc-tour-title', head, start.dataset.title).id = 'cc-tour-title';
    var dismiss = element('button', 'btn btn-sm btn-outline-secondary', head, start.dataset.close);
    var text = element('p', 'cc-tour-text', pop);
    text.id = 'cc-tour-text';
    text.setAttribute('aria-live', 'polite');
    var foot = element('div', 'cc-tour-foot', pop);
    var count = element('span', 'cc-tour-count', foot);
    var prev = element('button', 'btn btn-sm btn-outline-secondary', foot, start.dataset.prev);
    var next = element('button', 'btn btn-sm btn-primary', foot);
    ui = { root: root, ring: ring, pop: pop, text: text, count: count, prev: prev, next: next };
    dismiss.addEventListener('click', close);
    prev.addEventListener('click', function () { go(index - 1); });
    next.addEventListener('click', function () { go(index + 1); });
    document.addEventListener('keydown', key, true);
    window.addEventListener('resize', resize);
    window.addEventListener('scroll', schedulePlace, true);
    go(0);
    document.querySelectorAll('.cc-header, .cc-shell').forEach(function (node) {
      previousInert.push({ node: node, value: node.inert });
      node.inert = true;
    });
  });
})();
