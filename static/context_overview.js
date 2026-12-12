// Smith overlay: session Context overview popover (port of the Hermes Desktop
// plugin hermes-context-overview). Adds a "Context" chip next to the composer
// context ring; the popover shows the Gateway's context_breakdown snapshot:
// occupancy + provenance, a full-width 25x4 occupancy grid, category estimates and the
// context-file manifest. Data comes only from GET /api/session/context_breakdown
// (this WebUI owns the data plane); nothing is sent anywhere else.
(function () {
  'use strict';

  var PANEL_ID = 'ctxOverviewPanel';
  var CHIP_ID = 'ctxOverviewChip';
  var REFRESH_MS = 60000;
  // Cheap allow/visibility poll (a few DOM reads). 1200ms made the chip's
  // first appearance lag up to a full tick behind session activation after
  // page load; 300ms keeps it inside the page's own loading window.
  var TICK_MS = 300;

  var state = { open: false, sid: null, timer: null, prevBusy: false, inflight: false, lastError: '' };

  function $(id) { return document.getElementById(id); }
  function num(v) { return (typeof v === 'number' && isFinite(v)) ? v : null; }
  function fmt(v) { var n = num(v); return n === null ? '—' : n.toLocaleString('en-US'); }
  function pct(v) { var n = num(v); return n === null ? '—' : (Math.round(n * 10) / 10).toLocaleString('en-US') + '%'; }

  function el(tag, cls, text) {
    var node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function currentSid() {
    try {
      if (typeof S !== 'undefined' && S && S.session && S.session.session_id) return String(S.session.session_id);
    } catch (_) { /* ui.js not loaded yet */ }
    return null;
  }

  function sessionBusy() {
    try { return !!(typeof S !== 'undefined' && S && S.busy); } catch (_) { return false; }
  }

  // Same settings switch that hides the context ring, plus an active session.
  // The footer stage classes (cf-icons/cf-burger) deliberately do NOT gate the
  // chip here: the chip sits inside .composer-left, so the fit pass already
  // measures a footer that includes it. Hiding it again on the class flipped
  // by that same measurement made the row fit, un-hid it, and re-overflowed —
  // a chip that flickers one tick behind every stage transition on phones.
  // Stage classes changing chip *layout* would also oscillate; the stylesheet
  // keeps the chip footprint constant instead.
  function chipAllowed() {
    if (window._composerControlVisibility && window._composerControlVisibility.hide_composer_context) return false;
    return !!currentSid();
  }

  function ensureChip() {
    if (!document.body) return null;
    var wrap = $('ctxIndicatorWrap');
    var host = wrap && wrap.parentNode ? wrap.parentNode : document.querySelector('.composer-right');
    if (!host) return null;
    var chipWrap = $('ctxOverviewChipWrap');
    if (!chipWrap || chipWrap.parentNode !== host) {
      chipWrap = el('span', 'ctx-overview-wrap');
      chipWrap.id = 'ctxOverviewChipWrap';
      var btn = el('button', 'ctx-overview-chip');
      btn.id = CHIP_ID;
      btn.type = 'button';
      btn.setAttribute('aria-haspopup', 'dialog');
      btn.setAttribute('aria-expanded', 'false');
      btn.title = 'Context overview (gateway breakdown)';
      btn.appendChild(el('span', 'ctx-overview-chip-label', 'CTX'));
      btn.addEventListener('click', function (ev) { ev.preventDefault(); ev.stopPropagation(); toggle(); });
      chipWrap.appendChild(btn);
      host.insertBefore(chipWrap, wrap || host.firstChild);
    }
    return chipWrap;
  }

  function closePanel(refocus) {
    state.open = false;
    state.sid = null;
    if (state.timer) { clearInterval(state.timer); state.timer = null; }
    var p = $(PANEL_ID);
    if (p) p.remove();
    var btn = $(CHIP_ID);
    if (btn) {
      btn.setAttribute('aria-expanded', 'false');
      if (refocus) { try { btn.focus(); } catch (_) {} }
    }
  }

  function occupancyLine(data) {
    var occ = data.occupancy || {};
    var line = el('div', 'ctx-ov-occupancy');
    line.appendChild(el('div', 'ctx-ov-big', fmt(occ.used) + ' / ' + fmt(occ.max) + ' tokens'));
    var meta = el('div', 'ctx-ov-meta');
    var percent = num(occ.percent);
    var right = num(occ.used) !== null && num(occ.max) ? Math.max(0, 100 - percent) : null;
    meta.textContent = (percent === null ? 'occupancy unknown'
      : pct(percent) + ' occupied' + (right !== null ? ' · ' + fmt(occ.free) + ' free' : ''));
    line.appendChild(meta);
    var src = el('div', 'ctx-ov-source', sourceLabel(occ));
    line.appendChild(src);
    if (percent !== null && percent > 100) {
      line.appendChild(el('div', 'ctx-ov-warning', 'Context exceeded the window — the snapshot may lag a running turn.'));
    }
    return line;
  }

  function sourceLabel(occ) {
    var s = String(occ.source || 'unknown');
    var known = {
      provider_usage: 'exact provider measurement',
      provider_usage_plus_delta: 'provider usage plus local delta',
      local_estimate: 'local estimate',
      post_compression_context_tokens_estimate: 'post-compression estimate (persisted)',
      last_prompt_tokens: 'last prompt size (persisted)',
      unknown: 'no occupancy measurement'
    };
    var label = known[s] || s.replace(/_/g, ' ');
    return 'Provenance: ' + label + (occ.estimated ? ' · estimated' : '');
  }

  // Category palette: grid cells and legend dots share it, so the bar reads as
  // the same composition the Estimated composition list describes.
  var CAT_PALETTE = ['#7aa2f7', '#9ece6a', '#e0af68', '#bb9af7', '#f7768e',
                     '#7dcfff', '#db9b6f', '#4dbf9b', '#c77dff', '#89d17a'];
  function catColor(i) { return CAT_PALETTE[i % CAT_PALETTE.length]; }

  function catLabel(c) {
    if (!c || typeof c !== 'object') return 'category';
    return String(c.label !== undefined && c.label !== null ? c.label
      : (c.id !== undefined && c.id !== null ? c.id : 'category'));
  }

  // Cumulative category fractions over the window: the Gateway's categories are
  // its estimate of what fills the window, so the cell at window position p is
  // tinted with the category whose token range covers p.
  function categorySpans(data) {
    var max = num((data.occupancy || {}).max);
    var cats = (Array.isArray(data.categories) ? data.categories : []).filter(function (c) {
      // Keep zero-token categories (span start==end, never matched) so cell
      // colors stay index-aligned with the legend dots.
      return c && typeof c === 'object' && num(c.tokens) !== null && num(c.tokens) >= 0;
    });
    if (!max || !cats.length) return null;
    var spans = [], acc = 0;
    for (var i = 0; i < cats.length; i++) {
      var start = acc / max;
      acc += num(cats[i].tokens);
      spans.push({ start: start, end: Math.min(1, acc / max), label: catLabel(cats[i]), color: catColor(i) });
      if (acc >= max) break;
    }
    return spans;
  }

  function grid(data) {
    var occ = data.occupancy || {};
    var box = el('div', 'ctx-ov-grid');
    box.setAttribute('role', 'img');
    var used = num(occ.used), max = num(occ.max);
    var percent = used !== null && max ? (used / max) * 100 : null;
    var filled = percent === null ? 0 : Math.max(0, Math.min(100, Math.round(percent)));
    box.setAttribute('aria-label', 'Context occupancy grid: ' + filled + ' of 100 blocks used');
    var spans = categorySpans(data);
    for (var i = 0; i < 100; i++) {
      var cell = el('span', 'ctx-ov-cell' + (i < filled ? ' on' : ''));
      if (i < filled && spans) {
        var p = (i + 0.5) / 100;
        for (var s = 0; s < spans.length; s++) {
          if (p >= spans[s].start && p < spans[s].end) {
            cell.style.backgroundColor = spans[s].color;
            cell.title = spans[s].label;
            break;
          }
        }
      }
      box.appendChild(cell);
    }
    return box;
  }

  function categoriesSection(data) {
    var cats = Array.isArray(data.categories) ? data.categories : [];
    if (!cats.length) return null;
    var max = num((data.occupancy || {}).max);
    var sec = el('div', 'ctx-ov-section');
    sec.appendChild(el('div', 'ctx-ov-title', 'Estimated composition'));
    cats.forEach(function (c, idx) {
      if (!c || typeof c !== 'object') return;
      var row = el('div', 'ctx-ov-row');
      var labelWrap = el('span', 'ctx-ov-row-label');
      labelWrap.appendChild(el('span', 'ctx-ov-dot', ''));
      labelWrap.firstChild.style.backgroundColor = catColor(idx);
      labelWrap.appendChild(document.createTextNode(catLabel(c)));
      row.appendChild(labelWrap);
      var tokens = num(c.tokens);
      var tail = fmt(tokens) + ' tok';
      if (tokens !== null && max) tail += ' · ' + Math.round((tokens / max) * 100) + '%';
      row.appendChild(el('span', 'ctx-ov-row-value', tail));
      sec.appendChild(row);
    });
    if (num(data.estimated_total) !== null) {
      sec.appendChild(el('div', 'ctx-ov-total', 'Estimated total: ' + fmt(data.estimated_total) + ' tok'));
    }
    return sec;
  }

  function filesSection(data) {
    var files = Array.isArray(data.context_files) ? data.context_files : [];
    if (!files.length) return null;
    var sec = el('details', 'ctx-ov-section ctx-ov-files');
    var sum = el('summary', 'ctx-ov-title', 'Context files (' + files.length + ')');
    sec.appendChild(sum);
    files.forEach(function (f) {
      if (!f || typeof f !== 'object') return;
      var row = el('div', 'ctx-ov-row');
      var label = f.label || f.path || f.name || f.source || 'file';
      row.appendChild(el('span', 'ctx-ov-row-label', String(label)));
      var bits = [];
      if (num(f.chars) !== null) bits.push(fmt(f.chars) + ' chars');
      if (num(f.tokens) !== null) bits.push('~' + fmt(f.tokens) + ' tok');
      if (f.status) bits.push(String(f.status));
      else if (f.loaded === true) bits.push('loaded');
      else if (f.loaded === false) bits.push('not loaded');
      row.appendChild(el('span', 'ctx-ov-row-value', bits.join(' · ')));
      if (f.path && String(f.path) !== String(label)) row.title = String(f.path);
      sec.appendChild(row);
    });
    sec.appendChild(el('div', 'ctx-ov-note', 'File char/token counts are estimates.'));
    return sec;
  }

  function qualitySection(data) {
    var notes = Array.isArray(data.data_quality) ? data.data_quality.filter(function (s) { return s; }) : [];
    if (state.lastError) notes = [state.lastError].concat(notes);
    if (data.gateway_status && data.data_origin !== 'gateway_rpc') {
      notes = [('Gateway: ' + String(data.gateway_status).replace(/_/g, ' '))].concat(notes);
    }
    if (!notes.length) return null;
    var det = el('details', 'ctx-ov-section ctx-ov-quality');
    det.appendChild(el('summary', 'ctx-ov-title', 'Data quality'));
    notes.forEach(function (n) { det.appendChild(el('div', 'ctx-ov-note', String(n))); });
    return det;
  }

  function render(data) {
    var panel = $(PANEL_ID);
    if (!panel) return;
    panel.textContent = '';
    var head = el('div', 'ctx-ov-head');
    var titleRow = el('div', 'ctx-ov-headline');
    titleRow.appendChild(el('span', 'ctx-ov-title-main', 'Context overview'));
    var model = data.model || (typeof S !== 'undefined' && S && S.session && S.session.model) || '';
    if (model) titleRow.appendChild(el('span', 'ctx-ov-model', model));
    head.appendChild(titleRow);
    var refresh = el('button', 'ctx-ov-refresh', 'Refresh');
    refresh.type = 'button';
    refresh.addEventListener('click', function () { fetchAndRender(state.sid, true); });
    head.appendChild(refresh);
    panel.appendChild(head);

    if (sessionBusy()) {
      panel.appendChild(el('div', 'ctx-ov-busy', 'Turn in progress — latest available snapshot.'));
    }

    var occ = data.occupancy || {};
    if (num(occ.used) === null && num(occ.max) === null) {
      panel.appendChild(el('div', 'ctx-ov-empty', 'No context data for this session yet.'));
    } else {
      panel.appendChild(occupancyLine(data));
      panel.appendChild(grid(data));
    }
    var cats = categoriesSection(data);
    if (cats) panel.appendChild(cats);
    var files = filesSection(data);
    if (files) panel.appendChild(files);
    var quality = qualitySection(data);
    if (quality) panel.appendChild(quality);
    var foot = el('div', 'ctx-ov-foot', (data.data_origin === 'gateway_rpc'
      ? 'Gateway session.context_breakdown' : 'Persisted WebUI usage') + ' · ' + String(data.generated_at || ''));
    panel.appendChild(foot);
  }

  function renderError(message) {
    var panel = $(PANEL_ID);
    if (!panel) return;
    panel.textContent = '';
    panel.appendChild(el('div', 'ctx-ov-headline'));
    panel.appendChild(el('div', 'ctx-ov-warning', message));
    var refresh = el('button', 'ctx-ov-refresh', 'Retry');
    refresh.type = 'button';
    refresh.addEventListener('click', function () { fetchAndRender(state.sid, true); });
    panel.appendChild(refresh);
  }

  function fetchAndRender(sid, manual) {
    if (!sid || state.inflight) return;
    state.inflight = true;
    if (manual) {
      var panel0 = $(PANEL_ID);
      if (panel0) panel0.appendChild(el('div', 'ctx-ov-loading', 'Refreshing…'));
    }
    var url = '/api/session/context_breakdown?session_id=' + encodeURIComponent(sid);
    window.api(url, { method: 'GET', retries: 0, timeoutToast: false }).then(function (data) {
      state.inflight = false;
      state.lastError = '';
      if (!state.open || state.sid !== sid) return;
      render(data || {});
    }).catch(function (err) {
      state.inflight = false;
      state.lastError = String((err && err.message) || 'The context overview request failed.');
      if (!state.open || state.sid !== sid) return;
      if (manual) renderError(state.lastError); else renderError(state.lastError);
    });
  }

  function openPanel() {
    var sid = currentSid();
    if (!sid) return;
    var chipWrap = ensureChip();
    if (!chipWrap) return;
    closePanel(false);
    state.open = true;
    state.sid = sid;
    var panel = el('div', 'ctx-overview-panel');
    panel.id = PANEL_ID;
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-label', 'Context overview');
    panel.appendChild(el('div', 'ctx-ov-loading', 'Loading context overview…'));
    chipWrap.appendChild(panel);
    var btn = $(CHIP_ID);
    if (btn) btn.setAttribute('aria-expanded', 'true');
    state.timer = setInterval(function () {
      if (!state.open) return;
      if (document.hidden) return;
      fetchAndRender(state.sid, false);
    }, REFRESH_MS);
    fetchAndRender(sid, true);
  }

  function toggle() {
    if (state.open) closePanel(true); else openPanel();
  }

  function outsideHandler(ev) {
    if (!state.open) return;
    var t = ev.target;
    var chipWrap = $('ctxOverviewChipWrap');
    if (chipWrap && chipWrap.contains(t)) return;
    closePanel(false);
  }

  function keyHandler(ev) {
    if (state.open && ev.key === 'Escape') { ev.stopPropagation(); closePanel(true); }
  }

  // The composer is static in index.html, but sessions, visibility settings and
  // the mobile burger change at runtime; one cheap tick keeps the chip honest.
  function tick() {
    var allowed = chipAllowed();
    var chip = $(CHIP_ID);
    if (allowed && !chip) chip = ensureChip();
    var wrap = $('ctxOverviewChipWrap');
    if (wrap) wrap.style.display = allowed ? '' : 'none';
    var busy = sessionBusy();
    if (state.open) {
      if (currentSid() !== state.sid) { closePanel(false); }
      else if (state.prevBusy && !busy && !document.hidden) { fetchAndRender(state.sid, false); }
    }
    state.prevBusy = busy;
  }

  function boot() {
    if (!$(CHIP_ID)) ensureChip();
    tick();
    setInterval(tick, TICK_MS);
    document.addEventListener('mousedown', outsideHandler, true);
    document.addEventListener('keydown', keyHandler, true);
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot, { once: true });
  } else {
    boot();
  }
})();
