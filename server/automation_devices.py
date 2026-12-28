"""Bind a private automation to MIoT properties. The caller holds worker.exclusive()."""
from contextlib import contextmanager
import math
import re
import unicodedata

import worker

home = worker.home


class InputError(ValueError):
    """Only fixed, client-safe messages are allowed here."""


_FIELDS = {'name', 'query', 'room', 'home', 'action', 'value', 'at', 'sensor',
           'sensor_room', 'property', 'operator', 'threshold', 'start', 'end', 'weekdays', 'operation'}
_TIME = re.compile(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]')
_INTS = {'uint8', 'uint16', 'uint32', 'uint64', 'int8', 'int16', 'int32', 'int64', 'int'}
# Thresholds are expressed in these fixed units. A change of unit cannot silently
# reinterpret an existing rule. Never infer the units or semantics of free text.
_UNITS = {
    'illumination': 'lux', 'illuminance': 'lux', 'temperature': 'celsius',
    'relative-humidity': 'percentage', 'humidity': 'percentage', 'battery-level': 'percentage',
    'electric-power': 'watt', 'power': 'watt', 'co2-density': 'ppm',
    'pm2.5-density': 'ug/m3', 'pm10-density': 'ug/m3', 'no-motion-duration': 'seconds',
}
_STATES = {'presence-state', 'motion-state', 'motion-detected', 'occupancy-state',
           'contact-state', 'contact', 'open', 'door-state', 'window-state', 'water-leakage'}
_MOTION = 'event.motion'
_EVENT = re.compile(r'event\.(?:motion|click|double_click|long_click_press|both_click|(?:click|double_click|long_click)_ch[01]|open|close|cook_finish)')


def is_event(rule):
    return bool(_EVENT.fullmatch((rule.get('sensor') or {}).get('property','')))
_PIR = 'lumi.sensor_motion.v2'
_DESK = ('书桌', '桌面', '桌前', '桌边', '电脑桌', '办公桌')
_DESK_TERMS = {*_DESK, '书桌前', '书桌边', '电脑桌前', '办公桌前'}


def _number(value):
    return ((type(value) is int and value.bit_length() <= 64)
            or (type(value) is float and math.isfinite(value)))


def _text(value):
    return (type(value) is str and len(value) <= 100
            and all(unicodedata.category(c) not in ('Cc', 'Cf', 'Cs', 'Zl', 'Zp') for c in value))


def _validate(args):
    if type(args) is not dict or args.keys() - _FIELDS:
        raise InputError('自动化参数不完整或有未知字段。')
    a = dict(value=0, operator='eq', threshold=1, weekdays=list(range(7)))
    a.update(args)
    for key in _FIELDS - {'value', 'threshold', 'weekdays'}:
        if not _text(a.get(key, '')):
            raise InputError('请检查自动化名称、设备名称和文本参数。')
        a[key] = a.get(key, '').strip()
    if not a['name'] or not a['query']:
        raise InputError('请填写自动化名称和目标设备全名。')
    if a['action'] == 'property':
        if (not a['operation'] or 'value' not in args or not
                (_number(a['value']) or type(a['value']) is bool or _text(a['value']))):
            raise InputError('请提供目标属性和相应的值。')
    elif a['operation'] or not worker.valid_light(_command(a)):
        raise InputError('请先查询设备能力，用 property 和 operation 指定目标属性。')
    days = a['weekdays']
    if (type(days) is not list or not 1 <= len(days) <= 7
            or any(type(day) is not int or day not in range(7) for day in days)
            or len(set(days)) != len(days)):
        raise InputError('重复日请用不重复的 0 至 6，周一为 0。')
    a['weekdays'] = sorted(days)
    if any(a[k] and not _TIME.fullmatch(a[k]) for k in ('at', 'start', 'end')):
        raise InputError('时间请用 24 小时制 HH:MM。')
    if bool(a['at']) == bool(a['sensor']):
        raise InputError('定时和传感器触发请选择一种。')
    if a['operator'] not in ('eq', 'lt', 'gt', 'lte', 'gte') or not _number(a['threshold']):
        raise InputError('比较方式或阈值无效。')
    if a['at']:
        if (any(a[k] for k in ('sensor_room', 'property', 'start', 'end'))
                or a['operator'] != 'eq' or a['threshold'] != 1):
            raise InputError('定时规则不能同时指定传感器条件或时段。')
    else:
        if (bool(a['start']) != bool(a['end']) or (a['start'] and a['start'] == a['end'])):
            raise InputError('请同时指定不同的开始和结束时间，或都留空。')
        if _EVENT.fullmatch(a['property']):
            if a['operator'] != 'eq' or a['threshold'] != 1:
                raise InputError('米家事件只能使用默认的等于 1。')
        elif not re.fullmatch(r'p\.[1-9][0-9]*\.[1-9][0-9]*', a['property']) and not any(a['property'] == n or a['property'].endswith('.' + n)
                     for n in _UNITS.keys() | _STATES):
            raise InputError('请指定支持的可读传感器属性。')
    return a


def _command(a):
    return {k: a[k] for k in ('query', 'room', 'home', 'action', 'value')}


