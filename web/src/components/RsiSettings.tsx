import { createEffect, createSignal, For, onCleanup, Show, untrack } from 'solid-js';
import { improvements, rsiLabels, rsiPreference, type ImprovementState, type RsiMode, type RsiPreference } from '../api/improvements';
import { announcePreferenceChange } from '../utils/userPreferences';
import './RsiSettings.css';

const choices: {value:RsiMode; description:string}[] = [
  {value:'off', description:'按原有方式执行。保留已有记录，停止使用 RSI 建议。'},
  {value:'auto', description:'从失败和有效做法中提炼经验，在相似任务中提醒模型核对。反复无效的经验会停用。'},
  {value:'observe', description:'在本地记录哪些建议会变化，执行方式保持不变，不增加模型调用。'},
];
const message = (error:unknown) => error instanceof Error ? error.message : '操作未完成，请重试';
const experienceLabels = {trial:'试用中', verified:'多次通过', reduced:'已降权', retired:'已停用'};

export default function RsiSettings(props: {workspace?:string; session?:string; onLearningEnabled:()=>void; onShowDecisions?:()=>void}) {
  const [saved,setSaved] = createSignal<RsiPreference>();
  const [draft,setDraft] = createSignal<RsiMode>('off');
  const [local,setLocal] = createSignal<ImprovementState>();
  const [busy,setBusy] = createSignal(false);
  const [status,setStatus] = createSignal('');
  const [error,setError] = createSignal('');
  const [workspaceError,setWorkspaceError] = createSignal('');
  const [refresh,setRefresh] = createSignal(0);
  const hasChanged = () => saved() && (saved()?.mode !== draft() || !!saved()?.paused);
  let generation = 0;
  let workspaceRequest = 0;

  async function loadWorkspace(id:number) {
    const {session,workspace} = props;
    const account = saved();
    if (!workspace || !session || !account || id !== generation) return;
    const request = ++workspaceRequest;
    const current = () => id === generation && request === workspaceRequest;
    try {
      const value = await improvements(session, workspace, account.revision);
      if (!current()) return;
      setLocal(value); setWorkspaceError('');
    } catch (e) { if (current()) { setLocal(undefined); setWorkspaceError(message(e)); } }
  }
  createEffect(() => {
    void props.workspace; void props.session; void refresh();
    const id = ++generation;
    setSaved(undefined); setLocal(undefined); setBusy(false); setStatus(''); setError(''); setWorkspaceError('');
    untrack(() => {
      void rsiPreference().then(value => {
        if (id === generation) { setSaved(value); setDraft(value.mode); void loadWorkspace(id); }
      }).catch(e => { if (id === generation) setError(message(e)); });
    });
    onCleanup(() => { generation++; });
  });

  async function save(mode:RsiMode) {
    const before = saved();
    if (!before || busy()) return;
    const id = generation;
    setBusy(true); setStatus(''); setError('');
    try {
      const result = await rsiPreference({mode,revision:before.revision});
      if (id !== generation) return;
      setSaved(result); setDraft(result.mode); setLocal(undefined);
      setStatus(mode === 'off' ? '已关闭 RSI，历史记录已保留。' : '已保存，后续聊天和新目标将沿用此设置。');
      announcePreferenceChange();
      await loadWorkspace(id);
    } catch (e) { if (id === generation) setError(message(e)); }
    finally { if (id === generation) setBusy(false); }
  }
  async function allowLearning() {
    if (!props.workspace || !props.session || busy()) return;
    const id = generation;
    setBusy(true); setError(''); setStatus('');
    try {
      const query = new URLSearchParams({session_id:props.session,workspace_id:props.workspace});
      const response = await fetch('/api/config/learning?'+query, {method:'PUT',
        headers:{'Content-Type':'application/json'},body:JSON.stringify({enabled:true})});
      if (!response.ok || !(await response.json()).enabled) throw Error('本地经验学习未开启，请检查工作区设置。');
      if (id !== generation) return;
      props.onLearningEnabled();
      await loadWorkspace(id);
      announcePreferenceChange();
    } catch (e) { if (id === generation) setError(message(e)); }
    finally { if (id === generation) setBusy(false); }
  }
  const reload = () => setRefresh(n=>n+1);
  return <div class="settings-page rsi-page">
    <h2>RSI 自我改进</h2>
    <p>选择一次，适用于当前账号的普通聊天和新目标。目标模式会结合多轮执行记录学习，普通聊天按单次请求学习。各工作区的经验分开保存。</p>
    <Show when={saved()} fallback={!error() && <p role="status">正在读取设置…</p>}>{data => <>
      <div class="rsi-heading">
        <h3>运行方式</h3>
        <span>{data().paused ? '已暂停'
          : data().mode !== 'off' && local()?.enabled === false ? '此工作区已暂停' : '当前 · '+rsiLabels[data().mode]}</span>
      </div>
      <div class="rsi-choices" role="radiogroup" aria-label="RSI 运行方式">
        <For each={choices}>{choice =>
          <label classList={{'rsi-choice':true, selected:draft() === choice.value}}>
            <input type="radio" name="rsi-mode" aria-label={rsiLabels[choice.value]} value={choice.value}
              aria-describedby={'rsi-info-'+choice.value}
              disabled={busy()} checked={draft() === choice.value}
              onChange={()=>{setDraft(choice.value);setStatus('');}}/>
            <span><b>{rsiLabels[choice.value]}</b>
              <span id={'rsi-info-'+choice.value}>
                <small>{choice.description}</small>
                <Show when={choice.value==='auto'}>
                  <small>提炼经验复用已有验收。相似任务会把核对问题发给模型。目标完成后，若两次核对方法表述不同，最多再请主模型判断一次，可能增加 token 和耗时。</small>
                </Show>
              </span>
            </span>
          </label>
        }</For>
      </div>
      <Show when={data().paused}><p role="alert">{data().paused}</p></Show>
      <Show when={local() && !local()!.enabled && (draft() !== 'off' || data().mode !== 'off')}>
        <div class="rsi-warning">
          <p>此工作区{!local()!.learning_enabled ? '已关闭本地经验学习' : '已禁用自适应提示'}，RSI 在这里暂停使用。</p>
          <Show when={!local()!.learning_enabled && local()!.editable}>
            <button class="rsi-link" type="button" disabled={busy()} onClick={()=>void allowLearning()}>开启此工作区的本地经验学习</button>
          </Show>
        </div>
      </Show>
      <div class="rsi-save-line">
        <button type="button" class="settings-save" disabled={!hasChanged() || busy() || !!error()} onClick={()=>void save(draft())}>
          {busy() ? '正在保存…' : '保存更改'}
        </button>
        <span role="status">{status()}</span>
      </div>
      <p class="rsi-note">不改变审批和工具权限。学习新经验需要本地反思和标准或严格验收。生成的技能草稿需人工审核。</p>
      <Show when={data().mode === 'auto' && !hasChanged() && props.onShowDecisions}>
        <p class="rsi-note">目标模式可选用 Jev 筛选经验，每个目标最多额外请求两次。未配置或连接失败时，自动沿用本地判断。
          <button type="button" class="rsi-link" onClick={props.onShowDecisions}>管理 Jev 辅助判断</button>
        </p>
      </Show>
      <Show when={local()?.enabled && data().mode === 'auto' && local()?.measured}>{stats =>
        <section class="rsi-observations">
          <div class="rsi-heading"><b>当前工作区 · 最近 30 天</b><button type="button" class="rsi-link" disabled={busy()} onClick={()=>void loadWorkspace(generation)}>刷新记录</button></div>
          <Show when={local()?.reasoning}>{bank => <>
            <Show when={bank().recent.length} fallback={<p>还没有可复用的经验。出现有参考价值的结果时，这里会显示学到的核对方法。</p>}>
              <p>{bank().trial} 条经验试用中，{bank().verified} 条多次通过，{bank().reduced} 条已降权，{bank().retired} 条已停用。</p>
              <Show when={stats().reused}>
                <p>历史核对问题已送达 {stats().reused} 次。按不同材料计，正向反馈 {bank().helpful} 次，负向反馈 {bank().harmful} 次。</p>
                <Show when={stats().write_bound !== undefined}>
                  <p>其中，目标写入时带有提醒且首次复算一致 {stats().write_bound} 次。独立验收也提出了相同方法并记入反馈 {stats().corroborated ?? 0} 次。仅凭这些记录还无法判断提醒让多少任务从失败变为成功。</p>
                </Show>
              </Show>
              <details class="rsi-examples">
                <summary>最近学到了什么</summary>
                <For each={bank().recent}>{item =>
                  <div class="rsi-example">
                    <b>{item.when}</b> · {experienceLabels[item.status]}
                    <For each={item.checks}>{q => <p>{q}</p>}</For>
                    <small>{item.origin === 'unresolved' ? '来自未通过的任务' : '来自通过验收的任务'} · 正向反馈 {item.helpful} 次，负向反馈 {item.harmful} 次</small>
                    <Show when={item.draft_path}>{path =>
                      <p>已生成技能草稿，待人工审核，尚未安装。<br/>
                        <small>工作区内的文件路径</small><code class="rsi-draft-path">{path()}</code>
                      </p>
                    }</Show>
                  </div>
                }</For>
              </details>
            </Show>
            <Show when={bank().jev}>{usage =>
              <details class="rsi-examples">
                <summary>Jev 辅助判断 · {usage().calls} 次</summary>
                <Show when={usage().recall !== undefined}>
                  <p>提供历史经验前检查 {usage().recall} 次，验收后检查 {usage().review} 次。判断不明确时沿用本地结果，共 {usage().abstained} 次。</p>
                </Show>
                <p>筛去不适用的建议或反馈 {usage().filtered} 次。请求失败后使用本地判断 {usage().fallback} 次，暂停请求期间跳过 {usage().skipped} 次。</p>
                <p>已知用量 {usage().tokens.toLocaleString()} token，耗时 {(usage().ms/1000).toFixed(2)} 秒。{usage().unknown ? usage().unknown+' 次用量不完整。' : ''}</p>
                <p>{usage().unknown_cost < usage().calls ? '已知费用 $'+usage().cost.toFixed(6)+'。' : ''}{usage().unknown_cost ? usage().unknown_cost+' 次没有费用数据。' : ''}</p>
              </details>
            }</Show>
            <Show when={bank().shared_reviews || stats().semantic_calls}>
              <details class="rsi-examples">
                <summary>查看学习用量</summary>
                <Show when={bank().proposals}>{stats => <>
                  <p>提炼出 {stats().accepted || 0} 次候选，{stats().declined || 0} 次没有可总结的方法，{stats().omitted || 0} 次模型未返回建议。</p>
                  <Show when={stats().incompatible}>
                    <p>本地已筛掉 {stats().incompatible} 条与本次要求冲突或方向不明确的建议。这些建议没有发给 Jev。</p>
                  </Show>
                  <p>内容检查未通过 {stats().rejected || 0} 次，证据或结论不足 {(stats().ineligible || 0) + (stats().unavailable || 0)} 次。只有交付记录核对一致后才会保存，重复建议会合并。</p>
                </>}</Show>
                <p>学习与验收共用 {bank().shared_reviews} 次请求，已知用量 {bank().shared_tokens.toLocaleString()} token，用时 {(bank().shared_ms/1000).toFixed(2)} 秒。{bank().unknown ? bank().unknown+' 次用量不完整。' : ''}</p>
                <p>这里统计整次验收，已计入任务总量。服务商未单列学习增加的用量。</p>
                <Show when={stats().semantic_calls}>
                  <p>目标完成后，另请主模型比对核对方法 {stats().semantic_calls} 次，其中 {stats().semantic_credits ?? 0} 次记入正向反馈。判断不明确时不加分。</p>
                  <p>比对已知用量 {(stats().semantic_tokens ?? 0).toLocaleString()} token，用时 {((stats().semantic_ms ?? 0)/1000).toFixed(2)} 秒，已计入任务总量。{stats().semantic_unknown ? stats().semantic_unknown+' 次用量不完整。' : ''}</p>
                </Show>
              </details>
            </Show>
          </>}</Show>
          <Show when={stats().unrated}>
            <p>有 {stats().unrated} 次交付需要补交、复核或证据不足，未用于评价建议。</p>
          </Show>
          <Show when={stats().verified + stats().unresolved + (stats().pending ?? 0) > stats().reused}>
            <p>包括本地提醒在内，全部建议送达后有 {stats().verified} 次通过验收，{stats().unresolved} 次未解决，{stats().pending ?? 0} 次尚无结论。</p>
          </Show>
        </section>
      }</Show>
      <Show when={local()?.enabled && data().mode === 'observe'}>
        <section class="rsi-observations">
          <div class="rsi-heading"><b>当前工作区 · 最近 30 天</b><button type="button" class="rsi-link" disabled={busy()} onClick={()=>void loadWorkspace(generation)}>刷新记录</button></div>
          <Show when={local()?.shadow} fallback={<p>当前无法读取观察记录。</p>}>{s =>
            <p>{s().turns ? '观察了 '+s().turns+' 个回合，其中 '+s().changed+' 个回合的建议有变化。' : '还没有观察记录。完成任务后，可在这里查看建议变化。'}</p>
          }</Show>
        </section>
      </Show>
      <details class="rsi-history">
        <summary>版本与记录</summary>
        <Show when={data().history.length}>
          <div class="rsi-heading">
            <b>最近的模式变更</b>
            <Show when={(data().history[1]?.mode ?? 'off') !== data().mode}>
              <button type="button" class="rsi-link" disabled={busy() || !!error()}
                onClick={()=>void save(data().history[1]?.mode ?? 'off')}>恢复为{rsiLabels[data().history[1]?.mode ?? 'off']}</button>
            </Show>
          </div>
          <For each={data().history.slice(0,5)}>{row =>
            <p>{new Date(row.at*1000).toLocaleString()}　{rsiLabels[row.mode]}</p>
          }</For>
        </Show>
        <Show when={data().report && data().descriptions}>
          <div class="improvement-review">
            <h3>启用前的本地检查</h3>
            <p>以下是固定样例的检查结果，不能代表真实任务成功率。</p>
            <Comparison report={data().report!} descriptions={data().descriptions!}/>
          </div>
        </Show>
      </details>
    </>}</Show>
    <Show when={error() || workspaceError()}><div class="rsi-warning" role="alert">
      {error() || '当前工作区记录不可用。'+workspaceError()} <button type="button" class="rsi-link" onClick={reload}>刷新</button>
    </div></Show>
  </div>;
}

