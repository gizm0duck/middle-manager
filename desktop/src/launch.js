'use strict';
// How the desktop app finds mm and reaches the Command Center. Nothing here
// touches Electron, so `npm test` runs it with plain Node.

const { execFile, spawn } = require('node:child_process');
const fs = require('node:fs');
const http = require('node:http');
const path = require('node:path');

/** The variable that names the mm to run, ahead of every other place. */
const MM_BIN_ENV = 'MM_BIN';
/** How long `mm app serve` gets to answer before the app says it didn't start. */
const START_TIMEOUT_MS = 30000;
/**
 * What the starting window says while each step runs, in plain words. ``connect`` reports
 * ``reach`` and ``start`` (only when it starts ``mm app serve`` itself) through its
 * ``onStep``; the app shows ``find`` before it looks for mm. There is no sign-in step:
 * the Command Center opens without one.
 */
const STEPS = Object.freeze({
  find: 'Finding mm…',
  reach: 'Looking for the Command Center…',
  start: 'Starting the Command Center…',
});

class LaunchError extends Error {
  /**
   * ``title`` is the alert's message; ``detail`` says what to run, briefly, as an alert's
   * text should be. ``more`` is the longer story the window behind the alert shows.
   * ``locate`` adds a Locate mm button, for an mm the app could not find.
   */
  constructor(title, detail, { more = '', locate = false } = {}) {
    super(title);
    this.title = title;
    this.detail = detail;
    this.more = more;
    this.locate = locate;
  }
}

function isFile(p) {
  try {
    return fs.statSync(p).isFile();
  } catch (e) {
    return false;
  }
}

function readSettings(file) {
  try {
    const data = JSON.parse(fs.readFileSync(file, 'utf8'));
    return data && typeof data === 'object' && !Array.isArray(data) ? data : {};
  } catch (e) {
    return {};
  }
}

/** The Middle Manager checkout the app sits in, if it does: walk up from ``start``. */
function repoAround(start) {
  let dir = path.resolve(start);
  for (let i = 0; i < 12; i++) {
    if (isFile(path.join(dir, 'bin', 'mm')) && isFile(path.join(dir, 'pyproject.toml')) &&
        fs.existsSync(path.join(dir, 'src', 'middle_manager'))) {
      return dir;
    }
    const up = path.dirname(dir);
    if (up === dir) break;
    dir = up;
  }
  return null;
}

/** ``mm`` on a PATH string, the way a shell would find it. */
function onPath(pathValue) {
  for (const dir of String(pathValue || '').split(path.delimiter)) {
    if (!dir) continue;
    const candidate = path.join(dir, 'mm');
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      if (isFile(candidate)) return candidate;
    } catch (e) {
      // not here
    }
  }
  return null;
}

/**
 * Which mm to run, in this order:
 *   1. ``MM_BIN`` in the environment;
 *   2. ``mmPath`` in the app's settings file;
 *   3. ``bin/mm`` of the Middle Manager checkout the app sits in (``npm start``, or
 *      an app packaged in place under ``desktop/dist``);
 *   4. ``mm`` on the PATH of the user's login shell.
 * Returns ``{bin, from}``, or ``{bin: null, tried}`` with what was looked at.
 */
function findMm({ env, settings, appPath, shellPath }) {
  const tried = [];
  const pick = (bin, from, none) => {
    if (bin && isFile(bin)) return { bin, from };
    tried.push(`${from}: ${bin ? `${bin} (no such file)` : none}`);
    return null;
  };
  const configured = env[MM_BIN_ENV];
  const found =
    pick(configured && path.resolve(configured), `$${MM_BIN_ENV}`, 'not set') ||
    pick(typeof settings.mmPath === 'string' ? path.resolve(settings.mmPath) : null,
      'mmPath in the settings file', 'not set') ||
    pick((() => { const r = repoAround(appPath); return r && path.join(r, 'bin', 'mm'); })(),
      'a checkout around the app', 'the app is not inside one') ||
    pick(onPath(shellPath), 'your login shell\'s PATH', 'no mm on it');
  return found || { bin: null, tried };
}

