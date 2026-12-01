/**
 * BUG-LOGS-PLACEHOLDER-VISIBLE-1128 — the empty-logs placeholder (and the
 * "Container produced no stdout/stderr output." message shown after a fast
 * run completes with an empty log) must render at NORMAL contrast so the
 * empty-log state stays visible and readable for as long as the log is
 * empty, including after a fast run completes. Guards:
 *   - the empty-log container is text-slate-100 (not the faint italic
 *     text-slate-400 hint),
 *   - the approved wording (BUG-LOGS-REDIS-TEXT-1127) is unchanged,
 *   - the done/failed empty-after-complete branch is still present,
 *   - the with-logs rendering is untouched.
 * (The Dashboard Logs-tab placeholder in CORE/Dashboard/js/logs.js already
 * renders at normal contrast - a bg-gray-900 pre with text-green-400 textContent
 * - and its 3s auto-poll only overwrites when fresh content arrives, so the
 * empty state persists there; jest WorkflowBuilder mounts only the WorkflowBuilder
 * subtree, so that file is not asserted here.)
 */

import { readFileSync } from 'fs';
import { join } from 'path';

const ROW_SRC = join(__dirname, '..', 'components', 'build-queue-row.tsx');

describe('BuildQueueRow empty-log placeholder stays visible (BUG-LOGS-PLACEHOLDER-VISIBLE-1128)', () => {
  const src = readFileSync(ROW_SRC, 'utf8');

  it('renders the empty-log state at normal contrast, not the faint italic hint', () => {
    expect(src).toContain('{!logsLoading && logLines.length === 0 && (');
    expect(src).toContain('<div className="text-slate-100 space-y-1">');
    // The faint hint must no longer wrap the empty-log block.
    expect(src).not.toContain('<div className="text-slate-400 italic space-y-1">');
  });

  it('keeps the empty-after-complete state visible (done/failed branch present at normal contrast)', () => {
    expect(src).toContain('"Container produced no stdout/stderr output."');
    // The done/failed message sits inside the normal-contrast container: it
    // appears between the container div and the waiting placeholder.
    const containerIdx = src.indexOf('<div className="text-slate-100 space-y-1">');
    const doneIdx = src.indexOf('"Container produced no stdout/stderr output."');
    const waitIdx = src.indexOf('Waiting for the first log line.');
    expect(containerIdx).toBeGreaterThan(-1);
    expect(doneIdx).toBeGreaterThan(containerIdx);
    expect(waitIdx).toBeGreaterThan(doneIdx);
  });

  it('does not change the approved placeholder wording', () => {
    expect(src).toContain(
      'Waiting for the first log line. It appears once the container starts writing output.',
    );
    expect(src).toContain(
      'Image pull and GPU warm-up can take several minutes before the first log line appears. This is normal.',
    );
  });

  it('leaves the with-logs rendering untouched (logLines.map still renders lines verbatim)', () => {
    expect(src).toContain('logLines.map((line, i)');
  });
});

