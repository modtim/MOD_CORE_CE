# Outbound webhooks: payloads and verification

MOD POSTs signed JSON to the endpoints your tenant registers: when a workflow
run finishes, and when file access or file state changes. This page is the exact
contract — the event names, the body shape, the headers, how to verify the
signature, and how to fetch the bytes an event refers to.

[Back to the operations guide](./operations.md).

## Registering an endpoint

`POST /v1/webhooks/` with the URL and the events you want. The create response
carries the endpoint's signing secret ONCE, under `secret`; no later list or get
response ever returns it, so save it when you create the endpoint. There is no
rotate route for these endpoints: to change a secret, delete the endpoint and
create a new one.

```bash
BASE=http://localhost:8000
BODY='{"url":"https://your-receiver.invalid/receive","subscribed_events":["access.changed","file.changed"]}'

curl -sS -X POST "$BASE/v1/webhooks/" \
  -H 'Content-Type: application/json' \
  -d "$BODY"
```

Subscribing to `*` receives every event. `access.changed` and `file.changed`
are the generic names: each matches every event in its family, so a subscriber
that wants all of them registers the generic name only.

## Event names

| Event | Fires when |
| --- | --- |
| `workflow.completed` | a run reaches a terminal state |
| `workflow.succeeded` / `workflow.failed` / `workflow.canceled` | the same, per outcome |
| `access.granted` | a file or workflow is shared with a user, team or group |
| `access.revoked` | a share is removed (a revocation) |
| `access.updated` | an existing share changes (level or expiry) |
| `access.changed` | generic: matches any of the four above |
| `file.created` | a new file is registered in the tenant's tree (any upload path) |
| `file.updated` | a new version / new content is written to an existing file, OR a malware-quarantine hold on an existing file is cleared — by a platform-admin release or by a CLEAN re-scan (see the quarantine-clear note below) |
| `file.deleted` | a file or folder is soft-deleted |
| `file.restored` | a soft-deleted file or folder is restored |
| `file.changed` | generic: matches any of the four file events above |

## Body envelope

Every delivery body is one JSON object with exactly three keys:

| Field | Type | Notes |
| --- | --- | --- |
| `event` | string | the event name (also sent as a header) |
| `data` | object | the event's payload (below) |
| `created_at` | string | UTC ISO-8601 with offset, stamped when the body was built |

The bytes are produced with sorted keys and compact separators, so the same
event always serialises to the same bytes. Verify the signature over the RAW
bytes you received, never over a re-serialised copy.

## Access and file payload

`data` for an `access.*` or `file.*` event:

| Field | Type | Notes |
| --- | --- | --- |
| `change_type` | string | the event name |
| `count` | integer | rows in THIS body |
| `batch_index` | integer | which slice of the batch this body is (0-based) |
| `batch_count` | integer | how many slices the batch was split into |
| `changes` | array | the rows (below) |

Each row in `changes` carries ids only:

| Field | Type | Notes |
| --- | --- | --- |
| `resource_type` | string | `cog` (a file or folder) or `workflow` |
| `resource_id` | integer | the file/folder id, or the workflow id |
| `target_user_id` | integer or null | the person the grant covers; null on file events |
| `team_id` | integer or null | set when the grant goes to a team |
| `keycloak_group_id` | string or null | set when the grant goes to a group |
| `permission_id` | integer or null | the grant row's id, when one exists |
| `level` | string | the permission level (for example `viewer`) |
| `cog_type` | string or null | file events only: the kind (`file`, `asset_folder`, ...) |
| `is_file` | boolean | file events only |
| `file_count` | integer | file events only: how many files the delete or restore covered |
| `content_hash` | string | `file.created` / `file.updated` rows: the content hash (the same SHA256 the download service and the object key use) |
| `version_number` | integer | `file.updated` rows only: the new version's number |
| `parent_id` | integer | `file.created` rows only: the folder the file landed in |
| `deleted_parent_id` | integer | folder `file.deleted` child rows: the folder whose delete pulled this file out |
| `descendant_file_count` | integer | folder `file.deleted` rows: how many FILE ids the batch lists for that folder |
| `truncated` | boolean | folder `file.deleted` rows: `true` when the descendant walk hit its scan bound, so the listed ids are a prefix |
| `recursive` | boolean | `file.restored` rows only: always `false` — see the folder-restore note below |
| `reason` | string | ADDITIVE. Present ONLY on a `file.updated` row that is NOT a content write: the value is always a machine-readable event kind, never any free-text reason from the clearing path. Today the two values are `quarantine_released` (a malware-quarantine hold was released by a platform admin) and `quarantine_scan_clean` (an async malware re-scan came back CLEAN and cleared a hold that was set). Absent on every content write |

