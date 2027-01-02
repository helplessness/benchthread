import { createSignal } from 'solid-js';
import { android } from './android';
import type { Drafts, PhoneDraft } from './phoneEditor';

// Phone content stays on this device. Browser recovery is opt-in and scoped
// to the exact authorized device at this origin. No transcript or raw file bytes.
type Saved = {at:number; drafts:[string,PhoneDraft][]; seen:string[]; alerts?:boolean};
type Sealed = {key:CryptoKey; iv:Uint8Array<ArrayBuffer>; data:ArrayBuffer; expires:number};
const lifetime = 7*86400000;
async function browserRecord(name:string, value?:string) {
  const db=await new Promise<IDBDatabase>((resolve,reject)=>{
    const request=indexedDB.open('benchthread-paired',1);
    request.onupgradeneeded=()=>request.result.createObjectStore('drafts');
    request.onerror=()=>reject(request.error);
    request.onsuccess=()=>resolve(request.result);
  });
  async function transaction<T>(fn:(s:IDBObjectStore)=>IDBRequest<T>) {
    return new Promise<T>((resolve,reject)=>{
      const t=db.transaction('drafts','readwrite'), result=fn(t.objectStore('drafts'));
      t.oncomplete=()=>resolve(result.result);
      t.onabort=()=>reject(t.error);
    });
  }
  try {
    if (value==='') { await transaction(s=>s.delete(name)); return ''; }
    const aad=new TextEncoder().encode(name);
    if (value===undefined) {
      const row:Sealed|undefined=await transaction(s=>s.get(name));
      if (!row) return '';
      if (row.expires<=Date.now()) { await transaction(s=>s.delete(name)); return ''; }
      return new TextDecoder().decode(await crypto.subtle.decrypt({name:'AES-GCM',iv:row.iv,additionalData:aad},row.key,row.data));
    }
    const key=await crypto.subtle.generateKey({name:'AES-GCM',length:256},false,['encrypt','decrypt']);
    const iv=crypto.getRandomValues(new Uint8Array(12));
    const data=await crypto.subtle.encrypt({name:'AES-GCM',iv,additionalData:aad},key,new TextEncoder().encode(value));
    await transaction(s=>s.put({key,iv,data,expires:Date.now()+lifetime},name));
    return '';
  } finally { db.close(); }
}

export function phoneMemory() {
  const drafts:Drafts=new Map(), seen=new Set<string>();
  const [enabled,setEnabled]=createSignal(false);
  const [alerts,setAlerts]=createSignal(false);
  const [error,setError]=createSignal('');
  let device='', tick=0, commit=Promise.resolve(), serial=0;
  const run = async (id:string,value?:string) => {
    const name='cache.'+id;
    if (android) return (await android.cache(value===undefined?{name}:{name,value})).value || '';
    return browserRecord(name,value);
  };
  function write(value:string) {
    const id=device;
    if (!id) return Promise.resolve();
    commit=commit.then(()=>run(id,value)).then(()=>{if (id===device) setError('');}).catch(()=>{
      if (id===device) setError('无法持久保存，请暂时保留当前页面。');
    });
    return commit;
  }
  async function load(id:string, remembered=false) {
    const v=++serial;
    await commit;
    if (v!==serial) return;
    clearTimeout(tick);
    device=id;
    drafts.clear(); seen.clear();
    setAlerts(false); setEnabled(!!android && remembered);
    try {
      const text=await run(id);
      if (v!==serial || !text || text.length>512*1024) return;
      const saved:Saved=JSON.parse(text);
      if (Date.now()-saved.at>lifetime) { await write(''); return; }
      setEnabled(true); setAlerts(!!android && !!saved.alerts);
      for (const key of saved.seen) if (typeof key==='string') seen.add(key);
      for (const [key,row] of saved.drafts) {
        if (!key.startsWith('phone.pending.'+id+'.') || typeof row?.text!=='string' ||
            !Array.isArray(row.files) || row.files.length>6) continue;
        drafts.set(key,row);
      }
    } catch { if (v===serial && android) setError('草稿未能恢复，请核对原会话。'); }
  }
  function flush() {
    clearTimeout(tick);
    if (!enabled() || !device) return commit;
    const value:Saved={at:Date.now(), drafts:Array.from(drafts),seen:Array.from(seen).slice(-1000),alerts:alerts()};
    const data=JSON.stringify(value);
    if (data.length>512*1024) {
      setError('保存的草稿较多，请先清理不需要的草稿。');
      return commit;
    }
    return write(data);
  }
  function change(urgent=false) {
    clearTimeout(tick);
    if (urgent) return flush();
    tick=window.setTimeout(flush,250);
    return commit;
  }
  function reset() {
    ++serial;
    clearTimeout(tick);
    if (device && enabled()) void write('');
    device=''; drafts.clear(); seen.clear();
    setAlerts(false); setEnabled(false);
  }
  async function enable(value:boolean) {
    setEnabled(value);
    if (value) await flush();
    else { setAlerts(false); await write(''); }
  }
  async function notify(value:boolean) {
    if (!android) return;
    if (value && !(await android.allowAlerts()).granted) {
      setError('请在系统设置中允许 BenchThread 通知。'); return;
    }
    setAlerts(value);
    if (!value) void android.alert({count:0});
    await flush();
  }
  function drop(id:string,key:string) {
    drafts.delete('phone.pending.'+id+'.'+key);
    for (const item of seen) if (item.startsWith(key+':')) seen.delete(item);
    void flush();
  }
  return {drafts,seen,change,reset,load,enabled,enable,notify,alerts,flush,drop,error};
}
export type PhoneMemory=ReturnType<typeof phoneMemory>;
