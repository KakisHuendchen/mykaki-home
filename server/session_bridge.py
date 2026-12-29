"""The single-user portable runtime can use its scene login for device calls.

Only the two transport factories change. Registry resolution, MIoT specs, operation
policy, conflict checks, typed writes and read-back remain in the original worker.
No login material is handled by Python or passed through tool arguments.
"""
from contextlib import AbstractContextManager
from functools import partial
import json
import subprocess

from mi_home_cli.core.registry import Device
from mi_home_cli.errors import CloudError, NetworkError, NotAuthenticated


class Session(AbstractContextManager):
    def __init__(self, runtime, profile, *, timeout):
        self.runtime = runtime
        self.profile = profile
        self.timeout = max(12, min(25, timeout * 3))
        self.devices = {}

    def __exit__(self, *args):
        self.devices.clear()

    def _request(self, op, **fields):
        rt = self.runtime
        data = json.dumps(dict(op=op, **fields), allow_nan=False).encode()
        if len(data) > 65536:
            raise ValueError('设备参数过长。')
        try:
            child = subprocess.run(
                [rt.NODE, str(rt.ROOT/'session_bridge.mjs')], input=data, cwd=rt.ROOT,
                timeout=self.timeout, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                env=dict(PATH='/usr/bin:/bin', HOME=str(rt.DATA), LANG='C.UTF-8',
                         MIJIA_DATA_DIR=str(rt.PROFILE), MIJIA_REGION='cn'))
        except (OSError, subprocess.TimeoutExpired):
            raise NetworkError('设备请求未确认。') from None
        if child.returncode or len(child.stdout) > 4_194_304:
            raise CloudError('无法确认设备响应。')
        response = json.loads(child.stdout)
        if response.get('error') == 'auth':
            raise NotAuthenticated()
        if response.get('error') == 'network':
            raise NetworkError('设备请求未确认。')
        if response.get('ok') is not True:
            raise CloudError('无法确认设备响应。')
        return response['result']

    def fetch_all(self):
        return self._registry(self._request('inventory'))

    def household(self):
        result = self._request('household')
        return dict(self._registry(result['rows']), uid=result['uid'])

    def _registry(self, rows):
        devices = {}
        for row in rows:
            did = row['did']
            if (not did or did in devices or type(row['online']) is not bool or
                    any(type(row[key]) is not str for key in
                        ('did','name','model','urn','home_id','home_name','room_id','room_name'))):
                raise CloudError('设备清单不完整或设备归属不唯一。')
            devices[did] = row
        self.devices = devices
        return {'devices': devices}

    def _target(self, did):
        row = self.devices.get(did)
        if not row or not row['online'] or not row['urn'].startswith('urn:miot-spec-v2:device:'):
            raise CloudError('没有唯一的可用设备。')
        return row

    def get_props(self, params):
        if not params:
            return []
        d = self._target(params[0]['did'])
        if any(p['did'] != d['did'] or set(p) != {'did','siid','piid'} for p in params):
            raise ValueError('一次只能读取一台已绑定的设备。')
        return self._request('read', device=d, keys=[dict(siid=p['siid'], piid=p['piid']) for p in params])

    def _write(self, row, args):
        # Reuse the same policy even for legacy light calls. The regular
        # dispatch path refreshed the MIoT spec before obtaining this plan.
        import device_ops as ops
        with ops.devices.home.SpecStore(self.profile, timeout=ops.devices.home.TIMEOUT) as store:
            spec = store.get(row['urn'])
            plan = ops._dispatch(None, Device.load(row), spec, 'preview', args)
        if plan['operation'] != args['operation']:
            raise ValueError('设备操作已变化。')
        return plan

    def set_props(self, params):
        p, = params
        row = self._target(p['did'])
        plan = self._write(row, dict(operation=f"p.{p['siid']}.{p['piid']}", value=p['value']))
        return self._request('write', device=row, siid=p['siid'], piid=p['piid'],
                             name=plan['name'], value=plan['value'])

    def call_action(self, did, siid, aiid, values):
        row = self._target(did)
        plan = self._write(row, dict(operation=f'a.{siid}.{aiid}', inputs=values))
        return self._request('action', device=row, siid=siid, aiid=aiid,
                             name=plan['name'], inputs=plan['inputs'])


def _api(session):
    if not isinstance(session, Session):
        raise RuntimeError('米家设备登录方式不一致。')
    return session


def enable(runtime):
    """Call exactly once at startup in a single-owner portable process."""
    home = runtime.devices.home
    home.Session = partial(Session, runtime)
    home.CloudApi = _api
