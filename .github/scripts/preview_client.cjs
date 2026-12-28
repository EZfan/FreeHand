// Entry point only for the disposable 0.2.0 fixture. Both release installers remain byte-for-byte intact.
const { app } = require('electron');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const updates = require('./updates');
const { asset, source, mode, kind } = require('./fixture.json');
const record = (key) => fs.appendFileSync(path.join(__dirname, 'events'), key + '\n');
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
    const result = await call(...args);
    record(args[0] === '/api/shutdown' ? 'shutdown' : result.busy ? 'busy' : 'idle');
    return result;
  };
  if (mode === 'refuse') {
    const refuse = () => { record('refused'); throw new Error('Simulated authorization refusal'); };
    options.install = options.launch = refuse;
  } else if (kind === 'deb' || kind === 'rpm') {
    // A hosted runner has no interactive PolicyKit session. The parent separately verifies and installs the bytes.
    options.install = async (file, type) => {
      assert.equal(type, kind);
      assert.equal(path.basename(file), asset.name);
      record('package-request');
    };
  }
  const instance = create(options);
  const check = instance.check;
  instance.check = async () => { await check(); record(instance.ready() ? 'ready' : 'checked'); };
  return instance;
};
require('./main');
