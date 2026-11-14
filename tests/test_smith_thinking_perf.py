"""Render-scoped reasoning de-echo correctness and linear work budgets (real JS)."""
from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node not installed")

DRIVER = r"""
const fs=require('fs');
const src=fs.readFileSync(process.argv[2],'utf8');
for(const name of ['_stripXmlToolCallsDisplay','_sanitizeThinkingDisplayText',
  '_normalizeThinkingEchoCompare','_stripVisibleAssistantEchoFromThinking',
  '_assistantTurnVisibleContentMap','_worklogReasoningTextFromMessage']){
  const match=src.match(new RegExp('^function '+name+'\\([^]*?^}', 'm'));
  if(!match) throw Error(name);
  eval(match[0]);
}
function _assistantVisibleContentForReasoningCompare(m){return m.content||'';}
function _assistantReasoningPayloadText(m){return m.reasoning||'';}
let calls=0,chars=0;
const normalize=_normalizeThinkingEchoCompare;
_normalizeThinkingEchoCompare=function(text){calls++;chars+=String(text||'').length;return normalize(text);};
function reference(thinking,...visible){
 const clean=_sanitizeThinkingDisplayText(thinking), norm=normalize(clean);
 return !norm||visible.some(v=>normalize(v)&&normalize(v)===norm)?'':clean;
}
const n=512;
const rows=Array.from({length:n},(_,i)=>({rawIdx:i,m:{role:'assistant',
 content:'Visible '+i+'  '+('body '.repeat(24)),reasoning:i%3?'Private '+i:'Visible '+((i+7)%n)+'\n'+('body '.repeat(24))}}));
let map=_assistantTurnVisibleContentMap(rows);
const outputs=rows.map(({m,rawIdx})=>_worklogReasoningTextFromMessage(m,rawIdx,new Set(),m.content,rows[n-1].m.content,map.get(rawIdx)));
const expected=rows.map(({m})=>reference(m.reasoning,m.content,rows[n-1].m.content,...rows.map(r=>r.m.content)));
const budget={calls,chars,inputChars:rows.reduce((s,r)=>s+r.m.content.length+r.m.reasoning.length,0)};
const shared=new Set(map.values()).size;
rows[7].m.content='Changed answer';
rows[0].m.reasoning='Changed answer';
map=_assistantTurnVisibleContentMap(rows);
const fresh=_worklogReasoningTextFromMessage(rows[0].m,0,new Set(),'', '',map.get(0));
const split=[{rawIdx:0,m:{role:'assistant',content:'echo',reasoning:'echo'}},
 {rawIdx:1,m:{role:'user',content:'boundary'}},
 {rawIdx:2,m:{role:'assistant',content:'other',reasoning:'echo'}}];
const splitMap=_assistantTurnVisibleContentMap(split);
const boundary=_worklogReasoningTextFromMessage(split[2].m,2,new Set(),'', '',splitMap.get(2));
const legacyCases=[[' a\n b ','a b'],['<function_calls>private</function_calls> kept','other'],['Real reasoning','real reasoning'],['  ',''],['text','prefix text']];
const legacy=legacyCases.every(([a,b])=>_stripVisibleAssistantEchoFromThinking(a,b)===reference(a,b));
process.stdout.write(JSON.stringify({budget,shared,fresh,boundary,legacy,equal:JSON.stringify(outputs)===JSON.stringify(expected),n}));
"""


@pytest.fixture(scope="module")
def measured(tmp_path_factory):
    driver = tmp_path_factory.mktemp("thinking-linear") / "driver.js"
    driver.write_text(DRIVER)
    result = subprocess.run([NODE, str(driver), str(ROOT / "static/ui.js")],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_reasoning_comparison_work_is_linear_per_render(measured):
    budget = measured["budget"]
    assert budget["calls"] <= 5 * measured["n"], budget
    assert budget["chars"] <= 5 * budget["inputChars"], budget
    assert measured["shared"] == 1, "one immutable comparison context per turn, not N copied lists"


def test_reasoning_comparison_preserves_echo_semantics_and_render_freshness(measured):
    assert measured["equal"]
    assert measured["legacy"]
    assert measured["fresh"] == ""
    assert measured["boundary"] == "echo"
