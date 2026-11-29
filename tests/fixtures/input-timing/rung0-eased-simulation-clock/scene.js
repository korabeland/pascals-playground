// Eases toward the last pointer target on the page's own simulation clock: 2.5 s, ease-in (p^7).
let x=200,target=200,t=0;
const render=()=>{const p=Math.min(t/2.5,1);x=200+(target-200)*p**7;document.querySelector('#shape').style.transform=`translateX(${x-200}px)`;};
window.addEventListener('pointermove',event=>{target=event.clientX;render();});
window.playgroundState=()=>({x,t});
window.playgroundTest={reset(){x=200;target=200;t=0;render();},advance(dt){t+=dt;render();},render};
window.playgroundTest.reset();
