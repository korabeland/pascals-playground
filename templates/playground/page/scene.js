// Staged local template. The future site route supplies the same pinned shelf.
import * as THREE from '/shelf/three/three.module.min.js';
const renderer=new THREE.WebGLRenderer({antialias:false});
renderer.setPixelRatio(Math.min(devicePixelRatio,2));
document.body.append(renderer.domElement);
const scene=new THREE.Scene(),camera=new THREE.PerspectiveCamera(50,innerWidth/innerHeight,0.1,100);
camera.position.z=4;
const geometry=new THREE.BoxGeometry(1.5,1.5,1.5),material=new THREE.MeshNormalMaterial();
const shape=new THREE.Mesh(geometry,material);scene.add(shape);
let time=0,rotation=0,controlled=false,drag=false,lastX=0,frame;
function render(){shape.rotation.set(0.2,rotation,0);renderer.render(scene,camera);}
function resize(){renderer.setSize(innerWidth,innerHeight);camera.aspect=innerWidth/innerHeight;camera.updateProjectionMatrix();render();}
function pointerDown(e){drag=true;lastX=e.clientX;}
function pointerMove(e){if(drag){rotation+=(e.clientX-lastX)*0.005;lastX=e.clientX;render();}}
function pointerUp(){drag=false;}
addEventListener('resize',resize);addEventListener('pointerdown',pointerDown);addEventListener('pointermove',pointerMove);addEventListener('pointerup',pointerUp);
function tick(){if(!controlled)render();frame=requestAnimationFrame(tick);}
window.playgroundState=()=>({time,rotation});
window.playgroundTest={reset(){controlled=true;time=0;rotation=0;render();},advance(dt,draw=true){time+=dt;if(draw)render();},render};
function cleanup(){cancelAnimationFrame(frame);removeEventListener('resize',resize);removeEventListener('pointerdown',pointerDown);removeEventListener('pointermove',pointerMove);removeEventListener('pointerup',pointerUp);geometry.dispose();material.dispose();renderer.dispose();}
addEventListener('pagehide',cleanup,{once:true});resize();tick();
