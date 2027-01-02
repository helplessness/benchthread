import { renderToString } from 'solid-js/web';
import { expect, it } from 'vitest';
import ResourceList from './ResourceList';
import { GoRecovery } from './GoRecovery';
import SlashCommandMenu from './composer/SlashCommandMenu';
import { accountLabel, GO, subscriptionModelLabel } from '../desktop-app/clientSources';

const names = Array.from({length: 23}, (_, index) => 'model-' + (index + 1));

it('starts on the selected page and keeps the index local to each page', () => {
  const render = (items: string[], selected: string) => renderToString(() =>
    <ResourceList label="模型" each={items} selected={item => item === selected}>
      {(name, index) => <span>{index() + ':' + name}</span>}
    </ResourceList>);
  const middle = render(names, 'model-20');
  expect(middle).toContain('0:model-11');
  expect(middle).toContain('9:model-20');
  expect(middle).not.toContain('model-21');
  expect(render(names, 'model-21')).toContain('2:model-23');
  expect(render(names, 'missing')).toContain('0:model-1');
  expect(render(names.slice(0, 10), '')).not.toContain('模型下一页');
});

it('keeps slash model highlights global on later pages', () => {
  const html = renderToString(() => <SlashCommandMenu title="选择模型" secondary query=""
    items={names.map(id => ({kind:'model', id, label:id, description:''}))}
    index={21} loading={false} error="" onQuery={()=>{}} onHighlight={()=>{}}
    onSelect={()=>{}} onBack={()=>{}} onKeyDown={()=>{}}/>);
  expect(html.match(/role="option"/g)).toHaveLength(3);
  expect(html).toContain('data-command-index="21"');
  expect(html).toContain('model-22');
  expect(html).not.toContain('model-20');
});

it('shows recovery actions without printing workspace or request identifiers', () => {
  const label = accountLabel({id:GO, label:'', plan:'go', tag:'deadbeef', checked_at:0, meters:{}, blocked:''});
  expect(label).toBe('Go 订阅');
  expect(subscriptionModelLabel('site:private/123')).toBe('站点模型');
  expect(subscriptionModelLabel('desktop-abcdef/model')).toBe('model');
  expect(subscriptionModelLabel('opencode-go/kimi')).toBe('OpenCode Go · kimi');
  const pending = names.map((model, index) => ({
    id:String(index).padStart(32, '0'), model, created:1700000000, kind:'chat',
    status:'unverified', http_status:200, recovery:'stream' as const,
  }));
  const html = renderToString(() => <GoRecovery pending={pending} review={async () => {}}/>);
  expect(html).not.toContain(pending[0].id);
  expect(html).toContain('待核对请求下一页');
  expect(html.match(/复制诊断信息/g)).toHaveLength(10);
  expect(html).toContain('隔离中断会话');
});
