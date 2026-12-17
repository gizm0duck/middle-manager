'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const http = require('node:http');
const os = require('node:os');
const path = require('node:path');
const { EventEmitter } = require('node:events');
const test = require('node:test');
const launch = require('../src/launch');

function tmp() {
  return fs.mkdtempSync(path.join(process.env.TMPDIR || os.tmpdir(), 'mm-desktop-'));
}

function fakeMm(dir) {
  const bin = path.join(dir, 'mm');
  fs.writeFileSync(bin, '#!/bin/sh\n');
  fs.chmodSync(bin, 0o755);
  return bin;
}

function checkout() {
  const root = tmp();
  fs.mkdirSync(path.join(root, 'bin'));
  fs.mkdirSync(path.join(root, 'src', 'middle_manager'), { recursive: true });
  fs.writeFileSync(path.join(root, 'pyproject.toml'), '');
  fakeMm(path.join(root, 'bin'));
  const app = path.join(root, 'desktop', 'dist', 'Middle Manager.app', 'Contents', 'Resources');
  fs.mkdirSync(app, { recursive: true });
  return { root, app };
}

test('mm is found in the documented order: MM_BIN, settings, the checkout, then PATH', () => {
  const { root, app } = checkout();
  const elsewhere = tmp();
  const configured = fakeMm(tmp());
  const onPath = fakeMm(elsewhere);
  const where = (env, settings) =>
    launch.findMm({ env, settings, appPath: path.join(app, 'app.asar'), shellPath: elsewhere });
  assert.equal(where({ MM_BIN: configured }, { mmPath: onPath }).bin, configured);
  assert.equal(where({}, { mmPath: configured }).bin, configured);
  assert.equal(where({}, {}).bin, path.join(root, 'bin', 'mm'));
  // An app moved out of any checkout (here: the filesystem's root) falls through to PATH.
  const loose = launch.findMm({ env: {}, settings: {}, appPath: '/', shellPath: elsewhere });
  assert.equal(loose.bin, onPath);
  assert.match(loose.from, /PATH/);
  const none = launch.findMm({ env: { MM_BIN: '/nope/mm' }, settings: {}, appPath: '/', shellPath: '' });
  assert.equal(none.bin, null);
  assert.equal(none.tried.length, 4, 'the error names every place it looked');
  assert.match(none.tried[0], /\/nope\/mm \(no such file\)/);
  assert.match(none.tried[2], /not inside one/);
});

