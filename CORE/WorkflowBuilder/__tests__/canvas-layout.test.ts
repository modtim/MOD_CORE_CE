/**
 * FIX-WB-SMALL-SCREEN-113 — small-screen layout policy for the workflow builder.
 * Pure helper tests plus source guards that workflow-builder.tsx actually uses them.
 */
import * as fs from "fs";
import * as path from "path";
import {
  CANVAS_MIN_ZOOM,
  FIT_VIEW_OPTIONS,
  configPanelWidth,
  effectiveSidebarWidth,
  legendStartsExpanded,
} from "@/lib/canvas-layout";

const SRC = fs.readFileSync(path.resolve(__dirname, "../components/workflow-builder.tsx"), "utf-8");

describe("canvas-layout", () => {
  it("leaves panels at full size at 1440 and wider", () => {
    expect(effectiveSidebarWidth(420, 1440)).toBe(420);
    expect(effectiveSidebarWidth(420, 1920)).toBe(420);
    expect(configPanelWidth(1440)).toBe(320);
    expect(legendStartsExpanded(1920)).toBe(true);
  });

  it("shrinks the node palette below 1440 so the canvas keeps room", () => {
    expect(effectiveSidebarWidth(420, 1280)).toBeLessThan(420);
    expect(effectiveSidebarWidth(420, 1280)).toBeLessThanOrEqual(Math.floor(1280 * 0.28));
    expect(effectiveSidebarWidth(420, 1024)).toBeLessThanOrEqual(Math.floor(1024 * 0.28));
    expect(effectiveSidebarWidth(420, 600)).toBeGreaterThanOrEqual(220);
    // a user who already chose a narrow palette keeps it
    expect(effectiveSidebarWidth(280, 1280)).toBe(280);
  });

  it("canvas keeps at least half the viewport with the Node Details panel open at 1280 and 1024", () => {
    for (const vw of [1280, 1024]) {
      const canvas = vw - effectiveSidebarWidth(420, vw) - 4 - configPanelWidth(vw);
      expect(canvas).toBeGreaterThanOrEqual(vw * 0.45);
    }
    expect(configPanelWidth(1024)).toBeGreaterThanOrEqual(240);
    expect(configPanelWidth(1280)).toBeLessThan(320);
  });

  it("collapses the legend on compact viewports", () => {
    expect(legendStartsExpanded(1280)).toBe(false);
    expect(legendStartsExpanded(1024)).toBe(false);
  });

  it("lets Fit zoom out past React Flow's 0.5 default", () => {
    expect(CANVAS_MIN_ZOOM).toBeLessThan(0.5);
    expect(FIT_VIEW_OPTIONS.minZoom).toBe(CANVAS_MIN_ZOOM);
  });
});

describe("workflow-builder.tsx wiring", () => {
  it("passes minZoom and fitViewOptions to ReactFlow and refits on workflow load", () => {
    expect(SRC).toMatch(/minZoom=\{CANVAS_MIN_ZOOM\}/);
    expect(SRC).toMatch(/fitViewOptions=\{FIT_VIEW_OPTIONS\}/);
    expect(SRC).toMatch(/fitView\(FIT_VIEW_OPTIONS\)/);
  });

  it("sizes the side panels through the helpers, not fixed pixels", () => {
    expect(SRC).toMatch(/effectiveSidebarWidth\(sidebarWidth, viewportWidth\)/);
    expect(SRC).toMatch(/configPanelWidth\(viewportWidth\)/);
    expect(SRC).not.toMatch(/className="w-80 border-l p-4 bg-gray-50"/);
  });

  it("wraps the top-right toolbar instead of letting it spill off-screen", () => {
    expect(SRC).toMatch(/maxWidth: 'calc\(100% - 20px\)'[^>]*flex-wrap/);
  });
});
