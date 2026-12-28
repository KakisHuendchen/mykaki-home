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
from datetime import timedelta


DAY = 1440
WEEK = 7 * DAY
RECHECK = 15  # minutes
NOTES = {
    'conflict': '检测到米家里已有重叠或同名规则，未另建或改动。',
    'unknown': '无法确认米家状态，暂不执行。请稍后核对。',
    'unavailable': '米家场景授权未就绪，无法核对已有自动化。暂不执行。',
    'pending': '米家写入结果待核对。请用短码检查，不会自动重试或改在服务器运行。',
    'missing': '未找到已绑定的米家自动化，未自动重建或改在服务器运行。',
    'rejected': '米家拒绝了这次创建（-401300002），已核对无对应规则。旧请求不会执行。只有主人重新提出要求才可新建。',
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
    for day in rule['weekdays']:
        left, right = day * DAY + start, day * DAY + end
        yield left, min(WEEK, right)
        if right > WEEK:
            yield 0, right - WEEK


def _prop(device):
    if device.get('property','').startswith('event.'):
        return device['did'], device['property'], None
    return device['did'], device['siid'], device['piid']


def _condition(rule):
    if not rule['sensor']:
        return None
    return _prop(rule['sensor']), rule['operator'], rule['threshold']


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


def _overlap(a, b):
    if not any(i < y and x < j for i, j in _windows(a) for x, y in _windows(b)):
        return False
    one, two = _condition(a), _condition(b)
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


def _collides(a, b):
    # Power writes and brightness / color changes can wake or extinguish the
    # same lamp. Different attribute IDs alone do not make them independent.
    if a['target']['did'] != b['target']['did']:
        return False
    if (not any(r['target'].get('property','').endswith('.on') for r in (a,b))
            and _prop(a['target']) != _prop(b['target'])
            and a['action'] not in ('on', 'off') and b['action'] not in ('on', 'off')):
        return False
    return _overlap(a, b)


def _signature(r):
    return (r['home'], _prop(r['target']), r['action'], r['value'],
            _condition(r), sorted(_windows(r)))


def _summary(r):
    def label(dev):
        return ' '.join(s for s in (dev.get('room'), dev['name']) if s)

    days = sorted(set(r['weekdays']))
    when = '每天' if len(days) == 7 else '周' + '、'.join('一二三四五六日'[d] for d in days)
    if r['sensor']:
        s = r['sensor']
        symbol = {'lt': '<', 'gt': '>', 'eq': '=', 'lte':'≤', 'gte':'≥'}[r['operator']]
        if r['start']:
            when += f" {r['start']}–{r['end']}"
        if s['property'] == 'event.motion':
            when += f" {label(s)} 检测到有人移动"
        elif s['property'].startswith('event.'):
            when += f" {label(s)} 触发 {s['property']}"
        else:
            when += f" {label(s)} {s['property']} {symbol} {r['threshold']:g}"
    else:
        when += ' ' + r['at']
    if r['action'] == 'property':
        t = r['target']
        unit = {'celsius':'℃','percentage':'%', 'none':''}.get(t['unit'],t['unit'])
        return f"{when} → {label(t)} {t['property']} = {r['value']}{unit}"
    action = {'on': '打开', 'off': '关闭', 'brightness': f"亮度调到 {r['value']}%",
              'color_temperature': f"色温调到 {r['value']} K"}[r['action']]
    return f"{when} → {label(r['target'])} {action}"


def _public(item):
    rule = json.loads(item['body'])
    result = dict(rid=item['rid'], name=rule['name'], route=item['route'],
                  state=item['state'], summary=_summary(rule))
    if 'mode' in rule:
        result['mode'] = rule['mode']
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
    def __init__(self, path, backend):
        self.path = path
        self.backend = backend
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
        with closing(self._open()) as db:
            if op == 'list':
                return dict(ok=True, status='listed', rules=[
                    _public(x) for x in db.execute('SELECT * FROM rules ORDER BY rowid')])
            if op in ('preview', 'create') and rule:
                return self._plan(db, op, rule)
            if op not in ('check', 'pause', 'resume') or not rid:
                return _reply(False, 'invalid', '请指定操作和规则短码。')
            item = self._get(db, rid)
            if not item:
                return _reply(False, 'not_found', '没有这个短码对应的规则。')
            return self._manage(db, item, op)

    def _blocker(self, db, r, exclude=''):
        signature = _signature(r)
        for old in db.execute("SELECT * FROM rules WHERE rid<>? AND state<>'rejected'", (exclude,)):
            other = json.loads(old['body'])
            if signature == _signature(other):
                acceptable = old['state'] == 'active' and (r.get('mode','auto') == 'auto' or
                    (r.get('mode') == 'native_only' and old['route'] == 'native'))
                return _reply(acceptable, 'duplicate', '此规则已登记，未重复创建。', old)
            if old['name'] == r['name']:
                return _reply(False, 'conflict', '已有同名规则，请先核对。', old)
            if old['state'] != 'paused' and _collides(r, other):
                return _reply(False, 'conflict', '另一条规则可能同时操作这台设备，请先核对。', old)
        return None

    def _plan(self, db, op, r):
        mode = r.get('mode','auto')
        strict = (mode != 'auto' or (r.get('sensor') or {}).get('property','').startswith('event.')
                  or (r['action'] == 'property' and not r['target'].get('readable')))
        disabled = mode == 'native_disabled'
        if mode not in ('auto','native_only','native_disabled'):
            return _reply(False,'invalid','执行模式无效。')
        blocked = self._blocker(db, r)
        if blocked:
            return blocked
        rid = secrets.token_hex(4)
        while self._get(db, rid):
            rid = secrets.token_hex(4)
        body = json.dumps(r, ensure_ascii=False, allow_nan=False)
        status = _call(self.backend.probe, r, rid)['status']
        safe = status in ('ready', 'unsupported')
        route = ('native' if status == 'ready' else 'local') if safe else 'undecided'
        preview = dict(rid='', body=body, route=route, state='preview', receipt='')
        if strict and status == 'unsupported':
            preview['route'] = 'undecided'
            return _reply(False,'unsupported','米家缺少对应能力。未创建，未转到部署主机。',preview)
        if not safe:
            status = status if status in ('conflict', 'unavailable') else 'unknown'
            return _reply(False, status, NOTES[status], preview)
        if op == 'preview':
            if strict:
                return _reply(True,'preview','仅写入米家，回读后保持停用，禁止服务器接手。' if disabled else
                              '仅在米家创建和启用，禁止服务器接手。',preview)
            return _reply(True, 'preview', '米家提供对应动作，是否接受创建要以提交后回读为准。' if route == 'native' else
                          '米家不支持这条规则，预计由服务器每分钟检查。', preview)

        db.execute('INSERT INTO rules(rid,name,body,route,state) VALUES(?,?,?,?,?)',
                   (rid, r['name'], body, route, 'pending'))
        note = '米家不支持此规则，已由服务器每分钟检查。'
        if route == 'native':
            result = _call(self.backend.create, r, rid)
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
            if result['status'] == 'rejected':
                # Only during the original create. Require a matching durable
                # refusal AND a new full inventory. A later check never runs it.
                if (not self._rejection(r, rid) or
                        _call(self.backend.probe, r, rid)['status'] not in ('ready', 'unsupported')):
                    return self._pending(db, rid)
                if strict:
                    return self._reject(db,rid)
                note = '米家拒绝创建（-401300002），已重新核对无对应规则。仅由部署主机每分钟检查，米家里没有这条规则。'
            else:
                # Unsupported is conclusive only during the read-only probe.
                # After a write attempt require an explicit refusal and proof.
                return self._pending(db, rid)
        if strict:
            return self._pending(db,rid)
        # Only an explicit rejection *without a write* can reach this fallback.
        db.execute("UPDATE rules SET route='local',state='active' WHERE rid=?", (rid,))
        return _reply(True, 'created', note, self._get(db, rid))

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
            return self._pending(db, rid)
        return self._set(db, rid, 'active' if enabled else 'paused', status)

    def _manage(self, db, item, op):
        rid, native = item['rid'], item['native']
        rule = json.loads(item['body'])
        if item['state'] == 'rejected':
            return _reply(False, 'rejected', NOTES['rejected'], item)
        if item['route'] == 'local' and op == 'pause':
            db.execute("UPDATE rules SET state='paused',sample=NULL WHERE rid=?", (rid,))
            return _reply(True, 'paused', '服务器执行已暂停。', self._get(db, rid))

        if op == 'resume':
            blocked = self._blocker(db, rule, exclude=rid)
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
            if (op == 'resume' and item['state'] != 'active') or item['state'] == 'waiting':
                db.execute("UPDATE rules SET state='active',sample=NULL,checked=NULL WHERE rid=?", (rid,))
            return _reply(True, 'checked' if op == 'check' else 'resumed',
                          '已核对米家状态，未重复创建。', self._get(db, rid))

        if not _found(result, native):
            if status == 'missing' and native:
                db.execute("UPDATE rules SET state='missing' WHERE rid=?", (rid,))
                return _reply(False, 'missing', NOTES['missing'], self._get(db, rid))
            if item['state'] == 'pending':
                if not native and status in ('ready','unsupported') and self._rejection(rule, rid):
                    return self._reject(db,rid)
                return self._pending(db, rid, status)
            status = status if status in ('conflict', 'unavailable') else 'unknown'
            return _reply(False, status, NOTES[status], item)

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
                if (r.get('mode', 'auto') != 'auto' or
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
