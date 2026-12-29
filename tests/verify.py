"""Check every desktop installer payload, then run the account-free test suites."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import codex_install


def main():
    version, files = codex_install.checked_source(ROOT)
    missing = [p for p in (ROOT / 'server').rglob('*')
               if p.suffix in ('.py', '.mjs') and p.relative_to(ROOT).as_posix() not in files]
    missing.extend(p for p in (ROOT / 'skills').rglob('*')
                   if p.is_file() and p.relative_to(ROOT).as_posix() not in files)
    if missing:
        raise SystemExit(f'Unlisted sources: {missing}')
    print(f'Verified installer payload {version} ({len(files)} files)', flush=True)
    with tempfile.TemporaryDirectory() as temp:
        env = {k: os.environ[k] for k in ('PATH', 'LANG', 'LC_ALL') if k in os.environ}
        env.update(HOME=temp, TMPDIR=temp, PYTHONDONTWRITEBYTECODE='1', XDG_CACHE_HOME=temp)
        # Mirror a fresh release. The installer rejects account directories
        # under the application tree, even if TMPDIR sits inside the checkout.
        package = Path(temp) / 'payload'
        for name, blob in files.items():
            path = package / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(blob)
            if path.suffix == '.command':
                path.chmod(0o700)
        kwargs = dict(cwd=package / 'server', env=env, check=True)
        subprocess.run([sys.executable, '-B', '-s', '-m', 'unittest', 'discover', '-s', '.'], **kwargs)
        subprocess.run(['node', '--test', *sorted(p.name for p in (package / 'server').glob('test_*.mjs'))], **kwargs)


if __name__ == '__main__':
    main()
