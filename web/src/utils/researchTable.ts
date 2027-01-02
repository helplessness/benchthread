import {csvParseRows, tsvParseRows} from 'd3-dsv';
import type {Recheck} from '../api/researchDecision';
import {readValues} from './goalResearch';

export type Table = {headers:string[];rows:string[][]};
export type Mapping = {group:string;n:string;a:string;b:string};
const aliases = {
  group:['组','分组','组名','group','类别','名称'],
  n:['总数','样本数','样本量','样本总数','n','total'],
  a:['a','a答对','a正确','a正确数','a答对数'],
  b:['b','b答对','b正确','b正确数','b答对数'],
};

// d3 accepts unterminated quotes and skips one character after a closing
// quote. Reject ambiguous rows before converting a spreadsheet into evidence.
function checkStructure(text:string, delimiter:string) {
  let quoted=false, atStart=true, row=1, columns=1;
  const badQuote = () => new Error('第 '+row+' 行的引号不完整，请检查后重新选择表格。');
  for (let i=0; i<text.length; i++) {
    const c=text[i];
    if (c==='\0') throw new Error('请选用 UTF-8 编码的 CSV 或 TSV 表格。');
    if (quoted) {
      if (c!=='"') continue;
      if (text[i+1]==='"') {i++;continue;}
      quoted=false;
      if (i+1<text.length && ![delimiter,'\r','\n'].includes(text[i+1])) throw badQuote();
    } else if (c==='"') {
      if (!atStart) throw badQuote();
      quoted=true;atStart=false;
    } else if (c===delimiter) {
      if (++columns>256) throw new Error('每次最多读取 256 列。');
      atStart=true;
    } else if (c==='\r'||c==='\n') {
      if (c==='\r' && text[i+1]==='\n') i++;
      if (++row>1001 && i+1<text.length) throw new Error('每次最多读取 1000 行。');
      columns=1;atStart=true;
    } else atStart=false;
  }
  if (quoted) throw badQuote();
}

// Parse locally. Only explicitly selected values may enter the research record.
// parseRows handles quoted headers/fields without dynamic code generation.
export function parseResearchTable(filename:string, text:string):Table {
  const tsv = /\.tsv$/i.test(filename);
  const body=text.replace(/^\uFEFF/,'');
  checkStructure(body,tsv?'\t':',');
  const [headers,...rows]=(tsv?tsvParseRows:csvParseRows)(body, row=>row.map(x=>x.trim()));
  if (!headers?.length || !rows.length) throw new Error('表格需有列名和至少一行数据。');
  if (headers.some(h=>!h) || new Set(headers).size!==headers.length)
    throw new Error('表格中有空白或重复的列名。');
  if (headers.length>256 || rows.length>1000) throw new Error('每次最多读取 256 列、1000 行。');
  const bad=rows.findIndex(row=>row.length!==headers.length);
  if (bad>=0) throw new Error('第 '+(bad+2)+' 行列数与表头不符。');
  return {headers,rows};
}
export function guessHeader(headers:string[],names:string[]) {
  const norm=(v:string)=>v.toLowerCase().replace(/[\s_-]/g,'');
  const match=headers.filter(h=>names.some(v=>norm(v)===norm(h)));
  return match.length===1 ? match[0] : '';
}
export function sharedLabel(table:Table, names:string[]) {
  const key=guessHeader(table.headers,names), index=table.headers.indexOf(key);
  const value=table.rows[0]?.[index];
  return value && value.length<=160 && table.rows.every(row=>row[index]===value) ? value : '';
}
export function groupColumns(headers:string[]):Mapping {
  return {group:guessHeader(headers,aliases.group),n:guessHeader(headers,aliases.n),
    a:guessHeader(headers,aliases.a),b:guessHeader(headers,aliases.b)};
}
export function columnValues(table:Table, header:string) {
  const i = table.headers.indexOf(header);
  if (i<0) throw new Error('请选择读数列。');
  return table.rows.map((row,n)=>{
    try {
      const values=readValues(row[i]);
      if (values.length===1) return values[0];
    } catch { /* Identify the offending cell without exposing other columns. */ }
    throw new Error('第 '+(n+2)+' 行的读数缺失或不是单个数字。');
  });
}
export function tableGroups(table:Table, mapping:Mapping):Recheck['groups'] {
  if (table.rows.length>100) throw new Error('一次最多比较 100 组。');
  const indexes=[mapping.group,mapping.n,mapping.a,mapping.b].map(key=>table.headers.indexOf(key));
  if (indexes.includes(-1) || new Set(indexes).size!==4) throw new Error('请确认四个对应列，不能重复选择。');
  const names = new Set<string>();
  return table.rows.map((row,index)=>{
    const [group,n,a,b]=indexes.map(i=>row[i]);
    if (!group || names.has(group) || group.length>200) throw new Error('第 '+(index+2)+' 行的组名为空、重复或过长。');
    names.add(group);
    if (![n,a,b].every(s=>/^\d+$/.test(s)) || +n<1 || +n>1e9 || Math.max(+a,+b)>+n)
      throw new Error('第 '+(index+2)+' 行计数不完整或超出样本数。');
    return {group,n:+n,a:+a,b:+b};
  });
}


export function amendedReadings(prior:number[], form:FormData) {
  const values=prior.slice();
  if (!form.has('previous_index')) return values;
  const index=Number(form.get('previous_index'));
  if (!Number.isInteger(index) || index<1 || index>values.length) throw new Error('请检查读数序号。');
  const next=readValues(String(form.get('replacement_value')??''));
  if (next.length!==1) throw new Error('请填写一个新读数。');
  values[index-1]=next[0];
  return values;
}


export function smallReadings(form:FormData) {
  const cells=form.getAll('reading').map(v=>String(v).trim());
  while (cells.length && !cells[cells.length-1]) cells.pop();
  if (!cells.length || cells.length>6 || cells.some(v=>!v)) throw new Error('请检查读数，中间不能有空项。');
  return cells.map(value=>{
    const [n,...extra]=readValues(value);
    if (extra.length) throw new Error('每格只支持一个读数。成批数据请导入表格。');
    return n;
  });
}
