"""Offline safety and read-back tests for one owner-requested light change."""
import copy
import json
from unittest import TestCase
from unittest.mock import patch

import worker
from mi_home_cli.core.registry import Registry
from mi_home_cli.core.spec import DeviceSpec


class FakeCloud:
    """A synthetic main light and a second, non-target indicator."""
    def __init__(self):
        self.state = {(2, 1): False, (2, 2): 50, (2, 3): 4000, (3, 1): True}
        self.history = []
        self.code = 0
        self.apply = True
        self.read_code = 0

    def get_props(self, params):
        self.history.append(('get', copy.deepcopy(params)))
        return [dict(p, code=self.read_code, value=self.state[p['siid'], p['piid']],
                     private='PRIVATE-response') for p in params]

    def set_props(self, params):
        self.history.append(('set', copy.deepcopy(params)))
        if self.apply and self.code in (0, 1):
            for p in params:
                self.state[p['siid'], p['piid']] = p['value']
        return [dict(p, code=self.code, private='PRIVATE-response') for p in params]

    @property
    def writes(self):
        return [params for op, params in self.history if op == 'set']


class LightTests(TestCase):
    def setUp(self):
        self.enterContext(patch('time.sleep'))
        self.api = FakeCloud()
        self.devices = Registry({'devices': {'PRIVATE-id': {
            'did': 'PRIVATE-id', 'name': '显示器挂灯', 'room_name': '书房',
            'home_name': '我家', 'model': 'yeelink.light.lamp15',
            'urn': 'urn:miot-spec-v2:device:light:0000A001:yeelink-lamp15:1',
            'online': True, 'token': 'PRIVATE-token', 'local_ip': 'PRIVATE-ip',
        }}}).devices
        self.lamp = self.devices[0]

        def prop(iid, name, fmt, limits=None, unit='none'):
            return {'iid': iid, 'type': 'urn:miot-spec-v2:property:' + name + ':1',
                    'format': fmt, 'access': ['read', 'write'], 'unit': unit,
                    'value-range': limits}

        self.spec = DeviceSpec(self.lamp.urn, {'services': [
            {'iid': 2, 'type': 'urn:miot-spec-v2:service:light:1', 'properties': [
                prop(1, 'on', 'bool'),
                prop(2, 'brightness', 'uint8', [1, 100, 1], 'percentage'),
                prop(3, 'color-temperature', 'uint32', [2700, 6500, 100], 'kelvin')]},
            {'iid': 3, 'type': 'urn:miot-spec-v2:service:indicator-light:1',
             'properties': [prop(1, 'on', 'bool')]}]}, {})

    def call(self, **kwargs):
        args = dict(query=self.lamp.name, room='', home='', action='on', value=0)
        args.update(kwargs)
        result = worker.light(self.api, self.devices, lambda d: self.spec, args)
        self.assertIsInstance(result, dict)
        self.assertNotIn('PRIVATE', json.dumps(result, ensure_ascii=False))
        return result

    def rejected(self, **kwargs):
        self.assertIn('error', self.call(**kwargs))
        self.assertEqual(self.api.writes, [])

    def test_single_property_and_readback(self):
        for action, value, piid, expected in [
            ('on', 0, 1, True), ('off', 0, 1, False),
            ('brightness', 75, 2, 75), ('color_temperature', 3200, 3, 3200)
        ]:
            with self.subTest(action=action):
                self.api = FakeCloud()
                self.api.state[2, 1] = action != 'on'
                result = self.call(action=action, value=value, room='书房', home='我家')
                self.assertIs(result.get('verified'), True, result)
                self.assertEqual(self.api.writes, [[{
                    'did': self.lamp.did, 'siid': 2, 'piid': piid, 'value': expected}]])
                self.assertIs(type(self.api.writes[0][0]['value']), type(expected))
                self.assertEqual(self.api.history[0][0], 'get')
                self.assertEqual(self.api.history[-1][0], 'get')

    def test_already_requested_state(self):
        self.assertIs(self.call(action='off').get('verified'), True)
        self.assertTrue(self.api.history)
        self.assertEqual(self.api.writes, [])

    def test_no_partial_or_wrong_location(self):
        for args in [dict(query='挂灯'), dict(query=''), dict(query=self.lamp.model),
                     dict(room='卧室'), dict(home='别人家')]:
            with self.subTest(args=args):
                self.rejected(**args)

    def test_ambiguous_target(self):
        other = copy.copy(self.lamp)
        other.did = 'PRIVATE-other'
        self.devices.append(other)
        self.rejected()

    def test_offline(self):
        self.lamp.online = False
        self.rejected()

    def test_non_light_even_if_named_like_light(self):
        self.lamp.model = 'chuangmi.plug.v3'
        self.lamp.urn = 'urn:miot-spec-v2:device:outlet:0000A002:chuangmi-v3:1'
        self.spec.name = 'outlet'
        self.rejected()

    def test_requires_main_light_with_read_and_write(self):
        main = self.spec.properties[0]
        for access in (['read'], ['write'], []):
            with self.subTest(access=access):
                main.access = access
                self.rejected()
        self.spec.properties.remove(main)
        self.rejected()

    def test_reject_ambiguous_property(self):
        extra = copy.copy(self.spec.properties[0])
        extra.siid = 9
        self.spec.properties.append(extra)
        self.rejected()

    def test_reject_range_type_and_step(self):
        for action, values in [('brightness', (0, 101, -1, True, 50.5, '50')),
                               ('color_temperature', (2699, 6501, 3150))]:
            for value in values:
                with self.subTest(action=action, value=value):
                    self.rejected(action=action, value=value)

    def test_no_freeform_action(self):
        self.rejected(action='toggle')

    def test_unreadable_initial_state(self):
        self.api.read_code = -704010000
        self.rejected()

    def test_device_rejected_write(self):
        self.api.code = -704053026
        result = self.call()
        self.assertIn('error', result)
        self.assertIsNot(result.get('verified'), True)
        self.assertEqual(len(self.api.writes), 1)

    def test_cloud_acceptance_is_not_verification(self):
        for code in (0, 1):
            with self.subTest(code=code):
                self.api = FakeCloud()
                self.api.code = code
                self.api.apply = False
                result = self.call()
                self.assertIsNot(result.get('verified'), True)
                self.assertIn('error', result)
                self.assertEqual(len(self.api.writes), 1)
