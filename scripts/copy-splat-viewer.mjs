import { cp, mkdir, readFile, writeFile } from 'node:fs/promises';
import path from 'node:path';

const source = path.resolve('node_modules/@playcanvas/supersplat-viewer/public');
const destination = path.resolve('public/splat-viewer');

await mkdir(destination, { recursive: true });
await cp(source, destination, { recursive: true, force: true });
const viewerScriptPath = path.join(destination, 'index.js');
const viewerScript = await readFile(viewerScriptPath, 'utf8');
const orientationMarker = 'entity.setLocalEulerAngles(0, 0, 180);';
if (!viewerScript.includes(orientationMarker)) {
  throw new Error('Pinned SuperSplat viewer orientation hook was not found');
}
// Generated SiteScene assets already use the viewer's Y-up local ENU coordinates.
await writeFile(viewerScriptPath, viewerScript.replace(orientationMarker,
  'entity.setLocalEulerAngles(0, 0, 0);'));
await writeFile(path.join(destination, 'settings.json'), JSON.stringify({
  version: 2,
  tonemapping: 'aces2',
  highPrecisionRendering: true,
  background: { color: [0.018, 0.024, 0.03] },
  postEffectSettings: {
    sharpness: { enabled: true, amount: 0.3 },
    bloom: { enabled: false, intensity: 1, blurLevel: 2 },
    grading: { enabled: true, brightness: 0, contrast: 1.04, saturation: 1.02, tint: [1, 1, 1] },
    vignette: { enabled: true, intensity: 0.18, inner: 0.4, outer: 0.9, curvature: 1 },
    fringing: { enabled: false, intensity: 0 },
  },
  animTracks: [],
  cameras: [{ initial: { position: [0, 420, -620], target: [0, 25, 0], fov: 55 } }],
  annotations: [],
  startMode: 'default',
}));
