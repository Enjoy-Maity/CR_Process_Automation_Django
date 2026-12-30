# Mail Service

Scope: the Outlook mail queue (Mail Center), the Mail ID Database, and the
`outlook_bridge/` native send path. Code lives in
`cr_process_automation/dashboard/Mail/` and `outlook_bridge/`. See
[`ROLE_ACCESS.md`](ROLE_ACCESS.md) for gating and
[`TEAM_AVAILABILITY.md`](TEAM_AVAILABILITY.md) for the shared Channels setup.

## 1. Models (migration `0016_team_and_mail_models`)

| Model | Purpose |
| --- | --- |
| `MailJob` | One queued mail. `action` (`create`/`send`/`reply`), `to`/`cc`/`bcc`, `subject`, `body`, `body_is_html`, reply fields (reply source/quoted content), `status` (`pending`/`processing`/`done`/`failed`), `retry_count`, `error`/`detail`, `created_by`, timestamps. |
| `MailAttachment` | File attached to a job (owned download-backed). |
| `MailInlineImage` | Inline image referenced by the HTML body (`cid:`). |
| `MailRecipient` | Directory row: scope `domain`/`circle`/`noc` plus `to`/`cc` email lists. Addresses are **casefolded/normalized**; **unique scope**; `active` flag; `updated_by`. |

## 2. Pages

![Mail ID Database with the Outlook bridge status card](images/mail-id-database.png)

- **`/mail/recipients/` - Mail ID Database**: CRUD for the recipient
  directory (domain/circle/noc scope, To/Cc lists, active flag), Validator+
  (`mail_id_database` registry key). It also hosts the **Outlook mail bridge
  check**: the page detects the browser extension (postMessage handshake with
  the content bridge) and the background helper (`GET
  http://127.0.0.1:8765/health`), and when either is missing it offers the
  client-side downloads below. Extension detection only works when the app is
  opened via `127.0.0.1`/`localhost`.

The Mail Center page (`/mail/`) was removed: the mail job APIs are for
backend integrations only and have no UI (`mail_center` stays an `api_only`
registry entry so its API gate keeps working).

### Client bridge downloads

| Endpoint | Contract |
| --- | --- |
| `GET /mail/client-bridge/downloads/` | JSON: `extension`/`package` `{url, available}`, `helper_health_url`, `loopback_only`. |
| `GET /mail/client-bridge/extension.zip` | The browser extension alone (`outlook_bridge/extension/`), zipped on demand. |
| `GET /mail/client-bridge/client.zip` | Client package: allowlisted files only (`PACKAGE_ALLOWLIST` in `dashboard/Mail/bridge.py`) - `CLIENT_GUIDE.md`, the extension, `installer/` (GUI + core), `local_helper/helper.py`, `native_host.py`, `install.ps1`/`uninstall.ps1` and the double-click `Install-OutlookBridge.cmd`/`Uninstall-OutlookBridge.cmd`; developer files (README, host manifest template, `run_host.bat`) are excluded. |

All three are Validator+ JSON-gated and return `404` JSON when
`outlook_bridge/` is not deployed next to the Django project.

## 3. APIs

| Endpoint | Contract |
| --- | --- |
| `GET /api/mail/jobs/` | Lists the requesting user's jobs (`?status=` filter); Admin sees all users' jobs. |
| `POST /api/mail/jobs/` | Multipart create: fields + attachment uploads; data-URI inline images are extracted from the HTML body into `MailInlineImage` rows. Returns the queued job. |
| `GET /api/mail/jobs/<pk>/payload/` | Full job payload for the bridge; **attachments are hydrated to `data_b64`** by the server because the native host downloads URLs without the user's cookies. Ownership-checked. |
| `POST /api/mail/jobs/<pk>/claim/` | **Atomic `pending → processing` CAS.** A worker claims a job; claims older than the **10-minute stale lease** are reclaimed. A job already owned by a live worker returns **409**. |
| `POST /api/mail/jobs/<pk>/result/` | **`processing → done/failed` CAS only.** Late results (job already terminal) get **409**; a terminal state is never overwritten. |
| `GET /api/mail/jobs/<pk>/attachments/<att_pk>/`, `.../inline-images/<img_pk>/` | Ownership-checked binary downloads. |
| `GET/POST /api/mail/recipients/`, `GET/PUT/DELETE /api/mail/recipients/<pk>/` | Directory CRUD with validation (normalized emails, unique scope). |

