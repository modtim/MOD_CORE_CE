/**
 * MOD X-Mod-Assertion verifier (12-01.ASSERTION-VERIFY-LIB-TS, V:1.1.3).
 *
 * Caddy forwards a signed RS256 JWT in X-Mod-Assertion; only the VERIFIED
 * assertion is trusted (the plain X-Mod-* headers are ignored). This package
 * mirrors the platform's own checks (CORE/API/services/app_forward_auth.py
 * verify_app_assertion / verify_stack_assertion) and the shape Collective's
 * verifier expects (groups as a bare-name string[], the /_mod/auth/logout
 * path helper). Pure: no env reads, no DB; node:crypto + node:http only.
 *
 * Wire facts pinned from the mint (services/app_forward_auth.py
 * _mint_assertion): iss "mod-forward-auth", payload claim typ
 * "mod-app-assertion-v1" (the JOSE header carries typ "JWT"), aud pinned
 * per kind ("app:<id>" / "stack:<id>"), tenant_id from the DB row the
 * caller resolved, kind id claim (app_id / stack_id), iat/exp/jti, TTL
 * clamped to <=300 s, groups <=64 entries of <=128 chars, token <=8192
 * chars. kid resolves against GET /v1/.well-known/jwks.json.
 */
import { createPublicKey, verify } from "node:crypto";
import { request } from "node:http";
import { readFile } from "node:fs/promises";

export const MOD_ASSERTION_ISS = "mod-forward-auth";
export const MOD_ASSERTION_TYP = "mod-app-assertion-v1";
export const MOD_ASSERTION_MAX_LIFETIME_S = 300;
export const MOD_ASSERTION_SKEW_S = 30;
export const MOD_ASSERTION_MAX_CHARS = 8192;
export const MOD_ASSERTION_MAX_GROUPS = 64;
export const MOD_ASSERTION_MAX_GROUP_CHARS = 128;
export const MOD_ASSERTION_JWKS_TTL_MS = 5 * 60 * 1000;
export const MOD_ASSERTION_FETCH_TIMEOUT_MS = 5000;
export const MOD_ASSERTION_REPLAY_MAX = 10000;
export const MOD_ASSERTION_REPLAY_WINDOW_S = 300;
export const MOD_AUTH_PATH = "/_mod/auth";
export const MOD_LOGOUT_PATH = `${MOD_AUTH_PATH}/logout`;

export type ModAssertionCode =
  | "assertion_invalid"
  | "assertion_aud_mismatch"
  | "assertion_typ_mismatch"
  | "assertion_expired"
  | "jwks_unavailable";

export class ModAssertionError extends Error {
  readonly code: ModAssertionCode;
  constructor(code: ModAssertionCode, message?: string) {
    super(message ?? code);
    this.name = "ModAssertionError";
    this.code = code;
  }
}

export type ModJwk = { kty: string; kid: string; alg?: string; use?: string; n: string; e: string };
export type ModJwks = { keys: ModJwk[] };

export type VerifyOpts = {
  kind: "app" | "stack";
  id: number;
  tenantId: number;
  jwksUrl?: string;
  jwks?: ModJwks;
  now?: () => number;
  fetchJwks?: (url: string) => Promise<ModJwks>;
  replayCache?: boolean;
};

export type VerifiedModAssertion = {
  sub: string;
  tenantId: number;
  kindId: number;
  kind: "app" | "stack";
  userType: "member" | "external" | "unlinked";
  groups: string[];
  email: string | null;
  displayName: string | null;
  modUserId: number | null;
  iat: number;
  exp: number;
  jti: string;
};

const jwksCache = new Map<string, { at: number; jwks: ModJwks }>();
const replaySeen = new Map<string, number>();

