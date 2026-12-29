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

DATA = Path('/var/lib/yiyu-mijia')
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
        if rule.get('native_extra'):
            return False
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

    def native(self, op, rule=None, rid='', native_id='', enabled=None, scope=None):
        if not (PROFILE/'auth.json').is_file():
            return {'status':'unavailable'}
        job = dict(op=op, rule=rule, rid=rid, native_id=native_id, enabled=enabled)
        module = {'audit':'scene_audit.mjs','diagnose':'scene_diagnosis.mjs', 'overview':'scene_overview.mjs'}.get(op,'native_mijia.mjs')
        if op in ('overview','audit'):
            job = dict(op=op, rule=rule)
        if op == 'diagnose':
            job['scope'] = scope
        payload = json.dumps({k:v for k,v in job.items() if v is not None},
                             ensure_ascii=False, allow_nan=False).encode()
        child = subprocess.run([NODE, str(ROOT/module)], input=payload,
             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=35 if op == 'audit' else 17, cwd=ROOT,
             env=dict(PATH='/usr/bin:/bin', HOME=str(DATA), LANG='C.UTF-8',
                      MIJIA_DATA_DIR=str(PROFILE), MIJIA_REGION='cn', RISI_MIJIA_TZ='Asia/Shanghai'))
        if child.returncode or len(child.stdout) > {'catalog':96000,'overview':32000,'audit':106000}.get(op,4096):
            return {'status':'unknown'}
        raw = json.loads(child.stdout)
        if op == 'audit':
            import household
            return household.checked_audit(raw, rule['scope'])
        if op in ('diagnose','overview'):
            allowed = ('status', 'note') if op == 'diagnose' else ('status',)
            if not isinstance(raw, dict):
                return {'status':'unknown'}
            if op == 'diagnose' and raw.get('status') == 'history':
                allowed += ('enabled','records','last_at')
            elif op == 'overview' and raw.get('status') == 'overview':
                allowed += ('total','enabled','names','duplicate_names','duplicate_definitions')
            elif raw.get('status') not in ('missing','unsupported','conflict','unknown','unavailable'):
                return {'status':'unknown'}
            return {key:raw[key] for key in allowed if key in raw}
        if op == 'catalog' and isinstance(raw,dict) and raw.get('status') == 'catalog':
            return {key:raw[key] for key in ('status','actions','triggers')}
        if not isinstance(raw,dict) or raw.get('status') not in {
                'found','missing','unsupported','conflict','unknown','unavailable','ready','rejected','deleted'}:
            return {'status':'unknown'}
        if raw.get('possibleOverlap') is True:
            self.possible_overlap = True
        return {key:raw[key] for key in ('status','native_id','enabled','conflict_reason','possibleOverlap') if key in raw}

    def probe(self, rule, rid, native_id=''):
        return self.native('probe', rule, rid, native_id)

    def create(self, rule, rid):
        return self.native('create', rule, rid)

    def delete(self, rule, rid, native_id):
        return self.native('delete', rule, rid, native_id)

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
                                      or any(x.get('key') == p['name'] for p in result.get('properties', []))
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
        import household
        import plan_guard
        engine = None if op in ('overview','memory_list','audit') else Engine(STORE, backend)
        if op in ('overview', 'memory_list', 'memory_write', 'audit'):
            out = household.context(op, params, DATA, backend, engine)
        elif op == 'diagnose' and set(params) == {'rid'} and isinstance(params['rid'], str) and re.fullmatch('[0-9a-f]{8}',params['rid']):
            out = household.diagnose(engine, backend, params['rid'])
        elif op in ('preview','create'):
            out = plan_guard.evaluate(engine, op, params)
        elif op in ('check','pause','resume','delete') and set(params)=={'rid'} and re.fullmatch('[0-9a-f]{8}',str(params['rid'])):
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
    if getattr(backend, 'possible_overlap', False) is True and out.get('ok') and out.get('status') != 'duplicate':
        out['warning'] = '该设备已有同向联动，可能重复执行。'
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
