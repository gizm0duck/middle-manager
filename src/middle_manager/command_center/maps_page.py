"""The maps section, "Maps" in the nav: every map, and one map you can explore.

A map page reads top to bottom: the takeaway, the summary (answer first), the
interactive map, the same pieces as a table, what was not verified, and the
sources. The map itself is drawn in the browser from the spec, which the page
carries as JSON; every string from the spec is set as text, never as HTML, so a
spec that quotes untrusted text cannot inject markup. The table, the lists and
the controls are rendered here and escaped with :func:`esc`.

Interactions: hover (or focus) a box to light up its neighbors and the reasons on
their arrows; click (or Enter) to open the side panel with its details, links,
what it comes from and leads to, its decision, its comments and a comment box;
filter by status, owner or text; run a walk that pulses along a named path or
spotlights a set; arrow keys move between boxes and Escape closes. ``#node=<id>``
in the URL selects a box, so deck cards and comments can link straight to one.
Nodes changed since the user last opened the map carry a "changed" dot.
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any
from urllib.parse import quote

from middle_manager.command_center import maps, paging, shell, wake
from middle_manager.command_center.web import (
    NavItem,
    Request,
    Response,
    esc,
    json_response,
    page,
    register_nav,
    register_route,
    time_tag,
)

#: Each tone is a house text color; the spec never carries a color of its own.
_TONE_TOKEN = {
    "good": "--ads-color-text-success",
    "active": "--ads-color-text-information",
    "todo": "--ads-color-text-subtlest",
    "warn": "--ads-color-text-warning",
    "risk": "--ads-color-text-danger",
    "neutral": "--ads-color-text-subtle",
}

MAP_CSS = shell.rooms(
    "\n".join(f".mp-tone-{t} {{ --mp-tone: var({v}); }}" for t, v in _TONE_TOKEN.items())
    + """
.ads-page > .ads-section:has(.mp-stage) { max-width: 1500px; }
.mp-summary { max-width: 76ch; }
.mp-summary p { margin: 0; }
.mp-summary p + p { margin-top: var(--ads-space-100); }
.mp-summary p:first-child { font-size: 16px; line-height: 24px; }
.mp-h2 { font-size: 20px; line-height: 24px; margin: 0; padding-bottom: 6px;
  border-bottom: 1px solid var(--ads-border); }
.mp-controls { display: flex; flex-wrap: wrap; gap: var(--ads-space-100) var(--ads-space-150);
  align-items: center; }
.mp-chips, .mp-walks { display: flex; gap: 6px; flex-wrap: wrap; }
.mp-chip { border: 1px solid var(--ads-border-bold); background: var(--ads-surface);
  color: var(--ads-color-text); border-radius: 2px; padding: 5px 11px; font: inherit;
  font-size: 13px; cursor: pointer; display: inline-flex; gap: 6px; align-items: center; }
.mp-chip[aria-pressed="false"] { color: var(--ads-color-text-subtlest);
  background: var(--ads-surface-sunken); text-decoration: line-through; }
.mp-icon { color: var(--mp-tone); font-weight: 700; }
.mp-count { display: inline-flex; gap: 4px; align-items: center; font-size: 12px;
  color: var(--ads-color-text-subtle); margin-right: var(--ads-space-100); }
.mp-controls select, .mp-controls input[type=search] { font: inherit; font-size: 13px;
  color: var(--ads-color-text); background: var(--ads-surface);
  border: 1px solid var(--ads-border-input); border-radius: var(--ads-radius-small);
  padding: 4px 8px; }
.mp-controls input[type=search] { width: 200px; max-width: 100%; }
.mp-controls label { font-size: 13px; display: inline-flex; gap: 6px; align-items: center; }
.mp-spacer { flex: 1; }
.mp-walks .ads-btn[aria-pressed="true"] { background: var(--ads-bg-selected);
  border-color: var(--ads-border-brand); color: var(--ads-color-text-brand); }
.mp-stage { position: relative; display: grid; grid-template-columns: minmax(0, 1fr);
  align-items: start; }
.mp-stage.mp-open { grid-template-columns: minmax(0, 1fr) 320px; }
.mp-mapwrap { border: 1px solid var(--ads-border); background: var(--ads-surface-sunken);
  border-radius: var(--ads-radius-medium); overflow-x: auto; overflow-y: hidden; min-width: 0; }
.mp-stage.mp-open .mp-mapwrap {
  border-radius: var(--ads-radius-medium) 0 0 var(--ads-radius-medium); }
.mp-mapwrap svg { display: block; width: 100%; height: auto; }
.mp-lane { fill: var(--ads-surface); stroke: var(--ads-border); }
.mp-lane-title { fill: var(--ads-color-text-subtle); font-size: 13px; font-weight: 650; }
.mp-lane-sub { fill: var(--ads-color-text-subtlest); font-size: 11.5px; }
.mp-edge { fill: none; stroke: var(--ads-border-bold); stroke-width: 1.6;
  transition: opacity .2s, stroke .2s; }
.mp-edge--flow { stroke-width: 2.2; }
.mp-edge--feeds { stroke-dasharray: 5 4; }
.mp-edge--blocks { stroke-dasharray: 7 4; stroke: var(--ads-border-danger); }
.mp-edge--decides { stroke-dasharray: 2 4; stroke: var(--ads-border-discovery); }
.mp-edge.mp-hi { stroke: var(--ads-border-focused); opacity: 1; }
.mp-arrow { fill: var(--ads-border-bold); }
.mp-arrow--blocks { fill: var(--ads-border-danger); }
.mp-arrow--decides { fill: var(--ads-border-discovery); }
.mp-arrow--hi { fill: var(--ads-border-focused); }
.mp-edge-label { fill: var(--ads-color-text); font-size: 11.5px; font-weight: 600; opacity: 0;
  transition: opacity .2s; pointer-events: none; paint-order: stroke;
  stroke: var(--ads-surface-sunken); stroke-width: 5px; stroke-linejoin: round; }
.mp-edge-label.mp-show { opacity: 1; }
.mp-dim { opacity: .3; }
.mp-node { cursor: pointer; transition: opacity .2s; }
.mp-box { fill: var(--ads-surface-raised); stroke: var(--ads-border-bold); stroke-width: 1; }
.mp-node.mp-tone-todo .mp-box { stroke-dasharray: 4 3; fill: var(--ads-surface); }
.mp-node.mp-tone-risk .mp-box { stroke: var(--ads-border-danger); }
.mp-bar { display: none; }
.mp-t { fill: var(--ads-color-text); font-size: 13.5px; font-weight: 650; }
.mp-s { fill: var(--ads-color-text-subtle); font-size: 11.5px; }
.mp-st { fill: var(--ads-color-text-subtle); font-size: 11px; font-weight: 650; }
.mp-st .mp-icon { fill: var(--mp-tone); }
.mp-mark-changed { fill: var(--ads-border-warning); stroke: var(--ads-surface-raised);
  stroke-width: 2; }
.mp-mark-decision { fill: var(--ads-border-discovery); }
.mp-node:hover .mp-box, .mp-node.mp-sel .mp-box { stroke: var(--ads-color-text);
  stroke-width: 1.8; }
