"""Historical detail deferral and HTML-cache interaction tests in real Chromium.

No browser framework/server/dependency: run extracted production functions in a
local disposable file document with Chromium's DOM dumper.
"""
from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CHROMIUM = shutil.which("chromium") or shutil.which("chromium-browser")
pytestmark = pytest.mark.skipif(CHROMIUM is None, reason="Chromium not installed")

PRELUDE = r"""
let leads=0,diffs=0,highlights=0,trees=0,copied='',eventCopied='';
Object.defineProperty(navigator,'clipboard',{value:{writeText:text=>{eventCopied=text;return Promise.resolve();}},configurable:true});
function _showTransparentCopiedFeedback(){}
function esc(s){return String(s??'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/\"/g,'&quot;');}
function toolIcon(){return '';}
function li(){return '';}
function t(s){return s;}
function _toolActionKind(tc){return tc.name==='terminal'?'shell':'unknown';}
function _toolActionLabelText(tc){return tc.name;}
function _toolDisclosureIdentity(tc){return tc.id||'';}
function _toolCardAllowsDetail(){return true;}
function _toolCardPreviewText(){return 'metadata';}
function _formatToolArgPreview(){return 'args';}
function _toolDetailLeadText(kind,tc){leads++;return tc.args.command||'';}
function _toolDetailLeadLabel(){return 'Shell';}
function _isMemorySave(){return false;}
function _isSkillUpdate(){return false;}
function _worklogDetailsExpandedDefault(){return false;}
function _copyText(s){copied=s;return Promise.resolve();}
function _postProcessWithAnchorSuppression(el){highlights++;addCopyButtons(el);initTreeViews(el);}
function _materializeTransparentToolDetail(){return false;}
"""

EXERCISE = r"""
const tc={id:'history-1',name:'terminal',args:{command:'printf preserved'},done:true,
 snippet:'@@ -1 +1 @@\n-before\n+after\n'+(' extra\n'.repeat(150)),is_diff:true};
const row=buildToolCard(tc);document.body.appendChild(row);
const collapsed={details:row.querySelectorAll('.tool-card-detail').length,leads,diffs,highlights};
// An innerHTML round-trip drops every JS property and closure handler.
const host=document.createElement('div');host.innerHTML=row.outerHTML;row.remove();document.body.appendChild(host);
const clone=host.firstElementChild;
clone.setAttribute('data-event-type','tool');
const copyWorkBefore=[leads,diffs,highlights,trees];
_copyEventToClipboard(clone,null);
const cachedCopy={text:eventCopied,unhydrated:!clone.querySelector('.tool-card-detail'),
 unchangedWork:JSON.stringify(copyWorkBefore)===JSON.stringify([leads,diffs,highlights,trees]),
 sourceRetained:clone.hasAttribute('data-tool-detail-source'),dataStillAbsent:!clone._tcData};
const secretClone=clone.cloneNode(true);
secretClone.setAttribute('data-tool-detail-source',JSON.stringify({...tc,args:{command:'printf FAKE-COPY-SECRET'}}));
window._redactToolTargetLabel=s=>s.replaceAll('FAKE-COPY-SECRET','[REDACTED]');
_copyEventToClipboard(secretClone,null);cachedCopy.redacted=eventCopied.includes('[REDACTED]')&&!eventCopied.includes('FAKE-COPY-SECRET');
delete window._redactToolTargetLabel;
const malformedClone=clone.cloneNode(true);malformedClone.setAttribute('data-tool-detail-source','{invalid');
_copyEventToClipboard(malformedClone,null);cachedCopy.malformedFallback=eventCopied==='tool: terminal';
clone.querySelector('.tool-card-header').click();
const opened={details:clone.querySelectorAll('.tool-card-detail').length,command:clone.textContent.includes('printf preserved'),
 diff:!!clone.querySelector('.diff-plus'),open:clone.querySelector('.tool-card').classList.contains('open'),highlights};
const more=clone.querySelector('.tool-card-more');if(more)more.click();
opened.full=!!clone.querySelector('.tool-card-result')?.textContent.includes(' extra');
const before=leads;clone.querySelector('.tool-card-header').click();clone.querySelector('.tool-card-header').click();
opened.reused=leads===before&&clone.querySelectorAll('.tool-card-detail').length===1;
const restored=buildToolCard(tc);document.body.appendChild(restored);
_setWorklogDetailDisclosureOpen(restored.querySelector('.tool-card'),true);
const disclosure=restored.querySelectorAll('.tool-card-detail').length;
const live=buildToolCard({...tc,done:false});document.body.appendChild(live);
const streaming=live.querySelectorAll('.tool-card-detail').length===1&&live.querySelector('.tool-card-running')!==null;
function structured(raw){const wrap=document.createElement('div');wrap.className='code-tree-wrap';wrap.dataset.raw=raw;wrap.dataset.lang='json';
 wrap.innerHTML='<div class="pre-header">json</div><pre class="tree-raw-view"><code>'+esc(raw)+'</code></pre>';return wrap;}
window._structuredCodeDefaultView='off';window._structuredCodeAutoTreeLines=10;
const wrap=structured(JSON.stringify({outer:{a:1,b:{c:[1,2,3]}}},null,2));document.body.appendChild(wrap);
const treeBefore=trees;initTreeViews(wrap.parentElement);
const rawModeBuilds=trees-treeBefore;
const cache=document.createElement('div');cache.innerHTML=wrap.outerHTML;wrap.remove();document.body.appendChild(cache);
const toggle=cache.querySelector('.tree-toggle-btn');if(toggle)toggle.click();
const treeOpened=!!cache.querySelector('.tree-view:not(.tree-hidden) .tree-node');
// Clone *initialized* tree markup, then verify both controls survive.
const treeCache=document.createElement('div');treeCache.innerHTML=cache.innerHTML;cache.remove();document.body.appendChild(treeCache);
const treeHead=treeCache.querySelector('.tree-collapsible');if(treeHead)treeHead.click();
const nodeToggled=!!treeCache.querySelector('.tree-view > .tree-node > .tree-children.tree-collapsed');
const rawToggle=treeCache.querySelector('.tree-toggle-btn');if(rawToggle)rawToggle.click();
const rawRestored=!!treeCache.querySelector('.tree-view.tree-hidden');
addCopyButtons(treeCache);const copyCache=document.createElement('div');copyCache.innerHTML=treeCache.innerHTML;
 document.body.appendChild(copyCache);const copy=copyCache.querySelector('.code-copy-btn');if(copy)copy.click();
const copiedRaw=copied===wrap.dataset.raw;
window._structuredCodeDefaultView='on';
const hidden=document.createElement('div');hidden.className='tool-card';hidden.appendChild(structured('{"large":[1,2,3]}'));document.body.appendChild(hidden);
const hiddenBefore=trees;initTreeViews(hidden);const hiddenBuilds=trees-hiddenBefore;
const result={cachedCopy,collapsed,opened,disclosure,streaming,rawModeBuilds,treeOpened,nodeToggled,rawRestored,copiedRaw,hiddenBuilds};
document.getElementById('result').textContent=JSON.stringify(result);
"""


