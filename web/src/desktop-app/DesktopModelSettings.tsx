import { For, Show, createSignal, onMount } from 'solid-js';
import type { DesktopModelService } from './bridge';
import { modelRequest as call } from './subscriptionSnapshot';
import ClientConnections from './ClientConnections';
import type { SubscriptionState } from './clientSources';
import { confirmAction, SettingsFormDialog } from '../components/FeedbackDialog';
import '../components/ModelSettings.css';

const presets = [
  {name:'OpenAI 兼容',protocol:'openai_compatible',url:'https://api.openai.com/v1'},
  {name:'Ollama 本地',protocol:'ollama',url:'http://127.0.0.1:11434'},
  {name:'Anthropic',protocol:'anthropic',url:'https://api.anthropic.com'},
  {name:'自定义第三方',protocol:'openai_compatible',url:''},
] as const;

const jevPresets = {
  typesafe: {name:'TypeSafe Jev',url:'https://api.typesafe.ai/v1',model:'jev-latest'},
  openrouter: {name:'OpenRouter Jev',url:'https://openrouter.ai/api/v1',model:'typesafe/jev-1.14'},
  vjev: {name:'自托管 vJev',url:'http://127.0.0.1:8800/v1',model:'vjev-vision'},
} as const;
const labels = {chat:'聊天', decision:'快速决策', embedding:'嵌入'} as const;
type ModelKind = DesktopModelService['kind'];

type SettingsProps = {onChanged:()=>void; panel?:'sources'|'services'; onSources?:()=>void; onServicesReady?:()=>void};

type Settings = Awaited<ReturnType<typeof call>>;

export default function DesktopModelSettings(props:SettingsProps) {
  const [settings,setSettings]=createSignal<Settings>();
  const [error,setError]=createSignal('');
  const load=async()=>{
    setError('');
    try { setSettings(await call({action:'list'})); }
    catch (e) { setError(e instanceof Error && e.message || '模型配置加载失败，请重试。'); }
  };
  onMount(load);
  return <div class="model-settings">
    <Show when={settings()} keyed fallback={
      <Show when={error()} fallback={<p role="status">正在加载模型服务…</p>}>
        <p role="alert" class="model-settings-feedback">{error()}</p>
        <button type="button" onClick={load}>重新加载模型配置</button>
      </Show>
    }>{initial=><ModelServiceEditor {...props} initial={initial}/>}</Show>
  </div>;
}

