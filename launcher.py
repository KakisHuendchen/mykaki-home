"""Local stdio launcher. Never install, log in or create missing paths here."""
import hashlib
import json
import os
from pathlib import Path
import plistlib
import stat
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
SERVER = ROOT/'server'
CONFIG = Path.home()/'.config'/'yiyu-mijia'/'install.json'
# Keep the existing private data pointer on upgrades, without copying credentials.
_PREVIOUS = Path.home()/'.config'/'mykaki-home'/'install.json'
if not (CONFIG.exists() or CONFIG.is_symlink()) and (_PREVIOUS.exists() or _PREVIOUS.is_symlink()):
    CONFIG = _PREVIOUS


class Error(Exception):
    pass


def private(path, folder=True):
    info = path.lstat()
    kind = stat.S_ISDIR(info.st_mode) if folder else stat.S_ISREG(info.st_mode) and info.st_nlink == 1
    if not kind or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise Error('需要本人独占的目录及文件，权限分别为 0700 和 0600，避免链接。')


def volume_uuid(path):
    if path.parts[:2] != ('/', 'Volumes'):
        return ''
    if len(path.parts) < 4:
        raise Error('请在已挂载的外置卷上指定单独的数据子目录。')
    mount = Path(*path.parts[:3])
    if not mount.is_mount() or mount.is_symlink():
        raise Error('外置卷尚未挂载，已停止。')
    if sys.platform != 'darwin':
        return ''
    info = plistlib.loads(subprocess.check_output(
        ['/usr/sbin/diskutil', 'info', '-plist', str(mount)], timeout=8, stderr=subprocess.DEVNULL))
    if (info.get('Mounted') is False or info.get('MountPoint') != str(mount) or
            not info.get('VolumeUUID') or info.get('ReadOnlyVolume') or not info.get('Writable')):
        raise Error('外置卷身份或写入权限无法确认。')
    return info['VolumeUUID']


def location(path):
    if not path.is_absolute() or '..' in path.parts or path.is_symlink():
        raise Error('请指定私有数据目录的绝对路径。')
    data = path.resolve()
    if (data == Path.home().resolve() or data == ROOT or ROOT in data.parents or data in ROOT.parents or
            (path.parts[:2] == ('/', 'Volumes') and path != data)):
        raise Error('数据目录必须独立于插件包和用户主目录。')
    return data, volume_uuid(data)


def installed():
    private(CONFIG.parent)
    private(CONFIG, False)
    if CONFIG.stat().st_size > 16384:
        raise Error('安装位置记录异常。')
    saved = json.loads(CONFIG.read_text('utf-8'))
    data, uuid = location(Path(saved['directory']))
    if uuid != saved['volume_uuid'] or str(data) != saved['directory']:
        raise Error('数据目录或外置卷与安装时不一致。')
    private(data)
    return data, uuid, saved.get('node', '')


def environment(data, node=''):
    # Do not carry over another Xiaomi profile, QR path, debug flags or the
    # calling MCP host's credentials. Keep caches in the chosen private tree.
    env = {k: os.environ[k] for k in ('LANG', 'LC_ALL', 'TERM', 'PATH') if k in os.environ}
    if node and Path(node).is_absolute() and Path(node).name == 'node':
        env['PATH'] = str(Path(node).parent) + os.pathsep + env.get('PATH', os.defpath)
    env.update(HOME=str(data), XDG_CACHE_HOME=str(data/'cache'), FASTMCP_HOME=str(data/'fastmcp'),
               TMPDIR=str(data/'tmp'), MI_PROFILE='default', MI_HOME_CONFIG_DIR=str(data/'mi-home-cli'),
               MIJIA_DATA_DIR=str(data/'mijia-cloud'), MIJIA_REGION='cn')
    return env


def runtime(data):
    # Dependency upgrades use a new environment without moving account state.
    digest = hashlib.sha256((SERVER/'portable-requirements.txt').read_bytes()).hexdigest()[:16]
    return data/('venv-' + digest)


def command(data):
    venv = runtime(data)
    private(venv)
    python = venv/'bin'/'python'
    if not (venv/'pyvenv.cfg').is_file() or not python.is_file() or not os.access(python, os.X_OK):
        raise Error('插件环境不可用，请重新运行 setup.py。')
    return [str(python), '-IB', str(SERVER/'portable_mcp.py'), '--data-dir', str(data)]


def main():
    os.umask(0o077)
    data, _, node = installed()
    cmd = command(data)
    os.execve(cmd[0], cmd, environment(data, node))


if __name__ == '__main__':
    try:
        main()
    except Error as exc:
        sys.exit(str(exc))
    except Exception:
        sys.exit('无法启动，请先按说明运行 setup.py 并检查数据目录。')
