"""Bind a private automation to MIoT properties. The caller holds worker.exclusive()."""
from contextlib import contextmanager
from datetime import date
import math
import re
import unicodedata

import worker

home = worker.home


class InputError(ValueError):
    """Only fixed, client-safe messages are allowed here."""


_FIELDS = {'name', 'query', 'room', 'home', 'action', 'value', 'at', 'sensor',
           'sensor_room', 'property', 'operator', 'threshold', 'start', 'end', 'weekdays', 'operation'}
_CONDITION_FIELDS = {'sensor', 'sensor_room', 'property', 'operator', 'threshold'}
_ACTION_FIELDS = {'query', 'room', 'action', 'operation', 'value'}
_PRESENCE_STATES = {'presence-state', 'occupancy-state'}
_MOVEMENT_STATES = {'motion-state', 'motion-detected', 'no-motion-duration'}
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


def _curtain_command(spec, action):
    """Map an open/close intent to the model's actual enum, never a guessed 1/2."""
    props = [p for p in spec.properties if p.full_name == 'curtain.motor-control']
    if len(props) != 1 or props[0].format not in _INTS:
        raise InputError('没有唯一的窗帘电机开合属性，请核对设备能力。')
    options = props[0].value_list
    def pick(names):
        hits = [v.value for v in options if any(v.matches(n) for n in names)]
        if len(hits) != 1:
            raise InputError('窗帘开合枚举不明确，无法自动选择。')
        return hits[0]
    opened = pick(('打开', '开启', '开', '打开窗帘', 'open'))
    closed = pick(('关闭', '关', '关闭窗帘', 'close'))
    if opened == closed:
        raise InputError('设备开合映射冲突。')
    return opened if action == 'on' else closed


def _bind_target(a, devices, store):
    motion = a['property'] == _MOTION
    def bar_light(d):
        return worker.primary_light(d) and any(a['query'] in label for label in (d.name, d.alias or ''))
    match = bar_light if motion and a['query'] in ('挂灯', '显示器挂灯') else None
    if a['query'] == '窗帘' and a['action'] in ('on','off'):
        match = lambda d: (d.urn or '').startswith('urn:miot-spec-v2:device:curtain:')
    lamp = _device(devices, a['query'], a['room'], a['home'], match=match)
    motor = (a['action'] in ('on', 'off') and
             lamp.urn.startswith('urn:miot-spec-v2:device:curtain:'))
    if a['action'] == 'property' or motor:
        from device_ops import validate_property
        spec = store.get(lamp.urn, refresh=True)
        if motor:
            direction = '打开' if a['action'] == 'on' else '关闭'
            a = dict(a, action='property', operation='curtain.motor-control',
                     value=_curtain_command(spec, a['action']))
        p, value = validate_property(lamp, spec, a['operation'], a['value'])
        a = dict(a, value=value)
        target = dict(_binding(lamp,p), property=p.full_name, unit=p.unit or 'none',
                      format=p.format, readable=p.readable, urn=lamp.urn)
        if motor:
            target['value_label'] = direction
    else:
        target, spec = _light(store, lamp, a['action'], a['value'])
    return a, lamp, target, spec


def _bind_sensor(a, devices, store, lamp):
    sensor = prop = None
    if a['property'] == _MOTION:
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
    return sensor, prop


def _bind(a, devices, store):
    a, lamp, target, spec = _bind_target(a, devices, store)
    sensor, prop = _bind_sensor(a, devices, store, lamp)
    rule = {k: a[k] for k in ('name', 'action', 'value', 'at', 'operator', 'threshold',
                              'start', 'end', 'weekdays')}
    rule.update(home=lamp.home_name, target=target, sensor=sensor)
    return rule, spec, prop


