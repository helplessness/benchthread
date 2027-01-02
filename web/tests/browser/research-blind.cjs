// Smoke-test an offline synthetic panel only. Never auto-rate a sealed panel.
const assert=require('node:assert/strict');
const {chromium}=require(process.env.PLAYWRIGHT_CORE||'playwright-core');
const {pathToFileURL}=require('node:url');
const fs=require('node:fs');
const path=require('node:path');
const dir=process.argv[2];
(async()=>{
  const browser=await chromium.launch({headless:true,executablePath:process.env.CHROME_EXECUTABLE,
    args:['--disable-background-networking','--disable-sync','--disable-extensions','--no-first-run']});
  try {
    const context=await browser.newContext({viewport:{width:345,height:810},colorScheme:'dark'});
    const page=await context.newPage(), errors=[];
    page.setDefaultTimeout(3500);
    page.on('pageerror',e=>errors.push(String(e)));
    const url=pathToFileURL(path.join(dir,'test-panel.html')).toString();
    await context.route('**/*',route=>route.request().url()===url?route.continue():route.abort());
    await page.goto(url);
    assert.equal(await page.locator('#title').textContent(),'test-only fixture');
    assert.equal(await page.locator('#items button').count(),8);
    await page.locator('#who').fill('qa-only');
    const save=async filename=>{
      const saved=page.waitForEvent('download');
      await page.locator('#save').click();
      await (await saved).saveAs(path.join(dir,filename));
    };
    await page.locator('#items button').first().focus();
    await page.keyboard.press('Enter');
    await save('progress.json');
    await page.reload();
    await page.locator('#resume').setInputFiles(path.join(dir,'progress.json'));
    await page.locator('#items button[aria-pressed=true]').waitFor();
    assert.equal(await page.locator('#who').inputValue(),'qa-only');
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
    for (const b of await page.locator('#items button:nth-child(1)').all()) await b.click();
    assert.equal(await page.locator('#save').textContent(),'导出评阅结果');
    await save('submitted.json');
    assert.equal(Object.keys(JSON.parse(fs.readFileSync(path.join(dir,'submitted.json'))).answers).length,1);
    assert.deepEqual(errors,[]);
    console.log('PASS synthetic reviewer keyboard, dark mobile, save, resume, safe rendering, offline export');
  } finally {await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
