"""Optional, single-owner Yiyu connection, selected only during local setup."""
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import tempfile
from urllib.parse import urlsplit

import httpx


class LinkError(Exception):
    """Configuration errors contain only safe, fixed text."""


_FILE = 'server-link.json'
_HEADER = 'X-Mykaki-Instance'
_MAX_REPLY = 262144
_OPS = ('preview', 'create', 'check', 'list', 'pause', 'resume', 'delete',
        'overview','memory_list','memory_write','diagnose','audit',
        'device_capabilities', 'device_read', 'device_preview', 'device_execute')
_URL_ERROR = '请填写 HTTPS 服务器根地址或以 /mcp 结尾的地址，不能包含账号、参数或片段。'
_BAD_FILE = '服务器配置异常或权限不正确，已停止。请检查独立数据目录内的 server-link.json。'
_UNCONFIRMED = '未确认服务器返回的结果。请先核对设备或规则，不要重复提交或另建自动化。'


def _endpoint(url):
    if (type(url) is not str or not 1 <= len(url) <= 1024 or
            not re.fullmatch(r'[A-Za-z0-9:./_\[\]~-]+', url)):
        raise LinkError(_URL_ERROR)
    try:
        parts = urlsplit(url)
        host = parts.hostname or ''
        port = parts.port
        if ':' in host:
            authority = '[' + str(ipaddress.IPv6Address(host)) + ']'
        else:
            if not re.fullmatch(r'[a-z0-9.-]{1,253}', host) or any(
                    not label or len(label) > 63 or label.startswith('-') or label.endswith('-')
                    for label in host.split('.')):
                raise ValueError
            authority = host
        if port is not None:
            if not port:
                raise ValueError
            authority += ':' + str(port)
        if authority != parts.netloc.lower():
            raise ValueError
        if parts.scheme != 'https' and not (
                parts.scheme == 'http' and host in ('127.0.0.1', 'localhost', '::1')):
            raise ValueError
        path = parts.path.removesuffix('/')
        if path and (not path.endswith('/mcp') or
                     any(item in ('', '.', '..') for item in path.split('/')[1:])):
            raise ValueError
        return parts.scheme + '://' + authority + path.removesuffix('/mcp') + '/mykaki/v1'
    except ValueError:
        raise LinkError(_URL_ERROR) from None


