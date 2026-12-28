"""Drive real installed desktops in a disposable profile with a scripted loopback model."""
from __future__ import annotations

import contextlib
import http.client
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from preview_upgrade import upgrade
from preview_installers import OLD, NEW, WINDOWS_CHECK, Installation, check, digest, installers, wait_for

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests')]
from fakes import FakeResponses, call, say
from freehand import daemon
from freehand.runtime.wsclient import WebSocket


class Window:
    def __init__(self, process, profile):
        port = profile / 'DevToolsActivePort'
        last = None

        def stage(name):
            nonlocal last
            if sys.platform == 'win32' and name != last:
                print('Desktop startup:', name)
                last = name

        def page():
            check(process.poll() is None, f'Desktop exited during startup ({process.returncode})')
            try:
                number = int(port.read_text().splitlines()[0])
                with urllib.request.urlopen(f'http://127.0.0.1:{number}/json/list', timeout=3) as response:
                    tabs = json.load(response)
                    for tab in tabs:
                        if tab['type'] == 'page' and tab['url'].startswith('http://127.0.0.1:'):
                            stage('local page found')
                            return tab['webSocketDebuggerUrl']
                    stage('other targets only' if tabs else 'no targets')
            except FileNotFoundError:
                stage('waiting for port file')
            except (OSError, IndexError, ValueError) as error:
                stage('debug endpoint not ready: ' + type(error).__name__)
                return None

        self.ws = WebSocket(wait_for(page, 'No local desktop page'), {}, timeout=30)
        self.seq = 0
        self.wait('typeof view !== "undefined" && view.overview?.version && window.freehandDesktop')

    def evaluate(self, expression):
        self.seq += 1
        params = {'expression': expression, 'awaitPromise': True, 'returnByValue': True}
        self.ws.send_json({'id': self.seq, 'method': 'Runtime.evaluate', 'params': params})
        while True:
            message = self.ws.recv_json()
            if message.get('id') == self.seq:
                result = message.get('result', {})
                check('result' in result and 'exceptionDetails' not in result, f'Page failed: {expression}')
                return result['result'].get('value')

    def wait(self, expression):
        wait_for(lambda: self.evaluate(f'Boolean({expression})'), f'Desktop condition: {expression}')

    def send(self, message):
        self.evaluate(f'setInput({json.dumps(message)}); document.getElementById("send").click()')


def diagnose_startup(build, proc, profile, version):
    # A retiring Windows service can lock its state file. Still check the window and preserve the original failure.
    print('Desktop exit code:', proc.poll(), 'port file:', (profile / 'DevToolsActivePort').exists())
    try:
        state = daemon.read_state()
        service = daemon.ping(state) if state else None
        print('Service state:', bool(state), 'responding:', bool(service),
              'expected version:', bool(service and service.get('version') == version))
    except Exception as error:
        print('Service diagnostic unavailable:', type(error).__name__)
    if proc.returncode is None:
        try:
            subprocess.run(['pwsh', '-NoProfile', '-NonInteractive', '-File', WINDOWS_CHECK,
                            '-App', build.app, '-ProcessId', str(proc.pid)], timeout=15, check=True)
        except (OSError, subprocess.SubprocessError) as error:
            print('Window diagnostic unavailable:', type(error).__name__)


