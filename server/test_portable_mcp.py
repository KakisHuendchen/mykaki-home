"""Offline tests. No Xiaomi accounts, network calls or user profiles."""
import asyncio
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

import portable_mcp as portable


class Storage(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.folder/'one'

    def test_create_and_reuse_private_storage(self):
        root, token = portable.prepare(self.path, True)
        self.assertIsNone(token)
        self.assertFalse((root/'gateway-token').exists())
        _, token = portable.prepare(self.path, True, True)
        self.assertEqual(len(token), 43)
        self.assertEqual(portable.prepare(self.path, True, True)[1], token)
        self.assertEqual(portable.prepare(self.path, False, True)[1], token)
        self.assertNotEqual(portable.prepare(self.folder/'two', True, True)[1], token)
        (root/'gateway-token').chmod(0o644)
        with self.assertRaises(portable.ConfigurationError):
            portable.prepare(root, False, True)
        (root/'gateway-token').chmod(0o600)
        (root/'gateway-token').write_text('short')
        with self.assertRaises(portable.ConfigurationError):
            portable.prepare(root, False, True)

    def test_rejects_shared_or_redirected_paths(self):
        for path in (Path('relative'), portable.HERE/'data'):
            with self.assertRaises(portable.ConfigurationError):
                portable.prepare(path)
        self.path.mkdir(mode=0o700)
        self.path.chmod(0o755)
        with self.assertRaises(portable.ConfigurationError):
            portable.prepare(self.path, True)
        self.path.chmod(0o700)
        (self.path/'mi-home-cli').symlink_to(self.folder)
        with self.assertRaises(portable.ConfigurationError):
            portable.prepare(self.path, True)
        self.assertFalse((self.path/'gateway-token').exists())

    def test_accounts_are_isolated(self):
        import automation_runtime as runtime
        import worker
        network = self.enterContext(patch('socket.socket.connect', side_effect=AssertionError))
        self.enterContext(patch.dict(os.environ, MI_PROFILE='other', MI_HOME_CONFIG_DIR='other'))
        self.enterContext(patch.multiple(runtime, DATA=None, STORE=None, PROFILE=None, NODE=None))
        for path in (self.path, self.folder/'two'):
            root, _ = portable.prepare(path, True)
            self.assertFalse(any(portable.configure(root).values()))
            self.assertEqual(worker.home.profile().path, root/'mi-home-cli'/'profiles'/'default')
            self.assertEqual(runtime.PROFILE, root/'mijia-cloud')
            self.assertEqual(runtime.STORE, root/'automation.sqlite3')
            result = portable.exchange('list', {})
            self.assertEqual(result['rules'], [])
            self.assertEqual(result['login'], 'unavailable')
            self.assertTrue(runtime.STORE.is_file())
            self.assertEqual(portable.dispatch('mijia_devices', {})['reason'], 'auth')
        network.assert_not_called()

    def test_native_only_and_parameter_limits(self):
        import worker
        with patch.object(portable, 'dispatch') as route:
            for explicit in ('auto', 'native_disabled', 'native_only'):
                params = {'mode': explicit}
                portable.exchange('create', params)
                expected = 'native_only' if explicit == 'auto' else explicit
                route.assert_called_with('mijia_automation', {'op': 'create', 'mode': expected})
                self.assertEqual(params['mode'], explicit)
            portable.exchange('preview', {})
            route.assert_called_with('mijia_automation', {'op': 'preview', 'mode': 'native_only'})
        with patch.object(worker, 'run') as backend:
            for val in (float('nan'), 'x' * worker.MAX_INPUT):
                self.assertFalse(portable.exchange('create', {'value': val})['ok'])
            backend.assert_not_called()

    def test_discovery_uses_local_worker(self):
        class Server:
            tools = {}

            def tool(self, annotations):
                def add(f):
                    self.tools[f.__name__] = (f, annotations)
                    return f
                return add

        mcp = Server()
        portable.register(mcp)
        with patch.object(portable, 'dispatch', return_value={}) as local:
            for name in ('mijia_devices', 'mijia_state'):
                func, hints = mcp.tools[name]
                self.assertTrue(hints['readOnlyHint'])
                asyncio.run(func('风扇'))
                local.assert_called_with(name, {'query': '风扇', 'home': '', 'room': ''})
            asyncio.run(mcp.tools['mijia_automations'][0]())
            local.assert_called_with('mijia_automation', {'op': 'list'})
            for tool, op in [('mijia_control_preview', 'device_preview'),
                             ('mijia_control', 'device_execute')]:
                asyncio.run(mcp.tools[tool][0]('风扇', 'fan.on', False, expected_value=True))
                local.assert_called_with('mijia_automation', dict(
                    op=op, query='风扇', room='', home='', operation='fan.on',
                    value=False, expected_value=True))
        self.assertFalse(mcp.tools['mijia_control'][1]['readOnlyHint'])


class HTTP(unittest.IsolatedAsyncioTestCase):
    async def test_gateway(self):
        app = AsyncMock()
        token = b'x' * 43
        proxy = portable.Gateway(app, token)
        valid = (b'authorization', b'Bearer ' + token)
        scope = dict(type='http', path='/mcp', headers=[valid])
        for changed in ({'headers': []}, {'headers': [(b'authorization', b'Bearer unknown')]},
                        {'headers': [valid, valid]}, {'path': '/other'},
                        {'headers': [valid, (b'Origin', b'null')]}, {'query_string': b'key=x'}):
            send = AsyncMock()
            await proxy(dict(scope, **changed), None, send)
            self.assertEqual(send.await_args_list[0].args[0]['status'], 401)
            self.assertNotIn(token.decode(), str(send.await_args_list))
            app.assert_not_awaited()
        await proxy(scope, None, AsyncMock())
        app.assert_awaited_once()
        self.assertEqual(app.await_args.args[0]['headers'], [])


if __name__ == '__main__':
    unittest.main()
