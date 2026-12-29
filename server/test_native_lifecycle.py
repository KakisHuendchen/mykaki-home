"""Isolated native lifecycle tests. No accounts, devices or worker needed."""
import json
import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase, main
from unittest.mock import Mock

from automation_engine import Engine, _collides, _signature
from test_automation_engine import MON, LIGHT, METER, found, sensor, timer


MOTION = dict(did='PRIVATE-pir', name='桌边移动', room='书房', property='event.motion')
SECOND = dict(LIGHT, did='PRIVATE-second', name='阅读灯')
COLD = dict(sensor=METER, operator='lt', threshold=18)
EXTRA = dict(conditions=[COLD], logic='all',
             actions=[dict(target=SECOND, action='brightness', value=45)])


def scene(**kwargs):
    return sensor(sensor=MOTION, operator='eq', threshold=1, native_extra=dict(EXTRA, **kwargs))


class LifecycleTests(TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(TemporaryDirectory())) / 'rules.db'
        self.b = Mock()
        self.b.probe.return_value = {'status':'ready'}
        self.b.create.return_value = found(True)
        self.b.delete.return_value = {'status':'deleted'}
        self.run_op = self.restart().run

    def restart(self):
        return Engine(self.path, self.b, clock=lambda: MON)

    def tearDown(self):
        self.b.read.assert_not_called()
        self.b.fire.assert_not_called()
        self.b.switch.assert_not_called()

    def register(self, rule=None):
        result = self.run_op('create', rule or timer())
        self.assertEqual(result['status'], 'created')
        self.b.probe.return_value = self.b.create.return_value
        return result['rule']['rid']

    def test_duplicate_reads_original_and_preview_is_read_only(self):
        rid = self.register()
        initial = self.path.read_bytes()
        for response, state in [({'status':'missing'}, 'missing'), ({'status':'conflict'}, 'conflict'),
                               (found(True, 'different'), 'unknown'), (found(False), 'paused'),
                               ({'status':'ready'}, 'unknown'), (None, 'unknown')]:
            self.b.probe.return_value = response
            out = self.run_op('preview', timer(name='改了标题'))
            self.b.probe.assert_called_with(timer(), rid, 'PRIVATE-scene')
            self.assertFalse(out['ok'])
            self.assertEqual(out['rule']['state'], state)
            self.assertEqual(self.path.read_bytes(), initial)
            self.assertNotIn('PRIVATE', json.dumps(out))
        self.b.probe.side_effect = TimeoutError('PRIVATE-error')
        out = self.restart().run('create', timer())
        self.assertEqual(out['status'], 'unknown')
        self.assertEqual(self.run_op('list')['rules'][0]['state'], 'unknown')
        self.b.create.assert_called_once()

    def test_missing_changed_or_disabled_never_recreated_or_resumed(self):
        self.register()
        for reply, state in [({'status':'missing'},'missing'), ({'status':'conflict'},'conflict'),
                             (found(False),'paused'), (found(True),'active')]:
            self.b.probe.return_value = reply
            out = self.restart().run('create', timer())
            self.assertEqual(out['rule']['state'], state)
            self.assertEqual(out['ok'], state == 'active')
        self.b.create.assert_called_once()
        self.b.delete.assert_not_called()

    def test_delete_confirms_same_binding_and_only_removes_one(self):
        self.b.create.return_value = found(False)
        draft = timer(mode='native_disabled')
        rid = self.register(draft)
        self.b.probe.return_value = {'status':'ready'}
        self.b.create.return_value = found(True, 'PRIVATE-other')
        keep = self.register(timer(name='另一个', at='17:05'))
        self.b.probe.return_value = found(False)
        result = self.restart().run('delete', rid=rid)
        self.assertEqual(result['status'], 'deleted')
        self.assertNotIn('PRIVATE', json.dumps(result))
        self.assertEqual([x['rid'] for x in self.run_op('list')['rules']], [keep])
        self.assertEqual(self.run_op('delete', rid=rid)['status'], 'not_found')
        self.b.delete.assert_called_once_with(draft, rid, 'PRIVATE-scene')

    def test_no_delete_on_mismatch_missing_timeout_or_unbound(self):
        rid = self.register()
        for result in [found(True, 'different'), found(False), {'status':'conflict'},
                       {'status':'missing'}, TimeoutError()]:
            self.b.probe.side_effect = [found(True), result]
            self.run_op('check', rid=rid)
            self.assertFalse(self.run_op('delete', rid=rid)['ok'])
        with closing(sqlite3.connect(self.path, isolation_level=None)) as db:
            db.execute("UPDATE rules SET state='active', native=''")
        self.assertFalse(self.run_op('delete', rid=rid)['ok'])
        self.b.delete.assert_not_called()

    def test_unknown_delete_never_replayed_after_restart(self):
        rid = self.register()
        self.b.delete.side_effect = TimeoutError('PRIVATE-timeout')
        for op in ('delete', 'delete', 'pause', 'resume'):
            out = self.restart().run(op, rid=rid)
            self.assertEqual(out['status'], 'delete_pending')
            self.assertNotIn('PRIVATE', json.dumps(out))
        self.assertEqual(self.run_op('create', timer())['status'], 'delete_pending')
        self.b.probe.return_value = {'status':'missing'}
        self.assertEqual(self.run_op('check', rid=rid)['status'], 'missing')
        self.assertFalse(self.run_op('delete', rid=rid)['ok'])
        self.b.delete.assert_called_once()
        self.b.create.assert_called_once()

    def test_crash_at_delete_boundary_is_durable(self):
        rid = self.register()
        self.b.delete.side_effect = SystemExit()
        with self.assertRaises(SystemExit):
            self.run_op('delete', rid=rid)
        self.assertEqual(self.restart().run('delete', rid=rid)['status'], 'delete_pending')
        self.b.delete.assert_called_once()

    def test_incomplete_delete_receipt_is_not_success(self):
        rid = self.register()
        self.b.delete.return_value = {'status':'missing'}
        self.assertFalse(self.run_op('delete', rid=rid)['ok'])
        self.assertEqual(self.run_op('list')['rules'][0]['state'], 'delete_pending')

    def test_preview_explains_all_guards_actions_date_and_any(self):
        rule = scene(once_date='2026-12-29')
        self.b.probe.return_value = {'status':'unsupported'}
        out = self.run_op('preview', rule)
        self.assertEqual(out['status'], 'unsupported')
        view = out['rule']
        for token in ['2026-12-29', '仅一次', '移动', '还须满足', '18℃', '主灯', '阅读灯', '45%']:
            self.assertIn(token, view['summary'])
        self.assertNotIn('PRIVATE', json.dumps(out))
        self.assertEqual((view['condition_count'], view['action_count']), (2, 2))
        self.b.probe.return_value = {'status':'ready'}
        any_view = self.run_op('preview', scene(logic='any'))['rule']
        self.assertIn(' 或 ', any_view['summary'])
        self.assertIn('还须满足', self.run_op('preview', timer(native_extra=EXTRA))['rule']['summary'])
        self.assertFalse(self.run_op('create', scene(once_date='2026-12-27'))['ok'])
        self.assertEqual(self.run_op('list')['rules'], [])
        self.b.create.assert_not_called()

    def test_actions_guards_and_dates_affect_conflict_and_identity(self):
        self.assertTrue(_collides(scene(), timer(target=SECOND, action='off')))
        self.assertFalse(_collides(scene(), sensor(target=SECOND, operator='gte', threshold=18)))
        self.assertTrue(_collides(scene(logic='any'), sensor(target=SECOND, operator='gte', threshold=18)))
        first, later = scene(once_date='2026-12-29'), scene(once_date='2027-01-05')
        self.assertFalse(_collides(first, later))
        self.assertNotEqual(_signature(first), _signature(later))
        self.assertNotEqual(_signature(scene()), _signature(scene(actions=[])))
        other = dict(sensor=MOTION, operator='eq', threshold=1)
        swapped = sensor(operator='lt', threshold=18, native_extra=dict(EXTRA, conditions=[other]))
        self.assertNotEqual(_signature(scene()), _signature(swapped))
        swapped['native_extra']['logic'] = 'any'
        self.assertEqual(_signature(scene(logic='any')), _signature(swapped))
        self.register(scene())
        self.assertEqual(self.run_op('create', timer(target=SECOND, action='off'))['status'], 'conflict')
        self.b.create.assert_called_once()


if __name__ == '__main__':
    main()
