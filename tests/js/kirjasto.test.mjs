// Unit tests of Kirjasto's texts: run by tests/test_ui_js.py (`node --test`).
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { changesText, unreviewedText } from '../../karsija/static/kirjasto.js';

test('the changes of an event folder are told with their counts', () => {
  assert.equal(changesText(null), null);
  assert.equal(changesText(undefined), null);
  assert.equal(changesText({ new: 0, changed: 0, missing: 0 }), null);
  assert.equal(changesText({ new: 12, changed: 0, missing: 0 }), '12 uutta kuvaa');
  assert.equal(changesText({ new: 1, changed: 1, missing: 1 }), '1 uusi kuva, 1 muuttunut kuva, 1 kuva puuttuu');
  assert.equal(changesText({ new: 0, changed: 2, missing: 3 }), '2 muuttunutta kuvaa, 3 kuvaa puuttuu');
  const n = new Intl.NumberFormat('fi-FI').format(1234);
  assert.equal(changesText({ new: 1234, changed: 0, missing: 0 }), `${n} uutta kuvaa`);
});

test('an event is valmis only when every shot is reviewed and its folder has not changed', () => {
  const done = { shots: 10, unreviewed: 0 };
  assert.equal(unreviewedText(done, null), 'valmis');
  assert.equal(unreviewedText(done, { new: 12, changed: 0, missing: 0 }), '0');
  assert.equal(unreviewedText(done, undefined), '0'); // not checked yet
  assert.equal(unreviewedText({ shots: 10, unreviewed: 4 }, null), '4');
  assert.equal(unreviewedText({ shots: 0, unreviewed: 0 }, null), '–');
});
