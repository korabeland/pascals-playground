// Original fixed-step force, drag and collision model. No physics dependency.
const courseLength=2*Math.hypot(25,30);
export const parameters=Object.freeze({courseLength,noGoAngle:Math.PI/4,topSpeedPerWind:0.05*courseLength,restThreshold:0.001*courseLength});
export const boundary=Object.freeze({min:[0,0],max:[100,100]});
export const buoys=Object.freeze([25,50,75].map((x,i)=>({id:`buoy-${i+1}`,position:[x,i===1?50:20],radius:2})));
const clone=x=>JSON.parse(JSON.stringify(x)),distance=(a,b)=>Math.hypot(a[0]-b[0],a[1]-b[1]);
let state,accumulator=0,entered=false,fixedRival=false,stoppedFor=0;
export function reset(options={}){
  state={parameters:clone(parameters),boundary:clone(boundary),buoys:clone(buoys),bottle:{boundary:clone(boundary)},water:{colours:4},wind:options.wind||{angle:0,strength:1},wake:{length:0,fixedLimit:0},boats:{},clock:0,finished:false,courseEvents:[],time:0};
  for(const [id,position] of Object.entries({player:[10,25],rival:[10,45]})){
    const heading=options.headings?.[id]??Math.PI/2,speed=options.speeds?.[id]??0;
    state.boats[id]={id,position:clone(options.positions?.[id]||position),velocity:[Math.sin(heading)*speed,Math.cos(heading)*speed],heading,heel:0,radius:1};
  }
  accumulator=0;entered=false;fixedRival=options.fixedRival??false;stoppedFor=0;return snapshot();
}
export function setWind(wind){state.wind=clone(wind);}
export function steer(heading){state.boats.player.heading=heading;}
export function setHeading(id,heading){state.boats[id].heading=heading;}
export function snapshot(){return clone(state);}
function sweptCircle(a,b,centre,r){
  const dx=b[0]-a[0],dy=b[1]-a[1],x=a[0]-centre[0],y=a[1]-centre[1],v=dx*dx+dy*dy;
  const t=v?Math.max(0,Math.min(1,-(x*dx+y*dy)/v)):0;
  return Math.hypot(x+t*dx,y+t*dy)<r-1e-10;
}
function tick(dt){
  const old=clone(state.boats),next={};
  for(const [id,b] of Object.entries(state.boats)){
    if(id==='rival' && !fixedRival)b.heading=Math.PI/2;
    const relative=Math.atan2(Math.sin(b.heading-state.wind.angle),Math.cos(b.heading-state.wind.angle));
    b.heel=Math.sin(state.wind.angle-b.heading)*state.wind.strength*0.25;
    const cap=parameters.topSpeedPerWind*state.wind.strength;
    const target=Math.abs(relative)<parameters.noGoAngle?0:cap;
    const speed=Math.min(cap,Math.hypot(...b.velocity)+dt*0.5,target);
    let p=[b.position[0]+Math.sin(b.heading)*speed*dt,b.position[1]+Math.cos(b.heading)*speed*dt];
    p=p.map((v,j)=>Math.max(boundary.min[j]+b.radius,Math.min(boundary.max[j]-b.radius,v)));
    for(const mark of buoys)if(sweptCircle(b.position,p,mark.position,b.radius+mark.radius))p=clone(b.position);
    next[id]=p;
  }
  if(sweptCircle([old.player.position[0]-old.rival.position[0],old.player.position[1]-old.rival.position[1]],[next.player[0]-next.rival[0],next.player[1]-next.rival[1]],[0,0],old.player.radius+old.rival.radius)){
    next.player=clone(old.player.position);next.rival=clone(old.rival.position);
  }
  for(const [id,b] of Object.entries(state.boats)){
    b.velocity=next[id].map((v,j)=>(v-old[id].position[j])/dt);b.position=next[id];
  }
  const moving=Math.hypot(...state.boats.player.velocity)>1e-9;
  if(moving){state.wake.length=Math.min(10,state.wake.length+dt*2);stoppedFor=0;}
  else{stoppedFor+=dt;state.wake.length=Math.max(0,state.wake.length-dt*2);}
  const mark=buoys[state.courseEvents.length];
  if(mark){
    const b=state.boats.player,inside=distance(b.position,mark.position)<=mark.radius+b.radius+4;
    if(inside)entered=true;
    if(entered && !inside){state.courseEvents.push(mark.id);entered=false;}
  }
  if(!state.finished)state.clock+=dt;
  state.finished=state.courseEvents.length===buoys.length;
  state.time+=dt;
}
export function advance(seconds){
  accumulator+=seconds;
  while(accumulator>=1/60-1e-12){tick(1/60);accumulator-=1/60;}
}
reset();