.mp-node:focus { outline: none; }
.mp-node:focus-visible .mp-box { stroke: var(--ads-border-focused); stroke-width: 2.6; }
.mp-node.mp-pulse .mp-box { stroke: var(--ads-border-focused); stroke-width: 3; }
.mp-node.mp-current .mp-box { animation: mp-beat .65s ease-out; }
@keyframes mp-beat { 0% { stroke-width: 7; } 100% { stroke-width: 3; } }
.mp-tip { position: absolute; pointer-events: none; background: var(--ads-color-text);
  color: var(--ads-surface); font-size: 13px; padding: 6px 9px; border-radius: 2px;
  max-width: 280px; opacity: 0; transition: opacity .12s; z-index: 5; line-height: 1.4; }
.mp-panel { border: 1px solid var(--ads-border); border-left: 0;
  background: var(--ads-surface-raised);
  padding: var(--ads-space-200); font-size: 14px; display: none; overflow-y: auto;
  max-height: 85vh; border-radius: 0 var(--ads-radius-medium) var(--ads-radius-medium) 0;
  overflow-wrap: anywhere; }
.mp-stage.mp-open .mp-panel { display: block; }
.mp-panel h3 { margin: 2px 32px 4px 0; font-size: 18px; line-height: 1.25; }
.mp-panel h4 { margin: var(--ads-space-200) 0 4px; font-size: 13px;
  color: var(--ads-color-text-subtle); font-weight: 600; }
.mp-panel p { margin: 6px 0; }
.mp-panel ul { margin: 4px 0; padding-left: 18px; }
.mp-panel dl { margin: 10px 0; display: grid; grid-template-columns: 70px 1fr; gap: 4px 10px; }
.mp-panel dt { color: var(--ads-color-text-subtlest); }
.mp-panel dd { margin: 0; }
.mp-close { position: absolute; right: 10px; top: 8px; border: 0; background: none;
  color: var(--ads-color-text-subtle); font-size: 22px; line-height: 1; cursor: pointer;
  padding: 4px 8px; border-radius: 2px; }
.mp-panel-inner { position: relative; }
/* In the page's own sidebar (the map page), the panel is just its contents. */
.cc-side .mp-panel { display: block; border: 0; border-radius: 0; background: none; padding: 0;
  max-height: none !important; overflow: visible; }
.cc-side .mp-panel h3 { font-size: 22px; line-height: 1.2; letter-spacing: -.02em;
  font-weight: 600; margin-right: 72px; }
.cc-side .mp-panel h4 { font-size: 15px; color: var(--ads-color-text); margin-top: 22px; }
.cc-side .mp-close { right: 34px; top: -8px; }
.cc-side .mp-panel .mp-summary p:first-child { font-size: 17px; line-height: 25px; }
@media not all and (max-width: room(820)) { .mp-summary--narrow { display: none; } }
.mp-answer { margin-top: var(--ads-space-100); }
.mp-answer fieldset { border: 0; margin: 0; padding: 0; min-width: 0; }
.mp-answer label.mp-pick { display: grid; grid-template-columns: 16px 1fr; gap: 0 12px;
  align-items: start; padding: 10px 0; border-top: 1px solid var(--ads-border); cursor: pointer; }
.mp-answer .mp-pick:last-child { border-bottom: 1px solid var(--ads-border); }
.mp-answer .mp-pick input { margin: 4px 0 0; }
.mp-answer .mp-pick b { font-weight: 600; }
.mp-answer .mp-pick span { display: block; color: var(--ads-color-text-subtle); }
.mp-answer .mp-words { margin-top: 10px; }
.mp-status { display: inline-flex; align-items: center; gap: 5px; font-weight: 650;
  font-size: 13px; }
.mp-go { border: 0; background: none; color: var(--ads-color-link); padding: 0; font: inherit;
  cursor: pointer; text-align: left; text-decoration: underline; text-underline-offset: 2px; }
.mp-decision > :first-child { margin-top: 0; }
.mp-panel textarea { width: 100%; box-sizing: border-box; }
.mp-legend { display: flex; flex-wrap: wrap; gap: var(--ads-space-100) var(--ads-space-200);
  font-size: 12px; color: var(--ads-color-text-subtle); align-items: center; }
