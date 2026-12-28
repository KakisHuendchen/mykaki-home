"""Exercise desktop pairing and routing using an in-memory transport only."""
import asyncio
import json
from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import httpx
import server_link as links


class LinkTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.path = self.root/'server-link.json'
        self.token = 'q' * 43
        self.url = 'https://first.invalid/home/mcp'
        self.host_id = '1' * 32
        self.next_id = '2' * 32
        self.requests = []
        self.rules = []
        self.reply = None
        self.handshake = {}
        self.wrong = False
        self.offline = False
        transport = httpx.MockTransport(lambda request:self.serve(request))
        original = httpx.Client

        def fake_client(**args):
            self.assertFalse(args['trust_env'])
            self.assertFalse(args['follow_redirects'])
            self.assertEqual(args['timeout'].read, 65)
            return original(transport=transport, **args)

        self.enterContext(patch.object(links.httpx, 'Client', side_effect=fake_client))

    def serve(self, req):
        self.requests.append(req)
        self.assertEqual(req.method, 'POST')
        self.assertEqual(req.headers['Authorization'],'Bearer ' + self.token)
        instance = self.next_id if req.url.host == 'second.invalid' else self.host_id
        body = json.loads(req.content)
        self.assertEqual(set(body),{'name','args'})
        if body['name'] == 'handshake':
            payload = dict(ok=True, protocol='mykaki-home/1', instance=instance,
                           scheduler=True, native_first=True, ready=True)
            payload.update(self.handshake)
        else:
            if self.offline:
                raise httpx.ReadTimeout(self.token)
            self.assertEqual(req.headers['X-Mykaki-Instance'], instance)
            if self.reply is not None:
                return self.reply
            if body['name'] == 'mijia_automation':
                payload = dict(ok=True, source='mykaki_rules', status='listed', rules=self.rules)
            else:
                payload = dict(source='xiaomi_cloud', devices=[], count=0)
        return httpx.Response(200, json=payload, headers={
            'X-Mykaki-Instance': self.next_id if self.wrong else instance})

    def pair(self):
        result = links.configure(self.root, self.url, self.token)
        self.assertEqual(result, dict(ok=True,mode='server'))
        return links.load(self.root)

    def test_direct_by_default(self):
        self.assertIsNone(links.load(self.root))
        self.assertEqual(links.configure(self.root,'','')['mode'],'native_only')
        self.assertFalse(self.path.exists())
        self.assertFalse(self.requests)

    def test_addresses(self):
        for url, endpoint in (
            ('https://first.invalid','https://first.invalid/mykaki/v1'),
            ('https://first.invalid/','https://first.invalid/mykaki/v1'),
            ('https://first.invalid:9912/api/v2/mcp/','https://first.invalid:9912/api/v2/mykaki/v1'),
            ('http://localhost:9000/mcp','http://localhost:9000/mykaki/v1'),
            ('http://127.0.0.1','http://127.0.0.1/mykaki/v1'),
            ('http://[::1]:8000/mcp','http://[::1]:8000/mykaki/v1')):
            self.assertEqual(links._endpoint(url),endpoint)
        for url in ('','http://remote.invalid','localhost','file:///tmp/data','https://',
                    'http://localhost.invalid','http://127.1','http://[::2]','https://x:0',
                    'https://x:65536','https://x:abc','https://x#','https://x?a',
                    'https://x//mcp','https://x/%2f/mcp','https://x/./mcp','https://x/../mcp',
                    'https://x/api','https://x/mcp//','https://x/mcp\n','https://x\\@abcd',
                    'https://user:pass@remote.invalid','https://[::1]x','https://x../mcp'):
            with self.subTest(url=url), self.assertRaises(links.LinkError):
                links.configure(self.root,url,self.token)
        for key in ('', 'x'*42, self.token + 'x', ' '*43, self.token+'\n'):
            with self.assertRaises(links.LinkError):
                links.configure(self.root,self.url,key)
        self.assertFalse(self.requests)
        self.assertFalse(self.path.exists())

    def test_binding_request_and_permissions(self):
        server = self.pair()
        self.assertEqual(self.path.stat().st_mode & 0o777,0o600)
        self.assertNotIn(self.token,repr(server))
        first, = self.requests
        self.assertNotIn('X-Mykaki-Instance',first.headers)
        self.assertEqual(str(first.url),'https://first.invalid/home/mykaki/v1')
        self.assertEqual(json.loads(first.content),dict(name='handshake',args={}))
        self.assertTrue(server.request('handshake',{})['ready'])
        for name, args in [('mijia_devices',{}),('mijia_state',dict(query='空调')),
                           ('mijia_automation',dict(op='device_preview',query='样机',value=False)),
                           ('mijia_automation',dict(op='create',mode='auto'))]:
            result = server.request(name,args)
            self.assertIn('source',result)
            req = self.requests[-1]
            self.assertEqual(json.loads(req.content),dict(name=name,args=args))
            self.assertNotIn(self.token,req.content.decode())
            self.assertNotIn(self.token,str(req.url))
            self.assertEqual(req.headers['X-Mykaki-Instance'],self.host_id)

    def test_incomplete_handshake_preserves_old_file(self):
        self.pair()
        before = self.path.read_bytes()
        for k,v in [('ok',1),('protocol','wrong'),('scheduler',False),('native_first',False),
                    ('ready',False),('instance',''),('instance','x'*32)]:
            self.handshake = {k:v}
            with self.assertRaises(links.LinkError) as exc:
                links.configure(self.root,'https://second.invalid',self.token)
            self.assertNotIn(self.token,str(exc.exception))
            self.assertEqual(before,self.path.read_bytes())

    def test_bad_file_does_not_become_direct(self):
        self.pair()
        self.path.chmod(0o644)
        with self.assertRaises(links.LinkError):
            links.load(self.root)
        self.path.chmod(0o600)
        for text in ['{}','[]','\0','x'*4200]:
            self.path.write_text(text)
            with self.assertRaises(links.LinkError):
                links.load(self.root)
        self.path.unlink()
        self.path.symlink_to(self.root/'missing')
        with self.assertRaises(links.LinkError):
            links.load(self.root)

    def test_forbid_arbitrary_operations(self):
        server = self.pair()
        for name, args in [('mijia_light',{}),('handshake',{'secret':self.token}),
                           ('mijia_devices',{'url':'https://test.invalid'}),
                           ('mijia_state',{}),('mijia_automation',dict(op='delete')),
                           ('mijia_automation',dict(op='preview',value=float('nan'))),
                           ('mijia_automation',dict(op='create',name='A'*8192))]:
            self.assertEqual(server.request(name,args)['status'],'invalid')
        self.assertEqual(len(self.requests),1)

    def test_network_failures_and_ambiguous_writes_never_retry(self):
        link = self.pair()
        headers = {'X-Mykaki-Instance':self.host_id,'Content-Type':'application/json'}
        for bad in [
            httpx.Response(302,headers={'location':'https://elsewhere.invalid'}),
            httpx.Response(401,json={'error':self.token}),
            httpx.Response(200,headers=headers,content=b'{}'+b' ' * 262144),
            httpx.Response(200,headers=headers,content=b'not JSON'),
            httpx.Response(200,headers=headers,json=[1]),
            httpx.Response(200,json=dict(ok=True,source='mykaki_rules')),
            httpx.Response(200,headers=headers,json=dict(ok=True,source='xiaomi_cloud')),
            httpx.Response(200,headers=headers,json=dict(source='mykaki_rules',error=self.token)),
            None,
        ]:
            self.reply = bad
            self.offline = bad is None
            count = len(self.requests)
            result = link.request('mijia_automation',{'op':'create'})
            self.assertEqual(len(self.requests),count + 1)
            self.assertEqual(result['status'],'unknown')
            self.assertNotIn(self.token,str(result))
        self.offline = False
        self.wrong = True
        self.assertEqual(link.request('mijia_devices',{})['status'],'unknown')

    def test_check_before_switch_or_unpair(self):
        old = self.pair()
        for route, state in [('local','active'),('local','waiting'),('local','blocked'),
                             ('native','pending'),('local','pending'),('unexpected','active')]:
            self.rules = [dict(route=route,state=state)]
            with self.assertRaises(links.LinkError):
                links.configure(self.root,'https://second.invalid',self.token)
            with self.assertRaises(links.LinkError):
                links.configure(self.root,'','',force=True)
            self.assertEqual(old,links.load(self.root))
        self.rules = [dict(route='native',state='active'),dict(route='local',state='paused')]
        links.configure(self.root,'https://second.invalid',self.token)
        self.assertEqual(links.load(self.root).instance,self.next_id)
        before = len(self.requests)
        self.assertEqual(old.request('mijia_devices',{})['status'],'unknown')
        self.assertEqual(len(self.requests),before)
        links.configure(self.root,'','')
        self.assertIsNone(links.load(self.root))

    def test_explicit_offline_detach_and_inflight_lock(self):
        self.pair()
        with links._lock(self.root,False), self.assertRaises(links.LinkError):
            links.configure(self.root,'','')
        self.offline = True
        with self.assertRaises(links.LinkError):
            links.configure(self.root,'','')
        with self.assertRaises(links.LinkError):
            links.configure(self.root,'https://second.invalid',self.token,force=True)
        self.assertTrue(self.path.exists())
        links.configure(self.root,'','',force=True)
        self.assertIsNone(links.load(self.root))

    def test_stale_direct_process_and_pending_local_write(self):
        with links.direct(self.root), self.assertRaises(links.LinkError):
            self.pair()
        dbfile = self.root/'automation.sqlite3'
        with closing(sqlite3.connect(dbfile,isolation_level=None)) as db:
            dbfile.chmod(0o600)
            db.execute('CREATE TABLE rules (route TEXT, state TEXT)')
            db.execute("INSERT INTO rules VALUES ('native','pending')")
            before = dbfile.read_bytes()
            with self.assertRaises(links.LinkError):
                self.pair()
            self.assertFalse(self.requests)
            self.assertEqual(before,dbfile.read_bytes())
            db.execute("UPDATE rules SET state='paused'")
        self.pair()
        with self.assertRaises(links.LinkError), links.direct(self.root):
            self.fail('stale direct worker remained active')

    def test_host_initialization_and_desktop_selection_are_mutually_exclusive(self):
        with links.direct(self.root), self.assertRaises(links.LinkError), links.provisioning(self.root):
            self.fail('became host during a direct request')
        with links.provisioning(self.root):
            with self.assertRaises(links.LinkError):
                self.pair()
            (self.root/'host-instance').touch()
        with self.assertRaises(links.LinkError):
            self.pair()
        with self.assertRaises(links.LinkError), links.direct(self.root):
            self.fail('stale direct worker remained active')
        self.assertFalse(self.requests)

    def test_real_asgi_handler_with_fake_device_backend(self):
        from optional_host import Service
        calls = []
        def dispatch(name, args):
            calls.append((name,args))
            return dict(ok=True,status='preview',source='mykaki_rules',rule={'route':'native'})

        app = Service(self.host_id,self.token.encode(),dispatch,lambda:0)
        app.healthy = lambda: True

        async def in_memory(req):
            async def receive():
                return dict(type='http.request',body=req.content)
            events = []
            async def send(event):
                events.append(event)
            await app(dict(type='http',path=req.url.path,method=req.method,
                           headers=req.headers.raw,query_string=req.url.query),receive,send)
            start,body = events
            return httpx.Response(start['status'],headers=start['headers'],content=body['body'])

        with patch.object(self,'serve',side_effect=lambda req: asyncio.run(in_memory(req))):
            self.url = 'https://first.invalid/mcp'
            link = self.pair()
            params = dict(op='preview',query='灯',mode='auto',name='定时照明',action='on',at='20:00')
            result = link.request('mijia_automation',params)
            self.assertEqual(result['rule']['route'],'native')
            app.instance = self.next_id
            self.assertEqual(link.request('mijia_automation',params)['status'],'unknown')
            self.assertEqual(calls,[('mijia_automation',params)])
