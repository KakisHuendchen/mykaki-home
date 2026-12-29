"""Durable automation routing. The worker holds its profile lock for the whole call.

Each modifying SQL statement commits *before* the external side effect. A crash
can leave a pending operation, never an instruction to replay that operation.
"""
import json
import math
import os
import secrets
import sqlite3
import stat
from contextlib import closing
from datetime import date, datetime, timedelta, timezone

DAY = 1440
WEEK = 7 * DAY
RECHECK = 15  # minutes
END_STATES = ('completed', 'expired', 'spent', 'skipped')
TZ = timezone(timedelta(hours=8))


def _now():
    return datetime.now(TZ)


NOTES = {
    'conflict': '检测到米家里已有重叠或同名规则，未另建或改动。',
    'unknown': '无法确认米家状态，暂不执行。请稍后核对。',
    'unavailable': '米家场景授权未就绪，无法核对已有自动化。暂不执行。',
    'pending': '米家写入结果待核对。请用短码检查，不会自动重试或改在服务器运行。',
    'missing': '未找到已绑定的米家自动化，未自动重建或改在服务器运行。',
    'rejected': '米家拒绝了这次创建（-401300002），已核对无对应规则。旧请求不会执行。只有主人重新提出要求才可新建。',
    'unsupported': '当前米家接口无法完整表达，未创建。不会改用定时查询，也没有启动备用任务。',
    'delete_pending': '上次删除结果待核对。请按原短码检查，未重复删除或创建。',
}


def _minute(hm):
    return int(hm[:2]) * 60 + int(hm[3:])


def _windows(rule):
    """Half-open weekly spans. An overnight window belongs to its start day."""
    at = rule['at']
    start = _minute(at or rule['start'] or '00:00')
    end = start + 1 if at else _minute(rule['end'] or '00:00')
    if end <= start:
        end += DAY
    once = _once(rule)
    for day in [date.fromisoformat(once).weekday()] if once else rule['weekdays']:
        left, right = day * DAY + start, day * DAY + end
        yield left, min(WEEK, right)
        if right > WEEK:
            yield 0, right - WEEK


def _once(rule):
    return rule.get('native_extra', {}).get('once_date') or ''


def _datespan(rule):
    day = _once(rule)
    if not day:
        return None
    start = datetime.fromisoformat(day + 'T' + (rule['at'] or rule['start'] or '00:00')).replace(tzinfo=TZ)
    if rule['at']:
        return start, start + timedelta(minutes=1)
    end = datetime.fromisoformat(day + 'T' + (rule['end'] or '00:00')).replace(tzinfo=TZ)
    return start, end if end > start else end + timedelta(days=1)


def _prop(device):
    if device.get('property','').startswith('event.'):
        return device['did'], device['property'], None
    return device['did'], device['siid'], device['piid']


def _condition(rule):
    if not rule['sensor']:
        return None
    return _prop(rule['sensor']), rule['operator'], rule['threshold']


def _conditions(rule):
    first = [rule] if rule['sensor'] else []
    return first + rule.get('native_extra', {}).get('conditions', [])


def _logic(rule):
    return rule.get('native_extra', {}).get('logic', 'all')


def _actions(rule):
    return [rule] + rule.get('native_extra', {}).get('actions', [])


def _matches(op, limit, value):
    if op == 'eq':
        return value == limit
    if op == 'lt':
        return value < limit
    if op == 'gt':
        return value > limit
    if op == 'gte':
        return value >= limit
    if op == 'lte':
        return value <= limit
    raise ValueError('invalid predicate')


def _compatible(one, two):
    if one and two and one[0] == two[0]:
        # Disjoint thresholds on the same sensor are useful for hysteresis.
        _, op, v = one
        _, other, w = two
        if op == 'eq':
            return _matches(other, w, v)
        if other == 'eq':
            return _matches(op, v, w)
        if op.startswith('g') != other.startswith('g'):
            if v == w:
                return op.endswith('e') and other.endswith('e')
            return v < w if op.startswith('g') else w < v
    return True


