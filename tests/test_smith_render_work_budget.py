"""Immutable historical inputs may be memoized; changes must always invalidate."""
from pathlib import Path
import os
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def test_handoff_nonmatching_payload_is_parsed_once_and_invalidates():
    source = Path(os.environ.get('SMITH_UI_SOURCE', ROOT / 'static/ui.js')).read_text()
    start = source.index('function _handoffSummaryStateFromMessage(')
    fn = source[start:source.index('\nfunction ', start + 1)]
    script = '''const assert=require('assert');let _handoffPayloadMemo=new WeakMap();
    let parses=0;const S={session:{session_id:'s'}};
    function _parseHandoffSummaryPayload(raw){parses++;const p=JSON.parse(raw);return p._handoff_summary_card?p:null;}
    ''' + fn + '''
    const m={role:'tool',content:'{"output":"ordinary"}'};
    for(let i=0;i<100;i++) assert.equal(_handoffSummaryStateFromMessage(m),null);
    assert.equal(parses,1);
    m.content='{"_handoff_summary_card":true,"summary":"new"}';
    assert.equal(_handoffSummaryStateFromMessage(m).summary,'new');assert.equal(parses,2);
    m.content='{"output":"changed"}';assert.equal(_handoffSummaryStateFromMessage(m),null);assert.equal(parses,3);
    '''
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_tool_result_snippet_memo_invalidates_and_keeps_only_bounded_projection():
    source = (ROOT / 'static/ui.js').read_text()
    start = source.index('function _messageToolResultSnippet(')
    fn = source[start:source.index('\nfunction ', start + 1)]
    script = '''const assert=require('assert');let _toolResultSnippetMemo=new WeakMap();let parses=0;
    function _cliToolResultSnippet(raw){parses++;return raw.slice(0,4000);}
    ''' + fn + '''
    const m={content:'x'.repeat(100000)};
    for(let i=0;i<100;i++) assert.equal(_messageToolResultSnippet(m).length,4000);
    assert.equal(parses,1);
    assert.deepEqual(Object.keys(_toolResultSnippetMemo.get(m)).sort(),['raw','snippet']);
    m.content='changed';assert.equal(_messageToolResultSnippet(m),'changed');assert.equal(parses,2);
    '''
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
