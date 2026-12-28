"""One-off native install checks. Only the Mac path may run outside a disposable hosted runner."""
from __future__ import annotations

import hashlib
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

OLD, NEW = '0.2.0', '0.2.1'
WINDOWS_CHECK = Path(__file__).with_name('preview_windows.ps1')
# Pin both ends: the old public release and the exact draft assets from build 52264996948.
PACKAGES = {
    'arm64': ('Freehand-{}-arm64.dmg',
              '9131f45113e60473b68ead9a7ecf89272d97150c808539233a10344874146a3a',
              'c54f3d80b653ac60a35828515f5559cf5a8a5c544b7bef2b08de2dfd0d128fe0'),
    'intel': ('Freehand-{}.dmg',
              '6337c917c516b8ab6abaa8f9b12893dfa285b62130be6a975936b1a72523fdb4',
              '6a828660472bb55a919d3bb4eb8d8a8d6264a3a2d41274451423a8d18c9dd642'),
    'windows': ('Freehand-Setup-{}.exe',
                '0156677713b2e44d840228da7c87e1549c2d57c8d4353acdf2c08486a8657b3d',
                'a87a1b14dd20721b00b1a6fade45a9d20b9ffb9908458eb8c632a3d93ed85881'),
    'AppImage': ('Freehand-{}.AppImage',
                 'eb83761cc012104a6afad837f16b6301a8969d365f0e2cb8ea82a27359546fd5',
                 '94bf9e0ed3c7a2680bfe8bc48ff61ea5a06a571a4486d968c6ea487e29f38d6b'),
    'deb': ('freehand-desktop_{}_amd64.deb',
            '0ad8811135a0d152211661ebefcf6ea7d4d2c515e11797ba8fd336171f7ae671',
            '81760dbbcdfbdd240d0697f5bda740aef6aa5a9eac5142667c2deca0a196c2ee'),
    'rpm': ('freehand-desktop-{}.x86_64.rpm',
            '375ef87b43da3866d6d626f23d33ed7db7646dad9d90f3bcd79108b676ba414b',
            '1a563e7da707fb52b6d73120dd3d8a401cc3ec77a0b0312470889ff80560e5cf'),
}


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def wait_for(condition, message, seconds=60):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := condition():
            return result
        time.sleep(0.2)
    raise TimeoutError(message)


def digest(file):
    with file.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def installers(folder, kind):
    template, before, after = PACKAGES[kind]
    old, new = (folder / template.format(v) for v in (OLD, NEW))
    check(digest(old) == before, 'Wrong 0.2.0 release asset')
    check(digest(new) == after, 'Not the approved 0.2.1 release asset')
    print('Both installer digests verified:', old.name, new.name)
    return old, new


def run(*args, **kwargs):
    subprocess.run(args, check=True, **kwargs)


def output(*args):
    return subprocess.check_output(args, text=True, timeout=30).strip()


