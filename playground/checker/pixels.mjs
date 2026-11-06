// Original minimal PNG reader/writer for Chromium's non-interlaced RGB(A) PNGs.
import { inflateSync, deflateSync } from 'node:zlib';
export function decode(png) {
  let width, height, channels, data = [], at = 8;
  while (at < png.length) {
    const n = png.readUInt32BE(at), kind = png.toString('ascii', at+4, at+8);
    const chunk = png.subarray(at+8, at+8+n);
    if (kind === 'IHDR') {
      width = chunk.readUInt32BE(0); height = chunk.readUInt32BE(4);
      channels = chunk[9] === 6 ? 4 : chunk[9] === 2 ? 3 : 0;
      if (chunk[8] !== 8 || !channels || chunk[12]) throw Error('unsupported PNG');
    }
    if (kind === 'IDAT') data.push(chunk);
    at += n + 12;
  }
  const packed = inflateSync(Buffer.concat(data)), stride = width * channels;
  const raw = Buffer.alloc(height * stride);
  const paeth = (a,b,c) => {
    const p=a+b-c, x=Math.abs(p-a), y=Math.abs(p-b), z=Math.abs(p-c);
    return x<=y && x<=z ? a : y<=z ? b : c;
  };
  for (let y=0; y<height; y++) {
    const f=packed[y*(stride+1)];
    for (let x=0; x<stride; x++) {
      const i=y*stride+x, a=x>=channels ? raw[i-channels] : 0;
      const b=y ? raw[i-stride] : 0, c=y && x>=channels ? raw[i-stride-channels] : 0;
      const predictors=[0,a,b,Math.floor((a+b)/2),paeth(a,b,c)];
      if (f>4) throw Error('unsupported PNG filter');
      raw[i]=(packed[y*(stride+1)+x+1]+predictors[f])&255;
    }
  }
  const rgb=Buffer.alloc(width*height*3);
  for (let i=0,j=0;i<raw.length;i+=channels,j+=3) raw.copy(rgb,j,i,i+3);
  return {width,height,rgb};
}
function crc(bytes) {
  let value=0xffffffff;
  for (const byte of bytes) {
    value^=byte;
    for(let n=0;n<8;n++) value=(value>>>1)^((value&1)?0xedb88320:0);
  }
  return (value^0xffffffff)>>>0;
}
function chunk(name, bytes) {
  const body=Buffer.concat([Buffer.from(name),bytes]), result=Buffer.alloc(bytes.length+12);
  result.writeUInt32BE(bytes.length);body.copy(result,4);result.writeUInt32BE(crc(body),body.length+4);
  return result;
}
export function thumbnail(png) {
  const {width,height,rgb}=decode(png), w=512, h=384, scan=Buffer.alloc((w*3+1)*h);
  for(let y=0;y<h;y++) for(let x=0;x<w;x++) {
    const source=(Math.floor(y*height/h)*width+Math.floor(x*width/w))*3;
    rgb.copy(scan,y*(w*3+1)+1+x*3,source,source+3);
  }
  const header=Buffer.alloc(13);header.writeUInt32BE(w);header.writeUInt32BE(h,4);header[8]=8;header[9]=2;
  return Buffer.concat([Buffer.from([137,80,78,71,13,10,26,10]),chunk('IHDR',header),chunk('IDAT',deflateSync(scan)),chunk('IEND',Buffer.alloc(0))]);
}
export function difference(a,b) {
  a=decode(a);b=decode(b);
  if(a.width!==b.width || a.height!==b.height) throw Error('capture dimensions changed');
  let n=0;
  for(let i=0;i<a.rgb.length;i+=3) if(a.rgb[i]!==b.rgb[i] || a.rgb[i+1]!==b.rgb[i+1] || a.rgb[i+2]!==b.rgb[i+2]) n++;
  return n/(a.width*a.height);
}
export function foreground(png, background=[0,0,0]) {
  const {rgb,width,height}=decode(png);let n=0;
  for(let i=0;i<rgb.length;i+=3) if(background.some((v,j)=>rgb[i+j]!==v)) n++;
  return n/(width*height);
}
export function colours(png) {
  const {rgb}=decode(png), values=new Set();
  for(let i=0;i<rgb.length;i+=3) values.add(rgb[i]*65536+rgb[i+1]*256+rgb[i+2]);
  return values.size;
}
