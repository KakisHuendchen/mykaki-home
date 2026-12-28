"""One local worker, no public port. Native login stays outside the MCP process."""
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import automation_devices as devices
from automation_engine import Engine

DATA = Path('/var/lib/mykaki-home')
STORE = DATA/'automation.sqlite3'
PROFILE = DATA/'mijia-cloud'
NODE = '/usr/bin/node'
TZ = ZoneInfo('Asia/Shanghai')


class Backend:
    read = staticmethod(devices.read)
    fire = staticmethod(devices.fire)

    @staticmethod
    def rejected(rule, rid):
        """Read only the pinned client's local receipts. No write, retry or HTTP.

        Only an explicit rejection of our disabled CREATE can qualify. Never
        generalize it to failed updates, missing receipts, timeouts or 401s.
        """
        folder = PROFILE / 'receipts'
        if not folder.is_dir() or folder.resolve() != folder:
            return False
        exact_name = rule.get('mode') == 'native_disabled' or rule['action'] == 'property' or devices.is_event(rule)
        marker = f'[Risi-{rid}]'
        matches = []
        for path in folder.glob('*.json'):
            info = path.lstat()
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or
                    info.st_uid != os.geteuid() or info.st_mode & 0o022 or info.st_size > 1048576):
                return False
            raw = path.read_text()
            if (rid if exact_name else marker) in raw:
                rec = json.loads(raw)
                if not exact_name or rec.get('error',{}).get('details',{}).get('clientReference') == rid:
                    matches.append(rec)
        if len(matches) != 1:
            return False
        rec = matches[0]
        if (rec.get('status') != 'failed' or rec.get('operation') != 'scene.create' or
                rec.get('error',{}).get('code') != 'API' or
                rec['error'].get('details',{}).get('serverCode') != -401300002 or
                'result' in rec or 'verification' in rec):
            return False
        body = rec['after']
        expected = rule['name'] if exact_name else marker + ' ' + rule['name']
        if (body['name'] != expected or body['enable'] is not False or
                body['scene_id'] != '0'):
            return False
        action, = body['scene_action']['actions']
        payload = action['payload_json']
        prop, = payload['value']
        target = rule['target']
        value = {'on': True, 'off': False}.get(rule['action'],rule['value'])
        if (payload['command'] != 'set_properties' or payload['did'] != target['did'] or
                payload['model'] != target['model'] or type(prop['value']) is not type(value) or
                prop['value'] != value or any(prop[k] != target[k] for k in ('did','siid','piid'))):
            return False
        trigger, = body['scene_trigger']['triggers']
        if rule['at']:
            hour, minute = map(int,rule['at'].split(':'))
            return trigger['src'] == 'timer' and trigger['value_json'] == f'0 {minute} {hour} * * * *'
        sensor = rule['sensor']
        if devices.is_event(rule):
            return (trigger['src'] == 'device' and trigger['extra_json']['did'] == sensor['did'] and
                    trigger['key'] == sensor['property'] and trigger['value_json'] == '')
        return (trigger['src'] == 'device' and trigger['extra_json']['did'] == sensor['did'] and
                trigger['key'] == f"prop.{sensor['siid']}.{sensor['piid']}")

    def native(self, op, rule=None, rid='', native_id='', enabled=None):
        if not (PROFILE/'auth.json').is_file():
            return {'status':'unavailable'}
        job = dict(op=op, rule=rule, rid=rid, native_id=native_id, enabled=enabled)
        payload = json.dumps({k:v for k,v in job.items() if v is not None},
                             ensure_ascii=False, allow_nan=False).encode()
        child = subprocess.run([NODE, str(ROOT/'native_mijia.mjs')], input=payload,
             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=17, cwd=ROOT,
             env=dict(PATH='/usr/bin:/bin', HOME=str(DATA), LANG='C.UTF-8',
                      MIJIA_DATA_DIR=str(PROFILE), MIJIA_REGION='cn', RISI_MIJIA_TZ='Asia/Shanghai'))
        if child.returncode or len(child.stdout) > (96000 if op == 'catalog' else 4096):
            return {'status':'unknown'}
        raw = json.loads(child.stdout)
        if op == 'catalog' and isinstance(raw,dict) and raw.get('status') == 'catalog':
            return {key:raw[key] for key in ('status','actions','triggers')}
        if not isinstance(raw,dict) or raw.get('status') not in {
                'found','missing','unsupported','conflict','unknown','unavailable','ready','rejected'}:
            return {'status':'unknown'}
        if raw.get('possibleOverlap') is True:
            self.possible_overlap = True
        return {key:raw[key] for key in ('status','native_id','enabled') if key in raw}

    def probe(self, rule, rid, native_id=''):
        return self.native('probe', rule, rid, native_id)

    def create(self, rule, rid):
        return self.native('create', rule, rid)

    def switch(self, rule, rid, native_id, enabled):
        return self.native('switch', rule, rid, native_id, enabled)


