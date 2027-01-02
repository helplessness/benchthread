import type { CanvasStyle } from '../api/canvas';
const interactions = `let sizeFrame=0,sizeWidth=innerWidth;const reportSize=()=>{cancelAnimationFrame(sizeFrame);sizeFrame=requestAnimationFrame(()=>parent.postMessage({type:'tcode:html-size',height:Math.ceil(document.body.getBoundingClientRect().height)},'*'));};new MutationObserver(reportSize).observe(document.body,{subtree:true,childList:true,characterData:true,attributes:true});window.addEventListener('resize',()=>{if(innerWidth!==sizeWidth){sizeWidth=innerWidth;reportSize();}});window.addEventListener('load',reportSize);reportSize();
document.addEventListener('keydown',event=>{if(event.key==='Escape')parent.postMessage({type:'tcode:html-close'},'*');});
document.querySelectorAll('[data-ui-target]').forEach(control=>{
 const target=document.getElementById(control.dataset.uiTarget);if(!target)return;
 if(control.dataset.uiAction==='toggle')control.setAttribute('aria-expanded',String(!target.hidden));
 else target.setAttribute('aria-live','polite');
});
document.addEventListener('click',event=>{
 const control=event.target.closest('[data-ui-action]');if(!control)return;
 const target=document.getElementById(control.dataset.uiTarget);if(!target)return;
 if(control.dataset.uiAction==='toggle'){target.hidden=!target.hidden;control.setAttribute('aria-expanded',String(!target.hidden));}
 if(control.dataset.uiAction==='select'){target.textContent=control.dataset.uiValue||control.textContent;document.querySelectorAll('[data-ui-action="select"]').forEach(item=>{if(item.dataset.uiTarget===control.dataset.uiTarget)item.setAttribute('aria-pressed',String(item===control));});}
});
document.addEventListener('input',event=>{const control=event.target;if(control.dataset.uiAction!=='input')return;const target=document.getElementById(control.dataset.uiTarget);if(target)target.textContent=control.type==='checkbox'?String(control.checked):control.value;});`;
// This bridge is application code. The user program never appears in srcdoc.
// Only existing controls emit input. Updates cannot add markup or event handlers.
const programBridge = `
const emit=(type,id)=>{
  const values=Object.create(null);
  for(const field of document.querySelectorAll('input[id],select[id]')){
    values[field.id]=field.type==='checkbox'||field.type==='radio'?field.checked:field.value.slice(0,1024);
  }
  parent.postMessage({type:'tcode:visualize-input',key:channel,interaction:{values,event:{type,id}}},'*');
};
addEventListener('message',e=>{
  if(e.source!==parent || e.data?.key!==channel || e.data?.type!=='tcode:visualize-choices' || !e.ports[0])return;
  const choices=[];
  for(const field of document.querySelectorAll('input[id],select[id]')){
    if(choices.length>=30)break;
    if(field.disabled || !field.matches('select,input[type=range],input[type=number],input[type=checkbox],input[type=radio]')
       || !field.checkVisibility?.({visibilityProperty:true,opacityProperty:true}))continue;
    const title=field.getAttribute('aria-label')||field.labels?.[0]?.firstChild?.nodeValue?.trim()||field.id;
    const value=field.type==='checkbox'||field.type==='radio'?field.checked:field.value;
    const label=field.selectedOptions?.[0]?.text||(typeof value==='boolean'?(value?'已选':'未选'):value);
    choices.push({id:field.id,title:title.slice(0,100),label:label.slice(0,200)});
  }
  e.ports[0].postMessage(choices);
  e.ports[0].close();
});
for(const type of ['input','change','click'])document.addEventListener(type,e=>{
  const control=e.target.closest(type==='click'?'button[id],[role="button"][id]':'input[id],select[id]');
  if(control)emit(type,control.id);
});
document.addEventListener('keydown',e=>{
  if(e.repeat || (e.key!=='Enter' && e.key!==' '))return;
  const control=e.target.closest('[role="button"][id]:not(button,input,select)');
  if(control){e.preventDefault();emit('click',control.id);}
});
addEventListener('message',e=>{
  if(e.source!==parent || e.data?.key!==channel || e.data?.type!=='tcode:visualize-update')return;
  const update=e.data.update;
  for(const [id,value] of Object.entries(update.text||{})){
    const node=document.getElementById(id);
    if(node && !node.matches('input,select,button,script,style'))node.textContent=String(value);
  }
  for(const [id,hidden] of Object.entries(update.hidden||{}))document.getElementById(id)?.toggleAttribute('hidden',hidden);
  for(const [id,attrs] of Object.entries(update.attrs||{})){
    const node=document.getElementById(id);
    if(!node)continue;
    for(const [name,value] of Object.entries(attrs))node.setAttribute(name,String(value));
  }
});
emit('init','');`;
// Project UI color declarations onto the selected palette, including older model output.
// Inline SVG attributes retain deliberate diagram/data colors.
export function themeHtmlCss(css: string): string {
 return css.replace(/(^|[;{])\s*(color|background(?:-color)?|border(?:-(?:color|top|right|bottom|left))?|accent-color|outline(?:-color)?|box-shadow)\s*:\s*([^;{}]+)/gi, (_match, prefix, property, value) => {
  const name = property.toLowerCase();
  const token = name === 'color' ? '--ui-text' : name === 'accent-color' ? '--ui-accent' : name.startsWith('background') ? '--ui-surface' : '--ui-border';
  const themed = value.replace(/var\([^)]*\)|#[0-9a-f]{3,8}\b|(?:rgba?|hsla?)\([^)]*\)|\b(?:white|black|purple|blue|pink|lavender)\b/gi, (color: string) => color.startsWith('var(') ? color : `var(${token})`);
  return `${prefix}${property}:${themed}`;
 });
}
export function htmlPageDocument(html: string, css: string, style: CanvasStyle, nonce: string, programmable = false) {
 const csp = `default-src 'none'; script-src 'nonce-${nonce}'; style-src 'unsafe-inline'; img-src 'none'; connect-src 'none'; frame-src 'none'; object-src 'none'; base-uri 'none'; form-action 'none'`;
 const theme = style === 'clay'
 ? '--ui-bg:#f8f5fa;--ui-surface:#fff;--ui-text:#30283b;--ui-muted:#665a70;--ui-accent:#76518c;--ui-border:#e8dfec;--ui-radius:20px;'
 : '--ui-bg:#fff;--ui-surface:#f6f8fb;--ui-text:#172235;--ui-muted:#59677b;--ui-accent:#2563eb;--ui-border:#e2e8f0;--ui-radius:12px;';
 return `<!doctype html><html><head><meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="${csp}"><meta name="viewport" content="width=device-width,initial-scale=1"><style>
 :root{${theme}color-scheme:light;font-family:system-ui,-apple-system,sans-serif;color:var(--ui-text);background:var(--ui-bg)}
 :root[data-tone="dark"]{color-scheme:dark;--ui-bg:#1a201f;--ui-surface:#252d2b;--ui-text:#edf4f0;--ui-muted:#b4c1bd;--ui-accent:#76d7b7;--ui-border:#404c49}
 :root[data-tone="dark"] button[aria-pressed="true"]{color:#15211e!important}
 *{box-sizing:border-box}body{margin:0;padding:clamp(12px,4vw,28px);line-height:1.65;overflow-wrap:anywhere}h1,h2,h3,h4{line-height:1.3;letter-spacing:-.02em;margin:0 0 18px}p{margin:0 0 18px}small{color:var(--ui-muted)}
 button,input,select,output{max-width:100%;font:inherit}input{accent-color:var(--ui-accent)}button,select,input{min-height:40px}button{border:1px solid var(--ui-border);background:var(--ui-surface);color:var(--ui-text);border-radius:var(--ui-radius);padding:9px 16px;cursor:pointer}button:hover{border-color:var(--ui-accent)}[aria-pressed=true]{background:var(--ui-accent);color:#fff}button:focus-visible,input:focus-visible,select:focus-visible,summary:focus-visible{outline:2px solid var(--ui-accent);outline-offset:3px}button:disabled{opacity:.5;cursor:default}
 svg{max-width:100%;height:auto}table{border-collapse:collapse;width:100%}td,th{padding:10px;text-align:left;border-bottom:1px solid var(--ui-border)}[hidden]{display:none!important}
 @media(max-width:480px){body{padding:18px}}@media(prefers-reduced-motion:reduce){*,*::before,*::after{animation:none!important;transition:none!important}}
 ${themeHtmlCss(css)}
button[aria-pressed=true]{background:var(--ui-accent)!important;color:#fff!important;border-color:var(--ui-accent)!important}
</style></head><body>${html.replace(/ style="([^"]*)"/g, (_match, inline) => ` style="${themeHtmlCss(inline)}"`)}<script nonce="${nonce}">
const channel=document.currentScript.nonce;
addEventListener('message',e=>{
 if(e.source===parent && e.data?.key===channel && e.data?.type==='tcode:html-theme')document.documentElement.dataset.tone=e.data.dark?'dark':'light';
});
${interactions}
${programmable ? programBridge : ''}
</script></body></html>`;
}