/**
 * The environment mm runs in: the login shell's PATH (an app opened from the Finder
 * gets a bare one, without uv), and ``MM_HOME`` from this process, else from the
 * settings file, else from the login shell, else unset so mm uses its own default.
 */
function mmEnv({ env, settings, shell }) {
  const out = { ...env };
  if (shell.PATH) out.PATH = shell.PATH;
  const home = env.MM_HOME || (typeof settings.mmHome === 'string' && settings.mmHome) ||
    shell.MM_HOME;
  if (home) out.MM_HOME = path.resolve(home);
  else delete out.MM_HOME;
  return out;
}

/**
 * The alert for an mm that is nowhere: the fix in one line (choose it, or name it in the
 * settings file), and where the app looked for the window behind the alert.
 */
function notFound(tried, settingsPath) {
  return new LaunchError('Middle Manager can\'t find mm',
    'Choose Locate mm and pick bin/mm in your Middle Manager checkout.',
    {
      locate: true,
      more: `It looked here:\n${tried.map((t) => `• ${t}`).join('\n')}\n\n` +
        `Or name it in ${settingsPath} as {"mmPath": "/path/to/middle-manager/bin/mm"}.`,
    });
}

/** The settings with ``mmPath`` set, as Locate mm saves them. */
function withMmPath(settings, bin) {
  return { ...settings, mmPath: path.resolve(bin) };
}

/** A section's name as a Mac menu item reads: each word capitalized ("Your Desk"). */
function menuTitle(label) {
  const small = new Set(['a', 'an', 'and', 'as', 'at', 'by', 'for', 'in', 'of', 'on', 'or', 'the', 'to']);
  return String(label).split(' ').map((w, i, all) => (
    i > 0 && i < all.length - 1 && small.has(w.toLowerCase()) ? w.toLowerCase()
      : w.charAt(0).toUpperCase() + w.slice(1)
  )).join(' ');
}

/** PATH and MM_HOME as the user's login shell sets them; empty when that fails. */
function loginShellEnv(shellBin, run = execFile) {
  return new Promise((resolve) => {
    const shell = shellBin || '/bin/zsh';
    const script = 'printf "%s\\0%s" "$PATH" "${MM_HOME-}"';
    run(shell, ['-ilc', script], { timeout: 5000, encoding: 'utf8' }, (err, stdout) => {
      if (err || typeof stdout !== 'string') return resolve({});
      // Whatever an rc file prints comes first; the two values are the last fields.
      const parts = stdout.split('\0');
      const home = parts.pop();
      const p = parts.pop() || '';
      const lines = p.split('\n');
      resolve({ PATH: lines[lines.length - 1] || undefined, MM_HOME: home || undefined });
    });
  });
}

/**
 * What ``mm app --no-open`` said: its first line is always the Command Center's URL,
 * then a line when it is off or not running; the URL alone means it is up.
 */
function parseStatus(stdout) {
  const lines = String(stdout || '').split('\n').map((l) => l.trim()).filter(Boolean);
  const url = lines.find((l) => /^http:\/\/(127\.0\.0\.1|localhost):\d+\/$/.test(l)) || null;
  let state = 'up';
  if (lines.some((l) => l.startsWith('the Command Center is off'))) state = 'off';
  else if (!url || lines.some((l) => l.startsWith('not running'))) state = 'down';
  return { url, state };
}

/** The Command Center's origin, which is all the window may show. */
function originOf(url) {
  try {
    const u = new URL(url);
    return u.protocol === 'http:' && (u.hostname === '127.0.0.1' || u.hostname === 'localhost')
      ? u.origin : null;
  } catch (e) {
    return null;
  }
}

/** Is ``url`` on the Command Center (``origin``)? */
function isLocal(url, origin) {
  try {
    return new URL(url).origin === origin;
  } catch (e) {
    return false;
  }
}

/** The URL scheme the app registers; `mm` prints these links beside the browser's. */
const APP_SCHEME = 'middle-manager';