A FOLDER `file.deleted` is actionable: besides the folder row it emits one
row per affected FILE cog under that folder, each carrying the folder id in
`deleted_parent_id`. Those rows ride the same 500-row batching, so a big folder
arrives as several slices. The descendant walk is scan-bounded at 5000 ids;
past that the folder row says `truncated: true` and the listed ids are a
prefix — nothing is refused, and every id that IS listed is delivered.

**A folder RESTORE is different, and deliberately so.** `file.restored` for a
folder carries `recursive: false` and lists NO child ids, because restoring a
folder clears the tombstone on the folder and on the File rows attached to
that folder only — the children stay deleted. Listing them would tell you files
are readable when they are not. To bring a tree back, restore each child by id
after the folder.

`file.created` fires on every path that registers a new file (direct upload,
presigned confirm-upload, multipart complete, from-hash dedup, workflow output
registration). `file.updated` fires when the bytes of an EXISTING file are
replaced by a new version. A `replace=true` upload that swaps a same-named
file arrives as a `file.deleted` for the old id followed by a `file.created`
for the new one — never a silent swap.

**A quarantine RELEASE also fires `file.updated`, with `reason:
"quarantine_released"`.** While a file is malware-quarantined, the pull routes
answer 423, so an app that skipped it has nothing to retry until the bytes
change. When a platform admin releases the hold, the bytes do NOT change — so
the release itself emits the event (ids only, same envelope, same 500-row
batching, same opt-in: a subscriber that wants it registers `file.updated` or
the generic `file.changed`). The row carries NO `content_hash` and NO
`version_number` (no new version was written); `reason` is what tells you the
update is a release, not an edit. The release ALSO moves the file's list-visible
`updated_at` on `GET /v1/apps/files/list` (the newest of the content change and
the release), so a poller that never registered a webhook sees a changed
timestamp too.

