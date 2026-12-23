import { createEffect, createMemo, createSignal, For, Index, lazy, on, onCleanup, Show } from 'solid-js';
import {
  computeClient,
  computeSites,
  handoff, handoffText,
  JobError,
  jobStatus,
  parameters,
  supportedForm,
  terminal,
  type Job, type WorkbenchSubmission,
  type Location,
  type Pending,
  type Target,
} from '../api/compute';
import { deadline, original, readLink, type Focus } from '../api/localCompute';
import { fileSession, type Entry, type Receipt } from '../api/space';
import { accepts, fileForm, type FileField } from '../api/computeFiles';
import { capabilities, namedSite } from '../siteSession';
import { StudioGlyph } from './StudioGlyph';
import './ComputeWorkspace.css';

const LocalJobs = lazy(() => import('./SymphonyWorkspace'));
const SiteFiles = lazy(() => import('./SiteFiles'));

type Panel = {
  desktop: boolean;
  active: boolean;
  workspace: string;
  session: string;
  linked?: Focus;
  clearLinked?: () => void;
  returnTo?: (session: string) => void;
  focus?: { id: string; key: number };
};

export default function ComputeWorkspace(props: Panel) {
  if (!props.desktop && (!namedSite || !capabilities()?.compute)) {
    return <LocalJobs jobsOnly active={props.active} focusRequest={props.focus} />;
  }
  const [sites, setSites] = createSignal<Location[]>([]);
  const [selected, select] = createSignal(namedSite ? 'current' : '');
  const [error, setError] = createSignal(false);
  const current = createMemo(() => {
    const site = sites().find((row) => row.site === selected());
    const focus=props.linked;
    const linked=focus && focus.target.site === site?.site && focus.target.binding === site.binding
      && focus.session_id === props.session && focus.workspace_id === props.workspace ? focus : undefined;
    return site && { site, workspace: props.workspace, session: props.session, linked };
  }, undefined, {
    equals: (a,b) => a?.site === b?.site && a?.workspace === b?.workspace && a?.session === b?.session
      && a?.linked === b?.linked
  });
  createEffect(
    on(
      () => props.focus?.key,
      (key) => {
        if (key && !namedSite) { props.clearLinked?.(); select(''); }
      },
      { defer: true }
    )
  );
  createEffect(() => {
    const link=props.linked;
    if (!link || !props.active) return;
    if (props.session!==link.session_id || props.workspace!==link.workspace_id) {
      props.clearLinked?.(); return;
    }
    if (sites().some(s=>s.site===link.target.site && s.binding===link.target.binding)) select(link.target.site);
  });
  createEffect(
    on(
      () => props.active,
      (active) => {
        if (!active || (!props.desktop && !namedSite)) return;
        let req: AbortController | undefined;
        const refresh = async () => {
          req?.abort();
          const token = new AbortController();
          req = token;
          try {
            const list = await computeSites(props.desktop, token.signal);
            if (token.signal.aborted) return;
            setError(false);
            if (JSON.stringify(list) === JSON.stringify(sites())) return;
            if (
              !namedSite &&
              !list.some((s) => s.site === selected() && s.binding === current()?.site.binding)
            )
              select('');
            setSites(list);
          } catch {
            if (!token.signal.aborted) {
              setError(true);
              setSites([]);
              select(namedSite ? 'current' : '');
            }
          }
        };
        void refresh();
        window.addEventListener('tcode:site-connections', refresh);
        onCleanup(() => {
          req?.abort();
          window.removeEventListener('tcode:site-connections', refresh);
        });
      }
    )
  );

  return (
    <section class="compute-workspace" aria-label="远程计算">
      <Show when={props.desktop && sites().length}>
        <div class="compute-sources">
          <span>任务位置</span>
          <select aria-label="任务位置" value={selected()} onChange={(e) => {props.clearLinked?.();select(e.currentTarget.value);}}>
            <option value="">本机任务</option>
            <For each={sites()}>
              {(site) => (
                <option value={site.site}>
                  {site.label}
                  {sites().some((s) => s.site !== site.site && site.label === s.label)
                    ? ' · ' + new URL(site.origin).host
                    : ''}
                </option>
              )}
            </For>
          </select>
          <Show when={props.linked}>
            <button type="button" class="bench-action" onClick={props.clearLinked}>全部任务</button>
          </Show>
        </div>
      </Show>
      <Show when={error()}>
        <p class="compute-note" role="alert">
          无法读取站点连接，请检查登录状态。
        </p>
      </Show>
      <Show
        when={current()}
        keyed
        fallback={
          <Show when={!namedSite}>
            <LocalJobs jobsOnly active={props.active} focusRequest={props.focus} />
          </Show>
        }
      >
        {(context) => <StationJobs {...context} returnTo={props.returnTo} desktop={props.desktop} active={props.active} />}
      </Show>
    </section>
  );
}

