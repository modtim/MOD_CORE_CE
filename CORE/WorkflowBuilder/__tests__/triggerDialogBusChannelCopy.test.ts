/**
 * BUG-TRIGGER-REDIS-TEXT-1127 — the Bus/Trigger dialog's topic hint must not
 * name a storage product (the owner's CE hand test saw "Redis channel:",
 * which CE does not use). Guards the neutral copy in the component source.
 */

import { readFileSync } from 'fs';
import { join } from 'path';

const SRC = join(__dirname, '..', 'components', 'TriggerCreateDialog.tsx');

describe('TriggerCreateDialog message-bus topic copy', () => {
  const src = readFileSync(SRC, 'utf8');

  it('uses the neutral channel-name hint', () => {
    expect(src).toContain('Channel name: any non-empty name.');
  });

  it('names no storage product in the hint', () => {
    expect(src).not.toMatch(/Redis channel/i);
  });
});
