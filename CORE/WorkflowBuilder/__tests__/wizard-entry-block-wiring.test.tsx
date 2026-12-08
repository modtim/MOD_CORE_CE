/**
 * WIZARD-PREFLIGHT-NO-MODEL (1.1.4): wiring pins for the Node Wizard entry
 * block. Mounting the 7600-line wizard is too heavy (see
 * wizardStatusChipNotConfiguredDetail.test.tsx), so pin the wiring against the
 * wizard SOURCE: the gate feeds llmBlocked, llmBlocked disables the composer,
 * Send and Next, locks the four model-backed source tabs, shows the blocker
 * with the Settings button, and re-reads the status when the user comes back.
 */
import * as fs from "fs";
import * as path from "path";

const SRC = fs.readFileSync(
  path.resolve(__dirname, "../components/new-node-wizard.tsx"),
  "utf-8",
);

describe("wizard entry block (source pins)", () => {
  it("computes the entry gate from the polled status; image sources are exempt", () => {
    expect(SRC).toContain("wizardEntryGate(llmStatus, {");
    expect(SRC).toContain('needsLlm: sourceType !== "image"');
    expect(SRC).toContain('const llmBlocked = llmGate.state === "blocked" && !llmPreflightSkipped;');
  });

  it("disables the describe composer and Send while blocked", () => {
    expect(SRC).toContain("disabled={!composerEnabledIn(chatState.step) || llmBlocked}");
    expect(SRC).toContain("!composerText.trim() || llmBlocked}");
  });

  it("Next cannot enable on the Source step while blocked", () => {
    expect(SRC).toMatch(/if \(llmBlocked\) return false;\s*if \(sourceType === "image"\)/);
  });

  it("locks exactly the four model-backed tabs, not the Image tab", () => {
    for (const v of ["dockerfile", "repo", "script", "describe"]) {
      expect(SRC).toContain(
        `<TabsContent value="${v}" className={\`space-y-2 mt-2 min-h-[420px]\${llmLockClass}\`} {...llmLockProps}>`,
      );
    }
    expect(SRC).toContain('<TabsContent value="image" className="space-y-2 mt-2 min-h-[420px]">');
    expect(SRC).toContain('inert: "", "aria-disabled": true, "data-llm-blocked": "true"');
  });

  it("shows the blocker with the reason and a Settings > AI Configuration button", () => {
    expect(SRC).toContain('data-testid="wizard-llm-block"');
    expect(SRC).toContain('data-testid="wizard-llm-block-reason"');
    expect(SRC).toContain("Open Settings > AI Configuration");
    expect(SRC).toContain('llmSettingsRoute || "/?tab=ai#settings"');
    expect(SRC).toContain("openWizardLlmAction(a)");
  });

  it("re-reads the status when the user returns to the tab, so the block lifts", () => {
    expect(SRC).toContain('window.addEventListener("focus", bump)');
    expect(SRC).toContain('document.addEventListener("visibilitychange", bump)');
    expect(SRC).toContain("llmStatus?.loaded, llmRecheckTick]");
    expect(SRC).toContain('data-testid="wizard-llm-block-recheck"');
  });

  it("a failed status read counts as blocked (never silently ready)", () => {
    expect(SRC).toContain("setLlmStatusFetchFailed(true)");
    expect(SRC).toContain("setLlmStatusFetchFailed(false)");
  });

  it("keeps the submit-time backstop", () => {
    expect(SRC).toContain('buildPreflight(llmStatus, { needsLlm: sourceType !== "image" })');
  });

  it("test hook for the long-standing specs defaults OFF for everyone but the test fixture", () => {
    expect(SRC).toContain('window.localStorage.getItem("mod.wizard.skipLlmPreflight") === "true"');
  });
});
