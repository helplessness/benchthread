import { describe, expect, it } from 'vitest';
import { where } from './workbench';
import { orderedSites } from './SessionGroups';
import type { Connection } from './SiteConnections';

describe('workspace groups', () => {
  it('uses the official identity from the installed app and stable ordering', () => {
    const items = [{id:'lab1'}, {id:'official', official:true, alias:'forged'}, {id:'lab2'}] as Connection[];
    expect(where(items[1])).toBe('官方云端');
    expect(orderedSites(items)).toEqual(['official','lab1','lab2']);
    expect(items[0].id).toBe('lab1');
  });
});