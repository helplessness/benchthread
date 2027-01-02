import { createMemo, createSignal, onCleanup, Show } from 'solid-js';
import { namedSite } from '../siteSession';
import { resourceReason } from '../api/resourceCatalog';
import { accountBusy, benchAccount, membership, resourceAction } from '../desktop-app/benchThread';
import type { ResourceKind, ResourcePackage } from '../desktop-app/benchThread';
import ResourceList from './ResourceList';
import './ResourcePackages.css';

const titles = {skill:'官方技能', plugin:'官方插件', workflow:'官方工作流'};

export default function ResourcePackages(props:{
  kind:ResourceKind; workspaceId?:string; refresh:()=>Promise<unknown>;
}) {
  const scope = createMemo(()=>{
    const member = membership();
    return !namedSite && props.workspaceId && member?.resourceCatalog && member.connected && !benchAccount().offline
      ? JSON.stringify([props.workspaceId,member.email,member.payer,member.groups.find(g=>g.selected)?.name]) : '';
  });
  return <Show keyed when={scope()}>{token=>{
    const [open,setOpen] = createSignal(false);
    const [rows,setRows] = createSignal<ResourcePackage[]>([]);
    const [status,setStatus] = createSignal('');
    const [busy,setBusy] = createSignal(false);
    const where = {kind:props.kind,workspaceId:props.workspaceId!};
    let live = true;
    onCleanup(()=>{ live=false; });
    const load = async (item?:ResourcePackage) => {
      if (busy() || !live || token!==scope()) return;
      setOpen(true);
      setBusy(true);
      setStatus(item ? '正在校验资源包…' : '正在核对授权…');
      let done = '';
      try {
        if (item?.key) {
          const result = await resourceAction({...where,action:'install-resource',key:item.key,confirmed:true});
          if (!result.installed) throw new Error('未能确认安装结果，请刷新。');
          if (!live || token!==scope()) return;
          done = where.kind==='plugin' ? '插件已安装，请在列表中手动加载。' : '已安装到当前项目。';
          await props.refresh();
        }
        if (!live || token!==scope()) return;
        const result = await resourceAction({...where,action:'resources'});
        if (!live || token!==scope()) return;
        setRows(result.packages ?? []);
        setStatus(done || (result.packages?.length ? '' : '暂无可用资源。'));
      } catch (error) {
        setRows([]);
        setStatus(done + (error instanceof Error ? error.message : '暂时无法核对授权，请刷新后再试。'));
      } finally { setBusy(false); }
    };
    return <section class="bt-packages" aria-label={titles[props.kind]} aria-busy={busy()}>
      <div>
        <button type="button" aria-expanded={open()} disabled={accountBusy() || busy()}
          onClick={()=>open() ? setOpen(false) : void load()}>{titles[props.kind]} <span aria-hidden="true">{open()?'▴':'▾'}</span></button>
        <Show when={open()}><button type="button" disabled={accountBusy() || busy()} onClick={()=>void load()}>刷新资源</button></Show>
      </div>
      <Show when={open()}>
        <Show when={status()}><p role="status">{status()}</p></Show>
        <ResourceList label={titles[props.kind]} each={rows()}>{row=>
          <article aria-label={row.name}>
            <strong>{row.name} · {row.tag}</strong>
            <p>{row.summary}</p><small>{row.source} · {row.license}</small>
            <Show when={row.key} fallback={
              <p>{row.state==='cloud' ? '云端运行 · ' + (row.unavailable ? resourceReason(row.unavailable)
                : membership()?.cloud ? '在官方云端会话中使用' : '在官方站点中使用') : row.state==='installed' ? '已安装' :
                '项目中已有同名资源或本地修改，已保留原件。'}</p>}>
              <button type="button" disabled={accountBusy() || busy()} onClick={()=>void load(row)}>
                {row.previous ? '将本地 ' + row.previous + ' 更换为 ' + row.tag : '安装到当前项目'}
              </button>
            </Show>
          </article>
        }</ResourceList>
      </Show>
    </section>;
  }}</Show>;
}
