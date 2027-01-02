import { renderToString } from 'solid-js/web';
import { expect, it } from 'vitest';
import { allowanceNotice, meterSummary, quotaText, remaining, type SourceGrant } from './clientSources';
import { canChooseModel, currentGrant, pauseReason, rememberSubscriptions, subscriptionUsage } from './subscriptionSnapshot';
import SubscriptionUsage from './SubscriptionUsage';
import DesktopModelSettings, { ModelServiceEditor } from './DesktopModelSettings';

it('shows an optional decision service without requiring a third model or exposing a key', () => {
  const loading = renderToString(() => <DesktopModelSettings panel="services" onChanged={() => {}} />);
  expect(loading).toContain('正在加载模型服务');
  expect(loading).not.toContain('添加聊天服务');
  const html = renderToString(() => <ModelServiceEditor panel="services" initial={{services:[]}} onChanged={() => {}} />);
  expect(html).toContain('当前跟随主模型');
  expect(html).toContain('配置 Jev');
  expect(html).toContain('单独允许 Jev 辅助目标模式的 RSI');
  expect(html).toContain('不接收截图或整段对话');
  expect(html).toContain('添加聊天服务');
  expect(html).toContain('添加嵌入服务');
  expect(html).not.toContain('恢复跟随主模型');
  expect(html).not.toContain('模型服务 API Key');
});

it('keeps manual providers locked until an explicit switch and hides the source identifier', () => {
  const state = {selected:'opencode-go',clients:[],grants:{},revision:'internal-revision'};
  const html=renderToString(()=><ModelServiceEditor panel="services" initial={{subscriptions:state}} onChanged={()=>{}}/>);
  expect(html).toContain('管理模型来源');
  expect(html).not.toContain('添加聊天服务');
  expect(html).not.toContain('internal-revision');
  expect(html).not.toContain('opencode-go');
});

it('shows the nearest allowance, available models and stale limits without exposing account tokens', () => {
  const make = (percent:number, checked_at:number): SourceGrant => ({
    id:'opencode-go', model:'chosen', plan:'Go', label:'a•••@example.test', tag:'hidden-tag',
    checked_at, protection:'confirmation', blocked:'', vision:true, tools:true,
    meters:{weekly:{percent,resetsAt:'2033-01-01T00:00:00Z'},rolling:{percent:18,resetsAt:'2032-01-01T00:00:00Z'}},
    choices:[{id:'chosen',vision:true},{id:'small',vision:false}],
  });
  const grant = make(81,100);
  grant.audit = {verified:1, reported_charge:0, sending:0, retired:0, pending:[], allowance:0.00000812,
    models:[{kind:'embedding', model:'vectors-qa', verified:1, tokens:82, allowance:0.00000812}]};
  const state = {selected:grant.id,clients:[],grants:{[grant.id]:grant},revision:'internal-revision'};
  expect(meterSummary(grant)[0]).toMatchObject({value:19,label:'本周'});
  expect(pauseReason(make(100,101))).toBe('额度已用完');
  expect(pauseReason(make(99.999,101))).toBe('');
  expect(quotaText(remaining(99.99))).toBe('< 0.1%');
  expect(quotaText(remaining(0.01))).toBe('> 99.9%');
  expect(quotaText(remaining(100))).toBe('0%');
  expect(quotaText(remaining(0))).toBe('100%');
  const removed = {...grant, blocked:'model removed', unavailable:true};
  expect(canChooseModel(removed)).toBe(true);
  expect(canChooseModel({...removed,expires:1},1001)).toBe(false);
  expect(canChooseModel({...removed,meters:make(100,101).meters})).toBe(false);
  expect(allowanceNotice(make(100,101))).toContain('本周');
  expect(pauseReason({...grant,expires:1},1001)).toBe('授权已过期');
  const html = renderToString(()=><ModelServiceEditor panel="sources" initial={{subscriptions:state}} onChanged={()=>{}}/>);
  expect(html).toContain('切换任务模型');
  expect(html).toContain('small');
  expect(html).toContain('19%');
  expect(html).toContain('vectors-qa');
  expect(html).toContain('$0.00000812');
  expect(html).toContain('余额扣费');
  expect(html).not.toContain('hidden-tag');
  rememberSubscriptions(state);
  const earlier = {...state,grants:{[grant.id]:make(12,90)}};
  expect(rememberSubscriptions(earlier).grants[grant.id]?.checked_at).toBe(100);
  expect(rememberSubscriptions({...earlier,revision:'changed'}).grants[grant.id]?.checked_at).toBe(90);
  rememberSubscriptions({...state,selected:'paused',grants:{}});
});

it('lists only bound subscriptions, keeps the active source visible and clears revoked readings', () => {
  const grant = (id:string, local = false):SourceGrant => ({
    id, label:'masked', tag:'private-tag', plan:'test', protection:local ? 'local' : 'client',
    model:'example', blocked:'', checked_at:100, vision:false, meters:{},
  });
  const state = {
    selected:'opencode-go', revision:'first', clients:[],
    grants:{claude:grant('claude'), 'local-ollama':grant('local-ollama', true),
      gemini:grant('gemini'), cursor:grant('cursor'), missing:undefined,
      'opencode-go':{...grant('opencode-go'),protection:'budget' as const,
        meters:{weekly:{percent:25,resetsAt:'2031-01-01T00:00:00Z'}}}},
  };
  const render = () => renderToString(()=><SubscriptionUsage ready={()=>{}} onManage={()=>{}}/>);
  try {
    rememberSubscriptions(state);
    expect(subscriptionUsage()?.accounts.map(item=>item.id)).toEqual(['opencode-go','claude','gemini','cursor']);
    const html = render();
    expect(html.match(/class="bt-usage-toggle"/g)).toHaveLength(3);
    expect(html).toContain('订阅额度下一页');
    expect(html).toContain('订阅额度上一页');
    expect(html).not.toContain('data-source="cursor"');
    expect(html).toContain('本周剩余 75%');
    expect(html).not.toContain('private-tag');
    expect(html).not.toContain('masked');
    expect(html).not.toContain('local-ollama');
    expect(currentGrant()?.id).toBe('opencode-go');
    rememberSubscriptions({...state,selected:'paused',revision:'second',grants:{claude:grant('claude')}});
    expect(currentGrant()).toBeUndefined();
    expect(render()).not.toContain('75%');
    expect(render()).not.toContain('订阅额度分页');
  } finally {
    rememberSubscriptions({...state,selected:'paused',revision:'end',grants:{}});
  }
  expect(render()).not.toContain('bt-usage-toggle');
});
