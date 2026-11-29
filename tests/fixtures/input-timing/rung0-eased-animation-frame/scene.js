// Eases toward the last pointer target on browser animation frames: 200 ms of browser time, ease-in.
let x=200,target=200,t=0,start=0;
const render=()=>document.querySelector('#shape').style.transform=`translateX(${x-200}px)`;
const frame=now=>{const p=Math.min((now-start)/200,1);x=200+(target-200)*p*p;render();requestAnimationFrame(frame);};
window.addEventListener('pointermove',event=>{target=event.clientX;start=performance.now();});
window.playgroundState=()=>({x,t});
window.playgroundTest={reset(){x=200;target=200;t=0;start=performance.now();render();},advance(dt){t+=dt;render();},render};
window.playgroundTest.reset();
requestAnimationFrame(frame);
