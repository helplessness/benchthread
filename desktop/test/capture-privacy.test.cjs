const test = require('node:test');
const assert = require('node:assert/strict');
const {checkedRegions, maskImage, protectWindow} = require('../capture-privacy.cjs');
const {DesktopBrowser} = require('../browser.cjs');

const clear = {width:60,height:40,rects:[]};
const rect = {x:6, y:8, w:12, h:4};
const guarded = {...clear,rects:[rect]};
function bitmap(width=120, height=80, length=width*height*4) {
  return {
    createFromBuffer: () => ({getSize:()=>({width,height}), toBitmap:()=>Buffer.alloc(length,255)}),
    createFromBitmap: pixels => ({toPNG:()=>pixels, toJPEG:()=>pixels}),
  };
}
function capture() {
  return {_image:{data:'dGVzdA=='}, screenshot_width:120, screenshot_height:80, capture_id:'unmasked'};
}

test('privacy probe rejects moved fields, offscreen or missing bounds and excessive rectangles', () => {
  for (const after of [null, clear, {...guarded,width:61}, {...guarded,rects:[{...rect,y:9}]}])
    assert.throws(() => checkedRegions(guarded, after), /capture_privacy_unverified/);
  for (const rects of [[{...rect,w:NaN}], [{...rect,w:0}], [{...rect,y:-20}], Array(129).fill(rect)]) {
    const layout = {...clear,rects};
    assert.throws(() => checkedRegions(layout, layout), /capture_privacy_unverified/);
  }
});

test('mask uses scaled, padded, opaque black pixels and clips to the bitmap', () => {
  const edge = {...clear,rects:[{...rect,x:-5,y:-2}]};
  const regions = [...checkedRegions(guarded, guarded), ...checkedRegions(edge, edge)];
  const pixels = Buffer.from(maskImage(capture()._image.data, regions, 'jpeg', bitmap(), guarded),'base64');
  const at = (x,y) => [...pixels.subarray((120*y+x)*4, (120*y+x+1)*4)];
  for (const [x,y] of [[0,0],[6,10],[41,29]]) assert.deepEqual(at(x,y), [0,0,0,255]);
  for (const [x,y] of [[42,29],[6,30],[119,0]]) assert.deepEqual(at(x,y), [255,255,255,255]);
});

test('AX secure fields scrub both projections and revoke the original frame for pixel actions', () => {
  const result = capture();
  result.elements = [{role:'AXTextField', subrole:'AXSecureTextField', value:'private', screenshot_frame:rect}];
  result.snapshot = {elements:[{role:'AXTextField', label:'One-Time Code', value:'private', screenshot_frame:rect}]};
  protectWindow(result, clear, clear, bitmap());
  assert.equal(result.capture_privacy, 'masked');
  assert(!result.capture_id);
  for (const field of [result.elements[0], result.snapshot.elements[0]]) {
    assert(field.secure && field.protected && !field.label && !field.value);
  }
  assert.equal(result._image.mime_type, 'image/png');
});

test('failed AX probe, incomplete geometry or decoder failure withholds the entire image', () => {
  for (const [before, after, codec, field] of [
    [null, clear], [guarded, clear], [guarded, guarded, bitmap(40,40)], [guarded, guarded, bitmap(120,80,1)],
    [clear, clear, bitmap(), {role:'AXCell',protected:true,value:'private'}],
  ]) {
    const result = capture();
    if (field) result.elements = [field];
    protectWindow(result, before, after, codec);
    assert.equal(result.capture_privacy, 'withheld');
    assert(!result._image && !result.capture_id && !field?.value);
  }
  const result = capture();
  protectWindow(result, clear, clear, {});
  assert.deepEqual(result, capture());
});

test('browser discards a screenshot if layout or control changes between probes', async () => {
  for (const reason of ['moved', 'takenOver', 'loginBlocking', 'unavailable']) {
    const page = {contents:{getURL:()=> 'https://example.org/', getTitle:()=> 'Example'},revision:1,httpStatus:200};
    let probes = 0;
    const browser = Object.create(DesktopBrowser.prototype);
    browser.observePage = async () => ({text:'Example'});
    browser.command = async () => ({data:'unsafe'});
    browser.evaluate = async () => {
      if (reason === 'unavailable') return null;
      if (++probes === 2) {
        if (reason === 'moved') return guarded;
        page[reason] = true;
      }
      return clear;
    };
    const result = await browser.feedback(page,{action:'screenshot'},true);
    assert(!result.visual_read_allowed);
    assert.equal(result.screenshot, '');
    assert(result.screenshot_warning);
  }
});
