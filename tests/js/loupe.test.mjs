// Unit tests of the loupe's zoom geometry and metadata texts: run by tests/test_ui_js.py (`node --test`).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { position } from '../../karsija/static/event.js';
import { clampZoom, faceText, fmtAperture, fmtExposure, fmtFocal, fmtIso, fmtShare, guessSize, labelContent, layout,
  pan, shotSize, stageLabel, wantsOriginal, zoomAt, zoomLabel, zoomScale }
  from '../../karsija/static/loupe.js';
import { Order } from '../../karsija/static/review.js';

const STAGE = { w: 1000, h: 500 };
const IMG = { w: 2560, h: 1707 };

const near = (a, b) => assert.ok(Math.abs(a - b) < 1e-6, `${a} != ${b}`);

test('fitted: the whole image, centred, never enlarged', () => {
  const fit = layout(STAGE, IMG, null);
  near(fit.s, 500 / 1707);
  near(fit.y, 0);
  near(fit.x, (1000 - 2560 * fit.s) / 2);
  assert.deepEqual(layout(STAGE, { w: 400, h: 200 }, null), { s: 1, x: 300, y: 150, zoomed: false });
  assert.equal(layout({ w: 4000, h: 3000 }, IMG, null, 2).s, 0.5);     // 100 % on a 2× screen at most
});

test('100 %: the point under the pointer stays there', () => {
  const fit = layout(STAGE, IMG, null);
  const point = { x: 600, y: 200 };
  const image = { x: (point.x - fit.x) / fit.s, y: (point.y - fit.y) / fit.s };       // image pixel under it
  const z = layout(STAGE, IMG, zoomAt(STAGE, IMG, point));
  assert.equal(z.s, 1);
  near(z.x + image.x, point.x);
  near(z.y + image.y, point.y);
});

test('100 % on a 2× screen: one image pixel per screen pixel', () => {
  const z = layout(STAGE, IMG, zoomAt(STAGE, IMG, null, 2), 2);
  assert.equal(z.s, 0.5);
  near(z.x, (1000 - 1280) / 2);         // around the centre
});

test('zoom scale: 100 % of the screen, else one pixel per CSS pixel, else none', () => {
  assert.equal(zoomScale(STAGE, IMG), 1);
  assert.equal(zoomScale(STAGE, IMG, 2), 0.5);                         // fit 0.29: 100 % enlarges enough
  const laptop = { w: 1150, h: 800 };                                  // fit 0.45: 100 % (0.5) would hardly enlarge
  assert.equal(zoomScale(laptop, IMG, 2), 1);
  assert.equal(zoomLabel(zoomScale(laptop, IMG, 2), 2), '200 %');
  assert.equal(zoomScale({ w: 1400, h: 1000 }, IMG, 2), 1);           // fitted at 0.5 already
  assert.equal(zoomScale({ w: 3000, h: 2000 }, IMG), null);           // whole at full size: nothing to zoom
  assert.equal(zoomAt({ w: 3000, h: 2000 }, IMG, null), null);
  const still = layout({ w: 3000, h: 2000 }, IMG, { cx: 0.5, cy: 0.5 });
  assert.deepEqual([still.s, still.zoomed], [1, false]);
  assert.equal(layout(laptop, IMG, zoomAt(laptop, IMG, null, 2), 2).s, 1);
});

test('the size of a shot still loading: the last one of the same shape, else the grid preview scaled up', () => {
  const last = { w: 2560, h: 1707 };
  assert.equal(guessSize({ w: 400, h: 267 }, last), last);
  assert.deepEqual(guessSize({ w: 267, h: 400 }, last), { w: 267 * 6.4, h: 2560 });
  assert.deepEqual(guessSize({ w: 400, h: 300 }, { w: 1920, h: 1280 }), { w: 1920, h: 1440 });   // same camera
  assert.deepEqual(guessSize({ w: 400, h: 300 }, null), { w: 2560, h: 1920 });
  assert.deepEqual(guessSize({ w: 300, h: 200 }, null), { w: 300, h: 200 });     // a small original
  assert.equal(guessSize(null, last), null);
});

test('laid out in full-resolution pixels once known, so 100 % is one pixel of the original', () => {
  const full = { src: 'f', w: 2560, h: 1707 };
  const original = { w: 6048, h: 4032 };
  const guess = { w: 2560, h: 1707 };
  assert.equal(shotSize({ big: { src: 'o', w: 6048, h: 4032 }, original, full, guess }).w, 6048);
  assert.equal(shotSize({ original, full, guess }), original);           // before the big image has loaded
  assert.equal(shotSize({ original: null, full, guess }), full);         // the server could not tell
  assert.equal(shotSize({ guess }), guess);
  assert.equal(shotSize({}), null);
  // 100 %: one original pixel per screen pixel, the full preview stretched 2.36× over the same box
  const z = layout(STAGE, original, zoomAt(STAGE, original, null));
  assert.equal(z.s, 1);
  near((original.w * z.s) / full.w, 6048 / 2560);
  assert.equal(layout(STAGE, original, zoomAt(STAGE, original, null, 2), 2).s, 0.5);
  // the same spot stays when the next shot is laid out at another size
  const spot = zoomAt(STAGE, original, { x: 700, y: 100 });
  const next = layout(STAGE, { w: 6000, h: 4000 }, spot);
  near((STAGE.w / 2 - next.x) / (6000 * next.s), spot.cx);
});

test('the full-resolution image loads only when zoomed in, and only when larger than the full preview', () => {
  assert.equal(wantsOriginal(false, { w: 6048, h: 4032 }), false);
  assert.equal(wantsOriginal(true, { w: 6048, h: 4032 }), true);
  assert.equal(wantsOriginal(true, null), true);                         // size not known: try it
  assert.equal(wantsOriginal(true, { w: 2560, h: 1707 }), false);        // the full preview has every pixel
  assert.equal(wantsOriginal(true, { w: 1200, h: 1600 }), false);
});

