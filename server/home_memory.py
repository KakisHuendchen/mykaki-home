"""Private household preferences and scene hints. Called under worker.exclusive().

The account, home, and SDK inventory must come from the authenticated runtime.
No readings, activity, authorization, executable actions, or rule edits here.
"""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import tempfile
import unicodedata


_KINDS = ('cold_below', 'device', 'scene')
_ROLES = ('desk', 'door', 'window', 'bed', 'entrance', 'presence', 'temperature',
          'light', 'curtain', 'ac')
_EVENTS = ('event.motion', 'event.open', 'event.close', 'event.click',
           'event.double_click', 'event.long_click_press', 'event.cook_finish')
_STATES = ('motion-state', 'motion-detected', 'presence-state', 'occupancy-state',
           'contact', 'contact-state', 'door-state', 'window-state', 'open')
_MEASURES = ('temperature', 'relative-humidity', 'humidity', 'illumination',
             'illuminance', 'no-motion-duration', 'electric-power', 'power')
_MAX_BYTES = 131072
_BAD_FILE = '家庭记忆文件或权限异常，未覆盖文件。请检查独立数据目录。'


class _Invalid(ValueError):
    pass


def _require(test, message='家庭记忆参数无效。'):
    if not test:
        raise _Invalid(message)


def _text(s):
    return (type(s) is str and 0 < len(s) <= 100 and s.strip() == s and
            all(unicodedata.category(c) not in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in s))


def _identifier(s):
    if type(s) is int and s > 0:
        s = str(s)
    _require(_text(s) and s not in ('0', 'None', 'null', 'undefined'), '无法核实账号、家庭或设备标识。')
    return s


def _digest(*fields):
    return hashlib.sha256(json.dumps(fields, sort_keys=True, ensure_ascii=False,
                                     separators=(',', ':')).encode()).hexdigest()


def _label(s):
    return _text(s) and bool(re.fullmatch(r'[\w· ()（）-]{1,24}', s))


def _number(v):
    return type(v) in (int, float) and -1_000_000 <= v <= 1_000_000 and math.isfinite(v)


def _validate_key(kind, room, key):
    _require(kind in _KINDS and _text(room), '请指定记忆类型和房间。')
    _require({'cold_below': key == '', 'device': _text(key), 'scene': _label(key)}[kind],
             '温度偏好无需名称，设备用米家原全名，场景用简短名称。')


def _validate_value(kind, value):
    if kind == 'cold_below':
        _require(_number(value) and -50 <= value <= 60, '请提供有效的室温阈值，单位为摄氏度。')
        return
    _require(type(value) is dict)
    if kind == 'device':
        _require(value and not value.keys() - {'alias', 'role'} and
                 ('alias' not in value or _label(value['alias'])) and
                 ('role' not in value or value['role'] in _ROLES), '请提供简短别名或支持的设备用途。')
        return
    _require(value.keys() == {'signals', 'logic'} and value['logic'] in ('all', 'any') and
             type(value['signals']) is list and 1 <= len(value['signals']) <= 6,
             '场景需要一至六项同屋信号及 all 或 any 逻辑。')
    seen = set()
    for signal in value['signals']:
        _require(type(signal) is dict and not signal.keys() - {'query', 'property', 'operator', 'threshold'}
                 and _text(signal.get('query')) and _text(signal.get('property')))
        prop = signal['property']
        op, limit = signal.get('operator', 'eq'), signal.get('threshold', 1)
        _require(op in ('eq', 'lt', 'gt', 'lte', 'gte') and _number(limit))
        _require((prop in _EVENTS and op == 'eq' and limit == 1) or
                 (prop in _STATES and op == 'eq' and limit in (0, 1)) or
                 (prop in _MEASURES and 'threshold' in signal), '场景信号或比较条件不受支持。')
        marker = (signal['query'], prop)
        _require(marker not in seen, '同一信号不能重复计入。')
        seen.add(marker)


def _binding(item, devices, records):
    """Seal the mapping, not the current sensor value. Offline is not absence."""
    room = item['room']
    local = [d for d in devices if d.room_name == room]
    room_ids = {_identifier(d.room_id) for d in local}
    _require(len(room_ids) == 1, '房间不存在或重名，请先核实。')
    refs = []
    if item['kind'] == 'device':
        refs = [item['key']]
        alias = item['value'].get('alias')
        if alias:
            _require(not any(d.name != refs[0] and alias in (d.name, getattr(d, 'alias', None))
                             for d in local) and
                     not any(r['kind'] == 'device' and r['room'] == room and r['key'] != refs[0]
                             and r['value'].get('alias') == alias for r in records),
                     '这个别名与同屋另一台设备重名。')
    if item['kind'] == 'scene':
        refs = [s['query'] for s in item['value']['signals']]
    pins = []
    for ref in refs:
        matches = [d for d in local if d.name == ref]
        _require(len(matches) == 1, '房间内未找到唯一的设备原全名。')
        d = matches[0]
        role = None
        if item['kind'] == 'scene':
            note = next((r for r in records
                         if r['kind'] == 'device' and r['room'] == room and r['key'] == ref), None)
            if note:
                _require(_binding(note, devices, records) == note['binding'], '请先重新确认这台设备的用途。')
                role = note['value'].get('role')
        pins.append((_identifier(d.did), _identifier(d.model), role))
    return _digest(room_ids.pop(), pins)


