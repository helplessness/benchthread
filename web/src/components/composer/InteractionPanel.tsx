import { createSignal, createEffect, createMemo, on, Show, For } from 'solid-js';
import { respondPermission } from '../../api/client';
import { sessionStore } from '../../stores/session';
import { composerIdentity, composerKey } from '../../stores/composer';
import { toolDisplayLabel } from '../../utils/userFacingLabels';
import QuestionPager from '../QuestionPager';

/** Permissions remain in the composer; all Questions share the timeline card. */
const reviewLabels = {
  reviewing: '正在自动审批', approved: '自动审批已通过', denied: '自动审批已拒绝',
  timed_out: '自动审批超时', unavailable: '自动审批暂不可用', cancelled: '自动审批已中止',
};

const approvalFields = [
  ['command', '命令'], ['path', '路径'], ['workdir', '工作目录'], ['url', '来源'],
  ['dockerfile', 'Dockerfile'], ['options', '构建参数'],
  ['hosts', '允许访问的来源'], ['packages', '依赖包'],
] as const;

export default function InteractionPanel(props: { mode: 'permissions' | 'questions'; sessionId?: string }) {
  const interactionSession = () => props.sessionId || sessionStore.currentSessionId();
  const runtime = () => sessionStore.getSessionRuntimeState(interactionSession() || '');
  const draftKey = () => composerKey(interactionSession());
  const [interactionErrors, setInteractionErrors] = createSignal<Record<string, string>>({});
  const pendingInteractions = new Set<string>();
  const interactionKey = (requestId: string) => `${draftKey()}:${requestId}`;
  const [showQuestionHistory, setShowQuestionHistory] = createSignal(false);
  const pendingQuestions = createMemo(() => {
    const sessionId = sessionStore.currentSessionId();
    const requests = sessionStore.questionHistory().filter(item => item.session_id === sessionId && item.status === 'pending').slice().reverse().map(item => ({ request_id:item.request_id, session_id:item.session_id, question:item.question }));
    const current = sessionStore.questionRequest();
    if (current && !requests.some(item => item.request_id === current.request_id)) requests.push(current);
    return requests;
  });
  const questionHistoryStatusLabel = (status: string) => ({ pending: '待回答', answered: '已回答', timeout: '已超时', error: '已结束' }[status] || status);
  const currentQuestionHistory = createMemo(() => {
    const sessionId = sessionStore.currentSessionId();
    return sessionId ? sessionStore.questionHistory().filter(item => item.session_id === sessionId && item.status !== 'pending').slice(0, 8) : [];
  });
  const handlePermission = async (response: 'once' | 'always' | 'reject', expectedKey: string) => {
    const request = runtime().permissionRequest;
    const sessionId = interactionSession();
    if (!request || !sessionId) return;
    const key = interactionKey(request.request_id);
    if (key !== expectedKey || pendingInteractions.has(key)) return;
    pendingInteractions.add(key);
    const identity = composerIdentity();

    try {
      await respondPermission(request.request_id, response, sessionId);
      if (composerIdentity() !== identity) return;
      if (sessionStore.getSessionRuntimeState(sessionId).permissionRequest?.request_id === request.request_id) {
        sessionStore.setSessionPermissionRequest(sessionId, null);
        sessionStore.setSessionStatus(sessionId, response === 'reject' ? '权限已拒绝' : '权限已允许');
      }
      setInteractionErrors(previous => ({ ...previous, [key]: '' }));
    } catch (e) {
      console.error('Failed to respond permission:', e);
      setInteractionErrors(previous => ({ ...previous, [key]: e instanceof Error ? e.message : '提交失败，请重试' }));
    } finally {
      pendingInteractions.delete(key);
    }
  };


  createEffect(on(sessionStore.currentSessionId, () => setShowQuestionHistory(false)));
  return (
    <>
        <Show when={props.mode === 'permissions' && runtime().permissionReview}>
          {review => <p role="status" data-desktop-approval-status class="px-1 pb-1 text-xs text-[var(--tcode-text-muted)]">{reviewLabels[review().status]}</p>}
        </Show>
        <Show when={props.mode === 'permissions' && runtime().permissionRequest} keyed>
          {(request) => {
            const key = interactionKey(request.request_id);
            const label = toolDisplayLabel(request.tool_name, request.arguments);
            const report = createMemo(() => {
              const args = request.arguments;
              if (request.tool_name !== 'write' || (args?.site_suggestion !== true && args?.cloud_suggestion !== true) || Object.keys(args).length !== 6)
                return;
              const { filePath, workspace, origin, model, content } = args;
              if (typeof filePath === 'string' && typeof workspace === 'string' && typeof origin === 'string'
                && typeof model === 'string' && typeof content === 'string')
                return { filePath, workspace, origin, model, content, cloud: args.cloud_suggestion === true };
            });
            const fields = () => approvalFields.flatMap(([key, label]) => {
              const value = request.arguments?.[key];
              if (typeof value === 'string' && value) return [{label, value}];
              if (Array.isArray(value) && value.length) return [{label, value: JSON.stringify(value)}];
              return [];
            });
            return (
            <Show when={report()} keyed fallback={
            <div class="permission-request mb-4 rounded-2xl border border-[#f1a02b]/28 bg-[#211a0f] px-4 py-4">
              <div class="permission-request-body" role="region" aria-label="本次工具授权内容" tabIndex={0}>
              <Show when={interactionErrors()[key]}>{error => <p role="alert" class="mb-2 text-sm text-red-300">{error()}</p>}</Show>
              <div class="mb-3 text-sm text-[#ffe1b3]">
                <span class="font-semibold text-[#fff0d5]">允许{label}吗？</span>
              </div>
              <Show when={fields().length > 0}>
                <dl class="mb-2 grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-xs">
                  <For each={fields()}>{field => <><dt class="text-[#ffe1b3]">{field.label}</dt><dd class="min-w-0 whitespace-pre-wrap font-mono text-[#fff0d5]">{field.value}</dd></>}</For>
                </dl>
              </Show>
              <Show when={request.arguments?.site_suggestion}>
                <p class="mb-2 text-sm">站点模型建议在本机新建报告。请核对文件名和正文，批准只对本次写入有效。</p>
              </Show>
              <details open={Boolean(request.arguments?.site_suggestion) || Boolean(request.arguments?.sandbox_escalation) && fields().length === 0}>
                <summary class="cursor-pointer text-sm">查看完整参数 <code>{request.tool_name}</code></summary>
                <pre>{JSON.stringify(request.arguments, null, 2)}</pre>
              </details>
              </div>
              <div class="permission-request-actions flex flex-wrap gap-2">
                <button
                  type="button"
                  class="rounded-full border border-[#38b46a]/28 bg-[#38b46a]/12 px-4 py-2 text-xs font-semibold text-[#9ee6bb]"
                  onClick={() => handlePermission('once', key)}
                >
                  允许一次
                </button>
                <Show when={!request.arguments?.sandbox_escalation && !request.arguments?.site_suggestion && !request.arguments?.cloud_suggestion}><button
                  type="button"
                  class="rounded-full border border-[#38bdf8]/28 bg-[#38bdf8]/12 px-4 py-2 text-xs font-semibold text-[#8ed5ff]"
                  onClick={() => handlePermission('always', key)}
                >
                  始终允许
                </button></Show>
                <button
                  type="button"
                  class="rounded-full border border-[#ff9c96]/28 bg-[#ff9c96]/12 px-4 py-2 text-xs font-semibold text-[#ffcbc7]"
                  onClick={() => handlePermission('reject', key)}
                >
                  拒绝
                </button>
              </div>
            </div>
            }>
              {file => (
                <section class="permission-request site-report" aria-label={file.cloud ? "确认在云端新建报告" : "确认在本机新建报告"}>
                  <div class="site-report-title">
                    <strong>{file.cloud ? '在官方云端' : <>在本机工作区 <bdi>{file.workspace}</bdi></>}新建 <bdi>{file.filePath}</bdi>？</strong>
                    <p>来自 <bdi>{file.model}</bdi><Show when={!file.cloud}> · <bdi>{file.origin}</bdi></Show></p>
                  </div>
                  <pre class="site-report-content" aria-label="将要写入的正文" tabIndex={0}>{file.content}</pre>
                  <Show when={interactionErrors()[key]}>
                    {error => <p role="alert">{error()}</p>}
                  </Show>
                  <div class="site-report-actions">
                    <button type="button" class="btn btn-sm" onClick={() => handlePermission('reject', key)}>拒绝</button>
                    <button type="button" class="btn btn-sm btn-primary" onClick={() => handlePermission('once', key)}>允许写入一次</button>
                  </div>
                </section>
              )}
            </Show>
            );
          }}
        </Show>


      <Show when={props.mode === 'questions' && pendingQuestions().length > 0}>
        <QuestionPager requests={pendingQuestions()}/>
      </Show>
        <Show when={props.mode === 'questions' && currentQuestionHistory().length > 0}>
          <div class="w-full max-w-3xl">
            <button
              type="button"
              aria-expanded={showQuestionHistory()}
              class="rounded-full border border-[#3e484f] px-3 py-1.5 text-xs text-[#bdc8d1] hover:text-[#8ed5ff]"
              onClick={() => setShowQuestionHistory(!showQuestionHistory())}
            >
              {showQuestionHistory() ? '收起已处理的问题' : `已处理的问题 · ${currentQuestionHistory().length}`}
            </button>
            <Show when={showQuestionHistory()}>
              <div class="mt-2 max-h-40 space-y-2 overflow-y-auto">
                <For each={currentQuestionHistory()}>
                  {(item) => (
                    <div class="rounded-2xl border border-[#2a3136] bg-[#0f1418] px-3 py-3 text-xs">
                      <div class="text-[#9faeb7]">{questionHistoryStatusLabel(item.status)}</div>
                      <div class="mt-1 truncate text-[#e6edf3]">{item.question.question}</div>
                      <Show when={item.answer !== undefined && item.answer !== ''}>
                        <div class="mt-1 truncate text-[#8ed5ff]">答：{item.answer}</div>
                      </Show>
                    </div>
                  )}
                </For>
              </div>
            </Show>
          </div>
        </Show>


    </>
  );
}
