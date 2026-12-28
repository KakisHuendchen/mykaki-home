"""Single-device MIoT discovery and dispatch. The worker holds exclusive()."""
from fractions import Fraction
import re
import time

import automation_devices as devices
from automation_devices import InputError, _number, _text
from mi_home_cli.errors import SpecNotFound
import worker

# Policy is keyed by service semantics, never by device model or numeric MIoT ids.
# An undocumented vendor command can be listed but cannot inherit write permission.
_SERVICES = set("""
air-conditioner air-conditioner-outlet air-conditioner-companion air-conditioner-controller
air-conditioner-extension air-conditioner-extend air-conditioner-control
fan fan-control fan-control-2 fan-advance fan-extension ceiling-fan tower-fan
air-purifier air-purifier-fan air-purifier-favorite purifier-favorite fresh-air-system
air-fresh fresh-air humidifier dehumidifier ventilation-fan air-monitor air-conditioner-fan
air-cooler humidifier-extension air-purifier-extension
light ambient-light night-light indicator-light light-group light-strip reading-light
color-light main-light ceiling-light table-lamp screen screen-control display
light-extension yeelight background-light backlight mood-light desk-lamp
floor-lamp lighting light-control light-color light-color-temperature
switch outlet plug power-strip switch-group wireless-switch
smart-plug socket wall-switch switch-control
curtain window-covering roller-shutter blinds curtain-motor curtain-control roller-blind
vacuum robot-cleaner speaker television projector media-player play-control
audio speaker-control tv tv-box battery charging battery-service
""".split())
_POWER = {'turn-on', 'turn-off', 'toggle'}
_LIGHT = _POWER | {'brightness-up', 'brightness-down', 'color-temperature-up',
                   'color-temperature-down', 'ct-up', 'ct-down'}
_VOLUME = {'volume-up', 'volume-down', 'mute', 'unmute'}
_FAN = _POWER | {'fan-speed-up', 'fan-speed-down', 'speed-up', 'speed-down',
                 'fan-level-up', 'fan-level-down', 'swing'}
_CLIMATE = _FAN | {'temperature-up', 'temperature-down', 'temp-up', 'temp-down',
                   'set-cool', 'set-heat', 'cool', 'heat', 'dry', 'auto', 'fan',
                   'mode', 'change-mode', 'wind-speed', 'wind-direction'}
_TV = _POWER | _VOLUME | {'channel-up', 'channel-down', 'play', 'pause', 'stop'}
_IR = {
    'ir-aircondition-control': _CLIMATE, 'ir-air-conditioner-control': _CLIMATE,
    'ir-tv-control': _TV, 'ir-television-control': _TV,
    'ir-fan-control': _FAN, 'ir-light-control': _LIGHT,
}
_PAUSE_ONLY = {'washer', 'dishwasher', 'washing-machine', 'washer-dryer', 'clothes-dryer'}
_ACTIONS = {
    'vacuum': {'start-sweep', 'stop-sweeping', 'pause-sweeping', 'continue-sweep',
               'start-sweeping', 'stop-sweep', 'pause', 'resume', 'start-charge',
               'start-clean', 'stop-clean', 'return-to-base', 'find-robot'},
    'battery': {'start-charge', 'stop-charge'},
    'charging': {'start-charge', 'stop-charge'},
    'play-control': {'play', 'pause', 'stop', 'next', 'previous'},
    'speaker': _VOLUME | {'set-volume'},
    'curtain': {'open', 'close', 'stop', 'set-position'},
    'yeelight': _LIGHT | {'bg-toggle', 'bg-brightness-up', 'bg-brightness-down',
                          'bg-ct-up', 'bg-ct-down'},
    'air-conditioner': _CLIMATE,
    **{s: _LIGHT for s in ('light', 'light-extension', 'ambient-light', 'night-light',
                           'light-strip', 'background-light', 'ceiling-light')},
    **{s: _FAN for s in ('fan', 'fan-control', 'fan-advance', 'ceiling-fan')},
    **{s: _TV for s in ('tv', 'television', 'tv-box', 'projector')},
    **{s: _POWER for s in ('outlet', 'plug', 'switch', 'air-purifier', 'humidifier',
                           'dehumidifier', 'air-fresh')},
    **{s: {'pause'} for s in _PAUSE_ONLY},
    **_IR,
}
_ACTIONS['robot-cleaner'] = _ACTIONS['vacuum']
_ACTIONS['media-player'] = _ACTIONS['play-control']
for _service in ('curtain-motor', 'window-covering', 'blinds', 'roller-blind'):
    _ACTIONS[_service] = _ACTIONS['curtain']
