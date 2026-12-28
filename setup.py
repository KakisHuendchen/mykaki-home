"""Prepare a private installation outside this plugin. Run explicitly in a terminal."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import launcher as app


def remember(data, uuid, node):
    if app.location(data) != (data, uuid):
        raise app.Error('安装期间数据目录或外置卷发生了变化。')
    dest = app.CONFIG
    if dest.resolve().is_relative_to(app.ROOT):
        raise app.Error('安装位置记录必须保存在插件包外。')
    dest.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    app.private(dest.parent)
    if dest.exists() or dest.is_symlink():
        app.private(dest, False)
    with tempfile.NamedTemporaryFile(mode='w', dir=dest.parent, delete=False) as stream:
        json.dump(dict(directory=str(data), volume_uuid=uuid, node=node), stream)
    try:
        os.replace(stream.name, dest)
    finally:
        Path(stream.name).unlink(missing_ok=True)


def run(cmd, env, **options):
    return subprocess.run(cmd, env=env, check=True, **options)


def install(data, uuid, node):
    if sys.version_info < (3, 11):
        raise app.Error('请使用 Python 3.12 运行安装脚本。')
    # Never create a placeholder mount point under /Volumes.
    if data.parts[:2] == ('/', 'Volumes'):
        anchor = Path(*data.parts[:3])
        for child in reversed([p for p in data.parents if anchor in p.parents]):
            child.mkdir(mode=0o700, exist_ok=True)
        data.mkdir(mode=0o700, exist_ok=True)
    else:
        data.mkdir(mode=0o700, parents=True, exist_ok=True)
    app.private(data)
    (data/'tmp').mkdir(mode=0o700, exist_ok=True)
    app.private(data/'tmp')
    env = app.environment(data, node)
    run([sys.executable, '-IB', str(app.SERVER/'portable_mcp.py'), '--data-dir', str(data), '--init'], env)
    venv = app.runtime(data)
    venv.mkdir(mode=0o700, exist_ok=True)
    app.private(venv)
    if not (venv/'pyvenv.cfg').exists():
        run([sys.executable, '-IB', '-m', 'venv', str(venv)], env)
    cmd = app.command(data)
    pip = [cmd[0], '-IB', '-m', 'pip', '--isolated', '--disable-pip-version-check',
           '--no-cache-dir', '--no-input', '--require-virtualenv']
    run(pip + ['install', '-r', str(app.SERVER/'portable-requirements.txt')], env)
    run(pip + ['check'], env)
    run(cmd + ['--check'], env)
    remember(data, uuid, node)
    print('环境已就绪。运行安装向导，或用 --scene-login 直连米家、--server-url 配对自己的服务器。')


def scene_auth(env, login):
    cli = app.SERVER/'mijia-cloud'/'scripts'/'mijia.mjs'
    node = shutil.which('node', path=env.get('PATH'))
    if not node or not cli.is_file():
        raise app.Error('原生自动化需要 Node.js 22+ 和随附的米家客户端。')
    version = run([node, '--version'], env, capture_output=True, timeout=5).stdout
    if int(version.removeprefix(b'v').split(b'.')[0]) < 22:
        raise app.Error('原生自动化需要 Node.js 22+。')
    # Do not copy login URLs, cloud payloads or pending sessions to terminal logs.
    qr = Path(env['MIJIA_DATA_DIR'])/'login-qr.png'
    if qr.exists() or qr.is_symlink():
        app.private(qr, False)
    action = 'login' if login else 'poll'
    reply = run([node, str(cli), 'auth', action], env, capture_output=True, timeout=90)
    result = json.loads(reply.stdout)['result']
    if result.get('authenticated') is True:
        if qr.exists():
            app.private(qr, False)
            qr.unlink()
        print('原生自动化登录成功。')
    elif login:
        app.private(qr, False)
        print(f'请用米家 App 扫描本地图片 {qr}，确认后运行 python3.12 -IB setup.py --scene-poll。')
    else:
        print('等待扫码确认，请再次运行 python3.12 -IB setup.py --scene-poll。')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', type=Path, help='Private absolute directory outside this package')
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--check', action='store_true', help='Offline check only')
    group.add_argument('--login', action='store_true', help='Sign in for device discovery and control')
    group.add_argument('--scene-login', action='store_true', help='Request the optional Xiaomi Home scene QR')
    group.add_argument('--scene-poll', action='store_true', help='Confirm optional scene login')
    group.add_argument('--server-url', help='Pair with an optional Mykâki endpoint. Enter the key privately.')
    group.add_argument('--direct', action='store_true', help='Check existing server rules before disconnecting')
    group.add_argument('--detach-offline',action='store_true',help='Disconnect an unreachable decommissioned server')
    group.add_argument('--status',action='store_true', help='Show the local connection mode, without secrets')
    group.add_argument('--host-init',action='store_true', help='Prepare this independent data directory as a server')
    group.add_argument('--pair-code',action='store_true', help='Show the server pairing code on a private terminal')
    group.add_argument('--serve',action='store_true',help='Run the private host and scheduler on loopback')
    parser.add_argument('--port',type=int,help='Local listening port for --serve only')
    args = parser.parse_args(argv)
    os.umask(0o077)
    if args.port is not None and not args.serve:
        parser.error('--port 仅用于 --serve')
    custom = next(('--'+name.replace('_','-') for name in
                   ('check','direct','detach_offline','status','host_init','pair_code','serve')
                   if getattr(args,name)),None)
    installing = not (custom or args.server_url is not None or args.login or args.scene_login or args.scene_poll)
    if installing and not args.data_dir:
        parser.error('首次安装或升级时请通过 --data-dir 指定独立的数据目录。')
    if args.data_dir:
        data, uuid = app.location(args.data_dir)
        node = shutil.which('node') or ''
    else:
        data, uuid, node = app.installed()
        node = shutil.which('node') or node
    if installing:
        return install(data, uuid, node)
    app.private(data)
    cmd = app.command(data)
    env = app.environment(data, node)
    if custom or args.server_url is not None:
        options = [custom] if custom else ['--server-url',args.server_url]
        if args.port is not None:
            options.extend(['--port',str(args.port)])
        if args.serve:
            os.execve(cmd[0],cmd + options,env)
        return run(cmd + options, env)
    for name in ('mi-home-cli', 'mijia-cloud'):
        app.private(data/name)
    if args.login:
        print('请使用自己的小米账号扫码。请勿分享二维码和回调链接。', flush=True)
        run([cmd[0], '-IB', '-c', 'from mi_home_cli.cli.app import main; main()',
             'auth', 'login', '--scan', '--no-browser', '--region', 'cn'], env)
    else:
        scene_auth(env, args.scene_login)
        if not args.data_dir:
            remember(data, uuid, node)


if __name__ == '__main__':
    try:
        main()
    except app.Error as exc:
        sys.exit(str(exc))
    except subprocess.CalledProcessError as exc:
        sys.exit(f'步骤未完成（退出码 {exc.returncode}），请检查依赖、网络或扫码状态。')
    except Exception:
        sys.exit('请检查 Python、安装目录、文件权限及插件包完整性。')