.mp-legend svg { vertical-align: middle; }
.mp-legend span { display: inline-flex; gap: 6px; align-items: center; }
.mp-live { font-size: 13px; color: var(--ads-color-text-subtle); min-height: 20px; margin: 0; }
.mp-table td, .mp-table th { font-size: 14px; }
.mp-table td { overflow-wrap: anywhere; }
.mp-details > summary { cursor: pointer; color: var(--ads-color-link); font-weight: 600; }
.mp-details[open] > summary { margin-bottom: var(--ads-space-150); }
.mp-sources { font-size: 13px; color: var(--ads-color-text-subtle); }
.mp-sources a + a::before, .mp-sources span + span::before { content: ""; }
@media (max-width: room(820)) {
  .cc-side .mp-close { display: none; }
}
@media (max-width: room(980)) {
  .mp-stage.mp-open { grid-template-columns: minmax(0, 1fr); }
  .mp-stage.mp-open .mp-mapwrap { border-radius: var(--ads-radius-medium); }
  .mp-stage.mp-open .mp-panel { border-left: 1px solid var(--ads-border);
    border-radius: var(--ads-radius-medium); margin-top: var(--ads-space-150); max-height: none; }
}
@media (prefers-reduced-motion: reduce) {
  .mp-edge, .mp-node, .mp-edge-label, .mp-tip { transition: none; }
  .mp-node.mp-current .mp-box { animation: none; }
}
"""
)

_MAP_SCRIPT = r"""
(function () {
  var data = JSON.parse(document.getElementById('mp-data').textContent);
  var NS = 'http://www.w3.org/2000/svg';
  var W = 232, H = 64, PAD = 8, LANE_W = W + 2 * PAD, X0 = 14, ROW0 = 76, STEP = 94;
  // Room between lanes for the reasons on the arrows, as far as the page's width allows.
  var lanes = data.lanes.length;
  var GAP = lanes < 2 ? 28 : Math.max(28, Math.min(112, (1240 - lanes * LANE_W) / (lanes - 1)));
  var svg = document.getElementById('mp-map');
  var stage = document.getElementById('mp-stage');
  var wrap = document.getElementById('mp-mapwrap');
  var panel = document.getElementById('mp-panel');
  var side = panel.closest('.cc-side');  // the map page's own sidebar, when it has one
  var rest = panel.cloneNode(true);  // what the panel says while nothing is picked
  var tip = document.getElementById('mp-tip');
  var live = document.getElementById('mp-live');
  var reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  var byId = {}, status = {}, laneAt = {}, lane = {};
  data.nodes.forEach(function (n) { byId[n.id] = n; });
  data.statuses.forEach(function (s) { status[s.id] = s; });
  data.lanes.forEach(function (l, i) { laneAt[l.id] = i; lane[l.id] = l; });

  function el(tag, attrs, parent) {
    var e = document.createElementNS(NS, tag);
    Object.keys(attrs || {}).forEach(function (k) { e.setAttribute(k, attrs[k]); });
    if (parent) parent.appendChild(e);
    return e;
  }
  function h(tag, attrs, kids) {
    var e = document.createElement(tag);
    Object.keys(attrs || {}).forEach(function (k) {
      if (k === 'text') e.textContent = attrs[k];
      else if (k === 'cls') e.className = attrs[k];
      else e.setAttribute(k, attrs[k]);
    });
    (kids || []).forEach(function (c) {
      if (c === null || c === undefined) return;
      e.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
    });
    return e;
  }
  function safeUrl(u) { return /^https:\/\/[^\s]+$/.test(u) || /^\/(?![\/\\])[^\s]*$/.test(u); }
  function fit(t, max) {
    try {
      if (t.getComputedTextLength() > max) {
        t.setAttribute('textLength', max);
        t.setAttribute('lengthAdjust', 'spacingAndGlyphs');
      }
    } catch (e) {}
  }

  // ------------------------------------------------------------------ the drawing
  var maxRow = 0;
  data.nodes.forEach(function (n) { maxRow = Math.max(maxRow, n.row); });
  var width = X0 * 2 + data.lanes.length * LANE_W + (data.lanes.length - 1) * GAP;
  var height = ROW0 + maxRow * STEP + H + 32;
  svg.setAttribute('viewBox', '0 0 ' + width + ' ' + height);
  function laneX(id) { return X0 + laneAt[id] * (LANE_W + GAP); }
  function pos(n) { return { x: laneX(n.lane) + PAD, y: ROW0 + n.row * STEP }; }

  var defs = el('defs', {}, svg);
  ['flow', 'feeds', 'blocks', 'decides', 'hi'].forEach(function (k) {
    var m = el('marker', { id: 'mp-arr-' + k, viewBox: '0 0 10 10', refX: '9', refY: '5',
      markerWidth: '7', markerHeight: '7', orient: 'auto-start-reverse' }, defs);
    el('path', { d: 'M0,0 L10,5 L0,10 z', 'class': 'mp-arrow mp-arrow--' + k }, m);
  });
  data.lanes.forEach(function (l) {
    var x = laneX(l.id);
    el('rect', { 'class': 'mp-lane', x: x, y: 14, width: LANE_W, height: height - 28, rx: 2 }, svg);
    var t = el('text', { 'class': 'mp-lane-title', x: x + 14, y: 38 }, svg);
    t.textContent = l.title; fit(t, LANE_W - 24);
    if (l.sub) {
      var s = el('text', { 'class': 'mp-lane-sub', x: x + 14, y: 56 }, svg);
      s.textContent = l.sub; fit(s, LANE_W - 24);
    }
  });

  var edgeG = el('g', {}, svg), edgeEls = [];
  var lastLane = data.lanes.length ? data.lanes[data.lanes.length - 1].id : null;
  data.edges.forEach(function (e) {
    var a = byId[e.from], b = byId[e.to], A = pos(a), B = pos(b), x1, y1, x2, y2, d;
    if (a.lane === b.lane) {
      if (Math.abs(a.row - b.row) > 1) {
        var last = a.lane === lastLane, side = last ? 0 : W, bow = last ? -40 : 40;
        x1 = A.x + side; x2 = B.x + side; y1 = A.y + H / 2; y2 = B.y + H / 2;
        d = 'M' + x1 + ',' + y1 + ' C' + (x1 + bow) + ',' + y1 + ' ' + (x2 + bow) + ',' + y2 +
          ' ' + x2 + ',' + y2;
      } else {
        x1 = A.x + W / 2; x2 = B.x + W / 2;
        var down = B.y > A.y;
        y1 = down ? A.y + H : A.y; y2 = down ? B.y : B.y + H;
        d = 'M' + x1 + ',' + y1 + ' C' + x1 + ',' + (y1 + y2) / 2 + ' ' + x2 + ',' + (y1 + y2) / 2 +
          ' ' + x2 + ',' + y2;
      }
    } else {
      var ltr = A.x < B.x;
      x1 = ltr ? A.x + W : A.x; y1 = A.y + H / 2;
      x2 = ltr ? B.x : B.x + W; y2 = B.y + H / 2;
      var dx = Math.max(50, Math.abs(x2 - x1) * 0.45) * (ltr ? 1 : -1);
      d = 'M' + x1 + ',' + y1 + ' C' + (x1 + dx) + ',' + y1 + ' ' + (x2 - dx) + ',' + y2 + ' ' +
        x2 + ',' + y2;
    }
    var p = el('path', { 'class': 'mp-edge mp-edge--' + e.kind, d: d,
      'marker-end': 'url(#mp-arr-' + e.kind + ')' }, edgeG);
    edgeEls.push({ a: e.from, b: e.to, kind: e.kind, reason: e.reason, p: p });
  });

  var nodeG = el('g', {}, svg), nodeEls = {};
  var ordered = data.nodes.slice().sort(function (m, n) {
    return (laneAt[m.lane] - laneAt[n.lane]) || (m.row - n.row);
  });
  ordered.forEach(function (n) {
    var P = pos(n), s = status[n.status];
    var label = n.title + ', ' + s.label + (n.sub ? '. ' + n.sub : '') +
      (n.changed ? '. Changed since you last looked' : '') +
      (n.decision ? '. Has a decision for you' : '');
    var g = el('g', { 'class': 'mp-node mp-tone-' + s.tone, tabindex: '0', role: 'button',
      'aria-label': label, 'data-node': n.id,
      transform: 'translate(' + P.x + ',' + P.y + ')' }, nodeG);
    el('rect', { 'class': 'mp-box', width: W, height: H, rx: 2 }, g);
    el('rect', { 'class': 'mp-bar', x: 0, y: 8, width: 4, height: H - 16, rx: 2 }, g);
    var t = el('text', { 'class': 'mp-t', x: 16, y: 22 }, g);
    t.textContent = n.title;
    if (n.sub) {
      var sub = el('text', { 'class': 'mp-s', x: 16, y: 39 }, g);
      sub.textContent = n.sub;
    }
    var st = el('text', { 'class': 'mp-st', x: 16, y: 55 }, g);
    el('tspan', { 'class': 'mp-icon' }, st).textContent = s.icon + ' ';
    el('tspan', {}, st).textContent = s.label;
    if (n.changed) {
      var c = el('circle', { 'class': 'mp-mark-changed', cx: W - 13, cy: 13, r: 5.5 }, g);
      el('title', {}, c).textContent = 'Changed since you last looked';
    }
    if (n.decision) {
      var dm = el('path', { 'class': 'mp-mark-decision',
        d: 'M' + (W - 13) + ',' + (H - 21) + ' l7,7 l-7,7 l-7,-7 z' }, g);
      el('title', {}, dm).textContent = n.card && n.card.status === 'open' ?
        'A decision waits on you' : 'A decision';
    }
    nodeEls[n.id] = g;
    fit(t, W - 40);
    if (n.sub) fit(g.querySelector('.mp-s'), W - 40);
    g.addEventListener('mouseenter', function (ev) { hoverId = n.id; paint(); showTip(n, ev); });
    g.addEventListener('mousemove', moveTip);
    g.addEventListener('mouseleave', function () { hoverId = null; paint(); hideTip(); });
    g.addEventListener('focus', function () { hoverId = n.id; paint(); });
    g.addEventListener('blur', function () { hoverId = null; paint(); });
    g.addEventListener('click', function () { select(n.id); });
    g.addEventListener('keydown', function (ev) {
      if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); select(n.id); return; }
      var dir = { ArrowUp: 'up', ArrowDown: 'down', ArrowLeft: 'left',
        ArrowRight: 'right' }[ev.key];
      if (dir) { ev.preventDefault(); move(n, dir); }
    });
  });
  var labelG = el('g', {}, svg);
  edgeEls.forEach(function (e) {
    var mid = e.p.getPointAtLength(e.p.getTotalLength() / 2);
    var upright = byId[e.a].lane === byId[e.b].lane;
    e.t = el('text', { 'class': 'mp-edge-label', x: mid.x, y: mid.y + (upright ? 4 : -6),
      'text-anchor': 'middle' },
      labelG);
    e.t.textContent = e.reason;
  });

  // ------------------------------------------------------------------ state
  var active = {}, owner = '', query = '', selected = null, hoverId = null, walk = null;
  data.statuses.forEach(function (s) { active[s.id] = true; });
  var hay = {};
  data.nodes.forEach(function (n) {
    hay[n.id] = [n.title, n.sub, n.desc, n.evidence, n.owners.join(' '),
      n.links.map(function (l) { return l.label; }).join(' ')].join(' ').toLowerCase();
  });
  var rowEls = {};
  Array.prototype.forEach.call(document.querySelectorAll('tr[data-node]'), function (tr) {
    rowEls[tr.getAttribute('data-node')] = tr;
  });
  function visible(n) {
    return active[n.status] && (!owner || n.owners.indexOf(owner) >= 0) &&
      (!query || hay[n.id].indexOf(query) >= 0);
  }
  function neighbors(id) {
    var out = {}; out[id] = true;
    edgeEls.forEach(function (e) {
      if (e.a === id || e.b === id) { out[e.a] = true; out[e.b] = true; }
    });
    return out;
  }
  function paint() {
    var focus = walk ? null : (hoverId || selected);
    var nb = focus ? neighbors(focus) : null;
    data.nodes.forEach(function (n) {
      var g = nodeEls[n.id], vis = visible(n);
      var lit = walk ? !!walk.nodes[n.id] : vis && (!nb || nb[n.id]);
      g.classList.toggle('mp-dim', !lit);
      g.classList.toggle('mp-sel', n.id === selected);
      g.classList.toggle('mp-pulse', !!walk && !!walk.nodes[n.id]);
      g.classList.toggle('mp-current', !!walk && walk.current === n.id);
      if (rowEls[n.id]) rowEls[n.id].hidden = !vis;
    });
    edgeEls.forEach(function (e, i) {
      var on, dim;
      if (walk) { on = !!walk.edges[i]; dim = !on; }
      else {
        var both = visible(byId[e.a]) && visible(byId[e.b]);
        on = !!focus && (e.a === focus || e.b === focus);
        dim = !both || (!!focus && !on);
      }
      e.p.classList.toggle('mp-hi', on);
      e.p.classList.toggle('mp-dim', dim);
      e.t.classList.toggle('mp-show', on);
      e.p.setAttribute('marker-end', 'url(#mp-arr-' + (on ? 'hi' : e.kind) + ')');
    });
  }
  function announce(text) { live.textContent = text; }
  function countShown() {
    var shown = data.nodes.filter(visible).length;
    announce(shown === data.nodes.length ? '' :
      'Showing ' + shown + ' of ' + data.nodes.length + ' pieces.');
  }

  // ------------------------------------------------------------------ tooltip
  function showTip(n, ev) {
    var s = status[n.status];
    tip.textContent = '';
    tip.appendChild(h('strong', { text: n.title }));
    tip.appendChild(h('div', { text: s.icon + ' ' + s.label + (n.sub ? ' · ' + n.sub : '') }));
    if (n.owners.length) tip.appendChild(h('div', { text: n.owners.join(', ') }));
    tip.style.opacity = 1; moveTip(ev);
  }
  function moveTip(ev) {
    var r = stage.getBoundingClientRect();
    var x = ev.clientX - r.left + 14, y = ev.clientY - r.top + 14;
    if (x + 290 > r.width) x -= 310;
    tip.style.left = Math.max(0, x) + 'px'; tip.style.top = y + 'px';
  }
  function hideTip() { tip.style.opacity = 0; }

  // ------------------------------------------------------------------ the panel
  function relList(list, other) {
    if (!list.length) return h('p', { cls: 'ads-subtlest', text: 'Nothing on this map.' });
    return h('ul', {}, list.map(function (e) {
      var b = h('button', { type: 'button', cls: 'mp-go', text: byId[e[other]].title });
      b.addEventListener('click', function () { select(e[other]); nodeEls[e[other]].focus(); });
      return h('li', {}, [b, ' ', h('span', { cls: 'ads-subtlest', text: '(' + e.reason + ')' })]);
    }));
  }
  function decisionBlock(n) {
    var d = n.decision, kids = [h('p', {}, [h('strong', { text: d.question })])];
    kids.push(h('ul', {}, d.options.map(function (o) {
      return h('li', {}, [o.label,
        o.value === d.recommend ? h('span', { cls: 'ads-subtlest', text: ' (recommended)' }) : null,
        o.description ? h('div', { cls: 'ads-subtlest ads-small', text: o.description }) : null]);
    })));
    var c = n.card;
    if (data.static && c && (c.status === 'open' || c.status === 'put_aside')) {
      kids.push(h('p', { text: c.status === 'open' ? 'Not answered yet.' :
        'Put aside; not answered yet.' }));
    } else if (c && (c.status === 'open' || c.status === 'put_aside')) {
      if (data.answerUrl) {
        kids = [kids[0], answerForm(n, d, c)];
        if (c.status === 'put_aside') kids.push(h('p', { cls: 'ads-subtlest',
          text: 'You put this aside.' }));
      }
      var a = h('a', { href: '/#card=' + encodeURIComponent(c.key), text: 'Open it on your desk' });
      kids.push(h('p', {}, [a]));
    } else if (c && c.status === 'answered') {
      kids.push(h('p', { text: 'You answered: ' + c.said }));
    } else if (c && c.status === 'declined') {
      kids.push(h('p', { text: 'You declined it.' }));
    } else {
      kids.push(h('p', { cls: 'ads-subtlest', text: 'Not on the deck.' }));
    }
    return h('div', { cls: 'mp-decision' }, kids);
  }
  /** The decision's card, answered from here: the same answer the desk would send. */
  function answerForm(n, d, c) {
    var name = 'mp-pick-' + n.id;
    function pick(value, label, description, recommended) {
      return h('label', { cls: 'mp-pick' }, [
        h('input', { type: 'radio', name: name, value: value }),
        h('div', {}, [h('b', { text: label + (recommended ? ' (recommended)' : '') }),
          description ? h('span', { text: description }) : null])]);
    }
    var picks = d.options.map(function (o) {
      return pick(o.value, o.label, o.description, o.value === d.recommend);
    });
    picks.push(pick('', 'Something else', 'Write your own answer.', false));
    var words = h('textarea', { cls: 'ads-textarea mp-words', rows: '2', hidden: '',
      'aria-label': 'Your answer' });
    var btn = h('button', { type: 'submit', cls: 'ads-btn ads-btn--primary', text: 'Submit' });
    var st = h('p', { cls: 'ads-form__status', role: 'status' });
    var set = h('fieldset', {}, [h('legend', { cls: 'cc-sr', text: d.question })].concat(picks));
    var f = h('form', { cls: 'mp-answer' }, [set, words,
      h('div', { cls: 'ads-form__actions' }, [btn]), st]);
    function picked() { return f.querySelector('input[name="' + name + '"]:checked'); }
    f.addEventListener('change', function () {
      var p = picked();
      words.hidden = !p || p.value !== '';
      st.textContent = '';
    });
    f.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var p = picked(), own = words.value.trim();
      if (!p) { st.textContent = 'Pick an answer first.'; return; }
      if (!p.value && !own) { st.textContent = 'Write your answer first.'; return; }
      btn.disabled = true; st.textContent = 'Sending…';
      mm.post(data.answerUrl, p.value ? { key: c.key, action: 'answer', value: p.value }
        : { key: c.key, action: 'written', written: own })
        .then(function (r) {
          if (!r.ok) {
            st.textContent = r.error || 'That did not go through.';
            btn.disabled = false;
            return;
          }
          mm.flash('Answered. The manager will pick it up.', 'success');
          location.reload();
        });
    });
    return f;
  }
  function commentForm(n) {
    var area = h('textarea', { cls: 'ads-textarea', id: 'mp-comment', rows: '3' });
    var btn = h('button', { type: 'submit', cls: 'ads-btn', text: 'Comment' });
    var st = h('p', { cls: 'ads-form__status', role: 'status' });
    var f = h('form', { cls: 'ads-form' }, [
      h('label', { cls: 'ads-label', 'for': 'mp-comment', text: 'Comment on this piece' }),
      area, h('div', { cls: 'ads-form__actions' }, [btn]), st]);
    f.addEventListener('submit', function (ev) {
      ev.preventDefault();
      var text = area.value.trim();
      if (!text) { st.textContent = 'Write a comment first.'; return; }
      btn.disabled = true; st.textContent = 'Sending…';
      mm.post(data.commentUrl, { node: n.id, body: text })
        .then(function (r) {
          if (!r.ok) {
            st.textContent = r.error || 'That did not go through.';
            btn.disabled = false;
            return;
          }
          mm.flash('Comment sent. The manager will reply under it.');
          location.reload();
        });
    });
    return f;
  }
  function renderPanel(id) {
    var n = byId[id], s = status[n.status];
    var ups = edgeEls.filter(function (e) { return e.b === id; });
    var downs = edgeEls.filter(function (e) { return e.a === id; });
    var close = h('button', { type: 'button', cls: 'mp-close', 'aria-label': 'Close details',
      text: '×' });
    close.addEventListener('click', function () { closePanel(true); });
    var kids = [close, h('h3', { id: 'mp-panel-title', text: n.title }),
      h('div', {}, [h('span', { cls: 'mp-status mp-tone-' + s.tone }, [
        h('span', { cls: 'mp-icon', text: s.icon }), s.label]),
        n.changed ? h('span', { cls: 'ads-lozenge ads-lozenge--moved',
          text: 'Changed since you last looked' }) : null])];
    if (n.sub) kids.push(h('p', { cls: 'ads-subtlest', text: n.sub }));
    if (n.desc) kids.push(h('p', { text: n.desc }));
    kids.push(h('dl', {}, [h('dt', { text: 'Lane' }), h('dd', { text: lane[n.lane].title }),
      h('dt', { text: 'Owners' }),
      h('dd', { text: n.owners.length ? n.owners.join(', ') : 'Nobody named' })]));
    if (n.evidence) {
      kids.push(h('h4', { text: 'Evidence' }));
      kids.push(h('p', { text: n.evidence }));
    }
    if (n.decision) { kids.push(h('h4', { text: 'Decision' })); kids.push(decisionBlock(n)); }
    var links = n.links.filter(function (l) { return safeUrl(l.url); });
    if (links.length) {
      kids.push(h('h4', { text: 'Links' }));
      kids.push(h('ul', {}, links.map(function (l) {
        var ext = l.url.charAt(0) !== '/';
        if (data.static && !ext) {
          return h('li', {}, [l.label,
            h('span', { cls: 'ads-subtlest', text: ' (in Middle Manager)' })]);
        }
        var a = h('a', { href: l.url, text: l.label });
        if (ext) { a.target = '_blank'; a.rel = 'noopener noreferrer'; }
        return h('li', {}, [a]);
      })));
    }
    kids.push(h('h4', { text: 'Comes from' })); kids.push(relList(ups, 'a'));
    kids.push(h('h4', { text: 'Leads to' })); kids.push(relList(downs, 'b'));
    if (data.comments !== false) kids.push(h('h4', { text: 'Comments' }));
    if (n.comments.length) {
      kids.push(h('ul', { cls: 'cc-list ads-stack' }, n.comments.map(function (c) {
        return h('li', { cls: 'cc-comment' }, [
          h('div', {}, [h('strong', { text: 'You' }), ' ',
            h('span', { cls: 'ads-subtlest ads-small', text: c.when })]),
          h('div', { text: c.body }),
          c.reply ? h('div', { cls: 'cc-comment__reply' },
            [h('strong', { text: 'Manager: ' }), c.reply])
            : h('div', { cls: 'ads-subtlest ads-small', text: 'Waiting on the manager' })]);
      })));
    }
    if (data.comments !== false) kids.push(commentForm(n));
    panel.textContent = '';
    panel.appendChild(h('div', { cls: 'mp-panel-inner' }, kids));
    panel.setAttribute('aria-labelledby', 'mp-panel-title');
  }
  // With the panel open beside it, the map may shrink further before it scrolls, so
  // the first lane stays in view where the width allows; the panel is never taller
  // than the map, so no empty space opens under it. (The width is MAP_CSS's 980px of room.)
  var wide = window.matchMedia('(min-width: __MAP_BESIDE__px)');
  function fitOpen() {
    var beside = !!selected && wide.matches;
    svg.style.minWidth = Math.round(width * (side || beside ? 0.72 : 0.85)) + 'px';
    if (side) return;
    panel.style.maxHeight = beside ? Math.max(wrap.offsetHeight, 320) + 'px' : '';
  }
  function reveal(id) {
    var r = nodeEls[id].getBoundingClientRect(), wr = wrap.getBoundingClientRect();
    if (r.right > wr.right) wrap.scrollLeft += r.right - wr.right + 16;
    else if (r.left < wr.left) wrap.scrollLeft -= wr.left - r.left + 16;
  }
  window.addEventListener('resize', fitOpen);
  function select(id, fromHash) {
    if (!byId[id]) return;
    selected = id; renderPanel(id);
    if (side) { side.querySelector('.cc-side__body').scrollTop = 0; mm.side.open('right'); }
    else stage.classList.add('mp-open');
    if (!fromHash) setHash('#node=' + encodeURIComponent(id));
    paint(); fitOpen(); reveal(id);
  }
  function closePanel(refocus) {
    var was = selected;
    selected = null; stage.classList.remove('mp-open'); panel.textContent = '';
    if (side) {
      Array.prototype.forEach.call(rest.cloneNode(true).childNodes, function (c) {
        panel.appendChild(c.cloneNode(true));
      });
      mm.side.close('right');
    }
    setHash(location.pathname + location.search);
    paint(); fitOpen();
    if (refocus && was && nodeEls[was]) nodeEls[was].focus();
  }
  // A copy opened from disk, or framed in an exported proposal, may refuse a new URL.
  function setHash(url) { try { history.replaceState(null, '', url); } catch (e) {} }
  function fromHash() {
    var m = /(?:^#|&)node=([^&]+)/.exec(location.hash || '');
    if (!m) return;
    var id = decodeURIComponent(m[1]);
    if (!byId[id]) return;
    select(id, true);
  }
  window.addEventListener('hashchange', fromHash);

  function move(n, dir) {
    var cands;
    if (dir === 'up' || dir === 'down') {
      cands = data.nodes.filter(function (m) {
        return m.lane === n.lane && (dir === 'up' ? m.row < n.row : m.row > n.row);
      });
    } else {
      var step = dir === 'left' ? -1 : 1;
      for (var i = laneAt[n.lane] + step; i >= 0 && i < data.lanes.length; i += step) {
        var id = data.lanes[i].id;
        cands = data.nodes.filter(function (m) { return m.lane === id; });
        if (cands.length) break;
      }
    }
    if (!cands || !cands.length) return;
    cands.sort(function (a, b) { return Math.abs(a.row - n.row) - Math.abs(b.row - n.row); });
    nodeEls[cands[0].id].focus();
  }

  // ------------------------------------------------------------------ filters
  Array.prototype.forEach.call(document.querySelectorAll('.mp-chip'), function (b) {
    b.addEventListener('click', function () {
      var on = b.getAttribute('aria-pressed') === 'true';
      b.setAttribute('aria-pressed', String(!on));
      active[b.getAttribute('data-status')] = !on;
      paint(); countShown();
    });
  });
  var ownerSel = document.getElementById('mp-owner');
  if (ownerSel) {
    ownerSel.addEventListener('change', function () {
      owner = ownerSel.value; paint(); countShown();
    });
  }
  var q = document.getElementById('mp-q');
  q.addEventListener('input', function () {
    query = q.value.trim().toLowerCase(); paint(); countShown();
  });

  // ------------------------------------------------------------------ walks
  var walkBtns = {};
  function stopWalk() {
    if (!walk) return;
    clearTimeout(walk.timer);
    if (walkBtns[walk.id]) walkBtns[walk.id].setAttribute('aria-pressed', 'false');
    walk = null; announce(''); paint();
  }
  function startWalk(w) {
    var again = walk && walk.id === w.id;
    stopWalk();
    if (again) return;
    hideTip();
    walk = { id: w.id, nodes: {}, edges: {}, current: null, timer: null };
    walkBtns[w.id].setAttribute('aria-pressed', 'true');
    var names = w.path.map(function (id) { return byId[id].title; });
    announce(w.label + ': ' + names.join(w.mode === 'path' ? ' → ' : ', ') +
      '. Press Escape to stop.');
    if (w.mode === 'spotlight') {
      w.path.forEach(function (id) { walk.nodes[id] = true; });
      edgeEls.forEach(function (e, i) {
        if (walk.nodes[e.a] && walk.nodes[e.b]) walk.edges[i] = true;
      });
      paint(); return;
    }
    var i = 0, mine = walk;
    function step() {
      if (walk !== mine) return;
      var id = w.path[i];
      walk.nodes[id] = true; walk.current = id;
      if (i > 0) {
        var prev = w.path[i - 1];
        edgeEls.forEach(function (e, k) {
          if ((e.a === prev && e.b === id) || (e.a === id && e.b === prev)) walk.edges[k] = true;
        });
      }
      i++;
      if (i < w.path.length) {
        if (reduce) { step(); return; }
        paint(); walk.timer = setTimeout(step, 650);
      } else { if (reduce) walk.current = null; paint(); }
    }
    step();
  }
  data.walks.forEach(function (w) {
    var b = document.querySelector('[data-walk="' + w.id + '"]');
    if (!b) return;
    walkBtns[w.id] = b;
    b.addEventListener('click', function () { startWalk(w); });
  });
  document.getElementById('mp-reset').addEventListener('click', function () {
    stopWalk();
    data.statuses.forEach(function (s) { active[s.id] = true; });
    Array.prototype.forEach.call(document.querySelectorAll('.mp-chip'), function (c) {
      c.setAttribute('aria-pressed', 'true');
    });
    owner = ''; if (ownerSel) ownerSel.value = '';
    query = ''; q.value = '';
    if (selected) closePanel(false);
    paint(); announce('');
  });
  document.addEventListener('keydown', function (ev) {
    if (ev.key !== 'Escape') return;
    var t = ev.target && ev.target.tagName;
    if (t === 'TEXTAREA' || t === 'INPUT' || t === 'SELECT') return;
    if (walk) { stopWalk(); return; }
    if (selected) closePanel(true);
  });

  fitOpen();
  paint();
  fromHash();
})();
""".replace("__MAP_BESIDE__", str(shell.window_at(980) + 1))


# --------------------------------------------------------------------------- helpers


def _first_sentence(text: str) -> str:
    match = re.match(r"(.+?[.!?])(\s|$)", text.strip(), re.S)
    return (match.group(1) if match else text).strip()


def _status_counts(spec: dict[str, Any]) -> str:
    counts: dict[str, int] = {}
    for n in spec["nodes"]:
        counts[n["status"]] = counts.get(n["status"], 0) + 1
    out = []
    for s in spec["statuses"]:
        if counts.get(s["id"]):
            out.append(
                f'<span class="mp-count mp-tone-{esc(s["tone"])}"><span class="mp-icon" '
                f'aria-hidden="true">{esc(s["icon"])}</span>{esc(s["label"])} '
                f"{counts[s['id']]}</span>"
            )
    return "".join(out)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'s' if n != 1 else ''}"


def _json_script(data: Any) -> str:
    """JSON that is safe inside a ``<script>`` element whatever the strings hold."""
    text = json.dumps(data, ensure_ascii=True)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def _link(label: str, url: str | None) -> str:
    if not url or not maps.safe_url(url):
        return f"<span>{esc(label)}</span>"
    external = "" if url.startswith("/") else ' target="_blank" rel="noopener noreferrer"'
    return f'<a href="{esc(url)}"{external}>{esc(label)}</a>'


def _said(card: sqlite3.Row, node: dict[str, Any]) -> str:
    if card["written"]:
        return card["written"]
    labels = {o["value"]: o["label"] for o in node["decision"]["options"]}
    return labels.get(card["answer"], card["answer"] or "")


# --------------------------------------------------------------------------- pages


def _maps_page(req: Request) -> Response:
    cut = paging.paged(req, maps.list_maps(req.conn))
    rows = cut.items
    if rows:
        lis = []
        for row in rows:
            spec = maps.spec_of(row)
            changed = len(maps.changed_since_viewed(row))
            waiting = maps.open_decisions(req.conn, row)
            open_comments = maps.unresolved_count(req.conn, row["id"])
            tags = []
            if row["viewed_revision"] == 0:
                tags.append('<span class="ads-lozenge ads-lozenge--new">New</span>')
            elif changed:
                tags.append(
                    f'<span class="ads-lozenge ads-lozenge--moved">'
                    f"{_plural(changed, 'piece')} changed</span>"
                )
            if waiting:
                tags.append(
                    f'<span class="ads-lozenge ads-lozenge--inprogress">'
                    f"{_plural(waiting, 'decision')} for you</span>"
                )
            if open_comments:
                tags.append(
                    f'<span class="ads-lozenge">{_plural(open_comments, "open comment")}</span>'
                )
            lead = _first_sentence(spec["summary"][0]) if spec["summary"] else ""
            lis.append(
                f'<li><a class="cc-item" href="/maps/{quote(row["key"])}">'
                f"<div><strong>{esc(row['title'])}</strong> {' '.join(tags)}</div>"
                f'<div class="cc-preview">{esc(lead)}</div>'
                f'<div class="cc-item__meta">{_status_counts(spec)}</div>'
                f'<div class="cc-item__meta">revision {int(row["revision"])} · last changed '
                f"{time_tag(row['updated_at'], req.now)}</div></a></li>"
            )
        listing = f'<ul class="cc-list">{"".join(lis)}</ul>{paging.nav(req, cut)}'
    else:
        listing = """<section class="ads-empty"><h2>No maps yet</h2>