test('stage label', () => {
  const zoomed = { s: 1, zoomed: true };
  const idle = { loading: false, failed: false };
  const text = (label) => label.parts.join(' · ');
  assert.equal(text(stageLabel(zoomed, 1, false, idle)), '100 %');
  assert.equal(text(stageLabel(zoomed, 1, false, { ...idle, loading: true })), '100 % · ladataan täyttä tarkkuutta…');
  assert.equal(text(stageLabel(zoomed, 1, true, { ...idle, loading: true })), '100 % · ladataan…');
  assert.equal(stageLabel(zoomed, 1, false, idle).failure, null);
  // the failure is apart from the text, to be shown in the error colour
  assert.deepEqual(stageLabel(zoomed, 2, false, { loading: false, failed: true }),
    { parts: ['200 %'], failure: 'täyttä tarkkuutta ei saatu, näkyvissä esikatselu' });
  assert.deepEqual(stageLabel({ s: 0.3, zoomed: false }, 1, true, { loading: false, failed: true }),
    { parts: ['ladataan…'], failure: null });
});

test('stage label content puts the failure in an error span', () => {
  assert.deepEqual(labelContent({ parts: ['100 %'], failure: null }), ['100 %', null, null]);
  const [text, sep, span] = labelContent({ parts: ['200 %'], failure: 'ei saatu' });
  assert.equal(text, '200 %');
  assert.equal(sep, ' · ');
  assert.equal(span.props.class, 'error');
  assert.equal(span.props.children, 'ei saatu');
  const [, none, only] = labelContent({ parts: [], failure: 'ei saatu' });
  assert.equal(none, '');
  assert.equal(only.props.class, 'error');
});

test('100 % near an edge leaves no gap; an axis that fits is centred', () => {
  const z = layout(STAGE, IMG, zoomAt(STAGE, IMG, { x: 0, y: 0 }));
  assert.deepEqual([z.x, z.y], [0, 0]);
  const tall = { w: 800, h: 3000 };
  const t = layout(STAGE, tall, zoomAt(STAGE, tall, { x: 1000, y: 500 }));
  assert.deepEqual([t.x, t.y], [100, 500 - 3000]);
  assert.deepEqual(clampZoom(STAGE, IMG, { cx: -5, cy: 9 }), { cx: 500 / 2560, cy: 1 - 250 / 1707 });
});

test('panning follows the pointer and stops at the edges', () => {
  const from = zoomAt(STAGE, IMG, null);
  const before = layout(STAGE, IMG, from);
  const after = layout(STAGE, IMG, pan(STAGE, IMG, from, 30, -20));
  near(after.x - before.x, 30);
  near(after.y - before.y, -20);
  const far = layout(STAGE, IMG, pan(STAGE, IMG, from, 1e6, 1e6));
  assert.deepEqual([far.x, far.y], [0, 0]);
  // a zoom left out of range (the window grew) starts from where the image actually is: no dead zone
  const out = layout(STAGE, IMG, pan(STAGE, IMG, { cx: -5, cy: 0.5 }, -10, 0));
  near(out.x, -10);
});

test('metadata texts', () => {
  assert.equal(fmtExposure(1 / 250), '1/250 s');
  assert.equal(fmtExposure(0.3333), '1/3 s');
  assert.equal(fmtExposure(0.4), '0,4 s');
  assert.equal(fmtExposure(2), '2 s');
  assert.equal(fmtExposure(undefined), null);
  assert.equal(fmtAperture(2.8), 'f/2,8');
  assert.equal(fmtAperture(8), 'f/8');
  assert.equal(fmtIso(6400), `ISO ${new Intl.NumberFormat('fi-FI').format(6400)}`);
  assert.equal(fmtFocal(50), '50 mm');
  assert.equal(fmtFocal(50, 75), '50 mm (kinovastaava 75 mm)');
  assert.equal(fmtFocal(50, 50), '50 mm');
  assert.equal(fmtFocal(null, 75), null);
  assert.equal(fmtShare(0), '0 %');
  assert.equal(fmtShare(0.0001), '< 0,1 %');
  assert.equal(fmtShare(0.125), '12,5 %');
});

test('position among the shown shots', () => {
  const order = new Order([
    { key: 'g1', groupId: 1, members: [1, 2, 3], ids: [1, 3] },
    { key: 's4', groupId: null, members: [4], ids: [4] },
  ]);
  assert.equal(position(order, 3), 'Kuva 2 / 3 · ryhmässä 2 / 2, 1 piilossa');
  assert.equal(position(order, 4), 'Kuva 3 / 3');
  assert.equal(position(order, 4, { candidates: true, groups: false, unreviewed: true }),
    'Kuva 3 / 3 · suodatettu: vain ehdokkaat, vain tarkastamattomat');
});

test('faces: how many, their sharpness and whether they decided the best', () => {
  assert.equal(faceText({ faces: -1, face_sharp: 0, face_rank: '' }), null);       // no face model
  assert.equal(faceText({ faces: 0, face_sharp: 0, face_rank: '' }), null);
  assert.equal(faceText({ faces: 2, face_sharp: 1234.4, face_rank: '', error: 'x' }), null);
  assert.match(faceText({ faces: 1, face_sharp: 86.6, face_rank: '' }), /^1 · terävyys 87$/);
  assert.match(faceText({ faces: 2, face_sharp: 50, face_rank: 'decided' }), /ratkaisivat ryhmän parhaan$/);
  assert.match(faceText({ faces: 2, face_sharp: 50, face_rank: 'agreed' }), /kasvojen mukaan sama ryhmän paras$/);
});
