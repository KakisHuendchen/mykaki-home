"""Final checks shared by desktop and paired owners, under the worker lock."""
from contextlib import closing
import hashlib
import json
import re
import secrets
import time

import automation_devices as devices
from automation_engine import _actions, _conditions

LIFETIME = 600


def evaluate(engine, op, params):
    mode = params.pop('mode', 'native_only')
    if mode not in ('auto', 'native_only', 'native_disabled'):
        raise devices.InputError('执行模式无效。')
    token = params.pop('preview_id', None)
    if op == 'preview' and token is not None:
        raise devices.InputError('预览无需提供旧编号。')
    hold = params.pop('respect_manual_off', False)
    order = params.pop('either_order', False)
    if type(hold) is not bool or type(order) is not bool:
        raise devices.InputError('请核实手动优先和触发顺序要求。')
    if hold or order:
        reason = ('当前米家写入工具无法保证手动关闭后本轮不再启动。' if hold else
                  '当前米家组合条件只有首项触发，不能保证两种先后顺序都响应。')
        return dict(ok=False, status='unsupported', note=reason + '未创建，未转交服务器。')
    rule = dict(devices.resolve(params), mode='native_only' if mode == 'auto' else mode)
    evidence = params.get('presence')
    signals = _conditions(rule)
    if any(devices._human_input(c['sensor']) for c in signals) and not evidence:
        raise devices.InputError('有人体信号，请明确移动、在场或本人。不能从移动推断本人或停留。')
    key = _binding(rule, evidence)
    if op == 'create' and not _consume(engine, token, key):
        return dict(ok=False, status='preview_required',
                    note='缺少匹配的预览、编号已使用或已过期。未提交。先核对已有记录，勿自动重发。')
    out = engine.run(op, rule)
    if op == 'preview' and out.get('ok') and out.get('status') == 'preview':
        out['note'] = ('仅预览，未写入。按此方案提交后在米家保持停用。' if rule['mode'] == 'native_disabled'
                       else '仅预览，未写入。按此方案提交后将尝试在米家启用，须回读核对。')
        out.update(preview_id=_issue(engine, key), valid_for_seconds=LIFETIME)
        notes = []
        if evidence == 'movement':
            notes.append('同屋移动可能来自家人或访客，不能确认是谁或是否停留。')
            if any(devices._air_conditioner(a['target']) or
                   a['target'].get('property','').startswith('curtain.') for a in _actions(rule)):
                notes.append('涉及空调或窗帘，仅在已明确接受任何人移动时提交。')
        if signals and not rule.get('at'):
            notes.append('手动调整后，再次触发仍可能执行原操作。')
        if len(signals) > 1 and not rule.get('at') and rule.get('native_extra',{}).get('logic') == 'all':
            notes.append('只有第一项变化触发，后续条件只在触发时检查。')
        if notes:
            out['limitations'] = notes
    return out


def _binding(rule, evidence):
    data = json.dumps([rule, evidence], sort_keys=True, allow_nan=False, separators=(',', ':'))
    return hashlib.sha256(data.encode()).hexdigest()


def _issue(engine, digest):
    # No names, device IDs, user text, observations or rule bodies in this cache.
    token = secrets.token_hex(16)
    now = int(time.time())
    with closing(engine._open()) as db:
        db.execute('CREATE TABLE IF NOT EXISTS previews (id TEXT PRIMARY KEY, digest TEXT, expires INTEGER)')
        db.execute('DELETE FROM previews WHERE expires<=?', (now,))
        db.execute('DELETE FROM previews WHERE rowid NOT IN (SELECT rowid FROM previews ORDER BY rowid DESC LIMIT 31)')
        db.execute('INSERT INTO previews VALUES(?,?,?)', (token, digest, now + LIFETIME))
    return token


def _consume(engine, token, digest):
    if not isinstance(token, str) or not re.fullmatch('[0-9a-f]{32}', token):
        return False
    with closing(engine._open()) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='previews'").fetchone():
            return False
        now = int(time.time())
        cur = db.execute('DELETE FROM previews WHERE id=? AND digest=? AND expires>? AND expires<=?',
                         (token, digest, now, now + LIFETIME))
        return cur.rowcount == 1
