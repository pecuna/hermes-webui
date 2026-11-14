from types import SimpleNamespace
from pathlib import Path
import subprocess
import pytest

def test_frontend_failure_has_no_loader_or_success_label():
    source=(Path(__file__).parents[1]/'static/ui.js').read_text()
    names=['_autoCompressionPreviewText','_autoCompressionWorklogNode']
    chunks=[]
    for name in names:
        start=source.index('function '+name+'(')
        end=source.index('\nfunction ',start+1)
        chunks.append(source[start:end])
    js='\n'.join(chunks)+'''\nconst esc=x=>x;const li=x=>x;
const document={createElement:()=>({setAttribute:()=>{},innerHTML:''})};
for(const outcome of ['failed','skipped','deferred']){
const state={phase:'done',outcome,message:'Context compression '+outcome};
const label=_autoCompressionPreviewText(state);
const html=_autoCompressionWorklogNode(state).innerHTML;
if(label.includes('auto-compressed')||html.includes('loader'))throw Error(outcome+': '+html);
if(!label.includes(outcome))throw Error('lost outcome '+outcome);
}
'''
    result=subprocess.run(['node'],input=js,text=True,capture_output=True)
    assert result.returncode==0,result.stderr
from api.compression_lifecycle import CompressionLifecycleObserver

@pytest.mark.parametrize('outcome', ['completed', 'timed_out', 'skipped', 'failed', 'deferred'])
def test_attempt_terminal_before_next_tool_and_restore(outcome):
    events = []
    a = SimpleNamespace(context_compressor=SimpleNamespace(compression_count=0))
    def original(messages, system=None):
        if outcome == 'completed':
            a.context_compressor.compression_count += 1
        if outcome == 'timed_out':
            a._last_compression_timed_out = True
        if outcome == 'deferred':
            a._last_compression_lock_deferred = True
        if outcome == 'failed':
            raise RuntimeError('test failure')
        return messages, system
    a._compress_context = original
    observer = CompressionLifecycleObserver(a, lambda e,d: events.append((e,d)), 'test')
    observer.install()
    try:
        a._compress_context([{'role':'user','content':'hi'}], 'system')
    except RuntimeError:
        assert outcome == 'failed'
    events.append(('tool', {}))
    assert [e for e,d in events] == ['compressing', 'compressed', 'tool']
    terminal = events[1][1]
    expected = 'failed' if outcome == 'timed_out' else outcome
    assert terminal['outcome'] == expected
    assert terminal['lifecycle_only'] is True
    assert events[0][1]['attempt_id'] == terminal['attempt_id']
    assert not observer.active
    observer.restore()
    assert a._compress_context is original


@pytest.mark.parametrize('warning,expected', [
    ('⚠ Skipping concurrent compression — another path is already compressing this session. Will retry after it finishes.', 'deferred'),
    ('⚠ Compression aborted: test. No messages were dropped — conversation continues unchanged.', 'failed'),
    ('⚠ Codex app-server compaction failed: test', 'failed'),
    ('⚠ Compression summary failed: test. Inserted a fallback context marker.', 'skipped'),
])
def test_warning_bridge_closes_only_after_attempt_returns(warning, expected):
    import ast
    source = (Path(__file__).parents[1]/'api/streaming.py').read_text()
    node = next(n for n in ast.walk(ast.parse(source)) if isinstance(n, ast.FunctionDef) and n.name == '_agent_status_callback')
    events=[]
    a=SimpleNamespace(context_compressor=SimpleNamespace(compression_count=0))
    def original(messages, system=None):
        callback('warn', warning)
        callback('compacted', '✓ Context compaction complete — continuing turn...')
        assert [e for e,d in events] == ['compressing']
        return messages, system
    a._compress_context=original
    observer=CompressionLifecycleObserver(a, lambda e,d: events.append((e,d)), 'test')
    namespace={'_compression_observer':observer, '_captured_terminal_error':[None],
               '_is_agent_compression_start_status':lambda *args:False,
               '_is_fallback_lifecycle_message':lambda *args:False}
    exec(compile(ast.Module(body=[node], type_ignores=[]), '<production-status-callback>', 'exec'), namespace)
    callback=namespace['_agent_status_callback']
    observer.install()
    a._compress_context([], None)
    assert events[-1][1]['outcome'] == expected
    observer.restore()


def test_recovered_warning_then_commit_still_succeeds():
    events=[]
    a=SimpleNamespace(context_compressor=SimpleNamespace(compression_count=0))
    def original(messages, system=None):
        observer.note_status('warn', '⚠ Compression summary failed: fallback inserted')
        observer.note_status('compacted', '✓ Context compaction complete — continuing turn...')
        a.context_compressor.compression_count += 1
        return messages, system
    a._compress_context=original
    observer=CompressionLifecycleObserver(a,lambda e,d:events.append((e,d)),'test')
    observer.install()
    a._compress_context([],None)
    assert events[-1][1]['outcome']=='completed'
    observer.restore()


def test_agent_without_compression_is_untouched():
    a = SimpleNamespace(run_conversation=lambda: 'ok')
    events = []
    observer = CompressionLifecycleObserver(a, lambda e,d: events.append((e,d)), 'test')
    observer.install()
    assert a.run_conversation() == 'ok'
    observer.restore()
    assert not events and not hasattr(a, '_compress_context')


def test_attempt_ids_and_emitter_failure_are_non_intrusive():
    a=SimpleNamespace(context_compressor=SimpleNamespace(compression_count=0))
    def original(messages, system=None):
        a.context_compressor.compression_count += 1
        return messages, system
    a._compress_context=original
    events=[]
    observer=CompressionLifecycleObserver(a, lambda e,d: events.append((e,d)), 'test')
    observer.install()
    a._compress_context([],None)
    a._compress_context([],None)
    assert len({d['attempt_id'] for e,d in events})==2
    observer.restore()
    def failing_emit(*args):
        raise RuntimeError('observer failure')
    observer=CompressionLifecycleObserver(a,failing_emit,'test')
    observer.install()
    assert a._compress_context([],None)==([],None)
    observer.restore()
