// Unit tests of Hyväksy loput (accept the rest of an event): run by tests/test_ui_js.py (`node --test`).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { acceptText } from '../../karsija/static/accept.js';
import { acceptSummary } from '../../karsija/static/review.js';

const shot = (id, auto, decided = null) => ({ id, auto_verdict: auto, user_verdict: decided });
// 1 best, 2 similar (kept by hand), 3 blurry, 4 keep, 5 similar, 6 could not be analysed, 7 rejected by hand
const SHOTS = new Map([shot(1, 'best'), shot(2, 'similar', 'keep'), shot(3, 'blurry'), shot(4, 'keep'),
  shot(5, 'similar'), shot(6, 'error'), shot(7, 'keep', 'reject')].map((s) => [s.id, s]));

test('acceptSummary: the suggestions of the shots without a decision, the rest left alone', () => {
  assert.deepEqual(acceptSummary(SHOTS),
    { keep: [1, 4], reject: [3, 5], decided: 2, unanalysed: 1, hidden: 0 });
  // shots the filters hide are counted in, and told apart
  assert.equal(acceptSummary(SHOTS, new Set([2, 3, 5])).hidden, 2);
  assert.equal(acceptSummary(SHOTS, new Set([1, 3, 4, 5])).hidden, 0);
});

test('acceptText: keeps and rejects, what stays, and whether hidden shots are included', () => {
  const all = acceptText(acceptSummary(SHOTS), false);
  assert.equal(all.text, 'Pidetään 2 kuvaa, hylätään 2 kuvaa.');
  assert.deepEqual(all.notes, ['2 kuvalla on jo päätös; ne pysyvät ennallaan.',
    '1 kuva, jolla ei ole arviota, jää ilman päätöstä.']);
  assert.equal(all.empty, false);

  const hidden = acceptText(acceptSummary(SHOTS, new Set([3])), true);
  assert.equal(hidden.notes.at(-1), 'Mukana on myös 3 kuvaa, jotka suodattimet piilottavat.');
  assert.equal(acceptText(acceptSummary(SHOTS, new Set([1, 3, 4, 5])), true).notes.at(-1),
    'Suodattimet eivät piilota yhtään näistä kuvista.');

  const one = new Map([[1, shot(1, 'keep')], [2, shot(2, 'error')], [3, shot(3, 'keep', 'keep')]]);
  assert.deepEqual(acceptText(acceptSummary(one, new Set()), true), {
    text: 'Pidetään 1 kuva, hylätään 0 kuvaa.',
    notes: ['1 kuvalla on jo päätös; se pysyy ennallaan.', '1 kuva, jolla ei ole arviota, jää ilman päätöstä.',
      'Mukana on myös 1 kuva, jonka suodattimet piilottavat.'],
    empty: false,
  });

  const none = acceptText(acceptSummary(new Map([[1, shot(1, 'keep', 'keep')]])), true);
  assert.equal(none.empty, true);
  assert.equal(none.text, 'Ei hyväksyttävää: jokaisella kuvalla on jo päätös tai ei ehdotusta.');
  assert.deepEqual(none.notes, ['1 kuvalla on jo päätös; se pysyy ennallaan.']);
});

test('acceptText: a shot never analysed (no automatic verdict) is told apart from none, not called failed', () => {
  const shots = new Map([[1, shot(1, 'keep')], [2, shot(2, null)], [3, shot(3, 'error')]]);
  assert.deepEqual(acceptText(acceptSummary(shots), false).notes,
    ['2 kuvaa, joilla ei ole arviota, jäävät ilman päätöstä.']);
});
