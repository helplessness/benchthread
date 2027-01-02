import { renderToString } from 'solid-js/web';
import { expect, it } from 'vitest';
import MobileDirectory from './MobileDirectory';

it('keeps the one-time code visible and the support reference collapsed', () => {
  const operation = '11111111-1111-4111-8111-111111111111';
  const html = renderToString(() => <MobileDirectory
    state={{ routeMode:'official', enabled:false, devices:[], addresses:[], official:{
      issuer:'https://issuer.test', code:'1234 5678 1234 5678', state:'pending', operation,
      ready:false, verified:false, canRotate:false,
    } }}
    disabled={false} onChange={() => {}} onBusy={() => {}} onEdit={() => {}}
  />);
  const visible = html.replace(/<details[^>]*>[\s\S]*?<\/details>/g, '');
  expect(html).toContain('帮助与支持');
  expect(html).toContain(operation);
  expect(html).not.toMatch(/<details[^>]*\bopen/);
  expect(visible).not.toContain(operation);
  expect(visible).toContain('1234 5678 1234 5678');
  expect(visible).toContain('核对并激活');
  expect(visible).toContain('解除托管入口');
});
