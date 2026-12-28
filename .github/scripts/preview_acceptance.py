"""Drive real installed desktops in a disposable profile with a scripted loopback model."""
from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path

from preview_upgrade import upgrade
from preview_installers import OLD, NEW, Installation, check, digest, installers, wait_for

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'src'), str(ROOT / 'tests')]
from fakes import FakeResponses, call, say
from freehand import daemon
from freehand.runtime.wsclient import WebSocket


class Window:
    def __init__(self, process, profile):
        port = profile / 'DevToolsActivePort'

        def page():
            check(process.poll() is None, f'Desktop exited during startup ({process.returncode})')
            try:
                number = int(port.read_text().splitlines()[0])
                with urllib.request.urlopen(f'http://127.0.0.1:{number}/json/list', timeout=3) as response:
                    for tab in json.load(response):
                        if tab['type'] == 'page' and tab['url'].startswith('http://127.0.0.1:'):
                            return tab['webSocketDebuggerUrl']
            except (OSError, IndexError, ValueError):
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


@contextlib.contextmanager
def opened(build, env, version, client=None):
    profile = build.root / 'profile'
    (profile / 'DevToolsActivePort').unlink(missing_ok=True)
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
        window = Window(proc, profile)
        try:
            window.wait(f'view.overview.version === "{version}" && document.documentElement.dataset.theme === "light"')
            yield window
            window.evaluate('void setTimeout(() => window.close(), 100)')
            check(proc.wait(timeout=90) == 0, 'Desktop exit failed')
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


def status():
    state = daemon.read_state()
    return daemon.ping(state) if state else None


def stop():
    state = daemon.read_state()
    if state and daemon.ping(state):
        daemon._call(state, '/api/shutdown', {})
    wait_for(lambda: not daemon.read_state(), 'Service did not stop')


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
        if kind == 'AppImage':
            env['APPIMAGE_EXTRACT_AND_RUN'] = '1'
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
