"""Resolve household context from one signed inventory, never from tool IDs."""
from collections import Counter
from contextlib import closing
import json
import re

import automation_devices as devices
import home_memory
import session_bridge


def inventory():
    home = devices.home
    prof = home.profile()
    with home.Session(prof, timeout=home.TIMEOUT) as session:
        api = home.CloudApi(session)
        data = api.household() if isinstance(api, session_bridge.Session) else api.fetch_all()
        reg = home.Registry(data, prof.read_aliases())
        return reg.uid, list(home.find(reg))


def select(uid, rows, home):
    if not isinstance(home, str) or len(home) > 100 or not re.fullmatch('[1-9][0-9]*', str(uid)):
        raise devices.InputError('当前登录未能核实账号。请核实米家登录。')
    choices = {(str(d.home_id), d.home_name) for d in rows if not home or d.home_name == home}
    if len(choices) != 1:
        raise devices.InputError('请指定唯一的米家家庭。若家庭同名，请先在米家区分。')
    hid, title = choices.pop()
    if not re.fullmatch('[1-9][0-9]*', hid) or not title:
        raise devices.InputError('无法核实完整家庭。单独分享的设备不能作为一个家庭保存。')
    return hid, title, [d for d in rows if str(d.home_id) == hid and d.home_name == title]


def _coverage(rows):
    # Only candidates. No capability probes, state requests or history scans.
    rooms = {}
    ids = {}
    for d in rows:
        ids.setdefault(d.room_name or '未分配', set()).add(d.room_id)
    for d in rows:
        room = d.room_name or '未分配'
        bucket = rooms.setdefault(room, dict(count=0, offline=0, candidates=[]))
        bucket['count'] += 1
        bucket['offline'] += int(d.online is False)
        if len(ids[room]) != 1 or not d.room_name or not d.room_id:
            bucket['ambiguous_room'] = True
            continue
        urn = (d.urn or '').split(':')
        kind = urn[3] if len(urn) > 3 else ''
        if kind.endswith('sensor') or d.model == devices._PIR:
            if len(bucket['candidates']) < 20:
                bucket['candidates'].append(dict(name=d.name, category=kind or 'motion-sensor'))
    return rooms


def _review(engine, title, room, rows):
    """A conservative list of related managed rules. Do not mutate or infer consent."""
    if not room or not engine:
        return []
    known = {d.did for d in rows}
    result = []
    with closing(engine._open()) as db:
        for rec in db.execute("SELECT rid,body FROM rules WHERE route='native' AND state<>'rejected'"):
            rule = json.loads(rec['body'])
            if rule.get('home') != title or rule['target']['did'] not in known:
                continue
            extra = rule.get('native_extra', {})
            refs = [rule['target'], rule.get('sensor')] + [a['target'] for a in extra.get('actions', [])]
            refs += [c['sensor'] for c in extra.get('conditions', [])]
            if any(ref and ref.get('room') == room for ref in refs):
                result.append(rec['rid'])
    return result


def context(op, args, root, backend, engine=None):
    args = args.copy()
    home = args.pop('home', '')
    room = args.get('room', '')
    if (op == 'overview' and args) or (op == 'memory_list' and args.keys() - {'room', 'kind'}):
        raise devices.InputError('只读操作参数无效。')
    if op == 'audit' and (set(args) != {'scope'} or args['scope'] not in ('rules','usage')):
        raise devices.InputError('本次检查缺少有效授权范围，未读取。')
    if op == 'memory_write' and args.get('operation') not in ('save','delete'):
        raise devices.InputError('请指定要保存或删除的记忆。')
    uid, rows = inventory()
    hid, title, rows = select(uid, rows, home)
    if op == 'audit':
        # Use the same inventory for all rules. Never request any device state.
        inventory_rows = [dict(did=str(d.did),name=d.name,online=d.online,
                               room=d.room_name, model=d.model,home_id=hid) for d in rows]
        result = backend.native('audit',dict(home_id=hid,home=title,account_id=str(uid),
                                              scope=args['scope'],devices=inventory_rows))
        return dict(result,ok=result.get('status') == 'audit')
    if op == 'overview':
        repeated = Counter((d.room_name, d.name) for d in rows)
        return dict(ok=True, home=title, rooms=_coverage(rows), devices=len(rows),
                    ambiguous=[dict(room=r, name=n) for (r,n), count in repeated.items() if count > 1][:30],
                    note='仅概况。传感器为候选，须另查联动卡。重名或重复仅为线索，不能据此修改规则。')
    affected = _review(engine, title, room, rows) if op == 'memory_write' else []
    result = home_memory.handle(root, str(uid), hid, rows, args)
    if result.get('ok'):
        result.update(home=title)
        if op == 'memory_write':
            result.update(review_candidates=affected, note='记忆已更新。仅列出同房间可能受影响的托管规则，未改动自动化。')
    return result


