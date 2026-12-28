// Entry point only for the disposable 0.2.0 fixture. Both release installers remain byte-for-byte intact.
const { app } = require('electron');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const updates = require('./updates');
const { asset, source, mode, kind } = require('./fixture.json');
const record = (key) => fs.appendFileSync(path.join(__dirname, 'events'), key + '\n');
// Renderer window.close() can destroy the page without the BrowserWindow close event used by the updater.
app.once('browser-window-created', (_, win) => {
  const request = path.join(app.getPath('userData'), 'close-request');
  win.once('close', () => record('close'));
  const timer = setInterval(() => {
    if (!fs.existsSync(request)) return;
    clearInterval(timer);
    win.close();
  }, 50);
});
// Resolve the production asset first. Only this fixture serves the selected bytes from loopback.
const select = updates.installerURL;
updates.installerURL = (release, ...args) => {
  const url = select(release, ...args);
  assert.equal(url, asset.browser_download_url);
  assert.equal(new URL(source).hostname, '127.0.0.1');
  release.assets[0].browser_download_url = source;
  record('selected');
  return source;
};
const background = require('./background-updates');
const create = background.createBackground;
background.createBackground = (options) => {
  assert.equal(app.getVersion(), '0.2.0');
  assert.equal(options.channel, 'preview');
  options.releases = async () => [{ tag_name: 'v0.2.1', prerelease: true, draft: false, assets: [{ ...asset }] }];
  options.showMac = async () => { record('later'); return false; };
  options.reveal = (file) => { assert.equal(path.basename(file), asset.name); record('reveal'); };
  const call = options.callService;
  options.callService = async (...args) => {
    record(args[0] === '/api/shutdown' ? 'shutdown-request' : 'ping');
    const result = await call(...args);
    record(args[0] === '/api/shutdown' ? 'shutdown' : result.busy ? 'busy' : 'idle');
    return result;
  };
  const save = options.saveDrafts;
  options.saveDrafts = async () => { await save(); record('saved'); };
  if (mode === 'refuse') {
    const refuse = () => { record('refused'); throw new Error('Simulated authorization refusal'); };
    options.install = options.launch = refuse;
  } else if (kind === 'windows') {
    // Keep the real detached launch: waiting inside Electron would change the quit under test.
    options.launch = (file, args, opts) => {
      assert.equal(mode, 'idle');
      assert.equal(file, path.join(options.directory, 'Freehand-Setup.exe'));
      assert.deepEqual(args, ['/S', '--updated']);
      assert.equal(opts.detached, true);
      const setup = require('node:child_process').spawn(file, args, opts);
      setup.once('spawn', () => {
        fs.writeFileSync(path.join(__dirname, 'setup.pid'), String(setup.pid), { flag: 'wx' });
        record('setup-started');
      });
      return setup;
    };
  } else if (kind === 'deb' || kind === 'rpm') {
    // A hosted runner has no interactive PolicyKit session. The parent separately verifies and installs the bytes.
    options.install = async (file, type) => {
      assert.equal(type, kind);
      assert.equal(path.basename(file), asset.name);
      record('package-request');
    };
  }
  const instance = create(options);
  const apply = instance.apply;
  instance.apply = () => { record('apply'); return apply(); };
  const check = instance.check;
  instance.check = async () => { await check(); record(instance.ready() ? 'ready' : 'checked'); };
  return instance;
};
require('./main');
