import { expect, it } from 'vitest';
import { computeBalance, priceLabel, resourceReason, resourceSummary, quotaLabel } from './resourceCatalog';

it('projects only known denial codes with a conservative fallback', () => {
  expect(resourceReason('revoked')).toBe('权益已撤销');
  expect(resourceReason('expired')).toBe('权益已到期');
  expect(resourceReason('toString')).toBe('暂不可用');
  expect(resourceReason('future-code')).toBe('暂不可用');
});

it('shows the current payer, available uses, expiry and directory revision without a proof', () => {
  const text = resourceSummary({ref: 'opaque', product: 'test', version: 3, remaining: 7, revision: 9,
    label: '样例', payer: '实验室', expires_at: 1924992000});
  expect(text).toContain('权益归属 · 实验室 · 剩余 7 次');
  expect(text).toContain('到期 · 目录第 9 版');
  expect(text).not.toMatch(/opaque|test|…/);
});

it('keeps a shared percentage separate from model details and legacy counters', () => {
  const item = { ref: 'private-ref', product: 'private-name', label: '模型', version: 1, revision: 9,
    remaining: 78225, expires_at: 1924992000, payer: '个人', tokens: { percent: 42, low: false, settling: true } };
  const label = resourceSummary(item, 'model');
  expect(label).toContain('权益归属 · 个人');
  expect(label).not.toMatch(/private|token|次|78225|目录|预留|%/i);
  expect(quotaLabel({ percent: 42, low:false })).toBe('剩余 42%');
  expect(quotaLabel({ percent: 0, low:true })).toBe('剩余 不足 1%');
  expect(quotaLabel({ percent: 0, low:false })).toBe('剩余 0%');
});

it('distinguishes a shared compute balance from each service price and reservation cap', () => {
  const balance = { percent: 70, low: false, settling: false };
  expect(computeBalance({ balance, remaining: 17 })).toBe('共享额度 · 剩余 70%');
  expect(resourceReason('insufficient_credit')).toBe('可用额度不足');
  expect(resourceReason('credit_review')).toContain('核对');
  expect(priceLabel({ basis: 'execution', cost: 5, ceiling: 7 })).toContain('每次 5 单位，最多预留 7 单位');
  expect(priceLabel({ basis: 'specification', specification: '标准', cost: 3, ceiling: 3 })).toContain('标准 · 每次 3');
  for (const basis of ['quantity', 'cpu_ms', 'gpu_ms'] as const) {
    const price = priceLabel({ basis, unit_size: 20, unit_rate: 3, ceiling: 40 });
    expect(price).toContain('每 20 ' + ({ quantity: '项', cpu_ms: 'CPU 毫秒', gpu_ms: 'GPU 毫秒' })[basis]);
    expect(price).toContain('最多预留 40 单位');
  }
});
