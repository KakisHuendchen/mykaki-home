"""Offline wizard tests. Never install packages, log in, or launch Preview."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch


package = Path(__file__).resolve().parent/'portable'
if not package.is_dir():
    package = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('desktop_wizard', package/'wizard.py')
wizard = importlib.util.module_from_spec(spec)
with patch.object(sys, 'path', sys.path.copy()), patch.dict(sys.modules):
    spec.loader.exec_module(wizard)


class DesktopWizard(unittest.TestCase):
    def setUp(self):
        self.addCleanup(os.umask, os.umask(0o077))
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.data = self.root/'空白数据目录 1'
        self.data.mkdir()
        self.config = self.root/'location.json'
        self.enterContext(patch.object(wizard.app, 'CONFIG', self.config))
        self.enterContext(patch.object(wizard.app, 'volume_uuid', return_value='offline'))
        self.enterContext(patch.object(wizard.app, 'installed', return_value=(self.data,'offline','')))
        self.enterContext(patch.object(wizard.app, 'command', return_value=['fixture']))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(contextlib.redirect_stderr(self.output))
        self.ask = self.enterContext(patch('builtins.input', side_effect=AssertionError('unexpected prompt')))
        self.secure = self.enterContext(patch.object(wizard.getpass, 'getpass', return_value='A'*43))
        self.run = self.enterContext(patch.object(wizard.subprocess, 'run', side_effect=self.process))
        self.mode = 'native_only'
        self.saved = False
        self.ops = []
        self.polls = 0

    def process(self, command, **options):
        if command[0] == '/usr/bin/open':
            self.assertEqual(command[1:3], ['-b','com.apple.Preview'])
            self.assertEqual(Path(command[3]), self.data/'mijia-cloud/login-qr.png')
            self.ops.append('preview')
            return Mock(returncode=0)
        self.assertEqual(command[:3], [sys.executable,'-IB',str(package/'setup.py')])
        op = command[3]
        self.ops.append(op)
        result = ''
        if op == '--data-dir':
            self.assertEqual(command[4], str(self.data))
            self.config.touch()
        elif op == '--status':
            result = json.dumps(dict(mode=self.mode, scene_profile_present=self.saved))
        elif op == '--server-url':
            self.assertEqual(command[4], 'https://service.example/mcp')
            self.assertNotIn('A'*43, str(command))
            self.assertEqual(options['input'], 'A'*43 + '\n')
            self.mode = 'server'
            result = 'A'*43
        elif op == '--direct':
            self.mode = 'native_only'
        elif op == '--scene-login':
            (self.data/'mijia-cloud').mkdir(mode=0o700)
            (self.data/'mijia-cloud/login-qr.png').touch(mode=0o600)
            result = '使用 login-qr.png'
        elif op == '--scene-poll':
            self.polls += 1
            result = '等待扫码' if self.polls == 1 else '米家登录成功'
        elif op != '--check':
            self.fail('unexpected step')
        return Mock(returncode=0,stdout=result)

    def test_default_direct_and_explicit_preview(self):
        self.ask.side_effect = ['', str(self.data), '', '', '']
        with patch.object(sys,'platform','darwin'):
            wizard.main()
        self.assertEqual(self.ops, ['--data-dir','--status','--status','--scene-login','preview',
                                    '--scene-poll','--scene-poll','--check'])
        self.secure.assert_not_called()
        self.assertIn('米家登录成功', self.output.getvalue())

    def test_optional_server_entry_no_local_login(self):
        self.ask.side_effect = ['2', 'https://service.example/mcp', str(self.data)]
        wizard.main()
        self.assertEqual(self.ops, ['--data-dir','--status','--server-url','--status','--check'])
        self.secure.assert_called_once()
        self.assertNotIn('A'*43, self.output.getvalue())

    def test_blank_server_uses_native_even_when_login_deferred(self):
        self.ask.side_effect = ['2', '', str(self.data), 's']
        wizard.main()
        self.assertEqual(self.ops, ['--data-dir','--status','--status','--check'])
        self.secure.assert_not_called()

    def test_existing_server_not_changed_by_enter(self):
        self.config.touch()
        self.mode = 'server'
        self.ask.side_effect = ['']
        wizard.main()
        self.assertEqual(self.ops, ['--status','--status','--check'])
        self.assertEqual(self.mode, 'server')

    def test_switch_to_direct_reuses_existing_login(self):
        self.config.touch()
        self.mode = 'server'
        self.saved = True
        self.ask.side_effect = ['1', '']
        wizard.main()
        self.assertEqual(self.ops, ['--status','--direct','--status','--check'])

    def test_blocked_disconnect_never_assumes_direct(self):
        self.config.touch()
        self.mode = 'server'
        self.ask.side_effect = ['1']
        self.run.side_effect = [Mock(returncode=0,stdout='{"mode":"server"}'),
                                Mock(returncode=1,stderr='PRIVATE')]
        with self.assertRaises(wizard.app.Error):
            wizard.main()
        self.assertEqual(self.run.call_count,2)
        self.assertNotIn('PRIVATE', self.output.getvalue())

    def test_reject_leaked_or_insecure_urls_before_prompting_for_token(self):
        self.ask.side_effect = ['2','https://user:pw@site.example','https://site.example/?token=secret',
                                'http://site.example','https://site.example:0','https://site.example/mcp']
        self.assertEqual(wizard.ask_mode(),'https://site.example/mcp')
        self.secure.assert_not_called()
        self.run.assert_not_called()

    def test_no_echo_fallback_or_invalid_pairing_code(self):
        self.secure.side_effect = [wizard.getpass.GetPassWarning('fallback'),'bad']
        for _ in range(2):
            with self.assertRaises(wizard.app.Error):
                wizard.pair('https://service.example/mcp')
        self.run.assert_not_called()

    def test_reject_redirected_qr(self):
        target = self.data/'fixture'
        target.touch(mode=0o600)
        folder = self.data/'mijia-cloud'
        folder.mkdir(mode=0o700)
        (folder/'login-qr.png').symlink_to(target)
        with self.assertRaises(wizard.app.Error):
            wizard.show_qr(self.data)
        self.run.assert_not_called()


if __name__ == '__main__':
    unittest.main()
