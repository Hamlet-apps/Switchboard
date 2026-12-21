/* The workflow builder: canvas, step picker and node editor.
   The page hands over everything as JSON (#builder-data); this script edits `wf.steps`
   in memory and posts it back on Save, Test and the Running switch. All text that comes
   from data is set with textContent. */
(function () {
  'use strict';

  var data = JSON.parse(document.getElementById('builder-data').textContent);
  var csrf = document.getElementById('csrf').value;
  var wf = data.workflow;
  var samples = data.samples || {};
  var results = {};          // uid -> {status, error, output, ms, real, stopped}
  var editing = null;        // uid of the step open in the editor
  var listening = null;      // {uid, after, timer, ticker, started, until}: a trigger waiting to really fire
  var picker = null;         // {mode: 'trigger' | 'step', at, query, open}
  var dirty = false;
  var busy = false;
  var activeSlot = null;     // the setting that field clicks go into
  var savedRange = null;
  var view = { x: 0, y: 0, zoom: 1 };
  // {{uid.path}} is a field (a chip); anything else between {{ and }} is an expression, which
  // the server works out (expressions.py). Same rules as templating.py.
  var PATH = '([A-Za-z0-9_]+)\\.((?:(?!\\s(?:-|and|or|not)\\s)[^{}()+*/%<>=!?:,"\'\\[\\]|&])+?)';
  var TOKEN = new RegExp('\\{\\{\\s*' + PATH + '\\s*\\}\\}', 'g');
  var PLAIN = new RegExp('^\\s*' + PATH + '\\s*$');
  var EXPR = /\{\{([^{}]+?)\}\}/g;
  // A field inside an expression: a step's uid, then .name, .0 or ["any name"] (not a method).
  var REF = /([A-Za-z0-9_]+)((?:\.(?:[A-Za-z_][A-Za-z0-9_]*|\d+)(?![A-Za-z0-9_]*\s*\()|\["(?:[^"\\]|\\.)*"\])+)/g;

  var $ = function (id) { return document.getElementById(id); };
  var canvas = $('canvas'), flow = $('flow'), pickerEl = $('picker'), veil = $('veil');

  // ---------- helpers ----------
  function h(tag, attrs) {
    var el = document.createElement(tag);
    for (var key in attrs || {}) {
      var value = attrs[key];
      if (value == null || value === false) continue;
      if (key === 'class') el.className = value;
      else if (key === 'text') el.textContent = value;
      else if (key === 'style') el.style.cssText = value;
      else if (key.slice(0, 2) === 'on') el.addEventListener(key.slice(2), value);
      else el.setAttribute(key, value === true ? '' : value);
    }
    for (var i = 2; i < arguments.length; i++) add(el, arguments[i]);
    return el;
  }
  function add(el, child) {
    if (child == null || child === false) return;
    if (Array.isArray(child)) child.forEach(function (c) { add(el, c); });
    else el.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
  }
  function icon(name, cls) { return h('span', { class: 'ms ' + (cls || ''), 'aria-hidden': 'true', text: name }); }
  function tile(t, size) {
    if (t && t.img) return h('img', { class: 'tile logo ' + (size || ''), src: t.img, alt: t.label || '', draggable: 'false' });
    var el = h('span', { class: 'tile ' + (size || '') });
    if (t && t.code) { el.textContent = t.code; el.style.background = t.bg; el.style.color = t.fg; }
    else el.appendChild(icon((t && t.icon) || 'help'));
    return el;
  }
  function uid() { return 's' + Math.random().toString(16).slice(2, 10); }
  function toast(text, bad) { window.sbToast(text, bad); }
  function post(url, body) {
    return fetch(url, {
      method: 'POST', credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', 'X-CSRFToken': csrf },
      body: JSON.stringify(body || {})
    }).then(function (response) {
      return response.json().catch(function () { return { error: 'Switchboard answered ' + response.status + '.' }; });
    }).catch(function () { return { error: "Couldn't reach Switchboard. Check your connection." }; });
  }
  function touch() { dirty = true; renderHead(); }

  // ---------- definitions and sample data ----------
  var BUILTIN = {};
  (data.builtins || []).forEach(function (node) { BUILTIN[node] = 1; });

  function defOf(step) {
    var id = BUILTIN[step.node] ? step.node : step.node + ':' + step.connection + ':' + step.key;
    return data.defs[id] || data.missing[step.uid] || {
      node: step.node, title: step.key || 'Unknown step', desc: 'This step is no longer available.',
      kind: 'Not available', tile: { icon: 'link_off' }, params: [], out: [], missing: true
    };
  }

  // ---------- the step graph ----------
  // Steps are a flat list. Each has `next`, a map from each of its outputs to the uid of the
  // step that output leads to, and `x`/`y`, where it sits on the canvas.
  var MOD = /Mac|iPhone|iPad/.test(navigator.platform || '') ? '⌘' : 'Ctrl';   // the key that goes with C and V
  var W = 360;                 // a node's width, as in the stylesheet
  function ports(step) {
    if (step.node === 'if') return ['true', 'false'];
    if (step.node === 'loop') return ['each', 'done'];
    if (step.node === 'switch') return (step.cases || []).map(function (c) { return c.id; }).concat(['default']);
    if (step.node === 'fail') return [];
    if (branching(step)) {
      var own = (step.choices || []).concat(step.also || []).map(function (c) { return c.id; });
      return errorOutput(step) ? own.concat(['error']) : own;
    }
    return errorOutput(step) ? ['main', 'error'] : ['main'];
  }
  // A building's action with several outputs: the choices the admin wrote (step.choices, its
  // buttons) and the ones its manifest always has (step.also, like "No answer").
  function branching(step) { return step.node === 'action' && !!((step.choices || []).length || (step.also || []).length); }
  function newChoice() { return { id: 'c' + Math.random().toString(16).slice(2, 8), label: '' }; }
  // The manifest says which outputs a branching action always has; keep the step's copy current.
  function syncBranches(step) {
    var branches = defOf(step).branches;
    if (!branches) return;
    step.also = branches.also || [];
    if (branches.param && !(step.choices || []).length) step.choices = [newChoice()];
  }
  // Whether a step goes out of an Error output when it doesn't work, instead of failing the run.
  function errorOutput(step) { return step.on_error === 'branch' && !!defOf(step).can_fail_on; }
  // The output a run left a step by, given what the step gave.
  function portTaken(step, output) {
    if (step.node === 'loop') return 'done';
    if (step.node === 'if' || step.node === 'switch') return output && output.branch;
    if (errorOutput(step) && output && output.branch === 'error') return 'error';
    if (branching(step)) return output && output.branch;
    return 'main';
  }
  function portLabel(step, port) {
    if (port === 'error' && errorOutput(step)) return 'Error';
    if (step.node === 'if') return port === 'true' ? 'True' : 'False';
    if (step.node === 'loop') return port === 'each' ? 'Each item' : 'When done';
    if (branching(step)) {
      var own = (step.choices || []).concat(step.also || []).filter(function (x) { return x.id === port; })[0];
      return own ? (String(own.label || '').replace(EXPR, '…').trim() || 'No name yet') : '';
    }
    if (step.node !== 'switch') return '';
    if (port === 'default') return 'Otherwise';
    var c = (step.cases || []).filter(function (x) { return x.id === port; })[0];
    if (!c) return '';
    if (c.label) return c.label;
    var op = data.mapOps.filter(function (o) { return o.value === c.op; })[0];
    var words = op ? op.label : 'is';
    if (c.op === 'between') return words + ' ' + (c.value || '…') + ' and ' + (c.value2 || '…');
    return words + ' ' + (c.value || '…');
  }
  function newCase() { return { id: 'c' + Math.random().toString(16).slice(2, 8), op: 'eq', value: '', value2: '', label: '' }; }
  function allSteps() { return wf.steps; }
  function stepByUid(id) { return wf.steps.filter(function (s) { return s.uid === id; })[0]; }
  function targets(step) {
    return ports(step).map(function (p) { return (step.next || {})[p]; }).filter(Boolean);
  }
  function hasTrigger() { return !!wf.steps.length && !!defOf(wf.steps[0]).trigger; }
  // Everything a run can reach starting at `from` (inclusive).
  function downstream(from) {
    var seen = {}, queue = [from], out = [];
    while (queue.length) {
      var id = queue.shift(), step = stepByUid(id);
      if (seen[id] || !step) continue;
      seen[id] = 1; out.push(step);
      queue = queue.concat(targets(step));
    }
    return out;
  }
  // The steps whose fields `id` can use: every step a run may pass through on its way there.
  function before(id) {
    var found = {}, queue = [id];
    while (queue.length) {
      var current = queue.pop();
      wf.steps.forEach(function (s) {
        if (!found[s.uid] && s.uid !== id && targets(s).indexOf(current) >= 0) { found[s.uid] = 1; queue.push(s.uid); }
      });
    }
    var order = wf.steps.length ? downstream(wf.steps[0].uid) : [];
    return order.filter(function (s) { return found[s.uid]; });
  }
  function wouldLoop(from, to) { return downstream(to).some(function (s) { return s.uid === from; }); }

  // Lay the whole workflow out as a tidy tree under the trigger.
  function tidy() {
    if (!wf.steps.length) return;
    var root = wf.steps[0], depth = {}, guard = 0;
    (function visit(step, d) {
      if (guard++ > 5000) return;
      if (depth[step.uid] === undefined || depth[step.uid] < d) {
        depth[step.uid] = d;
        targets(step).forEach(function (t) { var next = stepByUid(t); if (next) visit(next, d + 1); });
      }
    })(root, 0);
    // Each step hangs under one parent: the first one a row above it. An If or Switch keeps
    // a column for every output, so a wire that goes off to join another line has room to
    // run down beside its neighbours instead of behind them (null marks such a column).
    var kids = {}, owned = {};
    downstream(root.uid).forEach(function (step) {
      var many = ports(step).length > 1;
      kids[step.uid] = [];
      ports(step).forEach(function (port) {
        var t = (step.next || {})[port];
        if (t && !owned[t] && depth[t] === depth[step.uid] + 1) { owned[t] = step.uid; kids[step.uid].push(t); }
        else if (many && t) kids[step.uid].push(null);
      });
    });
    var width = {};
    (function measure(id) {
      var total = 0;
      kids[id].forEach(function (k) { total += k ? measure(k) : 1; });
      return (width[id] = Math.max(1, total));
    })(root.uid);
    var column = {};
    (function place(id, left) {
      column[id] = left + width[id] / 2;
      var total = 0; kids[id].forEach(function (k) { total += k ? width[k] : 1; });
      var at = left + (width[id] - total) / 2;
      kids[id].forEach(function (k) { if (k) place(k, at); at += k ? width[k] : 1; });
    })(root.uid, 0);
    var rows = [], tops = [0];
    wf.steps.forEach(function (step) {
      if (depth[step.uid] === undefined) return;
      var tall = heightOf(step) + (ports(step).length > 1 ? 30 : 0);
      rows[depth[step.uid]] = Math.max(rows[depth[step.uid]] || 0, tall);
    });
    rows.forEach(function (tall, d) { tops[d + 1] = tops[d] + tall + 96; });
    var right = 0;
    wf.steps.forEach(function (step) {
      if (depth[step.uid] === undefined) return;
      step.x = Math.round((column[step.uid] - column[root.uid]) * 400);
      step.y = tops[depth[step.uid]];
      right = Math.max(right, step.x);
    });
    // Steps that aren't wired to the trigger wait in a column on the right.
    var parkY = 0;
    wf.steps.forEach(function (step) {
      if (depth[step.uid] !== undefined) return;
      step.x = right + 460; step.y = parkY; parkY += heightOf(step) + 60;
    });
  }

  function flatten(obj) {
    var out = [];
    (function walk(value, key) {
      if (out.length >= 60) return;
      if (value && typeof value === 'object' && !Array.isArray(value) && Object.keys(value).length) {
        Object.keys(value).forEach(function (k) { walk(value[k], key ? key + '.' + k : k); });
      } else if (key) out.push([key, value]);      // a list stays one field: a For each goes through it
    })(obj, '');
    return out;
  }
  function fieldsOf(step) {
    var sample = samples[step.uid];
    if (sample && typeof sample === 'object' && Object.keys(sample).length) return { real: true, fields: flatten(sample) };
    if (step.node === 'loop') return { real: false, fields: loopFields(step) };
    var fields = step.node === 'set'
      ? (step.fields || []).filter(function (f) { return f.name; }).map(function (f) { return [f.name, undefined]; })
      : defOf(step).out.map(function (f) { return [f.key, f.example]; });
    if (errorOutput(step)) fields = fields.concat([['error', 'What went wrong, for the steps on the Error output']]);
    return { real: false, fields: fields };
  }
  // Before a For each has been tested: what one item holds, from the list it was given (the
  // building's manifest says what's in each item).
  function loopFields(step) {
    var found = tokensIn((step.params || {}).list)[0], source = found && stepByUid(found[0]), fields = [['item', undefined]];
    if (source) {
      var sample = samples[source.uid], real = sample && found[1].split('.').reduce(function (o, k) { return o && typeof o === 'object' ? o[k] : undefined; }, sample);
      var listed = defOf(source).out.filter(function (f) { return f.key === found[1] && f.items; })[0];
      if (Array.isArray(real) && real.length) fields = flatten({ item: real[0] });
      else if (listed) fields = listed.items.map(function (f) { return ['item.' + f.key, f.example]; });
    }
    return fields.concat([['index', 1], ['count', undefined]]);
  }
  function show(value) {
    if (value === null || value === undefined) return ['null', 'v-null'];
    if (typeof value === 'string') return [JSON.stringify(value), 'v-str'];
    if (typeof value === 'boolean') return [String(value), 'v-bool'];
    if (typeof value === 'number') return [String(value), 'v-num'];
    if (Array.isArray(value)) return ['list of ' + value.length + (value.length === 1 ? ' item' : ' items'), 'v-null'];
    return [JSON.stringify(value), 'v-null'];
  }
  // The fields an expression reads: [[uid, key, start, end]], only for steps that exist.
  function refsIn(inner) {
    var out = [], m; REF.lastIndex = 0;
    while ((m = REF.exec(inner))) {
      var before = inner.charAt(m.index - 1);
      if (/[A-Za-z0-9_."'\]]/.test(before) || (m[1] !== 'secret' && !stepByUid(m[1]))) { REF.lastIndex = m.index + m[1].length; continue; }
      var keys = [], part, parts = /\.([A-Za-z0-9_]+)|\["((?:[^"\\]|\\.)*)"\]/g;
      while ((part = parts.exec(m[2]))) keys.push(part[1] !== undefined ? part[1] : JSON.parse('"' + part[2] + '"'));
      out.push([m[1], keys.join('.'), m.index, m.index + m[0].length]);
    }
    return out;
  }
  // How a field is written inside an expression: s1.person.name, or s1["first name"].
  function bareRef(src, key) {
    return src + key.split('.').map(function (k) { return /^([A-Za-z_][A-Za-z0-9_]*|\d+)$/.test(k) ? '.' + k : '[' + JSON.stringify(k) + ']'; }).join('');
  }
  function hasExpression(text) {
    var m; EXPR.lastIndex = 0;
    while ((m = EXPR.exec(String(text || '')))) if (!PLAIN.test(m[1])) return true;
    return false;
  }
  function tokensIn(value) {
    var found = [];
    var scan = function (text) {
      String(text || '').replace(EXPR, function (_, inner) {
        var plain = inner.match(PLAIN);
        if (plain) found.push([plain[1], plain[2].trim()]);
        else refsIn(inner).forEach(function (r) { found.push([r[0], r[1]]); });
        return '';
      });
    };
    if (value && typeof value === 'object' && value.map) {
      scan(value.map.on); scan(value.map['else']);
      (value.map.rules || []).forEach(function (r) { scan(r.value); scan(r.value2); scan(r.then); });
    } else scan(value);
    return found;
  }
  function paramValue(step, param) {
    var value = (step.params || {})[param.key];
    return value === undefined ? (param['default'] !== undefined ? param['default'] : '') : value;
  }
  function visible(step, def, param) {
    for (var key in param.show_if || {}) {
      var other = def.params.filter(function (p) { return p.key === key; })[0];
      var current = other ? paramValue(step, other) : '';
      if (param.show_if[key].indexOf(current) < 0) return false;
    }
    return true;
  }

  // ---------- header ----------
  var nameInput = $('wf-name'), switchBtn = $('wf-switch'), testBtn = $('wf-test'), saveBtn = $('wf-save'), runNow = $('run-now');
  function renderHead() {
    switchBtn.setAttribute('aria-checked', wf.enabled ? 'true' : 'false');
    switchBtn.lastElementChild.textContent = wf.enabled ? 'Running' : 'Paused';
    saveBtn.querySelector('.dirty').hidden = !dirty;
    testBtn.disabled = !wf.steps.length || busy;
    testBtn.firstElementChild.textContent = busy ? 'progress_activity' : 'science';
    testBtn.firstElementChild.classList.toggle('spin', busy);
    testBtn.lastElementChild.textContent = busy ? 'Testing…' : 'Test workflow';
    runNow.hidden = !(wf.steps[0] && wf.steps[0].node === 'manual');
  }
  nameInput.addEventListener('input', function () { wf.name = nameInput.value; touch(); });
  nameInput.addEventListener('keydown', function (event) { if (event.key === 'Enter') nameInput.blur(); });

  function payload() { return { name: wf.name, steps: wf.steps }; }
  function save(quiet) {
    return post(data.urls.save, payload()).then(function (answer) {
      if (answer.error) { toast(answer.error, true); return false; }
      dirty = false; wf.enabled = answer.enabled; data.problems = answer.problems || [];
      renderHead();
      if (answer.paused) toast('Saved, and paused: ' + answer.problems[0], true);
      else if (!quiet) toast(data.problems.length && wf.steps.length ? 'Saved. Before it can run: ' + data.problems[0] : 'Saved');
      return true;
    });
  }
  saveBtn.addEventListener('click', function () { save(false); });

  // The details dialog: name, description, where failures go. Saved on its own, so steps
  // being changed on the canvas stay as they are until Save.
  var details = $('details'), detailsForm = $('details-form');
  function openDetails() {
    detailsForm.elements.name.value = nameInput.value;
    details.showModal();
  }
  $('wf-details').addEventListener('click', openDetails);
  $('details-cancel').addEventListener('click', function () { details.close(); });
  detailsForm.addEventListener('submit', function (event) {
    event.preventDefault();
    var f = detailsForm.elements, body = { name: f.name.value, description: f.description.value };
    if (f.on_failure) body.on_failure = f.on_failure.value;
    post(data.urls.save, body).then(function (answer) {
      if (answer.error) { toast(answer.error, true); return; }
      wf.name = nameInput.value = f.name.value.trim() || 'Untitled workflow';
      document.title = wf.name + ' · Switchboard';
      details.close();
      toast('Details saved');
    });
  });
  if (/[?&]details=1/.test(window.location.search)) openDetails();
  switchBtn.addEventListener('click', function () {
    var want = !wf.enabled;
    post(data.urls.toggle, Object.assign({ on: want }, payload())).then(function (answer) {
      if (answer.error) { toast(want ? "Can't switch it on yet: " + answer.error : answer.error, true); dirty = false; renderHead(); return; }
      dirty = false; wf.enabled = answer.enabled; renderHead();
      toast(wf.enabled ? 'Running. It will pick up new calls.' : "Paused. It won't pick up new calls.");
    });
  });
  runNow.addEventListener('submit', function (event) {
    if (!dirty) return;
    event.preventDefault();
    save(true).then(function (ok) { if (ok) runNow.submit(); });
  });
  testBtn.addEventListener('click', function () {
    if (busy || !wf.steps.length) return;
    var hasAction = allSteps().some(function (s) { return s.node === 'action' && !defOf(s).lookup || s.node === 'http'; });
    if (hasAction && !window.confirm('Testing really runs every step with sample data, so actions happen for real. Go ahead?')) return;
    busy = true; results = {};
    allSteps().forEach(function (s) { results[s.uid] = { status: 'running' }; });
    renderHead(); renderFlow();
    post(data.urls.test, payload()).then(function (answer) {
      busy = false; dirty = false;
      if (!answer.steps) { results = {}; renderHead(); renderFlow(); toast(answer.error || 'The test could not start.', true); return; }
      answer.steps.forEach(function (s, i) {
        setTimeout(function () {
          results[s.uid] = s.status === 'skipped' ? undefined : { status: s.status, error: s.error, output: s.output, real: true, stopped: s.status === 'stopped' };
          if (s.output && typeof s.output === 'object') samples[s.uid] = s.output;
          renderFlow();
        }, 180 * i);
      });
      renderHead();
      var words = { succeeded: 'Test run worked. It’s in Runs.', stopped: 'Test run stopped at a check. It’s in Runs.', failed: 'Test run failed: ' + answer.error,
        waiting: 'Test run is waiting for an answer. It carries on by itself when the answer comes; see it in Runs.' };
      toast(words[answer.status] || 'Test finished.', answer.status === 'failed');
    });
  });
  window.addEventListener('beforeunload', function (event) { if (dirty) { event.preventDefault(); event.returnValue = ''; } });

  // ---------- canvas ----------
  var NS = 'http://www.w3.org/2000/svg';
  function svg(tag, attrs) {
    var el = document.createElementNS(NS, tag);
    for (var key in attrs || {}) el.setAttribute(key, attrs[key]);
    return el;
  }
  function applyView() {
    flow.style.transform = 'translate(' + view.x + 'px, ' + view.y + 'px) scale(' + view.zoom + ')';
    canvas.style.backgroundPosition = view.x + 'px ' + view.y + 'px';
    canvas.style.backgroundSize = (22 * view.zoom) + 'px ' + (22 * view.zoom) + 'px';
    $('zoom-label').textContent = Math.round(view.zoom * 100) + '%';
  }
  function centre() { view = { x: Math.round(canvas.clientWidth / 2 - W / 2), y: 36, zoom: 1 }; applyView(); }
  // A point on the screen, in the canvas's own coordinates.
  function toFlow(clientX, clientY) {
    var box = canvas.getBoundingClientRect();
    return { x: (clientX - box.left - view.x) / view.zoom, y: (clientY - box.top - view.y) / view.zoom };
  }
  function portX(step, port) {
    var all = ports(step);
    return step.x + W * (all.indexOf(port) + 1) / (all.length + 1);
  }
  function heightOf(step) {
    var el = flow.querySelector('[data-uid="' + step.uid + '"]');
    return el ? el.offsetHeight : 150;
  }
  function curve(x1, y1, x2, y2) {
    var bend = Math.max(40, Math.abs(y2 - y1) / 2);
    return 'M' + x1 + ' ' + y1 + ' C' + x1 + ' ' + (y1 + bend) + ', ' + x2 + ' ' + (y2 - bend) + ', ' + x2 + ' ' + y2;
  }

  function renderFlow() {
    flow.textContent = '';
    applyView();
    $('tip').hidden = !wf.steps.length;
    $('tidy').hidden = wf.steps.length < 2;
    if (!wf.steps.length) {
      flow.appendChild(h('div', { class: 'start' },
        h('button', { type: 'button', 'aria-label': 'Add a trigger', onclick: function () { openPicker('trigger'); } }, icon('add')),
        h('div', null, h('strong', { text: 'Add a trigger' }),
          h('span', { text: 'Every workflow starts with something that happens. Pick what should start this one.' }))));
      return;
    }
    var needsLayout = wf.steps.some(function (s) { return typeof s.x !== 'number' || typeof s.y !== 'number'; });
    if (needsLayout) wf.steps.forEach(function (s) { s.x = s.x || 0; s.y = s.y || 0; });
    var wires = svg('svg', { class: 'wires', 'aria-hidden': 'true' });
    flow.appendChild(wires);
    var wired = {};
    wf.steps.forEach(function (s) { targets(s).forEach(function (t) { wired[t] = 1; }); });
    wf.steps.forEach(function (step, index) {
      var def = defOf(step), result = results[step.uid], isTrigger = index === 0 && def.trigger;
      var node = h('button', {
        type: 'button', class: 'node' + (editing === step.uid ? ' open' : '') + (def.missing ? ' bad' : '') + (result && result.status === 'listening' ? ' listening' : ''),
        onclick: function () { if (!justDragged) openEditor(step.uid); }
      });
      if (isTrigger) node.appendChild(result && result.status === 'listening'
        ? h('div', { class: 'node-bar listen' }, h('span', { class: 'live-dot', 'aria-hidden': 'true' }), 'Trigger · Listening…')
        : h('div', { class: 'node-bar' }, icon('bolt', 'fill'), 'Trigger'));
      var state = null;
      if (result && result.status) {
        var look = { running: ['progress_activity', 'spin is-running'], listening: ['sensors', 'is-running'], ok: ['check_circle', 'fill is-ok'],
          failed: ['error', 'fill is-failed'], stopped: ['do_not_disturb_on', 'fill is-stopped'],
          waiting: ['hourglass_top', 'fill is-waiting'] }[result.status];
        if (look) state = h('span', { class: 'ms node-state ' + look[1], role: 'img', 'aria-label': result.status, text: look[0] });
      }
      node.appendChild(h('div', { class: 'node-main' }, tile(def.tile),
        h('div', { class: 'txt' }, h('span', { class: 'node-kind', text: def.kind }), h('h2', { text: def.title }),
          h('p', { text: summary(step, def) })), state));
      var chips = [];
      (def.params || []).forEach(function (p) {
        tokensIn((step.params || {})[p.key]).forEach(function (t) { if (chips.length < 3 && t[0] !== 'secret' && chips.indexOf(t[1]) < 0) chips.push(t[1]); });
      });
      if (chips.length) node.appendChild(h('div', { class: 'node-chips' }, chips.map(function (c) { return h('span', { text: c }); })));

      var loose = !isTrigger && !wired[step.uid];
      var box = h('div', { class: 'gnode' + (loose ? ' loose' : ''), 'data-uid': step.uid, style: 'left: ' + step.x + 'px; top: ' + step.y + 'px' }, node);
      if (!isTrigger) box.appendChild(h('span', { class: 'port in', 'aria-hidden': 'true' }));
      box.appendChild(h('div', { class: 'step-tools' },
        h('button', { type: 'button', title: 'Copy (' + MOD + '+C)', 'aria-label': 'Copy ' + def.title,
          onclick: function () { copyStep(step); } }, icon('content_copy')),
        isTrigger ? null : h('button', { type: 'button', title: 'Duplicate', 'aria-label': 'Duplicate ' + def.title,
          onclick: function () { duplicateStep(step); } }, icon('control_point_duplicate'))));
      if (loose) box.appendChild(h('span', { class: 'loose-note', text: 'Not connected yet. Drag a wire onto it.' }));
      var all = ports(step);
      all.forEach(function (port, i) {
        var label = portLabel(step, port), target = (step.next || {})[port];
        var out = h('div', { class: 'out' + (target ? ' wired' : ''), style: 'left: ' + (100 * (i + 1) / (all.length + 1)) + '%' },
          h('span', { class: 'port', 'data-port': port, title: 'Drag to another step to connect' }),
          label ? h('span', { class: 'port-label' + (port === 'false' || port === 'default' ? ' quiet' : '') + (port === 'error' ? ' err' : ''), text: label, title: label,
            style: 'max-width: ' + Math.floor(W / (all.length + 1) - 6) + 'px' }) : null);
        if (!target) {
          out.appendChild(h('button', { type: 'button', class: 'plus', 'aria-label': 'Add a step after ' + def.title + (label ? ' (' + label + ')' : ''),
            onclick: function () { openPicker('step', { from: step.uid, port: port }); } }, icon('add')));
        }
        box.appendChild(out);
      });
      flow.appendChild(box);
    });
    if (!hasTrigger()) {
      var first = wf.steps[0];
      flow.appendChild(h('button', { type: 'button', class: 'plus end add-trigger', 'aria-label': 'Add a trigger', title: 'Add a trigger',
        style: 'left: ' + (first.x + W / 2 - 22) + 'px; top: ' + (first.y - 70) + 'px', onclick: function () { openPicker('trigger'); } }, icon('bolt')));
    }
    if (needsLayout) {
      tidy();
      wf.steps.forEach(function (s) { var el = flow.querySelector('[data-uid="' + s.uid + '"]'); el.style.left = s.x + 'px'; el.style.top = s.y + 'px'; });
    }
    drawWires();
  }

  // The wires, and the little buttons in the middle of each one.
  function drawWires() {
    var wires = flow.querySelector('.wires');
    if (!wires) return;
    wires.textContent = '';
    Array.prototype.forEach.call(flow.querySelectorAll('.wire-tools'), function (el) { el.remove(); });
    wf.steps.forEach(function (step) {
      var all = ports(step), bottom = step.y + heightOf(step);
      all.forEach(function (port) {
        var target = stepByUid((step.next || {})[port]);
        if (!target) return;
        var x1 = portX(step, port), y1 = bottom + 7, x2 = target.x + W / 2, y2 = target.y - 7;
        var from = results[step.uid], to = results[target.uid];
        var went = from && from.status === 'ok' && to && to.status && to.status !== 'running' &&
          (all.length === 1 || step.node === 'loop' || portTaken(step, from.output) === port);
        wires.appendChild(svg('path', { d: curve(x1, y1, x2, y2), class: 'wire-line' + (went ? ' went' : '') }));
        // With these control points the curve's midpoint is simply halfway. Labelled outputs
        // keep their label clear, so their buttons sit a little lower.
        var lower = all.length > 1 ? 18 : 0;
        var tools = h('div', { class: 'wire-tools', style: 'left: ' + ((x1 + x2) / 2) + 'px; top: ' + ((y1 + y2) / 2 + lower) + 'px' },
          h('button', { type: 'button', 'aria-label': 'Add a step on this wire', title: 'Add a step here',
            onclick: function () { openPicker('step', { from: step.uid, port: port, to: target.uid }); } }, icon('add')),
          h('button', { type: 'button', class: 'cut', 'aria-label': 'Remove this wire', title: 'Remove this wire',
            onclick: function () { delete step.next[port]; touch(); renderFlow(); } }, icon('close')));
        flow.appendChild(tools);
      });
    });
  }

  function connect(from, port, to) {
    var source = stepByUid(from), target = stepByUid(to);
    if (!source || !target || from === to) return false;
    if (target === wf.steps[0] && hasTrigger()) { toast('Nothing can lead into the trigger. It starts the workflow.', true); return false; }
    if (wouldLoop(from, to)) { toast('That would send the workflow round in a loop.', true); return false; }
    source.next = source.next || {};
    source.next[port] = to;
    touch(); renderFlow();
    return true;
  }

  function summary(step, def) {
    if (step.node === 'if') return 'Sends the run out of True or False.';
    if (step.node === 'switch') return 'Sends the run out of the first case that matches.';
    if (step.node === 'loop') return 'Runs "Each item" once for every item in the list, then carries on from "When done".';
    if (step.node === 'condition') return 'Stops the workflow here unless the condition is true.';
    if (branching(step) && (step.choices || []).length) return (def.waits ? 'Waits, then sends' : 'Sends') + ' the run out of the one that was chosen.';
    var p = step.params || {}, chosen = function (key) {
      var param = def.params.filter(function (x) { return x.key === key; })[0];
      var value = param ? paramValue(step, param) : '';
      var choice = param && (param.choices || []).filter(function (c) { return String(c.value) === String(value); })[0];
      return choice ? choice.label : '';
    };
    if (step.node === 'date_change') {
      var n = p.amount || '1', unit = chosen('unit').toLowerCase();
      if (String(n) === '1') unit = unit.replace(/s$/, '');
      return (p.direction === 'subtract' ? 'Takes away ' : 'Adds ') + n + ' ' + unit + '.';
    }
    if (step.node === 'date_format') return 'Writes it like ' + chosen('format') + '.';
    if (step.node === 'date_between') return 'Counts the ' + chosen('unit').toLowerCase() + ' in between.';
    if (step.node === 'set') {
      var names = (step.fields || []).filter(function (f) { return f.name; }).map(function (f) { return f.name; });
      return names.length ? 'Sets ' + names.slice(0, 3).join(', ') + (names.length > 3 ? ' and ' + (names.length - 3) + ' more' : '') + '.' : def.desc;
    }
    if (step.node === 'fail') return p.message ? 'Stops the run: ' + String(p.message).replace(TOKEN, '…') : def.desc;
    if (step.node === 'schedule') {
      var p = step.params || {}, at = p.time || '08:00', days = { mon: 'Monday', tue: 'Tuesday', wed: 'Wednesday', thu: 'Thursday', fri: 'Friday', sat: 'Saturday', sun: 'Sunday' };
      if (p.repeat === 'hour') return 'Starts every hour at :' + at.split(':')[1] + '.';
      if (p.repeat === 'day') return 'Starts every day at ' + at + '.';
      return 'Starts every ' + (days[p.weekday] || 'Monday') + ' at ' + at + '.';
    }
    return def.desc;
  }

  // One set of pointer handlers for the three things you can drag: the canvas, a step, a wire.
  var drag = null, justDragged = false;
  canvas.addEventListener('pointerdown', function (event) {
    if (event.button !== 0 || event.target.closest('.zoom, .wire-tools, .plus, .start, .step-tools')) return;
    var port = event.target.closest('.out .port'), box = event.target.closest('.gnode');
    justDragged = false;
    if (port && box) {
      var step = stepByUid(box.getAttribute('data-uid')), name = port.getAttribute('data-port');
      var line = svg('path', { class: 'wire-line pulling' });
      flow.querySelector('.wires').appendChild(line);
      drag = { kind: 'wire', step: step, port: name, line: line, x: portX(step, name), y: step.y + heightOf(step) + 7, moved: false };
      canvas.classList.add('wiring');
      event.preventDefault();
    } else if (box && event.target.closest('.node')) {
      var moving = stepByUid(box.getAttribute('data-uid'));
      drag = { kind: 'node', step: moving, el: box, sx: event.clientX, sy: event.clientY, ox: moving.x, oy: moving.y, moved: false };
    } else if (!event.target.closest('button, input')) {
      drag = { kind: 'pan', sx: event.clientX, sy: event.clientY, ox: view.x, oy: view.y };
      canvas.classList.add('panning');
    }
    // A step is only captured once it really moves, so a plain click still reaches it.
    if (drag && drag.kind !== 'node') canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener('pointermove', function (event) {
    if (!drag) return;
    if (drag.kind === 'pan') {
      view.x = drag.ox + event.clientX - drag.sx; view.y = drag.oy + event.clientY - drag.sy; applyView();
    } else if (drag.kind === 'node') {
      var dx = event.clientX - drag.sx, dy = event.clientY - drag.sy;
      if (!drag.moved && Math.abs(dx) + Math.abs(dy) < 6) return;
      if (!drag.moved) { drag.moved = true; canvas.setPointerCapture(event.pointerId); drag.el.classList.add('moving'); }
      drag.step.x = Math.round(drag.ox + dx / view.zoom); drag.step.y = Math.round(drag.oy + dy / view.zoom);
      drag.el.style.left = drag.step.x + 'px'; drag.el.style.top = drag.step.y + 'px';
      drawWires();
    } else {
      var at = toFlow(event.clientX, event.clientY);
      drag.moved = drag.moved || Math.abs(at.x - drag.x) + Math.abs(at.y - drag.y) > 12;
      drag.line.setAttribute('d', curve(drag.x, drag.y, at.x, at.y));
      var over = nodeAt(event.clientX, event.clientY);
      Array.prototype.forEach.call(flow.querySelectorAll('.gnode.target'), function (el) { el.classList.remove('target'); });
      if (over && over !== drag.step.uid) flow.querySelector('[data-uid="' + over + '"]').classList.add('target');
    }
  });
  function nodeAt(clientX, clientY) {
    var hit = document.elementsFromPoint(clientX, clientY).filter(function (el) { return el.closest && el.closest('.gnode'); })[0];
    return hit ? hit.closest('.gnode').getAttribute('data-uid') : null;
  }
  function endDrag(event) {
    if (!drag) return;
    var was = drag; drag = null;
    canvas.classList.remove('panning'); canvas.classList.remove('wiring');
    if (was.kind === 'node' && was.moved) {
      justDragged = true; setTimeout(function () { justDragged = false; }, 0);
      was.el.classList.remove('moving'); touch();
    } else if (was.kind === 'wire') {
      was.line.remove();
      Array.prototype.forEach.call(flow.querySelectorAll('.gnode.target'), function (el) { el.classList.remove('target'); });
      if (!was.moved || event.type === 'pointercancel') return;
      var over = nodeAt(event.clientX, event.clientY);
      if (over) connect(was.step.uid, was.port, over);
      else {
        // Dropped on empty canvas: add a step right there, on the end of this wire.
        var at = toFlow(event.clientX, event.clientY);
        openPicker('step', { from: was.step.uid, port: was.port, x: Math.round(at.x - W / 2), y: Math.round(at.y) });
      }
    }
  }
  canvas.addEventListener('pointerup', endDrag); canvas.addEventListener('pointercancel', endDrag);
  canvas.addEventListener('wheel', function (event) {
    event.preventDefault();
    if (event.ctrlKey || event.metaKey) setZoom(view.zoom - Math.sign(event.deltaY) * 0.1, event);
    else { view.x -= event.deltaX; view.y -= event.deltaY; applyView(); }
  }, { passive: false });
  function setZoom(z, around) {
    var box = canvas.getBoundingClientRect();
    var cx = around ? around.clientX - box.left : box.width / 2, cy = around ? around.clientY - box.top : box.height / 2;
    var next = Math.min(1.6, Math.max(0.3, Math.round(z * 10) / 10));
    // Keep the point under the cursor (or the middle) where it is.
    view.x = Math.round(cx - (cx - view.x) * next / view.zoom); view.y = Math.round(cy - (cy - view.y) * next / view.zoom);
    view.zoom = next; applyView();
  }
  $('zoom-in').addEventListener('click', function () { setZoom(view.zoom + 0.1); });
  $('zoom-out').addEventListener('click', function () { setZoom(view.zoom - 0.1); });
  $('zoom-fit').addEventListener('click', function () {
    var first = wf.steps[0];
    centre();
    if (first) { view.x -= first.x; view.y -= first.y; applyView(); }
  });
  $('tidy').addEventListener('click', function () { tidy(); touch(); renderFlow(); toast('Tidied up'); });

  // ---------- picker ----------
  // `at` says where a new step goes: {from, port} on the end of an output, plus `to` when
  // it lands on an existing wire, or x/y when a wire was dropped on empty canvas.
  function openPicker(mode, at) {
    closeEditor();
    var side = data.catalog[mode === 'trigger' ? 'triggers' : 'steps'];
    var first = side.buildings.filter(function (b) { return b.items.length; })[0];
    picker = { mode: mode, at: at || {}, query: '', open: first ? first.connection : null };
    renderPicker();
    var search = pickerEl.querySelector('input'); if (search) search.focus();
  }
  function closePicker() { picker = null; pickerEl.hidden = true; pickerEl.textContent = ''; }
  function pick(def) {
    var params = {};
    (def.params || []).forEach(function (p) { if (p['default'] !== undefined) params[p.key] = String(p['default']); });
    var step = { uid: uid(), node: def.node, connection: def.connection, key: def.key || '', params: params, next: {}, x: 0, y: 0 };
    if (def.node === 'switch') step.cases = [newCase()];
    if (def.node === 'set') step.fields = [{ name: '', value: '' }];
    if (def.branches) { if (def.branches.param) step.choices = [newChoice()]; step.also = def.branches.also || []; }
    var at = picker.at, from = stepByUid(at.from), onto = stepByUid(at.to);
    if (picker.mode === 'trigger') {
      var old = wf.steps[0];
      if (old && hasTrigger()) {                  // swap the trigger, keeping its place and its wire
        step.x = old.x; step.y = old.y;
        if ((old.next || {}).main) step.next = { main: old.next.main };
        wf.steps[0] = step;
        delete results[old.uid]; delete samples[old.uid];
      } else {
        if (old) { step.x = old.x; step.y = old.y - 230; step.next = { main: old.uid }; }
        wf.steps.unshift(step);
      }
    } else {
      if (onto && from) {
        // On a wire: take the place of the step below and push everything after it down.
        // The rest of the line carries on from the new step's first output.
        step.x = onto.x; step.y = onto.y;
        var push = 230 + (ports(step).length > 1 ? 40 : 0);
        downstream(onto.uid).forEach(function (s) { s.y += push; });
        var carryOn = step.node === 'loop' ? 'done' : ports(step)[0];   // what followed comes after the loop, not inside it
        if (carryOn) step.next[carryOn] = onto.uid;
        from.next[at.port] = step.uid;
      } else if (from) {
        var all = ports(from), i = all.indexOf(at.port);
        step.x = typeof at.x === 'number' ? at.x : Math.round(from.x + (i - (all.length - 1) / 2) * 400);
        step.y = typeof at.y === 'number' ? at.y : from.y + heightOf(from) + (all.length > 1 ? 126 : 96);
        while (typeof at.x !== 'number' && wf.steps.some(function (s) { return Math.abs(s.x - step.x) < 300 && Math.abs(s.y - step.y) < 120; })) step.x += 400;
        from.next = from.next || {};
        from.next[at.port] = step.uid;
      }
      wf.steps.push(step);
    }
    closePicker(); touch(); renderFlow(); openEditor(step.uid);
  }
  function renderPicker() {
    var trig = picker.mode === 'trigger';
    var side = data.catalog[trig ? 'triggers' : 'steps'];
    pickerEl.hidden = false; pickerEl.textContent = '';
    var list = h('div', { class: 'picker-list' });
    var search = h('input', { type: 'search', placeholder: trig ? 'Search triggers and events' : 'Search steps and actions',
      'aria-label': trig ? 'Search triggers' : 'Search actions', value: picker.query,
      oninput: function () { picker.query = search.value; fill(); } });
    pickerEl.appendChild(h('div', { class: 'picker-head' },
      h('div', null, h('h2', { text: trig ? 'What starts this workflow?' : 'What happens next?' }),
        h('button', { type: 'button', class: 'x', 'aria-label': 'Close', onclick: closePicker }, icon('close'))),
      h('label', { class: 'search' }, icon('search'), search)));
    pickerEl.appendChild(list);

    function direct(def) {
      return h('button', { type: 'button', class: 'pick', onclick: function () { pick(def); } }, tile(def.tile),
        h('span', null, h('b', { text: def.title }), h('small', { text: def.kind && def.connection ? def.kind + ' · ' + def.desc : def.desc })));
    }
    function fill() {
      list.textContent = '';
      var q = picker.query.trim().toLowerCase();
      if (q) {
        var all = side.basics.slice();
        side.buildings.forEach(function (b) { all = all.concat(b.items); });
        var hits = all.filter(function (d) { return (d.title + ' ' + d.desc + ' ' + d.kind + ' ' + d.key).toLowerCase().indexOf(q) >= 0; });
        list.appendChild(h('h3', { class: 'eyebrow', text: hits.length ? 'Results' : 'Nothing matches' }));
        hits.forEach(function (d) { list.appendChild(direct(d)); });
        return;
      }
      if (trig) {
        list.appendChild(h('h3', { class: 'eyebrow', text: 'Basics' }));
        side.basics.forEach(function (d) { list.appendChild(direct(d)); });
      } else {
        list.appendChild(h('h3', { class: 'eyebrow', text: 'Built in' }));
        (side.categories || []).forEach(function (cat) {
          var key = 'cat:' + cat.name, open = picker.open === key;
          var members = side.basics.filter(function (d) { return d.group === cat.name; });
          var group = h('div', { class: 'pick-group' + (open ? ' open' : '') },
            h('button', { type: 'button', class: 'pick', 'aria-expanded': open ? 'true' : 'false',
              onclick: function () { picker.open = open ? null : key; fill(); } }, tile({ icon: cat.icon }),
              h('span', null, h('b', { text: cat.name }), h('small', { text: members.map(function (d) { return d.title; }).join(', ') })),
              icon(open ? 'expand_less' : 'expand_more')));
          if (open) {
            group.appendChild(h('div', { class: 'pick-events described' }, members.map(function (d) {
              return h('button', { type: 'button', onclick: function () { pick(d); } }, icon(d.tile.icon),
                h('span', null, h('b', { text: d.title }), h('small', { text: d.desc })));
            })));
          }
          list.appendChild(group);
        });
      }
      list.appendChild(h('h3', { class: 'eyebrow', text: 'Hamlet buildings' }));
      side.buildings.slice().sort(function (a, b) { return (b.items.length ? 1 : 0) - (a.items.length ? 1 : 0); }).forEach(function (b) {
        var open = picker.open === b.connection;
        var group = h('div', { class: 'pick-group' + (open ? ' open' : '') },
          h('button', { type: 'button', class: 'pick', 'aria-expanded': open ? 'true' : 'false',
            onclick: function () { picker.open = open ? null : b.connection; fill(); } }, tile(b.tile),
            h('span', null, h('b', { text: b.instance ? b.name + ' · ' + b.instance : b.name }), h('small', { class: b.broken ? 'warn' : '', text: b.sub })),
            icon(open ? 'expand_less' : 'expand_more')));
        if (open) {
          // A building with a lot to offer is easier to read under headings (Orders, Staff…).
          var rows = [], last = null, headed = b.items.length > 8;
          b.items.slice().sort(function (x, y) { return headed ? b.groups.indexOf(x.group) - b.groups.indexOf(y.group) : 0; }).forEach(function (d) {
            if (headed && d.group !== last) { rows.push(h('h4', { class: 'pick-heading', text: d.group })); last = d.group; }
            rows.push(h('button', { type: 'button', title: d.desc, onclick: function () { pick(d); } },
              icon(trig ? 'bolt' : (d.lookup ? 'search' : 'play_arrow')), d.title));
          });
          group.appendChild(h('div', { class: 'pick-events' }, b.items.length ? rows
            : h('span', { class: 'hint', text: trig ? 'This building sends no events.' : 'This building offers no actions.' })));
        }
        list.appendChild(group);
      });
      list.appendChild(h('a', { class: 'pick', href: data.buildingsUrl, style: 'text-decoration: none' },
        h('span', { class: 'tile ghost' }, icon('add')),
        h('span', null, h('b', { text: 'Connect another building' }),
          h('small', { class: side.buildings.length ? '' : 'warn', text: side.buildings.length ? 'Bring more events and actions in' : 'Not connected yet' }))));
    }
    fill();
  }

  // ---------- editor ----------
  function openEditor(id) { optionLists = {}; closePicker(); editing = id; activeSlot = null; savedRange = null; renderFlow(); renderEditor(); }
  function closeEditor() { if (!editing) return; stopListening(); editing = null; veil.hidden = true; veil.textContent = ''; renderFlow(); }
  veil.addEventListener('mousedown', function (event) { if (event.target === veil) closeEditor(); });
  document.addEventListener('keydown', function (event) {
    if (event.key !== 'Escape') return;
    if (editing) closeEditor(); else if (picker) closePicker();
  });


  function tokenChip(src, key) {
    var chip = h('span', { class: 'token', contenteditable: 'false', 'data-token': '{{' + src + '.' + key + '}}', 'data-src': src, 'data-key': key });
    if (src === 'secret') { chip.classList.add('secret'); chip.appendChild(icon('key')); chip.appendChild(document.createTextNode(key)); return chip; }
    var from = stepByUid(src);
    if (!from) { chip.classList.add('lost'); chip.appendChild(icon('link_off')); chip.title = 'The step this came from was removed'; }
    else { chip.appendChild(tile(defOf(from).tile, 'xs')); chip.title = 'From “' + defOf(from).title + '”'; }
    chip.appendChild(document.createTextNode(key));
    return chip;
  }
  function fillSlot(slot, text) {
    slot.textContent = '';
    var plainText = function (t) { if (t) slot.appendChild(document.createTextNode(t)); };
    var last = 0, match; EXPR.lastIndex = 0;
    while ((match = EXPR.exec(text))) {
      plainText(text.slice(last, match.index));
      var plain = match[1].match(PLAIN);
      if (plain) slot.appendChild(tokenChip(plain[1], plain[2].trim()));
      else {
        // An expression stays as text you can edit, with the fields in it shown as chips.
        var inner = match[1], at = 0;
        plainText('{{');
        refsIn(inner).forEach(function (r) { plainText(inner.slice(at, r[2])); slot.appendChild(tokenChip(r[0], r[1])); at = r[3]; });
        plainText(inner.slice(at) + '}}');
      }
      last = EXPR.lastIndex;
    }
    plainText(text.slice(last));
  }
  function readSlot(slot) {
    var out = '';
    (function walk(node) {
      Array.prototype.forEach.call(node.childNodes, function (child) {
        if (child.nodeType === 3) out += child.nodeValue;
        else if (child.nodeType === 1) {
          if (child.hasAttribute('data-token')) {
            // Inside an open {{ a field is written bare, so it becomes part of the expression.
            out += out.lastIndexOf('{{') > out.lastIndexOf('}}') ? bareRef(child.getAttribute('data-src'), child.getAttribute('data-key'))
              : child.getAttribute('data-token');
          }
          else if (child.tagName === 'BR') out += '\n';
          else { if (/^(DIV|P)$/.test(child.tagName) && out && out.slice(-1) !== '\n') out += '\n'; walk(child); }
        }
      });
    })(slot);
    return out.replace(/ /g, ' ');
  }
  // What's inside {{ }} is coloured where it's typed: violet while Switchboard works it out,
  // green when it works with the sample data, red when it doesn't (or a {{ is never closed).
  // CSS highlights colour the text without touching the DOM, so the caret stays where it is.
  var HIGHLIGHTS = window.CSS && CSS.highlights && window.Highlight ? {} : null;
  if (HIGHLIGHTS) ['expr-wait', 'expr-ok', 'expr-bad'].forEach(function (name) {
    HIGHLIGHTS[name] = new Highlight(); CSS.highlights.set(name, HIGHLIGHTS[name]);
  });
  function slotRanges(slot) {
    // The slot as one string (a field chip counts as one character) and where each piece is.
    var flat = '', pieces = [];
    (function walk(node) {
      Array.prototype.forEach.call(node.childNodes, function (child) {
        if (child.nodeType === 3) { pieces.push({ node: child, at: flat.length, len: child.nodeValue.length }); flat += child.nodeValue; }
        else if (child.nodeType === 1 && child.hasAttribute('data-token')) { pieces.push({ chip: child, at: flat.length, len: 1 }); flat += '\u0001'; }
        else if (child.nodeType === 1) walk(child);
      });
    })(slot);
    var place = function (range, i, end) {
      for (var k = 0; k < pieces.length; k++) {
        var p = pieces[k];
        if (end ? i > p.at + p.len : i >= p.at + p.len) continue;
        if (p.chip) { if (end) range.setEndAfter(p.chip); else range.setStartBefore(p.chip); }
        else if (end) range.setEnd(p.node, i - p.at); else range.setStart(p.node, i - p.at);
        return true;
      }
      return false;
    };
    var found = [], from = 0, open;
    while ((open = flat.indexOf('{{', from)) >= 0) {
      var close = flat.indexOf('}}', open + 2), unclosed = close < 0, stop = unclosed ? flat.length : close + 2;
      var range = document.createRange();
      if (place(range, open, false) && place(range, stop, true)) found.push({ range: range, unclosed: unclosed });
      from = stop;
    }
    return found;
  }
  function highlightSlot(slot, state) {
    if (!HIGHLIGHTS) return;
    (slot.marks || []).forEach(function (m) { HIGHLIGHTS[m[0]]['delete'](m[1]); });
    // Ranges left behind by an editor that was closed are dropped too.
    Object.keys(HIGHLIGHTS).forEach(function (name) {
      HIGHLIGHTS[name].forEach(function (r) { if (!document.body.contains(r.startContainer)) HIGHLIGHTS[name]['delete'](r); });
    });
    slot.marks = slotRanges(slot).map(function (f) {
      var name = f.unclosed ? 'expr-bad' : 'expr-' + (state || 'wait');
      HIGHLIGHTS[name].add(f.range);
      return [name, f.range];
    });
  }

  function makeSlot(text, opts) {
    var slot = h('div', {
      class: 'slot' + (opts.multi ? ' multi' : ''), contenteditable: 'true', role: 'textbox', tabindex: '0',
      'aria-label': opts.label, 'aria-multiline': opts.multi ? 'true' : 'false', spellcheck: 'false',
      'data-placeholder': opts.placeholder || ''
    });
    fillSlot(slot, String(text == null ? '' : text));
    var preview = h('div', { class: 'expr-preview', role: 'status', hidden: true }), timer = null;
    slot.preview = preview;
    var showPreview = function () {
      var value = readSlot(slot), uid = editing;
      clearTimeout(timer);
      highlightSlot(slot, slot.state);
      if (!hasExpression(value) || !uid) { preview.hidden = true; return; }
      timer = setTimeout(function () {
        post(data.urls.preview, { steps: wf.steps, uid: uid, value: value }).then(function (answer) {
          if (!document.body.contains(slot) || readSlot(slot) !== value) return;
          slot.state = answer.ok ? 'ok' : 'bad'; highlightSlot(slot, slot.state);
          if (!preview.parentNode) slot.parentNode.insertBefore(preview, slot.nextSibling);
          preview.hidden = false; preview.textContent = '';
          preview.className = 'expr-preview' + (answer.ok ? '' : ' bad');
          preview.appendChild(icon(answer.ok ? 'function' : 'error'));
          preview.appendChild(h('span', { text: answer.ok ? (answer.shown === '' ? 'Comes to nothing (empty)' : 'With the sample data: ' + answer.shown) : (answer.error || 'Switchboard couldn’t work this out.') }));
        });
      }, 350);
    };
    var commit = function () { opts.onchange(readSlot(slot)); touch(); showPreview(); };
    slot.addEventListener('input', function (event) {
      // Typing {{ adds the }} and leaves the cursor in between, ready for an expression.
      var sel = window.getSelection(), node = sel.anchorNode, at = sel.anchorOffset;
      if (event.data === '{' && node && node.nodeType === 3 && at >= 2 && node.nodeValue.slice(at - 2, at) === '{{' &&
          node.nodeValue.slice(at - 3, at - 2) !== '{' && node.nodeValue.slice(at, at + 2) !== '}}') {
        node.insertData(at, '  }}');
        var range = document.createRange(); range.setStart(node, at + 1); range.collapse(true);
        sel.removeAllRanges(); sel.addRange(range);
      }
      commit();
    });
    setTimeout(function () { if (document.body.contains(slot)) showPreview(); }, 0);
    slot.addEventListener('focus', function () { activeSlot = slot; });
    slot.addEventListener('blur', function () {
      var sel = window.getSelection();
      if (sel.rangeCount && slot.contains(sel.anchorNode)) savedRange = sel.getRangeAt(0).cloneRange();
    });
    slot.addEventListener('keydown', function (event) { if (event.key === 'Enter' && !opts.multi) event.preventDefault(); });
    slot.addEventListener('paste', function (event) {
      event.preventDefault();
      var text = (event.clipboardData || window.clipboardData).getData('text');
      if (!opts.multi) text = text.replace(/[\r\n]+/g, ' ');
      insertAtCaret(slot, document.createTextNode(text)); commit();
    });
    slot.addEventListener('dragover', function (event) { event.preventDefault(); slot.classList.add('over'); });
    slot.addEventListener('dragleave', function () { slot.classList.remove('over'); });
    slot.addEventListener('drop', function (event) {
      event.preventDefault(); slot.classList.remove('over');
      var raw = event.dataTransfer.getData('application/x-switchboard-token');
      if (!raw) return;
      var range = null;
      if (document.caretRangeFromPoint) range = document.caretRangeFromPoint(event.clientX, event.clientY);
      else if (document.caretPositionFromPoint) {
        var pos = document.caretPositionFromPoint(event.clientX, event.clientY);
        if (pos) { range = document.createRange(); range.setStart(pos.offsetNode, pos.offset); }
      }
      if (range && slot.contains(range.startContainer) && !(range.startContainer.parentNode.closest && range.startContainer.parentNode.closest('.token'))) {
        var sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(range);
      } else placeCaretAtEnd(slot);
      var parts = JSON.parse(raw);
      insertAtCaret(slot, tokenChip(parts[0], parts[1])); activeSlot = slot; commit();
    });
    slot.commit = commit;
    return slot;
  }
  function placeCaretAtEnd(slot) {
    var range = document.createRange(); range.selectNodeContents(slot); range.collapse(false);
    var sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(range);
  }
  function insertAtCaret(slot, node) {
    var sel = window.getSelection();
    if (!sel.rangeCount || !slot.contains(sel.anchorNode)) placeCaretAtEnd(slot);
    var range = sel.getRangeAt(0);
    range.deleteContents(); range.insertNode(node);
    range.setStartAfter(node); range.collapse(true);
    sel.removeAllRanges(); sel.addRange(range);
  }
  function insertToken(src, key) {
    var slot = activeSlot && document.body.contains(activeSlot) ? activeSlot : veil.querySelector('.slot');
    if (!slot) { toast('This step has no settings to fill'); return; }
    slot.focus();
    if (savedRange && slot.contains(savedRange.startContainer)) { var sel = window.getSelection(); sel.removeAllRanges(); sel.addRange(savedRange); }
    else placeCaretAtEnd(slot);
    insertAtCaret(slot, tokenChip(src, key));
    savedRange = window.getSelection().getRangeAt(0).cloneRange();
    slot.commit();
  }

  function fieldRow(src, key, value) {
    var shown = show(value);
    return h('button', {
      type: 'button', class: 'fieldrow', draggable: 'true',
      ondragstart: function (event) {
        event.dataTransfer.setData('application/x-switchboard-token', JSON.stringify([src, key]));
        event.dataTransfer.setData('text/plain', '{{' + src + '.' + key + '}}');
        event.dataTransfer.effectAllowed = 'copy';
      },
      onclick: function () { insertToken(src, key); }
    }, icon('drag_indicator'), h('span', { class: 'key', text: key }),
      value === undefined ? null : h('span', { class: 'val ' + shown[1], text: shown[0] }));
  }

  function renderEditor() {
    var step = stepByUid(editing);
    if (!step) { closeEditor(); return; }
    var def = defOf(step);
    // `index` only tells the first step (0) from the rest, as the panes below expect.
    var index = step === wf.steps[0] ? 0 : 1, isTrigger = index === 0 && def.trigger;
    var path = before(step.uid);
    step.params = step.params || {};
    veil.hidden = false; veil.textContent = '';

    // ----- input pane
    var inPane = h('section', { class: 'pane in', 'aria-label': 'Input' },
      h('div', { class: 'pane-head' }, icon('input'), h('h3', { text: 'Input' })));
    if (index === 0) {
      inPane.appendChild(h('p', { class: 'big', text: 'This is the first step, so nothing comes in. Its output is what the next steps can use.' }));
    } else {
      inPane.appendChild(h('p', null, icon('drag_pan'), 'Drag a field into a setting, or click it to add it where your cursor is'));
      var groups = h('div', { class: 'groups' });
      if (!path.length) groups.appendChild(h('p', { class: 'hint', style: 'font-size: 14px; padding: 4px 6px', text: 'Nothing leads into this step yet. Connect a wire to it and the fields that flow in will show up here.' }));
      // Nearest step first: the one just before this step is the one you most often want.
      path.slice().reverse().forEach(function (prev) {
        var pdef = defOf(prev), info = fieldsOf(prev);
        groups.appendChild(h('div', { class: 'group' },
          h('div', { class: 'group-head' }, tile(pdef.tile, 's'), h('span', { text: pdef.title }), info.real ? null : h('small', { text: 'sample data' })),
          info.fields.length ? info.fields.map(function (f) { return fieldRow(prev.uid, f[0], f[1]); })
            : h('p', { class: 'hint', style: 'padding: 10px 12px', text: 'Test that step to see its fields.' })));
      });
      if (step.node === 'http' && data.secrets.length) {
        groups.appendChild(h('div', { class: 'group' },
          h('div', { class: 'group-head' }, h('span', { class: 'tile s' }, icon('key')), h('span', { text: 'Secrets' }), h('small', { text: 'from Settings' })),
          data.secrets.map(function (name) { return fieldRow('secret', name); })));
      }
      inPane.appendChild(groups);
    }

    // ----- settings pane
    var mid = h('section', { class: 'pane mid', 'aria-label': 'Settings' },
      h('div', { class: 'pane-head' }, icon('tune'), h('h3', { text: 'Settings' })),
      h('p', { class: 'about' + (def.missing ? ' warn' : ''), text: def.desc || def.title }));
    var params = h('div', { class: 'params' });
    if (step.node === 'webhook') {
      var hookRow = function (label, url, help) {
        return h('div', { class: 'param' }, h('span', { class: 'param-label', text: label }),
          h('div', { class: 'hook' }, h('code', { text: url }),
            h('button', { type: 'button', class: 'btn small', 'aria-label': 'Copy the ' + label, onclick: function () {
              (navigator.clipboard ? navigator.clipboard.writeText(url) : Promise.reject()).then(function () { toast('Copied'); }, function () { toast('Select the address and copy it by hand', true); });
            } }, icon('content_copy'), 'Copy')),
          h('span', { class: 'help', text: help }));
      };
      params.appendChild(hookRow('Test URL', data.testHookUrl,
        'For trying it out. Press Test this step, then POST to this address: what you send shows up on the right as body.… fields. Nothing runs, and it only answers while Switchboard is listening.'));
      params.appendChild(hookRow('Production URL', data.hookUrl,
        'Give this one to the other service. Each call to it starts the workflow, while the workflow is on. Anyone with these addresses can call them, so keep them private.'));
    }
    var shown = def.params.filter(function (p) { return visible(step, def, p); });
    if (!shown.length && step.node !== 'webhook' && step.node !== 'set') {
      params.appendChild(h('p', { class: 'hint', style: 'font-size: 14px', text: isTrigger
        ? 'Nothing to set up here. Press Test to see what this trigger sends to the next step.'
        : 'Nothing to set up here. Press Test to see what this step sends to the next one.' }));
    }
    shown.forEach(function (p) { params.appendChild(paramControl(step, def, p, index)); });
    if (step.node === 'switch') params.appendChild(casesControl(step));
    if (def.branches && def.branches.param) params.appendChild(choicesControl(step, def, index));
    if (def.branches) {
      params.appendChild(h('span', { class: 'help', text: (def.waits ? 'The workflow waits here until there is an answer. ' : '')
        + 'On the canvas, each output leads to what should happen that way' + ((def.branches.also || []).length
          ? ', and "' + def.branches.also.map(function (a) { return a.label; }).join('", "') + '" is there too.' : '.') }));
    }
    if (step.node === 'set') params.appendChild(fieldsControl(step, index));
    if (step.node === 'if') {
      params.appendChild(h('span', { class: 'help', text: 'On the canvas, wire the True output and the False output to what should happen each way.' }));
    }
    if (def.can_fail_on) params.appendChild(onErrorControl(step, def));
    if (index > 0 && (shown.some(function (p) { return p.type !== 'choice' && p.type !== 'bool' && p.type !== 'time'; }) || step.node === 'set')) {
      params.appendChild(h('details', { class: 'expr-help' },
        h('summary', null, icon('function'), 'Work something out with {{ }}'),
        h('p', { text: 'Type {{ in a setting to write an expression, and drop fields into it. For example, {{ price * 2 }} with the price field dropped in. The result shows under the setting, worked out on the sample data.' }),
        h('dl', null, (data.expressionHelp || []).map(function (row) { return [h('dt', { text: row[0] }), h('dd', { text: row[1] })]; }))));
    }
    mid.appendChild(params);

    // ----- output pane
    var out = h('section', { class: 'pane out', 'aria-label': 'Output' });
    renderOutput(out, step, def, index);

    var testOne = listening && listening.uid === step.uid
      ? h('button', { type: 'button', class: 'btn listen-stop', onclick: function () { stopListening(true); } }, icon('stop_circle', 'fill'), 'Stop listening')
      : h('button', { type: 'button', class: 'btn primary', onclick: function () { testStep(step); } }, icon('play_arrow'), 'Test this step');
    var hearing = listening && listening.uid === step.uid;
    var listenBar = hearing ? h('div', { class: 'listen-bar', role: 'status' },
      h('span', { class: 'live-dot', 'aria-hidden': 'true' }),
      h('strong', { text: 'Listening' }),
      h('span', { text: step.node === 'webhook' ? 'Waiting for a call to the test URL.' : 'Waiting for “' + def.title + '” to happen in ' + def.kind + '.' }),
      h('span', { class: 'listen-clock', 'aria-hidden': 'true', text: clock() })) : null;
    veil.appendChild(h('section', { class: 'editor' + (hearing ? ' listening' : ''), role: 'dialog', 'aria-label': def.title },
      h('header', null, tile(def.tile, 'l'),
        h('div', { class: 'titles' },
          h('span', { text: (isTrigger ? 'Trigger · ' : '') + def.kind }),
          h('h2', { text: def.title })),
        isTrigger ? h('button', { type: 'button', class: 'btn', onclick: function () { openPicker('trigger'); } }, icon('swap_horiz'), 'Change trigger') : null,
        h('button', { type: 'button', class: 'btn', title: 'Copy (' + MOD + '+C)', 'aria-label': 'Copy this step', onclick: function () { copyStep(step); } }, icon('content_copy')),
        isTrigger ? null : h('button', { type: 'button', class: 'btn', onclick: function () { duplicateStep(step); } }, icon('control_point_duplicate'), 'Duplicate'),
        h('button', { type: 'button', class: 'btn danger', onclick: function () { removeStep(step); } }, icon('delete'), 'Remove step'),
        def.missing ? null : testOne,
        h('button', { type: 'button', class: 'x', 'aria-label': 'Close', onclick: closeEditor }, icon('close'))),
      listenBar,
      h('div', { class: 'panes' }, inPane, mid, out)));
  }

  // What happens when the step doesn't work: the run stops (and can be retried from Runs), or
  // it carries on from an Error output that the next steps can be wired to.
  function onErrorControl(step, def) {
    var branch = step.on_error === 'branch', calls = step.node === 'action' || step.node === 'http';
    var select = h('select', { 'aria-label': 'If this step doesn’t work', onchange: function () {
      if (select.value === 'branch') step.on_error = 'branch';
      else { delete step.on_error; if (step.next) delete step.next.error; }
      touch(); renderEditor(); renderFlow();
    } },
      h('option', { value: 'stop', text: 'Stop the workflow', selected: !branch }),
      h('option', { value: 'branch', text: 'Carry on from an Error output', selected: branch }));
    var retries = calls ? 'A network or server error is tried 3 times first. ' : '';
    return h('div', { class: 'param on-error' },
      h('div', { class: 'param-label' }, h('span', { class: 'name', text: 'If this step doesn’t work' })), select,
      h('span', { class: 'help', text: branch
        ? retries + 'Then the run goes out of the Error output on the canvas instead of failing. Wire it to what should happen, like telling someone. The steps there can use the error field.'
        : retries + 'Then the run stops and is marked failed' + (calls ? '. You can retry it from Runs.' : '.') }));
  }

  // Set fields: a name for each new field and what goes in it.
  function fieldsControl(step, index) {
    var rerender = function () { touch(); renderEditor(); renderFlow(); };
    var fields = step.fields = step.fields && step.fields.length ? step.fields : [{ name: '', value: '' }];
    var box = h('div', { class: 'table fields' });
    fields.forEach(function (field, i) {
      var name = h('input', { type: 'text', class: 'name', value: field.name || '', 'aria-label': 'Name of field ' + (i + 1),
        placeholder: 'full_name', maxlength: '80', spellcheck: 'false',
        oninput: function () { field.name = name.value.trim(); touch(); }, onchange: function () { renderFlow(); } });
      box.appendChild(h('div', { class: 'rule' }, name, h('span', { class: 'eq', 'aria-hidden': 'true', text: '=' }),
        h('div', { class: 'cell' }, makeSlot(field.value || '', { label: 'Value of field ' + (i + 1), placeholder: index > 0 ? 'Type, or drop a field here' : 'Type a value',
          onchange: function (text) { field.value = text; } })),
        h('button', { type: 'button', class: 'x', 'aria-label': 'Remove field ' + (i + 1), disabled: fields.length < 2, onclick: function () {
          fields.splice(fields.indexOf(field), 1); rerender();
        } }, icon('close'))));
    });
    box.appendChild(h('div', { class: 'table-foot rule' },
      h('button', { type: 'button', class: 'btn small', disabled: fields.length >= 50, onclick: function () {
        fields.push({ name: '', value: '' }); rerender();
      } }, icon('add'), 'Add a field'),
      h('span', { class: 'grow' }),
      h('span', { class: 'help', text: 'A field that is just one dropped-in field keeps its type, so a number stays a number. A name like person.name makes a field inside another.' })));
    return h('div', { class: 'param' }, h('div', { class: 'param-label' }, h('span', { class: 'name', text: 'Fields' })), box);
  }

  // The choices of a building's action that branches (the buttons under a Telegram message):
  // each is some text, and gets its own output on the canvas.
  function choicesControl(step, def, index) {
    var rerender = function () { touch(); renderEditor(); renderFlow(); };
    var branches = def.branches, item = branches.item || 'Choice';
    var box = h('div', { class: 'table' });
    var choices = step.choices = step.choices || [newChoice()];
    choices.forEach(function (choice, i) {
      var slot = makeSlot(choice.label, {
        label: item + ' ' + (i + 1), placeholder: index > 0 ? item + ' ' + (i + 1) + ': type its text, or drop a field here' : item + ' ' + (i + 1),
        onchange: function (text) { choice.label = text; renderFlow(); }
      });
      box.appendChild(h('div', { class: 'rule choice' }, slot,
        h('button', { type: 'button', class: 'x', 'aria-label': 'Remove ' + item.toLowerCase() + ' ' + (i + 1), disabled: choices.length < 2, onclick: function () {
          choices.splice(choices.indexOf(choice), 1);
          if (step.next) delete step.next[choice.id];
          rerender();
        } }, icon('close'))));
    });
    box.appendChild(h('div', { class: 'table-foot rule' },
      h('button', { type: 'button', class: 'btn small', disabled: choices.length >= (branches.max || 12), onclick: function () {
        choices.push(newChoice()); rerender();
      } }, icon('add'), 'Add a ' + item.toLowerCase()),
      h('span', { class: 'grow' }), h('span', { class: 'help', text: 'Each one is an output on the canvas: the run goes out of the one that was chosen.' })));
    return h('div', { class: 'param' }, h('div', { class: 'param-label' }, h('span', { class: 'name', text: branches.label || 'Choices' })), box);
  }

  // A setting the building fills from this workflow's own trigger when it is left empty.
  function fromTrigger(step, param) {
    var first = wf.steps[0];
    if (!param.from_trigger || !first || first === step || first.node !== 'event' || first.connection !== step.connection) return false;
    return (defOf(first).out || []).some(function (f) { return f.key === param.from_trigger; });
  }

  // A Switch's cases: each is a comparison with the field above, and gets its own branch.
  function casesControl(step) {
    var rerender = function () { touch(); renderEditor(); renderFlow(); };
    var box = h('div', { class: 'table' });
    var cases = step.cases = step.cases || [newCase()];
    cases.forEach(function (branch, i) {
      var op = h('select', { 'aria-label': 'Comparison', onchange: function () { branch.op = op.value; rerender(); } },
        data.mapOps.map(function (o) { return h('option', { value: o.value, text: o.label, selected: o.value === branch.op }); }));
      var first = h('input', { type: 'text', value: branch.value || '', 'aria-label': 'Value', placeholder: branch.op === 'in' ? '4, 6' : 'value',
        oninput: function () { branch.value = first.value; touch(); }, onchange: function () { renderFlow(); } });
      var second = branch.op === 'between' ? h('input', { type: 'text', value: branch.value2 || '', 'aria-label': 'Upper value',
        oninput: function () { branch.value2 = second.value; touch(); }, onchange: function () { renderFlow(); } }) : null;
      var name = h('input', { type: 'text', class: 'name', value: branch.label || '', 'aria-label': 'Name for this case', placeholder: 'Name (optional)',
        maxlength: '60', oninput: function () { branch.label = name.value; touch(); }, onchange: function () { renderFlow(); } });
      box.appendChild(h('div', { class: 'rule' }, 'Case ' + (i + 1) + ': it', op, first, second ? 'and' : null, second, name,
        h('button', { type: 'button', class: 'x', 'aria-label': 'Remove case ' + (i + 1), disabled: cases.length < 2, onclick: function () {
          cases.splice(cases.indexOf(branch), 1);
          if (step.next) delete step.next[branch.id];
          rerender();
        } }, icon('close'))));
    });
    box.appendChild(h('div', { class: 'table-foot rule' },
      h('button', { type: 'button', class: 'btn small', disabled: cases.length >= 12, onclick: function () {
        cases.push(newCase()); rerender();
      } }, icon('add'), 'Add a case'),
      h('span', { class: 'grow' }), h('span', { class: 'help', text: 'Each case is an output on the canvas. The first that matches wins; none matching goes out of Otherwise.' })));
    return h('div', { class: 'param' }, h('div', { class: 'param-label' }, h('span', { class: 'name', text: 'Cases' })), box);
  }

  // Lists a building serves for a param (its manifest `options`, e.g. the roles that exist now). Read when the
  // step is opened, so they're current; kept until the editor opens again.
  var optionLists = {}, fieldMode = {};
  function optionList(step, param) {
    var key = step.connection + ':' + param.options;
    if (optionLists[key]) return optionLists[key];
    var entry = optionLists[key] = { status: 'loading', options: [] };
    post(data.urls.options, { connection: step.connection, name: param.options }).then(function (answer) {
      entry.status = answer.ok ? 'ok' : 'failed';
      entry.options = answer.options || [];
      entry.error = answer.error || '';
      if (editing === step.uid) renderEditor();
    });
    return entry;
  }

  // A dropdown of what's really in the building, which still takes a field from an earlier step instead
  function optionsControl(step, def, param, value, set, rerender) {
    var mode = step.uid + ':' + param.key, text = value == null ? '' : String(value);
    var usesField = fieldMode[mode] || tokensIn(text).length || text.indexOf('{{') >= 0;
    var list = optionList(step, param), box = h('div', { class: 'options' }), where = def.building || def.kind;
    var slot = function (placeholder) {
      return makeSlot(text, { label: param.label, placeholder: placeholder, onchange: function (t) { set(t); } });
    };
    if (usesField) {
      box.appendChild(slot('Drop a field here'));
      box.appendChild(h('button', { type: 'button', class: 'linkish', onclick: function () {
        delete fieldMode[mode]; set(''); rerender();
      } }, icon('list'), 'Pick from ' + where + '’s list instead'));
      return box;
    }
    if (list.status === 'failed') {
      box.appendChild(slot('Type a value'));
      box.appendChild(h('span', { class: 'help pinkish', text: 'Couldn’t get the list from ' + where + ': ' + list.error }));
      box.appendChild(h('button', { type: 'button', class: 'linkish', onclick: function () {
        delete optionLists[step.connection + ':' + param.options]; renderEditor();
      } }, icon('refresh'), 'Try again'));
      return box;
    }
    var known = list.options.some(function (o) { return String(o.value) === text; });
    var select = h('select', { 'aria-label': param.label, disabled: list.status === 'loading', onchange: function () {
      if (select.value === '\u0000field') { fieldMode[mode] = true; set(''); rerender(); return; }
      var picked = list.options.filter(function (o) { return String(o.value) === select.value; })[0];
      set(picked ? picked.value : select.value); rerender();
    } },
      list.status === 'loading' ? h('option', { text: 'Getting the list from ' + where + '…' }) : null,
      list.status === 'ok' ? h('option', { value: '', text: param.required ? 'Choose…' : 'Not set', selected: !text }) : null,
      list.status === 'ok' && text && !known ? h('option', { value: text, selected: true, text: text + ' (not in ' + where + ' now)' }) : null,
      list.options.map(function (o) { return h('option', { value: String(o.value), text: o.label, selected: String(o.value) === text }); }),
      list.status === 'ok' ? h('option', { value: '\u0000field', text: 'Use a field from an earlier step…' }) : null);
    box.appendChild(select);
    if (list.status === 'ok' && !list.options.length) box.appendChild(h('span', { class: 'help', text: where + ' has nothing to pick here yet.' }));
    if (list.status === 'ok' && text && !known) box.appendChild(h('span', { class: 'help pinkish', text: where + ' has no “' + text + '” now. Pick one from the list.' }));
    return box;
  }

  // A param's placeholder and help can change with another setting (`hint_if`), like
  // "is one of" asking for values with commas between them.
  function hinted(step, def, param) {
    var hint = param.hint_if, other = hint && def.params.filter(function (p) { return p.key === hint.key; })[0];
    if (!other || hint.values.indexOf(paramValue(step, other)) < 0) return param;
    return Object.assign({}, param, { placeholder: hint.placeholder || param.placeholder, help: hint.help || param.help });
  }

  function paramControl(step, def, param, index) {
    param = hinted(step, def, param);
    var value = paramValue(step, param);
    var wrap = h('div', { class: 'param' });
    var auto = fromTrigger(step, param);
    var label = h('div', { class: 'param-label' }, h('span', { class: 'name' }, param.label, param.required && !auto ? null : h('em', { text: '  optional' })));
    var set = function (v) { step.params[param.key] = v; };
    var rerender = function () { touch(); renderEditor(); renderFlow(); };

    if (param.options && step.connection && !(value && typeof value === 'object')) {
      wrap.appendChild(label); wrap.appendChild(optionsControl(step, def, param, value, set, rerender));
    } else if (param.type === 'choice') {
      var select = h('select', { 'aria-label': param.label, onchange: function () { set(select.value); rerender(); } },
        param.required || param['default'] !== undefined ? null : h('option', { value: '', text: 'Not set' }),
        (param.choices || []).map(function (c) { return h('option', { value: c.value, text: c.label, selected: String(c.value) === String(value) }); }));
      wrap.appendChild(label); wrap.appendChild(select);
    } else if (param.type === 'bool') {
      var on = String(value) === 'true';
      wrap.appendChild(h('button', { type: 'button', class: 'toggle', role: 'switch', 'aria-checked': on ? 'true' : 'false',
        onclick: function () { set(on ? 'false' : 'true'); rerender(); } }, h('i'), param.label));
    } else if (param.type === 'time') {
      var time = h('input', { type: 'time', value: value || '08:00', 'aria-label': param.label,
        onchange: function () { set(time.value); touch(); renderFlow(); } });
      wrap.appendChild(label); wrap.appendChild(time);
    } else {
      // Lookup tables are from an older version (a Switch does that job now); one that is
      // already saved still shows, with a way out.
      var isMap = value && typeof value === 'object' && value.map;
      wrap.appendChild(label);
      if (isMap) {
        wrap.appendChild(mapTable(value.map, param, rerender));
        wrap.appendChild(h('button', { type: 'button', class: 'btn small', style: 'align-self: flex-start',
          onclick: function () { set(value.map['else'] || ''); rerender(); } }, 'Use one plain value instead'));
      } else {
        wrap.appendChild(makeSlot(value, {
          label: param.label, multi: param.type === 'text',
          placeholder: auto ? 'Taken from the trigger. Leave it empty.' : param.placeholder || (index > 0 ? 'Type, or drop a field here' : 'Type a value'),
          onchange: function (text) { set(text); }
        }));
      }
    }
    if (param.help) wrap.appendChild(h('span', { class: 'help', text: param.help }));
    return wrap;
  }

  function mapTable(spec, param, rerender) {
    var box = h('div', { class: 'table' });
    box.appendChild(h('div', { class: 'table-on' }, 'Based on',
      makeSlot(spec.on, { label: 'Field ' + param.label + ' depends on', placeholder: 'Drop a field here, like level',
        onchange: function (text) { spec.on = text; } })));
    (spec.rules || []).forEach(function (rule, i) {
      var op = h('select', { 'aria-label': 'Comparison', onchange: function () { rule.op = op.value; rerender(); } },
        data.mapOps.map(function (o) { return h('option', { value: o.value, text: o.label, selected: o.value === rule.op }); }));
      var first = h('input', { type: 'text', value: rule.value || '', 'aria-label': 'Value', oninput: function () { rule.value = first.value; touch(); } });
      var second = rule.op === 'between' ? h('input', { type: 'text', value: rule.value2 || '', 'aria-label': 'Upper value',
        oninput: function () { rule.value2 = second.value; touch(); } }) : null;
      var then = h('input', { type: 'text', class: 'then', value: rule.then || '', 'aria-label': param.label + ' for this rule',
        oninput: function () { rule.then = then.value; touch(); } });
      box.appendChild(h('div', { class: 'rule' }, 'When it', op, first, second ? 'and' : null, second, h('span', { class: 'grow' }),
        icon('arrow_forward'), then,
        h('button', { type: 'button', class: 'x', 'aria-label': 'Remove this rule', onclick: function () { spec.rules.splice(i, 1); rerender(); } }, icon('close'))));
    });
    var otherwise = h('input', { type: 'text', class: 'then', value: spec['else'] || '', 'aria-label': 'Otherwise',
      oninput: function () { spec['else'] = otherwise.value; touch(); } });
    box.appendChild(h('div', { class: 'table-foot rule' },
      h('button', { type: 'button', class: 'btn small', onclick: function () { spec.rules.push({ op: 'eq', value: '', value2: '', then: '' }); rerender(); } }, icon('add'), 'Add a rule'),
      h('span', { class: 'grow' }), 'Otherwise', icon('arrow_forward'), otherwise));
    return box;
  }

  function renderOutput(out, step, def, index) {
    out.textContent = '';
    var result = results[step.uid], sample = samples[step.uid];
    var head = h('div', { class: 'pane-head' }, icon('output'), h('h3', { text: 'Output' }));
    out.appendChild(head);
    if (result && result.status === 'running') {
      out.appendChild(h('div', { class: 'out-wait' }, icon('progress_activity', 'spin'), 'Running this step…'));
      return;
    }
    if (result && result.status === 'listening') {
      head.appendChild(h('span', { class: 'pill listen' }, icon('sensors'), 'Listening'));
      out.appendChild(h('div', { class: 'out-listen', role: 'status' },
        h('span', { class: 'pulse', 'aria-hidden': 'true' }, icon('sensors')),
        step.node === 'webhook' ? [
          h('strong', { text: 'Waiting for a call to the test URL' }),
          h('span', { text: 'POST to the test URL now (copy it from the settings). What you send shows up here. The workflow doesn’t run.' })
        ] : [
          h('strong', { text: 'Waiting for “' + def.title + '” in ' + def.kind }),
          h('span', { text: 'Make it happen in ' + def.kind + ' now. When it does, what it sent shows up here.' })
        ],
        h('div', { class: 'out-listen-actions' },
          h('button', { type: 'button', class: 'btn quiet', onclick: function () { stopListening(); testWithLast(step); } }, 'Use the last one instead'))));
      return;
    }
    if (result && result.status === 'failed') {
      head.appendChild(h('span', { class: 'pill bad' }, icon('error', 'fill'), "Didn't work"));
      out.appendChild(h('div', { class: 'out-err', text: result.error || 'This step failed.' }));
      return;
    }
    var body = result && result.output ? result.output : (sample && typeof sample === 'object' ? sample : null);
    if (!body) {
      out.appendChild(h('div', { class: 'out-empty' }, icon('science'),
        index === 0 && step.node === 'event' ? 'Press Test this step, then make it happen in ' + def.kind + '. Switchboard waits for it and shows what it sent.'
          : index === 0 && step.node === 'webhook' ? 'Press Test this step, then POST to the test URL. Switchboard waits for the call and shows what it sent.'
          : index === 0 ? 'Test this trigger to see what it sends to the next step.' : 'Test this step to see what it sends to the next one.',
        def.missing ? null : h('button', { type: 'button', class: 'btn', onclick: function () { testStep(step); } }, 'Test this step')));
      return;
    }
    if (result && result.status === 'ok' && portTaken(step, result.output) === 'error') {
      head.appendChild(h('span', { class: 'pill bad' }, icon('error', 'fill'), "Didn't work"));
      out.appendChild(h('div', { class: 'out-err', text: result.output.error || result.error }));
      out.appendChild(h('div', { class: 'out-tip' }, icon('lightbulb'), 'In a real run the workflow carries on from the Error output, and those steps get the error field.'));
      return;
    }
    if (result && result.took) head.appendChild(h('span', { class: 'pill' }, icon('call_split'), 'Took ' + result.took));
    else if (result && result.stopped) head.appendChild(h('span', { class: 'pill stop' }, icon('do_not_disturb_on', 'fill'), "Check didn't pass"));
    else if (result) head.appendChild(h('span', { class: 'pill' }, icon('check_circle', 'fill'), 'Worked' + (result.ms != null ? ' · ' + result.ms + ' ms' : '')));
    out.appendChild(h('p', { class: 'out-note', text: result
      ? (index === 0 && result.real === false ? 'Sample data. Real data shows here once this trigger has fired.'
        : result.heard ? 'Heard at ' + result.at + ': ' + result.heard
        : result.hint ? result.hint
        : result.note ? result.note + '. This is the first one: steps inside the loop get each in turn.' : 'From the test you just ran')
      : 'From your last test' }));
    var rows = flatten(body), json = h('div', { class: 'json' }, h('div', { text: '{' }));
    rows.forEach(function (pair, i) {
      var shown = show(pair[1]);
      json.appendChild(h('div', { class: 'row' }, h('span', { class: 'k', text: '"' + pair[0] + '"' }), ': ',
        h('span', { class: shown[1], text: shown[0] }), i < rows.length - 1 ? ',' : ''));
    });
    json.appendChild(h('div', { text: '}' }));
    out.appendChild(json);
    out.appendChild(h('div', { class: 'out-tip' }, icon('lightbulb'), result && result.stopped
      ? 'In a real run the workflow would stop here, and the run is logged as Stopped.'
      : 'The next step can use any of these fields.'));
  }

  function testStep(step) {
    if (step === wf.steps[0] && (step.node === 'event' || step.node === 'webhook')) { listen(step); return; }
    testWithLast(step);
  }

  // A building's trigger: wait for the event to really happen there (the server keeps every
  // event a building sends, so this asks every few seconds for one newer than `after`).
  var LISTEN_EVERY = 2000, LISTEN_FOR = 10 * 60 * 1000;
  function listen(step) {
    stopListening();
    var mine = listening = { uid: step.uid, after: null, timer: null, started: Date.now(), until: Date.now() + LISTEN_FOR,
      ticker: setInterval(tickClock, 1000) };
    results[step.uid] = { status: 'listening' };
    renderEditor(); renderFlow();
    var ask = function () {
      if (listening !== mine) return;
      post(data.urls.listen, { steps: wf.steps, uid: step.uid, after: mine.after }).then(function (answer) {
        if (listening !== mine) return;
        if (!answer.ok) {
          clearInterval(mine.ticker); listening = null;
          results[step.uid] = { status: 'failed', error: answer.error || 'Couldn’t listen for this event.' };
        } else if (answer.listening) {
          mine.after = answer.after;
          if (Date.now() < mine.until) { mine.timer = setTimeout(ask, LISTEN_EVERY); return; }
          clearInterval(mine.ticker); listening = null; delete results[step.uid];
          toast('Nothing came in for 10 minutes, so Switchboard stopped listening. Press Test this step to listen again.', true);
        } else {
          clearInterval(mine.ticker); listening = null;
          results[step.uid] = { status: 'ok', output: answer.output, real: true, heard: answer.heard, at: answer.at };
          samples[step.uid] = answer.output;
          toast(step.node === 'webhook' ? 'Call received' : 'Event received');
        }
        if (editing === step.uid) renderEditor();
        renderFlow();
      });
    };
    ask();
  }
  function clock() {
    var secs = listening ? Math.max(0, Math.floor((Date.now() - listening.started) / 1000)) : 0;
    return Math.floor(secs / 60) + ':' + ('0' + secs % 60).slice(-2);
  }
  function tickClock() {
    var el = veil.querySelector('.listen-clock');
    if (el) el.textContent = clock();
  }
  function stopListening(rerender) {
    if (!listening) return;
    var uid = listening.uid, step = stepByUid(uid);
    clearTimeout(listening.timer); clearInterval(listening.ticker);
    listening = null;
    // A webhook's test URL closes by itself shortly after, but say so now.
    if (step && step.node === 'webhook') post(data.urls.listen, { steps: wf.steps, uid: uid, stop: true });
    if (results[uid] && results[uid].status === 'listening') delete results[uid];
    if (rerender) { if (editing === uid) renderEditor(); renderFlow(); }
  }

  // Run one step now: a trigger gets its newest real data (else sample data), any other step
  // really runs with the earlier steps' sample data.
  function testWithLast(step) {
    var def = defOf(step);
    var real = step.node === 'http' || (step.node === 'action' && !def.lookup);
    if (real && !window.confirm('This really does it, using the sample data on the left. Go ahead?')) return;
    results[step.uid] = { status: 'running' };
    renderEditor(); renderFlow();
    post(data.urls.test_step, { steps: wf.steps, uid: step.uid }).then(function (answer) {
      if (answer.ok) {
        results[step.uid] = { status: answer.stopped ? 'stopped' : 'ok', output: answer.output, ms: answer.ms, real: answer.real, stopped: answer.stopped, took: answer.took, note: answer.note, hint: answer.hint, error: answer.error };
        if (answer.took !== 'Error') samples[step.uid] = answer.output;
      } else results[step.uid] = { status: 'failed', error: answer.error || 'This step failed.' };
      if (editing === step.uid) renderEditor();
      renderFlow();
    });
  }

  // A copy of a step with all its settings, beside it and not wired yet: drag a wire onto it.
  function duplicateStep(step) {
    placeCopy(step, step.x + W + 40, step.y, wf.steps.indexOf(step) + 1);
    toast('Step duplicated. Drag a wire onto the copy to connect it.');
  }

  // Copy and paste: a step goes onto the clipboard as text, so it can be pasted here or into
  // another workflow (in another tab too). Hover a step and press Ctrl+C, or use its Copy button;
  // Ctrl+V on the canvas puts it where the mouse is.
  var CLIP = 'switchboard/steps', hovered = null, pointer = null;
  function clipText(step) { return JSON.stringify({ kind: CLIP, steps: [step] }); }
  function copied(step) {
    toast('Step copied. Press ' + MOD + '+V on the canvas to paste it, here or in another workflow.');
  }
  function copyStep(step) {
    var text = clipText(step);
    (navigator.clipboard ? navigator.clipboard.writeText(text) : Promise.reject()).then(function () { copied(step); }, function () {
      // Without the clipboard API, the copy event still lets us put it there.
      var once = function (event) { event.clipboardData.setData('text/plain', text); event.preventDefault(); };
      document.addEventListener('copy', once, { once: true });
      if (document.execCommand('copy')) copied(step); else toast('Couldn’t copy. Hover the step and press ' + MOD + '+C.', true);
    });
  }
  function typing() {
    var el = document.activeElement;
    return el && (el.isContentEditable || /^(INPUT|TEXTAREA|SELECT)$/.test(el.tagName));
  }
  canvas.addEventListener('pointermove', function (event) {
    var box = event.target.closest && event.target.closest('.gnode');
    hovered = box ? box.getAttribute('data-uid') : null;
    pointer = toFlow(event.clientX, event.clientY);
  });
  canvas.addEventListener('pointerleave', function () { hovered = null; pointer = null; });
  document.addEventListener('copy', function (event) {
    if (typing() || String(window.getSelection() || '')) return;      // copying text works as usual
    var step = stepByUid(editing || hovered);
    if (!step) return;
    event.clipboardData.setData('text/plain', clipText(step)); event.preventDefault();
    copied(step);
  });
  document.addEventListener('paste', function (event) {
    if (typing() || editing || picker) return;
    var got;
    try { got = JSON.parse((event.clipboardData || window.clipboardData).getData('text')); } catch (e) { return; }
    if (!got || got.kind !== CLIP || !Array.isArray(got.steps) || !got.steps[0] || !got.steps[0].node) return;
    event.preventDefault();
    var step = got.steps[0], isTrigger = !!defOf(step).trigger;
    if (isTrigger && hasTrigger()) { toast('This workflow already has a trigger. Remove it first to paste this one.', true); return; }
    var at = pointer || toFlow(canvas.getBoundingClientRect().left + canvas.clientWidth / 2, canvas.getBoundingClientRect().top + canvas.clientHeight / 3);
    placeCopy(step, Math.round(at.x - W / 2), Math.round(at.y - 40), isTrigger ? 0 : wf.steps.length);
    toast(defOf(step).missing ? 'Pasted, but this step isn’t available in this Switchboard.' : 'Step pasted. Drag a wire onto it to connect it.', defOf(step).missing);
  });

  // Puts a copy of `step` (new uid, no wires) on the canvas near x, y, in a free spot.
  function placeCopy(step, x, y, index) {
    var copy = JSON.parse(JSON.stringify(step));
    copy.uid = uid(); copy.next = {};
    copy.x = x; copy.y = y;
    var taken = function () {
      return wf.steps.some(function (s) { return Math.abs(s.x - copy.x) < W && Math.abs(s.y - copy.y) < heightOf(s); });
    };
    for (var tries = 0; tries < 20 && taken(); tries++) copy.y += 60;
    wf.steps.splice(index, 0, copy);
    if (index === 0 && wf.steps[1]) copy.next = { main: wf.steps[1].uid };     // a pasted trigger leads into what's there
    editing = null; veil.hidden = true; veil.textContent = '';
    touch(); renderFlow();
    // If the copy landed off screen, pan just enough to show it.
    var left = view.x + copy.x * view.zoom, right = left + W * view.zoom, top = view.y + copy.y * view.zoom;
    if (right > canvas.clientWidth - 24) view.x -= right - canvas.clientWidth + 24;
    else if (left < 24) view.x += 24 - left;
    if (top > canvas.clientHeight - 120) view.y -= top - canvas.clientHeight + 120;
    applyView();
    var el = flow.querySelector('[data-uid="' + copy.uid + '"] .node');
    if (el) el.focus({ preventScroll: true });
  }

  function removeStep(step) {
    var first = step === wf.steps[0];
    if (first && wf.steps.length > 1 && !window.confirm('Remove the trigger? The other steps stay, but the workflow can’t run until you add a new one.')) return;
    // Whatever led into this step now leads to what came after it, so the line stays whole.
    var onward = step.node === 'loop' ? (step.next || {}).done : (step.next || {}).main || targets(step)[0];
    wf.steps.forEach(function (s) {
      ports(s).forEach(function (p) {
        if ((s.next || {})[p] !== step.uid) return;
        if (onward && onward !== s.uid && !first) s.next[p] = onward; else delete s.next[p];
      });
    });
    if (listening && listening.uid === step.uid) stopListening();
    wf.steps.splice(wf.steps.indexOf(step), 1);
    delete results[step.uid]; delete samples[step.uid];
    editing = null; veil.hidden = true; veil.textContent = '';
    touch(); renderFlow(); toast('Step removed');
    if (!wf.steps.length) openPicker('trigger');
    else if (!hasTrigger()) toast('Add a trigger: the workflow needs one to start.', true);
  }

  wf.steps.forEach(function (step) { syncBranches(step); });
  centre(); renderHead(); renderFlow();
  if (data.openPicker) openPicker('trigger');
})();
