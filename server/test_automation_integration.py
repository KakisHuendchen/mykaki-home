"""No account data or live sockets. Use the very same tool-to-worker payload."""
import asyncio
import io
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

import automation_runtime as runtime
import automation_tools as tools
import worker
from test_automation_engine import MON, timer


class Server:
    def __init__(self):
        self.tools = {}
    def tool(self, annotations):
        def add(f):
            self.tools[f.__name__] = (f, annotations)
            return f
        return add


class Tests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.mcp = Server()
        self.allowed = False
        tools.attach_automations(self.mcp, lambda: self.allowed)
        self.dir = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict('os.environ', MI_HOME_CONFIG_DIR=str(self.dir)))
        self.enterContext(patch.object(runtime, 'STORE', self.dir/'a.sqlite3'))
        self.enterContext(patch.object(runtime, 'PROFILE', self.dir/'no-login'))
        self.mock = self.enterContext(patch.object(runtime.devices,'resolve',return_value=timer()))

    def bridge(self, op, args):
        data = json.dumps({'name':'mijia_automation','args':dict(args,op=op)}).encode()+b'\n'
        return worker.run([],io.BytesIO(data))[1]

    def func(self, name):
        return self.mcp.tools['mijia_automation'+name][0]

    async def test_denied_and_annotations(self):
        self.assertEqual(len(self.mcp.tools),13)
        for name,args in (('automation_audit',()),('home_overview',()), ('home_memory',()), ('automation_diagnose',('34fe5612',)),
                          ('home_memory_update',('save','cold_below','卧室',True))):
            func, hints = self.mcp.tools['mijia_'+name]
            self.assertEqual(hints['readOnlyHint'], name!='home_memory_update')
            with self.assertRaises(PermissionError):
                await func(*args)
        for name in ('capabilities','property_read','control_preview','control'):
            func,hint = self.mcp.tools['mijia_'+name]
            self.assertEqual(hint['readOnlyHint'],name!='control')
            with self.assertRaises(PermissionError):
                await func(*(['device'] if name=='capabilities' else ['device','p.2.4']))
        for suffix, args in [('s',()),('_create',('X','Y','on','0'*32)),('_preview',('X','Y','on')),('_manage',('pause','12345678'))]:
            hints=self.mcp.tools['mijia_automation'+suffix][1]
            self.assertEqual(hints['readOnlyHint'],suffix in ('s','_preview'))
            with self.assertRaises(PermissionError):
                await self.func(suffix)(*args)

    async def test_device_dispatch_preserves_types_and_does_not_send_defaults(self):
        self.allowed=True
        with patch.object(tools,'exchange',self.bridge), patch('device_ops.run',return_value={'ok':True}) as run:
            for value in (False, 0, 24.5, '制热'):
                result = await self.mcp.tools['mijia_control_preview'][0]('空调','p.2.4',value)
                self.assertTrue(result['ok'])
                run.assert_called_with('preview',dict(query='空调',room='',home='',operation='p.2.4',value=value))
                self.assertIs(type(run.call_args.args[1]['value']),type(value))
            await self.mcp.tools['mijia_control'][0]('风扇','a.2.1',inputs=[])
            run.assert_called_with('execute',dict(query='风扇',room='',home='',operation='a.2.1',inputs=[]))

    async def test_automation_transport_defaults_to_native_and_keeps_conditions(self):
        self.allowed = True
        common = dict(name='起床开帘', query='窗帘', action='property',
                      operation='curtain.motor-control', value=1)
        defaults = dict(at='', home='', room='', sensor='', sensor_room='', property='',
                        operator='eq', threshold=1.0, start='', end='', mode='native_only')
        motion = dict(sensor='书桌人体传感器', sensor_room='卧室', property='event.motion')
        dark = dict(sensor='光照计', property='illumination', operator='lt', threshold=15.5)
        cases = [
            dict(at='08:30'),
            dict(at='08:30', once_date='2030-01-02'),
            dict(**motion, once_date='2030-01-02', start='08:00', end='14:00'),
            dict(conditions=[motion, dark], logic='all', once_date='2030-01-02',
                 start='23:30', end='02:00'),
            dict(conditions=[motion, dark], logic='any', weekdays=[1, 4]),
            dict(conditions=[motion, dark], logic='all', presence='movement',
                 actions=[dict(query='台灯', action='on')]),
            # Preserve invalid empty input so the worker can reject it, never
            # silently downgrade a requested compound rule to a simple rule.
            dict(conditions=[], logic='all', once_date=''),
        ]
        with patch.object(tools, 'exchange', self.bridge), \
             patch.object(runtime, 'handle', return_value=(0, {'ok': True})) as handle:
            for op in ('preview', 'create'):
                for fields in cases:
                    with self.subTest(op=op, fields=fields):
                        handle.reset_mock()
                        if op == 'create':
                            fields = dict(fields, preview_id='0'*32)
                        reply = await self.func('_' + op)(**common, **fields)
                        self.assertTrue(reply['ok'])
                        handle.assert_called_once_with(dict(defaults, op=op, **common) | fields)

    async def test_no_grant(self):
        self.allowed=True
        with patch.object(tools,'exchange',self.bridge):
            self.assertEqual((await self.func('s')())['login'],'unavailable')
            reply=await self.func('_create')('晨灯','台灯','on',preview_id='0'*32,at='08:00')
            self.assertFalse(reply['ok'])
            self.assertFalse((await self.func('s')())['rules'])
            self.assertEqual(self.mock.call_args.args[0]['query'],'台灯')
            self.assertNotIn('PRIVATE',str(reply))

    async def test_path_and_only_one_executor(self):
        self.allowed=True
        with patch.object(tools,'exchange',self.bridge), patch.object(runtime.Backend,'probe',return_value={'status':'ready'}) as probe, \
             patch.object(runtime.Backend,'create',return_value={'status':'found','native_id':'private-cloud-id','enabled':False}) as create, \
             patch.object(runtime.Backend,'switch',return_value={'status':'found','native_id':'private-cloud-id','enabled':True}):
            params=dict(name='晨灯',query='台灯',action='on',at='08:00')
            preview = await self.func('_preview')(**params)
            self.assertTrue(preview['ok'])
            create.assert_not_called()
            out=await self.func('_create')(**params, preview_id=preview['preview_id'])
            self.assertEqual(out['rule']['route'],'native')
            self.assertEqual(out['rule']['state'],'active')
            self.assertNotIn('private-cloud-id',str(out))
            self.assertNotIn('PRIVATE',str(out))
            probe.return_value = {'status':'found','native_id':'private-cloud-id','enabled':True}
            second=await self.func('_preview')(**params)
            self.assertEqual(second['status'],'duplicate')
            self.assertTrue(second['ok'])
            self.assertEqual(probe.call_args.args[1:], (out['rule']['rid'], 'private-cloud-id'))
            create.assert_called_once()

    async def test_reconcile_rejected_create_before_reusing_name(self):
        self.allowed = True
        self.enterContext(patch.object(tools, 'exchange', self.bridge))
        probe = self.enterContext(patch.object(runtime.Backend, 'probe', return_value={'status': 'ready'}))
        create = self.enterContext(patch.object(runtime.Backend, 'create', return_value={'status': 'unknown'}))
        switch = self.enterContext(patch.object(runtime.Backend, 'switch'))
        fire = self.enterContext(patch.object(runtime.Backend, 'fire'))
        rule = timer()
        params = dict(name=rule['name'], query=rule['target']['name'], action=rule['action'], at=rule['at'])
        token = (await self.func('_preview')(**params))['preview_id']
        first = await self.func('_create')(**params, preview_id=token)
        self.assertEqual(first['status'], 'pending')
        rid = first['rule']['rid']
        hour, minute = map(int, rule['at'].split(':'))
        target = rule['target']
        payload = dict(did=target['did'],model=target['model'],command='set_properties',
                       value=[dict(did=target['did'],siid=target['siid'],piid=target['piid'],value=True)])
        after = dict(scene_id='0', name=f"[Risi-{rid}] {rule['name']}", enable=False,
                     scene_action={'actions': [{'payload_json': payload}]},
                     scene_trigger={'triggers': [{'src': 'timer', 'value_json': f'0 {minute} {hour} * * * *'}]})
        receipt = dict(operation='scene.create', status='failed', after=after,
                       error={'code': 'API', 'details': {'serverCode': -401300002}})
        folder = runtime.PROFILE / 'receipts'
        runtime.PROFILE.mkdir(mode=0o700)
        folder.mkdir(mode=0o700)
        path = folder / '1798444800000-abcdef01.json'
        path.touch(mode=0o600)

        async def still_pending():
            reply = await self.func('_manage')('check', rid)
            self.assertEqual(reply['status'], 'pending')
            self.assertEqual(reply['rule']['state'], 'pending')

        other = f'{int(rid, 16) ^ 1:08x}'
        path.write_text(json.dumps(dict(receipt, after=dict(after, name=after['name'].replace(rid, other)))))
        await still_pending()
        path.write_text(json.dumps(dict(receipt, error={'code': 'UNKNOWN'})))
        await still_pending()
        payload['value'][0]['value'] = False
        path.write_text(json.dumps(receipt))
        await still_pending()
        payload['value'][0]['value'] = True
        path.write_text(json.dumps(receipt))
        probe.return_value = {'status': 'unknown'}
        await still_pending()
        probe.return_value = {'status': 'ready'}
        duplicate = folder / '1798444800001-abcdef02.json'
        duplicate.touch(mode=0o600)
        duplicate.write_text(json.dumps(receipt))
        await still_pending()
        self.assertFalse((await self.func('_preview')(**params))['ok'])
        create.assert_called_once()
        duplicate.rename(self.dir / duplicate.name)

        reply = await self.func('_manage')('check', rid)
        self.assertEqual(reply['status'], 'rejected')
        self.assertEqual(reply['rule']['state'], 'rejected')
        self.assertNotIn('PRIVATE', str(reply))
        self.assertEqual(runtime.Engine(runtime.STORE, runtime.Backend()).tick(MON)['fired'], 0)
        create.assert_called_once()
        create.return_value = {'status': 'found', 'native_id': '1234', 'enabled': False}
        switch.return_value = {'status': 'found', 'native_id': '1234', 'enabled': True}
        token = (await self.func('_preview')(**params))['preview_id']
        second = await self.func('_create')(**params, preview_id=token)
        self.assertEqual(second['rule']['state'], 'active')
        self.assertEqual(second['rule']['route'], 'native')
        self.assertNotEqual(second['rule']['rid'], rid)
        self.assertEqual(create.call_count, 2)
        switch.assert_called_once_with(dict(rule, mode='native_only'), second['rule']['rid'], '1234', True)
        fire.assert_not_called()

    async def test_mcp_native_disabled_round_trip(self):
        self.allowed=True
        with patch.object(tools,'exchange',self.bridge), patch.object(runtime.Backend,'probe',return_value={'status':'ready'}), \
             patch.object(runtime.Backend,'create',return_value={'status':'found','native_id':'private-cloud-id','enabled':False}) as create, \
             patch.object(runtime.Backend,'switch') as switch:
            args=dict(name='晨灯',query='台灯',action='on',at='08:00',mode='native_disabled')
            preview = await self.func('_preview')(**args)
            self.assertEqual(preview['rule']['mode'],'native_disabled')
            reply = await self.func('_create')(**args, preview_id=preview['preview_id'])
            self.assertEqual(reply['rule']['state'],'paused')
            self.assertEqual(create.call_args.args[0]['mode'],'native_disabled')
            switch.assert_not_called()

    async def test_delete_round_trip_only_by_managed_short_code(self):
        self.allowed = True
        self.enterContext(patch.object(tools, 'exchange', self.bridge))
        bound = dict(status='found', native_id='private-cloud-id', enabled=False)
        probe = self.enterContext(patch.object(runtime.Backend, 'probe', return_value={'status':'ready'}))
        self.enterContext(patch.object(runtime.Backend, 'create', return_value=bound))
        delete = self.enterContext(patch.object(runtime.Backend, 'delete', return_value={'status':'deleted'}))
        args = dict(name='晨灯',query='台灯',action='on',at='08:00',mode='native_disabled')
        preview = await self.func('_preview')(**args)
        draft = await self.func('_create')(**args, preview_id=preview['preview_id'])
        rid = draft['rule']['rid']
        probe.return_value = bound
        removed = await self.func('_manage')('delete', rid)
        self.assertEqual(removed['status'], 'deleted')
        self.assertNotIn('private-cloud-id', str(removed))
        self.assertEqual((await self.func('_manage')('delete', rid))['status'], 'not_found')
        delete.assert_called_once_with(dict(timer(), mode='native_disabled'), rid, 'private-cloud-id')

    def test_pinned_client_refusal_never_creates_a_polling_job(self):
        # Real client serializer and durable receipt, entirely fake transport.
        src = runtime.ROOT
        vendor = src / 'mijia-cloud'
        if not vendor.is_dir():
            from automation_deploy import VENDOR, vendor as verify
            if not VENDOR.is_dir():
                self.skipTest('pinned client absent')
            verify()
            vendor = VENDOR
        self.enterContext(patch.object(runtime, 'NODE', shutil.which('node')))
        self.enterContext(patch.object(runtime, 'ROOT', self.dir))
        runtime.PROFILE.mkdir(mode=0o700)
        (runtime.PROFILE/'auth.json').touch(mode=0o600)
        js = """
import {Client} from 'VENDOR/scripts/client.mjs';
import {Cloud, MijiaError} from 'VENDOR/scripts/cloud.mjs';
import {handle} from 'SOURCE/native_mijia.mjs';
import {bindScenes} from 'SOURCE/automation_catalog.mjs';
import {readFileSync} from 'node:fs';
const job=JSON.parse(readFileSync(0,'utf8')), r=job.rule, lamp=r.target;
globalThis.fetch=async()=>{throw Error('No network');};
const client=new Client({
  dir:process.env.MIJIA_DATA_DIR,receipt: Cloud.prototype.receipt,
  async request(path, body, options) {
    if(path.endsWith('/GetSceneList')) return {scene_info_list:[]};
    if(path.endsWith('/GetSimpleSceneList')) return {manual_scene_info_list:[],auto_scene_info_list:[]};
    if (path.endsWith('/Edit') && options?.write && body.enable===false && body.scene_id===undefined)
      throw new MijiaError('API','denied',{serverCode:-401300002});
    throw Error('Unexpected API');
  }
});
bindScenes(client);
client.homes=async()=>[{id:1,uid:2,name:r.home}];
client.devices=async()=>[{...lamp,home_id:'1',spec_type:'urn:miot-spec-v2:device:light:x'}];
client.spec=async()=>({services:[{iid:2,type:'urn:miot-spec-v2:service:light:x',properties:[
 {iid:1,type:'urn:miot-spec-v2:property:on:x',access:['read','write'],format:'bool'}]}]});
client.automationOptions=async()=>({model:lamp.model,actions:[{name:'关灯',type:0,protocol_type:2,
 sa_id:10540,payload:{command:'set_properties',value:[{siid:2,piid:1,value:false}]}}]});
client.validateValue=()=>{};
console.log(JSON.stringify(await handle(job,client)));
"""
        (self.dir/'native_mijia.mjs').write_text(js.replace('VENDOR',vendor.as_uri()).replace('SOURCE',src.as_uri()))
        rule = timer(name='挂灯测试',action='off',at='16:20',weekdays=list(range(7)))
        rule['target'] = dict(rule['target'],model='yeelink.light.lamp15')
        self.mock.return_value = rule
        fire = self.enterContext(patch.object(runtime.Backend,'fire',return_value=True))
        token = self.bridge('preview',{})['preview_id']
        out = self.bridge('create',dict(preview_id=token))
        self.assertFalse(out['ok'])
        self.assertEqual(out['status'],'rejected')
        self.assertEqual(out['rule']['route'],'native')
        self.assertEqual(out['rule']['state'],'rejected')
        self.assertIn('-401300002',out['note'])
        self.assertEqual(len(list((runtime.PROFILE/'receipts').glob('*.json'))),1)
        fire.assert_not_called()

    async def test_role_separation(self):
        self.assertFalse(self.bridge('delete',{})['ok'])
        for op in ('check','pause','resume','delete'):
            self.assertFalse(self.bridge(op,{'rid':'12345678','enabled':True})['ok'])
        with patch.object(tools.socket,'socket',side_effect=OSError):
            self.assertEqual(tools.exchange('create',{})['status'],'unknown')
        with patch.object(runtime.subprocess,'run') as call:
            (self.dir/'no-login').mkdir()
            (self.dir/'no-login'/'auth.json').touch()
            call.return_value=Mock(returncode=0, stdout=b'{"status":"unknown","raw":"PRIVATE"}')
            self.assertEqual(runtime.Backend().native('status'),{'status':'unknown'})
