'use strict';
// Middle Manager for macOS: a window onto the Command Center that mm already serves.
//
// On launch it finds mm, uses the Command Center if it is up or starts `mm app serve`
// as its own child (stopped again on quit), and shows the page. It never starts or stops the supervisor. When a step fails it
// says, in a native dialog, what to run. It opens middle-manager:// links (the app links
// `mm` prints beside the browser's), only ever onto the Command Center's own pages.

const {
  BrowserWindow, Menu, app, dialog, ipcMain, nativeTheme, screen, session, shell,
} = require('electron');
const fs = require('node:fs');
const path = require('node:path');
const launch = require('./launch');

const APP_NAME = 'Middle Manager';
const REPO_URL = 'https://github.com/gizm0duck/middle-manager';
const STARTING_PAGE = path.join(__dirname, 'starting.html');
/** The 1024px icon `npm run icons` makes; a packaged app has the .icns in its bundle. */
const DEV_ICON = path.join(__dirname, '..', 'icons', 'icon.png');

app.setName(APP_NAME);

let win = null;
let origin = null;
let child = null;
let sections = [];
let quitting = false;
/** Settles once the window has first been shown. */
let shown = null;
/** A middle-manager:// link that arrived before the Command Center was reached. */
let pendingLink = null;

const settingsFile = () => path.join(app.getPath('userData'), 'settings.json');
const stateFile = () => path.join(app.getPath('userData'), 'window-state.json');

// ------------------------------------------------------------------ window state

function loadBounds() {
  const saved = launch.readSettings(stateFile());
  const size = { width: 1280, height: 820 };
  if (Number.isFinite(saved.width) && Number.isFinite(saved.height)) {
    size.width = Math.max(640, saved.width);
    size.height = Math.max(480, saved.height);
  }
  if (Number.isFinite(saved.x) && Number.isFinite(saved.y)) {
    // Only where a display still is: a window saved on an unplugged screen comes back.
    const area = screen.getDisplayMatching({ ...size, x: saved.x, y: saved.y }).workArea;
    const visible = saved.x < area.x + area.width - 80 && saved.x + size.width > area.x + 80 &&
      saved.y >= area.y - 10 && saved.y < area.y + area.height - 80;
    if (visible) Object.assign(size, { x: saved.x, y: saved.y });
  }
  return { bounds: size, maximized: saved.maximized === true };
}

function saveBounds() {
  if (!win || win.isDestroyed()) return;
  const data = { ...win.getNormalBounds(), maximized: win.isMaximized() };
  try {
    fs.mkdirSync(path.dirname(stateFile()), { recursive: true });
    fs.writeFileSync(stateFile(), JSON.stringify(data));
  } catch (e) {
    // the next launch simply uses the default size
  }
}

// ------------------------------------------------------------------ the window

function openExternally(url) {
  if (launch.isExternal(url)) shell.openExternal(url);
}

function createWindow() {
  const { bounds, maximized } = loadBounds();
  win = new BrowserWindow({
    ...bounds,
    minWidth: 640,
    minHeight: 480,
    title: APP_NAME,
    show: false,
    titleBarStyle: 'hiddenInset',
    trafficLightPosition: { x: 20, y: 20 },
    vibrancy: 'sidebar',
    visualEffectState: 'followWindow',
    backgroundColor: '#00000000',
    webPreferences: {
      preload: path.join(__dirname, 'preload.js'),
      contextIsolation: true,
      nodeIntegration: false,
      sandbox: true,
      webSecurity: true,
      spellcheck: true,
    },
  });
  if (maximized) win.maximize();
  shown = new Promise((resolve) => win.once('show', resolve));
  win.once('ready-to-show', () => win.show());

  const contents = win.webContents;
  // Navigation stays on the Command Center; anything else opens in the default browser.
  contents.setWindowOpenHandler(({ url }) => {
    if (origin && launch.isLocal(url, origin)) contents.loadURL(url);
    else openExternally(url);
    return { action: 'deny' };
  });
  const guard = (event, url) => {
    if (origin && launch.isLocal(url, origin)) return;
    event.preventDefault();
    openExternally(url);
  };
  contents.on('will-navigate', guard);
  contents.on('will-redirect', guard);
  contents.on('will-attach-webview', (event) => event.preventDefault());

  let timer = null;
  const later = () => { clearTimeout(timer); timer = setTimeout(saveBounds, 400); };
  win.on('resize', later);
  win.on('move', later);
  win.on('close', (event) => {
    saveBounds();
    // A Mac app keeps running with its window closed; Quit ends it.
    if (!quitting) {
      event.preventDefault();
      win.hide();
    }
  });
  win.loadFile(STARTING_PAGE);
}

/** Show the settings file in the Finder, making an empty one first if there is none. */
function revealSettings() {
  const file = settingsFile();
  if (!fs.existsSync(file)) {
    fs.mkdirSync(path.dirname(file), { recursive: true });
    fs.writeFileSync(file, '{}\n');
  }
  shell.showItemInFolder(file);
}

