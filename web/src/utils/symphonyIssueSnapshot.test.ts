import { expect, it } from 'vitest';
import { issueListSignature, reconcileOpenIssue } from './symphonyIssueSnapshot';
import type { SymphonyLocalIssue } from '../api/symphony';

it('replaces a stale title, session or job provider without relying on the clock', () => {
  const before = { id: 'one', title: 'first', workspace: { workspace_id: 'lab', session_id: 'a',
    job_ref: { broker: 'tcode-site', job_id: 'job' } } };
  for (const next of [
    { ...before, title: 'second' },
    { ...before, workspace: { ...before.workspace, session_id: 'b' } },
    { ...before, workspace: { ...before.workspace, job_ref: { broker: 'another', job_id: 'job' } } },
  ]) expect(issueListSignature([next])).not.toBe(issueListSignature([before]));
});

it('refreshes cancellation details even when the outer issue is unchanged', () => {
  const issue: SymphonyLocalIssue = {
    id: 'test', state: 'Cancelled', updated_at: 'unchanged',
    workspace: { lifecycle_status: 'running', action_policy: { cancel: { available: true } } },
  };
  const before = issueListSignature([issue]);
  const after = issueListSignature([{
    ...issue,
    workspace: { lifecycle_status: 'cancelled', cancelled_at: 'now', action_policy: { cancel: { available: false } } },
  }]);
  expect(after).not.toBe(before);
  expect(issueListSignature([{ ...issue }])).toBe(before);
  expect(issueListSignature([{ ...issue, workspace: { ...issue.workspace, last_observed_at: 'later' } }])).toBe(before);
});

it('refreshes when a remote acceptance receipt lands without a state change', () => {
  const issue: SymphonyLocalIssue = { id: 'local', state: 'In Progress', updated_at: 'same', workspace: {} };
  expect(issueListSignature([{ ...issue, workspace: { job_ref: { job_id: 'remote-job' } } }])).not.toBe(issueListSignature([issue]));
});

it('does not let a previously loaded list or an older poll dismiss a newly opened task', () => {
  const opened = { id: 'job-7', state: 'Done' };
  expect(reconcileOpenIssue(null, opened, undefined, true)).toBe(opened);
  const old = { id: 'job-7', state: 'In Progress' };
  expect(reconcileOpenIssue(old, opened, old, true)).toBe(opened);
  expect(reconcileOpenIssue(old, null, opened, true)).toBeNull();
});

it('uses the next matching refresh to update or retire details, preserving incomplete and receipt-only views', () => {
  const issue = { id: 'job-8', state: 'In Progress' };
  const next = { id: 'job-8', state: 'Done' };
  expect(reconcileOpenIssue(issue, issue, next, true)).toBe(next);
  expect(reconcileOpenIssue(issue, issue, undefined, false)).toBe(issue);
  expect(reconcileOpenIssue(issue, issue, undefined, true)).toBeNull();
});
