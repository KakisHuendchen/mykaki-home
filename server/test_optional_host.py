"""Private server acceptance tests. All Xiaomi calls use fixtures."""
import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import httpx

import automation_runtime as runtime
import optional_host as host
import portable_mcp as portable
import server_link
from test_automation_engine import MON, timer, found


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.base = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.host, _ = portable.prepare(self.base/'host', True)
        self.desktop, _ = portable.prepare(self.base/'desktop', True)
        self.instance, self.key = host.credentials(self.host, init=True)
        self.headers = {'Authorization':'Bearer '+self.key.decode(),
                        'X-Mykaki-Instance':self.instance}
        self.enterContext(patch.dict('os.environ', MI_HOME_CONFIG_DIR=str(self.host/'mi-home-cli')))
        self.enterContext(patch.multiple(runtime, STORE=self.host/'a.sqlite3',PROFILE=self.host/'mijia-cloud'))
        self.resolve = self.enterContext(patch.object(runtime.devices,'resolve',return_value=timer()))
        self.backend = Mock()
        self.backend.native.return_value = dict(status='ready')
        self.backend.probe.return_value = dict(status='unsupported')
        self.backend.create.return_value = found()
        self.backend.switch.return_value = found(True)
        self.backend.fire.return_value = True
        self.enterContext(patch.object(runtime,'Backend',return_value=self.backend))
        self.signed_in = Mock(return_value=True)
        self.app = host.Service(self.instance,self.key,portable.dispatch,lambda: 0,self.signed_in)

    async def asyncSetUp(self):
        self.client = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url='http://localhost'))
        self.queue = asyncio.Queue()
        self.replies = asyncio.Queue()
        self.task = asyncio.create_task(self.app({'type':'lifespan'}, self.queue.get, self.replies.put))
        await self.queue.put({'type':'lifespan.startup'})
        self.assertEqual((await self.replies.get())['type'],'lifespan.startup.complete')

    async def asyncTearDown(self):
        await self.queue.put({'type':'lifespan.shutdown'})
        await asyncio.wait_for(self.task,timeout=2)
        self.assertEqual((await self.replies.get())['type'],'lifespan.shutdown.complete')
        self.assertFalse(self.app.healthy())

    async def invoke(self, op='create', **args):
        r = await self.client.post(host.PATH, headers=self.headers,
            json=dict(name='mijia_automation',args=dict(args,op=op)))
        self.assertEqual(r.status_code,200)
        self.assertEqual(r.headers['X-Mykaki-Instance'],self.instance)
        self.assertNotIn(self.key.decode(),r.text)
        return r.json()

    async def test_host_needs_private_account_and_key(self):
        self.assertEqual(host.credentials(self.host),(self.instance,self.key))
        with self.assertRaises(server_link.LinkError):
            with server_link.direct(self.host):
                self.fail('Host cannot accept unpaired desktop requests')
        (self.host/host.KEY).chmod(0o644)
        with self.assertRaises(PermissionError):
            host.credentials(self.host)

    async def test_only_handshake_before_instance_verification(self):
        req = dict(name='handshake',args={})
        self.assertEqual((await self.client.post(host.PATH,json=req)).status_code,401)
        headers = dict(self.headers)
        del headers['X-Mykaki-Instance']
        async def handshake():
            return (await self.client.post(host.PATH,headers=headers,json=req)).json()
        self.assertTrue((await handshake())['ready'])
        self.signed_in.return_value = False
        self.assertFalse((await handshake())['ready'])
        req = dict(name='mijia_automation',args={'op':'create'})
        for pin in (None,'x'*32):
            if pin:
                headers['X-Mykaki-Instance'] = pin
            r = await self.client.post(host.PATH,headers=headers,json=req)
            self.assertEqual(r.status_code,409)
        self.resolve.assert_not_called()

    async def test_rejects_invalid_requests(self):
        for body,code in [(b'{}',400), (b'{"name":"handshake","name":"handshake","args":{}}',400),
                          (b'x'*(host.MAX_BODY+1),413),
                          (json.dumps(dict(name='configure',args={})).encode(),400)]:
            r = await self.client.post(host.PATH,content=body,
                headers=dict(self.headers,**{'Content-Type':'application/json'}))
            self.assertEqual(r.status_code,code)
        self.resolve.assert_not_called()

    async def test_scheduler_issue_stops_create(self):
        with patch.object(self.app,'healthy',return_value=False):
            self.assertEqual((await self.invoke())['status'],'unavailable')
            self.assertEqual((await self.invoke('list'))['rules'],[])
        self.resolve.assert_not_called()

    async def test_native_first_and_no_duplicate(self):
        self.backend.probe.return_value=dict(status='ready')
        preview = await self.invoke('preview', mode='auto')
        out = await self.invoke(mode='auto', preview_id=preview['preview_id'])
        self.assertEqual((out['rule']['route'],out['rule']['state']),('native','active'))
        self.backend.probe.return_value = found(True)
        self.assertEqual((await self.invoke('preview',mode='auto'))['status'],'duplicate')
        self.backend.create.assert_called_once()
        self.assertEqual(runtime.Engine(runtime.STORE,self.backend).tick(MON)['fired'],0)

    async def test_unsupported_cannot_schedule_on_desktop_or_paired_server(self):
        out = portable.selected_route(self.desktop,None,'mijia_automation',dict(op='preview',mode='auto'))
        self.assertEqual(out['status'],'unsupported')
        self.assertEqual((await self.invoke('preview',mode='auto'))['status'],'unsupported')
        self.assertEqual((await self.invoke(mode='auto'))['status'],'preview_required')
        self.assertEqual((await self.invoke('list'))['rules'],[])
        self.assertEqual(runtime.Engine(runtime.STORE,self.backend).tick(MON)['fired'],0)
        self.backend.fire.assert_not_called()
        self.backend.create.assert_not_called()

    async def test_uncertainty_never_falls_back(self):
        for mode in ('native_only','native_disabled'):
            self.assertEqual((await self.invoke('preview',mode=mode))['status'],'unsupported')
        for code in ('unknown','conflict','unavailable','auth','timeout'):
            self.backend.probe.return_value = dict(status=code)
            self.assertFalse((await self.invoke('preview'))['ok'])
        self.assertFalse((await self.invoke('list'))['rules'])
        self.backend.create.assert_not_called()
        self.backend.fire.assert_not_called()
