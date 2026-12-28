"""Offline single-login checks using an isolated worker and a synthetic cloud."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from mi_home_cli.core.spec import DeviceSpec
from mi_home_cli.errors import CloudError
import automation_runtime as rt
import portable_mcp as portable
import session_bridge as bridge


class SessionBridge(unittest.TestCase):
    def setUp(self):
        self.data = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.alias_root = self.data/'mi-home-cli'
        self.alias_root.mkdir(mode=0o700)
        self.enterContext(patch.dict(os.environ, MI_PROFILE='default',
            MI_HOME_CONFIG_DIR=str(self.alias_root), MIJIA_AUTH_FILE='PRIVATE-parent'))
        self.enterContext(patch.multiple(rt, NODE='mock-node', DATA=self.data,
            PROFILE=self.data/'mijia-cloud', STORE=self.data/'rules.sqlite3'))
        home = rt.devices.home
        self.enterContext(patch.multiple(home, Session=home.Session, CloudApi=home.CloudApi))
        bridge.enable(rt)
        self.device = dict(did='PRIVATE-device', name='客厅空调', model='example.airc.test1',
            urn='urn:miot-spec-v2:device:air-conditioner:1', online=True, home_id='PRIVATE-house',
            home_name='示例', room_id='room', room_name='客厅')
        spec = DeviceSpec(self.device['urn'], {'services': [
            {'iid':2,'type':'urn:miot-spec-v2:service:air-conditioner:1',
             'properties':[{'iid':4,'type':'urn:miot-spec-v2:property:target-temperature:1',
             'access':['read','write'],'format':'float','unit':'celsius','value-range':[16,31,0.5]}],
             'actions':[{'iid':1,'type':'urn:miot-spec-v2:action:temperature-up:1','in':[]},
                        {'iid':2,'type':'urn:miot-spec-v2:action:factory-reset:1','in':[]}]}]}, {})
        store = self.enterContext(patch.object(home, 'SpecStore')).return_value.__enter__.return_value
        store.get.return_value = spec
        self.enterContext(patch('time.sleep'))
        self.proc = self.enterContext(patch.object(bridge.subprocess,'run',side_effect=self.reply))
        self.value = 24
        self.calls = []

    def reply(self, argv, **kwargs):
        self.assertEqual(argv, ['mock-node',str(rt.ROOT/'session_bridge.mjs')])
        self.assertEqual(kwargs['env']['MIJIA_DATA_DIR'], str(rt.PROFILE))
        self.assertNotIn('PRIVATE-parent',str(kwargs))
        job = json.loads(kwargs['input'])
        op = job['op']
        self.calls.append(op)
        base = dict(did=self.device['did'],siid=2,code=0)
        if op == 'inventory':
            result = [self.device]
        else:
            self.assertEqual(job['device'],self.device)
            if op == 'action':
                self.assertEqual(job['name'],'air-conditioner.temperature-up')
                result = dict(base,aiid=1)
            else:
                if op == 'write':
                    self.assertEqual(job['name'],'air-conditioner.target-temperature')
                    self.value = job['value']
                result = [dict(base,piid=4,value=self.value)]
        return subprocess.CompletedProcess(argv,0,json.dumps(dict(ok=True,result=result)).encode())

    def test_inventory_state_and_controls_share_one_login(self):
        query = dict(query=self.device['name'])
        inventory = portable.dispatch('mijia_devices',{})
        self.assertEqual(inventory['devices'][0]['name'],query['query'])
        self.assertNotIn('PRIVATE',str(inventory))
        self.assertEqual(portable.dispatch('mijia_state',query)['values'][0]['value'],24)
        args = dict(query,operation='p.2.4',expected_value=24,value=23.5)
        preview = portable.dispatch('mijia_automation',dict(args,op='device_preview'))
        self.assertEqual(preview['status'],'preview')
        self.assertNotIn('write',self.calls)
        result = portable.dispatch('mijia_automation',dict(args,op='device_execute'))
        self.assertTrue(result['verified'])
        self.assertEqual(self.value,23.5)
        self.assertNotIn('PRIVATE',str(result))
        conflict = portable.dispatch('mijia_automation',dict(args,op='device_execute'))
        self.assertEqual(conflict['status'],'conflict')
        self.assertEqual(self.calls.count('write'),1)
        self.assertFalse((self.alias_root/'profiles'/'default'/'auth.json').exists())

    def test_only_validated_actions_reach_the_private_transport(self):
        args = dict(query=self.device['name'],op='device_execute',inputs=[])
        denied = portable.dispatch('mijia_automation',dict(args,operation='a.2.2'))
        self.assertFalse(denied['ok'])
        self.assertNotIn('action',self.calls)
        accepted = portable.dispatch('mijia_automation',dict(args,operation='a.2.1'))
        self.assertEqual(accepted['status'],'accepted')
        self.assertFalse(accepted['verified'])
        self.assertEqual(self.calls.count('action'),1)

    def test_native_rule_binding_uses_scene_inventory(self):
        with patch.object(rt.Backend, 'probe',return_value={'status':'ready'}) as probe:
            result = portable.dispatch('mijia_automation',dict(op='preview',mode='native_only',
                name='清晨温度',query=self.device['name'],at='08:00',action='property',
                operation='air-conditioner.target-temperature',value=22))
        self.assertEqual(result['rule']['route'],'native')
        self.assertEqual(probe.call_args.args[0]['target']['did'],self.device['did'])
        self.assertNotIn('PRIVATE',str(result))
        self.assertEqual(self.calls,['inventory'])

    def test_auth_failure_is_sanitized(self):
        self.proc.side_effect = None
        self.proc.return_value = subprocess.CompletedProcess([],0,b'{"error":"auth","hint":"PRIVATE"}')
        result = portable.dispatch('mijia_devices',{})
        self.assertEqual(result['reason'],'auth')
        self.assertNotIn('PRIVATE',str(result))

    def test_unknown_or_ambiguous_devices_fail_closed(self):
        with bridge.Session(rt,None,timeout=7) as s:
            with self.assertRaises(CloudError):
                s.set_props([dict(did='unseen',siid=2,piid=4,value=23)])
            self.assertFalse(self.calls)
            with patch.object(s,'_request',return_value=[self.device,self.device]):
                with self.assertRaises(CloudError):
                    s.fetch_all()