<p>When the manager needs to show you how many pieces connect (a proposal with dependencies,
what blocks a launch, why something broke), it draws a map here.</p></section>"""
    body = f"""
<header class="ads-header"><h1>Maps</h1>
<p class="ads-lede">How the pieces connect, drawn by the manager. Hover a box to see what it
touches, click it for the details, and comment on any piece; the manager replies under your
comment. Decisions on a map are cards on your desk.</p>
</header>{listing}"""
    return page(req, active="maps", title="Maps", body=body, css=MAP_CSS)


def _table(
    spec: dict[str, Any],
    changed: set[str],
    cards: dict[str, sqlite3.Row],
    *,
    static: bool = False,
) -> str:
    """The map as a table. ``static`` (an exported copy) names a decision's state, no link."""
    status = {s["id"]: s for s in spec["statuses"]}
    lanes = {lane["id"]: lane for lane in spec["lanes"]}
    titles = {n["id"]: n["title"] for n in spec["nodes"]}
    rows = maps.layout(spec)
    lane_order = {lane["id"]: i for i, lane in enumerate(spec["lanes"])}
    trs = []
    for n in sorted(spec["nodes"], key=lambda n: (lane_order[n["lane"]], rows[n["id"]])):
        s = status[n["status"]]
        out = [
            f"{esc(e['reason'])} → {esc(titles[e['to']])}"
            for e in spec["edges"]
            if e["from"] == n["id"]
        ]
        links = ", ".join(_link(link["label"], link["url"]) for link in n["links"])
        extra = ""
        if n["id"] in changed:
            extra += ' <span class="ads-lozenge ads-lozenge--moved">Changed</span>'
        if n.get("decision"):
            card = cards.get(n["id"])
            href = f"/#card={quote(maps.card_key(spec['key'], n['id']), safe='')}"
            state = (
                f'<a href="{esc(href)}">answer it</a>'
                if card is not None and card["status"] == "open" and not static
                else "not answered yet"
                if card is not None and card["status"] == "open"
                else esc(card["status"] if card is not None else "not on the deck")
            )
            extra += (
                f'<div class="ads-small">Decision: {esc(n["decision"]["question"])} ({state})</div>'
            )
        trs.append(
            f'<tr data-node="{esc(n["id"])}"><td><a href="#node={quote(n["id"])}"><strong>'
            f"{esc(n['title'])}</strong></a>{extra}<br>"
            f'<span class="ads-subtlest">{esc(n["sub"])}</span></td>'
            f"<td>{esc(lanes[n['lane']]['title'])}</td>"
            f'<td><span class="mp-tone-{esc(s["tone"])}"><span class="mp-icon" '
            f'aria-hidden="true">{esc(s["icon"])}</span></span> {esc(s["label"])}</td>'
            f"<td>{esc(', '.join(n['owners'])) or 'Nobody named'}</td>"
            f"<td>{'<br>'.join(out)}</td><td>{links}</td></tr>"
        )
    return (
        '<details class="mp-details"><summary>Show everything as a table</summary>'
        '<div class="ads-table-wrap"><table class="ads-table mp-table"><thead><tr><th>Piece</th>'
        "<th>Lane</th><th>Status</th><th>Owners</th><th>Leads to</th><th>Links</th></tr></thead>"
        f"<tbody>{''.join(trs)}</tbody></table></div></details>"
    )