def _overlap(a, b):
    ba, bb = _datespan(a), _datespan(b)
    if ba and bb:
        if ba[0] >= bb[1] or bb[0] >= ba[1]:
            return False
    elif not any(i < y and x < j for i, j in _windows(a) for x, y in _windows(b)):
        return False
    # A disjoint pair can disprove an AND, but cannot rule out another OR
    # branch. Never compare just the first sensor of an alternative trigger.
    def branches(r):
        checks = [_condition(c) for c in _conditions(r)]
        return [[c] for c in checks] if checks and _logic(r) == 'any' else [checks]
    return any(all(_compatible(x, y) for x in left for y in right)
               for left in branches(a) for right in branches(b))


def _same_output(a, b):
    # Power writes and brightness / color changes can wake or extinguish the
    # same lamp. Different attribute IDs alone do not make them independent.
    if a['target']['did'] != b['target']['did']:
        return False
    if any(r['target'].get('property') in ('curtain.motor-control','curtain.target-position') for r in (a,b)):
        return True
    if (not any(r['target'].get('property','').endswith('.on') for r in (a,b))
            and _prop(a['target']) != _prop(b['target'])
            and a['action'] not in ('on', 'off') and b['action'] not in ('on', 'off')):
        return False
    return True


def _collides(a, b):
    return (a['home'] == b['home'] and
            any(_same_output(x, y) for x in _actions(a) for y in _actions(b))
            and _overlap(a, b))


def _output(a):
    value = {'on': True, 'off': False}.get(a['action'], a['value'])
    # Python considers True == 1. A bool is not an enum setting.
    return _prop(a['target']), isinstance(value, bool), value


def _collision(a, b):
    """Only verified writes of the same value to the same slot may coexist."""
    if a['home'] != b['home'] or not _overlap(a, b):
        return ''
    shared = uncertain = False
    for source, dest in ((a, b), (b, a)):
        for left in _actions(source):
            candidates = [c for c in _actions(dest) if _same_output(left, c)]
            if not candidates:
                continue
            slot, boolean, value = _output(left)
            exact = [c for c in candidates if _prop(c['target']) == slot]
            if len(exact) != 1:
                uncertain = True
                continue
            _, flag, desired = _output(exact[0])
            if boolean != flag:
                uncertain = True
                continue
            if value != desired:
                return 'opposite' if boolean else 'different_value'
            shared = True
    if uncertain:
        return 'uncertain'
    return 'same_value' if shared else ''


def _triggers(r):
    return _conditions(r) if _logic(r) == 'any' else ([r] if r['sensor'] else [])


def _feedback(rule, existing):
    """Check paths back to an actual trigger, never to an AND guard.

    Delay and schedules cannot prove the absence of feedback across devices.
    Use device reachability as a conservative test, not a prediction of a fire.
    """
    sources = {t['sensor']['did'] for t in _triggers(rule)}
    if not sources:
        return False
    links = {}
    for r in existing:
        for t in _triggers(r):
            links.setdefault(t['sensor']['did'], set()).update(a['target']['did'] for a in _actions(r))
    todo = [a['target']['did'] for a in _actions(rule)]
    seen = set()
    while todo:
        device = todo.pop()
        if device in seen:
            continue
        seen.add(device)
        for dest in links.get(device, ()):
            if dest in sources:
                return True
            todo.append(dest)
    return False


_REASONS = {
    'same_value': '已有同向联动，可能重复执行。',
    'opposite': '已有联动会对同一开关做相反操作，请先错开触发条件或时段。',
    'different_value': '已有联动会对同一属性设置不同值，请先调整条件或时段。',
    'feedback_loop': '这些联动可能互相触发，请先解除循环。',
    'duplicate': '已有相同联动，未重复创建。',
    'same_name': '已有同名规则，请先核对。',
    'uncertain': '已有联动可能相互影响，无法确认安全共存，请先核对。',
}


def _classified(out, reason):
    reason = reason if isinstance(reason, str) and reason in _REASONS else 'uncertain'
    if reason == 'same_value' and out['ok']:
        return dict(out, conflict_level='warning', conflict_reason=reason, warning=_REASONS[reason])
    if reason == 'same_value':
        reason = 'uncertain'
    return dict(out, conflict_level='block', conflict_reason=reason)


def _block(reason, item=None):
    if not isinstance(reason, str) or reason not in _REASONS or reason == 'same_value':
        reason = 'uncertain'
    return _classified(_reply(False, 'conflict', _REASONS[reason], item), reason)


