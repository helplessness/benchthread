import { expect, it, vi } from 'vitest';
import { RuntimeWebSocketAdapter } from './websocketAdapter';
import frames from './turnReplay.fixture.json';
import toolFrames from './toolReplay.fixture.json';
import liveFrames from './realTurn.fixture.json';

// Sanitized Electron traffic from a real DeepSeek turn. The native bridge
// sent streaming text, a model completion and a full message before finish.
it('keeps the answer correct at every replay boundary before the terminal frame', () => {
  const adapter = new RuntimeWebSocketAdapter();
  const expected = 'GS70966-183';
  const content: string[] = [];
  for (const frame of liveFrames) {
    const { projection } = adapter.consume(frame);
    if (frame.type === 'message.delta') content.push(projection!.messages.answer.content!);
    expect(adapter.consume(frame).uiEvent).toBeNull();
  }
  expect(content).toEqual([expected, expected, expected]);
  expect(adapter.projection('demo')?.messages.answer.content).toBe(expected);
});

it('preserves two equal streaming fragments when neither is a full message', () => {
  const adapter = new RuntimeWebSocketAdapter();
  const [start, delta] = liveFrames;
  adapter.consume(start);
  adapter.consume(delta);
  const next = adapter.consume({ ...delta, event_id: 'distinct', sequence: delta.sequence + 1 });
  expect(next.projection?.messages.answer.content).toBe('GS70966-183GS70966-183');
});

// Native v2 loopback session against a streaming local test provider. Captured
// from message.started to run.finished; scoped identifiers and metadata removed.
it('replays a captured turn with an overlapping tail without repeating UI effects', () => {
  const adapter = new RuntimeWebSocketAdapter();
  const stream = [...frames.slice(0, 3), ...frames.slice(1), frames[frames.length - 1]];
  const output = stream.map((row) => adapter.consume(row));
  expect(output[3].uiEvent).toBeNull();
  expect(output[4].uiEvent).toBeNull();
  expect(output.filter((x) => x.uiEvent?.type === 'run_v2_terminal')).toHaveLength(1);
  const projection = adapter.projection('demo')!;
  expect(projection.messages.answer.content).toBe('收到，跨端核对完成。');
  expect(projection.runs.fixture.status).toBe('run.finished');
  expect(projection.needsSnapshot).toBe(false);
});
it('marks a dropped delta and accepts the authorized snapshot after reconnect', () => {
  const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
  try {
    const adapter = new RuntimeWebSocketAdapter();
    adapter.consume(frames[0]);
    expect(adapter.consume(frames[2]).projection?.needsSnapshot).toBe(true);
    const recovered = adapter.consume({
      ...frames[0],
      type: 'messages.snapshot',
      sequence: 25,
      event_id: 'snapshot',
      messages: [{ message_id: 'answer', role: 'assistant', content: '已核对' }],
    });
    expect(recovered.projection?.needsSnapshot).toBe(false);
    expect(recovered.projection?.messages.answer.content).toBe('已核对');
  } finally {
    warn.mockRestore();
  }
});

it('resumes from the last contiguous frame and never commits partial or superseded replay', async () => {
  const requests: Array<Record<string, unknown>> = [];
  let tail = frames.slice(2);
  let status = 1000;
  class Reader {
    onopen?: () => void;
    onmessage?: (event: { data: string }) => void;
    onclose?: (event: { code: number }) => void;
    readyState = 1;
    close() {
      this.readyState = 3;
    }
    constructor() {
      queueMicrotask(() => this.onopen?.());
    }
    send(data: string) {
      requests.push(JSON.parse(data));
      for (const row of tail) this.onmessage?.({ data: JSON.stringify(row) });
      this.close();
      this.onclose?.({ code: status });
    }
  }
  vi.stubGlobal('WebSocket', Reader);
  try {
    const adapter = new RuntimeWebSocketAdapter();
    adapter.consume(frames[0]);
    const resume = () => adapter.recover('ws://test', 'demo', 'lab', () => true);
    expect(await resume()).toBeUndefined();
    expect(adapter.projection('demo')?.lastSequence).toBe(frames[0].sequence);
    tail = frames.slice(1);
    status = 1006;
    expect(await resume()).toBeUndefined();
    status = 1000;
    const stale = resume();
    adapter.consume(frames[1]);
    expect(await stale).toBeUndefined();
    tail = frames.slice(2);
    expect((await resume())?.runs.fixture.status).toBe('run.finished');
    expect(requests[requests.length - 1]).toEqual({
      action: 'replay',
      session_id: 'demo',
      workdir_name: 'lab',
      after_sequence: frames[1].sequence,
      after_event_id: frames[1].event_id,
      stream_id: 'sample',
    });
  } finally {
    vi.unstubAllGlobals();
  }
});

// The desktop edit stream was captured while changing a real scratch file.
// An overlapping replay must not surface the same completed tool twice.
it('retains exactly one completed edit from the captured tool stream', () => {
  const adapter = new RuntimeWebSocketAdapter();
  for (const frame of toolFrames) adapter.consume(frame);
  const projection = adapter.projection('demo-edit')!;
  expect(Object.keys(projection.tools)).toEqual(['edit-call']);
  expect(projection.tools['edit-call']).toMatchObject({
    state: 'completed',
    result: 'File edited successfully',
  });
  for (const duplicate of toolFrames.slice(-2)) {
    expect(adapter.consume(duplicate).uiEvent).toBeNull();
  }
  expect(adapter.projection('demo-edit')).toBe(projection);
});