def _native_form(args):
    """Normalize the envelope before opening a session. Validate each branch separately."""
    if type(args) is not dict:
        raise InputError('请提供一条完整自动化。')
    a = dict(args)
    presence = a.pop('presence', None)
    if presence == 'self':
        raise InputError('当前设备不能可靠区分本人和家人。不能把有人移动或门打开当作本人在房间。')
    if presence not in (None, 'movement', 'occupied'):
        raise InputError('请区分移动事件、持续有人和本人在场。')
    day = a.pop('once_date', None)
    if day is not None:
        try:
            dt = date.fromisoformat(day)
            if dt.isoformat() != day or 'weekdays' in a or not 2000 <= dt.year <= 2099:
                raise ValueError
        except (TypeError, ValueError):
            raise InputError('单次日期用 YYYY-MM-DD，不得同时指定星期。') from None
        a['weekdays'] = [dt.weekday()]
    group = a.pop('conditions', None)
    logic = a.pop('logic', None)
    actions = a.pop('actions', None)
    guards = []
    if group is not None:
        if (type(group) is not list or not (1 if a.get('at') else 2) <= len(group) <= 6
                or logic not in ('all', 'any') or (a.get('at') and logic != 'all')
                or any(a.get(k, '') != '' for k in ('sensor', 'sensor_room', 'property'))
                or a.get('operator', 'eq') != 'eq' or not _number(a.get('threshold',1))
                or a.get('threshold', 1) != 1):
            raise InputError('请明确 2 至 6 项条件及 all 或 any。定时只可附加 1 至 6 项全部满足的状态条件。')
        for c in group:
            if (type(c) is not dict or c.keys() - _CONDITION_FIELDS
                    or not c.get('sensor') or not c.get('property')):
                raise InputError('每个条件都要指定传感器及属性，不能夹带动作。')
            check = _validate({**a, 'at':'', **c})
            if not _EVENT.fullmatch(check['property']) and 'threshold' not in c:
                raise InputError('请明确每个状态条件的阈值。')
            if logic == 'all' and (a.get('at') or guards) and (
                    _EVENT.fullmatch(check['property']) or
                    check['property'].split('.')[-1] in _MOVEMENT_STATES):
                raise InputError('瞬时事件只能放在首项触发，其他条件需要可核实的持续状态。')
            guards.append(check)
        if not a.get('at'):
            a = guards.pop(0)
    elif logic is not None:
        raise InputError('请提供组合条件列表。')
    first = _validate(a)
    steps = []
    if actions is not None:
        if type(actions) is not list or not 1 <= len(actions) <= 5:
            raise InputError('请在首个动作后追加 1 至 5 个动作。')
        for step in actions:
            if (type(step) is not dict or step.keys() - _ACTION_FIELDS
                    or not step.get('query') or not step.get('action')):
                raise InputError('附加动作必须独立指定设备与操作，不能夹带条件。')
            # No inherited value or operation. A placeholder time is only for
            # validating an isolated command and never enters the rule.
            steps.append(_validate({'name': first['name'], 'at':'00:00', **step}))
    return first, guards, steps, logic or 'all', day, presence


def _same_room(sensor, target, devices):
    evidence = [d for d in devices if d.did == sensor['did']]
    return (len(evidence) == 1 and target.room_name and sensor['room'] == target.room_name
            and target.room_id and evidence[0].room_id == target.room_id)


def _check_presence(kind, predicates, logic, target, devices):
    if kind is None:
        return
    def matches(row):
        c, p = row
        s = c['sensor']
        if not _same_room(s, target, devices):
            return False
        if kind == 'movement':
            return s['property'] == _MOTION
        if not p or p.name not in _PRESENCE_STATES or c['operator'] != 'eq':
            return False
        if p.format == 'bool':
            return c['threshold'] == 1
        values = [v for v in p.value_list if v.value == c['threshold']]
        return len(values) == 1 and any(values[0].matches(n)
            for n in ('有人', '有人存在', '占用', 'occupied', 'present', 'presence'))
    # In an OR group every branch must carry the requested evidence.
    if not predicates or not (all if logic == 'any' else any)(map(matches, predicates)):
        raise InputError('缺少同房间有效的持续有人状态，不能把移动当作停留。' if kind == 'occupied'
                         else '需要同房间的真实移动事件，其他条件不能绕过它。')