def device_request(op, params, backend):
    import device_ops
    if op != 'capabilities':
        return device_ops.run(op, params)
    native = params.pop('native', True)
    keyword = params.pop('filter_by', '')
    if type(native) is not bool or not devices._text(keyword):
        raise devices.InputError('设备能力筛选参数无效。')
    keyword = keyword.casefold().strip()
    result = device_ops.run(op, params)
    if not result.get('ok'):
        return result
    if native:
        d = result['device']
        try:
            result['native'] = backend.native('catalog', {k:d[k] for k in ('name','room','home','model')})
        except Exception:
            result['native'] = {'status':'unknown'}
    keys = set()
    for part in ('properties','actions','events'):
        items = result.get(part, [])
        if keyword:
            items = [x for x in items if any(keyword in str(x.get(k,'')).casefold()
                                             for k in ('name','label','key','enum'))]
        keys.update(x['key'] for x in items)
        result[part] = items
    if keyword and result.get('native',{}).get('status') == 'catalog':
        for part in ('actions','triggers'):
            result['native'][part] = [x for x in result['native'][part] if x.get('key') in keys
                                      or keyword in x['name'].casefold() or keyword in x.get('key','').casefold()]
    if len(json.dumps(result)) > 248000:
        return {'ok':False,'error':'设备返回了大量能力，请用 filter_by 按完整属性、服务名称或操作编号查询。'}
    return result


def handle(args):
    params = args.copy()
    op = params.pop('op', '')
    backend = Backend()
    try:
        if op in ('device_capabilities','device_read','device_preview','device_execute'):
            result = device_request(op[7:], params, backend)
            return 0, dict(result, source='mykaki_rules', queried_at=devices.home.stamp())
        engine = Engine(STORE, backend)
        if op in ('preview','create'):
            mode = params.pop('mode','auto')
            if mode not in ('auto','native_only','native_disabled'):
                raise devices.InputError('执行模式无效。')
            rule = devices.resolve(params)
            if mode == 'auto' and (devices.is_event(rule) or (rule['action'] == 'property' and not rule['target'].get('readable'))):
                mode = 'native_only'
            if mode != 'auto':
                rule = dict(rule,mode=mode)
            out = engine.run(op, rule)
        elif op in ('check','pause','resume') and set(params)=={'rid'} and re.fullmatch('[0-9a-f]{8}',str(params['rid'])):
            out = engine.run(op,rid=params['rid'])
        elif op=='list' and not params:
            out = engine.run(op)
            try:
                out['login'] = backend.native('status')['status']
            except Exception:
                out['login'] = 'unknown'
        else:
            raise devices.InputError('未知操作或短码不正确。')
    except devices.InputError as e:
        out = {'ok':False, 'status':'invalid', 'error':str(e)}
    except Exception:
        out = {'ok':False, 'status':'unknown', 'error':'自动化结果未确认，请检查清单，不自动重试。'}
    if getattr(backend, 'possible_overlap', False):
        out['warning'] = '该设备已有触发方式不同的米家联动，偶尔可能在同一分钟执行。'
        if params.get('property') == 'event.motion' and params.get('action') == 'on':
            out['warning'] += '手动关灯后，再次检测到移动时会重新打开。'
    return 0, dict(out,source='mykaki_rules',timezone='Asia/Shanghai')


def tick():
    import logging
    import time
    import worker
    logging.disable(logging.CRITICAL)
    os.umask(0o077)
    if not STORE.exists():
        return 0
    for attempt in range(16):
        try:
            with worker.exclusive():
                Engine(STORE, Backend()).tick(datetime.now(TZ))
                return 0
        except BlockingIOError:
            time.sleep(1)
    return 75


if __name__ == '__main__':
    if sys.argv[1:] != ['--tick']:
        sys.exit(2)
    sys.exit(tick())
