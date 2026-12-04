'use strict';
// Builds the app icon from scripts/icon-svg.js: `npm run icons` (macOS only).
//
// Writes icons/icon.svg (the source), icons/icon.png (the 1024px master, which
// `npm start` puts in the Dock) and icons/icon.icns (what `npm run package` bundles).
// Electron's own Chromium renders each size straight from the vector, so a 16px icon is
// drawn at 16px rather than shrunk from 1024; iconutil then packs the .iconset.
//
// Runs as an Electron main process: `electron scripts/icons.js [outDir]`.

const { BrowserWindow, app } = require('electron');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { CANVAS, ICONSET, iconSvg } = require('./icon-svg');

const outDir = path.resolve(process.argv.slice(2).find((a) => !a.startsWith('-')) ||
  path.join(__dirname, '..', 'icons'));
const work = fs.mkdtempSync(path.join(process.env.TMPDIR || os.tmpdir(), 'mm-icons-'));

// A profile of its own, so a running copy of the app is never disturbed. Chromium
// still writes to it while quitting, so it is one fixed folder reused on every run.
app.setPath('userData', path.join(process.env.TMPDIR || os.tmpdir(), 'mm-desktop-icons-profile'));
app.dock?.hide();

/** Rasterize an SVG document at `px` x `px` in the page, returning PNG bytes. */
async function render(contents, svg, px) {
  const url = `data:image/svg+xml;base64,${Buffer.from(svg).toString('base64')}`;
  const dataUrl = await contents.executeJavaScript(`new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => {
      const canvas = document.createElement('canvas');
      canvas.width = canvas.height = ${px};
      const g = canvas.getContext('2d');
      g.imageSmoothingQuality = 'high';
      g.drawImage(img, 0, 0, ${px}, ${px});
      resolve(canvas.toDataURL('image/png'));
    };
    img.onerror = () => reject(new Error('the icon SVG did not load'));
    img.src = ${JSON.stringify(url)};
  })`);
  return Buffer.from(dataUrl.split(',')[1], 'base64');
}

async function main() {
  const win = new BrowserWindow({ show: false, webPreferences: { sandbox: true } });
  await win.loadURL('about:blank');
  const iconset = path.join(work, 'icon.iconset');
  fs.mkdirSync(iconset);
  for (const { name, px } of ICONSET) {
    fs.writeFileSync(path.join(iconset, name), await render(win.webContents, iconSvg(px), px));
  }
  fs.mkdirSync(outDir, { recursive: true });
  fs.writeFileSync(path.join(outDir, 'icon.svg'), iconSvg(CANVAS));
  const master = ICONSET.find((e) => e.px === CANVAS).name;
  fs.copyFileSync(path.join(iconset, master), path.join(outDir, 'icon.png'));
  execFileSync('iconutil', ['-c', 'icns', iconset, '-o', path.join(outDir, 'icon.icns')]);
  win.destroy();
  process.stdout.write(`icon.svg, icon.png and icon.icns written to ${outDir}\n`);
}

app.whenReady().then(main).then(() => 0, (err) => {
  process.stderr.write(`${err && err.stack || err}\n`);
  return 1;
}).then((code) => {
  fs.rmSync(work, { recursive: true, force: true });
  app.exit(code);
});
