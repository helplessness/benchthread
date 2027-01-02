// Authenticated local acceptance only. Use the real HTTP clients, not fetch stubs.
import {createSignal, Show, onCleanup, onMount} from 'solid-js';
import {createAccountSession} from '../../src/stores/accountSession';
import {getCurrentUser} from '../../src/api/auth';
import {render} from 'solid-js/web';
import {ClientPlatformContext, webPlatform} from '../../src/clientPlatform';
import {desktopPlatform} from '../../src/desktop-app/desktopPlatform';
import {createStudioControls, type StudioShellProps} from '../../src/components/studioControls';
import AsyncCompletionNotifications from '../../src/components/AsyncCompletionNotifications';
import ResearchSessionPanel, {type ResearchSessionTab} from '../../src/components/ResearchSessionPanel';
import ResearchWorkspace from '../../src/components/ResearchWorkspace';
import GoalModePanel from '../../src/components/GoalModePanel';
import {bootstrapSession} from '../../src/api/subagents';
import {listResearchProjects} from '../../src/api/research';
import type {SubmitGoal} from '../../src/api/goalMode';
import {createSettingsWindow} from '../../src/components/SettingsWindow';
import '../../src/index.css';
import '../../src/paper-theme.css';
import '../../src/studio.css';
import '../../src/studioTheme.css';
import '../../src/interface.css';
import '../../src/components/StudioShell.css';
import '../../src/components/Workbench.css';
import '../../src/components/WorkbenchSidebars.css';

function Flow() {
  const [session,setSession]=createSignal(sessionStorage.getItem('flow-session') || new URLSearchParams(location.search).get('last') || '');
  const [project,setProject]=createSignal('');
  const [tab,setTab]=createSignal<'center'|'chat'|ResearchSessionTab>('chat');
  const [error,fail]=createSignal('');
  let submit:SubmitGoal|undefined;
  let input!:HTMLInputElement;
  const [mount,setMount]=createSignal<HTMLElement>();
  const change = async (next:ResearchSessionTab)=>{
    const data=await listResearchProjects('lab',false);
    if (data.projects.length!==1) {fail('需要一个正式课题');return;}
    setProject(data.projects[0].research_id);
    setTab(next);
  };
  return <>
    <nav style="display:flex;gap:16px;flex-wrap:wrap;margin:8px 0">
      <button type="button" onClick={()=>setTab('chat')}>打开对话</button>
      <button type="button" onClick={()=>setTab('center')}>打开研究中心</button>
      <button type="button" onClick={()=>void change('hypotheses')}>课题假说</button>
      <button type="button" onClick={()=>void change('experiments')}>课题实验</button>
      <button type="button" onClick={()=>void change('continuation')}>课题判断</button>
    </nav>
    <Show when={error()}><p role="alert">{error()}</p></Show>
    <Show when={tab()==='chat'}>
      <Show when={session()} fallback={<button type="button" onClick={async()=>{
        try {
          const {session_id}=await bootstrapSession('build',undefined,'lab');
          sessionStorage.setItem('flow-session',session_id);setSession(session_id);
        } catch(err){fail(String(err));}
      }}>新建对话</button>}>
        <form onSubmit={e=>{e.preventDefault();void submit?.(input.value);}}>
          <div ref={setMount}/>
          <input aria-label="聊天输入" ref={input} required style="width:80%"/>
          <button type="submit">发送</button>
        </form>
        <GoalModePanel controlMount={mount()} sessionId={session()} workspaceId="lab" native={true}
          onSubmitReady={fn=>submit=fn}/>
      </Show>
    </Show>
    <Show when={tab()==='center'}><ResearchWorkspace workspaceId="lab" active/></Show>
    <Show when={project() && tab()!=='center' && tab()!=='chat'}>
      <ResearchSessionPanel workspaceId="lab" researchId={project()} tab={tab() as ResearchSessionTab}/>
    </Show>
  </>;
}

function Fixture(props:{project:string;identity:string;switchAccount:()=>Promise<void>}) {
  const [ws,setWs] = createSignal('lab');
  const [show,setShow] = createSignal(true);
  const [center,showCenter] = createSignal(false);
  const openCenter=()=>showCenter(true);
  onMount(()=>window.addEventListener('tcode-open-research-center',openCenter));
  onCleanup(()=>window.removeEventListener('tcode-open-research-center',openCenter));
  const settings = createSettingsWindow(()=>undefined,()=>{});
  const shell = createStudioControls({
    get workspace(){return ws();}, identity:props.identity, page:'console',notices:[],onNavigate:()=>{},
    companionBar:{active:'console',onSelect:()=>{},onMain:()=>{}},
    completionNotices:(onCount,close,isOpen,research)=><AsyncCompletionNotifications onCount={onCount}
      isOpen={isOpen()} onOpen={close} workspaceId={ws()} research={research}/>,
  } as StudioShellProps,{storagePrefix:'research-test',treeShare:.16,railWidth:64,
    mainMinimum:()=>360,treeReserve:w=>w,shrinkInspectorOnTreeResize:true},[]);
  return <><shell.Frame>
    <header class="studio-topbar" style="display:flex;gap:8px;justify-content:flex-end;min-height:48px;padding:8px;">
      <button onClick={()=>settings.openSettings('research')}>设置</button>
      <button onClick={shell.toggleTheme}>换色</button>
      <button onClick={()=>{setShow(!show());setWs(show()?'lab':'second');}}>切换工作区</button>
      <Show when={props.project!=='flow' && props.project!=='unselected'}>
        <button onClick={()=>void props.switchAccount()}>切换账号</button>
      </Show>
      <shell.Notices/>
    </header>
    <main style="position:absolute;inset:54px 0 0;overflow:auto;padding:0 12px;">
      <Show when={show()} fallback={<p>第二工作区</p>}>
        <Show when={props.project==='flow'} fallback={
          <Show when={props.project!=='unselected'} fallback={<Show when={center()} fallback={<p>第二账号</p>}><ResearchWorkspace workspaceId={ws()} active/></Show>}><ResearchSessionPanel workspaceId={ws()} researchId={props.project} tab="continuation"/></Show>
        }><Flow/></Show>
      </Show>
    </main>
  </shell.Frame><settings.SettingsWindow workspaceId={ws()}/></>;
}
const project = new URL(location.href).searchParams.get('project');
if (!project || location.hostname!=='127.0.0.1') throw new Error('请使用独立验收实例');
function Session() {
  // Use the desktop identity only inside the dedicated local Electron fixture.
  const local=!!window.tcodeDesktop && new URL(location.href).searchParams.get('owner')==='1';
  const account=createAccountSession(local ? 'desktop':'web');
  const switchAccount=async()=>{
    const response=await fetch('/fixture/switch-account',{method:'POST',headers:{'X-Test-Action':'isolated'}});
    if (!response.ok) throw new Error('临时身份切换失败');
    const fresh=await getCurrentUser();
    if (!fresh || fresh.user_id!=='isolated-beta') throw new Error('测试身份不匹配');
    account.enter(fresh);
  };
  return <Show when={account.scope()} keyed>{identity=>
    <Fixture project={identity.startsWith('isolated-beta:')?'unselected':project!} identity={identity} switchAccount={switchAccount}/>
  }</Show>;
}
render(()=><ClientPlatformContext.Provider value={window.tcodeDesktop ? desktopPlatform:webPlatform}>
  <Session/>
</ClientPlatformContext.Provider>,document.getElementById('root')!);
