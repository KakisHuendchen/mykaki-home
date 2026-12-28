"""Exercise the installer and stdio wrapper without installing or authenticating."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import plistlib
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


PACKAGE = Path(__file__).resolve().parent/'portable'
if not PACKAGE.is_dir():
    PACKAGE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('local_setup', PACKAGE/'setup.py')
setup = importlib.util.module_from_spec(spec)
with patch.object(sys, 'path', sys.path.copy()), patch.dict(sys.modules):
    spec.loader.exec_module(setup)
app = setup.app


class Installer(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        self.scratch = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        # A test runner may keep TMPDIR on an actual removable disk. Keep
        # synthetic data private without starting diskutil for the fixture.
        original = app.volume_uuid
        self.enterContext(patch.object(app, 'volume_uuid', side_effect=lambda path:
            '' if self.scratch in path.parents else original(path)))
        self.directory = self.scratch/'私有目录 with spaces'
        self.dest = self.scratch/'settings'/'install.json'
        self.root = self.scratch/'plugin'
        self.server = self.root/'server'
        self.server.mkdir(parents=True)
        self.requirements = self.server/'portable-requirements.txt'
        self.requirements.write_text('example==1')
        self.enterContext(patch.multiple(app, ROOT=self.root, SERVER=self.server, CONFIG=self.dest))
        self.calls = self.enterContext(patch.object(setup, 'run', side_effect=self.fake_command))
        self.enterContext(patch.object(setup.shutil, 'which', return_value='/test/bin/node'))
        self.enterContext(patch.object(setup.subprocess, 'run', side_effect=AssertionError('real process')))
        self.logs = self.enterContext(contextlib.redirect_stdout(io.StringIO()))

    def fake_command(self, cmd, env, **options):
        data = Path(env['HOME'])
        if '--init' in cmd:
            for name in ('mi-home-cli', 'mijia-cloud'):
                (data/name).mkdir(mode=0o700, exist_ok=True)
        if cmd[1:4] == ['-IB', '-m', 'venv']:
            venv = Path(cmd[4])
            (venv/'pyvenv.cfg').touch()
            (venv/'bin').mkdir()
            (venv/'bin/python').touch(mode=0o700)
        if cmd[-1] == '--version':
            return Mock(stdout=b'v22.1.0')
        if cmd[-2:] == ['auth', 'login']:
            (data/'mijia-cloud/login-qr.png').touch(mode=0o600)
            return Mock(stdout=b'{"result":{"authenticated":false,"qrUrl":"PRIVATE"}}')
        if cmd[-2:] == ['auth', 'poll']:
            return Mock(stdout=b'{"result":{"authenticated":true}}')
        return Mock(returncode=0)

    def install(self):
        setup.main(['--data-dir', str(self.directory)])

    def test_manifest(self):
        plugin = json.loads((PACKAGE/'plugin.json').read_text())
        server = json.loads((PACKAGE/'mcp.json').read_text())['mcpServers'][plugin['name']]
        self.assertEqual(server, dict(command='python3', args=['-IB', '${PLUGIN_ROOT}/launcher.py'],
                                      cwd='${PLUGIN_ROOT}', type='stdio'))
        self.assertTrue((PACKAGE/'launcher.py').is_file())

    def test_setup_and_launch_only_after_success(self):
        self.install()
        commands = [c.args[0] for c in self.calls.call_args_list]
        self.assertIn('venv', commands[1])
        self.assertIn('--require-virtualenv', commands[2])
        self.assertIn('--no-cache-dir', commands[2])
        self.assertEqual(commands[2][-1], str(self.requirements))
        self.assertEqual(commands[-1][-1], '--check')
        self.assertEqual(self.dest.stat().st_mode & 0o777, 0o600)
        self.assertEqual(app.installed(), (self.directory, '', '/test/bin/node'))
        self.assertEqual(list(self.server.iterdir()), [self.requirements])
        self.calls.reset_mock()
        with patch.dict(os.environ, MIJIA_AUTH_FILE='PRIVATE', MI_HOME_CONFIG_DIR='PRIVATE',
                        OTHER_API_KEY='PRIVATE'), patch.object(os, 'execve') as replace:
            app.main()
        self.calls.assert_not_called()
        exe, cmd, env = replace.call_args.args
        self.assertEqual(exe, commands[-1][0])
        self.assertEqual(cmd, commands[-1][:-1])
        self.assertEqual(env['MI_HOME_CONFIG_DIR'], str(self.directory/'mi-home-cli'))
        self.assertNotIn('PRIVATE', str(env))
        setup.main(['--check'])
        self.calls.assert_called_once()
        self.assertEqual(self.calls.call_args.args[0][-1], '--check')

    def test_upgrade_retains_state_and_creates_distinct_venv(self):
        self.install()
        first = app.runtime(self.directory)
        session = self.directory/'mi-home-cli'/'fixture'
        session.write_text('PRIVATE')
        self.requirements.write_text('example==2')
        self.install()
        self.assertTrue(first.exists())
        self.assertNotEqual(first, app.runtime(self.directory))
        self.assertEqual(session.read_text(), 'PRIVATE')
        self.assertNotIn('PRIVATE', self.dest.read_text())
        before = self.dest.read_bytes()
        self.calls.side_effect = RuntimeError
        with self.assertRaises(RuntimeError):
            setup.main(['--data-dir', str(self.scratch/'other')])
        self.assertEqual(before, self.dest.read_bytes())

    def test_login_flows_are_explicit(self):
        self.install()
        self.assertNotIn('auth', str(self.calls.call_args_list))
        setup.main(['--login'])
        cmd = self.calls.call_args.args[0]
        self.assertIn('--scan', cmd)
        self.assertIn('--no-browser', cmd)
        (self.server/'mijia-cloud/scripts').mkdir(parents=True)
        (self.server/'mijia-cloud/scripts/mijia.mjs').touch()
        setup.main(['--scene-login'])
        self.assertIn('login-qr.png', self.logs.getvalue())
        self.assertNotIn('PRIVATE', self.logs.getvalue())
        setup.main(['--scene-poll'])
        self.assertEqual(self.calls.call_args.args[0][-2:], ['auth', 'poll'])
        self.assertFalse((self.directory/'mijia-cloud/login-qr.png').exists())

    def test_rejects_missing_volume_changed_identity_and_internal_paths(self):
        with patch.object(Path, 'is_mount', return_value=False):
            with self.assertRaises(app.Error):
                app.location(Path('/Volumes/Fixture/AppData'))
        for path in [Path('relative'), self.root/'data', self.root, self.root.parent]:
            with self.assertRaises(app.Error):
                app.location(path)
        self.calls.assert_not_called()
        self.install()
        with patch.object(app, 'volume_uuid', return_value='other'), self.assertRaises(app.Error):
            app.installed()
        data = {'MountPoint': '/Volumes/Fixture', 'Writable': True, 'VolumeUUID': 'test'}
        with patch.object(Path, 'is_mount', return_value=True), patch.object(sys, 'platform', 'darwin'), \
                patch.object(setup.subprocess, 'check_output', return_value=plistlib.dumps(data)):
            self.assertEqual(app.volume_uuid(Path('/Volumes/Fixture/data')), 'test')

    def test_does_not_install_automatically(self):
        with self.assertRaises(FileNotFoundError), patch.object(os, 'execve', side_effect=AssertionError):
            app.main()
        self.assertFalse(self.dest.parent.exists())
        self.calls.assert_not_called()


if __name__ == '__main__':
    unittest.main()
