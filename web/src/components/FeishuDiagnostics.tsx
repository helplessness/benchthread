import { For, Show, createMemo, createSignal, onCleanup, onMount } from 'solid-js';

type Check = { name: string; status: 'ok' | 'warn' | 'failed'; detail: string };
type Report = { started_at: number; checks: Check[] };
type Receipt = {
  id: number; received_at: number; channel: string; kind: string; reason: string;
  source: string; session_number?: number; admission?: string; stage: string;
  delivery: string; attempts: number; retry_at: number; delivered_at: number;
};
const kinds: Record<string, string> = {
  ping: '收发测试', task: '文本消息', command: '会话命令', attachment: '附件消息',
};
const reasons: Record<string, string> = {
  unbound: '尚未绑定飞书身份', other_sender: '发送者不是已绑定的用户',
  chat_denied: '会话不在允许范围内', not_mentioned: '群内消息没有 @ 机器人',
  empty: '消息没有可处理的内容', unsupported: '消息格式不支持或文字过长',
  topic: '无法识别话题', session: '会话已删除或不属于当前工作区',
  ping_private: '请在机器人私聊中发送 /ping 测试收发',
  already_delivered: '该消息已由其他实例回复，已跳过重复处理',
};
const stages: Record<string, string> = {
  received: '已接收', pending: '等待提交', submitting: '正在提交', submit_retry: '提交未确认，正在重试',
  submit_failed: '提交失败', attachment_failed: '附件读取失败', denied: '已失去访问权限',
  accepted: '已提交', queued: '排队中', running: '运行中', waiting: '等待确认',
  command: '命令已处理', stopping: '正在停止', stopped: '停止命令已处理',
  completed: '答案已生成', partial: '部分完成', blocked: '任务受阻', cancelled: '已停止',
  execution_failed: '执行失败', failed: '处理失败', ignored: '已忽略',
};
const finalStages = new Set(['completed', 'partial', 'blocked', 'cancelled', 'execution_failed', 'command',
  'stopped', 'failed', 'attachment_failed', 'submit_failed']);
const failures = new Set(['failed', 'denied', 'execution_failed', 'submit_failed', 'attachment_failed', 'blocked']);
const time = (at: number) => new Date(at * 1000).toLocaleTimeString('zh-CN', { hour12: false });
const dateTime = (at: number) => new Date(at * 1000).toLocaleString('zh-CN', { hour12: false });

function delivery(row: Receipt) {
  const what = row.kind === 'ping' ? '测试回复' : finalStages.has(row.stage) ? '回复' : '进度';
  if (row.delivery === 'sent') return what + '已发送';
  if (row.delivery === 'retrying') return what + '发送失败，正在重试';
  if (row.delivery === 'pending') return what + '等待发送';
  if (row.delivery === 'denied') return '无权发送，已停止回传';
  if (row.delivery === 'failed') return '回传失败，请检查网络和权限';
  return '';
}
function headline(row: Receipt) {
  const label = stages[row.stage] || '已收到';
  if (row.reason) return '已忽略';
  if (row.delivery && row.delivery !== 'sent') return label + '，' + delivery(row);
  if (row.delivery === 'sent' && row.kind === 'ping') return '测试回复已发送';
  if (row.delivery === 'sent' && row.stage === 'completed') return '已完成并发送';
  return label;
}

