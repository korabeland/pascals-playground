let x=200,t=0;
const render=()=>document.querySelector('#shape').style.transform=`translateX(${x-200}px)`;
window.addEventListener('pointermove',event=>{x=event.clientX;render();});
window.playgroundState=()=>({x,t});
window.playgroundTest={reset(){x=200;t=0;render();},advance(dt){t+=dt;render();},render};
window.playgroundTest.reset();
