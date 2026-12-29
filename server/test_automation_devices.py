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
        self.store = store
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

    def add_curtain(self):
        # Reversed values and a write-only motor catch hard-coded device defaults.
        curtain = self.devices['curtain'] = dict(self.lamp, did='curtain', name='窗帘伴侣',
            model='fixture.curtain', urn='urn:miot-spec-v2:device:curtain:1')
        motor = dict(prop(1, 'motor-control', 'uint8'), access=['write'])
        motor['value-list'] = [dict(value=n, description=label)
                               for n, label in [(3, '关闭'), (6, 'Open'), (2, 'Pause')]]
        curtain_spec = spec(curtain, 'curtain', 2, [motor,
            prop(2, 'target-position', 'uint8', 'percentage', [0, 100, 1], True)])
        lookup = {self.lamp['urn']: self.light_spec, self.sensor['urn']: self.sensor_spec,
                  curtain['urn']: curtain_spec}
        self.store.get.side_effect = lambda urn, **kwargs: lookup[urn]
        return curtain_spec

    def test_open_close_use_real_motor_enum_preserving_explicit_position(self):
        s = self.add_curtain()
        for act, value in [('on', 6), ('off', 3)]:
            r = mod.resolve(dict(self.clock, query='窗帘', action=act))
            self.assertEqual((r['target']['property'],r['action'],r['value']),
                             ('curtain.motor-control','property',value))
            self.assertFalse(r['target']['readable'])
        exact = mod.resolve(dict(self.clock, query='窗帘伴侣', action='property',
                                 operation='curtain.target-position', value=100))
        self.assertEqual((exact['target']['piid'],exact['value']), (2,100))
        s.properties[0].value_list[0].description = '打开'
        self.reject(dict(self.clock, query='窗帘'))
        self.devices['other'] = dict(self.devices['curtain'],did='other',name='第二个窗帘')
        self.reject(dict(self.clock, query='窗帘'))

    def test_preserve_exact_date_and_ordered_actions_in_one_plan(self):
        self.add_curtain()
        options = dict(self.clock, once_date='2032-02-29', actions=[
            dict(query='读书灯', action='brightness', value=30),
            dict(query='窗帘', action='off')])
        plan = mod.resolve(options)
        self.assertEqual(plan['weekdays'],[6])
        self.assertEqual(plan['action'],'on')
        more = plan['native_extra']
        self.assertEqual((more['once_date'], more['conditions'], more['logic']),
                         ('2032-02-29', [], 'all'))
        self.assertEqual([(step['target']['name'], step['action'], step['value'])
                          for step in more['actions']],
                         [('台灯','brightness',30),('窗帘伴侣','property',3)])
        self.assertEqual(self.session.call_count, 1)
        self.assertFalse(mod.fire(plan))
        self.assertIsNone(mod.read(plan))
        self.assertFalse(self.api.history)

    def test_nested_actions_checked_for_duplicates_and_scope(self):
        self.add_curtain()
        for step in [dict(query='台灯',action='off'),
                     dict(query='台灯',action='property',operation='light.on',value=True),
                     dict(query='台灯',action='brightness',value=101),
                     dict(query='窗帘伴侣',action='property',operation='curtain.target-position',value=105),
                     dict(query='窗帘伴侣',action='on',room='卧室')]:
            self.reject(dict(self.clock,actions=[step]))
        self.devices['curtain']['home_id']='another'
        self.reject(dict(self.clock,actions=[dict(query='窗帘伴侣',action='on')]))
        self.devices['curtain']['home_id']='home-one'
        self.reject(dict(self.clock,query='窗帘',actions=[dict(query='窗帘伴侣',action='property',
                                                   operation='curtain.target-position',value=0)]))

    def test_self_and_bad_structures_stop_before_inventory(self):
        one = dict(sensor='传感器',property='sensor.temperature',operator='lt',threshold=18)
        for p in [dict(presence='self'),dict(presence='unknown'),dict(actions=[]),
                  dict(actions=[dict(query='台灯', action='on',sensor='传感器')]),
                  dict(actions=[dict(query='台灯',action='on')]*6),
                  dict(once_date='2031-02-29'),dict(once_date='2032-02-29',weekdays=[0]),
                  dict(logic='all'),dict(conditions=[one]),dict(conditions=[],logic='all'),
                  dict(conditions=[dict(one,query='台灯')],logic='all'),
                  dict(conditions=[one],logic='any'),dict(conditions=[one]*7,logic='all'),
                  dict(conditions=[dict(sensor='传感器',property='sensor.temperature')],logic='all'),
                  dict(conditions=[dict(sensor='书桌',property='event.motion')],logic='all')]:
            self.reject(dict(self.clock, **p))
        self.session.assert_not_called()

    def test_occupancy_is_not_inferred_from_motion_or_a_different_room(self):
        state = self.sensor_spec.properties[1]
        params = dict(self.clock,at='',sensor='传感器',property='sensor.motion-detected',
                      presence='occupied')
        self.reject(params)
        state.name = 'presence-state'
        params['property']='presence-state'
        self.reject(params)
        self.sensor['room_name']='书房'
        self.reject(params)  # Equal room names without room IDs are insufficient.
        self.lamp['room_id'] = self.sensor['room_id'] = 'study'
        self.assertEqual(mod.resolve(params)['sensor']['property'],'sensor.presence-state')
        self.reject(dict(params,threshold=0))
        self.reject(dict(params,presence='movement'))
        self.reject(dict(params,presence='self'))
        self.reject(dict(self.clock,presence='occupied'))
        present = dict(sensor='传感器',property='presence-state',threshold=1)
        cold = dict(sensor='传感器',property='temperature',operator='lt',threshold=18)
        self.reject(dict(self.clock,at='',conditions=[present,cold],logic='any',presence='occupied'))
        r=mod.resolve(dict(self.clock,at='',conditions=[cold,present],logic='all',presence='occupied'))
        self.assertEqual(r['native_extra']['conditions'][0]['sensor']['property'],'sensor.presence-state')
        self.assertFalse(self.api.history)

    def add_ac(self):
        self.lamp['room_id'] = 'study'
        self.devices['pir'] = dict(self.lamp, did='pir', name='人体书桌', urn='',
                                   model='lumi.sensor_motion.v2')
        ac = self.devices['ac'] = dict(self.lamp, did='ac', name='冷暖机',
            model='fixture.climate', urn='urn:miot-spec-v2:device:air-conditioner:1')
        mode = prop(3, 'mode', 'uint8', writable=True)
        mode['value-list'] = [dict(value=0, description='Auto'), dict(value=4, description='Heat')]
        ac_spec = spec(ac, 'air-conditioner', 2, [prop(1, 'on', 'bool', writable=True), mode])
        lookup = {self.lamp['urn']: self.light_spec, self.sensor['urn']: self.sensor_spec,
                  ac['urn']: ac_spec}
        self.store.get.side_effect = lambda urn, **kwargs: lookup[urn]
        return dict(query='冷暖机', action='property', operation='p.2.1', value=True)

    def test_scene_skill_sample_resolves_as_disabled_two_action_preview(self):
        # Exercise the actual conversation example with synthetic, same-room devices.
        import asyncio
        import os
        from pathlib import Path
        from tempfile import TemporaryDirectory
        import portable_mcp
        import automation_runtime as rt
        from test_automation_integration import Server
        from test_automation_engine import found

        self.add_ac()
        self.devices['pir']['name'] = '书桌人体'
        self.devices['ac']['name'] = '空调'
        self.sensor.update(name='温湿度计', room_id='study', room_name='书房')
        urn = self.devices['ac']['urn']
        ac = spec(self.devices['ac'], 'air-conditioner', 2, [
            prop(1, 'on', 'bool', writable=True),
            prop(4, 'target-temperature', 'float', 'celsius', [16,30,1], True)])
        self.store.get.side_effect = lambda code, **kwargs: ac if code == urn else self.sensor_spec
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.dict(os.environ, MI_HOME_CONFIG_DIR=str(root)))
        self.enterContext(patch.multiple(rt, DATA=root, STORE=root/'test.db', PROFILE=root/'empty'))
        backend = self.enterContext(patch.object(rt,'Backend')).return_value
        backend.probe.return_value = dict(status='ready')
        backend.create.return_value = found(False)
        mcp = Server()
        portable_mcp.register(mcp)
        args = dict(name='桌前移动且低温',room='书房',mode='native_disabled',presence='movement',logic='all',
                    conditions=[dict(sensor='书桌人体',sensor_room='书房',property='event.motion'),
                                dict(sensor='温湿度计',sensor_room='书房',property='temperature',operator='lt',threshold=18)],
                    query='空调',action='property',operation='air-conditioner.on',value=True,
                    actions=[dict(query='空调',room='书房',action='property',operation='air-conditioner.target-temperature',value=24)])
        preview = asyncio.run(mcp.tools['mijia_automation_preview'][0](**args))
        self.assertEqual(preview['status'],'preview',preview)
        self.assertEqual(preview['rule']['condition_count'],2)
        self.assertEqual(preview['rule']['action_count'],2)
        args.update(preview_id=preview['preview_id'])
        create = mcp.tools['mijia_automation_create'][0]
        changed = dict(args,actions=[dict(args['actions'][0],value=25)])
        self.assertEqual(asyncio.run(create(**changed))['status'],'preview_required')
        backend.create.assert_not_called()
        result = asyncio.run(create(**args))
        self.assertEqual(result['rule']['state'],'paused')
        backend.create.assert_called_once()
        backend.switch.assert_not_called()
        backend.fire.assert_not_called()
        self.assertFalse(self.api.writes)

    def test_ac_motion_requires_explicit_intent_including_later_actions(self):
        power = self.add_ac()
        mode = dict(power, operation='p.2.3', value=4)
        event = dict(sensor='书桌', property='event.motion')
        turn_on = dict(name='有人开空调', **event, **power)
        later = dict(self.clock, at='', actions=[mode], **event)
        for args in (turn_on, later):
            self.reject(args)
            self.reject(dict(args, presence='occupied'))
            self.reject(dict(args, presence='self'))
            self.assertEqual(mod.resolve(dict(args, presence='movement'))['sensor']['did'], 'pir')
        self.devices['ac']['room_id'] = 'other'
        self.reject(dict(later, presence='movement'))
        self.devices['ac']['room_name'] = '客厅'
        self.reject(dict(later, presence='movement', actions=[dict(mode, room='客厅')]))
        self.assertFalse(self.api.history)

    def test_ac_presence_in_guards_and_temperature_only(self):
        power = self.add_ac()
        cold = dict(sensor='传感器', property='temperature', operator='lt', threshold=18)
        self.assertTrue(mod.resolve(dict(name='只按温度', **cold, **power))['value'])
        self.sensor.update(room_name='书房', room_id='study')
        self.sensor_spec.properties[1].name = 'occupancy-state'
        occupancy = dict(sensor='传感器', property='p.4.2', threshold=1)
        args = dict(name='有人且冷', conditions=[cold, occupancy], logic='all', **power)
        self.reject(args)
        self.reject(dict(args, presence='movement'))
        self.reject(dict(args, presence='occupied', logic='any'))
        self.assertTrue(mod.resolve(dict(args, presence='occupied'))['value'])
        self.sensor.update(room_id='other')
        self.reject(dict(args, presence='occupied'))
        self.assertFalse(self.api.history)

    def test_trigger_and_guards_are_distinct_and_use_single_inventory(self):
        self.lamp['room_id'] = 'study'
        self.devices['pir'] = dict(self.lamp,did='pir',name='人体书桌',urn='',model='lumi.sensor_motion.v2')
        event = dict(sensor='书桌',property='event.motion')
        cold = dict(sensor='传感器',property='temperature',operator='lt',threshold=18)
        dark = dict(sensor='传感器',property='illumination',operator='lt',threshold=30)
        arg = dict(self.clock,at='',conditions=[event,cold],logic='all',presence='movement')
        r=mod.resolve(arg)
        self.assertEqual(r['sensor']['name'],'人体书桌')
        guard, = r['native_extra']['conditions']
        self.assertEqual((guard['sensor']['property'],guard['operator'],guard['threshold']),
                         ('sensor.temperature','lt',18))
        self.assertNotIn('once_date',r['native_extra'])
        self.assertEqual(self.session.call_count,1)
        self.reject(dict(arg,logic='any'))
        self.reject(dict(arg,conditions=[cold,event]))
        self.reject(dict(arg,sensor='传感器',property='temperature'))
        self.reject(dict(arg,presence='occupied'))
        self.reject(dict(arg,presence='self'))
        self.reject(dict(arg,presence='movement',conditions=[cold,dark]))
        self.reject(dict(self.clock,conditions=[cold,cold],logic='all'))
        self.reject(dict(self.clock,conditions=[dict(cold,property='p.4.2',operator='eq',threshold=1)],logic='all'))
        tick=mod.resolve(dict(self.clock,conditions=[cold,dark],logic='all'))
        self.assertEqual((tick['at'],tick['sensor'],len(tick['native_extra']['conditions'])),('18:05',None,2))
        either=mod.resolve(dict(self.clock,at='',conditions=[cold,dark],logic='any'))
        self.assertEqual(either['native_extra']['logic'],'any')
        self.assertIsNone(mod.read(either))
        self.assertFalse(mod.fire(either))
        self.assertFalse(self.api.history)
