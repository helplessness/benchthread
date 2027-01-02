import { For, Show, createMemo, createSignal, onCleanup, type JSX } from 'solid-js';
import { marked, type Token, type Tokens } from 'marked';
import { hideTargetId } from '../utils/asyncResultSummary';
import type { PhoneFile, PhoneLink, PhoneView } from './connection';

// Render a small text-only subset. Raw HTML, URLs, remote images and paths
// never become active DOM, navigation, bridge calls or filesystem requests.
function Code(props:{text:string}) {
  const [copied, setCopied] = createSignal('');
  let timer: ReturnType<typeof setTimeout> | undefined;
  onCleanup(() => clearTimeout(timer));
  async function copy() {
    try { await navigator.clipboard.writeText(props.text); setCopied('已复制'); }
    catch { setCopied('请长按复制'); }
    clearTimeout(timer);
    timer = setTimeout(() => setCopied(''),2000);
  }
  return <div class="pm-code"><button type="button" onClick={copy}>{copied() || '复制代码'}</button>
    <pre>{props.text}</pre></div>;
}

export function PhoneAnswer(props:{text:string; view:PhoneView; link:PhoneLink;
  openTask:(id:string)=>void; openFile:(item?:PhoneFile)=>void}) {
  const [notice,setNotice] = createSignal('');
  let gone = false;
  onCleanup(() => { gone=true; });
  const body = createMemo(() => {
    const text=hideTargetId(props.text);
    try { return marked.lexer(text,{gfm:true,breaks:true}); }
    catch { return [{type:'text',raw:text,text}] as Token[]; }
  });
  async function open(name:string) {
    if (notice()==='正在查找文件…') return;
    setNotice('正在查找文件…');
    try {
      const result=await props.link.resource<{items:PhoneFile[]}>('references',{name});
      if (gone) return;
      setNotice('');
      props.openFile(result.items[0]);
    } catch {
      if (!gone) setNotice('无法唯一定位这个文件。');
    }
  }
  function job(label:string) {
    return <Show when={props.view.tasks.some(t => t.identifier === label)} fallback={label}>
      <button type="button" class="pm-job-link" onClick={() => props.openTask(label)}
        aria-label={'查看任务 ' + label}>任务 · {label.slice(-5)}</button>
    </Show>;
  }
  function span(text:string) {
    return <For each={text.split(/(\bLOCAL-\d{6,32}\b)/g)}>{(part,i)=>i()%2 ? job(part) : part}</For>;
  }
  function label(text:string,code:boolean) {
    if (/^LOCAL-\d{6,32}$/.test(text)) return job(text);
    if (props.view.access==='agent' &&
        /^[\p{L}\p{N}_][\p{L}\p{N} _().-]{0,170}\.(?:pdb|sdf|cif|mmcif|mol2?|png|jpe?g|webp|txt|md|pdf|json|csv|tsv|fasta|xlsx?|zip)$/iu.test(text))
      return <button type="button" class="pm-job-link" onClick={()=>open(text)}>{text}</button>;
    return code ? <code>{text}</code> : span(text);
  }
  function list(tokens:Token[],depth=0):JSX.Element {
    if (depth>=12) return tokens.map(t=>t.raw).join('');
    const nested = (parts:Token[] = [])=>list(parts,depth+1);
    const cells = (row:Tokens.TableCell[],heading=false)=><tr><For each={row}>{cell=>
      heading ? <th>{nested(cell.tokens)}</th> : <td>{nested(cell.tokens)}</td>}</For></tr>;
    return <For each={tokens}>{t=>{
      switch(t.type) {
        case 'space': case 'def': return null;
        case 'heading': return <h4>{nested(t.tokens)}</h4>;
        case 'paragraph': return <p>{nested(t.tokens)}</p>;
        case 'blockquote': return <blockquote>{nested(t.tokens)}</blockquote>;
        case 'strong': return <strong>{nested(t.tokens)}</strong>;
        case 'em': return <em>{nested(t.tokens)}</em>;
        case 'del': return <s>{nested(t.tokens)}</s>;
        case 'hr': return <hr/>;
        case 'br': return <br/>;
        case 'link': return label(t.text,false);
        case 'image': return t.text ? '图片 · '+t.text : '图片';
        case 'code': return <Code text={t.text}/>;
        case 'codespan': return label(t.text,true);
        case 'escape': return t.text;
        case 'text': return t.tokens ? nested(t.tokens) : span(t.text);
        case 'list': {
          const items=()=><For each={(t as Tokens.List).items}>{item=>
            <li>{item.task ? (item.checked?'☑ ':'☐ ') : ''}{nested(item.tokens)}</li>}</For>;
          return t.ordered?<ol start={t.start||1}>{items()}</ol>:<ul>{items()}</ul>;
        }
        case 'table': return <div class="pm-table" tabIndex={0}><table>
          <thead>{cells(t.header,true)}</thead>
          <tbody><For each={(t as Tokens.Table).rows}>{row=>cells(row)}</For></tbody></table></div>;
        default: return t.raw;
      }
    }}</For>;
  }
  return <div class="pm-md">{list(body())}
    <Show when={notice()}><small role="status">{notice()}
      <Show when={notice()!=='正在查找文件…'}><button class="pm-job-link" onClick={()=>{setNotice('');props.openFile();}}>选择电脑文件</button></Show>
    </small></Show>
  </div>;
}
