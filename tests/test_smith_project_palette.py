"""Project colour presets and real Chromium menu interaction; no live API writes."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
ORIGINAL = ['#7cb9ff', '#f5c542', '#e94560', '#50c878', '#c084fc', '#fb923c', '#67e8f9', '#f472b6']


def sources():
    source = (ROOT / 'static/sessions.js').read_text()
    match = re.search(r'const PROJECT_COLORS=\[[\s\S]*?\];', source)
    assert match is not None
    palette = match.group()
    menu = source[source.index('function _showProjectContextMenu('):source.index('async function _confirmDeleteProject(')]
    return palette, menu


class ProjectPaletteTests(unittest.TestCase):
    def test_more_unique_safe_choices_preserve_original_prefix(self):
        palette, _ = sources()
        result = subprocess.run(['node'], input=palette+'\nconsole.log(JSON.stringify(PROJECT_COLORS));',
                                text=True, capture_output=True, check=True)
        colours = json.loads(result.stdout)
        self.assertEqual(len(colours), 32)
        self.assertEqual(len(set(colours)), 32)
        self.assertEqual(colours[:8], ORIGINAL)
        self.assertTrue(all(re.fullmatch(r'#[0-9a-f]{6}', c) for c in colours))

    def test_real_browser_grid_selection_reopen_and_failure(self):
        browser = shutil.which('chromium')
        assert browser is not None, 'Chromium required for actual DOM/layout evidence'
        palette, menu = sources()
        fixture = r'''
const assert=(v,m)=>{if(!v)throw Error(m);};
const calls=[],notices=[];let renders=0,fail=false;
const project={project_id:'fixture',name:'Existing project',color:'#7CB9FF'};
async function api(url,options){calls.push({url,method:options.method,...JSON.parse(options.body)});if(fail)throw Error('fixture failure');project.color=JSON.parse(options.body).color;}
async function renderSessionList(){renders++;}
function showToast(text){notices.push(text);}
function _startProjectRename(){throw Error('unexpected rename');}
function _confirmDeleteProject(){throw Error('unexpected delete');}
function t(key){return key;}
(async()=>{
 _showProjectContextMenu({clientX:innerWidth-2,clientY:innerHeight-2},project,null);
 let panel=document.querySelector('.project-ctx-menu');
 let swatches=[...panel.querySelectorAll('button[data-project-color]')];
 assert(swatches.length===32,'expected 32 accessible swatches, got '+swatches.length);
 assert(swatches.every(b=>b.type==='button'&&b.title&&b.getAttribute('aria-label')),'unlabelled button');
 assert(swatches[0].getAttribute('aria-pressed')==='true','existing uppercase assignment not selected');
 const rect=panel.getBoundingClientRect(),first=swatches[0].getBoundingClientRect(),last=swatches[31].getBoundingClientRect();
 assert(rect.left>=0&&rect.right<=innerWidth&&rect.top>=0&&rect.bottom<=innerHeight,'menu outside viewport');
 assert(panel.scrollWidth<=panel.clientWidth,'horizontal overflow');
 assert(last.top>first.top,'palette did not wrap');
 assert(swatches.every(b=>{const r=b.getBoundingClientRect();return r.width>=24&&r.height>=24;}),'undersized targets');
 swatches[31].focus();assert(document.activeElement===swatches[31],'keyboard focus unavailable');
 swatches[31].dispatchEvent(new MouseEvent('click',{bubbles:true}));
 await new Promise(r=>setTimeout(r,10));
 assert(calls.length===1&&calls[0].url==='/api/projects/rename'&&calls[0].method==='POST'&&calls[0].project_id==='fixture'&&calls[0].name==='Existing project'&&calls[0].color===PROJECT_COLORS[31],'wrong persistence payload');
 assert(Object.keys(calls[0]).sort().join(',')==='color,method,name,project_id,url','unexpected persistence fields');
 assert(renders===1&&notices.includes('Color updated'),'success did not refresh');
 assert(!document.querySelector('.project-ctx-menu'),'selection did not close');
 _showProjectContextMenu({clientX:4,clientY:4},project,null);
 panel=document.querySelector('.project-ctx-menu');
 assert(panel.querySelector('[aria-pressed="true"]').dataset.projectColor===PROJECT_COLORS[31],'reopened selection lost');
 fail=true;panel.querySelector('button[data-project-color]').click();await new Promise(r=>setTimeout(r,10));
 assert(notices.some(x=>x.includes('Color update failed')),'failure not surfaced');
 assert(project.color===PROJECT_COLORS[31]&&renders===1,'failure changed colour or rerendered');
 document.getElementById('result').textContent=JSON.stringify({ok:true,width:innerWidth,theme:document.body.dataset.theme,count:swatches.length,rows:4,bounds:{left:rect.left,right:rect.right,top:rect.top,bottom:rect.bottom}});
})().catch(e=>document.getElementById('result').textContent=JSON.stringify({ok:false,error:e.message}));
'''
        for width in (1440, 320):
            for theme in ('light', 'dark'):
                with self.subTest(width=width, theme=theme), tempfile.TemporaryDirectory(prefix='palette-browser-') as directory:
                    root = Path(directory)
                    style = '--surface:#fff;--border:#bbb;--text:#222;' if theme=='light' else '--surface:#202020;--border:#666;--text:#eee;'
                    page = '<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><link rel="stylesheet" href="'+(ROOT/'static'/'style.css').as_uri()+'"><style>body{margin:0;'+style+'}</style><body data-theme="'+theme+'"><pre id="result"></pre><script>'+palette+menu+fixture+'</script>'
                    (root/'test.html').write_text(page)
                    run = subprocess.run(['node',str(ROOT/'tests'/'smith_project_palette_browser.js'),
                                          browser,(root/'test.html').as_uri(),str(width),str(root/'profile')],
                                         text=True,capture_output=True,timeout=30)
                    self.assertEqual(run.returncode,0,run.stderr[-1000:])
                    evidence = json.loads(run.stdout.strip())
                    self.assertTrue(evidence['ok'],evidence)
                    self.assertEqual(evidence['width'],width)
                    print('PROJECT_PALETTE_BROWSER '+json.dumps(evidence))


if __name__ == '__main__':
    unittest.main(verbosity=2)