@contextmanager
def _cloud():
    prof = home.profile()
    with home.Session(prof, timeout=home.TIMEOUT) as session, \
            home.SpecStore(prof, timeout=home.TIMEOUT) as store:
        api = home.CloudApi(session)
        devices = home.find(home.Registry(api.fetch_all(), prof.read_aliases()))
        yield api, devices, store


def _device(devices, query, room, household, *, match=None, motion=False):
    matches = [d for d in devices if (match(d) if match else query in (d.name, d.alias))
               and (not room or room == d.room_name)
               and (not household or household == d.home_name)]
    if len(matches) != 1:
        raise InputError('设备未找到或重名，请明确设备全名、家庭和房间。')
    d = matches[0]
    if not d.online:
        raise InputError('设备离线，无法安全绑定。')
    fields = (d.did, d.name, d.model, d.home_name)
    if not (motion and d.model == _PIR):
        fields += (d.urn,)
    if (not all(type(v) is str and v.strip() for v in fields)
            or any(not _text(v) or v != v.strip() for v in (d.name, d.room_name, d.home_name))):
        raise InputError('设备或家庭信息不完整。')
    # Persist canonical names so an alias change cannot redirect a command.
    if match or query != d.name:
        return _device(devices, d.name, d.room_name, d.home_name, motion=motion)
    return d


def _motion_sensor(a, devices, lamp):
    # A PIR reports an event. Recheck the actual event card on the cloud.
    if not lamp.room_name or (a['sensor_room'] and a['sensor_room'] != lamp.room_name):
        raise InputError('请指定与目标设备同一房间的人体传感器。')
    def pir(d):
        return d.model == _PIR or (d.urn or '').startswith('urn:miot-spec-v2:device:motion-sensor:')
    def at_desk(d):
        return pir(d) and any(word in label for word in _DESK
                                        for label in (d.name, d.alias or '', d.room_name))
    match = at_desk if a['sensor'] in _DESK_TERMS else None
    d = _device(devices, a['sensor'], lamp.room_name, lamp.home_name, match=match, motion=True)
    if (not pir(d) or d.did == lamp.did or not d.home_id or
            d.home_id != lamp.home_id or d.room_id != lamp.room_id):
        raise InputError('需要同一家庭、同一房间且支持米家有人移动事件的传感器。')
    return dict(did=d.did, name=d.name, room=d.room_name, model=d.model, property=_MOTION)


def _binding(d, p):
    if not all(type(i) is int and i > 0 for i in (p.siid, p.piid)):
        raise InputError('设备属性标识无效。')
    return dict(did=d.did, name=d.name, room=d.room_name, model=d.model, siid=p.siid, piid=p.piid)


def _light(store, d, action, value):
    if not worker.primary_light(d):
        raise InputError('目标没有主灯规格，请查询设备能力并用 property。')
    name = 'on' if action in ('on', 'off') else action.replace('_', '-')
    spec = store.get(d.urn)
    props = [p for p in spec.properties if p.service == 'light' and p.name == name]
    if len(props) != 1 or not props[0].readable or not props[0].writable:
        raise InputError('需要唯一且可读写的主灯属性。')
    p = props[0]
    if name == 'on':
        if p.format != 'bool':
            raise InputError('主灯开关规格不匹配。')
    else:
        unit = 'percentage' if name == 'brightness' else 'kelvin'
        limits = p.value_range
        if (p.format not in _INTS or p.unit != unit or not limits or len(limits) != 3
                or not all(_number(n) for n in limits) or limits[2] <= 0
                or not limits[0] <= value <= limits[1] or (value - limits[0]) % limits[2]):
            raise InputError('请检查灯具的单位、范围和步长。')
    return _binding(d, p), spec


def _sensor(store, d, a):
    props = [p for p in store.get(d.urn).properties if a['property'] in (p.name, p.full_name, f'p.{p.siid}.{p.piid}')]
    if len(props) != 1 or not props[0].readable or props[0].writable:
        raise InputError('需要唯一的只读传感器属性，事件不能当作当前状态。')
    p = props[0]
    if p.name not in home.ALLOWED:
        raise InputError('不支持该传感器属性。')
    value = a['threshold']
    if p.name in _STATES:
        if (a['operator'] != 'eq' or p.unit not in (None, '', 'none') or
                not ((p.format == 'bool' and value in (0, 1)) or
                     (p.format in _INTS and any(value == v.value for v in p.value_list)))):
            raise InputError('状态请用等于判断，布尔值为 0 或 1，枚举值须符合设备规格。')
    else:
        unit = (p.unit or '').lower().replace('μ', 'u').replace('µ', 'u').replace('³', '3')
        if (p.name not in _UNITS or unit != _UNITS[p.name] or p.value_list
                or (p.format not in _INTS and p.format != 'float')):
            raise InputError('传感器的数值类型或单位不匹配。')
        if not _within(p, value):
            raise InputError('阈值超出设备的测量范围。')
    return dict(_binding(d, p), property=p.full_name), p


