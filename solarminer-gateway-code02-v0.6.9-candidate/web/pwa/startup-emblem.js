const VERTEX_SHADER=`
attribute vec2 aPosition;
varying vec2 vUv;
void main(){vUv=aPosition*.5+.5;gl_Position=vec4(aPosition,0.0,1.0);}
`;

const FRAGMENT_SHADER=`
precision highp float;
varying vec2 vUv;
uniform float uAngle;
uniform float uAspect;
uniform sampler2D uSunTexture;
uniform sampler2D uLogoTexture;

void main(){
  vec2 screen=(vUv*2.0-1.0);
  screen.x*=uAspect;
  vec3 origin=vec3(screen*1.38,3.0);
  vec3 direction=vec3(0.0,0.0,-1.0);
  float c=cos(uAngle),s=sin(uAngle);
  vec3 localOrigin=vec3(c*origin.x-s*origin.z,origin.y,s*origin.x+c*origin.z);
  vec3 localDirection=vec3(c*direction.x-s*direction.z,direction.y,s*direction.x+c*direction.z);
  const float radius=.86;
  float b=dot(localOrigin,localDirection);
  float discriminant=b*b-dot(localOrigin,localOrigin)+radius*radius;
  float domeT=1.0e6;
  vec3 domePoint=vec3(0.0);
  if(discriminant>=0.0){
    float root=sqrt(discriminant);
    float nearT=-b-root,farT=-b+root;
    vec3 nearPoint=localOrigin+localDirection*nearT;
    vec3 farPoint=localOrigin+localDirection*farT;
    if(nearT>0.0&&nearPoint.z>=-0.0001){domeT=nearT;domePoint=nearPoint;}
    else if(farT>0.0&&farPoint.z>=-0.0001){domeT=farT;domePoint=farPoint;}
  }
  float capT=1.0e6;
  vec3 capPoint=vec3(0.0);
  if(abs(localDirection.z)>0.0001){
    float candidate=-localOrigin.z/localDirection.z;
    vec3 point=localOrigin+localDirection*candidate;
    if(candidate>0.0&&dot(point.xy,point.xy)<=radius*radius){capT=candidate;capPoint=point;}
  }
  bool cap=capT<domeT;
  if(domeT>9.0e5&&capT>9.0e5)discard;
  vec3 point=cap?capPoint:domePoint;
  vec3 normal=cap?vec3(0.0,0.0,localDirection.z>0.0?1.0:-1.0):normalize(domePoint);
  vec3 lightDirection=normalize(vec3(-.48,.62,.78));
  float diffuse=.36+.64*max(dot(normal,lightDirection),0.0);
  float viewLight=abs(dot(normal,normalize(-localDirection)));
  float rim=pow(1.0-viewLight,2.4);
  vec3 color;
  float opacity=1.0;
  if(cap){
    vec2 uv=vec2(.5-point.x/(2.0*radius),.5+point.y/(2.0*radius));
    color=texture2D(uLogoTexture,uv).rgb*(.78+.22*diffuse);
    color+=vec3(1.0,.68,.16)*rim*.28;
  }else{
    vec2 uv=clamp(vec2(.5+domePoint.x/(2.0*radius),.5+domePoint.y/(2.0*radius)),.015,.985);
    vec4 plasma=texture2D(uSunTexture,uv);
    if(plasma.a<.03)discard;
    color=plasma.rgb*diffuse+vec3(1.0,.72,.22)*rim*.34;
    opacity=plasma.a;
  }
  color+=vec3(1.0,.64,.16)*pow(rim,1.6)*.22;
  gl_FragColor=vec4(color,opacity);
}
`;

function compileShader(gl,type,source){
  const shader=gl.createShader(type);
  gl.shaderSource(shader,source);
  gl.compileShader(shader);
  if(!gl.getShaderParameter(shader,gl.COMPILE_STATUS)){
    const message=gl.getShaderInfoLog(shader)||'Shader compilation failed';
    gl.deleteShader(shader);
    throw new Error(message);
  }
  return shader;
}

function makeLogoTextureCanvas(){
  const canvas=document.createElement('canvas');
  canvas.width=128;canvas.height=128;
  const context=canvas.getContext('2d');
  context.clearRect(0,0,128,128);
  context.fillStyle='#dcc99c';
  context.beginPath();context.arc(64,64,61,0,Math.PI*2);context.fill();
  context.fillStyle='#171716';
  context.beginPath();context.arc(64,64,34,0,Math.PI*2);context.fill();
  context.fillStyle='#dcc99c';
  context.beginPath();
  context.save();context.translate(64,64);context.scale(1.28,1.28);context.translate(-65,-64);
  context.moveTo(67,20);context.lineTo(42,65);context.lineTo(62,65);
  context.lineTo(54,108);context.lineTo(88,53);context.lineTo(68,53);
  context.closePath();context.fill();context.restore();
  return canvas;
}

function createTexture(gl,source){
  const texture=gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D,texture);
  gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL,true);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
  gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,source);
  return texture;
}