**A CLEAN async malware re-scan fires the SAME event, with `reason:
"quarantine_scan_clean"`.** A hold can also be cleared by the async scanner: a
file that was quarantined and then re-scanned comes back CLEAN, and again no
bytes change. That clear emits `file.updated` exactly like a release does (ids
only, same envelope, same batching, same opt-in) and ALSO moves the file's
list-visible `updated_at`, so an app that skipped the file on the 423 learns it
became readable without waiting for a webhook. The two `reason` values tell you
which path cleared the hold. A CLEAN scan of a file that was NEVER quarantined
— the ordinary case, including a file that only carried the scan-pending marker
— fires NOTHING and changes no timestamp; a scan verdict writes no audit row
(the scan job's own result record is the record).

No file name, no path and no reason for a refusal ever appears in a body: a
subscriber that may not read a file must not learn its name from a webhook.

A batch larger than 500 rows is SPLIT, never dropped: you get one POST per
slice, each carrying its `batch_index` and `batch_count`. Apply the slices in
order; one slice is not a claim that the batch ended.

## Headers on every delivery

| Header | Value |
| --- | --- |
| `Content-Type` | `application/json` |
| `X-MOD-Event` | the event name |
| `X-MOD-Signature` | `sha256=<hex>` |

`X-MOD-Signature` is HMAC-SHA256 over the exact raw body bytes, keyed by the
endpoint's signing secret (the `secret` from the create response). There is no
delivery-id header and no timestamp header: the only timestamp is the envelope's
`created_at`, and a dedupe key has to be built from the body itself.

## Verifying a delivery

Reject a request whose signature does not match, and treat a stale or repeated
body as untrusted. The recommended window is 5 minutes, with a body-derived
dedupe key (event, created_at, change_type, batch_index and the row ids).

```python
import hashlib
import hmac
import json
from datetime import datetime, timezone

MAX_AGE_SECONDS = 300


def verify_mod_webhook(secret: str, headers, raw_body: bytes,
                       seen: set[str] | None = None,
                       max_age_seconds: int = MAX_AGE_SECONDS) -> dict:
    """Return the event's `data`, or raise. `headers` is a case-insensitive
    mapping; `raw_body` is the bytes exactly as received (do not re-encode)."""
    sig_header = (headers.get("X-MOD-Signature") or "").strip()
    if not sig_header.startswith("sha256="):
        raise ValueError("missing or malformed X-MOD-Signature")
    expected = "sha256=" + hmac.new(
        secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig_header, expected):
        raise ValueError("signature mismatch")

    envelope = json.loads(raw_body.decode("utf-8"))
    if envelope.get("event") != (headers.get("X-MOD-Event") or ""):
        raise ValueError("X-MOD-Event does not match the body")

    created_at = datetime.fromisoformat(envelope["created_at"])
    age = (datetime.now(timezone.utc) - created_at).total_seconds()
    if age > max_age_seconds:
        raise ValueError(f"delivery older than {max_age_seconds}s")

    data = envelope["data"]
    if seen is not None:
        rows = data.get("changes") or []
        key = "|".join([str(data.get("change_type")), str(data.get("batch_index")),
                       str(envelope.get("created_at")),
                       ",".join(str(r.get("resource_id")) for r in rows)])
        if key in seen:
            raise ValueError("duplicate delivery")
        seen.add(key)
    return data
```

Call it with the raw bytes before parsing them yourself:

```python
data = verify_mod_webhook(secret, request.headers, request.get_data(),
                          seen=seen_index)
```

A forged body (same headers, edited `changes`) fails the signature check; a
replay of a delivery you already applied fails the dedupe check; a delivery
whose `created_at` is older than the window fails the age check.

## Fetching the content an event refers to

An event carries ids, never bytes. To pull the file itself, use the App's own
routes (an app key in the `X-API-Key` header, plus the end user's signed
`X-Mod-Assertion`):

- `GET /v1/apps/files/list` — the files the end user may read inside the App's
  allowed folders; each entry carries `content_path`, the exact path to fetch.
- `GET /v1/apps/files/{cog_id}/content` — the bytes, streamed through the API
  by default (`Content-Type`, `Content-Disposition: attachment`,
  `Content-Length` and an `ETag` built from the content hash); add
  `?use_presigned=true` for a short-lived URL (JSON `download_url`) instead.
  A file that must be watermarked is delivered watermarked or refused, never
  as raw bytes; a quarantined file answers 423.

Both are reads only, and both answer with the PERSON's verdict, not the key's.
A signed URL from `use_presigned` is fetched with no credential and expires in
900 seconds; the app-key route itself needs the app key plus the assertion.

### Which host a presigned URL points at

`?use_presigned=true` does NOT return a URL on the API host. The URL is signed
against the object store's browser-facing endpoint, so the hostname is the
storage host, not `api.example.com`. How that host is chosen
(`CORE/API/utils/storage.py`, `_resolve_endpoints`):

| Install | Presigned host |
| --- | --- |
| Dev / multi-tenant platform | `MINIO_PRESIGNED_ENDPOINT` if set, else `MINIO_ENDPOINT`, else derived as `<S3_SUBDOMAIN>.<BASE_DOMAIN>` — a real public hostname, e.g. `s3.example.com` |
| Community Edition compose install | `MINIO_ENDPOINT`, which the shipped compose sets to `${MINIO_PUBLIC_ENDPOINT:-localhost:7070}` — i.e. **`localhost:7070`** unless you set `MINIO_PUBLIC_ENDPOINT` |

A loopback value on the browser-facing names is rejected on the dev platform
(fail-closed: "no browser-facing presigned storage endpoint is configured"),
and the derived default is used instead. On the CE compose the explicit
`localhost:7070` is kept as-is, because versitygw's published port is
reachable from a browser on the same machine.

**What that means for a published app's egress `hosts` list.** The allowlist
grammar (`CORE/API/services/egress_allowlist.py`) accepts `host`,
`host:port`, `*.host`, IPv4 literals and CIDRs; default ports are 80/443.

- On the dev platform, allow the storage host with its port if it has one:
  `s3.example.com` (or `s3.example.com:443`). A wildcard `*.example.com` also
  covers it.
- On a CE install the presigned host is `localhost:7070`. **That host is not
  reachable from a published app at all** — `localhost` inside the app's own
  container is the container, not your machine, and the CE compose binds
  versitygw to `127.0.0.1:7070` by default (`CE_BIND_ADDR`). There is no
  hostname you can add to `hosts` that makes a CE presigned URL fetchable from
  a published app. Do not try: adding `localhost:7070` to the allowlist gets
  you a connection to the wrong machine.

**Recommended for CE installs:** leave `use_presigned` off (the default: the
bytes come back in the response body, streamed through the API host you already allow) —
`GET /v1/apps/files/{cog_id}/content` with the app key plus the end user's
`X-Mod-Assertion`. That request goes to the same public API host the app
already calls, and the API fetches the object internally, so the storage host
never appears in the app's egress policy. Set `MINIO_PUBLIC_ENDPOINT` to a
real DNS name (and publish versitygw on it) if you specifically need
browser-fetchable signed URLs; then allow that host on `hosts`.
