"""Optional interactive installation into the local Codex CLI. No account upload."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile

sys.path.insert(0,str(Path(__file__).resolve().parent))
import launcher as app

MARKET = 'yiyu-mijia-local'
NAME = 'yiyu-mijia'
SKILL_FILES = frozenset({
    'skills/automation-scene-planner/SKILL.md',
    'skills/automation-scene-planner/agents/openai.yaml',
})


def allowed_path(name):
    return name in SKILL_FILES or bool(re.fullmatch(
        r'(?:server/(?:mijia-cloud/(?:scripts/)?)?)?[\w-]+(?:\.[\w-]+)*', name))


def locate():
    cli = shutil.which('codex')
    if cli:
        return cli
    local = Path.home()/'.local/bin/codex'
    if local.is_file() and os.access(local, os.X_OK):
        return str(local)


def checked_source(root):
    # Copy only verified release files. Never copy runtime files, dotfiles,
    # settings or other contents of the directory where the user unpacked it.
    checksum = root/'SHA256SUMS'
    if checksum.is_symlink() or not checksum.is_file():
        raise app.Error('请从完整的预览包安装。')
    data = {'SHA256SUMS':checksum.read_bytes()}
    for line in data['SHA256SUMS'].decode().splitlines():
        digest, sep, name = line.partition('  ')
        path = root/name
        if (not sep or name in data or not re.fullmatch(r'[0-9a-f]{64}', digest) or
                not allowed_path(name)
                or path.resolve()!=path or not path.is_file() or path.stat().st_size>2000000):
            raise app.Error('安装清单或路径有误。')
        blob = path.read_bytes()
        if hashlib.sha256(blob).hexdigest()!=digest:
            raise app.Error('校验未通过，请使用未经修改的完整安装包。')
        data[name]=blob
    manifest = json.loads(data['plugin.json'])
    version = manifest['version']
    if (manifest['name'] != NAME or not re.fullmatch(r'\d+\.\d+\.\d+',version) or
            not SKILL_FILES <= data.keys() or
            not {'mcp.json','launcher.py','server/portable_mcp.py'} <= data.keys()):
        raise app.Error('插件清单无效。')
    return version,data


def install(cli):
    data, _, _ = app.installed()
    app.command(data)
    version, files = checked_source(app.ROOT)
    root = data/'yiyu-mijia-local'
    def run(*args):
        reply=subprocess.run([cli,'plugin',*args,'--json'],capture_output=True,check=True,
                             timeout=45,stdin=subprocess.DEVNULL)
        return json.loads(reply.stdout)

    known = [m for m in run('marketplace','list')['marketplaces'] if m['name']==MARKET]
    if known and (len(known)!=1 or known[0]['root']!=str(root)):
        raise app.Error('Codex 已有同名插件源，但目录不同。已保留原配置。')
    for folder in (root, root/'releases', root/'releases'/version, root/'.agents', root/'.agents/plugins'):
        folder.mkdir(mode=0o700,exist_ok=True)
        app.private(folder)
    dest = root/'releases'/version/NAME
    if dest.exists() or dest.is_symlink():
        app.private(dest)
        existing = {p.relative_to(dest).as_posix() for p in dest.rglob('*') if p.is_file() or p.is_symlink()}
        if existing!=set(files) or checked_source(dest)!=(version,files):
            raise app.Error('已有不同内容的同版本插件，已停止。')
    else:
        with tempfile.TemporaryDirectory(dir=dest.parent) as work:
            temp = Path(work)/NAME
            for name,blob in files.items():
                entry = temp/name
                entry.parent.mkdir(parents=True,mode=0o700,exist_ok=True)
                entry.write_bytes(blob)
                entry.chmod(0o700 if name.endswith('.command') else 0o600)
            temp.rename(dest)
    index = root/'.agents/plugins/marketplace.json'
    record = dict(name=MARKET,interface=dict(displayName='一语联动'),
                  plugins=[dict(name=NAME,source=dict(source='local',path='./'+dest.relative_to(root).as_posix()),
                                policy=dict(installation='AVAILABLE',authentication='ON_INSTALL'),
                                category='Productivity')])
    if index.exists() or index.is_symlink():
        app.private(index,False)
        old = json.loads(index.read_text())
        if old.get('name')!=MARKET or [p['name'] for p in old['plugins']]!=[NAME]:
            raise app.Error('插件源另有用途，已停止。')
    with tempfile.NamedTemporaryFile(mode='w',dir=index.parent,delete=False) as stream:
        json.dump(record,stream)
    os.replace(stream.name,index)
    if not known:
        run('marketplace','add',str(root))
    result = run('add',NAME+'@'+MARKET)
    if result.get('version')!=version or result.get('pluginId')!=NAME+'@'+MARKET:
        raise app.Error('未确认安装版本，请检查 Codex 的插件列表。')
    print('已安装 一语联动 '+version+'。已包含自动化场景推理 Skill。请新开本地 Codex 对话，试试“我离开书房后关灯，先推演，别创建”。')


def offer():
    cli = locate()
    if cli:
        print('可选安装到本机 Codex。将登记本地插件源并启用插件，插件包不含登录凭据。')
        if input('输入 C 安装到 Codex，按回车跳过　').strip().lower()=='c':
            try:
                install(cli)
            except (OSError,KeyError,ValueError,subprocess.SubprocessError):
                raise app.Error('Codex 未确认安装。请检查 codex plugin 命令是否可用，或按 README 手动连接。') from None
