import { createEffect, createSignal, onCleanup, Show } from 'solid-js';
import { computeSites, computeClient, handoff, handoffText, jobStatus, terminal, type Job } from '../../api/compute';
import { StudioGlyph } from '../StudioGlyph';

// This is a read-only shortcut into the existing task manager. A lost read
// cannot turn into a submission, a local continuation, or a file download.
export default function SiteJobBar(props: {
  request: string; workspace: string; session: string; open: (request: string) => void;
}) {
  const [job, show] = createSignal<Job>();
  const [checked, setChecked] = createSignal(0);
  const [now, setNow] = createSignal(Date.now());
  const [failed, setFailed] = createSignal(false);
  createEffect(() => {
    const request = props.request, workspace = props.workspace, session = props.session;
    const stop = new AbortController();
    let client: ReturnType<typeof computeClient> | undefined;
    let reading = false, done = false, last = 0;
    show(); setFailed(false); setChecked(0);
    async function read() {
      if (document.hidden || reading || done || stop.signal.aborted) return;
      reading = true;
      try {
        if (!client) {
          const [site] = await computeSites(false, stop.signal);
          if (stop.signal.aborted || !site) return;
          client = computeClient(site, false, workspace, session);
        }
        const row = await client.request(request);
        if (stop.signal.aborted) return;
        if (row.source !== 'site' || row.revision < last) throw Error();
        last = row.revision;
        done = terminal(row);
        show(row); setNow(Date.now()); setChecked(Date.now()); setFailed(false);
      } catch {
        if (!stop.signal.aborted) { setFailed(true); setChecked(0); }
      } finally { reading = false; }
    }
    const resume = () => { if (!done) { setChecked(0); void read(); } };
    const timer = window.setInterval(() => { if (!done) { setNow(Date.now()); void read(); } }, 4000);
    document.addEventListener('visibilitychange', resume);
    onCleanup(() => {
      stop.abort(); client?.close(); clearInterval(timer);
      document.removeEventListener('visibilitychange', resume);
    });
    void read();
  });
  const label = () => handoffText(handoff(job(), { stale: !checked() || now() < checked() || now() - checked() > 9000 }, now()));
  return <button type="button" class="station-job" aria-label="查看本站计算任务" onClick={() => props.open(props.request)}>
    <StudioGlyph name="jobs" size={16}/>
    <Show when={job()} fallback={failed() ? '暂未获取进度，打开任务核对' : '正在读取本站进度…'}>
      {item => <><bdi>{item().target_label}</bdi><strong>{failed() ? '进度待核实' : jobStatus(item())}</strong>
        <Show when={label()}><span>{label()}</span></Show></>}
    </Show>
    <StudioGlyph name="next" size={14}/>
  </button>;
}
