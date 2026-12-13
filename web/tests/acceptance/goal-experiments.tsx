import { createSignal } from 'solid-js';
import { render } from 'solid-js/web';
import ExperimentInputs, { type InputPlan } from '../../src/components/ExperimentInputs';
import { ExperimentDifferences } from '../../src/components/ResearchExperimentRecords';
import '../../src/index.css';

const oldFile = {relative_path:'upload/results.csv', sha256:'a'.repeat(64)};
const replacement = {...oldFile, sha256:'b'.repeat(64)};
const parent = {experiment_id:'parent', title:'校准前', output_artifacts:[oldFile]};
let respondToFirstSelection: (() => void) | undefined;
let missing = true;

// A delayed response simulates a slow local file check arriving after a switch.
window.fetch = async (input, init) => {
  const url = new URL(String(input), location.origin);
  if (url.searchParams.get('workspace_id') !== 'isolated') throw Error('missing workspace');
  if (url.pathname === '/api/files/search') return Response.json({items:[
    {path:replacement.relative_path, origin:'workspace'},
    {path:'private-project-file.csv', origin:'project'},
  ]});
  if (url.pathname !== '/api/research/projects/fixture/experiment-inputs/preview') throw Error(url.pathname);
  const body = JSON.parse(String(init?.body));
  if (body.parent_experiment_id === 'parent') {
    if (missing) {
      missing = false;
      return Response.json({detail:'父文件已变化'}, {status:400});
    }
    return Response.json({inputs:[oldFile]});
  }
  if (body.paths?.[0] !== replacement.relative_path) throw Error('incorrect selection');
  if (!respondToFirstSelection) await new Promise<void>(resolve => {respondToFirstSelection = resolve;});
  return Response.json({inputs:[replacement]});
};

function Fixture() {
  const [plan, setPlan] = createSignal<InputPlan>({ready:false});
  return <main style={{padding:'12px'}}>
    <ExperimentInputs parent={parent} workspaceId="isolated" researchId="fixture" onChange={setPlan}/>
    <button disabled={!plan().ready} id="create">创建实验</button>
    <button id="release" onClick={() => respondToFirstSelection?.()}>结束上一次文件检查</button>
    <output id="result" data-plan={JSON.stringify(plan())} />
    <ExperimentDifferences differences={{
      input_artifacts:{left:[oldFile],right:[replacement]},
      goal_records:{left:[],right:[{objective:'核对仪器漂移',status:'waiting_data',batches:[],jobs:[],files:[]}]},
    }}/>
  </main>;
}

render(() => <Fixture/>,document.getElementById('root')!);
