import { expect, it } from 'vitest';
import { selectedPixels } from './SiteImageSelection';
import { deliveryText, directText, receiptSummary, siteAttachmentError, siteNotice, textConsentKey } from './SiteInference';

type Context = Parameters<typeof textConsentKey>[0];
type View = Parameters<typeof textConsentKey>[1];
const draft = (text: string): Context => ({ text, message: text, request_id: 'request', files: [], allowReports: true });
it('checks the receiving model before approving a side file or a PNG selection', () => {
  const file = (name: string): Context['files'][number] => ({ id:name, path:'/workspace/upload/' + name, name, mode:'path' });
  const png = file('one.PNG'), txt = file('notes.txt');
  expect(siteAttachmentError(['text'], [txt])).toBeUndefined();
  expect(siteAttachmentError(['text'], [png])).toContain('当前模型不支持图片');
  expect(siteAttachmentError(['text','png'], [file('two.jpg')])).toContain('PNG');
  expect(siteAttachmentError(['text','png'], [png, file('two.png')])).toContain('一张');
  expect(siteAttachmentError(['text','png'], [txt, png])).toBeUndefined();
  expect(siteAttachmentError(['text'], Array(5).fill(txt))).toContain('4');
});
const preview = (text: string): View => ({
  approval: { rid: 'unique-per-turn', proof: 'single-use' },
  target: { ref: 'site:first', id: 'chat', version: 'one', name: 'chat', label: 'lab',
    account: 'staff@example.test', tenant: 't', site: 's', origin: 'https://lab.test', recipient: 'lab',
    inputs: ['text'], official: false, tools: true },
  messages: [{ role: 'user', content: text }],
  history: {}, history_count: 0, template: 'a'.repeat(64),
});

it('names the model and distinguishes direct text from individual review and file consent', () => {
  const target = { ...preview('hello').target, official: true, name: 'DeepSeek V4.1 Flash', recipient: 'OpenCode Go' };
  expect(deliveryText(target, true)).toContain('直接发送给 DeepSeek V4.1 Flash');
  expect(deliveryText(target, false)).toContain('发送给 DeepSeek V4.1 Flash 前，都会请你确认');
  for (const direct of [false, true]) {
    expect(deliveryText(target, direct)).toContain('发送文件或图片前，需要单独确认');
    expect(deliveryText(target, direct)).not.toMatch(/OpenCode|https:|@/);
  }
});

it('uses the selected authorized model on Enter while keeping files and changed processors out', () => {
  const v = preview('hi');
  v.target.official = true;
  v.approval.full_access = false;
  const choice = { selected: v.target, epoch: 'now' };
  expect(directText(draft('hi'), v, choice, false)).toBe(false);
  v.target.catalog = { label:'Chat', ref:'approved', product:'chat', version:1, revision:1, payer:'个人', expires_at:123 };
  expect(directText(draft('hi'), v, choice, false)).toBe(true);
  expect(directText(draft('hi'), { ...v, target:{ ...v.target, recipient:'other' } }, choice, false)).toBe(false);
  expect(directText({ ...draft('hi'), files:[{} as Context['files'][number]] }, v, choice, false)).toBe(false);
});

it('only the fresh user text varies and the preference holds no message or proof', () => {
  const key = textConsentKey(draft('private-one'), preview('private-one'), 'epoch');
  expect(key).toBeTruthy();
  expect(key).not.toContain('private-one');
  expect(key).not.toContain('single-use');
  expect(textConsentKey(draft('private-two'), preview('private-two'), 'epoch')).toBe(key);
});

it('never skips review of a different receiver, operation, epoch, or template', () => {
  const draft1 = draft('hello');
  const view = preview('hello');
  const key = textConsentKey(draft1, view, 'epoch');
  for (const target of [{ ref: 'site:another' }, { account: 'other' }, { recipient: 'lab-2' },
    { origin: 'https://new.test' }, { site: 's2' }, { tenant: 'other' }, { version: 'two' }, { id: 'other' }]) {
    expect(textConsentKey(draft1, { ...view, target: { ...view.target, ...target } }, 'epoch')).not.toBe(key);
  }
  expect(textConsentKey(draft1, view, 'new-epoch')).not.toBe(key);
  expect(textConsentKey({ ...draft1, allowReports: false }, view, 'epoch')).not.toBe(key);
  expect(textConsentKey(draft1, { ...view, template: 'b'.repeat(64) }, 'epoch')).not.toBe(key);
  expect(textConsentKey(draft1, { ...view, template: '' }, 'epoch')).toBeUndefined();
  expect(textConsentKey(draft1, { ...view, history_count: 1 }, 'epoch')).toBeUndefined();
});

it('files, images, history, tool output or any mismatch require separate review', () => {
  const d = draft('hello'), v = preview('hello');
  const [user] = v.messages;
  expect(textConsentKey({ ...d, files: [{} as Context['files'][number]] }, v, 'epoch')).toBeUndefined();
  expect(textConsentKey({ ...d, message: 'changed' }, v, 'epoch')).toBeUndefined();
  for (const messages of [[{ ...user, image: 'pixels' }], [user, user], [{ ...user, role: 'system' }],
    [{ ...user, role: 'tool' }], [{ ...user, content: 'different' }], []]) {
    expect(textConsentKey(d, { ...v, messages }, 'epoch')).toBeUndefined();
  }
});