/** Let the user pick bin/mm, and keep it in the settings file as mmPath. */
async function locateMm() {
  const { canceled, filePaths } = await dialog.showOpenDialog(win, {
    message: 'Choose bin/mm in your Middle Manager checkout',
    buttonLabel: 'Use This mm',
    properties: ['openFile', 'showHiddenFiles', 'treatPackageAsDirectory'],
  });
  if (canceled || !filePaths.length) return;
  const file = settingsFile();
  fs.mkdirSync(path.dirname(file), { recursive: true });
  const next = launch.withMmPath(launch.readSettings(file), filePaths[0]);
  fs.writeFileSync(file, `${JSON.stringify(next, null, 2)}\n`);
}

function showWindow() {
  if (!win) return;
  if (win.isMinimized()) win.restore();
  win.show();
  win.focus();
}

/**
 * Open a middle-manager:// link: bring the window forward and show its page on the
 * Command Center. Before the Command Center is reached the link waits for `start`;
 * a link that is not one of the Command Center's own pages only brings the window up.
 */
function openAppLink(link) {
  if (!link) return;
  if (!origin || !win) {
    pendingLink = link;
    showWindow();
    return;
  }
  showWindow();
  const target = launch.appLinkTarget(link, origin);
  if (target) win.webContents.loadURL(target);
}

/**
 * Make this app the one that opens middle-manager:// links. A packaged app declares
 * the scheme in its Info.plist (`npm run package`). Run from the checkout
 * (`npm start`), only Windows can be told to start this app's folder; on macOS and
 * Linux the registration is skipped so the bare Electron never becomes the opener.
 */
function registerScheme() {
  const args = launch.schemeRegistration({
    platform: process.platform,
    isPackaged: app.isPackaged,
    execPath: process.execPath,
    appPath: app.getAppPath(),
  });
  if (args) app.setAsDefaultProtocolClient(...args);
}

/**
 * Put a line (and what to do) on the starting page, if the window still shows it.
 * ``failed`` stops the page's animation and shows its warning instead.
 */
function showStatus(title, detail = '', { failed = false } = {}) {
  if (!win || win.isDestroyed() || !win.webContents.getURL().startsWith('file:')) {
    return Promise.resolve();
  }
  const set = `document.querySelector('[data-title]').textContent = ${JSON.stringify(title)};` +
    `document.querySelector('[data-detail]').textContent = ${JSON.stringify(detail)};` +
    `document.body.dataset.state = ${JSON.stringify(failed ? 'failed' : 'loading')};`;
  return win.webContents.executeJavaScript(set).catch(() => {});
}

// ------------------------------------------------------------------ the menu

function goTo(pathname) {
  if (win && origin) {
    win.show();
    win.webContents.loadURL(origin + pathname);
  }
}

function history(direction) {
  if (!win) return;
  const nav = win.webContents.navigationHistory;
  if (direction < 0 && nav.canGoBack()) nav.goBack();
  if (direction > 0 && nav.canGoForward()) nav.goForward();
}

function buildMenu() {
  const go = [
    { label: 'Back', accelerator: 'Command+[', click: () => history(-1) },
    { label: 'Forward', accelerator: 'Command+]', click: () => history(1) },
  ];
  if (sections.length) go.push({ type: 'separator' });
  sections.forEach((s, i) => {
    go.push({
      label: launch.menuTitle(s.label), accelerator: `Command+${i + 1}`, click: () => goTo(s.path),
    });
  });
  const view = [
    { role: 'reload' },
    { type: 'separator' },
    { role: 'resetZoom', label: 'Actual Size' },
    { role: 'zoomIn' },
    { role: 'zoomOut' },
    { type: 'separator' },
    { role: 'togglefullscreen' },
  ];
  if (!app.isPackaged) view.push({ type: 'separator' }, { role: 'toggleDevTools' });
  Menu.setApplicationMenu(Menu.buildFromTemplate([
    {
      label: APP_NAME,
      submenu: [
        { role: 'about' },
        { type: 'separator' },
        { role: 'services' },
        { type: 'separator' },
        { role: 'hide' },
        { role: 'hideOthers' },
        { role: 'unhide' },
        { type: 'separator' },
        { role: 'quit' },
      ],
    },
    // File holds Close Window (Command-W); closing keeps the app running, as on a Mac.
    { role: 'fileMenu' },
    { role: 'editMenu' },
    { label: 'View', submenu: view },
    { label: 'Go', submenu: go },
    {
      role: 'windowMenu',
      submenu: [
        { role: 'minimize' },
        { role: 'zoom' },
        { type: 'separator' },
        // The window comes back from here as well as from the Dock after Command-W.
        { label: 'Command Center', click: showWindow },
        { type: 'separator' },
        { role: 'front' },
      ],
    },
    {
      role: 'help',
      submenu: [
        { label: `${APP_NAME} on GitHub`, click: () => shell.openExternal(REPO_URL) },
        {
          label: 'Open the Settings File',
          click: revealSettings,
        },
      ],
    },
  ]));
}

