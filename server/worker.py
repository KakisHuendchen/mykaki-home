"""One request per process. The renewal timer never requests device data."""
import contextlib
import fcntl
import json
import logging
import math
import os
from pathlib import Path
import stat
import sys
import time

# The installed directory contains home.py beside this file. In the checkout it
# lives one level above cloud/. Support Python -I without trusting the caller cwd.
HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent if HERE.name == 'cloud' and not (HERE/'home.py').is_file() else HERE))
import home
from mi_home_cli.errors import CloudError, NetworkError, NotAuthenticated

MAX_INPUT = 8192
ERRORS = {
    'auth': (10, '米家服务器授权暂不可用，请检查登录或续期状态。'),
    'network': (75, '无法连接米家或设备规格服务，请稍后重试。'),
    'cloud': (75, '米家云端未能完成请求，请稍后重试。'),
    'busy': (75, '米家正在处理另一项请求，请稍后重试。'),
    'request': (2, '请检查米家查询或单灯操作参数。'),
    'permission': (1, '米家服务账号无法安全读写授权配置。'),
    'spec': (1, '米家未提供此设备的规格。'),
    'local': (1, '服务器米家查询未完成，请检查运行环境和配置。'),
}


def fail(reason):
    code, message = ERRORS[reason]
    return code, {'error': message, 'reason': reason}