def _signature(r):
    # Conjunctive scenes have one actual trigger followed by state guards.
    # Sorting the trigger together with the guards would change their meaning.
    extra = r.get('native_extra', {})
    logic = _logic(r)
    first = _condition(r)
    rest = [_condition(c) for c in extra.get('conditions', [])]
    if logic == 'any' and first:
        rest.append(first)
        first = None
    return (r['home'], _once(r), r['at'], sorted(_windows(r)),
            logic, first, sorted(rest, key=repr),
            tuple(_output(a) for a in _actions(r)))


def _summary(r):
    def label(dev):
        return ' '.join(s for s in (dev.get('room'), dev['name']) if s)

    def condition(c):
        s = c['sensor']
        key = s['property']
        if key == 'event.motion':
            return label(s) + ' 检测到有人移动'
        if key.startswith('event.'):
            return f"{label(s)} 触发 {key}"
        operator = {'lt':'<', 'gt':'>', 'eq':'=', 'lte':'≤', 'gte':'≥'}[c['operator']]
        unit = {'temperature':'℃', 'relative-humidity':'%', 'humidity':'%',
                'illumination':' lux', 'illuminance':' lux'}.get(key.split('.')[-1], '')
        return f"{label(s)} {key} {operator} {c['threshold']:g}{unit}"

    def action(a):
        t = a['target']
        if a['action'] == 'property':
            unit = {'celsius':'℃','percentage':'%', 'none':''}.get(t.get('unit'),t.get('unit',''))
            value = a['value']
            # Motor control enums vary by model. Only show a meaning that
            # the resolver actually mapped from this model's own value list.
            if t['property'] == 'curtain.motor-control' and t.get('value_label'):
                return f"{label(t)} {t['value_label']}（{value}）"
            if t['property'].endswith('.on') and isinstance(value, bool):
                return label(t) + (' 打开' if value else ' 关闭')
            return f"{label(t)} {t['property']} = {value}{unit}"
        name = {'on':'打开', 'off':'关闭', 'brightness':f"亮度调到 {a['value']}%",
                'color_temperature':f"色温调到 {a['value']} K"}[a['action']]
        return f"{label(t)} {name}"

    days = sorted(set(r['weekdays']))
    when = '每天' if len(days) == 7 else '周' + '、'.join('一二三四五六日'[d] for d in days)
    if _once(r):
        when = _once(r) + ' 仅一次'
    if r['at']:
        when += ' ' + r['at']
    elif r['start']:
        when += f" {r['start']}–{r['end']}"
    tests = [condition(c) for c in _conditions(r)]
    if tests:
        if _logic(r) == 'any':
            when += ' ' + ' 或 '.join(tests)
            if 'native_extra' in r:
                when += '（任一项均可触发）'
        elif 'native_extra' in r and (len(tests) > 1 or r['at']):
            when += ' 定时触发' if r['at'] else ' 当 ' + tests.pop(0) + ' 时触发'
            when += '，当时还须满足 ' + ' 且 '.join(tests) + '（附加条件不会单独触发）'
        else:
            when += ' ' + ' 且 '.join(tests)
    return when + ' → ' + '，再'.join(action(a) for a in _actions(r))


def _public(item):
    rule = json.loads(item['body'])
    result = dict(rid=item['rid'], name=rule['name'], route=item['route'],
                  state=item['state'], summary=_summary(rule))
    if 'mode' in rule:
        result['mode'] = rule['mode']
    if 'native_extra' in rule:
        result.update(once_date=_once(rule) or None, logic=_logic(rule),
                      condition_count=len(_conditions(rule)), action_count=len(_actions(rule)))
    if item['receipt']:
        result['last_result'] = item['receipt']
    return result


def _reply(ok, status, note, item=None):
    out = dict(ok=ok, status=status, note=note)
    if item is not None:
        out['rule'] = _public(item)
    return out


def _call(fn, *args):
    # Do not expose upstream response bodies, IDs, credentials or tracebacks.
    try:
        result = fn(*args)
        if isinstance(result, dict) and isinstance(result.get('status'), str):
            return result
    except Exception:
        pass
    return {'status': 'unknown'}


def _found(result, expected=''):
    key = result.get('native_id')
    return (result['status'] == 'found' and isinstance(key, str) and bool(key)
            and (not expected or key == expected) and type(result.get('enabled')) is bool)


