// Unit tests of how the ratings and labels of other programs (from the XMP sidecars) are shown.
import assert from 'node:assert/strict';
import { test } from 'node:test';
import { labelColour, xmpValues } from '../../karsija/static/grid.js';

test('a shot without values of another program shows none', () => {
  assert.equal(xmpValues({ xmp_rating: null, xmp_label: '' }), null);
  assert.equal(xmpValues({ xmp_rating: 0, xmp_label: '' }), null);
  assert.equal(xmpValues({}), null);
});

test('stars and label of another program', () => {
  const v = xmpValues({ xmp_rating: 4, xmp_label: 'Purple' });
  assert.equal(v.stars, '★★★★');
  assert.equal(v.label, 'Purple');
  assert.match(v.text, /4 tähteä, väritunniste Purple/);
  assert.deepEqual(xmpValues({ xmp_rating: null, xmp_label: 'Blue' }).stars, '');
});

test('a reject of another program is told in words', () => {
  const v = xmpValues({ xmp_rating: -1, xmp_label: '' });
  assert.equal(v.stars, 'hylätty');
  assert.match(v.text, /hylätty/);
});

test('label colours are known by name, whatever the case', () => {
  assert.equal(labelColour('purple'), labelColour('Purple'));
  assert.ok(labelColour('Red'));
  assert.equal(labelColour('Asiakkaalle'), null);
  assert.equal(labelColour(''), null);
});
