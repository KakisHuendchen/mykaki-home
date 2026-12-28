"""Interactive setup for a personal desktop installation. Never called by MCP."""
import getpass
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from urllib.parse import urlsplit
import warnings

sys.path.insert(0, str(Path(__file__).resolve().parent))
import launcher as app


def setup(*args, token=None):
    # No shell, environment, command-line argument or log receives the pairing code.
    result = subprocess.run([sys.executable, '-IB', str(app.ROOT/'setup.py'), *args],
                            input=token + '\n' if token else None,
                            capture_output=True, text=True, check=False)
    if result.returncode:
        if args[0] in ('--server-url', '--direct'):
            raise app.Error('切换未完成。请检查地址、配对码和服务状态。若已有服务器规则，请先核对待确认的规则并暂停正在执行的服务器规则。')
        if args[0].startswith('--scene-'):
            raise app.Error('米家登录未完成。请检查网络和 Node.js 版本，直连需要 Node.js 22 或更新版本。')
        raise app.Error('环境检查未通过。请检查 Python 3.12、网络、数据盘和目录权限。')
    return '' if token else result.stdout


def status():
    result = json.loads(setup('--status'))
    if result.get('mode') not in ('native_only', 'server'):
        raise app.Error('无法确认当前连接方式。请检查安装包和数据目录。')
    return result


def ask_mode(existing=False):
    print('1  直接连接米家。只能创建米家支持的原生自动化。')
    print('2  使用自己的服务器。优先创建米家原生规则，米家明确不支持且服务器能执行时才由服务器接手。')
    if existing:
        print('已有服务器连接，按回车保留当前设置。')
    while True:
        choice = input('选择 1 或 2，回车保留原设置　' if existing else
                       '选择 1 或 2，默认 1　').strip()
        if not choice:
            return None if existing else ''
        if choice == '1':
            return ''
        if choice == '2':
            break
    print('只连接你信任的 Mykâki Home 服务器，服务器须已登录自己的米家账号。')
    while True:
        url = input('输入服务器 HTTPS 地址，留空直连米家　').strip()
        if not url:
            return ''
        try:
            parsed = urlsplit(url)
            if (parsed.scheme == 'https' and parsed.hostname and parsed.username is None
                    and not any(c.isspace() or not c.isprintable() or c in '?#\\' for c in url)
                    and parsed.port != 0):
                return url
        except ValueError:
            pass
        print('请填写完整 HTTPS 地址，不要在地址中包含账号、配对码或查询参数。')


def pair(url):
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        try:
            token = getpass.getpass('输入服务器配对码（输入时隐藏）　')
        except getpass.GetPassWarning:
            raise app.Error('当前终端无法隐藏输入，已停止配对。') from None
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        raise app.Error('配对码格式不正确。请使用自己的服务器生成的 43 位配对码。')
    setup('--server-url', url, token=token)


def install():
    if app.CONFIG.exists() or app.CONFIG.is_symlink():
        data, _, _ = app.installed()
        try:
            app.command(data)
        except FileNotFoundError:
            pass  # New dependency versions live in their own environment.
        else:
            return data
    else:
        default = Path.home()/'.local/share/mykaki-home'
        if app.ROOT.parts[:2] == ('/', 'Volumes'):
            default = Path(*app.ROOT.parts[:3])/'AppData'/('MykakiHome-' + str(os.geteuid()))
        print('请选择插件目录之外的私人目录，存放依赖和登录资料。可以使用已挂载的外置盘。')
        print('默认目录　' + str(default))
        value = input('输入完整目录路径，按回车使用默认目录　').strip()
        data, _ = app.location(Path(value).expanduser() if value else default)
    print('正在配置独立运行环境，首次安装需要下载依赖，请稍候。', flush=True)
    setup('--data-dir', str(data))
    saved, _, _ = app.installed()
    if saved != data:
        raise app.Error('安装目录发生变化，请重新核对。')
    return data


def show_qr(data):
    installed, _, _ = app.installed()
    qr = data/'mijia-cloud'/'login-qr.png'
    if installed != data or qr.resolve() != qr:
        raise app.Error('二维码位置已变化，请重新登录。')
    app.private(qr.parent)
    app.private(qr, False)
    print('请用手机米家扫描二维码并确认。不要分享二维码。')
    if sys.platform == 'darwin':
        try:
            result = subprocess.run(['/usr/bin/open', '-b', 'com.apple.Preview', str(qr)],
                                    check=False, capture_output=True, timeout=10)
            if result.returncode == 0:
                return
        except (OSError, subprocess.TimeoutExpired):
            pass
    print('请手动打开本地二维码图片　' + str(qr))


def login(data, saved):
    if saved:
        print('本机已有米家登录记录。按回车沿用，若授权失效请输入 R 重新登录。')
        if input('登录选项　').strip().lower() != 'r':
            return
    elif input('按回车显示米家登录二维码，输入 S 稍后登录　').strip().lower() == 's':
        print('已保存直连设置。使用前请重新打开向导完成扫码。')
        return
    result = setup('--scene-login')
    if '登录成功' not in result:
        if 'login-qr.png' not in result:
            raise app.Error('没有收到有效的扫码请求，请重新登录。')
        show_qr(data)
        while True:
            if input('扫码确认后按回车，输入 S 稍后完成　').strip().lower() == 's':
                print('登录尚未确认。使用前请重新打开向导完成扫码。')
                return
            if '登录成功' in setup('--scene-poll'):
                break
            print('还没收到米家确认。')
    print('米家登录成功。')


def main():
    os.umask(0o077)
    print('\nMykâki Home · 安装与设置\n')
    first = not (app.CONFIG.exists() or app.CONFIG.is_symlink())
    url = ask_mode() if first else None
    data = install()
    current = status()
    existing = current['mode'] == 'server'
    if not first or existing:
        url = ask_mode(existing)
    if url:
        pair(url)
    elif url == '' and existing:
        setup('--direct')
    final = status()
    expected = 'server' if url or url is None else 'native_only'
    if final['mode'] != expected:
        raise app.Error('连接方式未确认，请重新检查设置。')
    if expected == 'native_only':
        print('当前直连米家。米家无法创建时会提示原因。')
        login(data, final.get('scene_profile_present'))
    else:
        print('已选用自己的服务器，自动化仍优先在米家运行。')
    setup('--check')
    print('本机工具检查通过。已有连接请重启插件，其他客户端按 README 连接。')


if __name__ == '__main__':
    try:
        main()
        from codex_install import offer
        offer()
    except (KeyboardInterrupt, EOFError):
        sys.exit('\n已停止设置，稍后可重新打开向导。')
    except app.Error as exc:
        sys.exit(str(exc))
    except Exception:
        sys.exit('设置未完成，请检查安装目录、数据盘、依赖和网络。')