def _private(info, directory=False):
    valid = stat.S_ISDIR(info.st_mode) if directory else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_size <= _MAX_BYTES)
    _require(valid and info.st_uid == os.geteuid() and not info.st_mode & 0o077, _BAD_FILE)


def _read(path, scope):
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return []
    with os.fdopen(fd, 'rb') as f:
        _private(os.fstat(fd))
        blob = f.read(_MAX_BYTES + 1)
    _require(len(blob) <= _MAX_BYTES, _BAD_FILE)
    data = json.loads(blob)
    _require(type(data) is dict and data.keys() == {'scope', 'version', 'items'}
             and data['scope'] == scope and data['version'] == 1
             and type(data['items']) is list and len(data['items']) <= 128, _BAD_FILE)
    seen = set()
    for item in data['items']:
        _require(type(item) is dict and item.keys() == {'kind', 'key', 'room', 'value', 'binding'}
                 and type(item['binding']) is str and re.fullmatch('[a-f0-9]{64}', item['binding']), _BAD_FILE)
        _validate_key(item['kind'], item['room'], item['key'])
        _validate_value(item['kind'], item['value'])
        ref = (item['room'], item['kind'], item['key'])
        _require(ref not in seen, _BAD_FILE)
        seen.add(ref)
    return data['items']


def _write(path, scope, records):
    data = json.dumps(dict(version=1, scope=scope, items=records),
                      ensure_ascii=False, allow_nan=False).encode()
    _require(len(records) <= 128 and len(data) <= _MAX_BYTES, '家庭记忆已满，请先删除不用的条目。')
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.home-memory-')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _item_view(item, devices, records):
    view = {k: item[k] for k in ('room', 'kind', 'key', 'value')}
    try:
        view['valid'] = _binding(item, devices, records) == item['binding']
    except _Invalid:
        view['valid'] = False
    if not view['valid']:
        view['reason'] = '房间、设备或用途关联已变化或不唯一，请重新确认，旧规则未修改。'
    return view


def handle(root, account_id, home_id, devices, params):
    """Return hints only. 'valid' verifies references, never capability, identity or consent."""
    try:
        root = Path(root)
        _require(root.is_absolute() and not root.is_symlink(), _BAD_FILE)
        _private(root.lstat(), directory=True)
        home_id = _identifier(home_id)
        scope = _digest(_identifier(account_id), home_id)
        devices = [d for d in devices if str(d.home_id) == home_id]
        _require(devices, '无法核实当前家庭。')
        path = root / f'home-memory-{scope}.json'
        _require(type(params) is dict and not params.keys() -
                 {'operation', 'room', 'kind', 'key', 'value', 'confirmed'})
        op, room = params.get('operation', 'list'), params.get('room', '')
        kind, key = params.get('kind', ''), params.get('key', '')
        confirmed, value = params.get('confirmed', False), params.get('value')
        _require(op in ('list', 'save', 'delete') and type(confirmed) is bool)
        records = _read(path, scope)
        if op == 'list':
            _require((room == '' or _text(room)) and (kind == '' or kind in _KINDS)
                     and key == '' and value is None and not confirmed)
            items = [_item_view(r, devices, records) for r in records
                     if (not room or r['room'] == room) and (not kind or r['kind'] == kind)]
            return dict(ok=True, items=items)
        _require(confirmed, '请先确认要保存或删除的家庭记忆。')
        _validate_key(kind, room, key)
        remaining = [r for r in records if (r['room'], r['kind'], r['key']) != (room, kind, key)]
        if op == 'delete':
            _require(value is None and len(remaining) != len(records), '未找到指定记忆或删除参数无效。')
        else:
            _validate_value(kind, value)
            item = dict(kind=kind, room=room, key=key, value=value)
            item['binding'] = _binding(item, devices, remaining)
            remaining.append(item)
        _write(path, scope, remaining)
        return dict(ok=True, items=[_item_view(r, devices, remaining) for r in remaining if r['room'] == room],
                    rules_changed=False)
    except _Invalid as error:
        return dict(ok=False, error=str(error))
    except (OSError, ValueError, TypeError, AttributeError, RecursionError):
        return dict(ok=False, error=_BAD_FILE)
