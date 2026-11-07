import * as THREE from '/shelf/three/three.module.min.js';
const renderer=new THREE.WebGLRenderer({antialias:false,preserveDrawingBuffer:true});
renderer.setPixelRatio(1);renderer.setSize(1024,768);document.body.append(renderer.domElement);
const scene=new THREE.Scene(),camera=new THREE.PerspectiveCamera(50,1024/768,0.1,100);
camera.position.z=4;
scene.add(new THREE.Mesh(new THREE.BoxGeometry(1,1,1),new THREE.MeshBasicMaterial({color:0x33aacc})));
renderer.render(scene,camera);
window.ready={revision:THREE.REVISION,webgl:!!renderer.getContext()};
