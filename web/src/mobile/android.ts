// Only the signed app's packaged top-level document has this bridge. It has
// no URL argument for HTTP, no JS-readable bearer and no raw file paths.
export type AppInfo = { known:boolean; origin:string; invited:boolean; expired?:boolean; directory?:boolean };
type Handler = {remove(): void | Promise<void>};
type Update = {id:string; data?:string; code:number; reason:string};
type PhonePlugin = {
  state(): Promise<AppInfo>;
  suggest(arg:{tag:string}): Promise<void>;
  forget(): Promise<void>;
  scan(arg:{album:boolean}): Promise<AppInfo & {cancelled?:boolean}>;
  connect(): Promise<{state:'ready'|'revoked'|'locked'|'offline'|'empty'}>;
  post(arg:{action:string; body:Record<string,string>; file?:string}):
    Promise<{status:number; body?:string; transfer?:string; mime?:string}>;
  subscribe(arg:{ticket:string;id:string}): Promise<void>;
  closeStream(arg:{id:string}): Promise<void>;
  addListener(event:'update'|'online',fn:(event:Update) => void): Handler | Promise<Handler>;
  allowAlerts(): Promise<{granted:boolean}>;
  alert(arg:{count:number}): Promise<void>;
  saveFile(arg:{file:string;name:string}): Promise<{saved:boolean}>;
  writePart(arg:{file:string;offset:number;data:string}): Promise<{file:string}>;
  readPart(arg:{file:string;offset:number}): Promise<{data:string;done:boolean}>;
  cache(arg:{name:string;value?:string}): Promise<{value?:string}>;
};
type Embedded = Window & {Capacitor?:{Plugins?:{PhoneLink?:PhonePlugin}}};
export const android = typeof window !== 'undefined' && window === window.top && location.origin === 'https://localhost'
  ? (window as Embedded).Capacitor?.Plugins?.PhoneLink : undefined;

async function transfer(blob: Blob, signal?:AbortSignal) {
  let file='', offset=0;
  if (blob.size>25*1024**2) throw new Error('文件超过 25 MB');
  do {
    signal?.throwIfAborted();
    const bytes=new Uint8Array(await blob.slice(offset,offset+196608).arrayBuffer());
    let raw='';
    for (let i=0; i<bytes.length; i+=8192) raw+=String.fromCharCode(...bytes.subarray(i,i+8192));
    file=(await android!.writePart({file,offset,data:btoa(raw)})).file;
    offset+=bytes.length;
  } while (offset<blob.size);
  return file;
}

export async function saveAndroidFile(name:string, href:string, opening:()=>void) {
  if (!android || !href.startsWith('blob:')) throw new Error('文件暂不可用');
  const blob=await (await fetch(href)).blob();
  const file=await transfer(blob);
  opening();
  return android.saveFile({name,file});
}

export async function nativeResponse(action:string, body:Record<string,string>, file:File|undefined, signal:AbortSignal) {
  const handle = file ? await transfer(file,signal) : undefined;
  signal.throwIfAborted();
  // The native peer reads the actual QR from the scanner. The shared state
  // machine carries only a present/absent marker in the app.
  const result=await android!.post({action,file:handle,body:file?{...body,name:encodeURIComponent(file.name)}:body});
  signal.throwIfAborted();
  if (!result.transfer) return new Response(result.body,{status:result.status,headers:{'Content-Type':'application/json'}});
  const chunks: Uint8Array<ArrayBuffer>[]=[];
  let offset=0;
  while (offset<=25*1024**2) {
    const part=await android!.readPart({file:result.transfer,offset});
    signal.throwIfAborted();
    const data=Uint8Array.from(atob(part.data),c=>c.charCodeAt(0));
    chunks.push(data);
    if (part.done) return new Response(new Blob(chunks,{type:result.mime}));
    if (!data.length) break;
    offset+=data.length;
  }
  throw new Error('文件传输中断');
}

export type PhoneStream = Pick<WebSocket,'close'> & {
  onmessage: ((event:{data:string})=>void)|null;
  onclose: ((event:{code:number;reason:string})=>void)|null;
};

export function nativeStream(ticket:string, id:string): PhoneStream {
  let disposed=false, listener:Handler|undefined;
  const connection:PhoneStream = {
    onmessage:null, onclose:null,
    close() {
      disposed=true;
      void listener?.remove();
      void android!.closeStream({id}).catch(()=>{});
    },
  };
  void Promise.resolve(android!.addListener('update', event => {
    if (event.id !== id || disposed) return;
    if (event.data) connection.onmessage?.({data:event.data});
    else connection.onclose?.(event);
  })).then(handle=>{
    if (disposed) { void handle.remove(); return; }
    listener=handle;
    return android!.subscribe({id,ticket});
  }).catch(()=>{ if (!disposed) connection.onclose?.({code:1006,reason:''}); });
  return connection;
}
