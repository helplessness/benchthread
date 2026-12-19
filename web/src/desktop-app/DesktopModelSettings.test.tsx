import { renderToString } from 'solid-js/web';
import { expect, it } from 'vitest';
import DesktopModelSettings from './DesktopModelSettings';

it('shows an optional decision service without requiring a third model or exposing a key', () => {
  const html = renderToString(() => <DesktopModelSettings onChanged={() => {}} />);
  expect(html).toContain('当前跟随主模型');
  expect(html).toContain('配置 Jev');
  expect(html).toContain('单独允许 Jev 辅助目标模式的 RSI');
  expect(html).toContain('不接收截图或整段对话');
  expect(html).toContain('添加聊天服务');
  expect(html).toContain('添加嵌入服务');
  expect(html).not.toContain('恢复跟随主模型');
  expect(html).not.toContain('模型服务 API Key');
});
