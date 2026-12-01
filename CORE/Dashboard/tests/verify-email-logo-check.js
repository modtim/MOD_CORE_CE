// TEST: standalone /pages/*.html images all resolve to a file in the CE extract.
// The Dockerfile copies ./branding to /branding (root), so pages under /pages/
// must use ../branding/ (not ./branding/ which resolves to /pages/branding/).
// Run: r9700-run.sh nodetest Dashboard tests/verify-email-logo-check.js

const fs = require("fs");
const path = require("path");

// Paths relative to /app (the Docker image root)
const pages = [
  "pages/verify-email.html",
  "pages/login.html",
  "pages/logged-out.html",
  "pages/onboarding.html",
  "pages/dashboard-shell.html",
];

const logoPath = "branding/logos/mod-logo-navy.png";

let passed = 0;
let failed = 0;

for (const page of pages) {
  const html = fs.readFileSync(path.join(process.cwd(), page), "utf-8");
  const match = html.match(/src="\.\.\/branding\/logos\/mod-logo-navy\.png"/);
  if (match) {
    passed++;
  } else {
    failed++;
    console.error(`FAIL: ${page} does not reference ../branding/logos/mod-logo-navy.png`);
  }
}

if (failed > 0) {
  console.error(`${failed} page(s) have wrong logo path`);
  process.exit(1);
} else {
  console.log(`${passed} page(s) reference ../branding/logos/mod-logo-navy.png — OK`);
}