@pytest.fixture(scope="module")
def measured(tmp_path_factory):
    source = (ROOT / "static/ui.js").read_text()
    names = ["buildToolCard", "_colorDiffLines", "_snippetLooksLikeDiff", "_toggleToolDiff",
             "_setWorklogDetailDisclosureOpen", "_structuredCodeMode", "_structuredCodeThreshold",
             "_structuredCodeShowTree", "initTreeViews", "_buildTreeDOM", "addCopyButtons",
             "_hydrateToolCardDetail", "_installLazyDetailDelegates", "_ensureStructuredTree",
             "_toggleStructuredTree", "_toggleStructuredTreeNode", "_copyCodeBlock",
             "_copyEventToClipboard"]
    functions = []
    for name in names:
        match = re.search(r"^function " + name + r"\([\s\S]*?^}", source, re.M)
        if match:
            functions.append(match.group())
    script = PRELUDE + "\n" + "\n".join(functions) + r"""
const originalTree=_buildTreeDOM;_buildTreeDOM=function(v,d){trees++;return originalTree(v,d);};
const originalDiff=_colorDiffLines;_colorDiffLines=function(v){diffs++;return originalDiff(v);};
try{
""" + EXERCISE + r"""
}catch(error){document.getElementById('result').textContent=JSON.stringify({error:String(error),stack:error.stack});}
"""
    trial = tmp_path_factory.mktemp("lazy-detail-chromium")
    page = trial / "test.html"
    page.write_text('<!doctype html><meta charset="utf-8"><pre id="result"></pre><script>'
                    + script.replace("</script", "<\\/script") + "</script>")
    result = subprocess.run([CHROMIUM, "--headless", "--no-sandbox", "--disable-gpu",
                             "--no-proxy-server", "--disable-background-networking",
                             "--disable-dev-shm-usage", f"--user-data-dir={trial / 'profile'}",
                             "--dump-dom", page.as_uri()], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-2000:]
    match = re.search(r'<pre id="result">([\s\S]*?)</pre>', result.stdout)
    assert match and match.group(1), result.stdout[-2000:]
    output = json.loads(html.unescape(match.group(1)))
    assert "error" not in output, output
    return output


def test_collapsed_cached_tool_copy_keeps_payload_without_hydration(measured):
    copied = measured["cachedCopy"]
    assert 'printf preserved' in copied["text"]
    assert 'output:\n' in copied["text"]
    assert copied["text"].endswith(' extra\n' * 150)
    for key in ("unhydrated", "unchangedWork", "sourceRetained", "dataStillAbsent",
                "redacted", "malformedFallback"):
        assert copied[key], (key, copied)


def test_historical_collapsed_detail_never_constructs_discarded_body(measured):
    assert measured["collapsed"] == {"details": 0, "leads": 0, "diffs": 0, "highlights": 0}


def test_historical_detail_hydrates_after_html_cache_and_reuses_body(measured):
    assert measured["opened"]["details"] == 1
    for key in ("command", "diff", "open", "full", "reused"):
        assert measured["opened"][key], (key, measured)
    assert measured["disclosure"] == 1
    assert measured["streaming"]


def test_structured_raw_and_collapsed_details_defer_tree_dom(measured):
    assert measured["rawModeBuilds"] == 0
    assert measured["hiddenBuilds"] == 0
    assert measured["treeOpened"]


def test_structured_tree_and_copy_controls_survive_html_cache(measured):
    for key in ("nodeToggled", "rawRestored", "copiedRaw"):
        assert measured[key], (key, measured)
