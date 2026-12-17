import assert from 'node:assert/strict';
import test from 'node:test';
import { stepPdfZoom } from './pdfZoom';

test('zoom buttons change the current scale by ten percentage points', () => {
  const first = stepPdfZoom(1, 1);
  assert.equal(first, 1.1);
  assert.equal(stepPdfZoom(first, 1), 1.2);
  assert.equal(stepPdfZoom(first, -1), 1);
  assert.equal(stepPdfZoom(1.275, -1), 1.175);
});
