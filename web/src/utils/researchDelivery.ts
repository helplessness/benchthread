import type {ClientPlatform} from '../clientPlatform';
import {operationId,postResearch,type ResearchPopup,type PopupReceipt} from '../api/researchControl';

export type Hint = {channel:string; revision:number; timezone:string; inbox_revision?:string};
type Native = ClientPlatform['researchNotifications'];

// All windows share the server reservation. This client keeps only opaque
// click targets for the current identity, and never retries a lost native send.
export function connectResearchDelivery(native:Native, current:()=>boolean, open:(item:ResearchPopup)=>void) {
  const client_id = operationId();
  const targets = new Map<string,ResearchPopup>();
  let hint:Hint|null = null, lastInput = 0, viewing = '', disposed = false, sending = false;
  let lastBusy = 0;
  const valid = () => !disposed && current();
  const subscribed = native?.subscribe(id=>{
    const item = targets.get(id);
    if (item && valid()) open(item);
  });
  const reset = () => {
    for (const id of targets.keys()) native?.dismiss(id);
    targets.clear();
  };
  const typing = () => Date.now()-lastInput < 12000;
  const check = async (claim:boolean) => {
    if (!valid() || !hint?.channel || (claim && sending)) return;
    const revision = hint.revision;
    const desktop = !!native && claim && hint.channel==='desktop';
    const busy = typing();
    const seen = viewing;
    if (claim) sending=true;
    try {
      const {item} = await postResearch<{item:ResearchPopup|null}>('/notice-deliveries/claim',
        {client_id,busy,viewing:seen,desktop});
      if (!item || !valid()) return;
      let state:PopupReceipt = 'suppressed';
      const id = 'research:' + item.delivery_id;
      if (desktop && native && !typing() && (item.purpose==='digest' || viewing!==item.notice_id) && hint?.revision===revision) {
        targets.set(id,item);
        if (targets.size>1000) {
          const oldest = targets.keys().next().value!;
          targets.delete(oldest);native.dismiss(oldest);
        }
        try {state = await native.notify({id,purpose:item.purpose});}
        catch {state='unknown';}
        if (state!=='displayed') targets.delete(id);
      }
      if (valid()) await postResearch('/notice-deliveries/receipt',{delivery_id:item.delivery_id,state,client_id});
    } catch { /* Backend expires uncertain receipts. The inbox remains accessible. */ }
    finally { if (claim) sending=false; }
  };
  const input = (event:Event) => {
    const el = event.target;
    if (!(el instanceof HTMLElement) || !(el.isContentEditable || el.matches('textarea,input'))) return;
    lastInput = Date.now();
    if (lastInput-lastBusy>4000) {lastBusy=lastInput;void check(false);}
  };
  document.addEventListener('input',input,true);
  document.addEventListener('compositionstart',input,true);
  return {
    sync(next: Hint|null) {
      if (hint?.revision!==next?.revision || hint?.channel!==next?.channel) reset();
      hint = next;
      void check(true);
    },
    viewing(id:string) {
      if (viewing===id) return;
      viewing=id;void check(false);
    },
    dispose() {
      disposed=true;subscribed?.();reset();
      document.removeEventListener('input',input,true);
      document.removeEventListener('compositionstart',input,true);
    },
  };
}
