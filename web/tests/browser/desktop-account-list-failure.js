// Exercise the Desktop entry without starting a real backend or reading a profile.
const local = { user_id: 'local-' + 'c'.repeat(32), tenant_id: 'local', name: '本机工作区',
  email: '', role: 'owner', tenant_status: 'active', desktop_default: true };
const unexpected = [];
let state = { status: 503, json: { detail: 'temporary failure' } };
await page.route('**/api/**', async route => {
  const path = new URL(route.request().url()).pathname;
  if (path === '/api/auth/me') return route.fulfill(state);
  if (path.startsWith('/api/auth/')) unexpected.push(path);
  return route.fulfill({json: {sessions: [], workdirs: [], servers: [], agents: [], models: [], tools: []}});
});
await page.goto('http://127.0.0.1:5178/desktop.html', {waitUntil:'domcontentloaded'});
const workspace = page.locator('.studio-shell');
const retry = page.getByRole('button', {name:'重新连接'});
for (const next of [
  {status:401, json:{detail:'expired'}},
  {status:200, json:{user:{user_id:'member', tenant_id:'lab', email:'member@example.test'}}},
  {status:200, json:{user:{...local,tenant_id:'lab'}}},
  {status:200, json:{user:{...local,user_id:'member'}}},
  {status:200, json:{user:{...local,tenant_status:'inactive'}}},
  {status:200, json:{user:local}},
]) {
  await retry.waitFor();
  assert(await workspace.count() === 0);
  assert(await page.locator('input[type=password],.desktop-login').count() === 0);
  state = next;
  await Promise.all([page.waitForResponse('**/api/auth/me'), retry.click()]);
}
await workspace.waitFor({state:'visible'});
await page.locator('.studio-account-menu > summary').click();
await page.getByRole('button',{name:'本机设置'}).click();
await page.getByText('当前系统用户可直接打开此工作区，无需登录。',{exact:true}).waitFor();
assert(await page.locator('input[type=password],.studio-account-logout').count() === 0);
assert(unexpected.length === 0);