def _air_conditioner(t):
    # Use canonical bindings, including operations requested by numeric MIoT ID.
    return (t.get('urn', '').startswith('urn:miot-spec-v2:device:air-conditioner')
            or t.get('property', '').startswith('air-conditioner'))


def _human_input(sensor):
    return sensor and (sensor['property'] == _MOTION or
                       sensor['property'].split('.')[-1] in _MOVEMENT_STATES | _PRESENCE_STATES)


def _additional_actions(rule, target, steps, devices, store, predicates, presence):
    extra = []
    writes = set()
    people = [c['sensor'] for c, _ in predicates if _human_input(c['sensor'])]
    def register(t, device):
        if people and _air_conditioner(t):
            if not presence:
                raise InputError('空调涉及人体感应，请明确是允许任何人移动就触发，还是要求有人停留或本人在场。')
            if not all(_same_room(s, device, devices) for s in people):
                raise InputError('人体感应与空调必须在同一房间。')
        key = (t['did'], t['siid'], t['piid'])
        if t.get('property') in ('curtain.motor-control', 'curtain.target-position'):
            key = (t['did'], 'curtain-direction')
        if key in writes:
            raise InputError('不能在同一条规则中重复或反向操作同一属性。')
        writes.add(key)
    register(rule['target'], target)
    for step in steps:
        a = dict(step, room=step['room'] or target.room_name, home=target.home_name)
        a, d, t, _ = _bind_target(a, devices, store)
        if not d.home_id or d.home_id != target.home_id:
            raise InputError('附加动作不能跨家庭。')
        if any(c['sensor']['did'] == d.did and not
               (a['action'] == 'property' and c['sensor']['property'].startswith('environment.'))
               for c, _ in predicates):
            raise InputError('附加动作与触发设备相互影响，请先核对。')
        register(t, d)
        extra.append(dict(target=t, action=a['action'], value=a['value']))
    return extra


def resolve(args):
    """One inventory for the entire plan. Never split conditions or actions."""
    a, guards, steps, logic, day, presence = _native_form(args)
    with _cloud() as (_, devices, store):
        rule, _, prop = _bind(a, devices, store)
        if not (guards or steps or day or presence or
                (_air_conditioner(rule['target']) and _human_input(rule['sensor']))):
            return rule
        targets = [d for d in devices if d.did == rule['target']['did']]
        if len(targets) != 1 or not targets[0].home_id:
            raise InputError('目标家庭无法唯一核对。')
        target = targets[0]
        predicates = []
        if rule['sensor']:
            predicates.append(({k:rule[k] for k in ('sensor','operator','threshold')}, prop))
        extras = []
        for condition in guards:
            sensor, p = _bind_sensor(condition, devices, store, target)
            if logic == 'all' and (not p or p.name in _MOVEMENT_STATES):
                raise InputError('附加条件不能用瞬时移动来证明持续状态。')
            if any(c['sensor'] == sensor for c, _ in predicates):
                raise InputError('同一传感器属性存在重复或相互冲突的条件，需明确触发方式。')
            c = dict(sensor=sensor, operator=condition['operator'], threshold=condition['threshold'])
            predicates.append((c, p))
            extras.append(c)
        _check_presence(presence, predicates, logic, target, devices)
        others = _additional_actions(rule, target, steps, devices, store, predicates, presence)
        if day or extras or others:
            extra = dict(conditions=extras, logic=logic, actions=others)
            if day:
                extra['once_date'] = day
            rule['native_extra'] = extra
        return rule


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
        if sensor is None or is_event(rule) or 'native_extra' in rule:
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
        if is_event(rule) or 'native_extra' in rule:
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
