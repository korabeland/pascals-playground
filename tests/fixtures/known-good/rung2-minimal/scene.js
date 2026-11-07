import * as THREE from '/shelf/three/three.module.min.js';
import {reset,advance,snapshot,setWind,steer,setHeading} from './physics.js';
const renderer=new THREE.WebGLRenderer({antialias:false,preserveDrawingBuffer:true});
renderer.setSize(1024,768);renderer.setPixelRatio(1);document.body.prepend(renderer.domElement);
const scene=new THREE.Scene(),camera=new THREE.PerspectiveCamera(45,1024/768,0.1,100);
camera.position.z=6;
const bottle=new THREE.Mesh(new THREE.CylinderGeometry(1.1,1.1,2.5,24),new THREE.MeshBasicMaterial({color:0x334455,wireframe:true}));
bottle.rotation.z=Math.PI/2;scene.add(bottle);
const water=document.querySelector('[data-water-capture]'),ctx=water.getContext('2d',{alpha:false});
const palette=['#1a3b55','#244d66','#2c6077','#347488'];
let waterPhase;
function drawWater(s){
  const phase=Math.floor(s.time*3)+Math.floor(s.wind.angle*8);
  if(phase===waterPhase)return;waterPhase=phase;
  for(let y=0;y<350;y+=10)for(let x=0;x<320;x+=10){ctx.fillStyle=palette[((x/10+y/10+phase)%palette.length+palette.length)%palette.length];ctx.fillRect(x,y,10,10);}
}
renderer.render(scene,camera);
function render(){
  const s=snapshot();drawWater(s);
  for(const [id,b] of Object.entries(s.boats)){
    const e=document.querySelector(`[data-boat="${id}"]`);
    e.style.transform=`translate(${512+3*b.position[0]}px,${384-3*b.position[1]}px)`;
    e.querySelector('[data-hull]').style.transform=`rotate(${b.heel}rad)`;
  }
  const marks=document.querySelector('#marks');marks.replaceChildren();
  for(const b of s.buoys){const e=document.createElement('div');e.className='buoy';e.style.left=`${512+3*b.position[0]-6}px`;e.style.top=`${384-3*b.position[1]-6}px`;marks.append(e);}
  document.querySelector('#clock').textContent=`Race ${s.clock.toFixed(2)} s`;
}
window.addEventListener('pointermove',event=>{setWind({angle:(event.clientX/1024-0.5)*2*Math.PI,strength:1});render();});
window.playgroundState=snapshot;
window.playgroundTest={reset(options){reset(options);render();},advance(dt,draw=true){advance(dt);if(draw)render();},render,setWind,steer,setHeading,captureWater(isolated){document.documentElement.classList.toggle('isolated',isolated);render();}};
render();