# MIoT names include both hyphenated and concatenated words (door-lock,
# doorlock, smartlock). Limit exceptions to complete, unambiguous tokens.
_BENIGN = re.compile(
    r'(?<![a-z0-9])(?:clock|clockwise|counterclockwise|block|blocked|preset|information|drawer)'
    r'(?![a-z0-9])', re.I)
_PRIVATE = re.compile(
    r'lock|password|passcode|secret|credential|token|camera|monitoring|doorbell|intercom|'
    r'peephole|microphone|record|video|image|privacy|security|surveillance|guard|'
    r'fingerprint|face-recognition|user-id|location|serial-number|passkey|smartdoor|'
    r'门锁|解锁|开锁|密码|凭证|指纹|摄像|录音|录像|隐私|'
    r'(^|[.\-_])(key|pin|auth|mac|ip|wifi|ble|uid|did|ssid|code|gps|map|id)([.\-_]|$)', re.I)
_RISK = re.compile(
    r'reset|restore|factory|erase|delete|remove|clear|format|reboot|restart|firmware|upgrade|'
    r'pair|bind|calibrat|protect|safety|alarm|emergency|debug|custom|command|raw|unknown|opaque|'
    r'protocol|remote|infrared|schedule|timer|scene|automation|steriliz|disinfect|ozone|'
    r'child|valve|garage|door-opener|stove|kettle|oven|cooker|water-heater|electric-heater|'
    r'fireplace|burner|refrigerator|freezer|medical|oxygen|ventilator|boiler|siren|'
    r'重置|清除|恢复出厂|重启|删除|消毒|杀菌|紫外|安防|布防|撤防|'
    r'(^|[.\-_])(door|safe|latch|gate|uv|gas|fire|heater|ota|rpc)([.\-_]|$)', re.I)
_UNITS = {
    'target-temperature': ('celsius', 'fahrenheit'),
    'color-temperature': ('kelvin',),
    'target-humidity': ('percentage',),
    'target-position': ('percentage',),
    'brightness': ('percentage',),
    'volume': ('percentage', 'none'),
}
_INTEGER = re.compile(r'(u?)int(8|16|32|64)?')
_OPAQUE = re.compile(
    r'(^|[._-])(ext|vendor|test|data|param|packet|blob|payload|cfg|byte|bytes|hex|bitmask|'
    r'cmd|config|batch|group|factory|prop|property|func|flag|reserved|private|map|dev|'
    r'miio|write|execute|trigger|send|dp|op|action)\d*([._-]|$)|^[^a-z]*$', re.I)
_BAD = '规格、类型、单位、范围或步长不匹配。'
_OFFLINE = '设备离线，暂不可操作。'
_UNKNOWN = '操作结果未确认，请检查实际状态，勿自动重试。'


def resolve_device(devices, query, room='', home='', offline=False):
    if not all(_text(s) for s in (query, room, home)) or not query.strip():
        raise InputError('请指定设备全名及有效的房间和家庭。')
    query, room, home = query.strip(), room.strip(), home.strip()
    rows = [d for d in devices if query in (d.name, d.alias)
            and (not room or d.room_name == room) and (not home or d.home_name == home)]
    if len(rows) != 1:
        raise InputError('设备未找到或重名，请明确设备全名、家庭和房间。')
    d = rows[0]
    if not offline and d.online is not True:
        raise InputError(_OFFLINE)
    if (not all(_text(v) and v.strip() for v in (d.did, d.model, d.name))
            or not _text(d.home_name) or not _text(d.room_name)
            or not isinstance(d.urn, str) or not d.urn.startswith('urn:miot-spec-v2:device:')):
        raise InputError('设备资料不完整或没有 MIoT 规格，无法操作。')
    return d


def _check_spec(d, spec):
    if (not isinstance(d.urn, str) or not d.urn.startswith('urn:miot-spec-v2:device:')
            or d.urn != spec.urn or not spec.name or d.urn.split(':')[3] != spec.name):
        raise InputError('规格与当前设备不符。')
    for rows, attr in ((spec.properties, 'piid'), (spec.actions, 'aiid')):
        ids = [(row.siid, getattr(row, attr)) for row in rows]
        if (any(type(n) is not int or n <= 0 for pair in ids for n in pair)
                or len(set(ids)) != len(ids)):
            raise InputError('设备规格存在无效或重复编号。')


