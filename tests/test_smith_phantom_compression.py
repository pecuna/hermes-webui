"""Regression: generic running lifecycle snapshots must not invent compression.

Run directly with Python + Node (no pytest required), or via pytest.
Optional CLI argument selects a WebUI checkout for post-upgrade verification.
"""
import json
from pathlib import Path
import shutil
import subprocess
import sys
import unittest

ROOT = Path(__file__).resolve().parents[1]
if __name__ == '__main__' and len(sys.argv) > 1 and not sys.argv[1].startswith('-'):
    ROOT = Path(sys.argv.pop(1)).resolve()


def function_source(source, name, following):
    start = source.index('function ' + name + '(')
    end = source.index('\n  function ' + following + '(', start)
    return source[start:end]


class PhantomCompressionTests(unittest.TestCase):
    def classify_and_hydrate(self, row):
        source = (ROOT / 'static/messages.js').read_text()
        mapper = function_source(source, '_sourceEventTypeForSnapshotAnchorRow', '_hydrateAnchorRegistryFromActivityScene')
        start = source.index('function _hydrateAnchorRegistryFromActivityScene(')
        end = source.index('\n  _hydrateAnchorRegistryFromActivityScene(INFLIGHT', start)
        hydrator = source[start:end]
        node = shutil.which('node')
        self.assertIsNotNone(node, 'Node required; no skipped acceptance tests')
        script = '''
const fs=require('fs'), vm=require('vm');
const window={};
vm.runInNewContext(fs.readFileSync(ANCHORS,'utf8'),{window});
const _anchorApi=window.HermesAssistantTurnAnchors;
const activeSid='fixture-session',streamId='fixture-run';
const _anchorRegistry=_anchorApi.createAssistantTurnAnchorRegistry({session_id:activeSid,turn_id:'fixture-turn'});
let _anchorShadowWarned=false;
MAPPER
HYDRATOR
const row=ROW;
_hydrateAnchorRegistryFromActivityScene({version:'activity_scene_v1',identity:{stream_id:streamId},activity_rows:[row]});
console.log(JSON.stringify({type:_sourceEventTypeForSnapshotAnchorRow(row),registry:_anchorRegistry}));
'''.replace('ANCHORS', json.dumps(str(ROOT / 'static/assistant_turn_anchors.js'))).replace('MAPPER', mapper).replace('HYDRATOR', hydrator).replace('ROW', json.dumps(row))
        proc = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def row(self, **extra):
        return dict(role='lifecycle', kind='lifecycle_status',
                    source_event_type='runtime_journal_snapshot',
                    status='running', text='Working', row_id='fixture-row', **extra)

    def test_generic_working_does_not_create_compression_activity(self):
        result = self.classify_and_hydrate(self.row())
        self.assertEqual(result['type'], '', 'Working/running is not evidence of compression')
        self.assertNotIn('compressing', json.dumps(result['registry']))

    def test_actual_compression_cues_are_preserved(self):
        for extra, expected in [
            ({'text':'Compressing context'}, 'compressing'),
            ({'text':'Compacting context'}, 'compressing'),
            ({'phase':'compressing','text':'Working'}, 'compressing'),
            ({'source_event_type':'compressing','text':'Working'}, 'compressing'),
            ({'status':'completed','text':'Context auto-compressed'}, 'compressed'),
            ({'source_event_type':'compressed','status':'completed'}, 'compressed'),
        ]:
            with self.subTest(extra=extra):
                row = self.row(); row.update(extra)
                self.assertEqual(self.classify_and_hydrate(row)['type'], expected)

    def test_running_terminal_and_skipped_compression_are_not_starts(self):
        for extra in [dict(role='terminal',kind='terminal_status'),
                      dict(text='Skipping preflight check')]:
            with self.subTest(extra=extra):
                row = self.row(); row.update(extra)
                self.assertEqual(self.classify_and_hydrate(row)['type'], '')


if __name__ == '__main__':
    unittest.main(verbosity=2)
