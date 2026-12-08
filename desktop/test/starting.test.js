'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const icon = require('../scripts/icon-svg');

const PAGE = fs.readFileSync(path.join(__dirname, '..', 'src', 'starting.html'), 'utf8');

test('the starting page runs no script and keeps its strict policy', () => {
  assert.match(PAGE,
    /<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'">/);
  assert.doesNotMatch(PAGE, /<script|\son[a-z]+=|javascript:/i);
});

test('the starting page draws the app\'s own mark', () => {
  for (const { d } of icon.FAVICON.strokes) assert.ok(PAGE.includes(`d="${d}"`), d);
  assert.ok(PAGE.includes(icon.FAVICON.background));
});

test('the starting page holds still for reduced motion and when a step fails', () => {
  const reduced = PAGE.match(/@media \(prefers-reduced-motion: reduce\) \{([\s\S]*?)\n {2}\}/);
  assert.ok(reduced, 'a reduced-motion block');
  assert.match(reduced[1], /\.stroke \{ animation: none/);
  assert.match(reduced[1], /\.mark \{ animation: none/);
  assert.match(PAGE, /body\[data-state="failed"\] \.mark,\s*body\[data-state="failed"\] \.stroke,\s*body\[data-state="failed"\] \.bar \{ animation: none; \}/);
  assert.match(PAGE, /body\[data-state="failed"\] \.bar \{ display: none; \}/);
  // main.js writes these, so they must stay on the page.
  for (const hook of ['data-title', 'data-detail']) assert.ok(PAGE.includes(hook), hook);
});