_LEGEND = """<div class="mp-legend" aria-label="How to read the map">
<span><svg width="34" height="10" aria-hidden="true"><line x1="0" y1="5" x2="34" y2="5"
 class="mp-edge mp-edge--flow"/></svg>the main path</span>
<span><svg width="34" height="10" aria-hidden="true"><line x1="0" y1="5" x2="34" y2="5"
 class="mp-edge mp-edge--feeds"/></svg>feeds</span>
<span><svg width="34" height="10" aria-hidden="true"><line x1="0" y1="5" x2="34" y2="5"
 class="mp-edge mp-edge--blocks"/></svg>blocks</span>
<span><svg width="34" height="10" aria-hidden="true"><line x1="0" y1="5" x2="34" y2="5"
 class="mp-edge mp-edge--decides"/></svg>decides</span>
<span><svg width="12" height="12" aria-hidden="true"><circle cx="6" cy="6" r="5"
 class="mp-mark-changed"/></svg>changed since you last looked</span>
<span><svg width="14" height="14" aria-hidden="true"><path d="M7,0 l7,7 l-7,7 l-7,-7 z"
 class="mp-mark-decision"/></svg>a decision</span>
<span>Arrow keys move between boxes, Enter opens one, Escape closes it.</span>
</div>"""


def map_data(
    spec: dict[str, Any],
    *,
    changed: set[str] | None = None,
    cards: dict[str, sqlite3.Row] | None = None,
    said: dict[str, list[dict[str, Any]]] | None = None,
    comments: bool = True,
) -> dict[str, Any]:
    """What the map script draws: the spec with each node's row, marks and comments."""
    changed, cards, said = changed or set(), cards or {}, said or {}
    rows = maps.layout(spec)
    nodes = []
    for n in spec["nodes"]:
        card = cards.get(n["id"])
        nodes.append(
            {
                **n,
                "row": rows[n["id"]],
                "changed": n["id"] in changed,
                "comments": said.get(n["id"], []),
                "card": None
                if card is None
                else {
                    "key": card["key"],
                    "status": card["status"],
                    "said": _said(card, n) if n.get("decision") else "",
                },
            }
        )
    return {
        "key": spec["key"],
        "statuses": spec["statuses"],
        "lanes": spec["lanes"],
        "nodes": nodes,
        "edges": spec["edges"],
        "walks": spec["walks"],
        "comments": comments,
        # Where the comment box posts; an exported or routine copy has none.
        "commentUrl": f"/api/maps/{quote(spec['key'])}/comment" if comments else None,
        # Where a decision on the map is answered: the deck, the same as its card.
        "answerUrl": "/api/deck/answer" if comments else None,
    }


