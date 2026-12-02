import { expect, it } from 'vitest';
import { fitBrowserObservation } from './BrowserLivePanel';

const bounds = { left: 100, top: 50, width: 800, height: 600 };
const rect = { x: 115, y: 340, width: 420, height: 300 };

it('snaps close to the left and bottom of the workspace only when requested', () => {
  expect(fitBrowserObservation(rect, bounds)).toEqual(rect);
  expect(fitBrowserObservation(rect, bounds, true)).toEqual({
    ...rect, x: 100, y: 350,
  });
});

it('keeps a resized window inside the workspace and fits narrow workspaces', () => {
  expect(fitBrowserObservation({ ...rect, x: 700, y: 40, width: 600 }, bounds)).toEqual({
    x: 300, y: 50, width: 600, height: 300,
  });
  expect(fitBrowserObservation(rect, { left: 10, top: 20, width: 200, height: 140 })).toEqual({
    x: 10, y: 20, width: 200, height: 140,
  });
});
