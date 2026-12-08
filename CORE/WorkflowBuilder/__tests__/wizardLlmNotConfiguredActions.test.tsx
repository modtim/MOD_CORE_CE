/**
 * WIZDAY1 (1.1.4): the 409 wizard_llm_not_configured body now carries
 * {actions:[{id,label,route}]}; the wizard renders each as a button that
 * opens the Dashboard AI-configuration screen. Mounting the 7500-line wizard
 * is too heavy (see wizardStatusChipNotConfiguredDetail.test.tsx), so pin the
 * wiring against the wizard SOURCE and exercise the exported helpers.
 */
import * as fs from 'fs';
import * as path from 'path';

jest.mock('@/lib/runtime-config', () => ({
  apiUrl: () => 'http://api.test/v1',
  dashboardUrl: () => 'http://dash.test',
}), { virtual: false });

const SRC = fs.readFileSync(
  path.resolve(__dirname, '../components/new-node-wizard.tsx'),
  'utf-8',
);

describe('wizard 409 actions (source pins)', () => {
  it('parses detail.actions only for wizard_llm_not_configured', () => {
    expect(SRC).toContain('setWizardLlmActions(parseWizardLlmActions(detail.actions))');
    expect(SRC).toMatch(/detail\.code === "wizard_llm_not_configured"\) \{\s*setWizardLlmActions/);
  });
  it('renders buttons at both submit-error sites and clears on retry/reset', () => {
    expect((SRC.match(/data-testid="wizard-llm-actions"/g) || []).length).toBe(2);
    expect(SRC).toContain('data-testid={`wizard-llm-action-${a.id}`}');
    expect((SRC.match(/setWizardLlmActions\(\[\]\)/g) || []).length).toBe(2);
  });
});

describe('wizard 409 actions (helpers)', () => {
  // eslint-disable-next-line @typescript-eslint/no-var-requires
  const mod = () => require('../components/new-node-wizard');

  it('keeps the two API actions and drops malformed / off-site routes', () => {
    const { parseWizardLlmActions } = mod();
    const good = [
      { id: 'use_stack_model', label: 'Use a model on one of my stacks', route: '/?tab=ai#settings' },
      { id: 'use_own_endpoint', label: 'Use my own endpoint or cloud key', route: '/?tab=ai#settings' },
    ];
    expect(parseWizardLlmActions(good)).toEqual(good);
    expect(parseWizardLlmActions(undefined)).toEqual([]);
    expect(parseWizardLlmActions([
      { id: 'x', label: 'x', route: 'https://evil.test/' },
      { id: 'y', label: 'y', route: '//evil.test/' },
      { id: 'z', label: 'z' },
    ])).toEqual([]);
  });

  it('opens the Dashboard AI-configuration route in a new tab', () => {
    const { openWizardLlmAction } = mod();
    const open = jest.spyOn(window, 'open').mockImplementation(() => null);
    openWizardLlmAction({ id: 'use_stack_model', label: 'l', route: '/?tab=ai#settings' });
    expect(open).toHaveBeenCalledWith('http://dash.test/?tab=ai#settings', '_blank', 'noopener');
    open.mockRestore();
  });
});
