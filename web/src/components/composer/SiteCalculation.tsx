import { For, Show, createMemo, createSignal, onCleanup, onMount } from 'solid-js';
import {
  computeClient,
  computeSites,
  JobError,
  parameters,
  type Location,
  type Target,
} from '../../api/compute';
import { fileForm } from '../../api/computeFiles';
import { fileSession, type Receipt, type Ticket } from '../../api/space';
import { fileTargets, host, localPath, suggest } from '../../api/localCompute';
import '../LocalCompute.css';

type Props = {
  session: string;
  workspace: string;
  text: string;
  paths: string[];
  close: () => void;
  accepted: (same: boolean, uncertain: boolean) => void;
};

export default function SiteCalculation(p: Props) {
  const [sites, list] = createSignal<Location[]>([]);
  const [selected, setSite] = createSignal<Location>();
  const [tools, setTools] = createSignal<Target[]>([]);
  const [tickets, ready] = createSignal<Ticket[]>([]);
  const [name, choose] = createSignal('');
  const [mapping, map] = createSignal<Record<string, number>>({});
  const [later, setLater] = createSignal(true);
  const [phase, step] = createSignal<'checking' | 'upload' | 'submit' | 'settled' | 'idle'>('checking');
  const [problem, warn] = createSignal('');
  const controller = new AbortController();
  const { signal } = controller;
  const target = () => tools().find((t) => t.target_id === name());
  const fields = createMemo(() => fileForm(target()).filter((f) => !f.optional));
  const slot = (pointer: string) =>
    mapping()[pointer] ?? (fields().length === 1 && tickets().length === 1 ? 0 : -1);
  const valid = () => {
    const selections = fields().map((f) => slot(f.pointer));
    return (
      !!target() &&
      p.text.trim().length > 0 &&
      p.text.length <= 4000 &&
      !!tickets().length &&
      selections.every((i) => !!tickets()[i]) &&
      new Set(selections).size === tickets().length
    );
  };
  const busy = () => ['upload', 'submit', 'settled'].includes(phase());
  let fs: ReturnType<typeof fileSession> | undefined;
  let jobs: ReturnType<typeof computeClient> | undefined;
  let pinned: Ticket[] = [];
  function release() {
    const active = fs;
    if (active) for (const ticket of pinned) void active.cancel(ticket.ticket).catch(() => {});
    pinned = [];
    fs?.close();
    jobs?.close();
    fs = jobs = undefined;
  }
  function cancel() {
    controller.abort();
    release();
    p.close();
  }
  function pick(id: string) {
    choose(id);
    map({});
  }
  async function prepare(site: Location) {
    release();
    setSite(site);
    ready([]);
    pick('');
    setTools([]);
    warn('');
    step('checking');
    const file = (fs = fileSession(p.workspace, site, true));
    const client = (jobs = computeClient(site, true, p.workspace, p.session));
    try {
      const catalog = fileTargets(await client.targets());
      if (jobs !== client) return;
      if (!catalog.length) throw Error('此站点暂时没有可用的文件计算。');
      const info = await file.open();
      if (jobs !== client) return;
      if (!info.actions.includes('reserve')) throw Error('此账号没有上传权限。');
      for (const path of p.paths) {
        const source = localPath(path);
        const ticket = await file.choose({ action: 'upload', file: source, label: source.split('/').pop()! });
        if (jobs !== client) {
          void file.cancel(ticket.ticket).catch(() => {});
          return;
        }
        pinned.push(ticket);
      }
      setTools(catalog);
      ready([...pinned]);
      pick(suggest(p.text, catalog));
      step('idle');
    } catch (e) {
      if (jobs === client) {
        release();
        step('idle');
        warn(message(e));
      }
    }
  }
  function message(e: unknown) {
    return e instanceof Error && /[\u4e00-\u9fff]/.test(e.message) ? e.message : '暂时无法连接，请重试。';
  }
  // The first connection check can finish after the user opens the picker.
  // A background check of the same single binding changes nothing. Manual
  // account changes invalidate a pinned picker, even if an alias matches.
  let discovery = 0;
  function discover(event?: Event) {
    const pinnedSite = selected();
    if (pinnedSite) {
      const verified = event instanceof CustomEvent && event.detail?.verifiedBinding;
      if (sites().length === 1 && verified && verified === pinnedSite.binding) return;
      return cancel();
    }
    const id = ++discovery;
    list([]);
    warn('');
    step('checking');
    void computeSites(true, signal)
      .then((rows) => {
        if (signal.aborted || id !== discovery) return;
        list(rows);
        step('idle');
        if (rows.length === 1) void prepare(rows[0]);
        if (!rows.length) warn('请先在工作区登录计算站点。');
      })
      .catch((e) => {
        if (!signal.aborted && id === discovery) {
          step('idle');
          warn(message(e));
        }
      });
  }
  onMount(() => {
    window.addEventListener('tcode:site-connections', discover);
    discover();
  });
  onCleanup(() => {
    window.removeEventListener('tcode:site-connections', discover);
    controller.abort();
    release();
  });

  async function send() {
    const client = jobs,
      file = fs,
      item = target(),
      text = p.text,
      follow_up = later();
    if (!file || !client || !item || !valid() || phase() !== 'idle') return;
    const assignment = fields().map((f) => [f.pointer, slot(f.pointer)] as const);
    const request_id = crypto.randomUUID();
    step('upload');
    warn('');
    let submitted = false,
      uploaded = false;
    const current = () => {
      if (signal.aborted || jobs !== client || file.signal.aborted || p.text !== text)
        throw Error('内容已变动，请重新确认。');
    };
    try {
      // Check authorization and the pinned contract before sending the first file byte.
      const available = await client.targets();
      current();
      if (
        !available.some(
          (x) =>
            x.target_id === item.target_id &&
            x.target_version === item.target_version &&
            x.contract_digest === item.contract_digest
        )
      )
        throw Error('计算工具已更新，请重新选择。');
      const receipts: Receipt[] = [];
      for (const ticket of tickets()) {
        current();
        const result = await file.confirm(ticket.ticket);
        current();
        if (result.state !== 'delivered') throw Error('请到站点文件中核对上传结果。');
        uploaded = true;
        const fact = await file.info(result.ref);
        if (fact.size !== ticket.size || fact.ref.version !== result.ref.version)
          throw Error('文件版本已变化。');
        receipts.push(fact);
      }
      const args = await parameters(
        item,
        '',
        Object.fromEntries(assignment.map(([k, i]) => [k, [receipts[i]]]))
      );
      current();
      const task = {
        request_id,
        origin_ref: 'src-' + crypto.randomUUID(),
        digest_profile: 'jcs-v1',
        target_id: item.target_id,
        target_version: item.target_version,
        contract_digest: item.contract_digest,
        output_contract: item.output.contract,
        ...args,
      };
      submitted = true;
      step('submit');
      await client.submit(task, { instruction: text, follow_up });
      if (!signal.aborted) {
        step('settled');
        p.accepted(p.text === text, false);
      }
    } catch (e) {
      if (signal.aborted) return;
      if (
        submitted &&
        !(
          e instanceof JobError &&
          (e.preflightRefused || [400, 401, 403, 404, 409, 413, 422, 429, 507].includes(e.status))
        )
      ) {
        step('settled');
        p.accepted(false, true);
      } else {
        release();
        setTools([]);
        ready([]);
        step('idle');
        warn(message(e) + (uploaded ? ' 已传文件保留在原站点。' : ''));
      }
    }
  }

  return (
    <section class="local-compute review" aria-label="提交站点计算">
      <div class="lc-line">
        <strong>站点计算</strong>
        <Show when={sites().length > 1}>
          <select
            disabled={busy()}
            aria-label="接收站点"
            value={selected()?.binding || ''}
            onChange={(e) => {
              const s = sites().find((t) => t.binding === e.currentTarget.value);
              if (s) void prepare(s);
            }}
          >
            <option value="" disabled>
              选择站点
            </option>
            <For each={sites()}>
              {(s) => (
                <option value={s.binding}>
                  {s.label} · {host(s)}
                </option>
              )}
            </For>
          </select>
        </Show>
        <Show when={tools().length}>
          <select
            disabled={busy()}
            aria-label="计算工具"
            value={name()}
            onChange={(e) => pick(e.currentTarget.value)}
          >
            <option value="" disabled>
              选择工具
            </option>
            <For each={tools()}>{(t) => <option value={t.target_id}>{t.label}</option>}</For>
          </select>
        </Show>
      </div>
      <Show when={selected()}>
        {(s) => (
          <small>
            <bdi>
              {s().label} · {host(s())} · {s().account} / {s().tenant}
            </bdi>
          </small>
        )}
      </Show>
      <Show when={phase() === 'checking'}>
        <small role="status">正在核对工具和文件…</small>
      </Show>
      <Show when={tickets().length && target()}>
        <div class="lc-fields">
          <For each={fields()}>
            {(f) => (
              <label>
                {f.label}
                <select
                  aria-label={f.label}
                  disabled={busy()}
                  value={slot(f.pointer)}
                  onChange={(e) => {
                    const value = Number(e.currentTarget.value);
                    map((v) => ({ ...v, [f.pointer]: value }));
                  }}
                >
                  <option value={-1}>选择附件</option>
                  <For each={tickets()}>{(t, i) => <option value={i()}>{t.label}</option>}</For>
                </select>
              </label>
            )}
          </For>
        </div>
        <small>
          {tickets().length} 个文件 ·{' '}
          {tickets()
            .reduce((n, r) => n + r.size, 0)
            .toLocaleString()}{' '}
          字节。只上传附件，消息留在本机，结果保存在<bdi>{selected()!.label}</bdi>。
        </small>
      </Show>
      <Show when={problem()}>
        <small role="alert">{problem()}</small>
      </Show>
      <div class="lc-line lc-end">
        <Show when={tickets().length && target()}>
          <label class="lc-line">
            <input
              type="checkbox"
              checked={later()}
              disabled={busy()}
              onChange={(e) => setLater(e.currentTarget.checked)}
            />
            取回后继续本机步骤
          </label>
        </Show>
        <small role="status">
          {phase() === 'upload'
            ? '文件尚未传完，请保持电脑运行'
            : phase() === 'submit'
              ? '正在确认服务器接管'
              : !p.text.trim()
                ? '请写下任务要求'
                : p.text.length > 4000
                  ? '请将要求精简至 4,000 字以内'
                  : !!tickets().length && target() && !valid()
                    ? '请给每个用途选好附件'
                    : ''}
        </small>
        <button type="button" disabled={phase() === 'submit'} onClick={cancel}>
          {phase() === 'upload' ? '停止传输' : '取消'}
        </button>
        <Show when={problem()}>
          <button
            type="button"
            onClick={() => {
              const site = selected();
              if (site) void prepare(site);
              else discover();
            }}
          >
            重新核对
          </button>
        </Show>
        <Show when={!problem() && selected()}>
          <button
            type="button"
            class="lc-primary"
            disabled={phase() !== 'idle' || !valid()}
            onClick={() => void send()}
          >
            上传并计算
          </button>
        </Show>
      </div>
    </section>
  );
}