async function defaultFetch(url: string): Promise<ModJwks> {
  const doc = await new Promise<unknown>((resolve, reject) => {
    let acc = "";
    const req = request(url, { timeout: MOD_ASSERTION_FETCH_TIMEOUT_MS }, (res) => {
      if (res.statusCode < 200 || res.statusCode >= 300) {
        reject(new Error(`jwks http ${res.statusCode}`));
        return;
      }
      res.on("data", (chunk: Buffer) => { acc += chunk.toString(); });
      res.on("end", () => { resolve(JSON.parse(acc)); });
    });
    req.on("error", (e: Error) => reject(e));
    req.end();
  });
  if (!doc || typeof doc !== "object" || !Array.isArray((doc as ModJwks).keys)) throw new Error("bad jwks");
  return doc as ModJwks;
}

export async function loadModJwks(url: string, fetcher: (typeof defaultFetch), nowMs: number, force: boolean): Promise<ModJwks> {
  const hit = jwksCache.get(url);
  if (!force && hit && nowMs - hit.at < MOD_ASSERTION_JWKS_TTL_MS) return hit.jwks;
  try {
    const jwks = await fetcher(url);
    jwksCache.set(url, { at: nowMs, jwks });
    return jwks;
  } catch {
    throw new ModAssertionError("jwks_unavailable");
  }
}

export function clearModJwksCache(): void {
  jwksCache.clear();
}

function parseSegment(part: string): Record<string, unknown> {
  try {
    const v: unknown = JSON.parse(Buffer.from(part, "base64url").toString("utf8"));
    if (v && typeof v === "object" && !Array.isArray(v)) return v as Record<string, unknown>;
  } catch {
    /* fall through */
  }
  throw new ModAssertionError("assertion_invalid");
}

export function modLogoutPath(origin?: string): string {
  if (!origin) return MOD_LOGOUT_PATH;
  return `${origin.replace(/\/+$/, "")}${MOD_LOGOUT_PATH}`;
}

export function modLoginPath(origin?: string): string {
  if (!origin) return `${MOD_AUTH_PATH}/login`;
  return `${origin.replace(/\/+$/, "")}${MOD_AUTH_PATH}/login`;
}


function findKey(jwks: ModJwks, kid: string): ModJwk | null {
  for (const k of jwks.keys) {
    if (k.kid === kid && (k.kty === undefined || k.kty === "RSA")) return k;
  }
  return null;
}

function recordReplay(jti: string, exp: number, nowS: number): boolean {
  if (replaySeen.size >= MOD_ASSERTION_REPLAY_MAX) {
    for (const [j, e] of [...replaySeen.entries()]) {
      if (e <= nowS || e - nowS > MOD_ASSERTION_REPLAY_WINDOW_S) replaySeen.delete(j);
    }
    if (replaySeen.size >= MOD_ASSERTION_REPLAY_MAX) return false;
  }
  if (replaySeen.has(jti)) return false;
  replaySeen.set(jti, exp);
  return true;
}

export function clearModAssertionReplayCache(): void {
  replaySeen.clear();
}

