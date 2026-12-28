"""Offline device binding and tick tests. No profile, network or real device access."""
import copy
import json
from unittest import TestCase
from unittest.mock import patch

import automation_devices as mod
from mi_home_cli.core.spec import DeviceSpec
from test_light import FakeCloud


def prop(iid, name, fmt, unit='none', limits=None, writable=False):
    return {'iid': iid, 'type': 'urn:miot-spec-v2:property:' + name + ':1', 'format': fmt,
            'unit': unit, 'value-range': limits, 'access': ['read', 'write' if writable else 'notify']}


def spec(device, service, siid, props):
    return DeviceSpec(device['urn'], {'services': [{
        'iid': siid, 'type': 'urn:miot-spec-v2:service:' + service + ':1',
        'properties': props}]}, {})


class AutomationDeviceTests(TestCase):
    def setUp(self):
        self.enterContext(patch('time.sleep'))
        self.enterContext(patch.object(mod.home, 'read_config', return_value={}))
        profile = self.enterContext(patch.object(mod.home, 'profile')).return_value
        profile.read_aliases.return_value = {'读书灯': 'lamp'}
        self.session = self.enterContext(patch.object(mod.home, 'Session'))
        self.api = FakeCloud()
        self.enterContext(patch.object(mod.home, 'CloudApi', return_value=self.api))
        store = self.enterContext(patch.object(mod.home, 'SpecStore')).return_value.__enter__.return_value
        self.lamp = dict(did='lamp', name='台灯', room_name='书房', home_name='测试',
                         home_id='home-one', online=True, model='yeelink.light.lamp15',
                         urn='urn:miot-spec-v2:device:light:1', token='PRIVATE')
        self.sensor = dict(self.lamp, did='sensor', name='传感器', room_name='门厅',
                           model='mock.sensor', urn='urn:miot-spec-v2:device:sensor:1')
        self.devices = {'lamp': self.lamp, 'sensor': self.sensor}
        self.api.fetch_all = lambda: {'devices': self.devices}
        self.api.state.update({(4, 1): 12, (4, 2): False, (4, 3): 23.5})
        self.light_spec = spec(self.lamp, 'light', 2, [
            prop(1, 'on', 'bool', writable=True),
            prop(2, 'brightness', 'uint8', 'percentage', [1, 100, 1], True),
            prop(3, 'color-temperature', 'uint32', 'kelvin', [2700, 6500, 100], True)])
        self.sensor_spec = spec(self.sensor, 'sensor', 4, [
            prop(1, 'illumination', 'uint16', 'lux', [0, 5000, 1]),
            prop(2, 'motion-detected', 'bool'), prop(3, 'temperature', 'float', 'celsius')])
        store.get.side_effect = {self.lamp['urn']: self.light_spec, self.sensor['urn']: self.sensor_spec}.__getitem__
        self.clock = dict(name='晚间照明', query='读书灯', action='on', at='18:05')
        self.when = dict(name='暗时开灯', query='台灯', action='on', sensor='传感器',
                         property='sensor.illumination', operator='lt', threshold=20,
                         start='18:00', end='06:00', weekdays=[6, 5])

    def reject(self, args):
        with self.assertRaises(mod.InputError) as failure:
            mod.resolve(args)
        self.assertNotIn('PRIVATE', str(failure.exception))
        self.assertFalse(self.api.history)

    def desk(self):
        self.lamp.update(name='样例显示器挂灯', room_id='room-one')
        self.sensor.update(name='书桌示例感应器', room_name='书房', room_id='room-one',
                           model='lumi.sensor_motion.v2', urn='')
        self.devices['other'] = dict(self.sensor, name='小米人体传感器', did='other')
        return dict(name='书桌有人亮挂灯', query='挂灯', action='on',
                    sensor='桌面', property='event.motion')

    def test_native_motion_resolves_unique_desk_and_lamp_and_never_polls(self):
        args = self.desk()
        for area in ('桌面','书桌','书桌前','桌前','桌边','书桌示例感应器'):
            for lamp in ('挂灯','显示器挂灯',self.lamp['name']):
                rule = mod.resolve(dict(args, query=lamp, sensor=area))
                self.assertEqual(rule['target']['name'], self.lamp['name'])
                self.assertEqual(rule['sensor'], dict(name=self.sensor['name'], room='书房',
                                 model='lumi.sensor_motion.v2', did='sensor', property='event.motion'))
        self.session.reset_mock()
        self.assertIsNone(mod.read(rule))
        self.assertFalse(mod.fire(rule))
        self.session.assert_not_called()
        self.assertFalse(self.api.history)

    def test_native_motion_requires_unique_location_or_explicit_name(self):
        args = self.desk()
        self.sensor['name'] = '人体探测器'
        self.reject(args)
        self.assertEqual(mod.resolve(dict(args,sensor='人体探测器'))['sensor']['did'], 'sensor')
        with patch.object(mod.home.profile().read_aliases, 'return_value', {'书桌感应器':'sensor'}):
            self.assertEqual(mod.resolve(args)['sensor']['did'], 'sensor')
        self.lamp['room_name'] = self.sensor['room_name'] = '书桌'
        self.assertEqual(mod.resolve(args)['sensor']['did'], 'sensor')
        self.devices['other']['room_name'] = '书桌'
        self.reject(args)

    def test_native_motion_no_guess_when_ambiguous_offline_or_wrong_room(self):
        args = self.desk()
        for fields in [dict(online=False),dict(model='lumi.sensor_motion.aq2'),
                       dict(room_id='wrong'),dict(home_id='wrong'),dict(room_name='门厅'),
                       dict(home_name='其他家庭')]:
            with patch.dict(self.sensor, **fields):
                self.reject(args)
        self.reject(dict(args, sensor_room='另一房间'))
        self.reject(dict(args, query='灯'))
        self.devices['other'].update(name='书桌另一只', online=False)
        self.reject(args)
        self.devices['dup'] = dict(self.lamp, name='第二盏挂灯', did='dup', online=False)
        self.reject(dict(args, sensor=self.sensor['name']))

    def test_native_motion_does_not_accept_other_events_or_fake_thresholds(self):
        args = self.desk()
        for bad in [dict(property='event.no_motion'),dict(property='event.other.motion'),
                    dict(operator='lt'),dict(threshold=0),dict(threshold=True),dict(at='18:00')]:
            self.reject(dict(args, **bad))
        self.session.assert_not_called()
        self.reject(dict(self.clock, query='挂灯'))
        self.reject(dict(args, property='motion-detected'))

    def test_validate_before_opening_profile(self):
        for bad in [
            None, [], {}, {'did': 'lamp'}, {'name': ' '}, {'room': False},
            {'home': 'x\n'}, {'name': 'x' * 101}, {'query': ['台灯']},
            {'at': '7:00'}, {'at': '24:00'}, {'at': '23:60'}, {'at': '００:００'},
            {'at': ''}, {'sensor': '传感器'}, {'sensor_room': '门厅'}, {'start': '00:00'},
            {'weekdays': []}, {'weekdays': [1, 1]}, {'weekdays': [True]},
            {'weekdays': [7]}, {'weekdays': [-1]}, {'weekdays': '0'},
            {'action': 'toggle'}, {'value': False}, {'value': 2}, {'action': 'brightness'},
            {'threshold': float('nan')}, {'threshold': False}, {'operator': 'gt'},
        ]:
            with self.subTest(bad=bad):
                self.reject(dict(self.clock, **bad) if isinstance(bad, dict) and bad else bad)
        for bad in [{'end': ''}, {'start': '06:00'}, {'sensor': ''}, {'property': 'secret'},
                    {'operator': '>='}, {'threshold': 10 ** 1000}, {'threshold': float('inf')}]:
            self.reject(dict(self.when, **bad))
        self.session.assert_not_called()

    def test_preview_is_read_only_and_stores_only_bindings(self):
        rule = mod.resolve(self.clock)
        self.assertEqual(rule['target'], dict(name='台灯', room='书房', did='lamp',
                         model=self.lamp['model'], siid=2, piid=1))
        self.assertIsNone(rule['sensor'])
        self.assertIsNone(mod.read(rule))
        self.assertEqual(rule['weekdays'], list(range(7)))
        self.assertNotIn('PRIVATE', json.dumps(rule))
        rule = mod.resolve(dict(self.when, property='illumination', sensor_room='门厅'))
        self.assertEqual(rule['sensor']['property'], 'sensor.illumination')
        self.assertEqual(rule['weekdays'], [5, 6])
        self.assertEqual((rule['start'], rule['end']), ('18:00', '06:00'))
        self.assertFalse(self.api.history)

    def test_ambiguous_wrong_location_or_different_household(self):
        for bad in [{'query': '灯'}, {'room': '房'}, {'home': '测'}, {'sensor_room': '书房'}]:
            self.reject(dict(self.when, **bad))
        self.devices['other'] = dict(self.lamp, did='other', room_name='卧室')
        self.reject(self.when)
        mod.resolve(dict(self.when, room='书房'))
        self.sensor['home_id'] = 'different'
        self.reject(dict(self.when, room='书房'))

    def test_alias_must_resolve_to_an_unambiguous_canonical_name(self):
        with patch.dict(self.lamp, name='PRIVATE\n异常'):
            self.reject(self.clock)
        self.devices['duplicate'] = dict(self.lamp, did='duplicate')
        self.reject(self.clock)

    def test_unsigned_readings_have_bounds_even_without_a_declared_range(self):
        self.sensor_spec.properties[0].value_range = None
        self.reject(dict(self.when, threshold=-1))
        rule = mod.resolve(self.when)
        for value in [-1, 65536]:
            self.api.state[4, 1] = value
            self.assertIsNone(mod.read(rule))
        self.assertFalse(self.api.writes)

    def test_new_model_with_main_light_spec_and_stable_identity(self):
        with patch.dict(self.lamp, model='example.light.justreleased'):
            resolved = mod.resolve(self.clock)
            self.assertEqual(resolved['target']['model'],'example.light.justreleased')
        self.assertFalse(mod.fire(resolved))

    def test_primary_light_only_and_supported_primary_properties(self):
        for action, value in [('brightness', 0), ('brightness', 101), ('brightness', 5.0),
                              ('color_temperature', 2600), ('color_temperature', 2950)]:
            self.reject(dict(self.clock, action=action, value=value))
        main = self.light_spec.properties[0]
        for changes in [{'service': 'indicator-light'}, {'format': 'int8'}, {'access': ['read']}]:
            with patch.multiple(main, **changes):
                self.reject(self.clock)
        with patch.dict(self.lamp, online=False):
            self.reject(self.clock)
        with patch.dict(self.lamp, model='unknown.light'):
            self.reject(self.clock)

    def test_incompatible_sensor_not_allowed(self):
        illumination = self.sensor_spec.properties[0]
        for changes in [{'unit': 'none'}, {'unit': 'percentage'}, {'format': 'string'},
                        {'access': ['notify']}, {'access': ['read', 'write']}]:
            with patch.multiple(illumination, **changes):
                self.reject(self.when)
        self.reject(dict(self.when, threshold=6000))
        self.reject(dict(self.when, property='motion-detected'))
        self.reject(dict(self.when, property='motion-detected', operator='eq', threshold=2))
        self.sensor_spec.properties.append(copy.copy(illumination))
        self.reject(self.when)

    def test_read_one_attribute_and_keep_false_and_zero(self):
        rule = mod.resolve(self.when)
        self.api.state[4, 1] = 0
        self.assertEqual(mod.read(rule), 0)
        self.assertEqual(self.api.history, [('get', [{'did': 'sensor', 'siid': 4, 'piid': 1}])])
        state = mod.resolve(dict(self.clock, at='', sensor='传感器', property='motion-detected'))
        self.assertEqual((state['operator'], state['threshold']), ('eq', 1))
        self.assertIs(mod.read(state), False)
        self.api.state[4, 2] = 1
        self.assertIsNone(mod.read(state))
        self.assertEqual(mod.read(mod.resolve(dict(self.when, property='temperature'))), 23.5)
        self.assertFalse(self.api.writes)

    def test_no_reading_for_invalid_cloud_rows(self):
        rule = mod.resolve(self.when)
        row = dict(did='sensor', siid=4, piid=1, code=0, value=42)
        for changes in [{'did': 'other'}, {'piid': True}, {'siid': 1}, {'value': -1},
                        {'code': 1}, {'code': False}, {'value': True}, {'value': '42'},
                        {'value': None}, {'value': float('nan')}, {'value': 5.5}]:
            with patch.object(self.api, 'get_props', return_value=[dict(row, **changes)]):
                self.assertIsNone(mod.read(rule))
        with patch.object(self.api, 'get_props', return_value=[row, row]):
            self.assertIsNone(mod.read(rule))
        self.assertFalse(self.api.writes)

    def test_fail_closed_if_device_or_spec_changes(self):
        rule = mod.resolve(self.when)
        for obj, fields in [(self.lamp, {'did': 'replacement'}), (self.sensor, {'online': False}),
                            (self.lamp, {'model': 'yeelink.light.bslamp2'}), (self.sensor, {'name': '新'}),
                            (rule['target'], {'piid': True}), (rule['sensor'], {'piid': 3})]:
            with patch.dict(obj, **fields):
                self.assertIsNone(mod.read(rule))
                self.assertFalse(mod.fire(rule))
        with patch.object(self.light_spec.properties[0], 'siid', 9):
            self.assertFalse(mod.fire(rule))
        with patch.object(self.api, 'fetch_all', side_effect=RuntimeError('PRIVATE')):
            self.assertIsNone(mod.read(rule))
            self.assertFalse(mod.fire(rule))
        self.assertFalse(self.api.history)

    def test_reuse_verified_light_control_and_no_duplicate_writes(self):
        for action, value, piid, expected in [('on', 0, 1, True), ('off', 0, 1, False),
                                              ('brightness', 20, 2, 20),
                                              ('color_temperature', 3000, 3, 3000)]:
            rule = mod.resolve(dict(self.clock, action=action, value=value))
            start = len(self.api.writes)
            self.assertTrue(mod.fire(rule))
            self.assertTrue(mod.fire(rule))
            self.assertEqual(self.api.writes[start:], [[dict(did='lamp', siid=2, piid=piid, value=expected)]])

    def test_unverified_command_is_never_retried(self):
        rule = mod.resolve(self.when)
        self.api.apply = False
        self.assertFalse(mod.fire(rule))
        self.assertEqual(len(self.api.writes), 1)
