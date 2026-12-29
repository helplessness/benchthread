import { afterEach, describe, expect, it, vi } from 'vitest';
import { ontologyQualifierFilters, ontologySources } from './ontology';

describe('workspace source policy', () => {
  afterEach(() => vi.unstubAllGlobals());

  it('binds the exact workspace and version, and never retries a conflicting write', async () => {
    const previous = { public: false, private: true, version: 0 };
    const request = vi.fn()
      .mockResolvedValueOnce(Response.json(previous))
      .mockResolvedValueOnce(Response.json({ detail: '请核对后重试' }, { status: 409 }));
    vi.stubGlobal('fetch', request);
    expect(await ontologySources('a/b')).toEqual(previous);
    await expect(ontologySources('a/b', { previous, key: 'private', enabled: false })).rejects.toThrow('请核对');
    expect(request).toHaveBeenCalledTimes(2);
    expect(request.mock.calls[1][0]).toBe('/api/ontology/source-policy?workspace_id=a%2Fb');
    expect(JSON.parse(request.mock.calls[1][1].body)).toEqual({ public: false, private: false, expected_version: 0 });
    expect(previous.private).toBe(true);
  });

  it('does not interpret an incomplete response as permission to enable either source', async () => {
    vi.stubGlobal('fetch', vi.fn().mockResolvedValue(Response.json({ private: true })));
    await expect(ontologySources('demo')).rejects.toThrow('无法核对');
  });
});

describe('ontology condition values', () => {
  it('keeps numeric, boolean, text and quoted numeric values distinct', () => {
    expect(ontologyQualifierFilters([
      {key:'pH',value:'7'}, {key:'temperature',value:'37 °C'},
      {key:'verified',value:'true'}, {key:'numeric_text',value:'"7"'}, {key:'',value:''},
    ])).toEqual({pH:7,temperature:'37 °C',verified:true,numeric_text:'7'});
  });
  it('rejects incomplete, duplicate and non-scalar conditions', () => {
    expect(()=>ontologyQualifierFilters([{key:'pH',value:''}])).toThrow('名称和值');
    expect(()=>ontologyQualifierFilters([{key:'pH',value:'7'},{key:'pH',value:'8'}])).toThrow('重复');
    for (const value of ['null', '[]', '{}', '1e999']) {
      expect(()=>ontologyQualifierFilters([{key:'pH',value}])).toThrow('条件值');
    }
  });
});