def _key(item):
    if hasattr(item, 'piid'):
        return 'p.' + item.ref
    if hasattr(item, 'aiid'):
        return 'a.' + item.ref
    return f'e.{item.siid}.{item.eiid}'


def _select(spec, operation):
    if not _text(operation):
        raise InputError('请指定操作编号或完整名称。')
    items = spec.properties + spec.actions
    rows = [item for item in items if operation in (_key(item), item.full_name)]
    if len(rows) != 1:
        raise InputError('操作不存在或重名，请查设备能力并使用唯一的操作编号。')
    return rows[0]


def _typed(p, value):
    if p.format == 'bool':
        return type(value) is bool
    if not _number(value):
        return False
    if p.format == 'float':
        return abs(value) <= 3.4028235e38
    match = _INTEGER.fullmatch(p.format)
    if not match or type(value) is not int:
        return False
    bits = int(match[2] or 32)
    if match[1]:
        return 0 <= value < 2 ** bits
    return -(2 ** (bits - 1)) <= value < 2 ** (bits - 1)


def _domain(p):
    # Some appliances expose brightness or an indicator as a small named
    # enumeration instead of a percentage or a boolean.
    if (p.service == 'indicator-light' and p.name in ('brightness','on') and
            p.value_list and not p.value_range and (p.unit or 'none') == 'none'):
        values = [item.value for item in p.value_list]
        return len(values) == len(set(values)) and all(_typed(p,v) for v in values)
    if p.format == 'bool':
        return (p.name not in _UNITS and (p.unit or 'none') == 'none'
                and not p.value_list and not p.value_range)
    if p.name == 'on' or (p.name in _UNITS and (p.unit or 'none') not in _UNITS[p.name]):
        return False
    if p.value_list:
        vals = [v.value for v in p.value_list]
        return (not p.value_range and all(_typed(p, v) for v in vals)
                and len(set(vals)) == len(vals))
    r = p.value_range
    return (isinstance(r, list) and len(r) == 3 and all(_typed(p, v) for v in r)
            and r[0] <= r[1] and r[2] > 0)


def _canonical(p, value):
    if p.value_list and _text(value) and value.strip():
        matches = [item.value for item in p.value_list if item.matches(value.strip())]
        if len(matches) != 1:
            raise InputError('枚举名称不存在或重名，请按规格指定枚举值。')
        value = matches[0]
    if not _typed(p, value):
        raise InputError(_BAD)
    if p.value_list and not any(item.value == value for item in p.value_list):
        raise InputError('取值不在枚举范围内。')
    if p.value_range:
        lo, hi, step = p.value_range
        if not lo <= value <= hi:
            raise InputError(_BAD)
        # Decimal steps such as 0.1 must not be validated by float modulo.
        if (Fraction(str(value)) - Fraction(str(lo))) % Fraction(str(step)):
            raise InputError(_BAD)
    return value


def _scope(d, item):
    return _BENIGN.sub('', '.'.join((d.urn.split(':')[3], d.model, item.full_name)))


def _read_reason(d, p):
    if d.online is not True:
        return _OFFLINE
    if not p.readable:
        return '规格不允许读取。'
    if (p.service == 'device-information' or _PRIVATE.search(_scope(d, p))
            or (p.format not in ('bool', 'float') and not _INTEGER.fullmatch(p.format))):
        return '不读取敏感信息或非数值文本。'
    return ''


