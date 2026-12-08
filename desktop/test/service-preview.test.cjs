const assert = require('node:assert/strict');
const test = require('node:test');
const {servicePreviewTarget} = require('../service-preview.cjs');

test('preview links map to a scoped process and reject external targets', () => {
  const query = new URLSearchParams({
    workspace_id: 'workspace', session_id: 'session', process_id: 'native-' + 'a'.repeat(32), port: '8765', path: '/app?q=1',
  });
  const href = () => 'https://tcode-service.invalid/preview?' + query;
  assert.deepEqual(servicePreviewTarget(href()), {
    workspace_id: 'workspace', session_id: 'session', process_id: 'native-' + 'a'.repeat(32), port: 8765, path: '/app?q=1',
  });
  assert.equal(servicePreviewTarget(href().replace('tcode-service.invalid', 'localhost')), null);
  assert.equal(servicePreviewTarget(href().replace('https://', 'https://user@')), null);
  query.set('path', '//localhost:8765/');
  assert.equal(servicePreviewTarget(href()), null);
  query.set('path', '/');
  query.set('port', '65536');
  assert.equal(servicePreviewTarget(href()), null);
});