def _within(prop, value):
    if prop.format in _INTS and prop.format != 'int':
        unsigned = prop.format.startswith('u')
        bits = int(prop.format.split('int')[1])
        limit = 1 << (bits if unsigned else bits - 1)
        if not (0 if unsigned else -limit) <= value <= limit - 1:
            return False
    limits = prop.value_range
    return not limits or (len(limits) in (2, 3) and all(_number(n) for n in limits)
                          and limits[0] <= value <= limits[1])


def _bind(a, devices, store):
    motion = a['property'] == _MOTION
    def bar_light(d):
        return worker.primary_light(d) and any(a['query'] in label for label in (d.name, d.alias or ''))
    match = bar_light if motion and a['query'] in ('挂灯', '显示器挂灯') else None
    lamp = _device(devices, a['query'], a['room'], a['home'], match=match)
    if a['action'] == 'property':
        from device_ops import validate_property
        spec = store.get(lamp.urn, refresh=True)
        p, value = validate_property(lamp, spec, a['operation'], a['value'])
        a = dict(a, value=value)
        target = dict(_binding(lamp,p), property=p.full_name, unit=p.unit or 'none',
                      format=p.format, readable=p.readable, urn=lamp.urn)
    else:
        target, spec = _light(store, lamp, a['action'], a['value'])
    sensor = prop = None
    if motion:
        sensor = _motion_sensor(a, devices, lamp)
    elif a['sensor']:
        d = _device(devices, a['sensor'], a['sensor_room'], lamp.home_name)
        if not d.home_id or d.home_id != lamp.home_id:
            raise InputError('触发设备和目标设备须在同一家庭。')
        if _EVENT.fullmatch(a['property']):
            if d.did == lamp.did:
                raise InputError('事件不能触发同一台设备。')
            sensor = dict(did=d.did, name=d.name, room=d.room_name, model=d.model, property=a['property'])
        else:
            sensor, prop = _sensor(store, d, a)
            if d.did == lamp.did and (a['action'] != 'property' or not prop.full_name.startswith('environment.')):
                raise InputError('仅允许本机只读环境传感器触发本机其他属性。')
    rule = {k: a[k] for k in ('name', 'action', 'value', 'at', 'operator', 'threshold',
                              'start', 'end', 'weekdays')}
    rule.update(home=lamp.home_name, target=target, sensor=sensor)
    return rule, spec, prop


def resolve(args):
    """Validate before opening a session. Only the private rule store may see DIDs."""
    a = _validate(args)
    with _cloud() as (_, devices, store):
        return _bind(a, devices, store)[0]


def _checked(rule, devices, store):
    # Recheck the canonical names, actual DIDs, models and property IDs rather
    # than trusting a new device that happens to inherit an old display name.
    target, sensor = rule['target'], rule['sensor']
    a = {k: rule[k] for k in ('name', 'home', 'action', 'value', 'at', 'operator',
                              'threshold', 'start', 'end', 'weekdays')}
    a.update(query=target['name'], room=target['room'])
    if rule['action'] == 'property':
        a['operation'] = f"p.{target['siid']}.{target['piid']}"
    if sensor is not None:
        a.update(sensor=sensor['name'], sensor_room=sensor['room'], property=sensor['property'])
    a = _validate(a)
    current, spec, prop = _bind(a, devices, store)
    for row in (target, sensor):
        if row is not None and (type(row['siid']) is not int or type(row['piid']) is not int):
            raise InputError('绑定的属性标识无效。')
    if any(rule[k] != v for k, v in current.items()):
        raise InputError('绑定信息已变化，需重新确认。')
    return a, spec, prop


def read(rule):
    """Poll exactly one property. Absence or invalid data must not mean false."""
    try:
        sensor = rule['sensor']
        if sensor is None or is_event(rule):
            return None
        with _cloud() as (api, devices, store):
            _, _, p = _checked(rule, devices, store)
            key = {k: sensor[k] for k in ('did', 'siid', 'piid')}
            rows = api.get_props([key])
            if len(rows) != 1:
                return None
            row = rows[0]
            if any(type(row.get(k)) is not type(v) or row[k] != v
                   for k, v in dict(key, code=0).items()):
                return None
            value = row.get('value')
            if p.format == 'bool':
                return value if type(value) is bool else None
            if not _number(value) or (p.format in _INTS and type(value) is not int):
                return None
            if p.value_list and not any(value == v.value for v in p.value_list):
                return None
            return value if _within(p, value) else None
    except Exception:
        return None


def fire(rule):
    """Only the scheduler calls this after authorizing a due rule. Never retry a write."""
    try:
        if is_event(rule):
            return False
        with _cloud() as (api, devices, store):
            a, spec, _ = _checked(rule, devices, store)
            if rule['action'] == 'property':
                from device_ops import execute_bound
                d, = [d for d in devices if d.did == rule['target']['did']]
                if not rule['target']['readable']:
                    return False
                result = execute_bound(api, d, spec, a['operation'], a['value'])
            else:
                result = worker.light(api, devices, lambda _: spec, _command(a))
            return result.get('verified') is True and 'error' not in result
    except Exception:
        return False
