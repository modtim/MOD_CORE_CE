/**
 * WIZARD-PREFLIGHT readability (1.1.4, Tim's rc2 test 5: "red on black,
 * impossible to read"). The blocker used `text-red-950`, which the dark-theme
 * overrides in globals.css do NOT remap (they stop at *-900), so the text
 * stayed dark red on the dark card. Pin: the blocker body uses the theme
 * foreground, the title only uses a colour the dark overrides remap, no
 * unmapped dark-red text class is present, and the real contrast ratios for
 * the light and dark palettes clear WCAG AA (4.5:1).
 */
import * as fs from "fs";
import * as path from "path";

const SRC = fs.readFileSync(path.resolve(__dirname, "../components/new-node-wizard.tsx"), "utf-8");
const CSS = fs.readFileSync(path.resolve(__dirname, "../app/globals.css"), "utf-8");

const start = SRC.indexOf('data-testid="wizard-llm-block"');
const end = SRC.indexOf('data-testid="wizard-llm-block-recheck"');
const BLOCK = SRC.slice(start - 200, end + 400);

function hslToRgb(h: number, s: number, l: number): [number, number, number] {
  s /= 100; l /= 100;
  const k = (n: number) => (n + h / 30) % 12;
  const a = s * Math.min(l, 1 - l);
  const f = (n: number) => l - a * Math.max(-1, Math.min(k(n) - 3, Math.min(9 - k(n), 1)));
  return [f(0) * 255, f(8) * 255, f(4) * 255];
}
function lum([r, g, b]: [number, number, number]): number {
  const c = [r, g, b].map((v) => { v /= 255; return v <= 0.03928 ? v / 12.92 : Math.pow((v + 0.055) / 1.055, 2.4); });
  return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2];
}
function ratio(a: [number, number, number], b: [number, number, number]): number {
  const [x, y] = [lum(a), lum(b)].sort((p, q) => q - p);
  return (x + 0.05) / (y + 0.05);
}
function varOf(block: string, name: string): [number, number, number] {
  const m = block.match(new RegExp(`--${name}:\\s*([0-9.]+)\\s+([0-9.]+)%\\s+([0-9.]+)%`));
  if (!m) throw new Error(`missing --${name}`);
  return [Number(m[1]), Number(m[2]), Number(m[3])];
}

describe("wizard blocker readability", () => {
  it("body text uses the theme foreground, not a dark-red class the dark theme does not remap", () => {
    expect(BLOCK).toContain("text-foreground");
    expect(BLOCK).not.toMatch(/text-red-(950|900)/);
    expect(BLOCK).not.toMatch(/text-red-950/);
  });

  it("every red text class in the blocker is remapped by the dark overrides", () => {
    const classes = Array.from(BLOCK.matchAll(/text-red-(\d{3})/g)).map((m) => m[1]);
    for (const c of classes) {
      expect(CSS).toContain(`.dark .text-red-${c}`);
    }
  });

  it("buttons have a visible border/focus ring", () => {
    expect(BLOCK).toContain("focus-visible:ring-2");
    expect(BLOCK).toContain("border-foreground/50");
  });

  it("contrast clears WCAG AA in light and dark", () => {
    const root = CSS.slice(CSS.indexOf(":root"), CSS.indexOf(".dark {"));
    const dark = CSS.slice(CSS.indexOf(".dark {"), CSS.indexOf(".dark {") + 1800);
    // light: body = --foreground on red-50 (#fef2f2); title = red-800 (#991b1b)
    const fgL = hslToRgb(...varOf(root, "foreground"));
    const red50: [number, number, number] = [254, 242, 242];
    const red800: [number, number, number] = [153, 27, 27];
    expect(ratio(fgL, red50)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(red800, red50)).toBeGreaterThanOrEqual(4.5);
    // dark: .dark .bg-red-50 -> --muted; body = --foreground; title = hsl(0 90% 70%)
    const fgD = hslToRgb(...varOf(dark, "foreground"));
    const mutedD = hslToRgb(...varOf(dark, "muted"));
    const titleD = hslToRgb(0, 90, 70);
    expect(ratio(fgD, mutedD)).toBeGreaterThanOrEqual(4.5);
    expect(ratio(titleD, mutedD)).toBeGreaterThanOrEqual(4.5);
  });
});