function drawStartupEmblem(){
  const canvas=document.querySelector('#startup-emblem-canvas');
  const splash=document.querySelector('#startup-splash');
  const sun=document.querySelector('.startup-sun');
  if(!canvas||!splash||!sun)return;
  const gl=canvas.getContext('webgl',{alpha:true,antialias:true,premultipliedAlpha:false,preserveDrawingBuffer:false});
  if(!gl){sun.classList.add('webgl-unavailable');return;}

  let program;
  try{
    const vertex=compileShader(gl,gl.VERTEX_SHADER,VERTEX_SHADER);
    const fragment=compileShader(gl,gl.FRAGMENT_SHADER,FRAGMENT_SHADER);
    program=gl.createProgram();
    gl.attachShader(program,vertex);gl.attachShader(program,fragment);gl.linkProgram(program);
    if(!gl.getProgramParameter(program,gl.LINK_STATUS))throw new Error(gl.getProgramInfoLog(program)||'Program link failed');
  }catch{
    sun.classList.add('webgl-unavailable');
    return;
  }

  const vertices=gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER,vertices);
  gl.bufferData(gl.ARRAY_BUFFER,new Float32Array([-1,-1,1,-1,-1,1,1,1]),gl.STATIC_DRAW);
  gl.useProgram(program);
  const position=gl.getAttribLocation(program,'aPosition');
  gl.enableVertexAttribArray(position);
  gl.vertexAttribPointer(position,2,gl.FLOAT,false,0,0);

  const sunTexture=gl.createTexture();
  gl.bindTexture(gl.TEXTURE_2D,sunTexture);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);
  gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
  gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,1,1,0,gl.RGBA,gl.UNSIGNED_BYTE,new Uint8Array([255,184,24,255]));
  const sunImage=new Image();
  sunImage.onload=()=>{gl.bindTexture(gl.TEXTURE_2D,sunTexture);gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL,true);gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,sunImage);};
  sunImage.src=new URL('./assets/startup-sun-plasma.png',import.meta.url).href;
  const logoTexture=createTexture(gl,makeLogoTextureCanvas());
  gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,sunTexture);
  gl.uniform1i(gl.getUniformLocation(program,'uSunTexture'),0);
  gl.activeTexture(gl.TEXTURE1);gl.bindTexture(gl.TEXTURE_2D,logoTexture);
  gl.uniform1i(gl.getUniformLocation(program,'uLogoTexture'),1);
  const angleLocation=gl.getUniformLocation(program,'uAngle');
  const aspectLocation=gl.getUniformLocation(program,'uAspect');
  gl.enable(gl.BLEND);gl.blendFunc(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA);
  gl.clearColor(0,0,0,0);

  const resize=()=>{
    const ratio=Math.min(window.devicePixelRatio||1,2);
    const width=Math.max(1,Math.round(canvas.clientWidth*ratio));
    const height=Math.max(1,Math.round(canvas.clientHeight*ratio));
    if(canvas.width!==width||canvas.height!==height){canvas.width=width;canvas.height=height;}
    gl.viewport(0,0,width,height);
    gl.useProgram(program);
    gl.uniform1f(aspectLocation,width/height);
  };
  const observer=typeof ResizeObserver==='function'?new ResizeObserver(resize):null;
  observer?.observe(canvas);window.addEventListener('resize',resize,{passive:true});resize();
  const startedAt=performance.now();
  const reducedMotion=window.matchMedia?.('(prefers-reduced-motion: reduce)').matches===true;
  let frame=0;
  let firstFrameConfirmed=false;
  canvas.addEventListener('webglcontextlost',event=>{
    event.preventDefault();
    sun.classList.remove('webgl-ready');
    sun.classList.add('webgl-unavailable');
    if(frame)cancelAnimationFrame(frame);
    frame=0;
  });
  const render=now=>{
    if(splash.hidden||document.visibilityState==='hidden'){frame=0;return;}
    gl.clear(gl.COLOR_BUFFER_BIT);
    gl.useProgram(program);
    gl.activeTexture(gl.TEXTURE0);gl.bindTexture(gl.TEXTURE_2D,sunTexture);
    gl.activeTexture(gl.TEXTURE1);gl.bindTexture(gl.TEXTURE_2D,logoTexture);
    gl.uniform1f(angleLocation,reducedMotion?0:((now-startedAt)/8000)*Math.PI*2);
    gl.drawArrays(gl.TRIANGLE_STRIP,0,4);
    if(!firstFrameConfirmed){
      const pixels=new Uint8Array(canvas.width*canvas.height*4);
      if(gl.getError()===gl.NO_ERROR){
        gl.readPixels(0,0,canvas.width,canvas.height,gl.RGBA,gl.UNSIGNED_BYTE,pixels);
      }
      const hasVisiblePixels=pixels.some((value,index)=>index%4===3&&value>8);
      if(gl.getError()===gl.NO_ERROR&&hasVisiblePixels){
        firstFrameConfirmed=true;
        sun.classList.remove('webgl-unavailable');
        sun.classList.add('webgl-ready');
      }else{
        sun.classList.add('webgl-unavailable');
        return;
      }
    }
    frame=requestAnimationFrame(render);
  };
  const resume=()=>{if(!splash.hidden&&document.visibilityState!=='hidden'&&!frame)frame=requestAnimationFrame(render);};
  document.addEventListener('visibilitychange',resume);
  const splashObserver=new MutationObserver(resume);
  splashObserver.observe(splash,{attributes:true,attributeFilter:['hidden']});
  resume();
}

if(document.readyState==='loading')document.addEventListener('DOMContentLoaded',drawStartupEmblem,{once:true});
else drawStartupEmblem();
