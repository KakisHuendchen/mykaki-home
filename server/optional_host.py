"""Private automation companion. A single account and a single scheduler per instance."""
import asyncio
import json
import os
import re
import secrets
import stat
import time
from pathlib import Path

PROTOCOL = 'mykaki-home/1'
PATH = '/mykaki/v1'
KEY = 'pairing-key'
IDENTITY = 'host-instance'
MAX_BODY = 8192


def _value(root, name, length, pattern, init):
    file = root / name
    if init and not file.exists():
        fd = os.open(file, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, 'wb') as stream:
            data = (secrets.token_hex(16) if name == IDENTITY else secrets.token_urlsafe(32))
            stream.write(data.encode('ascii') + b'\n')
    info = file.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid()
            or info.st_mode & 0o077 or info.st_size != length+1):
        raise PermissionError('Invalid host configuration')
    with file.open('rb') as f:
        value = f.read(length+1)
    if not re.fullmatch(pattern + b'\n', value):
        raise PermissionError('Invalid host configuration')
    return value[:-1]


def credentials(root: Path, init=False):
    if not root.is_absolute() or root.resolve() != root or not root.is_dir():
        raise PermissionError('Private directory required')
    st = root.stat()
    if st.st_uid != os.geteuid() or st.st_mode & 0o077:
        raise PermissionError('Private directory required')
    if (root/'server-link.json').exists() or (root/'server-link.json').is_symlink():
        raise ValueError('请为自托管服务使用单独的数据目录，不能串联其他服务器。')
    instance = _value(root, IDENTITY, 32, rb'[0-9a-f]{32}', init).decode('ascii')
    token = _value(root, KEY, 43, rb'[a-zA-Z0-9_-]{43}', init)
    return instance, token


def _decode(data):
    def unique(pairs):
        obj = dict(pairs)
        if len(obj) != len(pairs):
            raise ValueError
        return obj
    req = json.loads(data.decode('utf-8'), object_pairs_hook=unique)
    if type(req) is not dict or set(req) != {'name','args'} or type(req['args']) is not dict:
        raise ValueError
    name, args = req['name'], req['args']
    if name == 'handshake' and not args:
        return name, args
    if name not in ('mijia_devices','mijia_state','mijia_automation'):
        raise ValueError
    import worker
    if worker.parse(data) is None:
        raise ValueError
    return name, args


class Service:
    """Only the explicit server entry point can schedule fallback work."""
    def __init__(self, instance, key, dispatch, tick, signed_in=None):
        self.instance = instance
        self.authorization = b'Bearer ' + key
        self.dispatch = dispatch
        self.tick = tick
        self.signed_in = signed_in
        self.task = None
        self.last_ok = None
        self.stopping = asyncio.Event()

    async def schedule(self):
        # Do not run a missed minute after boot. Engine.tick also records each
        # minute in SQLite before any command, including across a restart.
        while not self.stopping.is_set():
            delay = (4 - time.time()) % 60
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=max(delay,0.05))
                return
            except asyncio.TimeoutError:
                pass
            if self.stopping.is_set():
                return
            try:
                code = await asyncio.to_thread(self.tick)
                self.last_ok = time.monotonic() if code == 0 else None
            except Exception:
                self.last_ok = None

    async def lifespan(self, receive, send):
        while True:
            message = await receive()
            if message['type'] == 'lifespan.startup':
                if self.task is not None:
                    raise RuntimeError('already running')
                self.last_ok = time.monotonic()
                self.task = asyncio.create_task(self.schedule())
                await send({'type':'lifespan.startup.complete'})
            elif message['type'] == 'lifespan.shutdown':
                self.stopping.set()
                if self.task is not None:
                    await self.task
                await send({'type':'lifespan.shutdown.complete'})
                return

    def healthy(self):
        return bool(self.task and not self.task.done() and not self.stopping.is_set() and
                    self.last_ok is not None and time.monotonic() - self.last_ok < 135)

    async def __call__(self, scope, receive, send):
        if scope['type'] == 'lifespan':
            return await self.lifespan(receive,send)
        if scope['type'] != 'http':
            return await send({'type':'websocket.close','code':1008})

        async def reply(status, result=None):
            headers = [(b'content-type',b'application/json'),(b'cache-control',b'no-store')]
            if status == 200:
                headers.append((b'x-mykaki-instance', self.instance.encode('ascii')))
            try:
                body = json.dumps(result or {'ok':False}, allow_nan=False, ensure_ascii=False,
                                  separators=(',',':')).encode()
            except (ValueError, TypeError, RecursionError):
                status, body = 500, b'{"ok":false}'
            await send({'type':'http.response.start','status':status,'headers':headers})
            await send({'type':'http.response.body','body':body})

        headers = [(k.lower(),v) for k,v in scope['headers']]
        def values(name):
            return [v for k,v in headers if k == name]

        if (scope.get('path') != PATH or scope.get('method') != 'POST' or
                scope.get('query_string') or values(b'origin') or values(b'cookie')):
            return await reply(404)
        auth = values(b'authorization')
        if len(auth) != 1 or not secrets.compare_digest(auth[0],self.authorization):
            return await reply(401)
        content = values(b'content-type')
        if len(content) != 1 or content[0].split(b';')[0].strip().lower() != b'application/json':
            return await reply(415)
        body = bytearray()
        try:
            async with asyncio.timeout(8):
                while True:
                    chunk = await receive()
                    if chunk['type'] != 'http.request':
                        return
                    body.extend(chunk.get('body',b''))
                    if len(body) > MAX_BODY:
                        return await reply(413)
                    if not chunk.get('more_body'):
                        break
            name,args = _decode(bytes(body))
        except (ValueError, TypeError, TimeoutError, RecursionError):
            return await reply(400)
        pin = values(b'x-mykaki-instance')
        if pin != [self.instance.encode()] and (name != 'handshake' or pin):
            return await reply(409)
        healthy = self.healthy()
        if name == 'handshake':
            try:
                ready = healthy and (self.signed_in is None or await asyncio.to_thread(self.signed_in) is True)
            except Exception:
                ready = False
            return await reply(200, dict(ok=True,protocol=PROTOCOL,native_first=True,
                                         scheduler=healthy,ready=ready,instance=self.instance))
        if not healthy and args.get('op') in ('create','preview','resume'):
            return await reply(200,dict(ok=False,status='unavailable',source='mykaki_rules',
                                        error='服务器调度器未就绪，本次没有创建或恢复规则。'))
        try:
            result = await asyncio.to_thread(self.dispatch,name,args)
        except Exception:
            return await reply(500)
        return await reply(200,result)
