/**
 * WIZARD-PREFLIGHT-NO-MODEL (1.1.4): wizardEntryGate decides, BEFORE any input,
 * whether the Node Wizard may be used. Same /wizard-llm-status shape as
 * buildPreflight; the difference is WHEN it runs (at entry, not at submit) and
 * that "the first status read has not landed yet" is a quiet 'checking', never
 * a flash of a block.
 */
import { wizardEntryGate } from "../lib/describe-chat";

const ready = { loaded: true, model: "gemma3:12b", detail: "Model resident in memory." };
const warming = { loaded: false, model: "gemma3:12b", detail: "Model gemma3:12b not currently loaded — first analysis will cold-load it." };
const notConfigured = {
  loaded: false,
  model: "",
  detail: "Wizard LLM not configured. No model is bound to the Node Wizard yet. Open Settings > AI Configuration, choose a model for the Node Wizard, then save.",
};
const unreachable = { loaded: false, model: "m", detail: "Can't reach LLM: the configured endpoint is unreachable." };

describe("wizardEntryGate", () => {
  test("first status read still in flight -> checking (no flash of a block)", () => {
    expect(wizardEntryGate(null, { checked: false })).toEqual({ state: "checking" });
  });

  test("status read FAILED (platform down) -> blocked", () => {
    const g = wizardEntryGate(null, { checked: true, fetchFailed: true });
    expect(g.state).toBe("blocked");
    if (g.state !== "blocked") throw new Error("unreachable");
    expect(g.message).toMatch(/AI backend unavailable/i);
  });

  test("not configured -> blocked, reason is the server detail", () => {
    const g = wizardEntryGate(notConfigured, { checked: true });
    expect(g.state).toBe("blocked");
    if (g.state !== "blocked") throw new Error("unreachable");
    expect(g.reason).toBe(notConfigured.detail);
    expect(g.message).toContain("Cause: Wizard LLM not configured");
  });

  test("unreachable endpoint -> blocked", () => {
    const g = wizardEntryGate(unreachable, { checked: true });
    expect(g.state).toBe("blocked");
    if (g.state !== "blocked") throw new Error("unreachable");
    expect(g.reason).toMatch(/Can't reach LLM/);
  });

  test("warming (cold load) is NOT blocked: a build still works", () => {
    const g = wizardEntryGate(warming, { checked: true });
    expect(g.state).toBe("warming");
    if (g.state !== "warming") throw new Error("unreachable");
    expect(g.notice).toMatch(/2 minutes/i);
  });

  test("ready -> ready", () => {
    expect(wizardEntryGate(ready, { checked: true })).toEqual({ state: "ready" });
  });

  test("image sources never call the wizard model: never blocked", () => {
    expect(wizardEntryGate(notConfigured, { checked: true, needsLlm: false })).toEqual({ state: "ready" });
    expect(wizardEntryGate(null, { checked: true, fetchFailed: true, needsLlm: false })).toEqual({ state: "ready" });
    expect(wizardEntryGate(null, { checked: false, needsLlm: false })).toEqual({ state: "ready" });
  });

  test("blank detail still blocks with the bare unavailable message as the reason", () => {
    const g = wizardEntryGate({ loaded: false, model: "", detail: "   " }, { checked: true });
    expect(g.state).toBe("blocked");
    if (g.state !== "blocked") throw new Error("unreachable");
    expect(g.reason).toMatch(/AI backend unavailable/i);
  });
});