@contextlib.contextmanager
def opened(build, env, version, client=None):
    profile = build.root / 'profile'
    (profile / 'DevToolsActivePort').unlink(missing_ok=True)
    if client:
        close_request = profile / 'close-request'
        close_request.unlink(missing_ok=True)
    image = build.kind == 'AppImage' and not client
    if image:
        # The runner has no FUSE. Keep the extracted CLI in this test's TMPDIR while its daemon outlives the UI.
        env = dict(env, APPIMAGE_EXTRACT_AND_RUN='1', NO_CLEANUP='1')
    args = [str(build.app)] if not client else client
    args = [*args, f'--user-data-dir={profile}', '--remote-debugging-port=0', '--disable-gpu']
    if sys.platform == 'linux':
        # The hosted virtual display has no user namespaces. This profile only renders the local demo.
        args.extend(['--disable-dev-shm-usage', '--no-sandbox'])
    options = {}
    if build.kind == 'rpm':
        args = ['xvfb-run', '-a', *args]
        options = dict(user='demo', group='demo', extra_groups=[])
    print('Starting', 'test update client' if client else 'installed application', version)
    proc = subprocess.Popen(args, cwd=build.root, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                            **options)
    try:
        try:
            window = Window(proc, profile)
        except Exception:
            if build.kind == 'windows' and not client:
                diagnose_startup(build, proc, profile, version)
            raise
        try:
            window.wait(f'view.overview.version === "{version}" && document.documentElement.dataset.theme === "light"')
            yield window
            if client:
                close_request.touch(exist_ok=False)
            else:
                window.evaluate('void setTimeout(() => window.close(), 100)')
            check(proc.wait(timeout=90) == 0, 'Desktop exit failed')
            if image:
                check_image_service(build, version)
        finally:
            window.ws.close()
    finally:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()


def check_image_service(build, version):
    # A successful ping alone misses a deleted executable: the next terminal needs to spawn it again.
    service = status()
    check(service and service['version'] == version, 'AppImage service did not survive closing the window')
    cli = Path(f"/proc/{service['pid']}/exe").readlink()
    check(cli.is_relative_to(build.root / 'temp') and os.access(cli, os.X_OK), 'Extracted service CLI disappeared')
    check(digest(cli) == digest(build.cli), 'Daemon CLI differs from the verified AppImage')
    print('AppImage service CLI still executable after window close:', version)


def status():
    state = daemon.read_state()
    return daemon.ping(state) if state else None


def stop():
    state = daemon.read_state()
    if state and daemon.ping(state):
        try:
            daemon._call(state, '/api/shutdown', {})
        except (http.client.RemoteDisconnected, http.client.IncompleteRead):
            # The old server can exit before its reply drains. A lost reply alone never means success.
            print('Incomplete shutdown reply; checking the original service')

    def stopped():
        if daemon.state_path().exists() or (state and daemon.ping(state) is not None):
            return False
        if state and sys.platform == 'darwin':
            try:
                os.kill(state['pid'], 0)
            except ProcessLookupError:
                return True
            return False
        return True

    wait_for(stopped, 'Service did not stop')


def restored(page, sid):
    page.wait(f'view.session === {json.dumps(sid)} && !view.state?.busy && input.value === "unsent demo"')
    page.wait('document.body.innerText.includes("demo complete")')
    print('History, draft and theme restored')


@contextlib.contextmanager
def terminal(sid):
    state = daemon.read_state()
    path = '/api/workbench/terminal'
    tid = daemon._call(state, path, dict(session=sid, action='start'))['id']
    try:
        check(status()['busy'], 'Terminal not reported busy')
        yield
    finally:
        daemon._call(state, path, dict(session=sid, action='close', id=tid))
    wait_for(lambda: not status()['busy'], 'Terminal remained busy')


@contextlib.contextmanager
def running_turn(model):
    # A separate session must also block installation without changing the draft under test.
    state = daemon.read_state()
    sid = daemon._call(state, '/api/sessions', {})['id']
    path = '/api/sessions/' + sid
    daemon._call(state, path + '/message', {'text': 'Run the background task'})
    try:
        wait_for(lambda: len(model.requests) == 2 and status()['busy'], 'No running background task')
        yield
        check(status()['busy'], 'Update interrupted a task')
    finally:
        daemon._call(state, path + '/interrupt', {})
    wait_for(lambda: not status()['busy'], 'Background task did not stop')
    check(len(model.requests) == 2, 'Unexpected model call during interruption')


