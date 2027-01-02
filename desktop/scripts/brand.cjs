// No argument rebuilds from the checked-in logo. Local palette files are optional.
const fs = require('node:fs');
const path = require('node:path');
const sharp = require('sharp');
const { execFileSync } = require('node:child_process');
const desktop = path.resolve(__dirname, '..');
const palettes = { A:'ink', B:'blue', C:'iris', D:'clay', E:'ice', F:'linen' };

// ICO directory entries can point to complete PNG payloads.
async function favicon(svg) {
  const sizes = [16, 32, 48];
  const directory = Buffer.alloc(6 + 16 * sizes.length);
  directory.writeUInt16LE(1, 2);
  directory.writeUInt16LE(sizes.length, 4);
  const frames = [];
  let offset = directory.length;
  for (const [index, size] of sizes.entries()) {
    const png = await sharp(svg).resize(size, size).png().toBuffer();
    const pos = 6 + 16 * index;
    directory[pos] = directory[pos + 1] = size;
    directory.writeUInt16LE(1, pos + 4);
    directory.writeUInt16LE(32, pos + 6);
    directory.writeUInt32LE(png.length, pos + 8);
    directory.writeUInt32LE(offset, pos + 12);
    offset += png.length;
    frames.push(png);
  }
  return Buffer.concat([directory, ...frames]);
}

async function trayTemplate(svg, scale) {
  // macOS tints the alpha mask. The square background would hide every strand.
  const source = svg.toString().replace(/<rect\b[^>]*\/>/, '').replace(/fill="#[\da-f]{6}"/gi, 'fill="#000"');
  const background = '#00000000';
  return sharp(Buffer.from(source)).trim({threshold: 1})
    .resize(16 * scale, 16 * scale, { fit: 'contain', background })
    .extend({top: scale, bottom: scale, left: scale, right: scale, background}).png().toBuffer();
}

async function select(key) {
  const name = palettes[key];
  if (key && !name) throw new Error('Choose A (ink), B (blue), C (iris), D (clay), E (ice) or F (linen)');
  const svg = fs.readFileSync(path.join(desktop, name ? 'brand/' + name + '.svg' : 'assets/icon.svg'));
  const png = await sharp(svg).png().toBuffer();
  const [small, retina, ico] = await Promise.all([trayTemplate(svg, 1), trayTemplate(svg, 2), favicon(svg)]);
  fs.writeFileSync(path.join(desktop, 'assets/benchthreadTemplate.png'), small);
  fs.writeFileSync(path.join(desktop, 'assets/benchthreadTemplate@2x.png'), retina);
  fs.writeFileSync(path.join(desktop, '../web/public/favicon.ico'), ico);
  fs.writeFileSync(path.join(desktop, 'assets/icon.png'), png);
  if (name) fs.writeFileSync(path.join(desktop, 'assets/icon.svg'), svg);
  fs.writeFileSync(path.join(desktop, '../web/src/brand.svg'), svg);
  if (process.platform === 'darwin') {
    execFileSync(path.join(__dirname, 'build-icon-mac.sh'), {stdio:'inherit'});
  }
  console.log('BenchThread · ' + (name || 'assets/icon.svg'));
}
select(process.argv[2]?.toUpperCase()).catch(error => {
  console.error(error.message);
  process.exitCode = 1;
});