export default function FeishuDiagnostics(props: {
  request: (path: string, method?: string) => Promise<any>;
  dirty: boolean; bound: boolean; listening: boolean;
}) {
  const [report, setReport] = createSignal<Report>();
  const [busy, setBusy] = createSignal(false);
  const [error, setError] = createSignal('');
  const [readError, setReadError] = createSignal(false);
  const [historyRetrying, setHistoryRetrying] = createSignal(false);
  const [rows, setRows] = createSignal<Receipt[]>([]);
  const [all, setAll] = createSignal(false);
  const [expanded, setExpanded] = createSignal<number>();
  const visible = createMemo(() => rows().slice(0, all() ? 20 : 3));
  const probe = createMemo(() => rows().find(item => item.kind === 'ping' && !item.reason
    && item.received_at >= (report()?.started_at ?? Infinity)));
  let alive = true;
  let reading = false;
  async function read() {
    if (reading || !alive) return;
    reading = true;
    try {
      const data = await props.request('/diagnostics');
      if (alive) {
        if (!Array.isArray(data.messages)) throw new Error('消息诊断不可用');
        setHistoryRetrying(data.history_retrying === true);
        setRows(previous => {
          const byId = new Map(previous.map(row => [row.id, row]));
          return data.messages.map((row: Receipt) => {
            const old = byId.get(row.id);
            return old && JSON.stringify(old) === JSON.stringify(row) ? old : row;
          });
        });
        setReadError(false);
      }
    } catch { if (alive) setReadError(true); }
    finally { reading = false; }
  }
  onMount(() => {
    void read();
    const timer = window.setInterval(() => { if (!document.hidden) void read(); }, 4000);
    onCleanup(() => { alive = false; window.clearInterval(timer); });
  });
  async function check() {
    setBusy(true); setError(''); setReport(undefined);
    try {
      const result: Report = await props.request('/check', 'POST');
      if (alive) { setReport(result); void read(); }
    } catch (e) { if (alive) setError(e instanceof Error ? e.message : '自检失败，请重试。'); }
    finally { if (alive) setBusy(false); }
  }
  return <section class="settings-section feishu-diagnostics" aria-labelledby="feishu-check">
    <div class="feishu-section-heading">
      <div><h3 id="feishu-check">连接自检</h3>
        <p>{props.dirty ? '有未保存的配置，请保存或放弃修改后再检查。' : '检查机器人、工作区和监听状态。自检不会主动发送消息。'}</p>
      </div>
      <button class="btn feishu-primary" disabled={busy() || props.dirty} onClick={() => void check()}>
        {busy() ? '正在检查…' : report() ? '重新自检' : '开始自检'}
      </button>
    </div>
    <Show when={error()}><p role="alert" class="feishu-error">{error()}</p></Show>
    <Show when={report()}>{data => <div class="feishu-checks" role="status">
      <p class="settings-muted">检查于 {dateTime(data().started_at)}</p>
      <For each={data().checks}>{item => <div class="feishu-check-row" data-state={item.status}>
        <strong><span aria-hidden="true">{item.status === 'ok' ? '✓' : '!'}</span>{item.name}</strong>
        <span>{item.detail}</span>
      </div>}</For>
      <div class="feishu-check-row" data-state={probe()?.delivery === 'sent' && probe()?.source === 'live' ? 'ok' : 'warn'}>
        <strong><span aria-hidden="true">{probe()?.delivery === 'sent' && probe()?.source === 'live' ? '✓' : '!'}</span>私聊收发</strong>
        <Show when={probe()} fallback={<span>{props.bound && props.listening
          ? <>请在飞书私聊机器人发送 <code>/ping</code>。本页会自动更新，无需调用模型。若未收到，请核对消息订阅和版本发布。</>
          : '启动监听并绑定身份后，私聊发送 /ping 测试收发。'}</span>}>
          {item => <span>{item().source === 'live' ? '已实时收到私聊。' : '已从历史记录补收，实时订阅仍待验证。'}
            {delivery(item()) || '正在处理测试。'}</span>}
        </Show>
      </div>
    </div>}</Show>
    <div class="feishu-recent-heading">
      <h3>消息诊断</h3>
      <Show when={rows().length > 3}><button class="btn" onClick={() => setAll(!all())}>{all() ? '收起' : '查看更多'}</button></Show>
    </div>
    <Show when={readError()}><p role="alert" class="feishu-error">消息记录暂时不可用，稍后会重试。</p></Show>
    <Show when={historyRetrying()}><p role="status" class="feishu-error">部分历史消息补收失败，系统会自动重试。若持续出现，请检查网络和飞书消息读取权限。实时收发可用 <code>/ping</code> 单独验证。</p></Show>
    <Show when={visible().length} fallback={<p class="settings-muted">暂无记录。发送私聊消息后，这里会显示处理和回传进度。</p>}>
      <div class="feishu-receipts">
        <For each={visible()}>{row => <div class="feishu-receipt">
          <button type="button" class="feishu-receipt-summary" aria-expanded={expanded() === row.id}
            onClick={() => setExpanded(expanded() === row.id ? undefined : row.id)}>
            <time title={dateTime(row.received_at)}>{time(row.received_at)}</time>
            <span>{row.channel === 'p2p' ? '私聊' : '群聊'} · {kinds[row.kind] || '消息'}
              {row.session_number ? ' #' + row.session_number : ''}</span>
            <span class="feishu-receipt-result" data-state={failures.has(row.stage) || ['failed','retrying','denied'].includes(row.delivery)
              ? 'failed' : row.reason ? 'muted' : 'normal'}>{headline(row)}</span>
          </button>
          <Show when={expanded() === row.id}>
            <ol class="feishu-trace">
              <li>{dateTime(row.received_at)}　{row.source === 'live' ? '实时收到消息' : '从飞书历史记录补收'}</li>
              <Show when={!row.reason} fallback={<li>{reasons[row.reason] || '未通过接收规则'}</li>}>
                <li>身份和会话范围已核对{row.session_number ? '，会话 #' + row.session_number : ''}</li>
                <Show when={row.admission === 'accepted' && row.stage !== 'accepted'}><li>已提交至 BenchThread</li></Show>
                <li>{row.kind === 'ping' ? '收发测试，未调用模型' : stages[row.stage] || '已接收'}</li>
                <Show when={row.delivery}><li>{delivery(row)}{row.delivered_at ? '　' + time(row.delivered_at) : ''}
                  {row.attempts ? '，累计发送失败 ' + row.attempts + ' 次' : ''}
                  {row.retry_at ? '，重试时间 ' + time(row.retry_at) : ''}</li></Show>
              </Show>
            </ol>
          </Show>
        </div>}</For>
      </div>
      <p class="settings-muted">仅显示当前绑定与工作区最近的处理记录。已发送表示飞书接口已确认，不代表已读。</p>
    </Show>
  </section>;
}
