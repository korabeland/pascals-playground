// Never responds to the pointer: the control for the input-timing fixtures.
let x=200,t=0;
const render=()=>document.querySelector('#shape').style.transform=`translateX(${x-200}px)`;
window.playgroundState=()=>({x,t});
window.playgroundTest={reset(){x=200;t=0;render();},advance(dt){t+=dt;render();},render};
window.playgroundTest.reset();