def exercise(build, old, new, env, model):
    build.install(old, OLD)
    build.verify(OLD, env)
    with opened(build, env, OLD) as page:
        page.wait('view.overview.trust === true && !view.sending')
        page.send('Start demo')
        page.wait('view.session && !view.state?.busy && document.body.innerText.includes("demo complete")')
        sid = page.evaluate('view.session')
        page.evaluate('setInput("unsent demo"); keepDraft(); saveDrafts()')
        check(page.evaluate('window.freehandStorage.flush()') is True, 'Could not save draft')
        first = status()
        check(first['version'] == OLD and len(model.requests) == 1, 'Wrong service or unexpected model calls')
    print('Old service and local task verified')
    manual = upgrade(build, new, env, opened, restored, sid, status, terminal(sid), running_turn(model))
    stop()
    if manual:
        build.install(manual, NEW)
    build.verify(NEW, env)
    with opened(build, env, NEW) as page:
        restored(page, sid)
        second = status()
        check(second['version'] == NEW and second['build'] != first['build'], 'Old service still active')
        check(page.evaluate('freehandDesktop.automaticUpdates()') is True, 'Unexpected default')
        check(page.evaluate('freehandDesktop.automaticUpdates(false)') is False, 'Cannot disable updates')
    with opened(build, env, NEW) as page:
        restored(page, sid)
        check(page.evaluate('freehandDesktop.automaticUpdates()') is False, 'Update switch did not persist')
        page.send('Wait for interruption')
        page.wait('!view.sending && document.querySelector("[data-kind=tool].running")')
        check(status()['busy'], 'Running tool not reported')
        # The composer deliberately ignores a second click within 700 ms of sending.
        page.wait('Date.now() - view.sentAt >= 700 && document.querySelector("#send.stop:not(:disabled)")')
        page.evaluate('document.getElementById("send").click()')
        page.wait('!view.sending && view.state && !view.state.busy && document.body.textContent.includes("Stopped")')
        check(len(model.requests) == 3, 'Task was not interrupted')
        page.send('Continue')
        page.wait('!view.state.busy && document.body.innerText.includes("continued demo")')
        check(len(model.requests) == 4 and page.evaluate('view.session') == sid, 'Did not continue the same session')
    stop()
    config = Path(env['FREEHAND_HOME']) / 'config.json'
    saved = digest(config)
    build.remove()
    check(digest(config) == saved, 'Uninstall changed user settings')
    print('PASS: service replacement, preferences, interrupt/resume and uninstall')


def main(kind, folder):
    old, new = installers(Path(folder).resolve(), kind)
    script = [[say('demo complete')], [call('bash', 1, command='sleep 45')],
              [call('bash', 2, command='sleep 45')], [say('continued demo')]]
    with tempfile.TemporaryDirectory() as work, contextlib.closing(FakeResponses(script)) as model:
        root = Path(work).resolve()
        build = Installation(root, kind)
        home, profile, project = root / 'home', root / 'profile', root / 'demo'
        for path in (home, profile, project, root / 'temp'):
            path.mkdir()
        os.environ['FREEHAND_HOME'] = str(home)
        env = {k: v for k, v in os.environ.items() if not k.startswith(
            ('FREEHAND_', 'GITHUB_', 'GH_', 'COPILOT_', 'OPENAI_', 'ANTHROPIC_', 'ACTIONS_', 'ELECTRON_'))}
        env.update(HOME=str(root), FREEHAND_HOME=str(home), CFFIXED_USER_HOME=str(root), TMPDIR=str(root / 'temp'),
                   FREEHAND_WEB_IDLE_S='45', XDG_CONFIG_HOME=str(root / 'config'), XDG_CACHE_HOME=str(root / 'cache'))
        config = dict(api_base=model.url, session_titles='off', web_theme='light', projects={str(project): 'trusted'})
        (home / 'config.json').write_text(json.dumps(config))
        (profile / 'state.json').write_text(json.dumps({'folder': str(project)}))
        if kind == 'rpm':
            env.update(USER='demo', LOGNAME='demo', SHELL='/bin/bash')
            for path in [root, *root.rglob('*')]:
                shutil.chown(path, 'demo', 'demo')
        try:
            exercise(build, old, new, env, model)
        finally:
            if status() and not status()['busy']:
                stop()


if __name__ == '__main__':
    main(*sys.argv[1:])
