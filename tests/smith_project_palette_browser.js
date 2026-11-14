// Disposable Chromium CDP harness: exact viewport, local fixture, no real API.
'use strict';
const {spawn}=require('child_process');
const [browser,page,width,profile]=process.argv.slice(2);
const child=spawn(browser,['--headless=new','--no-sandbox','--disable-gpu','--no-proxy-server',
  '--disable-background-networking','--no-first-run','--allow-file-access-from-files',
  '--remote-debugging-pipe','--user-data-dir='+profile,'about:blank'],
  {stdio:['ignore','ignore','ignore','pipe','pipe']});
let buffer='',serial=0;const pending=new Map();
child.stdio[4].on('data',data=>{buffer+=data.toString();let end;
  while((end=buffer.indexOf('\0'))>=0){const packet=buffer.slice(0,end);buffer=buffer.slice(end+1);if(!packet)continue;
    const msg=JSON.parse(packet),promise=pending.get(msg.id);if(promise){pending.delete(msg.id);msg.error?promise.reject(Error(msg.error.message)):promise.resolve(msg.result);}
  }});
function send(method,params={},sessionId){return new Promise((resolve,reject)=>{const id=++serial;pending.set(id,{resolve,reject});child.stdio[3].write(JSON.stringify({id,method,params,...(sessionId?{sessionId}:{})})+'\0');});}
const deadline=setTimeout(()=>{child.kill('SIGKILL');process.exitCode=1;console.error('Browser fixture deadline');},20000);
(async()=>{try{
  const target=await send('Target.createTarget',{url:'about:blank'});
  const {sessionId}=await send('Target.attachToTarget',{targetId:target.targetId,flatten:true});
  await send('Page.enable',{},sessionId);
  await send('Emulation.setDeviceMetricsOverride',{width:Number(width),height:900,deviceScaleFactor:1,mobile:false},sessionId);
  await send('Page.navigate',{url:page},sessionId);
  const expression=`new Promise((resolve,reject)=>{let n=0;const tick=()=>{const el=document.getElementById('result');if(el&&el.textContent){resolve(JSON.parse(el.textContent));return;}if(++n>100){reject(Error('Fixture result missing'));return;}setTimeout(tick,20);};tick();})`;
  // Navigation may still have the about:blank execution context; wait for load state.
  for(let i=0;i<100;i++){
    const check=await send('Runtime.evaluate',{expression:'location.href',returnByValue:true},sessionId);
    if(check.result.value===page)break;
    await new Promise(r=>setTimeout(r,20));
  }
  const result=await send('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true},sessionId);
  if(result.exceptionDetails)throw Error(result.exceptionDetails.text);
  console.log(JSON.stringify(result.result.value));
}finally{try{await send('Browser.close');}catch(_){}clearTimeout(deadline);}})().catch(e=>{console.error(e.message);child.kill('SIGKILL');process.exitCode=1;});
