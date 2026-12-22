import { renderToString } from 'solid-js/web';
import { expect, it, vi } from 'vitest';
import type { TurnModelCall } from '../api/sessions';
import { ModelCallList } from './ModelCallDetails';

vi.mock('../stores/session', () => ({ sessionStore: {} }));
vi.mock('../api/sessions', () => ({}));

const base: TurnModelCall = {
  status: 'completed', requested_model: 'alias', reported_model: 'actual',
  first_response_ms: 60, elapsed_ms: 1300, retry_count: 0, http_requests: 1,
  error_type: null, provider: 'OpenAIProvider',
};

it('keeps independent calls separate and distinguishes actual retries, requested models and missing data', () => {
  const html = renderToString(() => <ModelCallList running={false} calls={[
    base, { ...base, retry_count: 2, first_response_ms: 402, reported_model: null },
    { ...base, status: 'failed', error_type: 'CancelledError', first_response_ms: null, retry_count: null },
  ]}/>);
  for (const text of ['actual', 'alias', '请求模型', '60 ms', '1.30 s', '402 ms', '0 次', '2 次', '已取消', '未知']) {
    expect(html).toContain(text);
  }
  expect(html).not.toContain('3.90 s');
});

it('does not present a stale request or absent legacy record as a running call or zero retries', () => {
  expect(renderToString(() => <ModelCallList running={false} calls={[]}/>)).toContain('未知');
  expect(renderToString(() => <ModelCallList running={false} calls={[{ ...base, status: 'requested' }]}/>))
    .toContain('未记录结束状态');
});