export async function verifyModAssertion(token: string, opts: VerifyOpts): Promise<VerifiedModAssertion> {
  if (typeof token !== "string" || token.length === 0 || token.length > MOD_ASSERTION_MAX_CHARS) {
    throw new ModAssertionError("assertion_invalid");
  }
  const parts = token.split(".");
  if (parts.length !== 3 || parts.some((p) => p.length === 0)) throw new ModAssertionError("assertion_invalid");
  const [h, p, s] = parts as [string, string, string];
  const header = parseSegment(h);
  const claims = parseSegment(p);

  if (header.alg !== "RS256") throw new ModAssertionError("assertion_invalid");
  // The platform mints the JOSE header typ "JWT"; the ASSERTION type is the
  // payload claim `typ` (pinned below). A header typ that is present and NOT
  // "JWT" is a foreign token.
  if (header.typ !== undefined && header.typ !== "JWT") throw new ModAssertionError("assertion_typ_mismatch");

  const nowMs = (opts.now ?? (() => Date.now()))();
  const nowS = Math.floor(nowMs / 1000);
  const kid = typeof header.kid === "string" ? header.kid : "";
  if (!kid) throw new ModAssertionError("assertion_invalid");

  let jwk: ModJwk | null = null;
  if (opts.jwks) {
    jwk = findKey(opts.jwks, kid);
  } else {
    const url = opts.jwksUrl ?? "";
    if (!url) throw new ModAssertionError("jwks_unavailable");
    const fetcher = opts.fetchJwks ?? defaultFetch;
    jwk = findKey(await loadModJwks(url, fetcher, nowMs, false), kid);
    if (!jwk) jwk = findKey(await loadModJwks(url, fetcher, nowMs, true), kid);
  }
  if (!jwk) throw new ModAssertionError("assertion_invalid", "unknown kid");

  let ok = false;
  try {
    const key = createPublicKey({ key: jwk as import("node:crypto").JsonWebKey, format: "jwk" });
    ok = verify("RSA-SHA256", Buffer.from(`${h}.${p}`), key, Buffer.from(s, "base64url"));
  } catch {
    ok = false;
  }
  if (!ok) throw new ModAssertionError("assertion_invalid");

  if (claims.iss !== MOD_ASSERTION_ISS) throw new ModAssertionError("assertion_invalid");
  if (claims.typ !== MOD_ASSERTION_TYP) throw new ModAssertionError("assertion_typ_mismatch");

  const want = `${opts.kind}:${opts.id}`;
  const aud = claims.aud;
  const audOk = typeof aud === "string" ? aud === want : Array.isArray(aud) && aud.includes(want);
  if (!audOk) throw new ModAssertionError("assertion_aud_mismatch");

  const exp = claims.exp;
  const iat = claims.iat;
  if (typeof exp !== "number" || typeof iat !== "number") throw new ModAssertionError("assertion_invalid");
  if (exp <= nowS - MOD_ASSERTION_SKEW_S) throw new ModAssertionError("assertion_expired");
  if (iat > nowS + MOD_ASSERTION_SKEW_S) throw new ModAssertionError("assertion_invalid", "not yet valid");
  if (exp - iat > MOD_ASSERTION_MAX_LIFETIME_S + MOD_ASSERTION_SKEW_S) throw new ModAssertionError("assertion_expired", "lifetime too long");

  if (typeof claims.sub !== "string" || claims.sub.length === 0) throw new ModAssertionError("assertion_invalid");
  if (typeof claims.jti !== "string" || claims.jti.length === 0) throw new ModAssertionError("assertion_invalid");
  if (typeof claims.tenant_id !== "number" || claims.tenant_id !== opts.tenantId) {
    throw new ModAssertionError("assertion_invalid", "tenant mismatch");
  }
  const kindId = opts.kind === "app" ? claims.app_id : claims.stack_id;
  if (typeof kindId !== "number" || kindId !== opts.id) throw new ModAssertionError("assertion_invalid");

  const userType = claims.user_type;
  if (userType !== "member" && userType !== "external" && userType !== "unlinked") {
    throw new ModAssertionError("assertion_invalid", "bad user_type");
  }

  const rawGroups = Array.isArray(claims.groups) ? claims.groups : [];
  const groups: string[] = [];
  for (const g of rawGroups) {
    if (groups.length >= MOD_ASSERTION_MAX_GROUPS) break;
    if (typeof g === "string") groups.push(g.length > MOD_ASSERTION_MAX_GROUP_CHARS ? g.slice(0, MOD_ASSERTION_MAX_GROUP_CHARS) : g);
  }

  if (opts.replayCache ?? true) {
    if (!recordReplay(claims.jti, exp, nowS)) throw new ModAssertionError("assertion_invalid", "replayed");
  }

  const str = (v: unknown): string | null => (typeof v === "string" && v.length > 0 ? v : null);
  return {
    sub: claims.sub,
    tenantId: claims.tenant_id,
    kindId,
    kind: opts.kind,
    userType,
    groups,
    email: str(claims.email),
    displayName: str(claims.preferred_username),
    modUserId: typeof claims.mod_user_id === "number" ? claims.mod_user_id : null,
    iat,
    exp,
    jti: claims.jti,
  };
}
