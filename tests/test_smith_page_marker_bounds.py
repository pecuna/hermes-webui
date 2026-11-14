"""Page bounds apply to hidden timeline events, not just message rows."""
from pathlib import Path
import subprocess

ROOT = Path(__file__).resolve().parents[1]


def test_compaction_page_excludes_future_and_bounds_pinned_history():
    source = (ROOT / 'static/ui.js').read_text()
    start = source.index('function _selectCompactionCardPlacements(')
    fn = source[start:source.index('\nfunction ', start + 1)]
    js = "const assert=require('assert');\n" + fn + """
const input=Array.from({length:1000},(_,i)=>i);
const snapshot=JSON.stringify(input);
const page=_selectCompactionCardPlacements(input,500,false,549);
assert.deepEqual(page.preWindowMarkers,[499]);
assert.deepEqual(page.inlineMarkers,Array.from({length:50},(_,i)=>500+i));
assert.deepEqual(page.taskOwner,{kind:'inline',rawIdx:549});
assert.equal(JSON.stringify(input),snapshot);
const fallback=_selectCompactionCardPlacements(input,500,true,549);
assert.deepEqual(fallback.taskOwner,{kind:'current-summary',rawIdx:-1});
const legacy=_selectCompactionCardPlacements([1,2,100],50,false);
assert.deepEqual(legacy.preWindowMarkers,[1,2]);assert.deepEqual(legacy.inlineMarkers,[100]);
"""
    result = subprocess.run(['node', '-e', js], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_handoff_filter_preserves_interstitial_events_but_excludes_later_pages():
    source = (ROOT / 'static/ui.js').read_text()
    start = source.index('function _timelineEntryInMessagePage(')
    fn = source[start:source.index('\nfunction ', start + 1)]
    js = "const assert=require('assert');\n" + fn + """
const rows=[{rawIdx:0},{rawIdx:5},{rawIdx:10},{rawIdx:20}];
const page={paged:true,start:1,end:3};
assert.equal(_timelineEntryInMessagePage(5,page,rows),true);
assert.equal(_timelineEntryInMessagePage(19,page,rows),true);
assert.equal(_timelineEntryInMessagePage(20,page,rows),false);
assert.equal(_timelineEntryInMessagePage(4,page,rows),false);
assert.equal(_timelineEntryInMessagePage(100,{paged:false},rows),true);
"""
    result = subprocess.run(['node', '-e', js], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
