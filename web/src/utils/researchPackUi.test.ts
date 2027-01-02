import { describe, expect, it } from 'vitest';

import {
  localDateTimeToIso,
  packContentRows,
  selectedPackLabel,
  researchPackAssetGeneration,
  researchPackAssetParents,
  researchPackConflictState,
  researchPackPeriodBounds,
  researchPackPreviewMetrics,
} from './researchPackUi';

describe('research pack UI helpers', () => {
  it('distinguishes only identically named selections, including earlier sessions without a timestamp', () => {
    const a = { title: '复核', imported_at: '2026-12-01T10:00:00Z' };
    const b = { title: '复核', imported_at: '2026-12-01T12:00:00Z' };
    const old = { title: '复核' };
    expect(selectedPackLabel(a, [a])).toBe('复核');
    expect(selectedPackLabel(a, [a, b])).toContain('导入于');
    expect(selectedPackLabel(a, [a, b])).not.toBe(selectedPackLabel(b, [a, b]));
    expect(selectedPackLabel(old, [a, old])).toContain('第 2 份');
  });
  it('builds stable UTC period bounds for presets', () => {
    const bounds = researchPackPeriodBounds('30', new Date('2026-07-22T12:00:00.000Z'));
    expect(bounds).toEqual({
      startedAt: '2026-06-22T12:00:00.000Z',
      endedAt: '2026-07-22T12:00:00.000Z',
    });
    expect(localDateTimeToIso('2026-07-22T20:00')).toMatch(/^2026-07-22T/);
  });

  it('maps preview fields to the user-visible summary', () => {
    const metrics = researchPackPreviewMetrics({
      counts: { researches: 2, experience_items: 8, experiments: 3, findings: 1, artifacts: 3, evidence_records: 4 },
      routing_counts: { unassigned: 2 },
      durability_counts: { supporting: 5 },
      exclusions: { transient_activities: 7, raw_sessions: 10 },
      issues: [{ severity: 'error' }, { severity: 'warning' }],
      scope: { mode: 'workspace_period', source_research_ids: ['a', 'b'], started_at: '', ended_at: '' },
    } as any);
    expect(metrics).toEqual({
      researches: 2,
      experiences: 8,
      experiments: 3,
      findings: 1,
      unassigned: 2,
      artifacts: 3,
      evidence: 4,
      supporting: 5,
      transientExcluded: 7,
      privacyExcluded: 17,
      blockers: 1,
    });
  });

  it('shows identifiable records without empty counters or internal field names', () => {
    expect(packContentRows({events:6, findings:1, evidence_records:1, unknown:9, papers:0, experiments:3}))
      .toEqual([['来源实验',3],['研究结论',1],['证据',1],['来源事件',6]]);
    expect(packContentRows({})).toEqual([]);
  });

  it('reads lineage and conflict state without creating local projects', () => {
    const asset = {
      lineage: { generation: 3, parent_pack_ids: ['pack-2', 'pack-2'] },
      summary: { conflict_gate: { continuation_blocked: true, open_conflict_ids: ['c-1'] } },
    } as any;
    expect(researchPackAssetGeneration(asset)).toBe(3);
    expect(researchPackAssetParents(asset)).toEqual(['pack-2']);
    expect(researchPackConflictState(asset)).toEqual({
      blocked: true,
      count: 1,
      label: '待处理冲突 1',
    });
  });
});
