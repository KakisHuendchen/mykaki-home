"""Developer convenience: rewrite digests only for explicitly listed paths."""
import hashlib
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import codex_install

manifest = ROOT / 'SHA256SUMS'
if manifest.is_symlink():
    raise SystemExit('Refusing a linked manifest')
seen = set()
lines = []
for line in manifest.read_text(encoding='utf-8').splitlines():
    old, sep, name = line.partition('  ')
    p = ROOT / name
    if (not sep or not re.fullmatch('[0-9a-f]{64}', old) or name in seen or name == manifest.name
            or not codex_install.allowed_path(name)
            or not p.is_file() or p.resolve() != p or p.stat().st_size > 2_000_000):
        raise SystemExit(f'Invalid entry: {name}')
    seen.add(name)
    lines.append(f'{hashlib.sha256(p.read_bytes()).hexdigest()}  {name}\n')
if not codex_install.SKILL_FILES <= seen:
    raise SystemExit('Incomplete scene skill in manifest')
manifest.write_text(''.join(lines), encoding='utf-8')
