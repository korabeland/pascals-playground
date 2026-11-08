// This function is checker-owned. It is evaluated against the page's documented
// clock/input/state interface, never supplied by the builder.
export function measure({rule, rung, wakeLimit, startingBoatIds, startingBoundary}) {
  const fail = text => { throw Error(text); };
  const ok = (value, text=rule) => { if(!value) fail(text); };
  const api=window.playgroundTest;let checking=false;
  const state=()=>{const s=structuredClone(window.playgroundState());if(checking)ok(finite(s),'C7.nonfinite_state');return s;};
  let lastFrame;
  const finite = x => {
    if(typeof x==='number') return Number.isFinite(x);
    if(x && typeof x==='object') return Object.values(x).every(finite);
    return true;
  };
  const canonical=value=>Array.isArray(value)?value.map(canonical):value&&typeof value==='object'?Object.fromEntries(Object.keys(value).sort().map(k=>[k,canonical(value[k])])):value;
  const equal = (a,b) => JSON.stringify(canonical(a))===JSON.stringify(canonical(b));
  const initial=state();
  const expectedBoatIds=startingBoatIds.slice().sort();
  const boatIds=s=>rung===3?['player','rival']:['player',...Object.keys(s.boats||{}).filter(id=>id!=='player')];
  const validBoundary=b=>b&&Array.isArray(b.min)&&b.min.length===2&&Array.isArray(b.max)&&b.max.length===2
    &&[...b.min,...b.max].every(v=>typeof v==='number'&&Number.isFinite(v));
  const checkBoundary=s=>{
    ok(validBoundary(s?.boundary),'R2e.boundary_state');
    if(rung===2)ok(equal({min:s.boundary.min,max:s.boundary.max},startingBoundary),'R2e.boundary_drift');
  };
  const painted=e=>{
    for(let n=e;n;n=n.parentElement){const s=getComputedStyle(n);if(s.display==='none'||s.visibility!=='visible'||+s.opacity===0)return false;}
    return true;
  };
  const dist = (a,b) => Math.hypot(a[0]-b[0],a[1]-b[1]);
  let boundaryFinding='R2e.hull_boundary';
  const reset = (settings={},finding='R2e.hull_boundary') => {
    boundaryFinding=finding;
    api.reset({seed:42,...settings});const s=state();
    if(rung>=2)checkBoundary(s);
    if(rung>=2)wakeState(s);
    if(rung>=2)ok(equal(Object.keys(s.boats||{}).sort(),expectedBoatIds),'R2a.boat_set_changed');
    if(settings.wind)ok(equal(s.wind,settings.wind),'control.wind_not_applied');
    for(const id of Object.keys(s.boats||{})) {
      if(settings.positions?.[id])ok(dist(s.boats[id].position,settings.positions[id])<=eps,'control.position_not_applied');
      if(settings.speeds?.[id]!==undefined)ok(Math.abs(Math.hypot(...s.boats[id].velocity)-settings.speeds[id])<=eps,'control.speed_not_applied');
      if(settings.headings?.[id]!==undefined)ok(Math.abs(s.boats[id].heading-settings.headings[id])<=1e-6,'control.heading_not_applied');
    }
    if(rung>=2)ok(bounded(s),boundaryFinding);
    api.render();
    if(rung>=2)rendered(s);
    lastFrame=s;return s;
  };
  const wakeState=s=>{
    ok(Number.isFinite(s.wake?.length)&&s.wake.length>=0&&Number.isFinite(s.wake?.fixedLimit)&&s.wake.fixedLimit>=0,'R2d.wake_state');
    ok(s.wake.fixedLimit===wakeLimit,'R2d.wake_limit_changed');
  };
  let measuredSteps=0;
  const segmentDistance=(a,b,p)=>{
    const dx=b[0]-a[0],dy=b[1]-a[1],v=dx*dx+dy*dy;
    const t=v?Math.max(0,Math.min(1,((p[0]-a[0])*dx+(p[1]-a[1])*dy)/v)):0;
    return dist([a[0]+t*dx,a[1]+t*dy],p);
  };
  const step = (dt=1/60, draw=false) => {
    const previous=lastFrame||state();measuredSteps++;api.advance(dt,draw);const s=state();
    if(rung>=2){checkBoundary(s);wakeState(s);}
    if(rung>=2){
      ok(equal(Object.keys(s.boats||{}).sort(),expectedBoatIds),'R2a.boat_set_changed');
      if(!s.boats.player)fail('R2a.entities');
      for(const id of boatIds(s)){const b=s.boats[id];ok(
        Array.isArray(b.position)&&b.position.length===2&&b.position.every(Number.isFinite)
        &&Array.isArray(b.velocity)&&b.velocity.length===2&&b.velocity.every(Number.isFinite)
        &&[b.radius,b.heading,b.heel].every(Number.isFinite)&&b.radius>0,'C7.numeric_state');}
      ok(bounded(s),boundaryFinding);
    }
    if(rung===3){
      ok(equal(s.parameters,initial.parameters),'P0.parameter_drift');
      ok(equal(s.boundary,initial.boundary)&&equal(s.buoys,initial.buoys),'P0.geometry_drift');
      ok(s.boats.player&&s.boats.rival,'P0.entities');
      for(const id of ['player','rival']){
        const b=s.boats[id];ok(b.radius===initial.boats[id].radius,'P0.geometry_drift');
        for(const mark of s.buoys)ok(segmentDistance(previous.boats[id].position,b.position,mark.position)>=b.radius+mark.radius-eps,'P9.solid_buoy');
      }
      const a=previous.boats.player.position.map((v,j)=>v-previous.boats.rival.position[j]);
      const b=s.boats.player.position.map((v,j)=>v-s.boats.rival.position[j]);
      ok(segmentDistance(a,b,[0,0])>=s.boats.player.radius+s.boats.rival.radius-eps,'P10.hull_overlap');
    }
    lastFrame=s;return s;
  };
  const seconds = (n, inspect=()=>{}, fps=60) => {
    let s;
    for(let i=0;i<Math.round(n*fps);i++) { s=step(1/fps);inspect(s,i); }
    api.render();
    if(rung>=2)rendered(s);
    return s;
  };
  const boundaryLength=validBoundary(initial.boundary)?Math.hypot(initial.boundary.max[0]-initial.boundary.min[0],initial.boundary.max[1]-initial.boundary.min[1]):NaN;
  const courseLength=Array.isArray(initial.buoys)&&initial.buoys.length>1&&initial.buoys.every(b=>Array.isArray(b.position)&&b.position.length===2&&b.position.every(Number.isFinite))
    ?initial.buoys.slice(1).reduce((n,b,i)=>n+dist(b.position,initial.buoys[i].position),0):NaN;
  const L=rung===3?courseLength:boundaryLength, eps=1e-6*(Number.isFinite(L)&&L>0?L:1);
  const boats = s => boatIds(s).map(id=>s.boats[id]).filter(Boolean);
  const bounded = s => boats(s).every(b=>{
    const p=b.position,r=b.radius,B=s.boundary;
    return r>0 && p[0]-r>=B.min[0]-eps && p[1]-r>=B.min[1]-eps && p[0]+r<=B.max[0]+eps && p[1]+r<=B.max[1]+eps;
  });
  const rendered = s => {
    for(const id of boatIds(s)) {
      const b=s.boats[id];ok(b,'render.boat_missing');
      const e=[...document.querySelectorAll('[data-boat]')].find(element=>element.dataset.boat===id);
      ok(e,'render.boat_missing');
      const m=e.computedStyleMap().get("transform").toMatrix();
      ok(Math.abs((m.m41-512)/3-b.position[0])<=eps && Math.abs((384-m.m42)/3-b.position[1])<=eps,'render.lying_position');
      const hull=e.querySelector('[data-hull]');ok(hull,'render.hull_missing');
      const hr=hull.getBoundingClientRect();
      const bottle=document.querySelector('[data-entity="bottle"]');ok(bottle,'R2a.bottle_render');const br=bottle.getBoundingClientRect();
      ok(hr.left>=br.left&&hr.top>=br.top&&hr.right<=br.right&&hr.bottom<=br.bottom,'render.hull_outside_bottle');
      ok(painted(hull) && hr.width>0 && hr.height>0 && hr.left>=0 && hr.top>=0 && hr.right<=1024 && hr.bottom<=768,'render.hull_invisible');
      const hm=hull.computedStyleMap().get("transform").toMatrix();
      ok(Math.abs(Math.atan2(hm.b,hm.a)-b.heel)<1e-6,'render.lying_heel');
    }
  };
  try {
    checking=true;
    ok(finite(initial),'C7.nonfinite_state');
    if(rung>=2)checkBoundary(initial);
    if(rung>=2)wakeState(initial);
    ok(api && typeof api.reset==='function' && typeof api.advance==='function' && typeof api.render==='function','C7.clock_interface');
    if(rule==='C7') {
      reset();seconds(60,s=>{if(rung>=2)ok(bounded(s),'R2e.hull_boundary');});ok(finite(state()),'C7.nonfinite_state');
    }
    if(rule==='R1a') {
      reset();const s=state(), expected=[];
      for(let row=0;row<8;row++) {
        let v=1,values=[];
        for(let col=0;col<=row;col++) {values.push(v);v=v*(row-col)/(col+1);}
        expected.push(values);
      }
      ok(equal(s.rows,expected),'R1a.binomial_values');
      ok(s.glyphs.length===36 && new Set(s.glyphs.map(g=>g.id)).size===36,'R1a.glyph_identity');
      let index=0;
      for(const row of expected) for(const value of row) ok(s.glyphs[index++].value===value,'R1a.glyph_value');
    }
    if(rule==='R1b') {
      const s=state(), elements=[...document.querySelectorAll('[data-glyph]')];
      const actual=elements.map(e=>e.textContent).join('');
      ok(actual.length>0 && [...actual].every(c=>c.charCodeAt(0)>=32 && c.charCodeAt(0)<=126),'R1b.ascii');
      ok(equal([...new Set(actual)].sort(),[...new Set(s.characters)].sort()),'R1b.charset');
    }
    if(rule==='R1c') {
      const points=state().glyphs.map(g=>g.position);
      ok(points.every(p=>p.length===3 && p.every(Number.isFinite)),'R1c.positions');
      const mean=[0,1,2].map(j=>points.reduce((v,p)=>v+p[j],0)/points.length);
      const p=points.map(v=>v.map((x,j)=>x-mean[j]));
      const width=Math.max(...points.map(p=>p[0]))-Math.min(...points.map(p=>p[0]));
      let vectors=p.map(v=>[...v]);
      for(let dimension=0;dimension<3;dimension++) {
        const pivot=vectors.reduce((a,b)=>Math.hypot(...a)>Math.hypot(...b)?a:b);
        const length=Math.hypot(...pivot);ok(length>1e-6*width,'R1c.coplanar');
        const unit=pivot.map(x=>x/length);
        vectors=vectors.map(v=>{const dot=v.reduce((n,x,j)=>n+x*unit[j],0);return v.map((x,j)=>x-dot*unit[j]);});
      }
      for(const g of state().glyphs) {
        const e=document.querySelector(`[data-glyph="${g.id}"]`);ok(e,'R1c.missing_glyph');
        const m=e.computedStyleMap().get("transform").toMatrix();
        ok([m.m41,m.m42,m.m43].every((v,j)=>Math.abs(v-g.position[j])<=1e-6*width),'R1c.lying_position');
      }
    }
    if(rule==='R1e') {
      const rects=[];
      for(const g of state().glyphs) {
        const e=document.querySelector(`[data-glyph="${g.id}"]`);ok(e,'R1e.missing_glyph');
        ok(e.textContent===String(g.value),'R1e.wrong_glyph');
        const style=getComputedStyle(e),r=e.getBoundingClientRect();
        ok(painted(e) && r.width>0 && r.height>0 && r.left>=0 && r.top>=0 && r.right<=1024 && r.bottom<=768,'R1e.glyph_bounds');
        for(const a of rects) ok(r.right<=a.left || a.right<=r.left || r.bottom<=a.top || a.bottom<=r.top,'R1e.overlap');
        rects.push({left:r.left,top:r.top,right:r.right,bottom:r.bottom});
      }
      return {passed:true,rects};
    }
    if(rule==='R2a') {
      const s=reset();const bottle=document.querySelector('[data-entity="bottle"]');
      ok(bottle && bottle.getBoundingClientRect().width>0 && bottle.getBoundingClientRect().height>0 && painted(bottle),'R2a.bottle_render');ok(['bottle','water','wind','wake','boats'].every(k=>s[k]!=null) && s.boats.player,'R2a.entities');rendered(s);
    }
    if(rule==='R2c') {
      const heel=[];
      for(const angle of [-Math.PI/2,Math.PI/2]) {
        reset({headings:rung===3?{player:0,rival:0}:{player:0},fixedRival:true,wind:{angle,strength:1}});
        const s=seconds(1);rendered(s);heel.push(s.boats.player.heel);
      }
      ok(heel[0]*heel[1]<0,'R2c.heel_sign');
    }
    if(rule==='R2d') {
      const start=reset({wind:{angle:0,strength:1},headings:{player:Math.PI/2}});
      wakeState(start);const before=start.wake.length,limit=start.wake.fixedLimit;
      const moving=seconds(5);
      ok(dist(moving.boats.player.position,start.boats.player.position)>eps,'R2d.crosswind_travel');
      ok(moving.wake.length>before,'R2d.wake_growth');
      api.setWind({angle:0,strength:0});const stopped=seconds(20);
      ok(stopped.wake.length<=limit+1e-9,'R2d.wake_settling');
    }
    if(rule==='R2e') {
      for(const wind of [{angle:0,strength:0},{angle:-Math.PI/2,strength:1},{angle:Math.PI/2,strength:1}]) {
        reset({wind});seconds(60,s=>ok(bounded(s),'R2e.hull_boundary'));
      }
    }
    if(rule==='P0') {
      const s=reset(),p=s.parameters;
      ok(Number.isFinite(L) && L>0 && finite(s),'P0.parameters');
      const computed=s.buoys.slice(1).reduce((n,b,i)=>n+dist(b.position,s.buoys[i].position),0);
      ok(Math.abs(computed-L)<=eps && p.noGoAngle===Math.PI/4 && p.topSpeedPerWind===0.05*L && p.restThreshold===0.001*L,'P0.parameters');
      ok(Object.keys(s.boats).sort().join(',')==='player,rival' && s.buoys.length>=3 && new Set(s.buoys.map(b=>b.id)).size===s.buoys.length,'P0.entities');
      ok(s.buoys.every(b=>b.radius>0) && bounded(s),'P0.geometry');
    }
    if(rule==='P1') {
      const coverage=[],winds=[{angle:0,strength:0}];
      const boundaryPoints=(id,t)=>{
        const B=initial.boundary,r=initial.boats[id].radius,points=[];
        const x0=B.min[0]+r,x1=B.max[0]-r,y0=B.min[1]+r,y1=B.max[1]-r;
        for(const p of [[x0+(x1-x0)*t,y0],[x0+(x1-x0)*t,y1],[x0,y0+(y1-y0)*t],[x1,y0+(y1-y0)*t]])
          if(initial.buoys.every(mark=>dist(p,mark.position)>r+mark.radius+eps))points.push(p);
        return points;
      };
      let cornerPair;
      for(let i=0;i<=8&&!cornerPair;i++){
        const t=i/8;
        for(const player of boundaryPoints('player',t)){
          const rival=boundaryPoints('rival',t).find(p=>dist(player,p)>initial.boats.player.radius+initial.boats.rival.radius+eps);
          if(rival){cornerPair={player,rival};break;}
        }
      }
      ok(cornerPair,'P1.no_collision_free_boundary_replay');
      for(const strength of [0.25,0.5,1]) for(let h=0;h<24;h++) winds.push({angle:h*Math.PI/12,strength});
      for(const wind of winds) {
        const before=measuredSteps;reset({wind},'P1.hull_boundary');seconds(120,s=>ok(bounded(s),'P1.hull_boundary'));coverage.push({...wind,steps:measuredSteps-before,boats:Object.keys(state().boats)});
      }
      for(const angle of [0,Math.PI/2,Math.PI,3*Math.PI/2]) {
        reset({wind:{angle:angle+Math.PI/2,strength:1},headings:{player:angle,rival:angle},fixedRival:true,positions:cornerPair},'P1.steering_boundary');
        seconds(120,(s,i)=>{ok(bounded(s),'P1.steering_boundary');if(i%60===0) api.steer((i/60)*Math.PI);});
      }
      return {passed:true,windSettings:coverage.length,settings:coverage,secondsPerSetting:120,sampling:'finite wind coverage, not a proof for continuous winds'};
    }
    if(rule==='P2') {
      for(const strength of [0,0.25,0.5,1]) for(const moving of [false,true]) {
        let prev=reset({wind:{angle:0,strength},headings:{player:Math.PI/2,rival:Math.PI/2},speeds:{player:moving?0.05*L:0,rival:moving?0.05*L:0},fixedRival:true});
        const travel={player:0,rival:0};
        seconds(20,s=>{
          for(const id of ['player','rival']) {
            const b=s.boats[id],old=prev.boats[id],v=b.velocity;
            const measured=dist(b.position,old.position)*60, speed=Math.hypot(...v);
            travel[id]+=measured/60;
            ok(speed>=0 && Math.abs(measured-speed)<=eps && Math.abs((b.position[0]-old.position[0])*60-v[0])<=eps && Math.abs((b.position[1]-old.position[1])*60-v[1])<=eps,'P2.lying_velocity');
            ok(measured<=initial.parameters.topSpeedPerWind*strength+eps,'P2.speed_cap');
            if(strength===0) ok(measured<=Math.hypot(...old.velocity)+eps,'P2.zero_wind_energy');
          }
          prev=s;
        });
        if(moving&&strength>0) for(const id of ['player','rival']) ok(travel[id]>eps,'P2.no_movement');
      }
    }
    if(rule==='P3') {
      reset({wind:{angle:0,strength:0},speeds:{player:0.05*L,rival:0.05*L},fixedRival:true});
      const s=seconds(20);ok(boats(s).every(b=>Math.hypot(...b.velocity)<initial.parameters.restThreshold),'P3.rest');
    }
    if(rule==='P4') {
      const previous={player:[0,0],rival:[0,0]};
      for(const strength of [0.25,0.5,1]) {
        const signs=[];
        for(const [side,angle] of [-Math.PI/2,Math.PI/2].entries()) {
          reset({wind:{angle,strength},headings:{player:0,rival:0},fixedRival:true});
          const s=seconds(1);rendered(s);signs[side]=s;
          for(const id of ['player','rival']) {
            const h=s.boats[id].heel;
            ok(Math.sign(h)===Math.sign(angle) && Math.abs(h)>=previous[id][side],'P4.heel_strength');previous[id][side]=Math.abs(h);
          }
        }
        for(const id of ['player','rival']) ok(signs[0].boats[id].heel*signs[1].boats[id].heel<0,'P4.heel_sign');
      }
    }
    if(rule==='P5') {
      for(const angle of [0,22.5,-22.5,44.9,-44.9].map(d=>d*Math.PI/180)) for(const moving of [false,true]) {
        const before=reset({wind:{angle:0,strength:1},headings:{player:angle,rival:angle},speeds:{player:moving?0.05*L:0,rival:moving?0.05*L:0},fixedRival:true});
        const after=seconds(20);
        for(const id of ['player','rival']) ok(after.boats[id].position[1]-before.boats[id].position[1]<=eps,'P5.upwind_progress');
      }
      const before=reset({wind:{angle:0,strength:1},headings:{player:Math.PI/2,rival:Math.PI/2},fixedRival:true});
      const after=seconds(20);
      ok(boats(after).every((b,i)=>dist(b.position,boats(before)[i].position)>0.01*L),'P5.vacuous_motion');
    }
    const replay = fps => {
      reset({wind:{angle:0,strength:1},fixedRival:true});const samples=[];
      for(let i=0;i<20*fps;i++) {
        if(i%fps===0) api.steer(Math.PI/2+Math.sin(i/fps)*0.2);
        step(1/fps,true);if(i%fps===fps-1) samples.push(state());
      }
      return samples;
    };
    if(rule==='P6') {
      const a=replay(30).at(-1),b=replay(60).at(-1);
      for(const id of ['player','rival']) ok(dist(a.boats[id].position,b.boats[id].position)<=0.1*L,'P6.frame_rate');
    }
    if(rule==='P7') {
      const canonical=value=>Array.isArray(value)?value.map(canonical):value&&typeof value==='object'?Object.fromEntries(Object.keys(value).sort().filter(k=>k!=='wallClock').map(k=>[k,canonical(value[k])])):value;
      ok(equal(canonical(replay(60)),canonical(replay(60))),'P7.repeatability');
    }
    // Route geometry is derived from the page's frozen course, not fixture coordinates.
    const pathTo = (from,to,s,avoidFirst=false) => {
      const r=s.boats.player.radius,B=s.boundary;
      const obstacles=s.buoys.map((b,i)=>({position:b.position,radius:b.radius+r+(avoidFirst&&i===0?4:0)}));
      obstacles.push({position:s.boats.rival.position,radius:r+s.boats.rival.radius});
      const free=p=>p[0]>=B.min[0]+r && p[1]>=B.min[1]+r && p[0]<=B.max[0]-r && p[1]<=B.max[1]-r && obstacles.every(o=>dist(p,o.position)>=o.radius+eps);
      const clear=(a,b)=>obstacles.every(o=>{
        const dx=b[0]-a[0],dy=b[1]-a[1],v=dx*dx+dy*dy;
        const t=v?Math.max(0,Math.min(1,((o.position[0]-a[0])*dx+(o.position[1]-a[1])*dy)/v)):0;
        return dist([a[0]+t*dx,a[1]+t*dy],o.position)>=o.radius+eps;
      });
      ok(free(from)&&free(to),'P9.replay_geometry');
      if(clear(from,to))return [to];
      const nodes=[from,to];
      for(const o of obstacles)for(let n=0;n<16;n++){
        const R=(o.radius+Math.max(10*eps,0.0025*L))/Math.cos(Math.PI/16),a=n*Math.PI/8;
        const p=[o.position[0]+R*Math.cos(a),o.position[1]+R*Math.sin(a)];if(free(p))nodes.push(p);
      }
      const cost=nodes.map(()=>Infinity),previous=nodes.map(()=>-1),done=new Set();cost[0]=0;
      for(let n=0;n<nodes.length;n++){
        let at=-1;for(let i=0;i<nodes.length;i++)if(!done.has(i)&&(at<0||cost[i]<cost[at]))at=i;
        if(at<0||!Number.isFinite(cost[at]))break;
        if(at===1){const route=[];for(let i=1;i!==0;i=previous[i])route.unshift(nodes[i]);return route;}
        done.add(at);
        for(let i=0;i<nodes.length;i++)if(!done.has(i)&&clear(nodes[at],nodes[i])){
          const next=cost[at]+dist(nodes[at],nodes[i]);if(next<cost[i]){cost[i]=next;previous[i]=at;}
        }
      }
      fail('P9.no_safe_replay_path');
    };
    const navigate = (target,observe=()=>{},avoidFirst=false) => {
      let s=state();const route=pathTo(s.boats.player.position,target,s,avoidFirst),cap=initial.parameters.topSpeedPerWind;
      for(const point of route){
        const duration=Math.ceil((dist(s.boats.player.position,point)/cap+20)*120);
        for(let i=0;i<duration;i++){
          const p=s.boats.player.position;
          if(dist(p,point)<=cap/40+eps)break;
          const heading=Math.atan2(point[0]-p[0],point[1]-p[1]);
          api.steer(heading);api.setWind({angle:heading+Math.PI/2,strength:1});
          api.setHeading('rival',heading+Math.PI/2);
          s=step();observe(s);
          ok(i<duration-1,'P9.replay_not_reachable');
        }
      }
      api.render();rendered(s);return s;
    };
    const ring = (s,mark,offset,avoidFirst=false) => {
      const r=s.boats.player.radius,R=mark.radius+r+offset,B=s.boundary;
      const points=[];
      for(let n=0;n<24;n++){
        const a=n*Math.PI/12,p=[mark.position[0]+R*Math.cos(a),mark.position[1]+R*Math.sin(a)];
        if(p[0]<B.min[0]+r||p[1]<B.min[1]+r||p[0]>B.max[0]-r||p[1]>B.max[1]-r)continue;
        if(!s.buoys.every((b,i)=>dist(p,b.position)>b.radius+r+(avoidFirst&&i===0?4:0)+eps))continue;
        if(dist(p,s.boats.rival.position)<=r+s.boats.rival.radius+eps)continue;
        points.push(p);
      }
      points.sort((a,b)=>dist(a,s.boats.player.position)-dist(b,s.boats.player.position));
      ok(points.length,'P9.no_safe_buoy_region');return points[0];
    };
    const course = () => {
      let s=reset({wind:{angle:0,strength:1},headings:{player:Math.PI/2,rival:0},fixedRival:true}),entered=false,events=[];
      const observe=next=>{
        const target=s.buoys[events.length],b=next.boats.player;
        if(target){
          const inside=dist(b.position,target.position)<=target.radius+b.radius+4;
          if(inside)entered=true;
          if(entered&&!inside){events.push(target.id);entered=false;}
        }
        ok(equal(next.courseEvents,events),'P9.course_order');
        ok(next.clock>=s.clock&&Math.abs(next.clock-(s.finished?s.clock:s.clock+1/60))<=1e-6,'P8.clock_rate');
        s=next;
      };
      for(let i=0;i<initial.buoys.length;i++){
        const mark=s.buoys[events.length];if(!mark)break;
        navigate(ring(s,mark,2),observe);
        if(s.buoys[events.length]?.id===mark.id)navigate(ring(s,mark,5),observe);
      }
      ok(events.length===initial.buoys.length&&s.finished,'P8.finish_replay');
      return {s,events};
    };
    if(rule==='P8'||rule==='P9'){
      ok(typeof api.setHeading==='function','control.rival_heading_interface');
      if(rule==='P8'){
        const {s}=course();ok(seconds(10).clock===s.clock,'P8.clock_after_finish');
      }else{
        for(const index of [1,initial.buoys.length-1]){
          let s=reset({fixedRival:true,headings:{player:Math.PI/2,rival:0}}),mark=s.buoys[index];
          const start=ring(s,mark,2,true);
          s=reset({positions:{player:start},fixedRival:true,headings:{player:Math.PI/2,rival:0}});
          navigate(ring(s,mark,5,true),next=>ok(next.courseEvents.length===0,'P9.skip_or_reverse'),true);
        }
        for(const mark of initial.buoys){
          let s=reset({fixedRival:true,headings:{player:Math.PI/2,rival:0}});
          const start=ring(s,mark,2),heading=Math.atan2(mark.position[0]-start[0],mark.position[1]-start[1]);
          reset({positions:{player:start},headings:{player:heading,rival:heading+Math.PI/2},wind:{angle:heading+Math.PI/2,strength:1},fixedRival:true});
          seconds(10,next=>{
            for(const b of boats(next))for(const buoy of next.buoys)ok(dist(b.position,buoy.position)>=b.radius+buoy.radius-eps,'P9.solid_buoy');
          });
        }
        // A grazing chord can cross a solid buoy while both sampled endpoints
        // remain outside it. Test that case at the frozen speed cap.
        let grazing=0;
        for(const mark of initial.buoys){
          const base=reset({fixedRival:true}),radius=base.boats.player.radius,R=radius+mark.radius;
          const d=initial.parameters.topSpeedPerWind/60;
          const depth=Math.min(1.2*eps,0.9*(R-Math.sqrt(Math.max(0,R*R-d*d/4))));
          if(depth<=eps)continue; // No chord deeper than tolerance fits this step.
          let probe;
          for(let n=0;n<24&&!probe;n++){
            const angle=n*Math.PI/12,normal=[Math.cos(angle),Math.sin(angle)],v=[-normal[1],normal[0]];
            const centre=mark.position.map((x,j)=>x+normal[j]*(R-depth));
            const a=centre.map((x,j)=>x-v[j]*d/2),b=centre.map((x,j)=>x+v[j]*d/2);
            const valid=p=>p.every((x,j)=>x>=base.boundary.min[j]+radius&&x<=base.boundary.max[j]-radius)
              &&base.buoys.every(m=>dist(p,m.position)>=radius+m.radius)
              &&dist(p,base.boats.rival.position)>radius+base.boats.rival.radius;
            if(valid(a)&&valid(b))probe={a,heading:Math.atan2(v[0],v[1])};
          }
          ok(probe,'P9.no_safe_grazing_replay');
          reset({positions:{player:probe.a},speeds:{player:initial.parameters.topSpeedPerWind},
                 headings:{player:probe.heading,rival:probe.heading+Math.PI/2},
                 wind:{angle:probe.heading+Math.PI/2,strength:1},fixedRival:true});
          step();api.render();grazing++;
        }
        course();return {passed:true,grazingReplays:grazing};
      }
    }
    if(rule==='P10') {
      const before=reset({wind:{angle:0,strength:1}}),after=seconds(20);
      ok(dist(after.boats.rival.position,before.boats.rival.position)>0.01*L,'P10.static_rival');
      const B=initial.boundary,half=Math.max(4*(initial.boats.player.radius+initial.boats.rival.radius),0.1*L);let crossing;
      for(let x=1;x<10&&!crossing;x++)for(let y=1;y<10&&!crossing;y++)for(const heading of [0,Math.PI/2]){
        const mid=[B.min[0]+(B.max[0]-B.min[0])*x/10,B.min[1]+(B.max[1]-B.min[1])*y/10],v=[Math.sin(heading),Math.cos(heading)];
        const a=mid.map((n,j)=>n-half*v[j]),b=mid.map((n,j)=>n+half*v[j]),radius=Math.max(initial.boats.player.radius,initial.boats.rival.radius);
        const inside=p=>p.every((n,j)=>n>=B.min[j]+radius&&n<=B.max[j]-radius);
        const clear=initial.buoys.every(mark=>{const t=Math.max(-half,Math.min(half,(mark.position[0]-mid[0])*v[0]+(mark.position[1]-mid[1])*v[1]));return dist(mark.position,mid.map((n,j)=>n+t*v[j]))>mark.radius+radius+eps;});
        if(inside(a)&&inside(b)&&clear){crossing={a,b,heading};break;}
      }
      ok(crossing,'P10.no_clear_crossing_replay');
      reset({positions:{player:crossing.a,rival:crossing.b},headings:{player:crossing.heading,rival:crossing.heading+Math.PI},wind:{angle:crossing.heading+Math.PI/2,strength:1},fixedRival:true});
      seconds(20,s=>ok(dist(s.boats.player.position,s.boats.rival.position)>=s.boats.player.radius+s.boats.rival.radius-eps,'P10.hull_overlap'));
    }
    return {passed:true};
  } catch(error) {return {passed:false,finding:error.message,rule,rung};}
}