## 4. Queue lifecycle

```text
compose → POST /api/mail/jobs/ (pending)
        → page dispatcher picks ONE job at a time
        → claim (pending → processing; 10-min stale-lease reclaim; 409 if owned)
        → payload (data_b64 attachments)
        → bridge sends via Outlook COM
        → result (processing → done | failed; late results 409)
```

- The **page dispatches one job at a time**, so Outlook is never asked to
  send concurrently.
- A request that **times out is never retried** — no double-send is possible
  even if the bridge hangs or the tab reloads; the job stays `processing`
  until its lease goes stale, and a late result is refused.

## 5. `outlook_bridge/` architecture

The send path is a **client COM** architecture — the user's own Outlook
profile sends the mail; the server only queues.

| Piece | Role |
| --- | --- |
| Extension content bridge + background service worker | Page ↔ extension `postMessage` protocol `outlook-native-bridge` / `outlook-native-bridge-result`; the service worker drives the native host. |
| `native_host.py` | Outlook COM logic (creates/replies/sends with attachments and inline images). |
| Install / uninstall PowerShell scripts | Registers the native messaging host (legacy/manual path). |
| `installer/outlook_bridge_installer.py` | GUI/`--silent` installer: detects Chromium browsers, registers the native host for each selected one, adds the helper to sign-in startup, starts it and checks `/health`. |
| `local_helper/helper.py` | Fallback HTTP helper on `127.0.0.1:8765`, used **only when the bridge is unavailable**; loopback/private origins only unless `OUTLOOK_HELPER_ALLOWED_ORIGINS` is set. |

```mermaid
sequenceDiagram
    participant U as User browser
    participant E as Extension
    participant N as Native host
    participant O as Outlook COM
    participant H as Local helper :8765
    U->>E: postMessage(outlook-native-bridge)
    E->>N: sendNativeMessage(payload)
    N->>O: create / send / reply
    O-->>N: result
    N-->>E: JSON response
    E-->>U: postMessage(result)
    alt extension or native host unavailable
        U->>H: POST /mail-task (fallback only)
        H->>O: same COM code
        O-->>H: result
        H-->>U: JSON response
    end
```

Install/uninstall steps and prerequisites: see
[`outlook_bridge/README.md`](../outlook_bridge/README.md).

## 6. Security controls

- **Ownership checks** on every job, attachment and inline-image endpoint;
  Admin-only visibility into other users' queues.
- **Upload caps**: 25 MB per file, 50 MB total per job, max 20 attachments +
  inline images.
- **Magic-byte image validation** for inline images (png/jpeg/gif/webp only
  — declared content type is not trusted).
- Inline images are served with `X-Content-Type-Options: nosniff` and a **CSP
  sandbox**; the HTML preview iframe is sandboxed too.
- Email validation on compose and on `MailRecipient` CRUD (casefolded,
  normalized, unique scope).
- Realtime job updates go to **per-user WebSocket groups**
  (`mail_jobs_user_<id>`) plus an admin group — no other user's content is
  ever broadcast to another user's group.

## 7. Troubleshooting

| Symptom | Check |
| --- | --- |
| Job stuck in `pending` | No bridge available (extension not installed / helper not running). Bridge status panel on `/mail/` shows the state; install per `outlook_bridge/README.md`. |
| Job stuck in `processing` | Worker died after claim. The 10-minute stale lease lets the next dispatch reclaim it; a late result is refused with 409. |
| `409` on claim | Another tab/worker owns the job (lease active). |
| Mail never sent, no error | Check the job's `error`/`detail` fields via the queue panel and Outlook on the client machine (dialog waiting for confirmation, send/receive not enabled). |
| Attachment missing in the sent mail | Upload caps exceeded (25 MB/file, 50 MB total, 20 files) — the create call rejected it; check the compose response. |
| Recipient list not offering an address | The `MailRecipient` row is inactive or the scope does not match; fix it in the Mail ID Database. |
