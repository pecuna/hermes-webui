"""Bounded presentation must not truncate S.messages or change raw action indices."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def run_js(body):
    src = (ROOT / 'static/ui.js').read_text()
    window_fn = src[src.index('function _currentMessageVirtualWindow('):src.index('function _messageVirtualPrependedHeightDelta(')]
    page_start = src.find('// Bounded transcript pages:')
    helpers = src[page_start:src.index('function _currentMessageRenderWindowSize(', page_start)] if page_start >= 0 else ''
    script = """
const assert=require('assert');
const MESSAGE_RENDER_WINDOW_DEFAULT=50;
let _messagePageStart=-1,_messagePageNavigationGeneration=0,_messageVirtualWindowKey='';
let renders=0;function renderMessages(){renders++;}
const window={_virtualizeTranscript:false};
const S={session:{session_id:'s'}, messages:Array.from({length:10000},(_,i)=>({role:'assistant',content:'row '+i}))};
function _syncMessageVirtualHeightCache(){}
function $(id){return null;}
const _getVisibleMessagesWithIdx=()=>S.messages.map((m,rawIdx)=>({m,rawIdx}));
let _scrollPinned=true,_messageUserUnpinned=false,cancelled=0;
function _cancelBottomSettle(){cancelled++;}
""" + helpers + window_fn + body
    result = subprocess.run(['node', '-e', script], capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stdout + result.stderr


def test_default_nonvirtualized_view_has_fixed_dom_budget_without_data_loss():
    run_js("""
const original=S.messages;
const rows=_getVisibleMessagesWithIdx();
const w=_currentMessageVirtualWindow(rows,50);
assert(w.end-w.start<=50, 'nonvirtualized DOM must be bounded');
assert.equal(w.end,10000);
assert.strictEqual(S.messages,original);
assert.equal(S.messages.length,10000);
assert.equal(rows[w.start].rawIdx,9950);
""")


def test_paging_and_raw_target_selection_remain_bounded():
    run_js("""
const rows=_getVisibleMessagesWithIdx();
_messagePageStart=100;
let w=_currentMessageVirtualWindow(rows,50);
assert.equal(w.start,100);assert.equal(w.end,150);
_selectMessagePageForRawIdx(4321);
assert.equal(_scrollPinned,false);assert.equal(_messageUserUnpinned,true);assert.equal(cancelled,1);
w=_currentMessageVirtualWindow(rows,50);
assert(w.start<=4321&&w.end>4321);assert(w.end-w.start<=50);
_messagePageStart=-1;
w=_currentMessageVirtualWindow(rows,50);
assert.equal(w.end,10000);assert.equal(S.messages.length,10000);
""")


def test_empty_and_short_pages_do_not_skip_rows():
    run_js("""
for(const n of [0,1,49,50,51]){
 S.messages=S.messages.slice(0,n); _messagePageStart=-1;
 const w=_currentMessageVirtualWindow(_getVisibleMessagesWithIdx(),50);
 assert.equal(w.end,n);assert.equal(w.start,Math.max(0,n-50));
 S.messages=Array.from({length:10000},(_,i)=>({role:'user',content:''+i}));
}
""")


def test_mobile_uses_smaller_budget_without_losing_target_or_history():
    run_js("""
window.matchMedia=()=>({matches:true});
let w=_currentMessageVirtualWindow(_getVisibleMessagesWithIdx(),50);
assert.equal(w.end-w.start,12);
_selectMessagePageForRawIdx(4321);
w=_currentMessageVirtualWindow(_getVisibleMessagesWithIdx(),50);
assert(w.start<=4321&&w.end>4321);assert.equal(w.end-w.start,12);
assert.equal(S.messages.length,10000);
""")


def test_late_earlier_does_not_override_latest_or_raw_target():
    run_js("""
let release;
function _loadOlderMessages(){return new Promise(resolve=>{release=resolve;});}
(async()=>{
 _messagePageStart=0;
 const earlier=_navigateMessagePage(-1);
 await _navigateMessagePage(Infinity);
 release();await earlier;
 assert.equal(_messagePageStart,-1);assert.equal(renders,1);
 assert(cancelled>=2);
 _messagePageStart=0;
 const older=_navigateMessagePage(-1);
 _selectMessagePageForRawIdx(4321);const selected=_messagePageStart;
 release();await older;assert.equal(_messagePageStart,selected);
})().catch(error=>{console.error(error);process.exitCode=1;});
""")