class Engine:
    def __init__(self, path, backend, clock=_now):
        self.path = path
        self.backend = backend
        self.clock = clock
        fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
                raise PermissionError('invalid automation database')
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        with closing(self._open()) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS rules (
                rid TEXT PRIMARY KEY, name TEXT UNIQUE NOT NULL, body TEXT NOT NULL,
                route TEXT NOT NULL, state TEXT NOT NULL, native TEXT NOT NULL DEFAULT '',
                sample INTEGER, sampled INTEGER, checked INTEGER, receipt TEXT DEFAULT '')""")

    def _open(self):
        db = sqlite3.connect(self.path, isolation_level=None)
        db.row_factory = sqlite3.Row
        return db

    @staticmethod
    def _get(db, rid):
        return db.execute('SELECT * FROM rules WHERE rid=?', (rid,)).fetchone()

    def run(self, op, rule=None, rid=''):
        warnings = []
        with closing(self._open()) as db:
            if op == 'list':
                return dict(ok=True, status='listed', note='以下为登记记录，当前米家状态请按短码核对。', rules=[
                    _public(x) for x in db.execute('SELECT * FROM rules ORDER BY rowid')])
            if op in ('preview', 'create') and rule:
                out = self._plan(db, op, rule, warnings)
                return _classified(out, 'same_value') if warnings and out['ok'] and out['status'] != 'duplicate' else out
            if op not in ('check', 'pause', 'resume', 'delete') or not rid:
                return _reply(False, 'invalid', '请指定操作和规则短码。')
            item = self._get(db, rid)
            if not item:
                return _reply(False, 'not_found', '没有这个短码对应的规则。')
            if op == 'delete':
                return self._delete(db, item)
            out = self._manage(db, item, op, warnings)
            return _classified(out, 'same_value') if warnings and out['ok'] and out['status'] == 'resumed' else out

    @staticmethod
    def _observed(result, native):
        if native and _found(result, native):
            return 'active' if result['enabled'] else 'paused'
        if native and result['status'] in ('missing', 'conflict', 'unavailable'):
            return result['status']
        return 'unknown'

    def _duplicate(self, db, old, requested, persist):
        if old['route'] != 'native':
            return _reply(False, 'duplicate', '已有旧版任务，请按短码核对，未新建。', old)
        if old['state'] in ('pending', 'delete_pending'):
            return _reply(False, old['state'], NOTES[old['state']], old)
        # Always verify against the original binding and original name, even
        # if a second request is phrased differently or uses another title.
        rule = json.loads(old['body'])
        rid, native = old['rid'], old['native']
        result = _call(self.backend.probe, rule, rid, native) if native else {'status':'unknown'}
        state = self._observed(result, native)
        if persist:
            db.execute('UPDATE rules SET state=? WHERE rid=?', (state, rid))
        view = dict(old, state=state)
        if state not in ('paused', 'active'):
            return _reply(False, state, NOTES[state], view)
        ok = state == 'active' and requested.get('mode') != 'native_disabled'
        note = '已核对同一条米家规则，当前' + ('启用' if state == 'active' else '停用') + '。未重复创建或切换。'
        return _reply(ok, 'duplicate', note, view)

    def _blocker(self, db, r, warnings, exclude='', persist=False):
        signature = _signature(r)
        existing = []
        blocked = None
        for old in db.execute("SELECT * FROM rules WHERE rid<>? AND state<>'rejected'", (exclude,)):
            other = json.loads(old['body'])
            if signature == _signature(other):
                return _classified(self._duplicate(db, old, r, persist), 'duplicate')
            if old['state'] in END_STATES:
                continue
            if old['name'] == r['name']:
                return _block('same_name', old)
            if old['state'] == 'paused' or other['home'] != r['home']:
                continue
            existing.append(other)
            reason = _collision(r, other)
            if reason == 'same_value':
                # Legacy runners suspend themselves on *any* collision.
                # Adding an overlapping rule must not silently stop them.
                if old['route'] == 'native' and old['state'] == 'active':
                    warnings.append(reason)
                else:
                    blocked = _block('uncertain', old)
            elif reason:
                blocked = _block(reason, old)
        if _feedback(r, existing):
            return _block('feedback_loop')
        return blocked

    def _plan(self, db, op, r, warnings):
        mode = r.get('mode','native_only')
        disabled = mode == 'native_disabled'
        if mode not in ('auto','native_only','native_disabled'):
            return _reply(False,'invalid','执行模式无效。')
        body = json.dumps(r, ensure_ascii=False, allow_nan=False)
        preview = dict(rid='', body=body, route='undecided', state='preview', receipt='')
        span = _datespan(r)
        if span and self.clock() >= span[0 if r['at'] else 1]:
            return _reply(False, 'expired', '指定的时间已经过去，未创建。', preview)
        blocked = self._blocker(db, r, warnings, persist=op == 'create')
        if blocked:
            return blocked
        rid = secrets.token_hex(4)
        while self._get(db, rid):
            rid = secrets.token_hex(4)
        probe = _call(self.backend.probe, r, rid)
        status = probe['status']
        if status == 'conflict':
            return _block(probe.get('conflict_reason'), preview)
        if probe.get('possibleOverlap') is True:
            warnings.append('same_value')
        if status != 'ready':
            status = status if status in ('conflict', 'unavailable', 'unsupported') else 'unknown'
            return _reply(False, status, NOTES[status], preview)
        preview['route'] = 'native'
        if op == 'preview':
            return _reply(True, 'preview', '仅写入米家，回读后保持停用。' if disabled else
                          '仅在米家创建和启用，以提交后的回读结果为准。', preview)

        # Keep finished legacy receipts, freeing their unique name index.
        db.execute("""UPDATE rules SET name=char(1)||'closed-'||rid WHERE name=?
                      AND state IN ('completed','expired','spent','skipped')""", (r['name'],))
        db.execute('INSERT INTO rules(rid,name,body,route,state) VALUES(?,?,?,?,?)',
                   (rid, r['name'], body, 'native', 'pending'))
        result = _call(self.backend.create, r, rid)
        if result.get('possibleOverlap') is True:
            warnings.append('same_value')
        if _found(result):
            native = result['native_id']
            db.execute('UPDATE rules SET native=? WHERE rid=?', (native, rid))
            if disabled:
                if result['enabled']:
                    return self._pending(db,rid,'conflict')
                db.execute("UPDATE rules SET state='paused' WHERE rid=?", (rid,))
                return _reply(True,'created','米家已回读确认。规则已保存并保持停用，服务器不执行。',
                              self._get(db,rid))
            if not result['enabled']:
                return self._switch(db, r, rid, native, True, 'created')
            return self._set(db, rid, 'active', 'created')
        # Require both a matching durable refusal and another full inventory.
        # After a write, "unsupported" or a timeout alone proves nothing.
        if (result['status'] == 'rejected' and self._rejection(r, rid) and
                _call(self.backend.probe, r, rid)['status'] in ('ready', 'unsupported')):
            return self._reject(db, rid)
        return self._pending(db, rid, result['status'])

    def _reject(self, db, rid):
        # Free the name index. The audit record retains the original name.
        db.execute("UPDATE rules SET state='rejected',name=?,receipt='rejected' WHERE rid=?",
                   ('\x01rejected-' + rid, rid))
        return _reply(False, 'rejected', NOTES['rejected'], self._get(db, rid))

    def _rejection(self, rule, rid):
        try:
            return self.backend.rejected(rule, rid) is True
        except Exception:
            return False

    def _pending(self, db, rid, reason=''):
        message = NOTES['pending']
        if reason in ('conflict','unavailable','unknown'):
            message += {'conflict':'复查发现规则冲突或内容不符。','unavailable':'复查时米家授权不可用。',
                        'unknown':'复查未获得完整结果。'}[reason]
        return _reply(False, 'pending', message, self._get(db, rid))

    def _set(self, db, rid, state, status):
        db.execute('UPDATE rules SET state=? WHERE rid=?', (state, rid))
        return _reply(True, status, '规则已启用。' if state == 'active' else '规则已暂停。',
                      self._get(db, rid))

    def _switch(self, db, rule, rid, native, enabled, status):
        db.execute("UPDATE rules SET state='pending' WHERE rid=?", (rid,))
        result = _call(self.backend.switch, rule, rid, native, enabled)
        if not _found(result, native) or result['enabled'] != enabled:
            out = self._pending(db, rid, result['status'])
            return _classified(out, result.get('conflict_reason')) if result['status'] == 'conflict' else out
        out = self._set(db, rid, 'active' if enabled else 'paused', status)
        return _classified(out, 'same_value') if result.get('possibleOverlap') is True else out

    def _delete(self, db, item):
        rid, native = item['rid'], item['native']
        if item['state'] in ('pending', 'delete_pending'):
            return _reply(False, item['state'], NOTES[item['state']], item)
        if item['route'] != 'native' or not native or item['state'] not in ('active', 'paused'):
            return _reply(False, 'unverified', '不能确认要删除的米家规则，请先用原短码核对。', item)
        remove = getattr(self.backend, 'delete', None)
        if not callable(remove):
            return _reply(False, 'unavailable', '当前接口不提供原生删除，未改动规则。', item)
        rule = json.loads(item['body'])
        result = _call(self.backend.probe, rule, rid, native)
        state = self._observed(result, native)
        if state not in ('active', 'paused'):
            db.execute('UPDATE rules SET state=? WHERE rid=?', (state, rid))
            return _reply(False, state, NOTES[state], self._get(db, rid))
        if state != item['state']:
            db.execute('UPDATE rules SET state=? WHERE rid=?', (state, rid))
            return _reply(False, 'conflict', '米家启用状态已变化，未删除。', self._get(db, rid))
        # Commit before the one external request. Even a crash at the remote
        # boundary must leave a durable barrier against repeating the delete.
        claimed = db.execute("""UPDATE rules SET state='delete_pending'
                                WHERE rid=? AND native=? AND route='native' AND state=?""",
                             (rid, native, state))
        if claimed.rowcount != 1:
            return _reply(False, 'conflict', '登记状态已变化，未删除。')
        if _call(remove, rule, rid, native) != {'status': 'deleted'}:
            return _reply(False, 'delete_pending', NOTES['delete_pending'], self._get(db, rid))
        db.execute("DELETE FROM rules WHERE rid=? AND native=? AND state='delete_pending'", (rid, native))
        return _reply(True, 'deleted', '米家已确认删除该规则。', dict(item, state='deleted'))

    def _manage(self, db, item, op, warnings):
        rid, native = item['rid'], item['native']
        rule = json.loads(item['body'])
        if item['state'] == 'delete_pending' and op != 'check':
            return _reply(False, 'delete_pending', NOTES['delete_pending'], item)
        if item['state'] == 'rejected':
            return _reply(False, 'rejected', NOTES['rejected'], item)
        if item['route'] == 'local' and op == 'pause':
            db.execute("UPDATE rules SET state='paused',sample=NULL WHERE rid=?", (rid,))
            return _reply(True, 'paused', '服务器执行已暂停。', self._get(db, rid))

        if op == 'resume':
            blocked = self._blocker(db, rule, warnings, exclude=rid)
            if blocked:
                return blocked
        result = _call(self.backend.probe, rule, rid, native)
        status = result['status']
        if item['route'] == 'local':
            if status not in ('unsupported', 'ready'):
                if item['state'] in ('active', 'waiting'):
                    self._hold(db, rid, status)
                status = status if status in ('conflict', 'unavailable') else 'unknown'
                return _reply(False, status, NOTES[status], self._get(db, rid))
            if op == 'resume' and item['state'] != 'active':
                db.execute("UPDATE rules SET state='active',sample=NULL,checked=NULL WHERE rid=?", (rid,))
            return _reply(True, 'checked' if op == 'check' else 'resumed',
                          '已核对米家状态，未重复创建。', self._get(db, rid))

        if not _found(result, native) or (not native and item['state'] != 'pending'):
            if status == 'missing' and native:
                db.execute("UPDATE rules SET state='missing' WHERE rid=?", (rid,))
                return _reply(False, 'missing', NOTES['missing'], self._get(db, rid))
            if item['state'] == 'pending':
                if not native and status in ('ready','unsupported') and self._rejection(rule, rid):
                    return self._reject(db,rid)
                return self._pending(db, rid, status)
            if item['state'] == 'delete_pending':
                return _reply(False, 'delete_pending', NOTES['delete_pending'], item)
            status = self._observed(result, native)
            db.execute('UPDATE rules SET state=? WHERE rid=?', (status, rid))
            return _reply(False, status, NOTES[status], self._get(db, rid))

        # Never create while reconciling a timeout. Bind only to our own scene.
        native = native or result['native_id']
        state = 'active' if result['enabled'] else 'paused'
        db.execute('UPDATE rules SET state=?,native=? WHERE rid=?', (state, native, rid))
        if op == 'check' or item['state'] == 'pending':
            return _reply(op == 'check', 'checked', '已核对米家当前状态，未执行写入。',
                          self._get(db, rid))
        desired = op == 'resume'
        status = 'resumed' if desired else 'paused'
        if desired == result['enabled']:
            return _reply(True, status, '米家已处于目标状态。', self._get(db, rid))
        return self._switch(db, rule, rid, native, desired, status)

    @staticmethod
    def _hold(db, rid, status, stamp=None):
        # Never auto-resume a collision. Recheck transient failures on the
        # next tick, without treating the gap as an observed sensor edge.
        state = 'waiting' if status in ('unknown', 'unavailable') else 'blocked'
        db.execute("""UPDATE rules SET state=?,sample=NULL,checked=NULL,
                      sampled=COALESCE(?,sampled) WHERE rid=?""", (state, stamp, rid))

    def tick(self, now):
        """Called once per Shanghai minute. No timer catch-up or event replay."""
        if now.utcoffset() != timedelta(hours=8):
            raise ValueError('expected Shanghai time')
        minute = now.weekday() * DAY + now.hour * 60 + now.minute
        stamp = int(now.timestamp() // 60)
        fired = failed = 0
        readings = {}
        with closing(self._open()) as db:
            rows = db.execute("SELECT * FROM rules WHERE state NOT IN ('paused','rejected')").fetchall()
            items = [x for x in rows if x['route'] == 'local' and x['state'] in ('active', 'waiting')]
            current = {x['rid']: json.loads(x['body']) for x in rows}
            for item in items:
                rid = item['rid']
                last = item['sampled']
                if last is not None and last >= stamp:
                    continue
                r = current[rid]
                if ('native_extra' in r or r.get('mode', 'auto') != 'auto' or
                        (r.get('sensor') or {}).get('property', '').startswith('event.') or
                        (r['action'] == 'property' and not r['target'].get('readable'))):
                    self._hold(db,rid,'conflict',stamp)
                    failed += 1
                    continue
                due = any(left <= minute < right for left, right in _windows(r))
                if not due and item['state'] != 'waiting':
                    continue
                # Check the snapshot, so legacy conflicts suppress BOTH rows,
                # even if the first has already been suspended in this pass.
                if any(k != rid and _collides(r, other) for k, other in current.items()):
                    self._hold(db, rid, 'conflict', stamp)
                    failed += 1
                    continue
                fresh = item['checked'] is None or stamp - item['checked'] >= RECHECK
                if fresh:
                    status = _call(self.backend.probe, r, rid)['status']
                    if status not in ('ready', 'unsupported'):
                        self._hold(db, rid, status, stamp)
                        failed += 1
                        continue
                    db.execute("UPDATE rules SET checked=?,state='active' WHERE rid=?", (stamp, rid))
                if not due:
                    continue

                sample = None
                fire = bool(r['at'])
                if r['sensor']:
                    try:
                        # One observed value per sensor and minute, even for
                        # opposite predicates such as temperature >30 / <20.
                        source = _prop(r['sensor'])
                        if source not in readings:
                            readings[source] = None
                            readings[source] = self.backend.read(r)
                        value = readings[source]
                        if not isinstance(value, (bool, int, float)) or not math.isfinite(value):
                            raise ValueError('unavailable')
                        sample = _matches(r['operator'], r['threshold'], value)
                    except Exception:
                        # Unknown readings break the edge. Re-establish a baseline first.
                        failed += 1
                    fire = sample is True and item['sample'] == 0 and last == stamp - 1

                if fire and not fresh:
                    # A phone edit since the last periodic check must not
                    # make a local sensor edge run alongside a new App rule.
                    status = _call(self.backend.probe, r, rid)['status']
                    if status not in ('ready', 'unsupported'):
                        self._hold(db, rid, status, stamp)
                        failed += 1
                        continue
                    db.execute('UPDATE rules SET checked=? WHERE rid=?', (stamp, rid))

                db.execute("""UPDATE rules SET sampled=?,sample=?,
                              receipt=CASE WHEN ? THEN 'pending' ELSE receipt END WHERE rid=?""",
                           (stamp, sample, fire, rid))
                if fire:
                    try:
                        success = self.backend.fire(r) is True
                    except Exception:
                        success = False
                    db.execute("UPDATE rules SET receipt=? WHERE rid=?",
                               ('confirmed' if success else 'unconfirmed', rid))
                    if success:
                        fired += 1
                    else:
                        failed += 1
        return dict(ok=failed == 0, fired=fired, failed=failed)