/**
 * Where a ``middle-manager://`` link opens: the same path, query and hash on the
 * Command Center (``origin``), or null for anything that is not one of its own pages.
 * ``middle-manager://documents/brief?x#y`` is ``<origin>/documents/brief?x#y``; the
 * link's host is the path's first segment, and ``middle-manager:///documents/brief``
 * means the same. A link with a user, a password or a port, a host that is not a plain
 * path segment, or a path that would leave the origin (``//other.example``, a
 * backslash) is refused, so a link can never point the window at another host.
 */
function appLinkTarget(link, origin) {
  if (!origin || typeof link !== 'string') return null;
  let u;
  try {
    u = new URL(link);
  } catch (e) {
    return null;
  }
  if (u.protocol !== `${APP_SCHEME}:` || u.username || u.password || u.port) return null;
  if (u.host && !/^[\w.-]+$/.test(u.host)) return null;
  const pathname = u.host ? `/${u.host}${u.pathname}` : (u.pathname || '/');
  if (!pathname.startsWith('/') || pathname.startsWith('//') || /\\|%5c/i.test(pathname)) {
    return null;
  }
  let target;
  try {
    target = new URL(origin + pathname + u.search + u.hash);
  } catch (e) {
    return null;
  }
  return isLocal(target.href, origin) ? target.href : null;
}

/**
 * How the app makes itself the opener of ``middle-manager://`` links: the arguments for
 * ``app.setAsDefaultProtocolClient``, or null to leave the registration alone. A
 * packaged app names only the scheme (its Info.plist or installer declares it). Run
 * from the checkout, only Windows takes the executable and the app's folder to start;
 * Electron ignores those everywhere else, so on macOS and Linux an unpackaged run would
 * register the bare Electron it runs under, and a link would open an empty Electron
 * window instead of the installed app. There it registers nothing.
 */
function schemeRegistration({ platform, isPackaged, execPath, appPath }) {
  if (isPackaged) return [APP_SCHEME];
  if (platform === 'win32') return [APP_SCHEME, execPath, [appPath]];
  return null;
}

/** The ``middle-manager://`` link on a command line (how a second launch hands one over). */
function appLinkIn(argv) {
  if (!Array.isArray(argv)) return null;
  return argv.find((a) => typeof a === 'string' && a.startsWith(`${APP_SCHEME}:`)) || null;
}

/** May this link leave for the default browser? Only web and mail links do. */
function isExternal(url) {
  try {
    return ['http:', 'https:', 'mailto:'].includes(new URL(url).protocol);
  } catch (e) {
    return false;
  }
}

/** The sections the page's sidebar lists, cleaned up for the Go menu (at most nine). */
function cleanSections(raw) {
  if (!Array.isArray(raw)) return [];
  return raw
    .filter((s) => s && typeof s.label === 'string' && typeof s.path === 'string')
    .map((s) => ({ label: s.label.trim().slice(0, 60), path: s.path }))
    .filter((s) => s.label && /^\/(?![/\\])[\w\-./]*$/.test(s.path))
    .slice(0, 9);
}

function runMm(bin, args, env, run = execFile) {
  return new Promise((resolve) => {
    run(bin, args, { env, timeout: 20000, encoding: 'utf8' }, (err, stdout, stderr) => {
      resolve({ ok: !err, code: err ? err.code : 0, stdout: stdout || '', stderr: stderr || '' });
    });
  });
}

/** Does the Command Center answer at ``origin``? */
function ping(origin, timeoutMs = 1000) {
  return new Promise((resolve) => {
    const req = http.get(`${origin}/api/ping`, { timeout: timeoutMs }, (res) => {
      let body = '';
      res.setEncoding('utf8');
      res.on('data', (c) => { body += c; });
      res.on('end', () => {
        try {
          resolve(res.statusCode === 200 && JSON.parse(body).app === 'middle-manager-command-center');
        } catch (e) {
          resolve(false);
        }
      });
    });
    req.on('timeout', () => req.destroy());
    req.on('error', () => resolve(false));
  });
}

function tail(text, n = 6) {
  return String(text || '').trim().split('\n').slice(-n).join('\n');
}

