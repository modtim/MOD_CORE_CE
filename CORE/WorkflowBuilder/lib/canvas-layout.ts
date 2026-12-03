/**
 * Small-screen layout helpers for the workflow builder (FIX-WB-SMALL-SCREEN-113).
 *
 * On a 13-inch laptop (1280x800, sometimes 1024x768) the fixed 420 px node
 * palette plus the fixed 320 px Node Details panel left a 280-536 px canvas,
 * the top-right toolbar spilled over the palette, and "Fit" was clamped by
 * React Flow's default minZoom (0.5) so wide graphs still fell off the page.
 * These pure helpers keep that policy testable without rendering.
 */

/** Below this viewport width the side panels shrink and the legend collapses. */
export const COMPACT_VIEWPORT_WIDTH = 1440;

/** Never let the node palette take more than this share of the viewport. */
export const SIDEBAR_MAX_VIEWPORT_FRACTION = 0.28;
export const SIDEBAR_FLOOR_WIDTH = 220;

export const CONFIG_PANEL_MAX_WIDTH = 320;
export const CONFIG_PANEL_MIN_WIDTH = 240;
export const CONFIG_PANEL_VIEWPORT_FRACTION = 0.24;

/** React Flow default is 0.5, which clips wide graphs on small canvases. */
export const CANVAS_MIN_ZOOM = 0.1;
export const FIT_VIEW_OPTIONS = { padding: 0.15, minZoom: CANVAS_MIN_ZOOM, maxZoom: 1.25 } as const;

/** Node palette width actually used: the user's stored width, capped for small viewports. */
export function effectiveSidebarWidth(storedWidth: number, viewportWidth: number): number {
  if (!viewportWidth || viewportWidth >= COMPACT_VIEWPORT_WIDTH) return storedWidth;
  const cap = Math.max(SIDEBAR_FLOOR_WIDTH, Math.floor(viewportWidth * SIDEBAR_MAX_VIEWPORT_FRACTION));
  return Math.min(storedWidth, cap);
}

/** Node Details panel width: 320 px on big screens, shrinks (never below 240) on small ones. */
export function configPanelWidth(viewportWidth: number): number {
  if (!viewportWidth || viewportWidth >= COMPACT_VIEWPORT_WIDTH) return CONFIG_PANEL_MAX_WIDTH;
  const w = Math.floor(viewportWidth * CONFIG_PANEL_VIEWPORT_FRACTION);
  return Math.min(CONFIG_PANEL_MAX_WIDTH, Math.max(CONFIG_PANEL_MIN_WIDTH, w));
}

/** The legend covers a large part of a small canvas, so start it collapsed there. */
export function legendStartsExpanded(viewportWidth: number): boolean {
  return !viewportWidth || viewportWidth >= COMPACT_VIEWPORT_WIDTH;
}
