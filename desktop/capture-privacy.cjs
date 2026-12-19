// Only the host sees an unmasked capture. Probes return bounds, never field
// values. A changing layout or a failed probe cannot authorize a screenshot.
function checkedRegions(before, after) {
  if (!before || !after || !Number.isFinite(before.width) || !Number.isFinite(before.height)
      || before.width < 1 || before.height < 1 || !Array.isArray(before.rects)
      || before.rects.length > 128 || JSON.stringify(before) !== JSON.stringify(after)) {
    throw new Error('capture_privacy_unverified');
  }
  return before.rects.map(r => {
    if (![r.x,r.y,r.w,r.h].every(Number.isFinite) || r.w <= 0 || r.h <= 0
        || r.x >= before.width || r.y >= before.height || r.x + r.w <= 0 || r.y + r.h <= 0)
      throw new Error('capture_privacy_unverified');
    return [r.x / before.width, r.y / before.height, (r.x + r.w) / before.width, (r.y + r.h) / before.height];
  });
}

function maskImage(data, regions, format, codec, layout) {
  if (!regions.length) return data;
  const nativeImage = codec || require('electron').nativeImage;
  const input = nativeImage.createFromBuffer(Buffer.from(data, 'base64'));
  const {width, height} = input.getSize();
  if (!width || !height || width * height > 32000000) throw new Error('invalid_capture');
  if (layout && Math.abs(width / layout.width - height / layout.height) > 0.015)
    throw new Error('capture_geometry_mismatch');
  const pixels = input.toBitmap();
  if (pixels.length !== width * height * 4) throw new Error('invalid_capture');
  // Cover the edges of glyphs as well, including on scaled Retina captures.
  for (const [left, top, right, bottom] of regions) {
    const x = Math.max(0, Math.floor(left * width) - 6);
    const y = Math.max(0, Math.floor(top * height) - 6);
    const endX = Math.min(width, Math.ceil(right * width) + 6);
    const endY = Math.min(height, Math.ceil(bottom * height) + 6);
    const black = Buffer.from([0,0,0,255]);
    for (let row = y; row < endY; row++)
      pixels.fill(black, 4 * (row * width + x), 4 * (row * width + endX));
  }
  const image = nativeImage.createFromBitmap(pixels, {width,height});
  const bytes = format === 'jpeg' ? image.toJPEG(65) : image.toPNG();
  if (!bytes.length) throw new Error('invalid_capture');
  return bytes.toString('base64');
}

function secureField(row) {
  return row?.secure || row?.protected || /securetextfield/i.test([row?.role,row?.subrole].join(' ')) ||
    (/^AX(?:TextField|TextArea|ComboBox|SearchField|Cell|Unknown)$/.test(row?.role) &&
      /password|passcode|one[-_ ]?time[-_ ]?code|(?:^|\W)(?:otp|cvv|cvc)(?:\W|$)|card[-_ ]?number|密码|验证码|银行卡号/i.test(
        [row.identifier, row.placeholder, row.label, row.title, row.description].join(' ')));
}

function protectWindow(result, before, after, codec) {
  const fields = [];
  // The driver may report additional fields not present in the AX focus probe.
  for (const rows of new Set([result.elements, result.snapshot?.elements])) {
    if (!Array.isArray(rows)) continue;
    for (const row of rows) {
      if (!secureField(row)) continue;
      fields.push(row.screenshot_frame);
      for (const key of Object.keys(row)) {
        if (!['role','subrole','element_index','parent_index','frame','screenshot_frame','focused'].includes(key))
          delete row[key];
      }
      row.secure = row.protected = true;
    }
  }
  if (!result._image) {
    if (fields.length || !before || !after || before.rects?.length || after.rects?.length) delete result.capture_id;
    return;
  }
  try {
    const regions = checkedRegions(before, after);
    const {screenshot_width:width, screenshot_height:height} = result;
    if (fields.length) {
      const geometry = {width, height, rects:fields};
      regions.push(...checkedRegions(geometry, geometry));
    }
    if (!regions.length) return;
    if (!Number.isFinite(width) || !Number.isFinite(height) || width < 1 || height < 1 ||
        Math.abs(width / before.width - height / before.height) > 0.015) throw new Error('geometry');
    result._image = {data: maskImage(result._image.data, regions, 'png', codec, before), mime_type:'image/png'};
    result.screenshot_mime_type = 'image/png';
    result.capture_privacy = 'masked';
    // The unmodified driver frame cannot be offered as a pixel action target.
    delete result.capture_id;
  } catch {
    delete result._image;
    delete result.capture_id;
    result.capture_privacy = 'withheld';
  }
}

module.exports = { checkedRegions, maskImage, protectWindow };