const date = new Intl.DateTimeFormat('zh-CN', {
  month: 'numeric',
  day: 'numeric',
  hour: '2-digit',
  minute: '2-digit',
});
const randomId = () => crypto.randomUUID();
const problem = (error: unknown) =>
  error instanceof Error && /[\u4e00-\u9fff]/.test(error.message)
    ? error.message
    : '连接暂时不可用，请稍后刷新';

export function StationJobs(props: Panel & { site: Location; submitRemote?: WorkbenchSubmission }) {
  const { site, desktop, workspace, session } = props;
  const client = computeClient(site, desktop, workspace, session, props.submitRemote);
  const [items, setItems] = createSignal<Job[]>([]);
  const [targets, setTargets] = createSignal<Target[]>([]);
  const [pending, setPending] = createSignal<Pending[]>([]);
  const [next, setNext] = createSignal<number | null>(null);
  const [error, setError] = createSignal('');
  const [loading, setLoading] = createSignal(false);
  const [busy, setBusy] = createSignal(false);
  // Remember the tool only within this site and project. Returning from the file
  // manager opens a fresh file session and requires a new selection.
  const [formTool, setFormTool] = createSignal('');
  const [inspect, setInspect] = createSignal('');
  const [confirm, setConfirm] = createSignal<Job>();
  const [files, setFiles] = createSignal<{ ref?: Entry['ref'] }>();
  const [unknown, setUnknown] = createSignal('');
  const [identity, setIdentity] = createSignal(0);
  // Never keep a positive handoff notice after a stale page or a delayed poll.
  const [checked, setChecked] = createSignal(0);
  const [now, setNow] = createSignal(Date.now());
  const phase = (row: Job) => handoff(row, {
    stale: !props.active || now() - checked() > 9000 || now() < checked(),
    later: desktop && !props.submitRemote && row.local_link?.later,
  }, now());
  async function goBack(row:Job) {
    if (!row.local_link || !props.returnTo || busy()) return;
    setBusy(true);
    try {
      const {session} = await original({reference:row.local_link.reference,
        target:{site:site.site,binding:site.binding}},client.signal);
      if (!client.signal.aborted && props.active) props.returnTo(session);
    } catch {
      if (!client.signal.aborted) setError('原会话不可用，请刷新任务。');
    } finally {setBusy(false);}
  }
  // Keep older tasks current. Only poll the page that is on screen.
  const [cursors, setCursors] = createSignal([0]);
  let body!: HTMLDivElement;
  let fetchId = 0;
  onCleanup(() => client.close());
  const known = (job: Job) => items().find((r) => job.execution_id === r.execution_id);
  function apply(rows: Job[], append = false) {
    const result = append ? [...items()] : [];
    for (const row of rows) {
      const old = known(row);
      if (
        old &&
        (old.request_digest !== row.request_digest ||
          old.revision > row.revision ||
          (terminal(old) && old.execution_state !== row.execution_state))
      )
        throw new JobError(409, 'version_conflict');
      const index = result.findIndex((x) => x.execution_id === row.execution_id);
      if (index < 0) result.push(row);
      else result[index] = row;
    }
    setItems(result);
    // A list re-read may discover a receipt. It cannot repair the local link.
    if (
      result.some(
        (r) =>
          r.request_id === unknown() &&
          !pending().some((p) => p.request_id === r.request_id && p.request_digest !== r.request_digest)
      )
    )
      setUnknown('');
    const chosen = confirm();
    if (chosen && known(chosen)?.revision !== chosen.revision) setConfirm();
  }
  async function reload(path = cursors(), quiet = false) {
    if (busy() && quiet) return;
    const id = ++fetchId;
    if (!quiet) setLoading(true);
    try {
      const focus=props.linked;
      const page = focus ? await readLink(focus,focus,client.signal,items()[0]).then(({job,reference,later})=>{
        if (job.instance_id!==site.instance) throw new JobError(409,'');
        return {jobs:[{...job,local_link:{reference,later}}],pending:[],next:null};
      }) : await client.list(path[path.length - 1]);
      if (id !== fetchId || client.signal.aborted) return;
      setPending(props.submitRemote ? [] : page.pending || []);
      apply(page.jobs);
      if (focus && !quiet) setInspect(page.jobs[0].execution_id);
      if (path !== cursors()) {
        setCursors(path);
        body?.scrollTo({ top: 0 });
      }
      const at = Date.now();
      setNow(at);
      setChecked(at);
      setNext(page.next);
      setError('');
      if (!props.desktop && !quiet && !focus) {
        const list = await client.targets();
        if (id === fetchId && !client.signal.aborted) {
          const allowed = list.filter(supportedForm);
          if (JSON.stringify(allowed) !== JSON.stringify(targets())) {
            if (formTool()) {
              setFormTool('');
              setError('可用工具已变化，请重新选择');
            }
            setTargets(allowed);
          }
        }
      }
    } catch (e) {
      if (id !== fetchId || client.signal.aborted) return;
      setError(problem(e));
      setItems([]);
      setPending([]);
      setConfirm();
      setTargets([]);
      setFormTool('');
    } finally {
      if (id === fetchId) setLoading(false);
    }
  }
  createEffect(
    on(
      () => [props.active, identity()] as const,
      ([active]) => {
        setChecked(0);
        if (!active) return;
        const resync = () => {
          setChecked(0);
          if (!document.hidden && !files()) void reload(cursors(), true);
        };
        document.addEventListener('visibilitychange',resync);
        onCleanup(()=>document.removeEventListener('visibilitychange',resync));
        void reload();
        const handle = window.setInterval(() => {
          setNow(Date.now());
          if (
            !document.hidden &&
            !loading() &&
            !files() &&
            !confirm() &&
            items().some((r) => !terminal(r) || r.publication_state === 'pending')
          )
            void reload(cursors(), true);
        }, 3000);
        onCleanup(() => window.clearInterval(handle));
      }
    )
  );
  async function send(task: { request_id: string }) {
    setBusy(true);
    setError('');
    try {
      const row = await client.submit(task);
      setFormTool('');
      setInspect(row.execution_id);
      await reload([0]);
    } catch (e) {
      if (!client.signal.aborted) {
        if (e instanceof JobError && e.preflightRefused) throw e;
        if (e instanceof JobError && [400, 401, 403, 404, 409, 413, 422, 429, 507].includes(e.status))
          setError(e.message);
        else {
          setUnknown(task.request_id);
          setFormTool('');
        }
      }
    } finally {
      setBusy(false);
    }
  }
  const located = (key: string) =>
    items().some(
      (r) =>
        r.request_id === key &&
        pending().some((p) => p.request_id === key && p.request_digest === r.request_digest)
    );
  async function check(key: string) {
    setBusy(true);
    try {
      const row = await client.request(key, !props.submitRemote);
      const prior = pending().find((p) => p.request_id === key);
      if (prior && prior.request_digest !== row.request_digest)
        throw new JobError(409, 'idempotency_conflict');
      apply([row], true);
      setPending((list) => list.filter((p) => p.request_id !== key));
      setInspect(row.execution_id);
      setError('');
    } catch (e) {
      setError(problem(e));
    } finally {
      setBusy(false);
    }
  }
  async function stop(row: Job) {
    setBusy(true);
    try {
      await client.cancel(row);
      await reload();
    } catch (e) {
      await reload();
      setError(problem(e));
    } finally {
      setBusy(false);
      setConfirm();
    }
  }
  const returnFromFiles = () => {
    setFiles();
    if (desktop && !props.submitRemote) window.dispatchEvent(new Event('tcode:local-refresh'));
    setIdentity((n) => n + 1);
  };

  return (
    <Show
      when={!files()}
      fallback={
        <SiteFiles
          workspace={workspace}
          fromJob
          result={files()?.ref}
          desktop={desktop}
          sites={[site]}
          leave={returnFromFiles}
        />
      }
    >
      <header class="compute-header">
        <div class="compute-title">
          <b>{site.label}</b>
          <small title={site.origin}>
            {site.account} · {site.tenant} · {new URL(site.origin).host}
          </small>
        </div>
        <button
          type="button"
          class="compute-icon"
          aria-label="刷新任务"
          title="刷新任务"
          disabled={busy() || loading()}
          onClick={() => void reload()}
        >
          <StudioGlyph name="refresh" size={16} />
        </button>
        <Show when={!formTool() && targets().length}>
          <button
            type="button"
            class="compute-main"
            disabled={busy() || !!unknown()}
            onClick={() => {
              setInspect('');
              setConfirm();
              setFormTool(targets()[0].target_id);
            }}
          >
            <StudioGlyph name="new" size={14} />
            新建计算
          </button>
        </Show>
      </header>
      <div class="compute-body tcode-scrollbar" ref={body}>
        <Show when={error()}>
          <p class="compute-warning" role="alert">
            {error()}
          </p>
        </Show>
        <For each={Array.from(new Set([unknown(), ...pending().map((p) => p.request_id)].filter(Boolean)))}>
          {(key) => (
            <div class="compute-line compute-warning" role="status">
              <span title={key}>
                {located(key) ? '任务已找到，待关联本机' : '提交结果待确认'} · {key.slice(-8)}
              </span>
              <button type="button" class="bench-action" disabled={busy()} onClick={() => void check(key)}>
                {located(key) ? '关联任务' : '找回任务'}
              </button>
            </div>
          )}
        </For>
        <Show when={formTool() && targets().length}>
          <NewTask
            site={site}
            desktop={desktop}
            workspace={workspace}
            remote={!!props.submitRemote}
            targets={targets()}
            tool={formTool()}
            choose={setFormTool}
            busy={busy()}
            cancel={() => {
              setFormTool('');
              setError('');
            }}
            send={send}
            showFiles={() => setFiles({})}
          />
        </Show>
        <Show when={!items().length && !error() && !formTool() && !unknown() && !pending().length}>
          <div class="compute-empty">
            <StudioGlyph name="jobs" size={26} />
            <strong>{loading() ? '正在读取任务…' : '还没有计算任务'}</strong>
            <Show when={!loading()}>
              <small>
                {props.desktop ? (props.submitRemote ? '在本站会话中发起的计算会显示在这里。' : '打开对应服务器的会话发起计算。') : targets().length ? '在此站点提交的计算和结果会显示在这里。' : '当前账号暂无可用的计算工具。'}
              </small>
            </Show>
          </div>
        </Show>
        <For each={items()}>
          {(row) => (
            <article class="compute-job">
              <button
                class="compute-summary"
                aria-expanded={inspect() === row.execution_id}
                onClick={() => {
                  setInspect((id) => (id === row.execution_id ? '' : row.execution_id));
                  setConfirm();
                }}
              >
                <span class="compute-title">
                  <strong>{row.target_label}</strong>
                  <small>
                    {date.format(row.accepted_ms)} · {row.source === 'desktop' ? '桌面端发起 · 本机会话' : row.source === 'integration' ? '第三方发起'
                      : row.submitted_via === 'desktop' ? '桌面端发起 · 本站会话' : '站内发起'}
                  </small>
                </span>
                <span class="compute-state" data-state={row.execution_state}>
                  {jobStatus(row)}
                </span>
                <StudioGlyph name="next" size={14} />
              </button>
              <Show when={inspect() === row.execution_id}>
                <div class="compute-details">
                  <Show when={typeof row.result?.sum === 'number'}>
                    <p class="compute-total">
                      总和 <strong>{row.result!.sum}</strong>
                    </p>
                  </Show>
                  <Show when={row.artifact}>
                    <p>
                      已登记 {row.artifact!.count} 个文件，保存在{site.label}。这里仅展示清单，未核验文件内容。
                    </p>
                    <button
                      type="button"
                      class="bench-action"
                      disabled={busy()}
                      onClick={() => setFiles({ ref: row.artifact!.ref })}
                    >
                      查看结果文件
                    </button>
                  </Show>
                  <Show when={row.publication_state === 'published' && row.result_available === false}>
                    <p>结果文件暂不可用，请核对文件和访问权限。</p>
                  </Show>
                  <Show when={phase(row)!=='none'}>
                    <p role="status">{handoffText(phase(row))}</p>
                    <Show when={deadline(row)}>{value=>
                      <small>本次期限 <time dateTime={new Date(value()).toISOString()}>{new Date(value()).toLocaleString('zh-CN',{hour12:false})}</time></small>
                    }</Show>
                  </Show>
                  <Show when={row.local_link && props.returnTo && desktop && !props.submitRemote}>
                    <button type="button" class="bench-action" disabled={busy()} onClick={()=>void goBack(row)}>回到本机会话</button>
                  </Show>
                  <Show when={row.allowed_actions.includes('cancel')}>
                    <Show
                      when={confirm()?.execution_id === row.execution_id}
                      fallback={
                        <button class="bench-action" disabled={busy()} onClick={() => setConfirm(row)}>
                          取消计算
                        </button>
                      }
                    >
                      <div class="compute-line compute-confirm">
                        <span>请求停止这次计算？</span>
                        <button class="bench-action" disabled={busy()} onClick={() => setConfirm()}>
                          保留
                        </button>
                        <button class="compute-stop" disabled={busy()} onClick={() => void stop(row)}>
                          确认取消
                        </button>
                      </div>
                    </Show>
                  </Show>
                  <details class="compute-id">
                    <summary>任务编号</summary>
                    <small>
                      请求号 <code>{row.request_id}</code>
                    </small>
                    <small>
                      执行号 <code>{row.execution_id}</code>
                    </small>
                  </details>
                </div>
              </Show>
            </article>
          )}
        </For>
        <Show when={cursors().length > 1 || next()}>
          <nav class="compute-line" aria-label="计算任务翻页">
            <button
              type="button"
              class="bench-action"
              disabled={busy() || loading() || cursors().length === 1}
              onClick={() => void reload(cursors().slice(0, -1))}
            >
              上一页
            </button>
            <small>第 {cursors().length} 页</small>
            <button
              type="button"
              class="bench-action"
              disabled={busy() || loading() || !next()}
              onClick={() => {
                const offset = next();
                if (offset) void reload([...cursors(), offset]);
              }}
            >
              下一页
            </button>
          </nav>
        </Show>
      </div>
    </Show>
  );
}