class Installation:
    def __init__(self, folder, kind):
        self.kind = kind
        self.root = folder
        self.mac = kind in ('arm64', 'intel')
        expected = 'darwin' if self.mac else 'win32' if kind == 'windows' else 'linux'
        check(sys.platform == expected, 'Wrong platform')
        arch = 'arm64' if kind == 'arm64' else 'x86_64'
        check(platform.machine().lower().replace('amd64', 'x86_64') == arch, 'Wrong CPU')
        if not self.mac:
            check(os.environ.get('RUNNER_ENVIRONMENT') == 'github-hosted', 'Requires a disposable hosted runner')
        if self.mac:
            self.bundle = folder / 'Freehand.app'
            self.app = self.bundle / 'Contents/MacOS/Freehand'
            self.cli = self.bundle / 'Contents/Resources/freehand/freehand'
        elif kind == 'windows':
            self.app = folder / 'installed/Freehand.exe'
            self.cli = self.app.parent / 'resources/freehand/freehand.exe'
        elif kind == 'AppImage':
            self.app = folder / 'Freehand.AppImage'
            self.cli = folder / 'squashfs-root/resources/freehand/freehand'
        else:
            self.app = Path('/opt/Freehand/freehand-desktop')
            self.cli = self.app.parent / 'resources/freehand/freehand'
        check(not self.app.exists(), 'Never overwrite a pre-existing installation')

    def install(self, file, version):
        print('Installing', file.name)
        if self.mac:
            mount = self.root / 'image'
            run('hdiutil', 'attach', '-readonly', '-nobrowse', '-mountpoint', mount, file)
            try:
                check((mount / 'Applications').readlink() == Path('/Applications'), 'Bad Applications link')
                if self.bundle.exists():
                    self.bundle.rename(self.root / 'retired.app')
                run('ditto', mount / 'Freehand.app', self.bundle)
            finally:
                run('hdiutil', 'detach', mount)
            run('codesign', '--verify', '--deep', '--strict', self.bundle)
            check(output('lipo', '-archs', self.app) == platform.machine(), 'Wrong Mac executable')
            plist = self.bundle / 'Contents/Info.plist'
            check(output('plutil', '-extract', 'CFBundleShortVersionString', 'raw', plist) == version, 'Bad plist')
        elif self.kind == 'windows':
            # NSIS requires an unquoted final /D argument, including when the path contains spaces.
            subprocess.run(f'"{file}" /S /D={self.app.parent}', check=True, timeout=120)
        elif self.kind == 'AppImage':
            shutil.copyfile(file, self.app)
            self.app.chmod(0o755)
        elif self.kind == 'deb':
            run('sudo', 'apt-get', '-y', '--no-remove', 'install', file)
        else:
            run('dnf', '-y', 'install' if version == OLD else 'upgrade', file)

    def verify(self, version, env):
        if self.kind == 'rpm':
            actual = output('rpm', '-q', '--qf', '%{VERSION} %{ARCH}', 'freehand-desktop')
            check(actual == f'{version} x86_64', 'Unexpected RPM')
        if self.kind == 'deb':
            actual = output('dpkg-query', '-W', '-f=${Version} ${Architecture}', 'freehand-desktop')
            check(actual == f'{version} amd64', 'Unexpected deb')
        if self.kind in ('deb', 'rpm'):
            entry = Path('/usr/share/applications/freehand-desktop.desktop')
            check(str(self.app) in entry.read_text(), 'Missing desktop launch command')
        if self.kind == 'AppImage':
            if self.cli.exists():
                shutil.rmtree(self.root / 'squashfs-root')
            run(self.app, '--appimage-extract', cwd=self.root, stdout=subprocess.DEVNULL)
        if self.kind == 'windows' and version == NEW:
            # NSIS checks for running programs under the install root. Even a CLI probe can interfere.
            marker = self.root / 'client/setup.pid'
            check(marker.is_file(), 'The updater did not start NSIS')
            pid = int(marker.read_text())
            check(pid > 0, 'Invalid installer PID')
            setup = self.root / 'profile/updates/Freehand-Setup.exe'
            run('pwsh', '-NoProfile', '-NonInteractive', '-File', WINDOWS_CHECK, '-App', self.app,
                '-Setup', setup, '-ProcessId', str(pid), timeout=120)
        elif self.kind == 'windows':
            def installed():
                try:
                    return subprocess.check_output([self.cli, '--version'], env=env, text=True,
                                                   timeout=15).strip() == f'freehand {version}'
                except (OSError, subprocess.SubprocessError):
                    return False
            wait_for(installed, 'NSIS did not finish installing the expected CLI', 120)
        check(self.app.is_file(), 'No installed app')
        options = dict(user='demo', group='demo', extra_groups=[]) if self.kind == 'rpm' else {}
        shown = subprocess.check_output([self.cli, '--version'], env=env, text=True, timeout=30, **options).strip()
        check(shown == f'freehand {version}', 'Wrong bundled CLI')
        print('Installed CLI:', shown)

    def remove(self):
        if self.mac:
            shutil.rmtree(self.bundle)
        elif self.kind == 'windows':
            run(self.app.with_name('Uninstall Freehand.exe'), '/S', timeout=120)
        elif self.kind == 'AppImage':
            self.app.unlink()
        elif self.kind == 'deb':
            run('sudo', 'apt-get', '-y', 'remove', 'freehand-desktop')
        else:
            run('dnf', '-y', 'remove', 'freehand-desktop')
        wait_for(lambda: not self.app.exists(), 'Uninstaller left the executable behind')
        if self.kind in ('deb', 'rpm'):
            entry = Path('/usr/share/applications/freehand-desktop.desktop')
            check(not entry.exists() and not self.cli.exists(), 'Desktop entry or CLI left behind')
            query = ['rpm', '-q'] if self.kind == 'rpm' else ['dpkg-query', '-W', '-f=${db:Status-Status}']
            result = subprocess.run([*query, 'freehand-desktop'], capture_output=True, text=True)
            check(result.returncode == 1 or (self.kind == 'deb' and result.stdout == 'config-files'),
                  'Package still installed')


if __name__ == '__main__':
    kind, directory = sys.argv[1:]
    target = Path(directory).resolve()
    filename = PACKAGES[kind][0].format(OLD)
    url = f'https://github.com/microsoft/FreeHand/releases/download/v{OLD}/{filename}'
    with tempfile.NamedTemporaryFile(dir=target, delete=False) as tmp:
        with urllib.request.urlopen(url, timeout=90) as response:
            shutil.copyfileobj(response, tmp)
    Path(tmp.name).replace(target / filename)
    installers(target, kind)
