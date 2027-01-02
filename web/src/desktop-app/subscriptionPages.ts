import { createMemo, createSignal, type Accessor } from 'solid-js';

export const subscriptionsPerPage = 3;

// Page through the saved snapshot. Navigation must never select a provider
// or refresh a client's account or model list.
export function createSubscriptionPages<T>(entries: Accessor<readonly T[]>) {
  const [requested, move] = createSignal(0);
  const total = () => entries().length;
  const page = createMemo(() => Math.max(0, Math.min(requested(), Math.ceil(total() / subscriptionsPerPage) - 1)));
  const rows = createMemo(() => entries().slice(page() * subscriptionsPerPage, (page() + 1) * subscriptionsPerPage));
  return { page, rows, total, move };
}
