/**
 * BUG-LOGS-REDIS-TEXT-1127 — the empty-logs placeholder in BuildQueueRow
 * must not name a storage product (the owner's CE hand test saw "Redis",
 * which CE does not use). Guards the neutral copy in the component source.
 */

import { readFileSync } from 'fs';
import { join } from 'path';

const SRC = join(__dirname, '..', 'components', 'build-queue-row.tsx');

describe('BuildQueueRow empty-logs placeholder copy', () => {
  const src = readFileSync(SRC, 'utf8');

  it('uses the neutral placeholder text', () => {
    expect(src).toContain(
      'Waiting for the first log line. It appears once the container starts writing output.',
    );
    expect(src).toContain(
      'Image pull and GPU warm-up can take several minutes before the first log line appears. This is normal.',
    );
  });

  it('names no storage product in the placeholder', () => {
    expect(src).not.toMatch(/streams output to Redis/i);
  });
});
