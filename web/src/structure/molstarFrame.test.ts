import { afterEach, expect, it, vi } from 'vitest';
import { Camera } from 'molstar/lib/commonjs/mol-canvas3d/camera';
import { Vec3 } from 'molstar/lib/commonjs/mol-math/linear-algebra/3d/vec3';
import type { ViewerWindow } from './types';

afterEach(() => { vi.unstubAllGlobals(); vi.resetModules(); });

// Exercise the preview adapter with the installed Mol* camera. No WebGL context is needed.
async function preview(width: number) {
  const camera = new Camera();
  const center = Vec3.create(1, 2, 3);
  const structure = { boundary: { sphere: { radius: 3, center } }, elementCount: 1, models: [{ sourceData: {} }] };
  let resize: (() => void) | undefined;
  const canvas3d = {
    camera, resized: {},
    requestCameraReset({ snapshot }: { snapshot: (scene: unknown, camera: Camera) => Partial<Camera.Snapshot> }) {
      camera.setState(snapshot({}, camera), 0);
    },
  };
  const viewer = {
    plugin: { canvas3d, layout: { setProps() {} }, clear() {}, managers: { camera: { setSnapshot: camera.setState.bind(camera) }, structure: {
      hierarchy: { current: { structures: [{ cell: { obj: { data: structure } } }] } },
      selection: { events: { changed: {} } },
    } } },
    loadStructureFromData() {}, handleResize() {},
    subscribe(event: unknown, handler: () => void) { if (event === canvas3d.resized) resize = handler; },
  };
  function resizeTo(w: number) {
    Object.assign(camera.viewport, { width: w, height: 600 });
    resize?.();
  }
  vi.stubGlobal('window', { location: { hash: '#preview' } });
  vi.stubGlobal('requestAnimationFrame', (paint: () => void) => paint());
  vi.stubGlobal('molstar', { Viewer: { create: () => viewer }, lib: { structure: {}, math: { LinearAlgebra: { Vec3 } } } });
  await import('./molstarFrame');
  const api = await (window as ViewerWindow).structureViewer!;
  resizeTo(width);
  await api.load('fixture', 'sdf', 'view.sdf', 'digest');
  return { camera, api, center, resizeTo, distance: () => Vec3.distance(camera.position, camera.target) };
}

it('keeps the same framing in split and expanded views, including after a manual zoom', async () => {
  const { camera, api, resizeTo, distance } = await preview(900);
  const wide = distance();
  resizeTo(300);
  expect(distance()).toBeCloseTo(wide * 2);
  await api.run({ action: 'zoom', factor: 2, expected_sha256: 'digest' });
  expect(distance()).toBeCloseTo(wide);
  resizeTo(0);
  resizeTo(900);
  expect(distance()).toBeCloseTo(wide / 2);
  await expect(api.run({ action: 'reset', expected_sha256: 'previous' })).rejects.toThrow('结构文件已变化');
  expect(distance()).toBeCloseTo(wide / 2);
  await api.run({ action: 'reset', expected_sha256: 'digest' });
  expect(distance()).toBeCloseTo(wide);
  expect(camera.target).toEqual([1, 2, 3]);
});

it('waits for a visible canvas if the file opens on an inactive tab', async () => {
  const { camera, center, resizeTo, distance } = await preview(0);
  expect(Number.isFinite(distance())).toBe(true);
  resizeTo(300);
  expect(camera.target).toEqual(center);
  expect(distance()).toBeCloseTo(camera.getTargetDistance(4));
});