ipcMain.on('mm:sections', (event, raw) => {
  // Only the Command Center's own page may name the sections.
  if (!origin || !event.senderFrame || !launch.isLocal(event.senderFrame.url, origin)) return;
  const next = launch.cleanSections(raw);
  if (JSON.stringify(next) === JSON.stringify(sections)) return;
  sections = next;
  buildMenu();
});

// ------------------------------------------------------------------ launch

async function start() {
  for (;;) {
    try {
      showStatus(launch.STEPS.find);
      const settings = launch.readSettings(settingsFile());
      const loginShell = await launch.loginShellEnv(process.env.SHELL);
      const found = launch.findMm({
        env: process.env, settings, appPath: app.getAppPath(),
        shellPath: loginShell.PATH || process.env.PATH,
      });
      if (!found.bin) throw launch.notFound(found.tried, settingsFile());
      const env = launch.mmEnv({ env: process.env, settings, shell: loginShell });
      const reached = await launch.connect({
        bin: found.bin,
        env,
        onStep: (step) => showStatus(launch.STEPS[step]),
        // Held from the moment it starts, so a Quit while it is still starting stops it.
        onChild: (started) => {
          child = started;
          started.on('exit', () => { if (child === started) child = null; });
        },
      });
      origin = reached.origin;
      // A link that launched the app (or came while it started) opens its page instead.
      const linked = launch.appLinkTarget(pendingLink, origin);
      pendingLink = null;
      await win.webContents.loadURL(linked || reached.url);
      return;
    } catch (err) {
      const known = err instanceof launch.LaunchError;
      const title = known ? err.title : 'Middle Manager couldn\'t start';
      const detail = known ? err.detail : String(err && err.stack || err);
      const more = known ? err.more : '';
      const buttons = known && err.locate ? ['Try Again', 'Quit', 'Locate mm…'] : ['Try Again', 'Quit'];
      const options = {
        type: 'warning', message: title, detail, buttons, defaultId: 0, cancelId: 1, noLink: true,
      };
      // Always a sheet on the window: an alert with no window, shown before the window is
      // up, is app-modal and keeps the window from ever appearing behind it.
      await shown;
      if (!win.isVisible()) win.show();
      // The window says what went wrong too, and stops moving, so it never looks like it
      // is still loading behind the alert.
      await showStatus(title, more ? `${detail}\n\n${more}` : detail, { failed: true });
      const { response } = await dialog.showMessageBox(win, options);
      if (response === 1) {
        quitting = true;
        app.quit();
        return;
      }
      if (response === 2) await locateMm();
      // Try Again starts over at the top, which puts the page back on its first step.
    }
  }
}

if (!app.requestSingleInstanceLock()) {
  app.quit();
} else {
  // A middle-manager:// link: on macOS it comes as open-url, to this app whether it is
  // running or being launched by the link (so this is listened for before ready); on
  // other platforms a second launch carries it on its command line.
  app.on('open-url', (event, link) => {
    event.preventDefault();
    openAppLink(link);
  });
  app.on('second-instance', (event, argv) => {
    showWindow();
    openAppLink(launch.appLinkIn(argv));
  });
  pendingLink = launch.appLinkIn(process.argv);
  registerScheme();

  app.whenReady().then(() => {
    nativeTheme.themeSource = 'system';
    // Run from the checkout (`npm start`) the Dock would show Electron's own icon.
    if (!app.isPackaged && app.dock && fs.existsSync(DEV_ICON)) app.dock.setIcon(DEV_ICON);
    app.setAboutPanelOptions({
      applicationName: APP_NAME,
      credits: 'The Command Center of Middle Manager, in a window of its own.',
      website: REPO_URL,
    });
    // The page may ask to show notifications (its "Desktop notifications" switch); every
    // other permission, and anything asked by a page that is not the Command Center, is no.
    session.defaultSession.setPermissionRequestHandler((contents, permission, callback, details) => {
      const asker = details.requestingUrl || contents.getURL();
      callback(permission === 'notifications' && !!origin && launch.isLocal(asker, origin));
    });
    session.defaultSession.setPermissionCheckHandler((contents, permission, requestingOrigin) =>
      permission === 'notifications' && !!origin && requestingOrigin === origin);
    buildMenu();
    createWindow();
    start();
  });

  app.on('activate', () => {
    if (win) win.show();
  });

  app.on('before-quit', () => {
    quitting = true;
    saveBounds();
  });

  app.on('will-quit', (event) => {
    // Only the Command Center this app started; one that was already up stays up.
    // Quitting waits until it has stopped, so no `mm app serve` is left behind.
    if (!child) return;
    event.preventDefault();
    const stopping = child;
    child = null;
    launch.stopChild(stopping).then(() => app.quit());
  });
}
