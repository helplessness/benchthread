import { describe, expect, it } from 'vitest';
import { parseViewUpdate, validChoices, validInteraction } from './visualize';
import { htmlPageDocument } from './htmlPage';

describe('Visualize isolated data bridge', () => {
  it('only enables the host bridge for explicitly typed program views', () => {
    const args = ['<output id="g"></output>', '', 'manual', 'test-key'] as const;
    expect(htmlPageDocument(...args)).not.toContain('tcode:visualize-input');
    const frame = htmlPageDocument(...args, true);
    expect(frame).toContain('e.source!==parent');
    expect(frame).toContain('e.data?.key!==channel');
    expect(frame).toContain("connect-src 'none'");
    expect(frame).toContain("form-action 'none'");
    expect(frame).not.toMatch(/innerHTML|unsafe-eval|new Function|eval\(/);
    expect(frame.match(/<script/g)).toHaveLength(1);
  });
  it('bounds input sizes and accepts only events from named controls', () => {
    const event = {type:'input',id:'days'};
    expect(validInteraction({event, values:{days:'4',round:true}})).toBe(true);
    expect(validInteraction({event:{...event,type:'send'},values:{}})).toBe(false);
    expect(validInteraction({event, values:{days:{}}})).toBe(false);
    expect(validInteraction({event, values:{days:'x'.repeat(1025)}})).toBe(false);
  });
  it('bounds the control snapshot used by an explicit follow-up draft', () => {
    const choice = {id:'area',title:'区域',label:'北区'};
    expect(validChoices([choice])).toBe(true);
    expect(validChoices(Array(31).fill(choice))).toBe(false);
    expect(validChoices([{...choice, id:'__proto__'}])).toBe(false);
    expect(validChoices([{...choice, label:'x'.repeat(201)}])).toBe(false);
    expect(validChoices([{...choice, title:{}}])).toBe(false);
  });
  it('supports only text, visibility, geometry, colors and local state', () => {
    const data = {text:{total:24,label:'<b>literal</b>'}, hidden:{empty:true},
      attrs:{bar:{width:80,fill:'#3dac2d',transform:'translate(2 0)'},line:{d:'M 0 0 L 20 40'}},state:{clicks:1}};
    expect(parseViewUpdate(JSON.stringify(data))).toEqual(data);
    for (const output of [
      {html:{total:'<b>no</b>'}}, {text:{total:{x:2}}}, {hidden:{id:'true'}},
      {attrs:{node:{onclick:'go()'}}}, {attrs:{node:{href:'data:'}}}, {attrs:{node:{fill:'url(other)'}}},
      {attrs:{node:{d:'javascript'}}}, {attrs:{node:{width:1e9}}}, {state:{label:'x'.repeat(17000)}},
      {sendMessage:{}}, {open:{}}, null,
    ]) expect(() => parseViewUpdate(JSON.stringify(output))).toThrow();
    expect(() => parseViewUpdate('{"attrs":{"__proto__":{"x":1}}}')).toThrow();
  });
});