it('maps a drag in either direction to the same original pixels, including on a scaled preview', () => {
  const screen = { left: 50, top: 11, width: 90, height: 60 };
  const size = { width: 120, height: 80 };
  const first = { x: 57.5, y: 26 }, last = { x: 80.75, y: 46.25 };
  const wanted = { x: 10, y: 20, width: 31, height: 27 };
  expect(selectedPixels(first, last, screen, size)).toEqual(wanted);
  expect(selectedPixels(last, first, screen, size)).toEqual(wanted);
});

it('clips an out-of-bounds selection and never enlarges a click to a whole image', () => {
  const screen = { left: 50, top: 10, width: 60, height: 40 };
  const size = { width: 120, height: 80 };
  const click = { x: 55, y: 20 };
  expect(selectedPixels(click, click, screen, size)).toEqual({ x: 10, y: 20, width: 0, height: 0 });
  expect(selectedPixels(click, { x: -1, y: 88 }, screen, size)).toEqual({ x: 0, y: 20, width: 10, height: 60 });
});

it('separates a successful remote inference from a failed local step and preserves uncertainty', () => {
  expect(receiptSummary({ status: 'failed', reason_code: 'unavailable', remote_status: 'completed' }))
    .toBe('站点已完成推理，本机未完成本轮操作。不会自动重发。');
  expect(receiptSummary({ status: 'failed', reason_code: 'write_failed', remote_status: 'completed' }))
    .toBe('站点已生成建议，本机写入失败。');
  expect(receiptSummary({ status: 'unknown', remote_status: 'completed' }))
    .toBe('站点已完成推理，本机结果待核实。请勿重复提交。');
  expect(receiptSummary({ status: 'completed', remote_status: 'completed' })).toBe('已完成');
  expect(receiptSummary({ status: 'refused', remote_status: 'completed' })).toContain('本机已拒绝');
  expect(receiptSummary({ status: 'failed', remote_error: 'unavailable' })).not.toContain('站点已完成');
});

it('full access follows the selected recipient and applies to newly typed text alone', () => {
  const v = preview('plain'), d = draft('plain');
  const choice = { selected: v.target, epoch: 'current' };
  v.approval.full_access = true;
  expect(directText(d, v, choice, true)).toBe(true);
  expect(directText(d, v, choice, false)).toBe(false);
  expect(directText(d, { ...v, approval: { ...v.approval, full_access: false } }, choice, true)).toBe(false);
  expect(directText(d, { ...v, target: { ...v.target, account: 'different' } }, choice, true)).toBe(false);
  expect(directText({ ...d, files: [{} as Context['files'][number]] }, v, choice, true)).toBe(false);
  expect(directText(d, { ...v, messages: [...v.messages, v.messages[0]] }, choice, true)).toBe(false);
  expect(directText({ ...d, message: 'with implicit context' }, v, choice, true)).toBe(false);
  v.approval.full_access = false;
  const grant = { key: textConsentKey(d, v, choice.epoch)!, reports: true };
  expect(directText(d, v, choice, false)).toBe(false);
  expect(directText(d, v, choice, false, grant)).toBe(true);
  expect(directText(d, v, { ...choice, epoch: 'new' }, false, grant)).toBe(false);
});

it('offers a single relevant next action while disconnected and never treats a changed identity as offline', () => {
  const state = (status: Parameters<typeof siteNotice>[1]) => siteNotice('实验室', status, undefined, true, false);
  expect(state('reauth')).toEqual({ message: '实验室 需要登录', action: '登录' });
  expect(state('review').action).toBe('管理连接');
  expect(state('offline')).toEqual({ message: '实验室 暂时离线', action: '重试' });
  const group = { site: 's', label: '实验室', origin: 'https://lab.test', models: [], error: 'unavailable' };
  expect(siteNotice('实验室', 'online', group, true, false)).toEqual({ message: '实验室 · 模型暂不可用', action: '重试' });
  expect(siteNotice('实验室', 'reauth', group, true, false)).toEqual(state('reauth'));
  expect(siteNotice('实验室', 'offline', group, true, false)).toEqual(state('offline'));
  expect(siteNotice('实验室', 'online', { ...group, error: 'authorization_revoked' }, true, false).message).toContain('未授权');
  expect(state('authorizing').message).not.toContain('浏览器');
  expect(state('authorizing').action).toBe('取消登录');
  expect(siteNotice('实验室', 'reauth', undefined, true, true).action).toBe('取消登录');
  expect(state('checking').action).toBe('');
  expect(state(undefined).action).toBe('管理连接');
  expect(siteNotice('实验室', 'online', { site: 's', label: '实验室', origin: 'https://lab.test',
    models: [preview('msg').target] }, true, false).action).toBe('选择模型');
});