def explore_html(
    spec: dict[str, Any],
    data: dict[str, Any],
    *,
    changed: set[str] | None = None,
    cards: dict[str, sqlite3.Row] | None = None,
    heading: str = "Explore how the pieces connect",
    panel: bool = True,
) -> str:
    """The interactive map, its controls, legend and table, and the data it draws.

    One per page: the script (``_MAP_SCRIPT``, styled by ``MAP_CSS``) finds it by
    id. A routine's ``map`` view section reuses it this way, without comments.
    ``panel`` is false on a page that puts the details panel in its own sidebar.
    """
    changed, cards = changed or set(), cards or {}
    chips = "".join(
        f'<button type="button" class="mp-chip mp-tone-{esc(s["tone"])}" aria-pressed="true" '
        f'data-status="{esc(s["id"])}"><span class="mp-icon" aria-hidden="true">{esc(s["icon"])}'
        f'</span>{esc(s["label"])} <span class="ads-subtlest">'
        f"{sum(1 for n in spec['nodes'] if n['status'] == s['id'])}</span></button>"
        for s in spec["statuses"]
        if any(n["status"] == s["id"] for n in spec["nodes"])
    )
    owners = sorted({o for n in spec["nodes"] for o in n["owners"]})
    owner_select = (
        '<label>Owner <select id="mp-owner"><option value="">Anyone</option>'
        + "".join(f'<option value="{esc(o)}">{esc(o)}</option>' for o in owners)
        + "</select></label>"
        if owners
        else ""
    )
    walks = "".join(
        f'<button type="button" class="ads-btn ads-btn--sm" aria-pressed="false" '
        f'data-walk="{esc(w["id"])}">{esc(w["label"])}</button>'
        for w in spec["walks"]
    )
    what = (
        "Click it for the\ndetails, its links and a comment box."
        if data.get("comments", True)
        else "Click it for the\ndetails and its links."
    )
    side = '  <aside class="mp-panel" id="mp-panel" aria-live="polite"></aside>\n' if panel else ""
    return f"""<section class="ads-section" aria-labelledby="mp-explore">
<h2 class="mp-h2" id="mp-explore">{esc(heading)}</h2>
<p class="ads-subtlest">Hover or focus a box to light up what it touches and why. {what}
Filter by status, owner or words, or run a walk.</p>
<div class="mp-controls" role="toolbar" aria-label="Map filters and walks">
  <div class="mp-chips" role="group" aria-label="Show statuses">{chips}</div>
  {owner_select}
  <input type="search" id="mp-q" placeholder="Search the map" aria-label="Search the map">
  <span class="mp-spacer"></span>
  <div class="mp-walks" role="group" aria-label="Walks">{walks}
  <button type="button" class="ads-btn ads-btn--sm ads-btn--subtle" id="mp-reset">Reset</button>
  </div>
</div>
<p class="mp-live" id="mp-live" aria-live="polite"></p>
<div class="mp-stage" id="mp-stage">
  <div class="mp-mapwrap" id="mp-mapwrap"><svg id="mp-map" role="group"
    aria-label="{esc(spec["title"])}"></svg></div>
{side}  <div class="mp-tip" id="mp-tip" role="tooltip"></div>
</div>
{_LEGEND}
{_table(spec, changed, cards, static=bool(data.get("static")))}
</section>
<script type="application/json" id="mp-data">{_json_script(data)}</script>"""