function NewTask(props: {
  remote?: boolean;
  site: Location;
  desktop: boolean;
  workspace: string;
  targets: Target[];
  tool: string;
  choose: (id: string) => void;
  busy: boolean;
  cancel: () => void;
  send: (task: { request_id: string }) => Promise<void>;
  showFiles: () => void;
}) {
  const target = createMemo(() => props.targets.find((t) => t.target_id === props.tool));
  const [input, edit] = createSignal('');
  const [error, setError] = createSignal('');
  const [waiting, setWaiting] = createSignal(false);
  const [next, setNext] = createSignal<number | null>(null);
  const [files, setFiles] = createSignal<Entry[]>([]);
  const [listUnavailable, setListUnavailable] = createSignal(false);
  const form = createMemo(() => fileForm(target()));
  const [choices, setChoices] = createSignal<Record<string, string[]>>({});
  const ids = (field: FileField) => choices()[field.pointer] ?? (field.optional ? [] : ['']);
  const byId = (id: string) => files().find((entry) => entry.object_id === id);
  const slots = createMemo(() => form().flatMap(ids));
  const available = createMemo(() => form().filter((field) => !ids(field).length));
  const ready = () => slots().length > 0 && slots().every((id) => id && byId(id));
  const update = (field: FileField, values: string[]) => {
    setChoices((prev) => ({ ...prev, [field.pointer]: values }));
    setError('');
  };
  const needsFile = () => !!target()?.files.length;
  const disabled = () => props.busy || waiting();
  let connection: ReturnType<typeof fileSession> | undefined;
  let disposed = false;
  onCleanup(() => {
    disposed = true;
    connection?.close();
  });

  async function load(offset = 0) {
    const client = connection!;
    setListUnavailable(false);
    setWaiting(true);
    setError('');
    try {
      if (!offset) {
        const { actions } = await client.open();
        if (!actions.includes('read') || !actions.includes('reserve'))
          throw Error('使用此工具需要站点文件的读写权限');
      }
      const page = await client.list(offset);
      if (client.signal.aborted) return;
      const matching = page.entries.filter((entry) => form().some((field) => accepts(field, entry)));
      setFiles((prev) => (offset ? [...prev, ...matching] : matching));
      setNext(page.next);
    } catch (e) {
      if (!client.signal.aborted) {
        // A failed first page isn't an empty list. A later page keeps its original
        // cursor and the existing choices, so 'load more' can retry that page.
        setListUnavailable(offset === 0);
        setError(problem(e));
      }
    } finally {
      if (!client.signal.aborted) setWaiting(false);
    }
  }
  createEffect(
    on(target, (current) => {
      connection?.close();
      connection = undefined;
      setChoices({});
      setFiles([]);
      setListUnavailable(false);
      setNext(null);
      setError('');
      setWaiting(false);
      if (!current?.files.length) return;
      connection = fileSession(props.workspace, props.site, props.desktop);
      void load();
    })
  );

  let retry: { fingerprint: string; request_id: string; origin_ref: string } | undefined;
  async function submit(event: SubmitEvent) {
    event.preventDefault();
    const item = target();
    if (disabled() || !item) return;
    setError('');
    setWaiting(true);
    try {
      const receipts: Record<string, Receipt[]> = {};
      if (needsFile()) {
        if (!ready()) return;
        const client = connection!;
        const seen = new Map<string, Receipt>();
        for (const field of form()) {
          const values = ids(field);
          if (!values.length) continue;
          const selected: Receipt[] = [];
          for (const id of values) {
            const entry = byId(id);
            if (!entry) throw Error('文件已变化，请重新选择');
            const receipt = seen.get(id) ?? (await client.info(entry.ref));
            if (disposed || client.signal.aborted || client !== connection) return;
            if (
              entry.object_id !== receipt.object_id ||
              entry.ref.version !== receipt.ref.version ||
              entry.ref.service_id !== receipt.ref.service_id ||
              entry.ref.space_id !== receipt.ref.space_id
            )
              throw Error('文件版本已变化，请重新选择');
            seen.set(id, receipt);
            selected.push(receipt);
          }
          receipts[field.pointer] = selected;
        }
      }
      const fields = await parameters(item, input(), receipts);
      if (disposed || item !== target()) return;
      const payload = {
        digest_profile: 'jcs-v1',
        target_id: item.target_id,
        target_version: item.target_version,
        contract_digest: item.contract_digest,
        output_contract: item.output.contract,
        ...fields,
      };
      // Keep the same key for an explicit preflight retry with unchanged data.
      const fingerprint = JSON.stringify(payload);
      const { request_id, origin_ref } =
        retry?.fingerprint === fingerprint
          ? retry
          : { request_id: randomId(), origin_ref: 'src-' + randomId() };
      retry = undefined;
      try {
        const body = { request_id, origin_ref, ...payload };
        await props.send(body);
      } catch (e) {
        if (e instanceof JobError && e.preflightRefused) retry = { fingerprint, request_id, origin_ref };
        throw e;
      }
    } catch (e) {
      setError(problem(e));
    } finally {
      setWaiting(false);
    }
  }

  return (
    <form class="compute-form" onSubmit={submit}>
      <label>
        计算工具
        <select
          aria-label="计算工具"
          disabled={disabled()}
          value={props.tool}
          onChange={(e) => props.choose(e.currentTarget.value)}
        >
          <For each={props.targets}>
            {(t) => (
              <option value={t.target_id} selected={props.tool === t.target_id}>
                {t.label}
              </option>
            )}
          </For>
        </select>
      </label>
      <Show
        when={needsFile()}
        fallback={
          <label>
            整数
            <input
              type="text"
              aria-label="整数"
              placeholder="用空格或逗号分隔，例如 12, 15, 8"
              autocomplete="off"
              maxlength={1200}
              disabled={disabled()}
              value={input()}
              onInput={(e) => edit(e.currentTarget.value)}
            />
          </label>
        }
      >
        <div class="compute-fields">
          <For each={form()}>
            {(field) => {
              const options = createMemo(() => files().filter((row) => accepts(field, row)));
              const limit = () => field.alternative?.limit ?? field.limit;
              return (
                <Show when={ids(field).length}>
                  <div class="compute-inputs">
                    <Index each={ids(field)}>
                      {(value, index) => {
                        const label = () => field.label + (index ? ' ' + (index + 1) : '');
                        return (
                          <div class="compute-file-row">
                            <label>
                              {label()}
                              <select
                                aria-label={label()}
                                title={byId(value())?.name}
                                value={value()}
                                disabled={disabled() || listUnavailable()}
                                onChange={(e) => {
                                  const copy = [...ids(field)];
                                  copy[index] = e.currentTarget.value;
                                  update(field, copy);
                                }}
                              >
                                <option value="">
                                  {waiting()
                                    ? '正在读取…'
                                    : !options().length
                                      ? listUnavailable() ? '文件列表未加载' : '暂无匹配文件'
                                      : field.kind === 'directory'
                                        ? '选择目录'
                                        : field.kind === 'file_or_directory' ||
                                            field.alternative?.kind === 'directory'
                                          ? '选择文件或目录'
                                          : '请选择文件'}
                                </option>
                                <For each={options()}>
                                  {(row) => (
                                    <option value={row.object_id} selected={value() === row.object_id}>
                                      {row.name}
                                      {row.ref.kind === 'artifact_bundle' ? ' · 目录' : ''}
                                    </option>
                                  )}
                                </For>
                              </select>
                            </label>
                            <Show when={field.optional || ids(field).length > 1}>
                              <button
                                type="button"
                                class="compute-icon"
                                title="移除选择"
                                aria-label={'移除' + label()}
                                disabled={disabled()}
                                onClick={() =>
                                  update(
                                    field,
                                    ids(field).filter((_, n) => n !== index)
                                  )
                                }
                              >
                                <StudioGlyph name="close" size={15} />
                              </button>
                            </Show>
                          </div>
                        );
                      }}
                    </Index>
                    <Show when={ids(field).length < limit() && slots().length < 64}>
                      <button
                        class="bench-action compute-add-file"
                        type="button"
                        disabled={disabled() || !ids(field).every(Boolean)}
                        onClick={() => update(field, [...ids(field), ''])}
                      >
                        <StudioGlyph name="new" size={14} />
                        再选一个文件
                      </button>
                    </Show>
                  </div>
                </Show>
              );
            }}
          </For>
        </div>
        <div class="compute-line">
          <Show when={available().length && slots().length < 64}>
            <select
              aria-label="添加可选文件"
              class="compute-add-input"
              disabled={disabled() || listUnavailable()}
              onChange={(e) => {
                const item = available().find((f) => f.pointer === e.currentTarget.value);
                e.currentTarget.value = '';
                if (item) update(item, ['']);
              }}
            >
              <option value="">添加可选文件</option>
              <For each={available()}>{(item) => <option value={item.pointer}>{item.label}</option>}</For>
            </select>
          </Show>
          <button type="button" class="bench-action" disabled={disabled()} onClick={props.showFiles}>
            管理文件
          </button>
          <Show when={next()}>
            {(offset) => (
              <button
                type="button"
                class="bench-action"
                disabled={disabled()}
                onClick={() => void load(offset())}
              >
                加载更多文件
              </button>
            )}
          </Show>
        </div>
      </Show>
      <Show when={error()}>
        <div role="alert" class="compute-warning compute-line">
          <span>{error()}</span>
          <Show when={listUnavailable()}>
            <button type="button" class="bench-action" disabled={disabled()} onClick={() => void load()}>
              重新加载文件
            </button>
          </Show>
        </div>
      </Show>
      <Show when={props.desktop && !props.remote && !props.workspace}>
        <small>请先选择本机项目，以便找回任务。</small>
      </Show>
      <div class="compute-line">
        <small>
          {needsFile() && ready() ? '使用本站文件，无需再上传。' : ''}由<bdi>{props.site.label}</bdi>执行{needsFile() ? '，结果保存在本站' : ''}
        </small>
        <button type="button" class="bench-action" disabled={props.busy} onClick={props.cancel}>
          返回
        </button>
        <button
          class="compute-main"
          type="submit"
          disabled={
            disabled() ||
            !target() ||
            (props.desktop && !props.remote && !props.workspace) ||
            (needsFile() ? !ready() : !input().trim())
          }
        >
          {props.busy ? '正在提交…' : '提交计算'}
        </button>
      </div>
    </form>
  );
}