const labels: Record<string, string> = {tools:'工具恢复', memory:'经验筛选', skill:'Skill 推荐', source:'证据核对'};

function Comparison(props: {report: NonNullable<RsiPreference['report']>; descriptions: Record<string,string>}) {
  const report = () => props.report;
  const test = () => report().holdout;
  return <div class="improvement-contrast">
    <div class="improvement-line">
      <strong>留出样例通过 {test().before} → {test().after} / {test().total}</strong>
      <span>改善 {test().wins.length} 项　退步 {test().losses.length} 项</span>
    </div>
    <p>{report().reason === 'no_improvement' ? '开发样例未发现有把握的改善，保留当前版本。'
      : report().reason === 'holdout_failed' ? '有改动未通过独立复验，不能启用。'
      : '各项改动都改善了留出样例，且没有新增失败。'}</p>
    <table aria-label="策略调整前后通过的留出样例数">
      <thead><tr><th>检查项与调整</th><th>原策略</th><th>组合后</th></tr></thead>
      <tbody><For each={Object.entries(test().components)}>{([key, result]) =>
        <tr><td>{labels[key]}<small>{report().changes[key] ? '' : '保留 · '}{props.descriptions[report().policy[key]]}</small></td>
          <td>{result.before}/{result.total}</td><td classList={{gain:result.after > result.before, loss:result.after < result.before}}>{result.after}/{result.total}</td></tr>
      }</For></tbody>
    </table>
    <details>
      <summary>查看开发过程与样例</summary>
      <p>开发样例通过 {report().train.before} → {report().train.after} / {report().train.total}。只用开发样例挑选改动，留出样例单独复验。</p>
      <For each={report().steps}>{(step, i) => <div>
        <strong>第 {i()+1} 轮 · {step.accepted ? '保留组合' : '沿用原策略'}</strong>
        <For each={step.probes}>{probe => <p>{probe.family === 'general' ? '通用' : '领域'}候选通过 {probe.contrast.after} / {probe.contrast.total}。
          {Object.values(probe.edits).map(edit => props.descriptions[edit]).join('。')}</p>}</For>
      </div>}</For>
      <Show when={test().wins.length}><p>改善样例　{test().wins.join('、')}</p></Show>
      <Show when={test().losses.length}><p class="loss">退步样例　{test().losses.join('、')}</p></Show>
      <small>样例集 {report().dataset.slice(0,12)}　策略 {report().fingerprint}</small>
    </details>
  </div>;
}