export function ModelServiceEditor(props:SettingsProps & {initial:Settings}) {
  const [services,setServices]=createSignal<DesktopModelService[]>([]);
  const [defaultChat,setDefaultChat]=createSignal('');
  const [defaultDecision,setDefaultDecision]=createSignal('');
  const [defaultEmbedding,setDefaultEmbedding]=createSignal('');
  const [draft,setDraft]=createSignal<DesktopModelService>();
  const [original,setOriginal]=createSignal<DesktopModelService>();
  const localJev=()=>draft()?.protocol==='vjev';
  const savedService=()=>services().some(s=>s.id===draft()?.id);
  let editorForm!: HTMLFormElement;
  const [modelText,setModelText]=createSignal('');
  const [testSelection,setTestSelection]=createSignal('');
  const draftModels=()=>[...new Set(modelText().split(/[\n,，]/).map(m=>m.trim()).filter(Boolean))];
  const testModel=()=>draftModels().includes(testSelection())?testSelection():draftModels()[0] || '';
  const [key,setKey]=createSignal('');
  const [clearKey,setClearKey]=createSignal(false);
  const [showKey,setShowKey]=createSignal(false);
  const [busy,setBusy]=createSignal(false);
  const [subscription,setSubscription]=createSignal<SubscriptionState>();
  const manual = () => props.panel === 'services';
  const [message,setMessage]=createSignal('');
  const [success,setSuccess]=createSignal<boolean|'partial'>(false);
  const [secure,setSecure]=createSignal(false);
  const [localOnly,setLocalOnly]=createSignal(false);
  const apply=(result:Settings)=>{
    if(result.subscriptions) setSubscription(result.subscriptions);
    if(result.services)setServices(result.services);
    if(result.default_chat!==undefined)setDefaultChat(result.default_chat);
    if(result.default_decision!==undefined)setDefaultDecision(result.default_decision);
    if(result.default_embedding!==undefined)setDefaultEmbedding(result.default_embedding);
    if(result.secure_storage!==undefined)setSecure(result.secure_storage);
    if(result.embedding_local_only!==undefined)setLocalOnly(result.embedding_local_only);
  };
  apply(props.initial);
  onMount(()=>props.onServicesReady?.());
  const edit=(service?:DesktopModelService,kind:ModelKind='chat',selected='')=>{
    const preset = jevPresets.typesafe;
    const initial:DesktopModelService = service ?? (kind==='decision'
      ? {id:crypto.randomUUID(),name:preset.name,kind,protocol:'typesafe',base_url:preset.url,models:[preset.model]}
      : {id:crypto.randomUUID(),name:'',kind,protocol:'openai_compatible',base_url:'',models:[]});
    setOriginal(initial);
    setDraft(initial);
    setTestSelection(selected);
    setModelText(initial.models.join('\n'));setKey('');setClearKey(false);setShowKey(false);setMessage('');
  };
  const closeEditor = () => { setDraft(undefined); setOriginal(undefined); setKey(''); setMessage(''); };
  const dirty = () => JSON.stringify(draft()) !== JSON.stringify(original())
    || modelText() !== (original()?.models.join('\n') || '') || !!key() || clearKey();
  const update=(field:Partial<DesktopModelService>)=>setDraft(value=>value?{...value,...field}:value);
  const selectJev=(protocol:keyof typeof jevPresets)=>{
    const preset=jevPresets[protocol];
    update({protocol,name:preset.name,base_url:preset.url,goal_rsi:false});
    setTestSelection(preset.model);setModelText(preset.model);
    setKey('');setClearKey(false);setShowKey(false);
  };
  const credential=()=>localJev()?{}:key()?{api_key:key()}:clearKey()||!draft()?.key_saved?{api_key:''}:{};
  const run=async(action:'save'|'test')=>{
    if (busy()) return;
    const value=draft();if(!value)return;
    const target = testModel();
    if(action==='test' && !target)return;
    setBusy(true);setSuccess(false);setMessage(action==='test'?`正在测试 ${target}…`:'正在保存…');
    try{
      const result=await call({...value,models:draftModels(),...(action==='test'||value.kind==='decision'?{model_id:target}:{}),...credential(),action});
      setSuccess(action==='test' && result.text_verified===false ? 'partial' : true);setMessage(action==='test' ? `${target} · ${value.name || '当前服务'}：${result.message || '已收到测试响应'}` : result.message || '服务已保存');
      if(action==='save'){apply(result);setDraft(undefined);setOriginal(undefined);setKey('');props.onChanged();}
    }catch(error){setMessage((action==='test'?`${target} · ${value.name || '当前服务'}：`:'')+(error instanceof Error?error.message:'操作失败，请重试'));}
    finally{setBusy(false);}
  };
  const makeDefault=async(service:DesktopModelService,model:string)=>{
    if(service.kind==='embedding'&&!await confirmAction('更换嵌入模型后，旧向量索引可能不兼容，需要手动重建相关知识索引。本次不会自动重建或删除数据。',{title:'设置默认嵌入模型',confirmLabel:'确认设置'}))return;
    setBusy(true);setSuccess(false);
    try{const result=await call({...service,model_id:model,action:'default'});apply(result);setSuccess(true);setMessage(result.message || '默认模型已设置');props.onChanged();}
    catch(error){setMessage(error instanceof Error?error.message:'设置失败');}
    finally{setBusy(false);}
  };
  const resetDecision=async()=>{
    if (busy()) return;
    setBusy(true);setSuccess(false);
    try{
      const result=await call({action:'reset_decision'});
      apply(result);setSuccess(true);setMessage(result.message || '已恢复使用主模型');props.onChanged();
    }catch(error){setMessage(error instanceof Error?error.message:'切换失败');}
    finally{setBusy(false);}
  };
  return <>
    <Show when={!manual() && !subscription()}>
      <p role="status" class="model-settings-feedback">此桌面版本暂未提供模型来源。请更新桌面端后重试。</p>
    </Show>
    <Show when={!manual() && subscription()}>{state=>
      <ClientConnections state={state()} defaultChat={defaultChat()} request={call} setBusy={setBusy} disabled={busy() || !!draft()}
        update={(value,changed)=>{apply(value);setMessage('');if(changed)props.onChanged();}}/>
    }</Show>
    <Show when={manual() && subscription()?.selected}>
      <div class="source-locked"><h3>我的模型已暂停</h3>
        <p>保留了原来的服务和密钥。要使用或编辑这些服务，请在模型来源中选择“切回我的模型”。</p>
        <button type="button" onClick={()=>props.onSources?.()}>管理模型来源</button>
      </div>
    </Show>
    <Show when={manual() && !subscription()?.selected}>
      <p class="model-settings-security">可配置自托管或按量付费的服务。{secure()?'密钥由系统加密保存。':'系统密钥存储不可用，仍可连接免密钥的本地服务。'}</p>
    </Show>
    <Show when={manual() && localOnly()}><p class="model-settings-feedback">启动环境启用了仅本地向量策略。嵌入服务可保存和测试，但检索不会向外部模型发送内容；需调整启动环境策略后启用。</p></Show>
    <Show when={message()&&!draft()}><p role="status" class="model-settings-feedback" data-success={success()}>{message()}</p></Show>
    <Show when={manual() && !subscription()?.selected}>
    <For each={['chat','decision','embedding'] as const}>{kind=><section class="settings-section" data-service-kind={kind}>
      <div class="model-service-heading">
        <h3>{labels[kind]}模型服务</h3>
        <button type="button" disabled={busy()} onClick={()=>edit(undefined,kind)}>{kind==='decision'?'配置 Jev':'添加'+labels[kind]+'服务'}</button>
      </div>
      <Show when={kind==='decision'}>
        <p class="model-service-description">能在本地核实的步骤不会调用模型。其余快速判断默认使用主模型，也可以交给 Jev。Jev 只接收判断问题和必要的文字片段，不接收截图或整段对话。可在编辑服务时单独允许 Jev 辅助目标模式的 RSI。</p>
        <div class="model-service-actions">
          <span>{defaultDecision()?'当前使用 '+defaultDecision().split('/').slice(1).join('/'):'当前跟随主模型'}</span>
          <Show when={defaultDecision()}><span>{services().some(s=>s.kind==='decision' && s.goal_rsi && defaultDecision().startsWith('desktop-'+s.id+'/'))?'已允许辅助目标 RSI':'未用于目标 RSI'}</span></Show>
          <Show when={defaultDecision()}><button type="button" disabled={busy()} onClick={()=>void resetDecision()}>恢复跟随主模型</button></Show>
        </div>
      </Show>
      <Show when={kind!=='decision'}>
        <p class="model-service-description">{kind==='chat'?'用于 Agent 对话和工具调用。默认值用于后续新任务，工作区单独配置仍优先。':'用于知识检索。测试只发送固定测试文本。更换后需重建相关索引。'}</p>
      </Show>
      <Show when={kind!=='decision'&&!services().some(s=>s.kind===kind)}><p class="model-service-empty">尚未添加服务。可选预设或填写第三方兼容接口。</p></Show>
      <For each={services().filter(s=>s.kind===kind)}>{service=>{
        const current=()=>kind==='chat'?defaultChat():kind==='decision'?defaultDecision():defaultEmbedding();
        const prefix=(kind==='embedding'?'':'desktop-')+service.id+'/';
        const [model,setModel]=createSignal(service.models.find(id=>prefix+id===current()) || service.models[0]);
        const isDefault=()=>current()===prefix+model();
        return <article class="model-service-card"><div class="model-service-heading"><strong>{service.name}</strong><span>{service.key_saved?'密钥已保存':'无密钥'}</span></div><p title={service.base_url}>{service.base_url}</p><div class="model-service-actions"><select aria-label={`${service.name} 的模型`} value={model()} disabled={busy()} onChange={e=>setModel(e.currentTarget.value)}><For each={service.models}>{id=><option>{id}</option>}</For></select><button type="button" disabled={busy()} onClick={()=>edit(service,kind,model())}>编辑服务</button><button type="button" disabled={busy()||isDefault()} onClick={()=>void makeDefault(service,model())}>{isDefault()?'当前默认':'设为默认'}</button></div></article>;
      }}</For>
    </section>}</For>
    <Show when={draft()}>{value=><SettingsFormDialog title={labels[value().kind]+'模型服务配置'}
      dirty={dirty()} busy={busy()} onClose={closeEditor} onSave={() => editorForm.requestSubmit()}>
      {requestClose => <form ref={editorForm} class="model-service-form" onSubmit={e=>{e.preventDefault();void run('save');}}>
      <fieldset disabled={busy()} onInput={()=>setMessage('')}>
      <Show when={value().kind==='decision'} fallback={
        <label>服务预设<select aria-label="服务预设" value="custom" onChange={e=>{const p=presets[Number(e.currentTarget.value)];if(p)update({name:p.name,protocol:p.protocol,base_url:p.url});}}><option value="custom">选择预设或自行填写</option><For each={presets.filter(p=>value().kind==='chat'||p.protocol!=='anthropic')}>{p=><option value={presets.indexOf(p)}>{p.name}</option>}</For></select></label>
      }>
        <label>决策接口<select aria-label="决策接口" value={draft()?.protocol} onChange={e=>selectJev(e.currentTarget.value as keyof typeof jevPresets)}>
          <option value="typesafe" disabled={savedService()&&localJev()}>TypeSafe</option>
          <option value="openrouter" disabled={savedService()&&localJev()}>OpenRouter</option>
          <option value="vjev" disabled={savedService()&&!localJev()}>自托管 vJev</option>
        </select></label>
      </Show>
      <label>服务名称<input aria-label="服务名称" required maxLength={100} value={draft()?.name || ''} onInput={e=>update({name:e.currentTarget.value})}/></label>
      <Show when={value().kind!=='decision'}>
        <label>接口协议<select aria-label="接口协议" value={draft()?.protocol} onChange={e=>update({protocol:e.currentTarget.value as DesktopModelService['protocol']})}><option value="openai_compatible">OpenAI 兼容</option><option value="ollama">Ollama</option><Show when={value().kind==='chat'}><option value="anthropic">Anthropic</option></Show></select></label>
      </Show>
      <label>接口地址<input aria-label="接口地址" readOnly={value().kind==='decision'&&!localJev()} required type="url" value={draft()?.base_url || ''} placeholder="https://服务商地址/v1" onInput={e=>update({base_url:e.currentTarget.value})}/></label>
      <Show when={localJev()}><p>请填写运行 vjev-serve 的本机或局域网 IPv4 地址和端口。无需密钥。HTTP 会以明文传输判断内容，仅在可信网络使用。</p></Show>
      <label>模型 ID（每行一个）<textarea aria-label="模型 ID" required rows={3} value={modelText()} placeholder="填写服务商提供的模型 ID" onInput={e=>setModelText(e.currentTarget.value)}/></label>
      <Show when={!localJev()}>
        <label>API Key<input aria-label="模型服务 API Key" type={showKey()?'text':'password'} autocomplete="off" value={key()} placeholder={value().key_saved?'已安全保存；留空保留原密钥':(value().kind==='decision'?'填写所选决策接口的密钥':'本地无密钥服务可留空')} onInput={e=>setKey(e.currentTarget.value)}/></label>
        <div class="model-key-options"><label><input type="checkbox" checked={showKey()} onChange={e=>setShowKey(e.currentTarget.checked)}/>显示本次输入</label><Show when={value().key_saved}><label><input type="checkbox" checked={clearKey()} onChange={e=>setClearKey(e.currentTarget.checked)}/>清除原密钥</label></Show></div>
      </Show>
      <label>{value().kind==='decision'?'测试及启用的模型':'本次测试模型'}<select aria-label="本次测试模型" disabled={!draftModels().length} onChange={e=>{setTestSelection(e.currentTarget.value);setMessage('');}}>
        <Show when={!draftModels().length}><option>请先填写模型 ID</option></Show>
        <For each={draftModels()}>{id=><option value={id} selected={id===testModel()}>{id}</option>}</For>
      </select></label>
      <Show when={value().kind==='decision'}>
        <p>保存后启用当前选择的 Jev。主模型仍负责规划，视觉模型仍负责识图。</p>
        <div class="model-key-options"><label><input type="checkbox" checked={draft()?.goal_rsi===true}
          onChange={e=>update({goal_rsi:e.currentTarget.checked})}/>允许 Jev 辅助目标模式的 RSI</label></div>
        <p>仅在 RSI 自动改进时，向此服务发送任务特征、核对问题和步骤类型。每个目标最多两次，可能产生费用。连接失败时自动沿用本地判断。</p>
      </Show>
      <p>测试会向所填地址发送固定测试请求，可能产生少量费用。请确认地址属于你的服务商。</p>
      <Show when={message()}><p role="status" class="model-settings-feedback" data-success={success()}>{message()}</p></Show>
      <footer class="feedback-dialog-actions"><button type="button" disabled={!testModel()} onClick={()=>void run('test')}>测试连接</button><button type="button" onClick={requestClose}>取消</button><button type="submit" class="feedback-primary">{value().kind==='decision'?(clearKey()&&!key()?'清除密钥并停用':'保存并启用'):'保存服务'}</button></footer>
      </fieldset>
    </form>}</SettingsFormDialog>}</Show>
    </Show>
  </>;
}