def _reason(d, item, *, argument=False):
    if d.online is not True:
        return _OFFLINE
    device_type = d.urn.split(':')[3]
    scope = _scope(d, item)
    # Never let an attached light or beeper switch the appliance itself.
    action = hasattr(item, 'aiid')
    accessory = (not action and not argument and device_type == 'bath-heater' and
                 item.full_name in ('light.on','light.brightness','fan-control.fan-level'))
    if accessory:
        scope = scope.removeprefix('bath-heater.')
    chime = (not action and not argument and device_type == 'air-conditioner'
             and item.full_name == 'alarm.alarm' and item.format == 'bool'
             and item.description.strip() in ('提示音','Buzzer','Beep'))
    if _PRIVATE.search(scope) or _RISK.search(scope.removesuffix('.alarm.alarm') if chime else scope):
        return '隐私、安防或高风险操作受限。'
    if device_type in _PAUSE_ONLY or item.service in _PAUSE_ONLY:
        if not (action and item.service in _PAUSE_ONLY and item.name == 'pause' and not item.in_piids):
            return '洗涤设备仅允许暂停。'
    if action:
        if item.name not in _ACTIONS.get(item.service, ()):
            return '尚未确认动作语义。'
        if item.service in _IR and item.in_piids:
            return '红外控制仅开放明确的无参数动作。'
        return ''
    option = (chime or (device_type == 'air-conditioner' and
              item.full_name in ('filter.working-level','like-mode.always-favorite-on')) or
              (device_type == 'curtain' and item.full_name in
               ('curtain-cfg.curtain-manual','curtain-cfg.long-batt-life-mode')) or
              (device_type == 'light' and item.full_name in
               ('cycle-switch.cycle-switch','cycle-switch.mode-switch')))
    if ((not option and item.service not in _SERVICES) or _OPAQUE.search(item.name)
            or device_type.startswith('ir-') or item.name.startswith('ir-')):
        return '尚未确认此服务的控制语义。'
    if not argument and not item.writable:
        return '规格不允许写入。'
    for option in item.value_list:
        if (item.full_name == 'air-conditioner.favorite-type' and
                all(t in ('Custom','Cloud Recommendation') for t in (option.raw, option.description))):
            continue
        words = _BENIGN.sub('', f'{option.raw}.{option.description}')
        if _PRIVATE.search(words) or _RISK.search(words):
            return '枚举包含敏感或高风险操作。'
    if not _domain(item):
        return _BAD
    return ''


def validate_property(d, spec, operation, value):
    """Used unchanged for instant controls and native automation targets."""
    _check_spec(d, spec)
    p = _select(spec, operation)
    if not hasattr(p, 'piid'):
        raise InputError('请选一个设备属性。')
    reason = _reason(d, p)
    if reason:
        raise InputError(reason)
    return p, _canonical(p, value)


def _arguments(spec, action):
    params = []
    if (any(type(pi) is not int or pi <= 0 for pi in action.in_piids)
            or len(set(action.in_piids)) != len(action.in_piids)):
        raise InputError('动作输入规格异常或重复。')
    for piid in action.in_piids:
        p = _select(spec, f'p.{action.siid}.{piid}')
        params.append(p)
    return params


def _row(item, reason):
    return dict(key=_key(item), name=item.full_name, label=item.description,
                callable=not reason, reason=reason)


def _property(d, p, *, argument=False):
    row = _row(p, _reason(d, p, argument=argument))
    row.update(format=p.format, unit=p.unit or 'none', readable=p.readable, writable=p.writable,
               notifiable=p.notifiable, read_allowed=not _read_reason(d, p))
    if p.value_range and all(_number(n) for n in p.value_range):
        row['range'] = p.value_range
    if p.value_list:
        row['enum'] = [dict(value=v.value, label=v.description)
                       for v in p.value_list if _typed(p, v.value)]
    return row


def _action(d, spec, action):
    reason = _reason(d, action)
    params = []
    try:
        params = [_property(d, p, argument=True) for p in _arguments(spec, action)]
        if not reason and any(not p['callable'] for p in params):
            reason = '动作输入参数受限。'
    except InputError as exc:
        reason = str(exc)
    return dict(_row(action, reason), inputs=params)


def _matches(row, key):
    return (isinstance(row, dict) and type(row.get('code')) is int
            and all(type(row.get(k)) is type(v) and row[k] == v for k, v in key.items()))


def _single(rows, key):
    if type(rows) is list and len(rows) == 1 and _matches(rows[0], key):
        return rows[0]
    return {}


def _read(api, key, p):
    row = _single(api.get_props([key]), key)
    if row.get('code') != 0 or not _typed(p, row.get('value')):
        raise InputError('米家未返回匹配的有效读数。')
    return row['value']


