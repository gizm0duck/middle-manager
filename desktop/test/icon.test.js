'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const icon = require('../scripts/icon-svg');

const ROOT = path.join(__dirname, '..');
const WEB_PY = path.join(ROOT, '..', 'src', 'middle_manager', 'command_center', 'web.py');

/** The favicon's artwork as web.py writes it: LOGO_SVG, with {ACCENT} filled in. */
function favicon() {
  const source = fs.readFileSync(WEB_PY, 'utf8');
  const accent = source.match(/^ACCENT = "(#[0-9A-Fa-f]{6})"/m)[1];
  const block = source.match(/^LOGO_SVG = \(\n([\s\S]*?)\n\)/m)[1];
  const svg = [...block.matchAll(/f?'([^']*)'/g)].map((m) => m[1]).join('')
    .replace('{ACCENT}', accent);
  return {
    svg,
    viewBox: svg.match(/viewBox="([^"]+)"/)[1],
    background: svg.match(/<rect [^>]*fill="([^"]+)"/)[1],
    strokes: [...svg.matchAll(/<path d="([^"]+)" fill="none" stroke="([^"]+)" stroke-width="([^"]+)"/g)]
      .map((m) => ({ d: m[1], color: m[2], width: Number(m[3]) })),
  };
}

test('the icon draws the favicon\'s own mark and colors, not a redrawn one', () => {
  const fav = favicon();
  assert.equal(fav.viewBox, `0 0 ${icon.FAVICON.size} ${icon.FAVICON.size}`);
  assert.equal(fav.background, icon.FAVICON.background);
  assert.deepEqual(
    fav.strokes,
    icon.FAVICON.strokes.map(({ d, color }) => ({ d, color, width: icon.FAVICON.strokeWidth })),
  );
  const svg = icon.iconSvg();
  for (const { d, color } of icon.FAVICON.strokes) {
    assert.ok(svg.includes(`d="${d}"`), d);
    assert.ok(svg.includes(`stroke="${color}"`), color);
  }
  // The favicon's 48-unit square is the 824px body, so the mark scales with it.
  assert.ok(svg.includes(`scale(${Number((icon.BODY / icon.FAVICON.size).toFixed(3))})`));
});

test('the body sits on the macOS grid: 824 of 1024, centred, with continuous corners', () => {
  assert.equal(icon.CANVAS, 1024);
  assert.equal(icon.BODY, 824);
  assert.equal(icon.MARGIN, 100);
  const svg = icon.iconSvg();
  assert.ok(svg.includes(`translate(${icon.MARGIN} ${icon.MARGIN})`));
  const d = icon.squirclePath(icon.BODY, icon.RADIUS, icon.SMOOTHING);
  // Four corners, each an arc between two easing curves, and four straight sides.
  assert.equal((d.match(/a/g) || []).length, 4);
  assert.equal((d.match(/c/g) || []).length, 8);
  // Walk the path: every corner must land exactly where the next side begins.
  const p = (1 + icon.SMOOTHING) * icon.RADIUS;
  const tokens = d.match(/[MLcaZ]|-?\d+(\.\d+)?/g);
  let x = 0; let y = 0; let i = 0; let op = null; const seen = [];
  const num = () => Number(tokens[i++]);
  while (i < tokens.length) {
    if (/[MLcaZ]/.test(tokens[i])) op = tokens[i++];
    if (op === 'Z') break;
    if (op === 'M' || op === 'L') { x = num(); y = num(); }
    if (op === 'c') { i += 4; x += num(); y += num(); }
    if (op === 'a') { i += 5; x += num(); y += num(); }
    seen.push([x, y]);
  }
  for (const [px, py] of seen) {
    assert.ok(px >= -0.01 && px <= icon.BODY + 0.01 && py >= -0.01 && py <= icon.BODY + 0.01);
  }
  const near = (a, b) => Math.abs(a - b) < 0.02;
  const ends = [[icon.BODY, p], [icon.BODY - p, icon.BODY], [0, icon.BODY - p], [p, 0]];
  for (const [ex, ey] of ends) {
    assert.ok(seen.some(([px, py]) => near(px, ex) && near(py, ey)), `corner ends at ${ex},${ey}`);
  }
  assert.match(svg, /<feDropShadow [^>]*flood-opacity="0\.3"/);
});

test('the iconset has every size iconutil wants, 16 to 1024 at 1x and 2x', () => {
  // Apple's names: icon_<pt>x<pt>.png, and the same with "@2x" before ".png" at double size.
  const want = [16, 32, 128, 256, 512].flatMap((pt) => [[pt, '', pt], [pt, '@2x', pt * 2]]);
  assert.deepEqual(
    icon.ICONSET.map((e) => [e.name, e.px]),
    want.map(([pt, scale, px]) => [`icon_${pt}x${pt}${scale}.png`, px]),
  );
  assert.deepEqual(icon.ICONSET.map((e) => e.px), [16, 32, 32, 64, 128, 256, 256, 512, 512, 1024]);
});

test('the committed icon files are what `npm run icons` makes', () => {
  assert.equal(fs.readFileSync(path.join(ROOT, 'icons', 'icon.svg'), 'utf8'), icon.iconSvg());
  const png = fs.readFileSync(path.join(ROOT, 'icons', 'icon.png'));
  assert.equal(png.subarray(1, 4).toString(), 'PNG');
  assert.deepEqual([png.readUInt32BE(16), png.readUInt32BE(20)], [1024, 1024]);
  const icns = fs.readFileSync(path.join(ROOT, 'icons', 'icon.icns'));
  assert.equal(icns.subarray(0, 4).toString(), 'icns');
  assert.equal(icns.readUInt32BE(4), icns.length);
  const types = [];
  for (let at = 8; at < icns.length; at += icns.readUInt32BE(at + 4)) {
    types.push(icns.subarray(at, at + 4).toString());
  }
  // 16, 32, 128, 256, 512 and 1024px, plus the 2x of 16, 32, 128 and 256.
  for (const type of ['ic04', 'ic05', 'ic07', 'ic08', 'ic09', 'ic10', 'ic11', 'ic12', 'ic13', 'ic14']) {
    assert.ok(types.includes(type), `${type} in ${types}`);
  }
});

test('the packaged app bundles the .icns and npm start puts the PNG in the Dock', () => {
  const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));
  assert.match(pkg.scripts.package, / --icon=icons\/icon\.icns /);
  assert.equal(pkg.scripts.icons, 'electron scripts/icons.js');
  // The generator and its sources stay out of the app itself.
  assert.match(pkg.scripts.package, /--ignore="\^\/\(dist\|test\|icons\|scripts\)/);
  const main = fs.readFileSync(path.join(ROOT, 'src', 'main.js'), 'utf8');
  assert.match(main, /path\.join\(__dirname, '\.\.', 'icons', 'icon\.png'\)/);
  assert.match(main, /if \(!app\.isPackaged && .*\bapp\.dock\.setIcon\(DEV_ICON\);/);
});
