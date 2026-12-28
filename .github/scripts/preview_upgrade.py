"""Test the tagged background updater on a disposable low-version Electron shell and loopback feed."""
from __future__ import annotations

import contextlib
import json
import shutil
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from preview_installers import NEW, OLD, PACKAGES, check, digest, wait_for

DESKTOP = Path(__file__).resolve().parents[2] / 'desktop'


@contextlib.contextmanager
def feed(installer):
    downloads = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path != '/' + installer.name:
                return self.send_error(404)
            downloads.append(self.path)
            self.send_response(200)
            self.send_header('Content-Type', 'application/octet-stream')
            self.send_header('Content-Disposition', f'attachment; filename="{installer.name}"')
            self.send_header('Content-Length', str(installer.stat().st_size))
            self.end_headers()
            with installer.open('rb') as file:
                shutil.copyfileobj(file, self.wfile)

    with ThreadingHTTPServer(('127.0.0.1', 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f'http://127.0.0.1:{server.server_port}/{installer.name}', downloads
        finally:
            server.shutdown()
            thread.join()


def fixture(build):
    client = build.root / 'client'
    client.mkdir()
    package = json.loads((DESKTOP / 'package.json').read_text())
    check(package['version'] == NEW, 'Not the release source')
    package.update(version=OLD, main='preview_client.cjs')
    (client / 'package.json').write_text(json.dumps(package))
    for file in package['build']['files']:
        if file == 'package.json':
            continue
        target = client / file
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(DESKTOP / file, target)
    # Unpacked Electron normally disables updates and serves development web files. Use the installed CLI instead.
    main = client / 'main.js'
    text = main.read_text(encoding='utf-8')
    check('!app.isPackaged' in text, 'Unexpected development guard')
    main.write_text(text.replace('!app.isPackaged', 'false'), encoding='utf-8')
    shutil.copyfile(Path(__file__).with_name('preview_client.cjs'), client / 'preview_client.cjs')
    modules = DESKTOP / 'node_modules'
    shutil.copytree(modules / 'semver', client / 'node_modules/semver')
    dist = modules / 'electron/dist'
    if build.kind in ('deb', 'rpm'):
        # Never add a package marker to the shared Electron installation or the read-only Fedora mount.
        dist = shutil.copytree(dist, build.root / 'electron')
    binary = dist / (modules / 'electron/path.txt').read_text().strip()
    return client, binary


def upgrade(build, new, env, opened, restored, sid, status, terminal, turn):
    client, binary = fixture(build)
    events = client / 'events'
    config = client / 'fixture.json'
    expected = PACKAGES[build.kind][2]
    url = f'https://github.com/microsoft/FreeHand/releases/download/v{NEW}/{new.name}'
    asset = dict(name=new.name, browser_download_url=url, digest=f'sha256:{expected}', size=new.stat().st_size)
    cache = build.root / 'profile/updates' / ('Freehand-Setup.exe' if build.kind == 'windows' else new.name)
    local = dict(env, FREEHAND_BIN=str(build.cli))
    if build.kind == 'AppImage':
        local['APPIMAGE'] = str(build.app)
    if build.kind in ('deb', 'rpm'):
        marker = build.app.parent / 'resources/package-type'
        check(marker.read_text().strip() == build.kind, 'Bad installed package marker')
        # Unpacked Electron has a separate resources directory.
        shutil.copyfile(marker, binary.parent / 'resources/package-type')

    def log():
        return events.read_text().splitlines() if events.exists() else []

    def attempt(mode, download=False):
        print('Update client:', mode)
        downloads.clear()
        events.write_text('')
        if build.kind == 'rpm':
            shutil.chown(events, 'demo', 'demo')
        config.write_text(json.dumps(dict(source=source, asset=asset, mode=mode, kind=build.kind)))
        with opened(build, local, OLD, [str(binary), str(client)]) as page:
            restored(page, sid)
            check(page.evaluate('freehandDesktop.automaticUpdates(true)') is True, 'Cannot enable updates')
            wait_for(lambda: 'ready' in log() or 'checked' in log(), 'No update check result')
            check(len(downloads) == int(download), f'Unexpected download count: {log()}')
            check(cache.is_file() and digest(cache) == expected, f'No verified cached installer: {log()}')
            if build.mac:
                check('later' in log() and 'ready' not in log(), 'Mac tried to auto-install')
                result = page.evaluate('freehandDesktop.checkUpdates()')
                check('disk image' in result['message'] and 'reveal' in log(), 'Mac did not offer the cached DMG')
            else:
                check('ready' in log(), 'Update not staged')
            if mode == 'damage':
                with cache.open('r+b') as stream:
                    stream.write(b'bad')
                if build.mac:
                    check(page.evaluate('freehandDesktop.automaticUpdates(false)') is False, 'Could not clear DMG')
                    check(page.evaluate('freehandDesktop.automaticUpdates(true)') is True, 'Could not recheck DMG')
                    wait_for(lambda: log().count('checked') == 2, 'No DMG recheck')
                    check(len(downloads) == 2 and digest(cache) == expected, 'Bad cache not repaired')
        trace = log()
        print('Client events:', trace, 'requests:', len(downloads))
        check('close' in trace, 'Missing native close event')
        if build.mac:
            check('apply' not in trace, 'Mac attempted an in-place upgrade')
        else:
            check(trace.count('apply') == 1, 'Staged update did not enter the native close handler once')
            if mode == 'damage':
                check('ping' not in trace, 'Damaged cache passed verification on exit')
            if mode in ('refuse', 'idle'):
                start = trace.index('apply') + 1
                expected_exit = ['ping', 'idle', 'saved', 'ping', 'idle', 'shutdown-request', 'shutdown']
                check(trace[start:start + len(expected_exit)] == expected_exit, 'Unsafe idle shutdown sequence')

    with feed(new) as (source, downloads):
        attempt('damage', download=True)
        check('shutdown' not in log() and status()['version'] == OLD, 'Damaged cache stopped the service')
        for name, active in [('terminal', terminal), ('turn', turn)]:
            with active:
                attempt(name, download=name == 'terminal' and not build.mac)
                check('shutdown-request' not in log() and 'shutdown' not in log(), 'Tried to shut down a busy service')
                if not build.mac:
                    check('busy' in log(), 'Did not detect the busy service')
        if build.mac:
            return cache
        attempt('refuse')
        check(log()[-2:] == ['shutdown', 'refused'], 'Missing refusal')
        wait_for(lambda: not status(), 'Service still running after refused install')
        build.verify(OLD, env)
        attempt('idle')
        check('shutdown' in log(), 'No shutdown on idle quit')
        if build.kind in ('deb', 'rpm'):
            check('package-request' in log() and digest(cache) == expected, 'Package not handed off')
            return cache
        if build.kind == 'AppImage':
            check(digest(build.app) == expected, 'AppImage was not replaced')
    return None