/**
 * Reach the Command Center: use the one that is up, or start ``mm app serve`` as a
 * child of the app. Resolves ``{origin, url, child}`` (``child`` is null when the
 * Command Center was already up) or rejects with a :class:`LaunchError`. ``onStep`` hears
 * each step as it begins, by its key in :data:`STEPS`.
 */
async function connect({
  bin, env, run = execFile, start = spawn, wait = START_TIMEOUT_MS, onChild = () => {},
  onStep = () => {},
}) {
  onStep('reach');
  const first = await runMm(bin, ['app', '--no-open'], env, run);
  if (!first.ok && !first.stdout) {
    throw new LaunchError('mm didn\'t run',
      `${bin} app --no-open failed:\n${tail(first.stderr) || `exit ${first.code}`}\n\n` +
      'Run `mm app --no-open` in a terminal to see why.');
  }
  const said = parseStatus(first.stdout);
  if (said.state === 'off') {
    throw new LaunchError('The Command Center is turned off',
      'Set [app] enabled = true in config.toml under your MM_HOME, then try again.');
  }
  if (!said.url) {
    throw new LaunchError('mm didn\'t say where the Command Center is',
      `\`mm app --no-open\` printed:\n${tail(first.stdout + first.stderr)}\n\nRun it in a terminal to see why.`);
  }
  const origin = originOf(said.url);
  let child = null;
  if (said.state === 'down') {
    // In a process group of its own, so stopping it reaches mm's Python and not just
    // the launcher in front of it (see stopChild).
    onStep('start');
    child = start(bin, ['app', 'serve'], { env, stdio: ['ignore', 'pipe', 'pipe'], detached: true });
    onChild(child);
    let output = '';
    let exited = null;
    child.stdout.on('data', (c) => { output += c; });
    child.stderr.on('data', (c) => { output += c; });
    child.on('exit', (code) => { exited = code === null ? 'a signal' : `exit ${code}`; });
    child.on('error', (e) => { exited = e.message; });
    const deadline = Date.now() + wait;
    while (!(await ping(origin))) {
      if (exited !== null || Date.now() > deadline) {
        if (exited === null) signal(child, 'SIGTERM');
        throw new LaunchError('The Command Center didn\'t start',
          `\`mm app serve\` ${exited === null ? 'did not answer in time' : `stopped (${exited})`}` +
          `${output.trim() ? `:\n${tail(output)}` : '.'}\n\n` +
          'Run `mm app serve` in a terminal to see why.');
      }
      await new Promise((r) => setTimeout(r, 250));
    }
  }
  return { origin, url: said.url, child };
}

/** Send ``sig`` to the child's whole process group, else to the child alone. */
function signal(child, sig) {
  try {
    if (child.pid) {
      process.kill(-child.pid, sig);
      return;
    }
  } catch (e) {
    // no group of its own (or already gone): fall back to the child itself
  }
  try {
    child.kill(sig);
  } catch (e) {
    // already gone
  }
}

function running(child) {
  return !!child && child.exitCode === null && child.signalCode === null;
}

/**
 * Stop the ``mm app serve`` the app started, as Ctrl-C would: an interrupt to its
 * process group (``bin/mm`` runs Python under ``uv run``, which leaves an interrupt to
 * the group, as a terminal sends it), then a terminate if it is still up after
 * ``graceMs``. Resolves once it has exited, or after a second grace period.
 */
function stopChild(child, graceMs = 3000) {
  if (!running(child)) return Promise.resolve();
  return new Promise((resolve) => {
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      clearTimeout(hard);
      clearTimeout(giveUp);
      resolve();
    };
    child.once('exit', finish);
    const hard = setTimeout(() => { if (running(child)) signal(child, 'SIGTERM'); }, graceMs);
    const giveUp = setTimeout(finish, graceMs * 2);
    signal(child, 'SIGINT');
  });
}

module.exports = {
  APP_SCHEME, LaunchError, MM_BIN_ENV, STEPS, appLinkIn, appLinkTarget, cleanSections, connect,
  findMm, isExternal, isLocal, menuTitle, schemeRegistration,
  notFound, withMmPath,
  loginShellEnv, mmEnv, onPath, originOf, parseStatus, readSettings, repoAround, signal, stopChild,
};
