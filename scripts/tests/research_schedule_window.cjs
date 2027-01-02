'use strict';
// One isolated browser or an already hidden, permission-denying Electron test host.
const fs=require('node:fs');
const assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_CORE || 'playwright-core');
const [configFile,ready,stop,portFile]=process.argv.slice(2);
const {origin,start}=JSON.parse(fs.readFileSync(configFile,'utf8'));
assert.match(origin,/^http:\/\/127\.0\.0\.1:\d+$/);
assert.ok(start.startsWith(origin+'/start/'));
async function run() {
  let browser,page;
  if (portFile) {
    const port=fs.readFileSync(portFile,'utf8').split('\n')[0];
    assert.match(port,/^\d+$/);
    browser=await chromium.connectOverCDP('http://127.0.0.1:'+port);
    page=browser.contexts()[0].pages()[0];
  } else {
    browser=await chromium.launch({headless:true,args:['--disable-background-networking',
      '--disable-sync','--disable-extensions','--no-first-run']});
    const context=await browser.newContext({locale:'zh-CN'});
    await context.route(url=>url.origin!==origin,r=>r.abort());
    page=await context.newPage();
  }
  try {
    const loaded=page.waitForResponse(r=>r.url().includes('/api/research/notices') && r.status()===200,
                                      {timeout:15000});
    await page.goto(start);
    await loaded;
    fs.writeFileSync(ready,'ok',{mode:0o600});
    const limit=Date.now()+120000;
    while (!fs.existsSync(stop) && limit>Date.now()) await new Promise(r=>setTimeout(r,60));
    assert.ok(fs.existsSync(stop));
  } finally {
    if (portFile) await page.evaluate(()=>location.hash='finish-research-test').catch(()=>{});
    else await browser.close();
  }
}
run().then(()=>process.exit(0)).catch(e=>{
  console.error(String(e).replaceAll(start,'local entry'));
  process.exit(1);
});
