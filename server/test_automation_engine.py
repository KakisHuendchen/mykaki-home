"""Offline tests only. No credentials, network or deployed device APIs."""
import json
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import Mock

from automation_engine import Engine


MON = datetime(2026, 12, 28, 8, 0, tzinfo=timezone(timedelta(hours=8)))
LIGHT = dict(did='PRIVATE-lamp', name='主灯', room='书房', model='PRIVATE-model', siid=2, piid=1)
METER = dict(did='PRIVATE-meter', name='温度计', room='书房', model='PRIVATE-meter-model',
             siid=2, piid=1, property='temperature')


def timer(**kwargs):
    rule = dict(name='晨灯', home='PRIVATE-home', target=LIGHT, at='08:00',
                start='', end='', weekdays=[0], action='on', value=0,
                sensor=None, operator='eq', threshold=1)
    rule.update(kwargs)
    return rule


def sensor(**kwargs):
    return timer(**dict(dict(name='读数联动', at='', sensor=METER,
                             operator='gt', threshold=20), **kwargs))


def found(enabled=False, key='PRIVATE-scene'):
    return dict(status='found', enabled=enabled, native_id=key)


class EngineTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'rules.db'
        self.b = Mock()
        self.b.probe.return_value = {'status': 'ready'}
        self.b.create.return_value = found()
        self.b.switch.return_value = found(True)
        self.b.fire.return_value = True
        self.engine = Engine(self.path, self.b)
        self.run_op = self.engine.run

    def restart(self):
        return Engine(self.path, self.b)

    def local(self, r=None):
        # Only seed rows from an earlier deployment. New rules must never
        # enable the legacy scheduler, even if Xiaomi declines a scene.
        r = r or timer()
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            rid = 'legacy-' + str(db.execute('SELECT COUNT(*) FROM rules').fetchone()[0])
            db.execute("INSERT INTO rules(rid,name,body,route,state) VALUES(?,?,?,'local','active')",
                       (rid, r['name'], json.dumps(r)))
        return rid

    def test_preview_never_writes_and_blocks_ambiguous_inventory(self):
        for code in ('conflict', 'unknown', 'unavailable', 'missing', 'found', 'bogus'):
            self.b.probe.return_value = dict(status=code, note='PRIVATE-upstream')
            for op in ('preview', 'create'):
                out = self.run_op(op, timer())
                self.assertFalse(out['ok'])
                self.assertIn('08:00', out['rule']['summary'])
                self.assertNotIn('PRIVATE', json.dumps(out))
        self.b.probe.side_effect = TimeoutError('PRIVATE-cookie')
        self.assertFalse(self.run_op('create', timer())['ok'])
        self.assertEqual(self.run_op('list')['rules'], [])
        self.b.create.assert_not_called()
        self.b.switch.assert_not_called()

    def test_native_first_idempotent_and_private(self):
        self.assertEqual(self.run_op('preview', timer())['rule']['route'], 'native')
        self.b.create.assert_not_called()
        out = self.run_op('create', timer())
        self.assertEqual(out['status'], 'created')
        rid = out['rule']['rid']
        self.b.switch.assert_called_once_with(timer(), rid, 'PRIVATE-scene', True)
        self.b.probe.return_value = found(True)
        self.assertEqual(self.restart().run('create', timer(name='换个名字'))['status'], 'duplicate')
        self.b.create.assert_called_once()
        self.assertEqual(self.restart().tick(MON)['fired'], 0)
        self.b.fire.assert_not_called()
        self.assertNotIn('PRIVATE', json.dumps(self.run_op('list')))
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_unknown_create_is_durable_and_only_reconciled_by_read(self):
        def interrupted(rule, rid):
            row = self.restart().run('list')['rules'][0]
            self.assertEqual((row['rid'], row['state']), (rid, 'pending'))
            raise TimeoutError('PRIVATE-cookie')
        self.b.create.side_effect = interrupted
        out = self.run_op('create', timer())
        rid = out['rule']['rid']
        self.assertEqual(out['status'], 'pending')
        self.assertNotIn('PRIVATE', json.dumps(out))
        self.b.probe.return_value = dict(status='unsupported')
        self.assertEqual(self.restart().run('check', rid=rid)['status'], 'pending')
        self.assertFalse(self.run_op('create', timer())['ok'])
        self.assertEqual(self.restart().tick(MON)['fired'], 0)
        self.b.probe.return_value = found()
        self.assertEqual(self.run_op('check', rid=rid)['rule']['state'], 'paused')
        self.b.switch.assert_not_called()
        self.assertTrue(self.run_op('resume', rid=rid)['ok'])
        self.b.create.assert_called_once()
        self.b.switch.assert_called_once()

    def test_activation_timeout_or_wrong_binding_never_routes_local(self):
        self.b.switch.side_effect = TimeoutError()
        rid = self.run_op('create', timer())['rule']['rid']
        self.b.probe.return_value = found(True, 'different')
        self.assertEqual(self.run_op('resume', rid=rid)['status'], 'pending')
        self.b.probe.return_value = found(True)
        self.assertEqual(self.run_op('check', rid=rid)['rule']['state'], 'active')
        self.assertTrue(self.run_op('resume', rid=rid)['ok'])
        self.b.switch.assert_called_once()
        self.b.probe.return_value = {'status': 'missing'}
        self.assertEqual(self.run_op('pause', rid=rid)['status'], 'missing')
        self.assertEqual(self.restart().tick(MON)['fired'], 0)
        self.assertFalse(self.run_op('create', timer())['ok'])
        self.b.fire.assert_not_called()

    def test_pause_and_resume_use_fresh_state(self):
        rid = self.run_op('create', timer())['rule']['rid']
        self.b.probe.return_value = found(True)
        self.b.switch.return_value = found(False)
        self.assertTrue(self.run_op('pause', rid=rid)['ok'])
        self.b.probe.return_value = found(False)
        self.assertTrue(self.run_op('pause', rid=rid)['ok'])
        self.assertEqual(self.b.switch.call_count, 2)
        self.b.switch.return_value = found(True, 'other')
        self.assertFalse(self.run_op('resume', rid=rid)['ok'])
        self.assertFalse(self.run_op('pause', rid='unknown')['ok'])

    def test_unclear_post_write_status_never_triggers_local(self):
        self.b.create.return_value = dict(status='unsupported')
        self.assertEqual(self.run_op('create', timer())['status'], 'pending')
        self.assertEqual(self.restart().tick(MON)['fired'], 0)
        self.b.fire.assert_not_called()

    def test_unsupported_probe_never_starts_local(self):
        self.b.probe.return_value = dict(status='unsupported')
        for op in ('preview', 'create'):
            out = self.run_op(op, timer())
            self.assertEqual(out['status'], 'unsupported')
            self.assertFalse(out['ok'])
            self.assertEqual(out['rule']['route'], 'undecided')
        self.assertEqual(self.run_op('list')['rules'], [])
        self.b.create.assert_not_called()
        self.b.switch.assert_not_called()
        self.b.fire.assert_not_called()

    def test_legacy_timer_fires_at_most_once(self):
        self.local()
        self.assertEqual(self.engine.tick(MON - timedelta(days=1))['fired'], 0)
        self.assertEqual(self.engine.tick(MON)['fired'], 1)
        self.assertEqual(self.restart().tick(MON)['fired'], 0)
        self.assertEqual(self.engine.tick(MON + timedelta(minutes=1))['fired'], 0)
        self.b.fire.assert_called_once()
        self.assertEqual(self.engine.tick(MON + timedelta(weeks=1))['fired'], 1)

    def test_verified_rejection_rechecks_without_new_runner(self):
        self.b.create.return_value = dict(status='rejected')
        self.b.rejected.return_value = True
        out = self.run_op('create',timer())
        self.assertFalse(out['ok'])
        self.assertEqual(out['status'],'rejected')
        self.assertEqual(out['rule']['route'],'native')
        self.assertEqual(out['rule']['state'],'rejected')
        self.assertIn('-401300002',out['note'])
        self.assertEqual(self.b.probe.call_count,2)
        self.b.fire.assert_not_called()
        self.b.create.assert_called_once()
        self.b.switch.assert_not_called()

    def test_no_fallback_without_proof_or_if_post_check_disagrees(self):
        self.b.create.return_value = dict(status='rejected')
        cases = [(False, 'ready'),(True,'conflict'),(True,'found'),(True,'unknown'),(True,'unavailable')]
        for i,(proof,post) in enumerate(cases):
            self.b.rejected.return_value = proof
            self.b.probe.side_effect = [dict(status='ready'),dict(status=post)]
            t = timer(name='测试'+str(i), at='08:0'+str(i))
            out=self.run_op('create',t)
            self.assertEqual(out['status'],'pending')
            self.assertEqual(self.restart().tick(MON + timedelta(minutes=i))['fired'],0)
        self.b.fire.assert_not_called()

    def test_native_disabled_saves_only_after_readback_and_never_activates(self):
        draft=timer(mode='native_disabled')
        self.assertEqual(self.run_op('preview',draft)['rule']['route'],'native')
        self.b.create.assert_not_called()
        out=self.run_op('create',draft)
        self.assertEqual(out['rule']['state'],'paused')
        self.assertEqual(out['rule']['route'],'native')
        self.assertEqual(self.restart().tick(MON)['fired'],0)
        self.b.probe.return_value=found()
        self.assertEqual(self.run_op('check',rid=out['rule']['rid'])['rule']['state'],'paused')
        self.assertFalse(self.run_op('create',draft)['ok'])
        self.b.create.assert_called_once()
        self.b.switch.assert_not_called()
        self.b.fire.assert_not_called()

    def test_native_only_refuses_all_server_routes(self):
        for mode in ['native_only','native_disabled']:
            self.b.probe.return_value=dict(status='unsupported')
            for op in ('preview','create'):
                self.assertEqual(self.run_op(op,timer(mode=mode))['status'],'unsupported')
            self.b.probe.return_value=dict(status='ready')
            self.b.create.return_value=dict(status='rejected')
            self.b.rejected.return_value=True
            self.assertEqual(self.run_op('create',timer(mode=mode))['status'],'rejected')
        self.assertTrue(all(r['route']=='native' for r in self.run_op('list')['rules']))
        self.assertEqual(self.restart().tick(MON)['fired'],0)
        self.b.switch.assert_not_called()
        self.b.fire.assert_not_called()

    def test_motion_is_native_only_and_never_polled(self):
        source=dict(did='desk',name='书桌传感器',model='lumi.sensor_motion.v2',room='书房',property='event.motion')
        r=timer(name='书桌有人开挂灯',at='',sensor=source)
        self.b.probe.return_value={'status':'unsupported'}
        self.assertEqual(self.run_op('create',r)['status'],'unsupported')
        self.b.probe.return_value={'status':'ready'}
        result=self.run_op('create',r)
        self.assertEqual(result['rule']['route'],'native')
        self.assertIn('有人移动',result['rule']['summary'])
        self.assertNotIn('threshold',result['rule']['summary'])
        self.b.probe.return_value=found(True)
        self.assertEqual(self.run_op('create',r)['status'],'duplicate')
        self.assertEqual(self.engine.tick(MON)['fired'],0)
        self.b.read.assert_not_called()
        self.b.fire.assert_not_called()

    def test_no_implicit_scene_id_on_switch(self):
        self.b.switch.return_value = dict(status='found',enabled=True)
        self.assertEqual(self.run_op('create',timer())['status'],'pending')

    def test_crash_after_submission_no_replay(self):
        self.local()
        self.b.fire.side_effect = SystemExit()
        with self.assertRaises(SystemExit):
            self.engine.tick(MON)
        self.assertEqual(self.restart().tick(MON)['fired'], 0)
        self.assertEqual(self.run_op('list')['rules'][0]['last_result'], 'pending')
        self.b.fire.assert_called_once()

    def test_failed_delivery_is_not_retried(self):
        self.local()
        self.b.fire.side_effect = TimeoutError()
        self.assertEqual(self.engine.tick(MON)['failed'], 1)
        self.restart().tick(MON)
        self.b.fire.assert_called_once()
        self.assertEqual(self.run_op('list')['rules'][0]['last_result'], 'unconfirmed')

    def test_edges_and_read_discontinuity(self):
        self.local(sensor())
        self.b.read.side_effect = [22, 22, 20, 21, 22, 15, TimeoutError(), 21,
                                   15, None, 21, 12, float('nan'), 22, 18, 21]
        events = [self.restart().tick(MON + timedelta(minutes=i)) for i in range(16)]
        self.assertEqual([i for i, r in enumerate(events) if r['fired']], [3, 15])
        self.assertEqual([i for i, r in enumerate(events) if r['failed']], [6, 9, 12])
        self.assertEqual(self.b.fire.call_count, 2)

    def test_overnight_sunday_owns_monday_until_end(self):
        self.local(sensor(weekdays=[6], start='23:59', end='00:01'))
        midnight = MON.replace(hour=0)
        self.b.read.side_effect = [20, 21]
        self.assertEqual(self.engine.tick(midnight - timedelta(minutes=1))['fired'], 0)
        self.assertEqual(self.engine.tick(midnight)['fired'], 1)
        self.assertEqual(self.engine.tick(midnight + timedelta(minutes=1))['fired'], 0)
        self.assertEqual(self.b.read.call_count, 2)
        self.assertEqual(self.run_op('create', timer(at='00:00', action='off'))['status'], 'conflict')
        self.assertTrue(self.run_op('create', timer(at='00:01', action='off'))['ok'])

    def test_overlap_duplicate_and_disjoint_thresholds(self):
        self.local(sensor(weekdays=[2, 0]))
        self.assertEqual(self.run_op('preview', sensor(name='另一个', weekdays=[0, 2]))['status'],
                         'duplicate')
        for rule in [sensor(name='反向', action='off'), sensor(name='重合', operator='lt', threshold=21),
                     timer(name='读数联动', at='20:00'), timer(action='off')]:
            self.assertEqual(self.run_op('create', rule)['status'], 'conflict')
        self.assertTrue(self.run_op('create', sensor(name='低温', operator='lt', action='off'))['ok'])
        self.assertTrue(self.run_op('create', timer(target=dict(LIGHT, did='second', piid=2),
                                                    action='brightness', value=55))['ok'])

    def test_native_same_value_warns_but_opposite_blocks_and_old_entry_is_untouched(self):
        original = self.run_op('create', timer())['rule']
        for op in ('preview', 'create'):
            warned = self.run_op(op, sensor())
            self.assertTrue(warned['ok'])
            self.assertEqual((warned['conflict_level'], warned['conflict_reason']), ('warning', 'same_value'))
            self.assertIn('同向', warned['warning'])
        opposite = self.run_op('create', sensor(name='关灯', action='off'))
        self.assertEqual((opposite['status'], opposite['conflict_reason']), ('conflict', 'opposite'))
        self.assertEqual(self.run_op('list')['rules'][0], original)
        self.assertEqual(self.b.create.call_count, 2)

    def test_same_write_under_another_spelling_and_different_target_values(self):
        self.run_op('create', timer())
        self.b.probe.return_value = found(True)
        duplicate = self.run_op('preview', timer(name='另一种写法', action='property', value=True,
                                                 target=dict(LIGHT, property='light.on')))
        self.assertEqual((duplicate['status'],duplicate['conflict_reason']), ('duplicate','duplicate'))
        self.b.probe.return_value = {'status': 'ready'}
        unit = dict(LIGHT, did='unit', property='air-conditioner.on')
        temp = dict(unit, property='air-conditioner.target-temperature', piid=2)
        def settings(n):
            return dict(target=unit, action='property', value=True, native_extra={
                'logic':'all','conditions':[], 'actions':[dict(target=temp, action='property',value=n)]})
        self.run_op('create', timer(name='定时制热', **settings(24)))
        self.assertEqual(self.run_op('preview', sensor(**settings(24)))['conflict_reason'], 'same_value')
        result = self.run_op('create', sensor(**settings(25)))
        self.assertEqual((result['conflict_level'],result['conflict_reason']), ('block','different_value'))
        self.assertEqual(self.b.create.call_count, 2)

    def test_trigger_graph_detects_indirect_cycles_but_guards_do_not_trigger(self):
        def path(source, dest):
            return sensor(name=source + dest, sensor=dict(METER, did=source), target=dict(LIGHT, did=dest))
        self.run_op('create', path('A','B'))
        self.run_op('create', path('B','C'))
        for op in ('preview','create'):
            out = self.run_op(op, path('C','A'))
            self.assertEqual((out['status'],out['conflict_reason']), ('conflict','feedback_loop'))
            self.assertTrue(self.run_op('preview', dict(path('C','A'), home='another'))['ok'])
        guard = dict(sensor=dict(METER,did='C'), operator='gt', threshold=20)
        rule = dict(path('D','A'), native_extra=dict(conditions=[guard], actions=[], logic='all'))
        self.assertTrue(self.run_op('preview', rule)['ok'])
        rule['native_extra']['logic'] = 'any'
        self.assertEqual(self.run_op('preview',rule)['conflict_reason'],'feedback_loop')
        self.assertEqual(self.b.create.call_count, 2)

    def test_cloud_reason_is_allowlisted_and_not_overridden_by_a_local_warning(self):
        self.run_op('create', timer())
        self.b.probe.return_value = dict(status='conflict', conflict_reason='feedback_loop')
        out = self.run_op('create', sensor())
        self.assertEqual((out['conflict_level'],out['conflict_reason']), ('block','feedback_loop'))
        self.b.probe.return_value = dict(status='conflict', conflict_reason='PRIVATE-upstream')
        out = self.run_op('preview', sensor())
        self.assertNotIn('PRIVATE', json.dumps(out))
        self.assertEqual(out['conflict_reason'], 'uncertain')
        self.b.probe.return_value = dict(status='ready', possibleOverlap=True)
        self.assertEqual(self.run_op('preview',timer(at='09:00',name='九点'))['conflict_level'],'warning')
        self.b.create.assert_called_once()

    def test_future_cloud_collision_blocks_local_and_resume_requires_fresh_probe(self):
        rid = self.local()
        self.b.probe.return_value = {'status': 'conflict'}
        self.assertFalse(self.engine.tick(MON)['ok'])
        self.assertEqual(self.run_op('list')['rules'][0]['state'], 'blocked')
        self.assertFalse(self.run_op('resume', rid=rid)['ok'])
        self.assertTrue(self.run_op('pause', rid=rid)['ok'])
        self.b.probe.side_effect = TimeoutError()
        self.assertFalse(self.run_op('resume', rid=rid)['ok'])
        self.b.probe.side_effect = None
        self.b.probe.return_value = dict(status='unsupported')
        self.assertTrue(self.run_op('resume', rid=rid)['ok'])
        self.b.fire.assert_not_called()

    def test_new_cloud_rule_in_poll_interval_prevents_sensor_action(self):
        self.local(sensor())
        self.b.read.side_effect = [10, 25]
        self.engine.tick(MON)
        self.b.probe.return_value = {'status': 'conflict'}
        self.assertEqual(self.engine.tick(MON + timedelta(minutes=1))['failed'], 1)
        self.assertEqual(self.run_op('list')['rules'][0]['state'], 'blocked')
        self.b.fire.assert_not_called()

    def test_paused_local_cannot_fire_and_resume_baselines(self):
        rid = self.local(sensor())
        self.b.read.side_effect = [12, 28]
        self.engine.tick(MON)
        self.run_op('pause', rid=rid)
        self.engine.tick(MON + timedelta(minutes=1))
        self.assertTrue(self.run_op('resume', rid=rid)['ok'])
        self.engine.tick(MON + timedelta(minutes=1))
        self.b.fire.assert_not_called()
        with self.assertRaises(ValueError):
            self.engine.tick(MON.replace(tzinfo=None))

    def test_transient_probe_failure_skips_only_that_minute(self):
        self.local()
        self.b.probe.side_effect = [TimeoutError(), {'status': 'unavailable'}, {'status': 'ready'}]
        self.assertEqual(self.restart().tick(MON)['failed'], 1)
        self.assertEqual(self.run_op('list')['rules'][0]['state'], 'waiting')
        self.restart().tick(MON + timedelta(minutes=1))
        self.assertEqual(self.run_op('list')['rules'][0]['state'], 'waiting')
        self.assertTrue(self.restart().tick(MON + timedelta(minutes=2))['ok'])
        self.assertEqual(self.run_op('list')['rules'][0]['state'], 'active')
        self.b.fire.assert_not_called()
        self.b.probe.side_effect = None
        self.assertEqual(self.restart().tick(MON + timedelta(weeks=1))['fired'], 1)

    def test_temporary_cloud_gap_breaks_edge_and_recovery_rechecks(self):
        self.local(sensor())
        self.b.read.return_value = 12
        for i in range(15):
            self.engine.tick(MON + timedelta(minutes=i))
        # Periodic check fails, next poll recovers, edge gets a final check.
        self.b.probe.side_effect = [TimeoutError(), {'status': 'unsupported'}, {'status': 'unsupported'}]
        self.engine.tick(MON + timedelta(minutes=15))
        self.b.read.side_effect = [25, 12, 26]
        for i in range(16, 19):
            count = self.engine.tick(MON + timedelta(minutes=i))['fired']
            self.assertEqual(count, int(i == 18))
        self.assertEqual(self.b.read.call_count, 18)

    def test_cloud_copy_blocks_until_explicit_resume(self):
        rid = self.local(sensor())
        self.b.probe.return_value = found()
        self.assertEqual(self.engine.tick(MON)['failed'], 1)
        self.b.probe.return_value = dict(status='unsupported')
        self.engine.tick(MON + timedelta(minutes=1))
        self.assertEqual(self.run_op('list')['rules'][0]['state'], 'blocked')
        self.b.read.assert_not_called()
        self.assertTrue(self.run_op('resume', rid=rid)['ok'])

    def test_paused_replacement_and_recheck_on_resume(self):
        old = self.local()
        self.run_op('pause', rid=old)
        newer = self.local(timer(name='替代规则', action='off'))
        self.assertNotEqual(old, newer)
        self.assertEqual(self.restart().run('resume', rid=old)['status'], 'conflict')
        self.run_op('pause', rid=newer)
        self.assertTrue(self.run_op('resume', rid=old)['ok'])
        self.assertEqual(self.engine.tick(MON)['fired'], 1)
        self.b.fire.assert_called_once_with(timer())

    def test_power_conflicts_with_brightness_and_color_even_for_old_rows(self):
        self.local()
        for key, action, value in [(2, 'brightness', 55), (3, 'color_temperature', 4000)]:
            rule = timer(name='调光', target=dict(LIGHT, piid=key), action=action, value=value)
            self.assertEqual(self.run_op('create', rule)['status'], 'conflict')
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("INSERT INTO rules(rid,name,body,route,state) VALUES(?,?,?,?,?)",
                       ('older', rule['name'], json.dumps(rule), 'local', 'active'))
        self.assertEqual(self.engine.tick(MON)['failed'], 2)
        self.assertTrue(all(x['state'] == 'blocked' for x in self.run_op('list')['rules']))
        self.b.fire.assert_not_called()

    def test_opposite_predicates_share_one_observation(self):
        self.local(sensor())
        self.local(sensor(name='读数低', action='off', operator='lt', threshold=15))
        self.b.read.side_effect = [18, 21, 14]
        self.engine.tick(MON)
        self.assertEqual(self.engine.tick(MON + timedelta(minutes=1))['fired'], 1)
        self.assertEqual(self.b.read.call_count, 2)
        self.b.fire.assert_called_once_with(sensor())


if __name__ == '__main__':
    main()