def _private(info, directory=False):
    valid = stat.S_ISDIR(info.st_mode) if directory else (
        stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
    if not valid or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise LinkError(_BAD_FILE)


@contextmanager
def _lock(root, changing):
    """Do not change the paired server during a desktop request."""
    try:
        _private(root.lstat(), True)
        fd = os.open(root/'.server-link.lock',
                     os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
        try:
            _private(os.fstat(fd))
            mode = fcntl.LOCK_EX if changing else fcntl.LOCK_SH
            fcntl.flock(fd, mode | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)
    except BlockingIOError:
        raise LinkError('正在处理服务器请求或修改连接，请稍后再设置。') from None
    except OSError:
        raise LinkError(_BAD_FILE) from None


def _allowed(name, args):
    if type(args) is not dict or type(name) is not str:
        return False
    if name == 'handshake':
        return not args
    if name == 'mijia_automation':
        op = args.get('op')
        if op == 'audit':
            return (set(args) == {'op','scope','home'} and args['scope'] in ('rules','usage')
                    and type(args['home']) is str and len(args['home']) <= 100)
        if op in ('diagnose','check','pause','resume','delete'):
            return set(args) == {'op','rid'} and isinstance(args['rid'],str) and bool(re.fullmatch('[0-9a-f]{8}',args['rid']))
        return op in _OPS
    return (name in ('mijia_devices','mijia_state') and
            all(k in ('query','room','home') and type(v) is str and len(v) <= 100
                for k, v in args.items()) and
            (name != 'mijia_state' or bool(args.get('query', '').strip())))


def _hosting(root):
    identity = root/'host-instance'
    return identity.is_symlink() or identity.exists()


@contextmanager
def direct(root):
    """Keep the direct route fixed until a desktop operation has finished."""
    with _lock(root, False):
        if _hosting(root) or load(root) is not None:
            raise LinkError('服务器配置已改变，请重新打开插件。')
        yield


@contextmanager
def provisioning(root):
    """Prevent desktop work or pairing while initializing a host."""
    with _lock(root, True):
        if load(root) is not None:
            raise LinkError('此目录已配对其他服务器，请为服务端选择独立数据目录。')
        if not _hosting(root):
            _check_local(root)
        yield


def _handshake(data):
    return (data.get('ok') is True and data.get('protocol') == 'mykaki-home/1' and
            data.get('native_first') is True and data.get('scheduler') is True and
            data.get('ready') is True and type(data.get('instance')) is str and
            re.fullmatch('[0-9a-f]{32}', data['instance']))


@dataclass(frozen=True, repr=False)
class Link:
    url: str
    token: str = field(repr=False)
    instance: str
    root: Path = field(repr=False)

    def request(self, name, args):
        try:
            with _lock(self.root, False):
                if load(self.root) != self:
                    raise LinkError('服务器配置已改变，请重新打开插件。')
                return self._send(name, args)
        except LinkError as exc:
            return dict(ok=False, status='unknown', error=str(exc))

    def _send(self, name, args):
        """Exactly one POST. Never replay or choose another route on failure."""
        invalid = dict(ok=False, status='invalid', error='操作或参数无效，未发送。')
        unknown = dict(ok=False, status='unknown', error=_UNCONFIRMED)
        if not _allowed(name, args) or (not self.instance and name != 'handshake'):
            return invalid
        try:
            payload = json.dumps(dict(name=name, args=args), ensure_ascii=False,
                                 allow_nan=False, separators=(',', ':')).encode()
        except (ValueError, TypeError, RecursionError):
            return invalid
        if len(payload) >= 8192:
            return invalid
        headers = {'Authorization': 'Bearer ' + self.token, 'Content-Type': 'application/json',
                   'Accept': 'application/json', 'Accept-Encoding': 'identity'}
        if self.instance:
            headers[_HEADER] = self.instance
        try:
            with httpx.Client(trust_env=False, follow_redirects=False,
                              timeout=httpx.Timeout(65, connect=8)) as client:
                with client.stream('POST', _endpoint(self.url), headers=headers, content=payload) as reply:
                    if (reply.status_code != 200 or
                            reply.headers.get('content-type','').split(';')[0].strip().lower() != 'application/json' or
                            reply.headers.get('content-encoding','identity').lower() != 'identity' or
                            (self.instance and reply.headers.get(_HEADER) != self.instance)):
                        return unknown
                    raw = bytearray()
                    for chunk in reply.iter_bytes():
                        if len(raw) + len(chunk) > _MAX_REPLY:
                            return unknown
                        raw.extend(chunk)
            data = json.loads(raw.decode('utf-8'))
            if type(data) is not dict or self.token in json.dumps(data, allow_nan=False):
                return unknown
            if name == 'handshake':
                if not _handshake(data) or (self.instance and data['instance'] != self.instance):
                    return unknown
            elif data.get('source') != ('mykaki_rules' if name == 'mijia_automation' else 'xiaomi_cloud'):
                if data.get('reason') not in ('auth','busy','request','network','cloud','permission','spec','local'):
                    return unknown
                return dict(ok=False, status=data['reason'], error='服务器未能处理请求，请检查登录或设备状态。')
            return data
        except (httpx.HTTPError, OSError, ValueError, RecursionError, LinkError):
            return unknown


def _validate(url, token):
    _endpoint(url)
    if type(token) is not str or not re.fullmatch(r'[a-zA-Z0-9_-]{43}', token):
        raise LinkError('请输入来自自己服务器的完整连接密钥。')


def load(root: Path) -> Link | None:
    """Only an absent file means a direct, native-only installation."""
    try:
        _private(root.lstat(), True)
        try:
            fd = os.open(root/_FILE, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        except FileNotFoundError:
            return None
        with os.fdopen(fd, 'rb') as stream:
            _private(os.fstat(fd))
            blob = stream.read(4097)
        if len(blob) > 4096:
            raise LinkError(_BAD_FILE)
        data = json.loads(blob)
        if type(data) is not dict or set(data) != {'url','token','instance'}:
            raise LinkError(_BAD_FILE)
        _validate(data['url'], data['token'])
        if not re.fullmatch('[0-9a-f]{32}', data['instance']):
            raise LinkError(_BAD_FILE)
        return Link(**data, root=root)
    except (OSError, TypeError, ValueError, RecursionError):
        raise LinkError(_BAD_FILE) from None


def _check_rules(rows):
    for item in rows:
        if (type(item) is not dict or item.get('route') not in ('native','local') or
                item.get('state') not in ('active','paused','waiting','blocked','missing','rejected') or
                (item['route'] == 'local' and item['state'] not in ('paused','rejected'))):
            raise LinkError('先核对未确认的规则，并暂停原主机托管的规则，再更换或解除连接。')


def _check_local(root):
    database = root/'automation.sqlite3'
    try:
        info = database.lstat()
    except FileNotFoundError:
        return
    _private(info)
    try:
        with closing(sqlite3.connect(database.absolute().as_uri()+'?mode=ro',uri=True,timeout=2)) as db:
            _check_rules(dict(route=route,state=state)
                         for route,state in db.execute('SELECT route,state FROM rules'))
    except sqlite3.Error:
        raise LinkError('无法只读核对本机规则，已保留原配置。') from None


def _check_previous(link, force):
    result = link._send('mijia_automation', {'op':'list'})
    if (result.get('ok') is not True or result.get('status') != 'listed' or
            type(result.get('rules')) is not list):
        if force and result.get('status') == 'unknown':
            return
        raise LinkError('无法核对原服务器，已保留原配置。离线解除绑定前请先确认旧服务不再执行规则。')
    _check_rules(result['rules'])


def configure(root: Path, url: str, token: str, *, force=False) -> dict:
    """Called only from the trusted local setup utility, never through an MCP tool."""
    if type(url) is not str or type(token) is not str or type(force) is not bool:
        raise LinkError(_URL_ERROR)
    clearing = not url and not token
    if not clearing:
        if force:
            raise LinkError('强制解除只适用于离线解绑。')
        _validate(url, token)
    with _lock(root, True):
        if _hosting(root):
            raise LinkError('此目录已用作自托管服务器，请为桌面端选择独立数据目录。')
        previous = load(root)
        path = root/_FILE
        if clearing:
            if previous:
                _check_previous(previous, force)
                path.unlink()
            return dict(ok=True, mode='native_only')
        if previous is None:
            _check_local(root)
        new = Link(url, token, '', root)._send('handshake', {})
        if not _handshake(new):
            raise LinkError('未连接到已就绪的服务器，请核对地址、连接密钥、米家登录和调度服务。')
        if previous and previous.instance != new['instance']:
            _check_previous(previous, False)
        with tempfile.NamedTemporaryFile(dir=root, mode='w', delete=False) as tmp:
            temp = Path(tmp.name)
            try:
                os.fchmod(tmp.fileno(), 0o600)
                json.dump(dict(url=url, token=token, instance=new['instance']),tmp)
                tmp.flush()
                os.fsync(tmp.fileno())
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
    return dict(ok=True, mode='server')
