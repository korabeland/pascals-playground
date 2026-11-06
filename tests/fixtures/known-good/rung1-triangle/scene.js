const rows=[],glyphs=[];
for(let row=0;row<8;row++){
  let value=1;const values=[];
  for(let col=0;col<=row;col++){
    values.push(value);glyphs.push({id:`r${row}c${col}`,value,position:[482+(col-row/2)*100,70+row*78,(col%2)*8+row%3]});
    value=value*(row-col)/(col+1);
  }
  rows.push(values);
}
const root=document.querySelector('#pyramid');let rotation=0,t=0,down=false,last=0;
for(const g of glyphs){const e=document.createElement('span');e.dataset.glyph=g.id;e.textContent=String(g.value);e.style.transform=`translate3d(${g.position[0]}px,${g.position[1]}px,${g.position[2]}px)`;root.append(e);}
const render=()=>{root.style.transform=`rotateY(${rotation}rad)`;};
window.addEventListener('pointerdown',event=>{down=true;last=event.clientX;});
window.addEventListener('pointerup',()=>{down=false;});
window.addEventListener('pointermove',event=>{if(down){rotation+=(event.clientX-last)*0.001;last=event.clientX;render();}});
window.playgroundState=()=>({rows,glyphs,characters:[...new Set(glyphs.map(g=>String(g.value)).join(''))].sort().join(''),rotation,t});
window.playgroundTest={reset(){rotation=0;t=0;render();},advance(dt){t+=dt;render();},render};
window.playgroundTest.reset();