test('an mm that is nowhere is a short alert with Locate mm, and the window says where it looked', () => {
  const err = launch.notFound(['$MM_BIN: not set', 'your login shell\'s PATH: no mm on it'],
    '/settings.json');
  assert.ok(err instanceof launch.LaunchError);
  assert.equal(err.title, 'Middle Manager can\'t find mm');
  assert.equal(err.detail.split('\n').length, 1, 'an alert says the fix in one line');
  assert.match(err.detail, /Locate mm/);
  assert.equal(err.locate, true, 'the alert offers to pick mm');
  assert.match(err.more, /• \$MM_BIN: not set\n• your login shell's PATH: no mm on it/);
  assert.match(err.more, /\/settings\.json as \{"mmPath": "[^"]+bin\/mm"\}/);
  assert.equal(new launch.LaunchError('a', 'b').locate, false);
  // What Locate mm saves: the settings it found, with mmPath set.
  assert.deepEqual(launch.withMmPath({ mmHome: '/h' }, '/x/../y/bin/mm'), { mmHome: '/h', mmPath: '/y/bin/mm' });
});

test('the Go menu names sections the way a Mac menu does', () => {
  assert.equal(launch.menuTitle('Your desk'), 'Your Desk');
  assert.equal(launch.menuTitle('Tasks'), 'Tasks');
  assert.equal(launch.menuTitle('Waiting on the manager'), 'Waiting on the Manager');
});

test('MM_HOME comes from the app, then the settings file, then the login shell', () => {
  const shell = { PATH: '/usr/local/bin:/usr/bin', MM_HOME: '/shell/home' };
  assert.equal(launch.mmEnv({ env: { MM_HOME: '/own' }, settings: { mmHome: '/s' }, shell }).MM_HOME,
    '/own');
  assert.equal(launch.mmEnv({ env: {}, settings: { mmHome: '/s' }, shell }).MM_HOME, '/s');
  const env = launch.mmEnv({ env: { PATH: '/usr/bin' }, settings: {}, shell });
  assert.equal(env.MM_HOME, '/shell/home');
  assert.equal(env.PATH, shell.PATH, 'a Finder launch gets the shell PATH, where uv is');
  assert.equal('MM_HOME' in launch.mmEnv({ env: {}, settings: {}, shell: {} }), false);
});

test('the output of mm app --no-open says whether the Command Center is up, down or off', () => {
  assert.deepEqual(launch.parseStatus('http://127.0.0.1:7717/\n'), {
    url: 'http://127.0.0.1:7717/', state: 'up',
  });
  const down = launch.parseStatus('http://127.0.0.1:7717/\nnot running: start the supervisor ...\n');
  assert.equal(down.state, 'down');
  assert.equal(down.url, 'http://127.0.0.1:7717/');
  const off = launch.parseStatus(
    'http://127.0.0.1:7717/\nthe Command Center is off: turned off in config\n');
  assert.equal(off.state, 'off');
  assert.equal(launch.parseStatus('http://evil.test/\n').url, null);
});

test('the window stays on the Command Center and only web and mail links leave it', () => {
  const origin = launch.originOf('http://127.0.0.1:7731/');
  assert.equal(origin, 'http://127.0.0.1:7731');
  assert.equal(launch.originOf('https://example.com/'), null);
  assert.ok(launch.isLocal('http://127.0.0.1:7731/maps?x=1', origin));
  assert.ok(!launch.isLocal('http://127.0.0.1:7732/', origin));
  assert.ok(!launch.isLocal('http://localhost.example.com:7731/', origin));
  assert.ok(launch.isExternal('https://github.com/'));
  assert.ok(launch.isExternal('mailto:someone@example.com'));
  assert.ok(!launch.isExternal('file:///etc/passwd'));
  assert.ok(!launch.isExternal('javascript:alert(1)'));
});

test('a middle-manager:// link opens the same path, query and hash on the Command Center', () => {
  const origin = 'http://127.0.0.1:7731';
  const at = (link) => launch.appLinkTarget(link, origin);
  assert.equal(at('middle-manager://documents/brief'), `${origin}/documents/brief`);
  assert.equal(at('middle-manager://maps/launch?x=1#node=api'), `${origin}/maps/launch?x=1#node=api`);
  assert.equal(at('middle-manager://#card=ship-it'), `${origin}/#card=ship-it`);
  assert.equal(at('middle-manager://'), `${origin}/`);
  // The host is only the path's first segment, so the long form means the same.
  assert.equal(at('middle-manager:///documents/brief'), `${origin}/documents/brief`);
  // Nothing opens before the Command Center is reached, and only this scheme opens.
  assert.equal(launch.appLinkTarget('middle-manager://documents/brief', null), null);
  assert.equal(at('http://127.0.0.1:7731/documents/brief'), null);
  assert.equal(at(null), null);
  assert.equal(at('not a link'), null);
});

test('a middle-manager:// link can never point the window at another host', () => {
  const origin = 'http://127.0.0.1:7731';
  const refused = [
    'middle-manager:////evil.example/x', // a path that starts with // is another host
    'middle-manager://someone@evil.example/x',
    'middle-manager://someone:secret@documents/x',
    'middle-manager://evil.example:80/x',
    'middle-manager://documents\\evil.example/x',
    'middle-manager://documents/%5c%5cevil.example',
    'middle-manager://a%2Fb/x',
    'https://evil.example/documents/brief',
    'javascript:alert(1)',
  ];
  for (const link of refused) assert.equal(launch.appLinkTarget(link, origin), null, link);
  // Whatever else a link says, what opens is always on the Command Center.
  for (const link of ['middle-manager://evil.example/x', 'middle-manager://http://evil.example/',
    'middle-manager://documents/..%2F..//evil.example', 'middle-manager://documents/../../x']) {
    const target = launch.appLinkTarget(link, origin);
    assert.ok(target && launch.isLocal(target, origin), `${link} -> ${target}`);
  }
});

test('a second launch hands its link over on its command line', () => {
  const argv = ['/Applications/Middle Manager.app/Contents/MacOS/Middle Manager', '--flag',
    'middle-manager://documents/brief'];
  assert.equal(launch.appLinkIn(argv), 'middle-manager://documents/brief');
  assert.equal(launch.appLinkIn(['electron', '.']), null);
  assert.equal(launch.appLinkIn(undefined), null);
});

test('a packaged app registers the scheme alone; from the checkout only Windows registers', () => {
  const where = { execPath: '/x/electron', appPath: '/x/desktop' };
  for (const platform of ['darwin', 'win32', 'linux']) {
    assert.deepEqual(launch.schemeRegistration({ platform, isPackaged: true, ...where }),
      ['middle-manager'], platform);
  }
  assert.deepEqual(launch.schemeRegistration({ platform: 'win32', isPackaged: false, ...where }),
    ['middle-manager', '/x/electron', ['/x/desktop']]);
  // Elsewhere Electron ignores the path and arguments, so an unpackaged run would make the
  // bare Electron the opener of every link: it registers nothing instead.
  for (const platform of ['darwin', 'linux']) {
    assert.equal(launch.schemeRegistration({ platform, isPackaged: false, ...where }), null, platform);
  }
});

test('the app registers middle-manager:// by that rule and declares it when packaged', () => {
  const root = path.join(__dirname, '..');
  const pkg = JSON.parse(fs.readFileSync(path.join(root, 'package.json'), 'utf8'));
  assert.equal(launch.APP_SCHEME, 'middle-manager');
  assert.match(pkg.scripts.package, / --protocol=middle-manager --protocol-name="Middle Manager" /);
  const main = fs.readFileSync(path.join(root, 'src', 'main.js'), 'utf8');
  assert.match(main, /launch\.schemeRegistration\(\{\s*platform: process\.platform,\s*isPackaged: app\.isPackaged,/);
  assert.match(main, /if \(args\) app\.setAsDefaultProtocolClient\(\.\.\.args\);/);
  assert.equal((main.match(/setAsDefaultProtocolClient/g) || []).length, 1, 'one registration, by the rule');
  // A link that launches the app on macOS comes before ready, so it is listened for first.
  assert.ok(main.indexOf("app.on('open-url'") < main.indexOf('app.whenReady()'));
  assert.match(main, /app\.on\('second-instance', \(event, argv\) => \{/);
});

test('only clean, local sections reach the Go menu, nine at most', () => {
  const raw = [
    { label: ' Your desk ', path: '/' },
    { label: 'Evil', path: '//evil.test/' },
    { label: 'Script', path: 'javascript:alert(1)' },
    { label: '', path: '/empty' },
    ...Array.from({ length: 12 }, (_, i) => ({ label: `S${i}`, path: `/s${i}` })),
  ];
  const clean = launch.cleanSections(raw);
  assert.equal(clean.length, 9);
  assert.deepEqual(clean[0], { label: 'Your desk', path: '/' });
  assert.ok(clean.every((s) => s.path.startsWith('/') && !s.path.startsWith('//')));
  assert.deepEqual(launch.cleanSections('nope'), []);
});

function runner(outputs) {
  const calls = [];
  const run = (bin, args, opts, cb) => {
    calls.push(args.join(' '));
    const out = outputs.shift();
    setImmediate(() => cb(null, out, ''));
  };
  return { run, calls };
}

test('a Command Center that is up is used as it is, and nothing is started', async () => {
  const { run, calls } = runner(['http://127.0.0.1:7717/\n']);
  const start = () => { throw new Error('must not start anything'); };
  const steps = [];
  const got = await launch.connect({ bin: '/x/mm', env: {}, run, start, onStep: (s) => steps.push(s) });
  assert.deepEqual(steps, ['reach'], 'never says it is starting one, nor signing in');
  assert.equal(got.child, null);
  assert.equal(got.origin, 'http://127.0.0.1:7717');
  assert.equal(got.url, 'http://127.0.0.1:7717/', 'the plain address: there is no sign-in step');
  assert.deepEqual(calls, ['app --no-open']);
});

test('a Command Center that is down is started as a child, then opened', async () => {
  const server = http.createServer((req, res) => {
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ app: 'middle-manager-command-center' }));
  });
  await new Promise((r) => server.listen(0, '127.0.0.1', r));
  const port = server.address().port;
  const { run, calls } = runner([
    `http://127.0.0.1:${port}/\nnot running: start the supervisor\n`,
  ]);
  const started = [];
  let detached = null;
  const start = (bin, args, opts) => {
    started.push(args.join(' '));
    detached = opts.detached;
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.kill = () => {};
    return child;
  };
  try {
    let held = null;
    const steps = [];
    const got = await launch.connect({
      bin: '/x/mm', env: {}, run, start, onChild: (c) => { held = c; }, onStep: (s) => steps.push(s),
    });
    assert.deepEqual(steps, ['reach', 'start'], 'and no sign-in step');
    assert.deepEqual(started, ['app serve'], 'never the supervisor');
    assert.equal(detached, true, 'in a process group of its own, so quitting reaches all of it');
    assert.equal(held, got.child, 'the app holds it from the moment it starts');
    assert.deepEqual(calls, ['app --no-open']);
    assert.ok(got.child);
    assert.equal(got.url, `http://127.0.0.1:${port}/`);
  } finally {
    server.close();
  }
});

test('every step connect reports has words for the starting window', async () => {
  const { run } = runner(['http://127.0.0.1:7717/\n']);
  const steps = [];
  await launch.connect({ bin: '/x/mm', env: {}, run, start: () => null, onStep: (s) => steps.push(s) });
  for (const step of [...steps, 'find', 'start']) {
    assert.match(launch.STEPS[step], /^[A-Z][^.]*…$/, step);
  }
});

test('a step that fails is followed by no other step', async () => {
  const { run } = runner(['http://127.0.0.1:7717/\nthe Command Center is off: turned off in config\n']);
  const steps = [];
  await assert.rejects(launch.connect({
    bin: '/x/mm', env: {}, run, start: () => null, onStep: (s) => steps.push(s),
  }));
  assert.deepEqual(steps, ['reach']);
});

test('a serve that dies says what to run, with what it printed', async () => {
  const { run } = runner(['http://127.0.0.1:9/\nnot running\n']);
  const start = () => {
    const child = new EventEmitter();
    child.stdout = new EventEmitter();
    child.stderr = new EventEmitter();
    child.kill = () => {};
    setImmediate(() => {
      child.stderr.emit('data', 'cannot listen on 127.0.0.1:9: Address already in use\n');
      child.emit('exit', 1);
    });
    return child;
  };
  await assert.rejects(launch.connect({ bin: '/x/mm', env: {}, run, start }), (err) => {
    assert.ok(err instanceof launch.LaunchError);
    assert.match(err.title, /didn't start/);
    assert.match(err.detail, /Address already in use/);
    assert.match(err.detail, /mm app serve/);
    return true;
  });
});

test('a Command Center turned off in config is an error that says how to turn it on', async () => {
  const { run } = runner([
    'http://127.0.0.1:7717/\nthe Command Center is off: turned off in config ([app] enabled = false)\n',
  ]);
  await assert.rejects(launch.connect({ bin: '/x/mm', env: {}, run, start: () => null }),
    (err) => /turned off/.test(err.title) && /enabled = true/.test(err.detail));
});

// A stand-in for bin/mm: like `uv run`, the launcher shrugs off an interrupt sent to it
// alone and exits when the Python under it does; the "Python" stops on an interrupt and
// writes down how it stopped.
const LAUNCHER = `
const { spawn } = require('node:child_process');
process.on('SIGINT', () => {});
const py = spawn(process.execPath, ['-e', ${JSON.stringify(`
  const fs = require('node:fs');
  process.on('SIGINT', () => { fs.writeFileSync(process.argv[1], 'interrupted'); process.exit(0); });
  if (process.argv[2] === 'stubborn') process.removeAllListeners('SIGINT'), process.on('SIGINT', () => {});
  setInterval(() => {}, 1000);
`)}, process.argv[1], process.argv[2] || ''], { stdio: 'inherit' });
py.on('exit', (code) => process.exit(code === null ? 1 : code));
setInterval(() => {}, 1000);
`;

function launcher(mode) {
  const { spawn } = require('node:child_process');
  const note = path.join(tmp(), 'how');
  const child = spawn(process.execPath, ['-e', LAUNCHER, note, mode || ''],
    { stdio: 'ignore', detached: true });
  return { child, note };
}

function alive(pid) {
  try {
    process.kill(pid, 0);
    return true;
  } catch (e) {
    return false;
  }
}

test('quitting stops the serve it started and everything under it, with an interrupt', async () => {
  const { child, note } = launcher();
  await new Promise((r) => setTimeout(r, 400));
  child.kill('SIGINT'); // what an interrupt to the launcher alone does: nothing
  await new Promise((r) => setTimeout(r, 200));
  assert.equal(child.exitCode, null, 'the launcher alone ignores it, as uv run does');
  await launch.stopChild(child, 2000);
  assert.equal(child.exitCode, 0);
  assert.equal(fs.readFileSync(note, 'utf8'), 'interrupted', 'mm itself got the interrupt');
  assert.ok(!alive(-child.pid), 'nothing is left in its process group');
});

test('a serve that ignores the interrupt is terminated after the grace period', async () => {
  const { child } = launcher('stubborn');
  await new Promise((r) => setTimeout(r, 400));
  await launch.stopChild(child, 300);
  assert.ok(child.exitCode !== null || child.signalCode !== null, 'it stopped');
  await new Promise((r) => setTimeout(r, 100));
  assert.ok(!alive(-child.pid), 'nothing is left in its process group');
});

test('stopping nothing, or a serve already gone, does nothing', async () => {
  await launch.stopChild(null);
  await launch.stopChild({ exitCode: 0, signalCode: null, kill: () => { throw new Error('already gone'); } });
});
