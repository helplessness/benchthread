const fs = require('node:fs');
const path = require('node:path');
const {execFileSync} = require('node:child_process');
const project = path.resolve(__dirname, '../..');

exports.configure = profile => {
  const config = profile.environment.TCODE_DESKTOP_FIXTURE_DIR;
  fs.mkdirSync(config,{recursive:true});
  const services = { $desktop: { managed_job_protocol:true } };
  const readings = require('../../scripts/tests/fixtures/sidebar-readings.json');
  for (const {stem} of readings) {
    const key = 'document-index-'+stem;
    services[key] = {url:'http://127.0.0.1:1/offline/'+key+'/mcp',enabled:false,invocation_mode:'direct'};
  }
  fs.writeFileSync(path.join(config,'desktop-mcp.json'),JSON.stringify(services),{flag:'wx'});
  Object.assign(profile.environment, {TCODE_ONTOLOGY_DISABLE_DOMAIN_PLUGINS:'1',TCODE_EVIDENCE_BACKGROUND_INDEX:'0',
    TCODE_EVIDENCE_SEMANTIC_SEARCH:'0'});
};

exports.seed = profile => {
  const result = execFileSync(process.env.TCODE_DESKTOP_PYTHON || path.join(project,'.desktop-venv/bin/python'),
  ['-B','-m','scripts.tests.seed_workbench_sidebars',profile.root],
    {env:profile.environment,cwd:project,timeout:30000,encoding:'utf8'});
  serveReadOnlyRegistry(profile);
  return result;
};

function serveReadOnlyRegistry(profile) {
  const registry = fs.readFileSync(path.join(profile.root,'sidebar-registry.json'));
  const token = require('node:crypto').randomUUID();
  profile.environment.TMCP_JOB_PROTOCOL_API_TOKEN = token;
  profile.environment.TMCP_JOB_PROTOCOL_API_BASE = 'http://127.0.0.1:1';
  const service = require('node:http').createServer((req,res) => {
    if (req.method !== 'GET' || req.url !== '/api/v1/jobs' || req.headers['x-tmcp-service-token'] !== token) {
      res.writeHead(404).end(); return;
    }
    res.writeHead(200,{'content-type':'application/json'}).end(registry);
  });
  service.listen(0,'127.0.0.1',() => {
    profile.environment.TMCP_JOB_PROTOCOL_API_BASE = 'http://127.0.0.1:' + service.address().port;
  });
  service.unref();
  require('electron').app.once('will-quit',() => service.close());
}