def _send(api, d, item, plan):
    """One write only. An acknowledgement alone does not establish the final state."""
    key = dict(did=d.did, siid=item.siid)
    prop = hasattr(item, 'piid')
    if prop:
        key['piid'] = item.piid
        if item.readable:
            before = _read(api, key, item)
            if 'expected_value' in plan and before != plan['expected_value']:
                return dict(plan, ok=False, status='conflict', changed=False,
                            error='设备当前值与预期不符，已取消写入。')
            if before == plan['value']:
                return dict(plan, status='unchanged', changed=False, verified=True)
    else:
        key['aiid'] = item.aiid
    unknown = dict(plan, ok=False, status='unknown', error=_UNKNOWN)
    try:
        if prop:
            row = _single(api.set_props([dict(key, value=plan['value'])]), key)
        else:
            row = api.call_action(d.did, item.siid, item.aiid, plan['inputs'])
        if not _matches(row, key):
            return unknown
        if row['code'] not in (0, 1):
            return dict(plan, ok=False, status='rejected', error='米家拒绝操作，请核查设备状态和授权。')
        if not prop or not item.readable:
            return dict(plan, status='accepted', message='米家已受理，无法回读确认效果，请勿重复执行。')
        for delay in (0.35, 0.9, 1.5):
            time.sleep(delay)
            if _read(api, key, item) == plan['value']:
                return dict(plan, status='verified', changed=True, verified=True)
    except Exception:
        # Never replay a command whose transport or verification failed.
        pass
    return unknown


def _dispatch(api, d, spec, op, args):
    _check_spec(d, spec)
    result = dict(ok=True, device=worker.device(worker.home.summary(d)))
    if op == 'capabilities':
        return dict(result, properties=[_property(d, p) for p in spec.properties],
                    actions=[_action(d, spec, a) for a in spec.actions],
                    events=[_row(e, '事件仅用于触发，不能直接调用。') for e in spec.events])
    item = _select(spec, args.get('operation'))
    result.update(operation=_key(item), name=item.full_name, label=item.description)
    if op == 'read':
        if not hasattr(item, 'piid'):
            raise InputError('只能读取属性。')
        reason = _read_reason(d, item)
        if reason:
            raise InputError(reason)
        value = _read(api, dict(did=d.did, siid=item.siid, piid=item.piid), item)
        result.update(value=value, unit=item.unit or 'none')
        for enum in item.value_list:
            if enum.value == value:
                result['value_label'] = enum.description
        return result
    result.update(status='preview', verified=False, changed=None)
    if hasattr(item, 'piid'):
        if 'value' not in args or args.get('inputs', []) != []:
            raise InputError('设置属性需要一个值，不能附带动作参数。')
        p, value = validate_property(d, spec, args['operation'], args['value'])
        result.update(value=value, unit=p.unit or 'none')
        if 'expected_value' in args:
            if not p.readable:
                raise InputError('该属性无法读取，不能检查预期状态。')
            result['expected_value'] = _canonical(p, args['expected_value'])
        for enum in p.value_list:
            if enum.value == value:
                result['value_label'] = enum.description
    else:
        reason = _reason(d, item)
        if reason:
            raise InputError(reason)
        params = _arguments(spec, item)
        inputs = args.get('inputs', [])
        if ('value' in args or 'expected_value' in args or type(inputs) is not list
                or len(inputs) != len(params)):
            raise InputError('请按规格顺序提供完整的动作输入列表。')
        for p in params:
            reason = _reason(d, p, argument=True)
            if reason:
                raise InputError(reason)
        result.update(inputs=[_canonical(p, v) for p, v in zip(params, inputs)],
                      parameters=[p.full_name for p in params])
    return result if op == 'preview' else _send(api, d, item, result)


def execute_bound(api, d, spec, operation, value):
    """After the caller revalidates device identity, issue a single property assignment."""
    _check_spec(d, spec)
    if not hasattr(_select(spec, operation), 'piid'):
        raise InputError('自动化只能设置属性。')
    return _dispatch(api, d, spec, 'execute', dict(operation=operation, value=value))


def run(op, args):
    try:
        fields = {'query', 'room', 'home'}
        if op in ('preview', 'execute'):
            fields.update(('operation', 'value', 'inputs', 'expected_value'))
        elif op == 'read':
            fields.add('operation')
        elif op != 'capabilities':
            raise InputError('未知操作。')
        if type(args) is not dict or args.keys() - fields:
            raise InputError('请检查设备操作参数。')
        with devices._cloud() as (api, rows, store):
            d = resolve_device(rows, args.get('query'), args.get('room', ''),
                               args.get('home', ''), offline=op == 'capabilities')
            spec = store.get(d.urn, refresh=True) if op == 'execute' else store.get(d.urn)
            return _dispatch(api, d, spec, op, args)
    except InputError as exc:
        return dict(ok=False, error=str(exc))
    except SpecNotFound:
        return dict(ok=False, error='暂未取得该设备的 MIoT 规格，无法操作。')
