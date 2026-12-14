import { execFileSync } from 'node:child_process';
import path from 'node:path';
import { beforeAll, describe, expect, it } from 'vitest';
import { HttpAgent } from '@ag-ui/client';
import {
  EventType,
  type BaseEvent,
  type RunAgentInput,
} from '@ag-ui/core';
import { EventSchemas, RunAgentInputSchema } from '@ag-ui/core/schemas';

const repoRoot = path.resolve(process.cwd(), '..');

function mappedProtocolExamples(): Record<string, unknown> {
  const program = [
    'import json',
    'from tcode_agent.protocol.v2 import protocol_event_examples, parse_runtime_event',
    'from tcode_agent.agui.mapper import runtime_event_to_agui',
    'print(json.dumps({k: runtime_event_to_agui(parse_runtime_event(v)) for k, v in protocol_event_examples().items()}))',
  ].join(';');
  return JSON.parse(execFileSync('python', ['-c', program], {
    cwd: repoRoot,
    encoding: 'utf8',
  }));
}

describe('AG-UI client interoperability', () => {
  let examples: Record<string, unknown>;
  beforeAll(() => { examples = mappedProtocolExamples(); });

  it('validates every TCode v2 mapping with the official event schemas', () => {
    const events = Object.values(examples);
    expect(events.length).toBeGreaterThan(20);
    for (const event of events) expect(EventSchemas.safeParse(event).success).toBe(true);
  });

  it('accepts TCode forwardedProps in the official RunAgentInput schema', () => {
    const input = {
      threadId: 'thread-1',
      runId: 'run-1',
      state: {},
      messages: [{ id: 'user-1', role: 'user', content: '你好' }],
      tools: [],
      context: [],
      forwardedProps: {
        tcode: { workspaceId: 'workspace-1', runtimeId: 'tcode-native' },
      },
    };
    expect(RunAgentInputSchema.safeParse(input).success).toBe(true);
  });

  it('streams TCode protocol examples through the official HttpAgent', async () => {
    const source = ['run.started', 'message.started', 'message.delta', 'message.finished', 'run.finished']
      .map(name => EventSchemas.parse(examples[name]));
    const [started] = source;
    if (started.type !== EventType.RUN_STARTED) throw new Error('Expected a run.started example');
    let submitted: RunAgentInput | null = null;
    const agent = new HttpAgent({
      url: 'http://tcode.local/api/ag-ui/v1/agents/default/run',
      fetch: async (_url, init) => {
        submitted = JSON.parse(String(init.body || '{}'));
        return new Response(
          source.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(''),
          { headers: { 'content-type': 'text/event-stream' } },
        );
      },
    });
    const input: RunAgentInput = {
      threadId: started.threadId,
      runId: started.runId,
      state: {},
      messages: [{ id: 'user-1', role: 'user', content: '测试' }],
      tools: [],
      context: [],
      forwardedProps: {
        tcode: { workspaceId: 'workspace-1', runtimeId: 'opencode', modelId: 'deepseek/deepseek-v4-flash' },
      },
    };
    const received = await new Promise<BaseEvent[]>((resolve, reject) => {
      const values: BaseEvent[] = [];
      agent.run(input).subscribe({
        next: (event) => values.push(event),
        error: reject,
        complete: () => resolve(values),
      });
    });
    expect(received).toEqual(source);
    const posted = submitted as RunAgentInput | null;
    expect(posted?.forwardedProps).toEqual(input.forwardedProps);
  });
});