def _maps_rail(req: Request, key: str) -> shell.Side | None:
    """The other maps, when there are any."""
    rows = maps.list_maps(req.conn)
    if len(rows) < 2:
        return None
    items = []
    at = next((n for n, row in enumerate(rows) if row["key"] == key), None)
    cut = paging.rail(req, rows, at=at)
    for row in cut.items:
        waiting = maps.open_decisions(req.conn, row)
        fact = f"{_plural(waiting, 'decision')} for you" if waiting else ""
        items.append((f"/maps/{quote(row['key'])}", row["title"], fact, row["key"] == key))
    return shell.Side("Maps", shell.rail("Maps", items) + paging.nav(req, cut, "Maps"))


def _map_page(req: Request) -> Response:
    key = req.match.group("key")
    try:
        row = maps.get(req.conn, key)
    except maps.MapError:
        body = (
            '<section class="ads-empty"><h2>Not found</h2>'
            "<p>There is no map by that name.</p></section>"
        )
        response = page(req, active="maps", title="Not found", body=body)
        response.status = 404
        return response
    spec = maps.spec_of(row)
    changed = maps.changed_since_viewed(row)
    removed = maps.removed_since_viewed(req.conn, row)
    cards = maps.decision_cards(req.conn, row)
    said: dict[str, list[dict[str, Any]]] = {}
    for c in maps.comments(req.conn, key):
        said.setdefault(c["node"], []).append(
            {
                "id": c["id"],
                "body": c["body"],
                "when": wake.ago((req.now - wake.parse_time(c["created_at"])).total_seconds()),
                "reply": c["resolution"] if c["resolved_at"] else None,
            }
        )
    data = map_data(spec, changed=changed, cards=cards, said=said)
    tags = [
        f'<span class="ads-lozenge">revision {int(row["revision"])}</span>',
        f'<span class="ads-lozenge">last changed {time_tag(row["updated_at"], req.now)}</span>',
    ]
    if changed:
        tags.append(
            f'<span class="ads-lozenge ads-lozenge--moved">{_plural(len(changed), "piece")} '
            "changed since you last looked</span>"
        )
    waiting = sum(1 for c in cards.values() if c["status"] == "open")
    if waiting:
        tags.append(
            f'<a class="ads-lozenge ads-lozenge--inprogress" href="/">'
            f"{_plural(waiting, 'decision')} waiting on you</a>"
        )
    removed_html = (
        '<div class="ads-message ads-message--warning"><div class="ads-message__body">'
        "Gone since you last looked: " + esc(", ".join(removed)) + "</div></div>"
        if removed
        else ""
    )
    summary = "".join(f"<p>{esc(p)}</p>" for p in spec["summary"])
    not_verified = (
        '<section class="ads-section"><h2 class="mp-h2">Not verified</h2><ul>'
        + "".join(f"<li>{esc(t)}</li>" for t in spec["not_verified"])
        + "</ul></section>"
        if spec["not_verified"]
        else ""
    )
    sources = (
        '<footer class="mp-sources">Sources: '
        + " · ".join(_link(s["label"], s.get("url")) for s in spec["sources"])
        + "</footer>"
        if spec["sources"]
        else ""
    )
    body = f"""
<nav class="ads-breadcrumbs"><a href="/maps">Maps</a></nav>
<header class="ads-header"><h1>{esc(spec["title"])}</h1>
<div class="ads-row">{"".join(tags)}</div></header>
{removed_html}
<div class="mp-summary mp-summary--narrow">{summary}</div>
{explore_html(spec, data, changed=changed, cards=cards, panel=False)}
{not_verified}
{sources}"""
    details = shell.Side(
        "Details",
        '<div class="mp-panel" id="mp-panel" aria-live="polite"><h2>In short</h2>'
        f'<div class="mp-summary">{summary}</div><p class="ads-subtlest">Pick a piece on the map '
        "to see its details here.</p></div>",
        overlay=True,
    )
    response = page(
        req,
        active="maps",
        title=spec["title"],
        body=body,
        css=MAP_CSS,
        script=_MAP_SCRIPT,
        left=_maps_rail(req, key),
        right=details,
    )
    maps.mark_viewed(req.conn, key)
    return response


def _map_comment(req: Request) -> Response:
    try:
        comment_id = maps.add_comment(
            req.conn, req.match.group("key"), req.form.get("node", ""), req.form.get("body", "")
        )
    except maps.MapError as exc:
        return json_response({"ok": False, "error": str(exc)}, 409)
    return json_response({"ok": True, "comment": comment_id})


_KEY = r"(?P<key>[A-Za-z0-9][A-Za-z0-9._-]{0,63})"
register_nav(NavItem("maps", "Maps", "/maps", 15, maps.attention_count))
register_route("GET", "/maps", _maps_page)
register_route("GET", f"/maps/{_KEY}", _map_page)
register_route("POST", f"/api/maps/{_KEY}/comment", _map_comment)
