"""Offline only. Exercise the same CLI spec parser as the server with synthetic devices."""
import copy
from contextlib import nullcontext
import json
from unittest import TestCase
from unittest.mock import Mock, patch

from mi_home_cli.core.registry import Device
from mi_home_cli.core.spec import DeviceSpec
import device_ops as ops
from test_light import FakeCloud


def prop(iid, name, fmt='bool', unit='none', limits=None, enum=None, access=('read', 'write')):
    return {'iid': iid, 'type': 'urn:miot-spec-v2:property:' + name + ':1',
            'format': fmt, 'unit': unit, 'value-range': limits,
            'value-list': [dict(value=v, description=l) for v, l in (enum or [])], 'access': access}


def service(iid, name, props, actions=(), events=()):
    return {'iid': iid, 'type': 'urn:miot-spec-v2:service:' + name + ':1', 'properties': props,
            'actions': [{'iid': i, 'type': 'urn:miot-spec-v2:action:' + n + ':1', 'in': params}
                        for i, n, params in actions],
            'events': [{'iid': i, 'type': 'urn:miot-spec-v2:event:' + n + ':1'} for i, n in events]}


class DeviceOpsTests(TestCase):
    def setUp(self):
        self.enterContext(patch('time.sleep'))
        self.d = Device('PRIVATE-id', '样机', 'vendor.airc.example',
                        'urn:miot-spec-v2:device:air-conditioner:1', True,
                        room_name='甲室', home_name='样板间', alias='别名', token='PRIVATE-token')
        self.rows = [self.d]
        self.api = FakeCloud()
        self.api.state.update({(2, 2): 22, (2, 3): 0, (9, 6): 1})
        self.api.call_action = Mock(return_value=dict(did=self.d.did, siid=4, aiid=1, code=0,
                                                      out=['PRIVATE-result']))
        self.store = Mock()
        self.spec = DeviceSpec(self.d.urn, {'services': [
            service(2, 'air-conditioner', [
                prop(1, 'on'), prop(2, 'target-temperature', 'float', 'celsius', [16, 31, 0.5]),
                prop(3, 'mode', 'uint8', enum=[(0, 'Auto'), (4, 'Cool')]),
                prop(4, 'fault', 'uint8', access=['read'])], events=[(3, 'fault')]),
            service(9, 'fan-control', [prop(6, 'fan-level', 'uint8', limits=[1, 5, 1])]),
            service(4, 'vacuum', [prop(7, 'mode', 'uint8', enum=[(1, 'Normal'), (5, 'Quiet')],
                                       access=[]), prop(5, 'wet', access=[])],
                    actions=[(1, 'start-sweep', [7, 5]), (2, 'factory-reset', []),
                             (3, 'pause', []), (4, 'stop-sweep', [22])]),
            service(6, 'camera', [prop(1, 'on')]),
            service(7, 'vendor', [prop(1, 'command'), prop(2, 'secret', 'string')]),
        ]}, {'service:002:property:003:valuelist:001': '制冷'})
        self.store.get.return_value = self.spec
        self.cloud = self.enterContext(patch.object(ops.devices, '_cloud',
            side_effect=lambda: nullcontext((self.api, self.rows, self.store))))

    def call(self, op, **kwargs):
        args = dict(query=self.d.name)
        args.update(kwargs)
        result = ops.run(op, args)
        self.assertNotIn('PRIVATE', json.dumps(result, allow_nan=False))
        return result

    def reject(self, **kw):
        self.assertFalse(self.call('execute', **kw)['ok'])
        self.assertFalse(self.api.writes)
        self.api.call_action.assert_not_called()

    def test_new_device_property_automation_and_revalidation(self):
        params = dict(name='晚间温度', at='21:00', query=self.d.name, action='property',
                      operation='air-conditioner.target-temperature', value=24.5)
        rule = ops.devices.resolve(params)
        self.assertEqual(rule['target']['piid'],2)
        self.assertEqual(rule['target']['unit'],'celsius')
        self.assertTrue(ops.devices.fire(rule))
        self.assertEqual(len(self.api.writes),1)
        self.d.did = 'replacement'
        self.assertFalse(ops.devices.fire(rule))
        self.assertEqual(len(self.api.writes),1)
        for change in ({'value':24.3},{'operation':'camera.on','value':True}):
            with self.assertRaises(ops.InputError):
                ops.devices.resolve(dict(params,**change))
        del params['value']
        with self.assertRaises(ops.InputError):
            ops.devices.resolve(params)

    def test_discovery_and_offline(self):
        inventory = self.call('capabilities')
        temp, mode = inventory['properties'][1:3]
        self.assertEqual(temp['range'], [16, 31, 0.5])
        self.assertEqual(temp['unit'], 'celsius')
        self.assertEqual(mode['enum'][1], dict(value=4, label='制冷'))
        self.assertTrue(mode['callable'])
        self.assertEqual([p['key'] for p in inventory['actions'][0]['inputs']], ['p.4.7', 'p.4.5'])
        self.assertFalse(inventory['actions'][3]['callable'])
        self.assertFalse(inventory['events'][0]['callable'])
        self.d.online = False
        self.assertTrue(all(not p['callable'] for p in self.call('capabilities')['properties']))
        self.reject(operation='p.2.1', value=True)
        self.assertFalse(self.api.history)

    def test_preview_without_device_io(self):
        result = self.call('preview', query='别名', operation='air-conditioner.mode', value='制冷')
        self.assertEqual(result['value'], 4)
        self.assertEqual(result['operation'], 'p.2.3')
        self.assertFalse(self.api.history)
        self.assertFalse(self.call('read', operation='p.2.3', value=0)['ok'])

    def test_property_read_and_control(self):
        for name, target, canonical in [('air-conditioner.on', True, True),
                                        ('air-conditioner.target-temperature', 24.5, 24.5),
                                        ('air-conditioner.mode', 'cool', 4),
                                        ('fan-control.fan-level', 3, 3)]:
            with self.subTest(operation=name):
                count = len(self.api.writes)
                result = self.call('execute', operation=name, value=target)
                self.store.get.assert_called_with(self.d.urn, refresh=True)
                self.assertTrue(result['verified'])
                self.assertTrue(result['changed'])
                self.assertEqual(len(self.api.writes[-1]), 1)
                self.assertEqual(self.call('read', operation=name)['value'], canonical)
                self.assertFalse(self.call('execute', operation=name, value=target)['changed'])
                self.assertEqual(len(self.api.writes), count + 1)

    def test_condition_avoids_overriding_concurrent_change(self):
        kw = dict(operation='p.2.2', value=26.5)
        conflict = self.call('execute', expected_value=21, **kw)
        self.assertEqual(conflict['status'], 'conflict')
        self.assertFalse(self.api.writes)
        self.assertTrue(self.call('execute', expected_value=22, **kw)['verified'])

    def test_new_model_and_changed_service_ids(self):
        d = copy.copy(self.d)
        d.name, d.model, d.did = '新样机', 'new.light.123', 'PRIVATE-new'
        d.urn = 'urn:miot-spec-v2:device:light:1'
        self.rows.append(d)
        self.store.get.return_value = DeviceSpec(d.urn, {'services': [
            service(8, 'light', [prop(2, 'on')]), service(6, 'light', [prop(1, 'on')])]}, {})
        self.reject(query=d.name, operation='light.on', value=True)
        self.api.state[8, 2] = False
        self.assertTrue(self.call('execute', query=d.name, operation='p.8.2', value=True)['verified'])
        self.assertEqual(self.api.writes[0], [dict(did=d.did, siid=8, piid=2, value=True)])

    def test_ambiguity_offline_and_exact_match(self):
        for query in ('', '样', None, self.d.model):
            self.reject(query=query, operation='p.2.1', value=True)
        other = copy.copy(self.d)
        other.room_name, other.did, other.online = '乙室', 'PRIVATE-other', False
        self.rows.append(other)
        self.reject(operation='p.2.1', value=True)
        self.reject(operation='p.2.1', room='乙室', value=True)
        self.assertTrue(self.call('execute', operation='p.2.1', room='甲室', value=True)['verified'])

    def test_invalid_types_ranges_permissions_and_privacy(self):
        for key, values in {
            'p.2.1': [1, 'true', None], 'p.2.2': [True, 14, 32, 24.25, float('nan'), '23'],
            'p.2.3': [True, 1, 'UNKNOWN'], 'p.9.6': [1.5, 6], 'p.2.4': [1],
            'p.6.1': [True], 'p.7.1': [True], 'p.7.2': ['PRIVATE'], 'on': [True],
        }.items():
            for value in values:
                with self.subTest(operation=key, value=value):
                    self.reject(operation=key, value=value)
        self.spec.properties[1].unit = 'kelvin'
        self.reject(operation='p.2.2', value=24)
        for key in ('p.6.1', 'p.7.2', 'a.4.1'):
            self.assertFalse(self.call('read', operation=key)['ok'])
        self.assertFalse(self.api.history)

    def test_sensitive_device_with_benign_secondary_service(self):
        for m in ('vendor.lock.v2', 'vendor.camera.v1', 'vendor.oven.v3'):
            self.d.model = m
            self.reject(operation='p.2.1', value=True)

    def test_actions_validate_order_and_require_complete_inputs(self):
        for inputs in ([], ['Quiet'], [True, 5], ['Quiet', 1], [7, False]):
            self.reject(operation='a.4.1', inputs=inputs)
        for key in ('a.4.2', 'a.4.4'):
            self.reject(operation=key)
        self.reject(operation='a.4.3', expected_value=True)
        plan = dict(operation='a.4.1', inputs=['Quiet', False])
        self.assertTrue(self.call('preview', **plan)['ok'])
        self.api.call_action.assert_not_called()
        result = self.call('execute', **plan)
        self.api.call_action.assert_called_once_with(self.d.did, 4, 1, [5, False])
        self.assertFalse(result['verified'])
        self.assertEqual(result['status'], 'accepted')

    def test_timeout_malformed_reply_and_failed_verification_are_never_retried(self):
        for response in (TimeoutError('PRIVATE'), [], [dict(code=0)], [dict(
                code=0, did='wrong', siid=2, piid=1)]):
            with patch.object(self.api, 'set_props', side_effect=[response]) as setter:
                result = self.call('execute', operation='p.2.1', value=True)
                self.assertEqual(result['status'], 'unknown')
                setter.assert_called_once()
        self.api.apply = False
        result = self.call('execute', operation='p.2.1', value=True)
        self.assertEqual(result['status'], 'unknown')
        self.assertEqual(len(self.api.writes), 1)

    def test_incompatible_spec_and_read_failure_block_writes(self):
        self.spec.urn += '-mismatch'
        self.reject(operation='p.2.1', value=True)
        self.spec.urn = self.d.urn
        self.api.read_code = -1
        self.reject(operation='p.2.1', value=True)

    def test_bound_automation_assignment_cannot_dispatch_action(self):
        for op, value in (('p.2.2', 25.1), ('a.4.3', None), ('air-conditioner.mode', '未知')):
            with self.assertRaises(ops.InputError):
                ops.execute_bound(self.api, self.d, self.spec, op, value)
        self.assertFalse(self.api.history)
        self.api.call_action.assert_not_called()
        result = ops.execute_bound(self.api, self.d, self.spec, 'p.2.2', 25.5)
        self.assertTrue(result['verified'])
        self.assertEqual(len(self.api.writes), 1)

    def test_extensions_and_standard_actions(self):
        for name, prop_name, action in [
            ('light', 'on', 'toggle'), ('yeelight', 'bg-on', 'bg-toggle'),
            ('light-extension', 'night-light', 'ct-up'), ('fan', 'swing', 'toggle'),
            ('fan-advance', 'sleep', 'speed-up'), ('air-purifier-favorite', 'favorite', None),
            ('switch', 'on', 'turn-on'), ('curtain', 'on', 'stop'),
        ]:
            with self.subTest(service=name):
                actions = [(1, action, [])] if action else []
                self.store.get.return_value = DeviceSpec(self.d.urn, {'services': [
                    service(2, name, [prop(1, prop_name)], actions)]}, {})
                self.assertTrue(self.call('preview', operation='p.2.1', value=True)['ok'])
                if action:
                    self.assertTrue(self.call('preview', operation='a.2.1')['ok'])

    def test_ir_explicit_actions_only(self):
        for category, service_name, verb in (
            ('aircondition', 'ir-aircondition-control', 'temperature-down'),
            ('tv', 'ir-tv-control', 'volume-up'), ('fan', 'ir-fan-control', 'fan-speed-up')):
            with self.subTest(category=category):
                self.d.model = f'miir.{category}.ir02'
                self.d.urn = f'urn:miot-spec-v2:device:ir-{category}:1'
                self.store.get.return_value = DeviceSpec(self.d.urn, {'services': [
                    service(2, service_name, [prop(1, 'command')], [
                        (1, verb, []), (2, 'send-code', []), (3, 'turn-on', [1])])]}, {})
                self.assertTrue(self.call('preview', operation='a.2.1')['ok'])
                self.reject(operation='a.2.2')
                self.reject(operation='a.2.3', inputs=[True])
                self.reject(operation='p.2.1', value=True)

    def test_washers_allow_only_pause(self):
        for category in ('washer', 'dishwasher'):
            with self.subTest(category=category):
                self.d.urn = f'urn:miot-spec-v2:device:{category}:1'
                self.store.get.return_value = DeviceSpec(self.d.urn, {'services': [
                    service(2, category, [prop(1, 'on')], [(1, 'pause', []), (2, 'start', [])]),
                    service(4, 'switch', [prop(1, 'on')])]}, {})
                self.assertTrue(self.call('preview', operation='a.2.1')['ok'])
                self.reject(operation='p.2.1', value=True)
                self.reject(operation='a.2.2')
                self.reject(operation='p.4.1', value=True)

    def test_invalid_opaque_and_duplicate_properties(self):
        self.spec.properties[0].name = 'param1'
        self.reject(operation='p.2.1', value=True)
        self.spec.properties[0].name = 'on'
        self.spec.properties.append(copy.copy(self.spec.properties[0]))
        self.reject(operation='p.2.1', value=True)

    def test_hybrid_light_and_indicator_do_not_grant_appliance_power(self):
        self.d.urn = 'urn:miot-spec-v2:device:bath-heater:1'
        self.store.get.return_value = DeviceSpec(self.d.urn, {'services': [
            service(2, 'light', [prop(1,'on')]), service(3,'ptc-bath-heater',[prop(1,'on')]),
            service(4, 'switch',[prop(1,'on')])]}, {})
        self.assertTrue(self.call('preview',operation='p.2.1',value=True)['ok'])
        self.reject(operation='p.3.1',value=True)
        self.reject(operation='p.4.1',value=True)
        self.d.urn = 'urn:miot-spec-v2:device:air-conditioner:1'
        self.store.get.return_value = DeviceSpec(self.d.urn, {'services': [
            service(6,'indicator-light',[prop(1,'brightness','uint8',enum=[(0,'Auto'),(2,'High')])]),
            service(7,'alarm',[prop(1,'alarm')])]}, {})
        self.assertTrue(self.call('preview',operation='p.6.1',value=2)['ok'])
        self.reject(operation='p.6.1',value=80)
        self.reject(operation='p.7.1',value=True)

    def test_policy_distinguishes_clock_from_lock_and_preset_from_reset(self):
        p = self.spec.properties[0]
        self.d.model = 'example.clock.v2'
        for p.name in ('clock', 'preset', 'clockwise', 'block', 'night-preset'):
            with self.subTest(name=p.name):
                self.assertTrue(self.call('read', operation='p.2.1')['ok'])
                self.assertTrue(self.call('preview', operation='p.2.1', value=True)['ok'])
        for p.name in ('unlock', 'lock', 'smartlock', 'doorlock', 'child-lock',
                       'clock-lock', 'reset', 'hardreset', 'factory-reset', 'preset-reset'):
            with self.subTest(name=p.name):
                self.reject(operation='p.2.1', value=True)
        p.name = 'on'
        for self.d.model in ('example.doorlock.v1', 'example.smart-lock.v2', 'example.lock.v3'):
            self.reject(operation='p.2.1', value=True)
            self.assertFalse(self.call('read', operation='p.2.1')['ok'])

    def test_enum_does_not_bypass_risk_check(self):
        item = self.spec.properties[2].value_list[1]
        item.description = '恢复出厂设置'
        self.reject(operation='p.2.3', value=4)
        item.description = '默认'
        item.raw = 'FactoryReset'
        self.reject(operation='p.2.3', value='默认')
