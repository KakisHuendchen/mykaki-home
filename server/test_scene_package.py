"""Exercise only synthetic files and a fake plugin client. No live installation."""
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from contextlib import redirect_stdout
from io import StringIO
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, 'path', [str(ROOT), *sys.path]):
    import codex_install as install


class ScenePackage(TestCase):
    def setUp(self):
        self.temp = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.source = self.temp / 'source'
        self.data = self.temp / 'user-data'
        self.data.mkdir(mode=0o700)
        self.files = {'mcp.json': b'{}', 'launcher.py': b'', 'server/portable_mcp.py': b''}
        for name in ('plugin.json', 'skills/automation-scene-planner/SKILL.md',
                     'skills/automation-scene-planner/agents/openai.yaml'):
            self.files[name] = (ROOT / name).read_bytes()
        self.version = json.loads(self.files['plugin.json'])['version']
        self.write()

    def write(self):
        rows = []
        for name, content in self.files.items():
            path = self.source / name
            path.parent.mkdir(exist_ok=True, parents=True)
            path.write_bytes(content)
            rows.append(hashlib.sha256(content).hexdigest() + '  ' + name + '\n')
        (self.source / 'SHA256SUMS').write_text(''.join(rows))

    def test_missing_skill_rejected_even_with_rebuilt_manifest(self):
        del self.files['skills/automation-scene-planner/SKILL.md']
        self.write()
        with self.assertRaises(install.app.Error):
            install.checked_source(self.source)

    def test_tampered_agent_metadata_rejected(self):
        (self.source / 'skills/automation-scene-planner/agents/openai.yaml').write_text('changed')
        with self.assertRaises(install.app.Error):
            install.checked_source(self.source)

    def test_unrelated_skill_cannot_be_smuggled_into_manifest(self):
        self.files['skills/unrelated/SKILL.md'] = b'not included'
        self.write()
        with self.assertRaises(install.app.Error):
            install.checked_source(self.source)

    def test_only_manifest_files_reach_local_marketplace(self):
        (self.source / 'skills/automation-scene-planner/private.json').write_text('fixture')
        def cli(args, **kwargs):
            self.assertEqual(args[0:2], ['test-codex', 'plugin'])
            self.assertIn('--json', args)
            return SimpleNamespace(stdout=json.dumps(dict(
                marketplaces=[], version=self.version, pluginId=install.NAME+'@'+install.MARKET)))
        with patch.multiple(install.app, ROOT=self.source,
                            installed=lambda: (self.data, '', ''), command=lambda d: []), \
             patch.object(install.subprocess, 'run', side_effect=cli), redirect_stdout(StringIO()):
            install.install('test-codex')
            install.install('test-codex')
        target = self.data / 'yiyu-mijia-local/releases' / self.version / install.NAME
        self.assertEqual(install.checked_source(target), install.checked_source(self.source))
        self.assertEqual({p.relative_to(target).as_posix() for p in target.rglob('*') if p.is_file()},
                         set(self.files) | {'SHA256SUMS'})
