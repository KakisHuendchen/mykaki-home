"""Regression suite across MCP -> worker -> resolver -> fake native backend."""
import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch, Mock

import automation_runtime as rt
import household
import portable_mcp
import server_link
from test_automation_engine import timer, sensor, found
from test_automation_integration import Server
from automation_runtime import Backend as RealBackend


class Protocol(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, MI_HOME_CONFIG_DIR=str(self.root)))
        self.enterContext(patch.multiple(rt, DATA=self.root, STORE=self.root/'test.db',
                                        PROFILE=self.root/'no-real-account'))
        self.resolve = self.enterContext(patch.object(rt.devices,'resolve',return_value=timer()))
        self.backend = Mock()
        self.backend.probe.return_value = dict(status='ready')
        self.backend.create.return_value = found(False)
        self.backend.switch.return_value = found(True)
        self.enterContext(patch.object(rt,'Backend',return_value=self.backend))
        self.server = Server()
        portable_mcp.register(self.server)
        self.args = dict(name='晨灯',query='主灯',action='on',at='08:00',mode='native_disabled')
        self.device = SimpleNamespace(did='PRIVATE-lamp', home_id='11', home_name='样例', name='主灯',
            room_id='9', room_name='书房', model='test.light', online=True, urn='urn:miot-spec-v2:device:light:1')
        self.inventory = self.enterContext(patch.object(household, 'inventory', return_value=('123',[self.device])))

    def ask(self, tool, **args):
        func = self.server.tools['mijia_'+tool][0]
        return asyncio.run(func(**args))

    def preview(self, **args):
        return self.ask('automation_preview', **(self.args | args))

    def create(self, token=None, **args):
        return self.ask('automation_create', **(self.args | args), preview_id=token)

    def test_no_enable_if_disabled_flag_dropped_or_token_missing(self):
        token = self.preview()['preview_id']
        self.assertEqual(self.create()['status'], 'preview_required')
        self.assertEqual(self.create(token, mode='native_only')['status'], 'preview_required')
        self.backend.create.assert_not_called()
        self.assertEqual(self.create(token)['rule']['state'],'paused')
        self.assertEqual(self.create(token)['status'],'preview_required')
        self.backend.create.assert_called_once()
        self.backend.switch.assert_not_called()

    def test_corresponding_binding_only_and_expiry(self):
        with patch('plan_guard.time.time',return_value=20000):
            token = self.preview()['preview_id']
            for rule in (timer(target=dict(timer()['target'],did='changed')),timer(at='07:00'),
                         timer(action='off'),sensor(),timer(weekdays=[1])):
                self.resolve.return_value = rule
                self.assertEqual(self.create(token)['status'],'preview_required')
        self.resolve.return_value = timer()
        with patch('plan_guard.time.time',return_value=20600):
            self.assertEqual(self.create(token)['status'],'preview_required')
        self.backend.create.assert_not_called()

    def test_guarded_action_and_order_cannot_be_silently_removed(self):
        rule = sensor(native_extra=dict(conditions=[dict(sensor=dict(did='S',name='人体',room='书房',
            property='event.motion'),operator='eq',threshold=1)],logic='all',
            actions=[dict(target=dict(timer()['target'],did='L2'),action='on',value=0)]))
        self.resolve.return_value = rule
        self.assertEqual(self.preview()['status'],'invalid')
        token = self.preview(presence='movement')['preview_id']
        for drop in ('conditions','actions'):
            self.resolve.return_value = dict(rule,native_extra={**rule['native_extra'],drop:[]})
            self.assertEqual(self.create(token,presence='movement')['status'],'preview_required')
        self.backend.create.assert_not_called()

    def test_no_server_on_required_intent_or_manual_override(self):
        for requirement in ('either_order','respect_manual_off'):
            preview = self.preview(**{requirement:True})
            self.assertEqual(preview['status'],'unsupported')
            self.assertIn('手动' if requirement=='respect_manual_off' else '先后顺序',preview['note'])
            self.assertFalse(self.create(**{requirement:True})['ok'])
        self.backend.create.assert_not_called()
        self.backend.fire.assert_not_called()

    def test_recheck_conflict_after_preview(self):
        token = self.preview()['preview_id']
        self.backend.probe.return_value = dict(status='conflict',conflict_reason='opposite')
        out = self.create(token)
        self.assertEqual(out['conflict_level'],'block')
        self.backend.create.assert_not_called()

    def test_timeout_is_not_replayed(self):
        token = self.preview()['preview_id']
        self.backend.create.side_effect = TimeoutError
        self.assertEqual(self.create(token)['status'],'pending')
        self.assertEqual(self.create(token)['status'],'preview_required')
        self.assertEqual(self.preview()['status'],'pending')
        self.backend.create.assert_called_once()
        self.backend.fire.assert_not_called()

    def test_household_round_trip_does_not_access_activity(self):
        other = SimpleNamespace(**(vars(self.device) | dict(room_id='10', name='人体', did='PRIVATE-2')))
        self.inventory.return_value = ('123',[self.device, other])
        result = self.ask('home_overview')
        self.assertTrue(result['rooms']['书房']['ambiguous_room'])
        self.assertNotIn('PRIVATE',str(result))
        self.backend.native.assert_not_called()
        self.assertNotIn('automations',result)
        opts = dict(operation='save', room='书房', kind='cold_below',value=18,confirmed=True)
        self.assertFalse(self.ask('home_memory_update',**opts)['ok'])
        self.inventory.return_value = ('123',[self.device])
        self.assertFalse(self.ask('home_memory_update',**dict(opts,confirmed=False))['ok'])
        self.assertTrue(self.ask('home_memory_update',**opts)['ok'])
        self.assertEqual(self.ask('home_memory',room='书房')['items'][0]['value'],18)
        self.inventory.return_value = ('124',[self.device])
        self.assertEqual(self.ask('home_memory')['items'],[])
        self.inventory.return_value = ('123',[self.device])
        self.assertTrue(self.ask('home_memory_update',operation='delete',kind='cold_below',room='书房',confirmed=True)['ok'])
        self.assertEqual(self.ask('home_memory')['items'],[])
        self.backend.native.assert_not_called()
        self.backend.create.assert_not_called()

    def test_scope_and_managed_diagnosis(self):
        self.assertFalse(self.ask('automation_diagnose',rid='deadbeef')['ok'])
        self.backend.native.assert_not_called()
        self.resolve.return_value = timer(home='样例')
        rid = self.create(self.preview()['preview_id'])['rule']['rid']
        decision = self.ask('home_memory_update',operation='save',kind='cold_below',room='书房',value=18,confirmed=True)
        self.assertEqual(decision['review_candidates'],[rid])
        self.assertFalse(decision['rules_changed'])
        self.backend.native.return_value = dict(status='history',enabled=False,records=0,note='不足以确定')
        self.assertEqual(self.ask('automation_diagnose',rid=rid)['records'],0)
        self.assertEqual(self.backend.native.call_args.kwargs,dict(scope=dict(account_id='123',home_id='11')))
        self.device.did = 'another'
        self.assertFalse(self.ask('automation_diagnose',rid=rid)['ok'])
        self.backend.native.assert_called_once()
        self.backend.switch.assert_not_called()

    def test_short_code_and_route_restrictions(self):
        for op in ('pause','resume','check','delete','diagnose'):
            self.assertFalse(server_link._allowed('mijia_automation',dict(op=op)))
            self.assertFalse(server_link._allowed('mijia_automation',dict(op=op,rid='ab12cd34',extra=1)))
            self.assertTrue(server_link._allowed('mijia_automation',dict(op=op,rid='ab12cd34')))
        for op in ('overview','memory_list','memory_write'):
            self.assertTrue(server_link._allowed('mijia_automation',dict(op=op)))

    def test_runtime_query_modules_and_filter(self):
        rt.PROFILE.mkdir()
        (rt.PROFILE/'auth.json').touch()
        with patch('automation_runtime.subprocess.run') as proc:
            from automation_runtime import ROOT
            backend = RealBackend()
            proc.return_value = SimpleNamespace(returncode=0,stdout=b'{"status":"overview","total":3,"uid":"PRIVATE"}')
            result = backend.native('overview',dict(home='X'))
            self.assertEqual(result,dict(status='overview',total=3))
            self.assertEqual(set(json.loads(proc.call_args.kwargs['input'])),{'op','rule'})
            self.assertEqual(proc.call_args.args[0][1],str(ROOT/'scene_overview.mjs'))
            proc.return_value.stdout=b'{"status":"history","records":1,"did":"PRIVATE"}'
            scope = dict(home_id='4',account_id='1')
            result = backend.native('diagnose',{},'abc45678','234',scope=scope)
            self.assertEqual(result,dict(status='history',records=1))
            self.assertEqual(json.loads(proc.call_args.kwargs['input'])['scope'],scope)
            self.assertEqual(proc.call_args.args[0][1],str(ROOT/'scene_diagnosis.mjs'))

    def test_fastmcp_requires_exact_fields_and_preview_identifier(self):
        from fastmcp import Client, FastMCP
        async def verify():
            mcp = FastMCP('local-regression')
            portable_mcp.register(mcp)
            self.assertEqual(len(await portable_mcp.check_tools(mcp)),15)
            async with Client(mcp) as c:
                schema = {t.name:t.inputSchema for t in await c.list_tools()}
                self.assertIn('preview_id',schema['mijia_automation_create']['required'])
                self.assertFalse(schema['mijia_automation_preview']['additionalProperties'])
                for name, wrong in (('preview',dict(native_disabled=True)),('create',{}),
                                    ('preview',dict(operator='<'))):
                    result = await c.call_tool('mijia_automation_'+name,self.args | wrong,raise_on_error=False)
                    self.assertTrue(result.is_error)
                self.resolve.assert_not_called()
                preview = await c.call_tool('mijia_automation_preview',self.args)
                self.assertEqual(preview.data['rule']['mode'],'native_disabled')
                self.assertIn('未写入',preview.data['note'])
                result = await c.call_tool('mijia_automation_create',dict(self.args,preview_id=preview.data['preview_id']))
                self.assertEqual(result.data['rule']['state'],'paused')
                self.backend.switch.assert_not_called()
        asyncio.run(verify())

    def test_audit_requires_scoped_authorization_without_reading_store(self):
        result = portable_mcp.exchange('audit',dict(confirmed=True))
        self.assertFalse(result['ok'])
        self.inventory.assert_not_called()
        raw = dict(status='audit',usage='ok',total=1,enabled=1,note='本页可见',findings=[],
                   rules=[dict(name='晨灯',enabled=True,no=1,summary='开灯',flags=[],callers=[],records=2)])
        self.backend.native.return_value = raw
        self.assertTrue(portable_mcp.exchange('audit',dict(home='',scope='usage'))['ok'])
        self.backend.native.assert_called_once()
        self.assertEqual(self.backend.native.call_args.args[1]['scope'],'usage')
        self.assertFalse(rt.STORE.exists())
        self.backend.create.assert_not_called()
        self.assertEqual(household.checked_audit(raw,'usage'),raw)
        self.assertEqual(household.checked_audit(raw,'rules')['status'],'unknown')
        for change in (dict(history=[]),dict(total=2),dict(rules=[dict(raw['rules'][0],did='private')]),
                       dict(findings=[dict(severity='review',refs=[2],code='duplicate',detail='重复')])):
            self.assertEqual(household.checked_audit(raw | change,'usage')['status'],'unknown')
