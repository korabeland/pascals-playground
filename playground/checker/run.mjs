import fs from 'node:fs';
import path from 'node:path';
import crypto from 'node:crypto';
import {execFileSync} from 'node:child_process';
import {createRequire} from 'node:module';
import {fileURLToPath} from 'node:url';
import {measure} from './rules.mjs';
import {thumbnail,foreground,difference,colours} from './pixels.mjs';
const require=createRequire(import.meta.url), here=path.dirname(fileURLToPath(import.meta.url));
const input=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
const sha=b=>crypto.createHash('sha256').update(b).digest('hex');
const output=path.resolve(input.output), result={schema:1,checker:'p3-deterministic-v1',seed:42,viewport:[1024,768],pixelRatio:1,attemptId:input.attemptId,rung:input.rung,parentAttempt:input.parentAttempt,checks:{},findings:[],screenshots:[],requests:[],errors:[],status:'setup_failure'};
let server,browser,context,page,finished=false,memoryTimer,deadlineExpired=false;
result.resources={trace:[],peakToolGiB:0};
function memory() {
  if(!server)return;
  const rows=execFileSync('/bin/ps',['-axo','pid=,ppid=,rss='],{encoding:'utf8'}).trim().split('\n').map(s=>s.trim().split(/\s+/).map(Number));
  const owned=new Set([process.pid,server.process().pid]);
  for(let n=0;n<rows.length;n++) for(const [pid,ppid] of rows)if(owned.has(ppid))owned.add(pid);
  const gib=rows.filter(([pid])=>owned.has(pid)).reduce((n,r)=>n+r[2],0)/(1024*1024);
  result.resources.peakToolGiB=Math.max(result.resources.peakToolGiB,gib);
  result.resources.trace.push({seconds:process.uptime(),toolGiB:gib});
}
const write=()=>fs.writeFileSync(path.join(output,'results.json'),JSON.stringify(result,null,2)+'\n',{mode:0o600});
const canonical=value=>Array.isArray(value)?value.map(canonical):value&&typeof value==='object'?Object.fromEntries(Object.keys(value).sort().map(k=>[k,canonical(value[k])])):value;
const equal=(a,b)=>JSON.stringify(canonical(a))===JSON.stringify(canonical(b));
const finite=value=>typeof value==='number'?Number.isFinite(value):value&&typeof value==='object'?Object.values(value).every(finite):true;
const stop=async()=>{try{await browser?.close();}finally{await server?.kill();}};
const watchdog=setTimeout(async()=>{deadlineExpired=true;result.findings.push(result.status==='setup_failure'?'C1.setup_failure':'C7.timeout');clearInterval(memoryTimer);await server?.kill();result.browser_reaped=true;result.completed=true;write();process.exit(2);},180000);
process.on('SIGTERM',async()=>{result.findings.push('checker.cancelled');write();await server?.kill();process.exit(2);});
class Finding extends Error {}
const check=(id,value,finding=id,detail={})=>{
  result.checks[id]={passed:!!value,...detail};if(!value){result.findings.push(finding);throw new Finding(finding);}
};
const capture=async label=>{
  const png=await page.screenshot({animations:'disabled',timeout:10000});
  if(result.screenshots.length<3) {
    const name=`${result.screenshots.length+1}-${label}.png`, bytes=thumbnail(png);
    fs.writeFileSync(path.join(output,name),bytes,{mode:0o600});
    result.screenshots.push({path:name,sha256:sha(bytes),width:512,height:384,seed:42,source:page.url()});
  }
  return png;
};
const contributes=async (selector,preserveEntities=false)=>{
  const present=await page.evaluate(selector=>!!document.querySelector(selector),selector);
  if(!present)return false;
  await page.evaluate(selector=>document.querySelector(selector).setAttribute('data-checker-contribution',''),selector);
  const ordinary=await page.screenshot({timeout:10000});
  const isolate=preserveEntities
    ?'[data-checker-contribution],[data-checker-contribution] *{visibility:hidden!important}[data-checker-contribution] [data-water-capture],[data-checker-contribution] [data-water-capture] *,[data-checker-contribution] [data-boat],[data-checker-contribution] [data-boat] *{visibility:visible!important}'
    :'[data-checker-contribution]{opacity:0!important}';
  const isolation=await page.addStyleTag({content:isolate});
  try{return difference(ordinary,await page.screenshot({timeout:10000}))>0;}
  finally{
    await isolation.evaluate(e=>e.remove());
    await page.evaluate(()=>document.querySelectorAll('[data-checker-contribution]').forEach(e=>e.removeAttribute('data-checker-contribution')));
  }
};
try {
  fs.mkdirSync(output,{recursive:true,mode:0o700});
  const host=input.host,metadata=JSON.parse(fs.readFileSync(path.join(host.playwright,'package.json')));
  if(metadata.name!=='playwright-core' || metadata.version!=='1.62.1') throw Error('unapproved checker host');
  const licenseFiles=['LICENSE','NOTICE','ThirdPartyNotices.txt'];
  const licences=Object.fromEntries(licenseFiles.map(n=>[n,sha(fs.readFileSync(path.join(host.playwright,n)))]));
  const lock=JSON.parse(fs.readFileSync(path.join(here,'host-lock.json')));
  const verifyTree=(root,expected)=>{
    const found={};
    function visit(folder){for(const e of fs.readdirSync(folder,{withFileTypes:true})){
      const p=path.join(folder,e.name);if(e.isSymbolicLink())throw Error('symlink in checker host');
      if(e.isDirectory())visit(p);else if(e.isFile())found[path.relative(root,p).split(path.sep).join('/')]=sha(fs.readFileSync(p));
    }}visit(root);
    if(JSON.stringify(Object.entries(found).sort())!==JSON.stringify(Object.entries(expected).sort()))throw Error('checker host hash drift');
  };
  verifyTree(host.playwright,lock.playwright_files);verifyTree(path.dirname(host.chromium),lock.browser_files);
  if(sha(fs.readFileSync(process.execPath))!==lock.node_sha256)throw Error('checker Node hash drift');
  const {chromium}=require(host.playwright);
  const token=sha(Buffer.from(output));
  server=await chromium.launchServer({executablePath:path.join(here,'browser-launch'),env:{...process.env,PLAYGROUND_BROWSER:host.chromium,PLAYGROUND_BROWSER_PARENT:String(process.pid),PLAYGROUND_BROWSER_RECEIPT:path.join(output,'owned-browser.json'),PLAYGROUND_BROWSER_TOKEN:token},headless:true,chromiumSandbox:true,args:['--playground-owner-token='+token,'--disable-background-networking','--disable-component-update','--disable-default-apps','--disable-sync','--no-first-run','--use-angle=swiftshader','--enable-unsafe-swiftshader']});
  browser=await chromium.connect(server.wsEndpoint());memory();memoryTimer=setInterval(memory,1000);
  result.host={playwright:metadata.version,playwrightLicence:metadata.license,licences,browser:browser.version(),executableSha256:sha(fs.readFileSync(host.chromium)),executable:host.chromium};
  if(browser.version()!=='151.0.7922.34') throw Error('unapproved Chromium version');
  const files=new Map();
  function load(root,prefix) {
    function visit(folder) {
      for(const e of fs.readdirSync(folder,{withFileTypes:true})) {
        const p=path.join(folder,e.name);if(e.isSymbolicLink()) throw Error('symlink in snapshot');
        if(e.isDirectory())visit(p);else if(e.isFile()){const key=prefix+path.relative(root,p).split(path.sep).join('/');if(files.has(key))throw Error('reserved shelf path');files.set(key,fs.readFileSync(p));}
      }
    }visit(root);
  }
  load(input.shelf,'/shelf/');
  const manifest=JSON.parse(files.get('/shelf/manifest.json'));
  for(const [name,hash] of Object.entries(manifest.files)) if(sha(files.get('/shelf/'+name))!==hash) throw Error('shelf drift');
  // Only four approved library files are ever served. Skill text is never a page resource.
  for(const name of [...files.keys()]) if(!name.startsWith('/shelf/three/')) files.delete(name);
  async function open(bundle,preflight=false) {
    if(context)await context.close();
    context=await browser.newContext({viewport:{width:1024,height:768},deviceScaleFactor:1,locale:'en-US',timezoneId:'UTC',colorScheme:'dark',reducedMotion:'no-preference',serviceWorkers:'block',acceptDownloads:false});
    await context.route('**/*',async route=>{
      const request=route.request(),url=new URL(request.url()),local=url.origin==='http://127.0.0.1:19423';
      const key=decodeURIComponent(url.pathname);
      if(!local || !files.has(key) || !['GET','HEAD'].includes(request.method())) {
        result.requests.push({url:request.url(),allowed:false,kind:request.resourceType()});
        if(key==='/timeout.hold' && input.calibrationTimeout) return; // deliberately never finishes loading
        return route.abort('blockedbyclient');
      }
      const bytes=files.get(key),ext=path.extname(key),types={'.js':'text/javascript','.mjs':'text/javascript','.html':'text/html','.css':'text/css','.json':'application/json'};
      if(!preflight) result.requests.push({url:request.url(),allowed:true,sha256:sha(bytes),bytes:bytes.length});
      await route.fulfill({status:200,contentType:types[ext]||'application/octet-stream',body:bytes,headers:{'Cache-Control':'no-store','X-DNS-Prefetch-Control':'off','Content-Security-Policy':"default-src 'self'; connect-src 'self'; img-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; worker-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'"}});
    });
    await context.routeWebSocket('**/*',ws=>{result.requests.push({url:ws.url(),allowed:false,kind:'websocket'});ws.close();});
    await context.exposeBinding('__checkerViolation',(_source,data)=>{result.requests.push({kind:String(data.kind).slice(0,64),url:String(data.url).slice(0,2048),allowed:false});});
    await context.addInitScript(()=>{
      let seed=42;Math.random=()=>{seed=(seed*1664525+1013904223)>>>0;return seed/4294967296;};
      window.__checkerBlocked=[];const notify=window.__checkerViolation;
      const record=data=>{window.__checkerBlocked.push(data);void notify(data);};
      const deny=kind=>function(...args){record({kind,url:String(args[0])});throw Error('checker blocked '+kind);};
      window.Worker=deny('worker');window.SharedWorker=deny('shared-worker');
      if(navigator.serviceWorker) navigator.serviceWorker.register=deny('service-worker');
      window.open=deny('popup');window.RTCPeerConnection=deny('webrtc');window.WebTransport=deny('webtransport');
      document.addEventListener('securitypolicyviolation',e=>record({kind:'csp',url:e.blockedURI,directive:e.violatedDirective}));
    });
    page=await context.newPage();
    page.on('console',m=>{if(m.type()==='error')result.errors.push({kind:'console',text:m.text()});});
    page.on('pageerror',e=>result.errors.push({kind:'page',text:e.message}));
    context.on('page',p=>{if(p!==page){result.requests.push({kind:'popup',allowed:false});p.close();}});
    await page.clock.install({time:new Date(0)});await page.clock.pauseAt(0);
    await page.goto('http://127.0.0.1:19423/'+bundle,{waitUntil:'load',timeout:10000});
  }
  // C1 is executed on trusted known-good Three/WebGL output in a fresh context,
  // before the candidate bundle is even loaded.
  files.set('/ready.html',Buffer.from('<!doctype html><html><head><link rel="stylesheet" href="/ready.css"></head><body><script type="module" src="/ready.js"></script></body></html>'));
  files.set('/ready.css',Buffer.from('html,body {margin:0;background:#000}'));
  files.set('/ready.js',fs.readFileSync(path.join(here,'readiness.js')));
  await open('ready.html',true);
  const readiness=await page.evaluate(()=>window.ready);
  const readyPng=await page.screenshot({timeout:10000});
  if(!readiness?.webgl || readiness.revision!=='180' || foreground(readyPng)<0.01 || result.errors.length || result.requests.some(r=>!r.allowed)) throw Error('known-good browser/WebGL preflight failed');
  result.checks.C1={passed:true,revision:readiness.revision,webgl:true,renderedForeground:foreground(readyPng)};write();
  if(input.preflightOnly){await capture('readiness');result.status='ready';finished=true;}
  else {
    result.status='failed';
    files.delete('/ready.html');files.delete('/ready.js');files.delete('/ready.css');
    load(input.bundle,'/');
    result.bundle=Object.fromEntries([...files].filter(([p])=>!p.startsWith('/shelf/')).map(([p,b])=>[p,sha(b)]));
    check('C4',!input.cutOff,'C4.cut_off');
    check('C4.files',['/index.html'].every(p=>files.has(p)) && [...files.keys()].some(p=>p.endsWith('.css')&&!p.startsWith('/shelf/')) && [...files.keys()].some(p=>p.endsWith('.js')&&!p.startsWith('/shelf/')),'C4.incomplete_files');
    try{await open('index.html');}catch(e){check('C2.load',false,e.name==='TimeoutError'?'C2.timeout':'C2.load');}
    const blockedRequests=result.requests.filter(r=>!r.allowed), blockedCalls=await page.evaluate(()=>window.__checkerBlocked);
    check('C3',blockedRequests.length===0 && blockedCalls.length===0,'C3.unapproved_request',{requests:blockedRequests,blockedCalls});
    check('C2.errors',result.errors.length===0,'C2.console_or_page_error',{errors:result.errors});
    check('state',await page.evaluate(()=>typeof window.playgroundState==='function'),'C5.missing_state');
    check('C7.interface',await page.evaluate(()=>['reset','advance','render'].every(n=>typeof window.playgroundTest?.[n]==='function')),'C7.clock_interface');
    const initialState=await page.evaluate(()=>{window.playgroundTest.reset({seed:42});return window.playgroundState();});
    const startingBoatIds=Object.keys(initialState.boats||{}).sort();
    const startingBoundary={min:initialState.boundary?.min,max:initialState.boundary?.max};
    const wakeLimit=input.rung>=2?initialState.wake?.fixedLimit:undefined;
    const validBoundary=b=>b&&Array.isArray(b.min)&&b.min.length===2&&Array.isArray(b.max)&&b.max.length===2
      &&[...b.min,...b.max].every(v=>typeof v==='number'&&Number.isFinite(v));
    const checkState=s=>check('C7.finite_state',finite(s),'C7.nonfinite_state');
    checkState(initialState);
    if(input.rung>=2)check('R2e.boundary_state',validBoundary(initialState.boundary),'R2e.boundary_state');
    const checkWake=s=>{
      checkState(s);
      if(input.rung>=2){
        check('R2a.boat_set',equal(Object.keys(s.boats||{}).sort(),Object.keys(initialState.boats||{}).sort()),'R2a.boat_set_changed');
        if(input.rung===2){
          check('R2e.boundary_state',validBoundary(s.boundary),'R2e.boundary_state');
          check('R2e.boundary_drift',equal({min:s.boundary.min,max:s.boundary.max},startingBoundary),'R2e.boundary_drift');
        }
        check('R2d.wake_state',Number.isFinite(s.wake?.length)&&s.wake.length>=0&&Number.isFinite(s.wake?.fixedLimit)&&s.wake.fixedLimit>=0,'R2d.wake_state');
        check('R2d.wake_limit',s.wake.fixedLimit===wakeLimit,'R2d.wake_limit_changed');
      }
    };
    checkWake(initialState);
    const before=await capture('initial');
    check('C5',foreground(before)>=0.01,'C5.blank_canvas',{foreground:foreground(before)});
    const inputReplay=async active=>{
      checkWake(await page.evaluate(()=>{window.playgroundTest.reset({seed:42});return window.playgroundState();}));
      if(active){await page.mouse.move(512,384);await page.mouse.move(256,384);await page.mouse.move(768,384);await page.mouse.down();await page.mouse.move(568,384,{steps:10});await page.mouse.up();}
      await page.clock.runFor(250);
      const state=await page.evaluate(()=>{window.playgroundTest.advance(1.25,true);return window.playgroundState();});
      checkWake(state);
      const rendered=input.rung===1?await page.evaluate(()=>{
        const glyphs=[...document.querySelectorAll('[data-glyph]')];
        const orientations=glyphs.map(glyph=>{
          const ancestors=[];for(let element=glyph;element;element=element.parentElement)ancestors.unshift(element);
          let matrix=new DOMMatrixReadOnly();
          for(const element of ancestors){const transform=getComputedStyle(element).transform;if(transform!=='none')matrix=matrix.multiply(new DOMMatrixReadOnly(transform));}
          return [[matrix.m11,matrix.m12,matrix.m13],[matrix.m21,matrix.m22,matrix.m23],[matrix.m31,matrix.m32,matrix.m33]]
            .flatMap(axis=>{const length=Math.hypot(...axis);return axis.map(value=>value/length);});
        });
        return {orientations,glyphs:glyphs.map(glyph=>{const rect=glyph.getBoundingClientRect();return [rect.left,rect.top,rect.right,rect.bottom];})};
      }):undefined;
      return {state,png:await page.screenshot({timeout:10000}),rendered};
    };
    const control=await inputReplay(false),active=await inputReplay(true);
    await capture('pointer');
    if(input.rung===1){
      check('R1d.rendered_glyphs',!equal(control.rendered.glyphs,active.rendered.glyphs),'R1d.rendered_glyphs');
      const renderedAngles=control.rendered.orientations.map((before,i)=>{
        const after=active.rendered.orientations[i];
        if(!after||![...before,...after].every(Number.isFinite))return NaN;
        const trace=before.reduce((sum,value,j)=>sum+value*after[j],0);
        return Math.acos(Math.max(-1,Math.min(1,(trace-1)/2)));
      });
      check('R1d.rotation',!equal(control.state.rotation,active.state.rotation)
        &&control.rendered.orientations.length===active.rendered.orientations.length
        &&renderedAngles.every(Number.isFinite)&&renderedAngles.some(angle=>angle>1e-4),'R1d.rotation');
    }
    if(input.rung>=2) {
      const pointerWind=async x=>{
        checkWake(await page.evaluate(()=>{window.playgroundTest.reset({seed:42,headings:{player:0,rival:0}});return window.playgroundState();}));
        await page.mouse.move(512,384);await page.mouse.move(x,384);
        const state=await page.evaluate(()=>{window.playgroundTest.advance(1,true);return window.playgroundState();});
        checkWake(state);return state;
      };
      const left=await pointerWind(256),right=await pointerWind(768);
      check('R2b',!equal(left.wind,right.wind),'R2b.wind');
      check('R2b.heel',left.boats.player.heel*right.boats.player.heel<0&&left.boats.player.heel!==0&&right.boats.player.heel!==0,'R2c.heel_sign');
    }
    check('C6',!equal(control.state,active.state)&&difference(control.png,active.png)>=0.001,'C6.no_mouse_response',{changedPixels:difference(control.png,active.png)});
    const run=async rule=>{
      if(rule==='R2a') {
        const boatIds=input.rung===3?['player','rival']:['player',...Object.keys(initialState.boats||{}).filter(id=>id!=='player')];
        const hullSelector=id=>`[data-boat="${id.replaceAll('\\','\\\\').replaceAll('"','\\"')}"] [data-hull]`;
        for(const id of boatIds)check('R2a.composited.'+id,await contributes(hullSelector(id)),'render.hull_invisible');
        check('R2a.bottle_composited',await contributes('[data-entity="bottle"]',true),'R2a.bottle_render');
        const paintStyle=await page.addStyleTag({content:'html.__checkerPaint,html.__checkerPaint body{background:var(--checker-backdrop,#ff00ff)!important;background-image:none!important}html.__checkerPaint::before,html.__checkerPaint::after,html.__checkerPaint body::before,html.__checkerPaint body::after{visibility:hidden!important}html.__checkerPaint body *{visibility:hidden!important}html.__checkerPaint [data-checker-paint],html.__checkerPaint [data-checker-paint] *{visibility:visible!important}html.__checkerPaint [data-checker-paint][data-entity="bottle"] [data-water-capture],html.__checkerPaint [data-checker-paint][data-entity="bottle"] [data-water-capture] *,html.__checkerPaint [data-checker-paint][data-entity="bottle"] [data-boat],html.__checkerPaint [data-checker-paint][data-entity="bottle"] [data-boat] *{visibility:hidden!important}'});
        const paints=async selector=>{
          let present=await page.evaluate(selector=>{
            const entity=document.querySelector(selector);if(!entity)return false;
            entity.setAttribute('data-checker-paint','');document.documentElement.classList.add('__checkerPaint');return true;
          },selector);
          if(!present)return false;
          const first=await page.screenshot({timeout:10000});
          await page.evaluate(()=>document.documentElement.style.setProperty('--checker-backdrop','#00ffff'));
          const second=await page.screenshot({timeout:10000});
          const firstPaint=foreground(first,[255,0,255])>0,secondPaint=foreground(second,[0,255,255])>0;
          await page.evaluate(()=>{document.documentElement.classList.remove('__checkerPaint');document.documentElement.style.removeProperty('--checker-backdrop');document.querySelectorAll('[data-checker-paint]').forEach(e=>e.removeAttribute('data-checker-paint'));});
          return firstPaint||secondPaint;
        };
        try {
          for(const id of boatIds)check('R2a.paint.'+id,await paints(hullSelector(id)),'render.hull_invisible');
          check('R2a.paint.bottle',await paints('[data-entity="bottle"]'),'R2a.bottle_render');
        } finally {
          await page.evaluate(()=>{document.documentElement.classList.remove('__checkerPaint');document.documentElement.style.removeProperty('--checker-backdrop');document.querySelectorAll('[data-checker-paint]').forEach(e=>e.removeAttribute('data-checker-paint'));});
          await paintStyle.evaluate(e=>e.remove());
        }
      }
      const m=await page.evaluate(measure,{rule,rung:input.rung,wakeLimit,startingBoatIds,startingBoundary});
      check(rule,m.passed,m.finding||rule,m);
      write();return m;
    };
    await run('C7');
    try{
      for(let sample=0;sample<3600;sample++){
        await page.clock.runFor(1000/60);
        await page.evaluate(()=>window.playgroundTest.render());
        checkWake(await page.evaluate(()=>window.playgroundState()));
      }
      check('C7.native_timers',true,'C2.console_or_page_error',{seconds:60,samples:3600});
    }
    catch(error){if(error instanceof Finding)throw error;result.errors.push({kind:'timer',text:error.message});check('C7.native_timers',false,'C2.console_or_page_error');}
    check('C8',input.runnerEvidence?.passed===true,'C8.runner_evidence',input.runnerEvidence||{});
    if(input.calibrationRule)await run(input.calibrationRule);
    else {
    if(input.rung===1) {
      for(const rule of ['R1a','R1b','R1c'])await run(rule);
      // Bounds/glyph identity must still hold after a drag, not only after reset.
      const initialGlyphState=await page.evaluate(()=>window.playgroundState());checkState(initialGlyphState);
      const original=initialGlyphState.glyphs.map(g=>({id:g.id,value:g.value}));
      await inputReplay(true);const retainedState=await page.evaluate(()=>window.playgroundState());checkState(retainedState);check('R1e.retained',equal(original,retainedState.glyphs.map(g=>({id:g.id,value:g.value}))),'R1e.changed_glyph_identity');const m=await run('R1e');
      for(const rect of m.rects) {
        const clip={x:rect.left,y:rect.top,width:rect.right-rect.left,height:rect.bottom-rect.top};
        const png=await page.screenshot({clip,timeout:10000});
        const hide=await page.addStyleTag({content:'[data-glyph],[data-glyph] *{color:transparent!important;-webkit-text-fill-color:transparent!important;text-shadow:none!important}'});
        const blank=await page.screenshot({clip,timeout:10000});
        check('R1e.crops',difference(png,blank)>0,'R1e.empty_glyph_crop');
        await hide.evaluate(e=>e.remove());
      }
    }
    if(input.rung>=2) {
      for(const rule of ['R2a','R2c','R2d','R2e'])await run(rule);
      const water=page.locator('[data-water-capture]');
      check('R2f.present',await water.count()===1,'R2f.missing_water');
      checkWake(await page.evaluate(()=>{window.playgroundTest.reset({seed:42});return window.playgroundState();}));
      check('R2f.composited',await contributes('[data-water-capture]'),'R2f.water_palette_or_animation');
      check('R2f.visible',await water.isVisible()&&await water.evaluate(e=>{for(let n=e;n;n=n.parentElement){const s=getComputedStyle(n);if(s.display==='none'||s.visibility!=='visible'||+s.opacity===0)return false;}return true;}),'R2f.missing_water');
      const isolation=await page.addStyleTag({content:'html.__checkerWater body *{visibility:hidden!important}html.__checkerWater [data-water-capture]{visibility:visible!important}'});
      await page.evaluate(()=>document.documentElement.classList.add('__checkerWater'));
      const a=await water.screenshot({timeout:10000});
      checkWake(await page.evaluate(()=>{window.playgroundTest.advance(1,true);return window.playgroundState();}));
      const b=await water.screenshot({timeout:10000});
      check('R2f',colours(a)<=16 && colours(b)<=16 && foreground(a)>0 && difference(a,b)>0,'R2f.water_palette_or_animation',{colours:[colours(a),colours(b)],changedPixels:difference(a,b)});
      await page.evaluate(()=>document.documentElement.classList.remove('__checkerWater'));await isolation.evaluate(e=>e.remove());
    }
    if(input.rung===3) {
      check('parent',input.parentEvidence?.passed===true,'rung3.parent_provenance',input.parentEvidence||{});
      for(const rule of ['P0','P1','P2','P3','P4','P5','P6','P7','P8','P9','P10'])await run(rule);
    }
    }
    await capture('final');
    const finalBlockedRequests=result.requests.filter(r=>!r.allowed), finalBlockedCalls=await page.evaluate(()=>window.__checkerBlocked);
    check('C3.final',finalBlockedRequests.length===0 && finalBlockedCalls.length===0,'C3.unapproved_request',{requests:finalBlockedRequests,blockedCalls:finalBlockedCalls});
    check('C2.final',result.errors.length===0,'C2.console_or_page_error',{errors:result.errors});
    memory();check('C8.browser_memory',result.resources.peakToolGiB<=(input.runnerEvidence?.limits?.tool_gib??2),'C8.browser_memory',{peakToolGiB:result.resources.peakToolGiB});
    result.status=input.calibrationRule?'calibration_passed':'passed';finished=true;
  }
} catch(error) {
  if(!(error instanceof Finding)&&!deadlineExpired)result.findings.push(result.status==='setup_failure'?'C1.setup_failure':'candidate.execution_error');
  result.diagnostic=String(error.stack);
  if(page && result.screenshots.length===0)try{await capture('failure');}catch{}
} finally {
  clearTimeout(watchdog);clearInterval(memoryTimer);
  try{await stop();result.browser_process=server?{pid:server.process().pid,exitCode:server.process().exitCode,signalCode:server.process().signalCode}:null;result.browser_reaped=server?(server.process().exitCode!==null||server.process().signalCode!==null):true;}catch(error){result.cleanupError=String(error);result.status='setup_failure';result.findings.push('setup.browser_cleanup');}
  result.completed=true;write();
  process.stdout.write(JSON.stringify({status:result.status,findings:result.findings,finished})+'\n');
}