@contextlib.contextmanager
def exclusive():
    # Both the service and the timer must explicitly select the same server
    # profile. Never fall back to an operator's personal Xiaomi account.
    directory = Path(os.environ.get('MI_HOME_CONFIG_DIR', ''))
    if not directory.is_absolute():
        raise PermissionError
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise PermissionError
    fd = os.open(directory/'.worker.lock', os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise PermissionError
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def refresh():
    profile = home.profile()
    auth = profile.require_auth()
    if not auth.refresh_token:
        raise NotAuthenticated()
    due = auth.needs_refresh
    if due:
        # Session validates the response and persists the rotated pair atomically.
        with home.Session(profile, timeout=home.TIMEOUT) as session:
            auth = session.refresh_token()
        if not auth.access_token or not auth.refresh_token or auth.expired:
            raise NotAuthenticated()
    return 0, {'ok': True, 'refreshed': due, 'expires_at': auth.expires_at}


def parse(line):
    if not line or len(line) > MAX_INPUT:
        return None
    try:
        req = json.loads(line.decode('utf-8'))
    except (ValueError, RecursionError):
        return None
    if not isinstance(req, dict) or set(req) != {'name', 'args'}:
        return None
    name, args = req['name'], req['args']
    if name == 'mijia_automation':
        if isinstance(args,dict) and args.get('op') in ('preview','create','check','list','pause','resume',
                'device_capabilities','device_read','device_preview','device_execute'):
            return name, args
        return None
    if name == 'mijia_light':
        return (name,args) if valid_light(args) else None
    if name not in ('mijia_devices', 'mijia_state') or not isinstance(args, dict):
        return None
    if any(k not in ('query', 'room', 'home') or not isinstance(v, str) or len(v) > 100
           for k, v in args.items()):
        return None
    if name == 'mijia_state' and not args.get('query', '').strip():
        return None
    return name, args


def device(row):
    return {k: row[k] for k in ('name', 'alias', 'home', 'room', 'model', 'online')
            if isinstance(row.get(k), (str, bool))}


def query(name, args, *, check=False):
    data = home.query_home(name, args)
    if data.get('reason'):
        return fail(data['reason'] if data['reason'] in ERRORS else 'local')
    if data.get('source') != 'xiaomi_cloud':
        return fail('local')
    out = {'source': 'xiaomi_cloud', 'queried_at': data['queried_at']}
    if 'error' in data:
        # home.py creates these messages locally; don't echo SDK exceptions.
        if 'candidates' in data:
            out['candidates'] = [device(d) for d in data['candidates']]
            out['error'] = '请指定设备和房间' if out['candidates'] else '没有匹配的设备'
        elif 'device' in data:
            out['device'] = device(data['device'])
            out['error'] = ('米家标记为离线，状态未知。' if out['device'].get('online') is False
                            else '米家未返回可用读数，状态未知。')
        else:
            return fail('local')
        return 1, out
    if name == 'mijia_devices':
        out['count'] = len(data['devices'])
        if check:
            out['ok'] = True
        else:
            out['devices'] = [device(d) for d in data['devices']]
    else:
        out['device'] = device(data['device'])
        out['values'] = [
            {k: row[k] for k in ('property','service_id','value','unit','label')
             if isinstance(row.get(k), (str,int,float))}
            for row in data['values'] if isinstance(row.get('value'), (int,float))
            and math.isfinite(row['value'])
        ]
        if not out['values']:
            return fail('spec')
        out['unavailable'] = [v for v in data.get('unavailable', []) if isinstance(v, str)]
    return 0, out


def primary_light(d):
    """Legacy light shortcut. Equipment-specific controls use full MIoT discovery."""
    return (isinstance(d.model, str) and d.model.count('.') >= 2 and
            (d.urn or '').startswith('urn:miot-spec-v2:device:light:'))


def valid_light(args):
    if not isinstance(args,dict) or set(args)-{'query','action','value','room','home'}:
        return False
    if any(type(args.get(k,'')) is not str or len(args.get(k,'')) > 100
           for k in ('query','room','home')) or not args.get('query','').strip():
        return False
    value = args.get('value',0)
    op = args.get('action')
    return type(value) is int and (
        (op in ('on','off') and value == 0) or
        (op == 'brightness' and 1 <= value <= 100) or
        (op == 'color_temperature' and 1000 <= value <= 10000))


def light(api, devices, spec_for, args):
    if not valid_light(args):
        return {'error':'请检查灯具名称、操作和数值。'}
    room, household = args.get('room','').strip(), args.get('home','').strip()
    matches = [d for d in devices if args['query'].strip() in (d.name,d.alias)
               and (not room or d.room_name == room) and (not household or d.home_name == household)]
    if len(matches) != 1:
        return {'error':'需要唯一的灯具全名，重名时请指定家庭和房间。未执行。'}
    d = matches[0]
    if not primary_light(d):
        return {'error':'该设备没有主灯规格。未执行。'}
    if not d.online:
        return {'error':'灯具离线，未执行。'}
    op = args['action']
    power = op in ('on','off')
    target = (op == 'on') if power else args['value']
    prop = 'on' if power else op.replace('_','-')
    props = [p for p in spec_for(d).properties if p.service=='light' and p.name==prop]
    if len(props)!=1 or not props[0].writable or not props[0].readable:
        return {'error':'没有可安全操作的唯一主灯属性。未执行。'}
    p = props[0]
    if power:
        if p.format!='bool':
            return {'error':'灯光开关规格不匹配。未执行。'}
    else:
        limits = p.value_range
        unit = 'kelvin' if op=='color_temperature' else 'percentage'
        if (p.unit != unit or not limits or len(limits)!=3 or limits[2]<=0 or
            not limits[0]<=target<=limits[1] or (target-limits[0])%limits[2]):
            return {'error':'请按灯具的单位、范围和步长设置。未执行。',
                    'range':limits, 'unit':p.unit}
    key = {'did':d.did, 'siid':p.siid, 'piid':p.piid}
    def match(rows):
        if len(rows)!=1 or any(rows[0].get(k)!=v for k,v in key.items()):
            return {}
        return rows[0]
    def read():
        row=match(api.get_props([key]))
        v=row.get('value')
        if row.get('code')==0 and type(v) is type(target):
            return v
    before=read()
    if before is None:
        return {'error':'无法读取操作前状态。未执行。'}
    out=dict(device=device(home.summary(d)),property=p.full_name,value=target,verified=True)
    if before==target:
        return dict(out,changed=False)
    try:
        reply=match(api.set_props([dict(key,value=target)]))
        if reply.get('code') in (0,1):
            for delay in (0.35,0.9,1.5):
                time.sleep(delay)
                if read()==target:
                    return dict(out,changed=True)
    except Exception:
        pass
    return {'verified':False,'error':'无法确认灯具是否已改变，请查状态，不要自动重复执行。'}


def control_light(args):
    prof = home.profile()
    with home.Session(prof,timeout=home.TIMEOUT) as session, home.SpecStore(prof,timeout=home.TIMEOUT) as store:
        api=home.CloudApi(session)
        reg=home.Registry(api.fetch_all(),prof.read_aliases())
        result=light(api,home.find(reg),lambda d: store.get(d.urn),args)
    return int('error' in result),dict(result,source='xiaomi_cloud',queried_at=home.stamp())


def run(argv, stdin):
    if argv not in ([], ['--check'], ['--refresh-if-due']):
        return fail('request')
    if not argv:
        request = parse(stdin.readline(MAX_INPUT + 1))
        if not request:
            return fail('request')
    try:
        with exclusive():
            if argv == ['--refresh-if-due']:
                return refresh()
            if argv == ['--check']:
                return query('mijia_devices', {}, check=True)
            if request[0] == 'mijia_automation':
                from automation_runtime import handle
                return handle(request[1])
            if request[0] == 'mijia_light':
                return control_light(request[1])
            return query(*request)
    except BlockingIOError:
        return fail('busy')
    except PermissionError:
        return fail('permission')
    except NotAuthenticated:
        return fail('auth')
    except NetworkError:
        return fail('network')
    except CloudError as error:
        if error.code in (400, 401, 403, -6) or 'auth login' in (error.hint or ''):
            return fail('auth')
        return fail('cloud')
    except Exception:
        return fail('local')


if __name__ == '__main__':
    os.umask(0o077)
    # mi-home-cli 0.1.3 refreshes via an HTTPS URL containing private parameters.
    # Don't allow library debug output or tracebacks to reach the journal.
    logging.disable(logging.CRITICAL)
    with open(os.devnull, 'w') as quiet, contextlib.redirect_stdout(quiet), contextlib.redirect_stderr(quiet):
        code, result = run(sys.argv[1:], sys.stdin.buffer)
    print(json.dumps(result, ensure_ascii=True, allow_nan=False, separators=(',', ':')))
    sys.exit(code)