def diagnose(engine, backend, rid):
    with closing(engine._open()) as db:
        row = engine._get(db, rid)
    if not row or row['route'] != 'native' or not row['native']:
        return dict(ok=False, status='unbound', note='需要已绑定的米家规则短码，未查日志。')
    rule = json.loads(row['body'])
    uid, rows = inventory()
    hid, _, family = select(uid, rows, rule['home'])
    if len([d for d in family if d.did == rule['target']['did']]) != 1:
        return dict(ok=False, status='conflict', note='无法核实原目标设备，未查日志。')
    result = backend.native('diagnose', rule, rid, row['native'],
                            scope=dict(account_id=str(uid), home_id=hid))
    return dict(result, ok=result.get('status') == 'history')


def checked_audit(raw, scope):
    """Allow only ephemeral ordinals, summaries and aggregate counts across the boundary."""
    invalid = dict(status='unknown',note='无法核实本次检查结果，未改动任何规则。')
    if not isinstance(raw, dict) or scope not in ('usage','rules'):
        return invalid
    status = raw.get('status')
    if status in ('conflict','unavailable','too_large'):
        return dict(status=status,note='无法完整核对家庭或超出本次报告容量，未修改。')
    if status != 'audit' or set(raw) != {'status','usage','note','total','enabled','rules','findings'}:
        return invalid
    usage = raw['usage']
    if usage not in (('ok','unavailable') if scope == 'usage' else ('not_requested',)):
        return invalid
    rules, findings = raw['rules'], raw['findings']
    if (type(rules) is not list or len(rules)>1000 or type(findings) is not list or len(findings)>120 or
            type(raw['total']) is not int or len(rules)!=raw['total'] or type(raw['enabled']) is not int or
            type(raw['note']) is not str or len(raw['note'])>500):
        return invalid

    def references(refs):
        return type(refs) is list and all(type(i) is int and 1<=i<=len(rules) for i in refs)

    keys = {'no','name','enabled','summary','callers','flags'}
    flags = ('missing_scene','infrared','unlisted','offline','parked','referenced','same_name','not_seen')
    if usage == 'ok':
        keys.add('records')
    for no, row in enumerate(rules,1):
        if (type(row) is not dict or set(row)!=keys or type(row['no']) is not int or row['no']!=no or
                type(row['enabled']) is not bool or not references(row['callers']) or
                type(row['name']) is not str or len(row['name'])>100 or
                type(row['summary']) is not str or len(row['summary'])>400 or
                type(row['flags']) is not list or any(f not in flags for f in row['flags']) or
                type(row.get('records',0)) is not int or not 0<=row.get('records',0)<=1000 or
                ('not_seen' in row['flags'] and row.get('records')!=0)):
            return invalid
    if sum(r['enabled'] for r in rules)!=raw['enabled'] or sum(r.get('records',0) for r in rules)>1000:
        return invalid
    for issue in findings:
        if (type(issue) is not dict or set(issue)!={'refs','code','severity','detail'} or
                issue['code'] not in ('duplicate','opposite','different_value','scene_cycle','device_cycle',
                                      'contradiction','limited','long_delay','label_mismatch','test_name') or issue['severity'] not in ('high','review','info') or
                not references(issue['refs']) or type(issue['detail']) is not str or len(issue['detail'])>300):
            return invalid
    if len(json.dumps(raw, ensure_ascii=True))>248000:
        return dict(status='too_large')
    return raw
