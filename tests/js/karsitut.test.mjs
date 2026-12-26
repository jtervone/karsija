// Unit tests of the Karsitut view's texts: run by tests/test_ui_js.py (`node --test`).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { applyText } from '../../karsija/static/apply.js';
import { fmtSize, movedSummary, restorable, restoreShotsText } from '../../karsija/static/karsitut.js';

test('sizes are told in decimal units, with one decimal below ten', () => {
  assert.equal(fmtSize(0), '0 t');
  assert.equal(fmtSize(999), '999 t');
  assert.equal(fmtSize(1500), '1,5 kt');
  assert.equal(fmtSize(25_400_000), '25 Mt');
  assert.equal(fmtSize(3_210_000_000), '3,2 Gt');
});

test('the heading counts the moved shots and their size', () => {
  assert.equal(movedSummary({ shots: [{}], size: 2_000_000 }), '1 kuva, 2 Mt');
  assert.equal(movedSummary({ shots: [{}, {}], size: 12_300_000 }), '2 kuvaa, 12 Mt');
});

test('a restore says the shots have no decision any more, and what was kept', () => {
  const one = restoreShotsText({ restored: [3], created: [], changed: [] });
  assert.match(one.text, /^Palautettu 1 kuva sivutiedostoineen\. Kuvalla ei enää ole päätöstä/);
  assert.doesNotMatch(one.text, /talteen/);
  const two = restoreShotsText({ restored: [3, 4], created: ['/u/e.xmp'], changed: ['/u/a.xmp'] });
  assert.match(two.text, /^Palautettu 2 kuvaa/);
  assert.match(two.text, /1 sivutiedosto oli muokattu/);
  assert.match(two.text, /1 toteutuksen luoma XMP siirrettiin talteen/);
});

test('an apply in the history counts the shots restored from Karsitut until it is restored itself', () => {
  const a = { status: 'done', shots_moved: 3, xmp_created: 1, xmp_updated: 2, shots_restored: 1 };
  assert.equal(applyText(a), 'siirretty 3 kuvaa, kirjoitettu 3 XMP:tä, 1 kuva palautettu erikseen');
  assert.equal(applyText({ ...a, status: 'undone' }), 'siirretty 3 kuvaa, kirjoitettu 3 XMP:tä');
  assert.equal(applyText({ ...a, shots_restored: 0 }), 'siirretty 3 kuvaa, kirjoitettu 3 XMP:tä');
});

test('a restore that kept sidecars names their folder', () => {
  assert.equal(restoreShotsText({ restored: [3], created: [], changed: [] }).dir, null);
  const res = { restored: [3], created: ['/u/7/2025/e/e.xmp'], changed: ['/u/7/2025/e/a.xmp'] };
  assert.equal(restoreShotsText(res).dir, '/u/7/2025/e');
});

test('a shot with a moved file found nowhere cannot be chosen', () => {
  assert.equal(restorable({ missing: [] }), true);
  assert.equal(restorable({ missing: ['2025/e/_karsitut/a.jpg'] }), false);
});
