/**
 * Tests for the MOD X-Mod-Assertion verifier (12-01.ASSERTION-VERIFY-LIB-TS).
 *
 * The fixtures are REAL assertions: minted by the repo's own
 * mint_app_assertion / _mint_assertion (see
 * CORE/SDK/assertion-verify-py/tools/mint_assertion_fixture_113.py) against a
 * throwaway test keypair, with the matching JWKS the platform publishes
 * (utils/build_task_token.jwks_document). Run:
 *   cd CORE/SDK/assertion-verify-ts && node --experimental-strip-types --test 'test/*.test.ts'
 */
import { test } from "node:test";
import assert from "node:assert";
import { readFile } from "node:fs/promises";
import { ModAssertionError, verifyModAssertion, modLogoutPath, modLoginPath, clearModAssertionReplayCache, MOD_ASSERTION_ISS, MOD_ASSERTION_TYP } from "../src/assertion-verify.ts";
import type { VerifyOpts, VerifiedModAssertion } from "../src/assertion-verify.ts";

const FIXTURE = JSON.parse(await readFile(new URL("../../assertion-verify-shared/fixtures/assertion-fixture.json", import.meta.url), "utf8"));

const PINNED_NOW = () => FIXTURE.minted_at * 1000;
const APP_OPTS = { kind: "app", id: 7, tenantId: 1, jwks: FIXTURE.jwks, replayCache: false, now: PINNED_NOW };
const STACK_OPTS = { kind: "stack", id: 9, tenantId: 1, jwks: FIXTURE.jwks, replayCache: false, now: PINNED_NOW };

async function codeOf(token: string, opts: VerifyOpts): Promise<string> {
  try {
    await verifyModAssertion(token, opts);
    return "ok";
  } catch (e) {
    if (e instanceof ModAssertionError) return e.code;
    return `other:${(e as Error).name}`;
  }
}

async function verified(token: string, opts: VerifyOpts): Promise<VerifiedModAssertion> {
  return await verifyModAssertion(token, opts);
}

test("valid app assertion verifies", async () => {
  const v = await verified(FIXTURE.assertions.valid_app, APP_OPTS);
  assert.equal(v.sub, "kc-sub-test-1");
  assert.equal(v.tenantId, 1);
  assert.equal(v.kindId, 7);
  assert.equal(v.userType, "member");
  assert(Array.isArray(v.groups));
  assert.equal(v.groups.length <= 64, true);
  assert(v.groups.every((g) => typeof g === "string" && g.length > 0 && g.length <= 128));
  assert(v.groups.every((g) => !g.startsWith("/")));
});

test("valid stack assertion verifies", async () => {
  const v = await verified(FIXTURE.assertions.valid_stack, STACK_OPTS);
  assert.equal(v.kindId, 9);
  assert.equal(v.kind, "stack");
});

test("app assertion never verifies as a stack (and vice versa)", async () => {
  assert.equal(await codeOf(FIXTURE.assertions.valid_app, STACK_OPTS), "assertion_aud_mismatch");
  assert.equal(await codeOf(FIXTURE.assertions.valid_stack, APP_OPTS), "assertion_aud_mismatch");
});

test("wrong tenant is rejected (no cross-tenant access)", async () => {
  assert.equal(await codeOf(FIXTURE.assertions.wrong_tenant, { ...APP_OPTS, tenantId: 2 }), "assertion_invalid");
});

test("expired assertion is rejected", async () => {
  assert.equal(await codeOf(FIXTURE.assertions.expired, APP_OPTS), "assertion_expired");
});

test("over-long lifetime is rejected (300 s max)", async () => {
  assert.equal(await codeOf(FIXTURE.assertions.long_lived, APP_OPTS), "assertion_expired");
});

test("foreign key (unknown kid) is rejected, never a fallback", async () => {
  assert.equal(await codeOf(FIXTURE.assertions.foreign_key, APP_OPTS), "assertion_invalid");
});

test("tampered signature is rejected", async () => {
  assert.equal(await codeOf(FIXTURE.assertions.tampered, APP_OPTS), "assertion_invalid");
});

test("iss and payload typ match the platform constants", async () => {
  const v = await verified(FIXTURE.assertions.valid_app, APP_OPTS);
  assert.equal(v.kind, "app");
  const header = JSON.parse(Buffer.from(FIXTURE.assertions.valid_app.split(".")[0], "base64url").toString("utf8"));
  const payload = JSON.parse(Buffer.from(FIXTURE.assertions.valid_app.split(".")[1], "base64url").toString("utf8"));
  assert.equal(payload.iss, MOD_ASSERTION_ISS);
  assert.equal(payload.typ, MOD_ASSERTION_TYP);
  assert.equal(header.alg, "RS256");
});

test("logout path helper is the MOD seam /_mod/auth/logout", () => {
  assert.equal(modLogoutPath(), "/_mod/auth/logout");
  assert.equal(modLogoutPath("https://app.example.com/"), "https://app.example.com/_mod/auth/logout");
  assert.equal(modLoginPath("https://app.example.com"), "https://app.example.com/_mod/auth/login");
});

test("replay cache: the same jti twice is rejected", async () => {
  clearModAssertionReplayCache();
  const opts = { ...APP_OPTS, replayCache: true };
  const first = await verified(FIXTURE.assertions.valid_app, opts);
  assert.equal(first.jti.length > 0, true);
  assert.equal(await codeOf(FIXTURE.assertions.valid_app, opts), "assertion_invalid");
});

test("JWKS TTL cache: a fetcher that fails after a cached hit still verifies", async () => {
  let calls = 0;
  const fetcher = async (url: string) => {
    calls += 1;
    if (calls > 1) throw new Error("jwks down");
    return FIXTURE.jwks;
  };
  const opts = { ...APP_OPTS, jwksUrl: "https://api.example.invalid/v1/.well-known/jwks.json", fetchJwks: fetcher };
  delete opts.jwks;
  const v = await verified(FIXTURE.assertions.valid_app, opts);
  assert.equal(v.sub, "kc-sub-test-1");
  assert.equal(calls, 1);
});
