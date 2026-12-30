# Outlook Bridge (CR Process Automation)

Client-side bridge that lets a CR Process Automation web page execute mail jobs in
**classic desktop Outlook** on the **user's Windows PC**. It is self-contained and
is **not** imported by the Django server.

> **Where it must run:** on the Windows machine where the browser and classic
> desktop Outlook run. It uses Outlook COM (`pywin32`), which only works in that
> user's interactive Windows session (not Session 0 / Windows Service / headless
> container, and not Microsoft "New Outlook", which has no COM API).

## Layout

| Path | Purpose |
| --- | --- |
| `CLIENT_GUIDE.md` | Plain-language setup guide for non-technical users (shipped in the client download). |
| `extension/` | Chrome/Edge MV3 extension (`manifest.json`, `background.js`, `content_bridge.js`, `icons/`). Name/description updated for CR Process Automation; pinned `key` unchanged. |
| `native_host/` | `native_host.py` (all Outlook COM logic), `install.ps1` / `uninstall.ps1` (plus double-clickable `Install-OutlookBridge.cmd` / `Uninstall-OutlookBridge.cmd`), host manifest template `com.example.outlook_draft_helper.json`, and a portable `run_host.bat`. |
| `local_helper/` | `helper.py`: loopback HTTP service on `127.0.0.1:8765` reusing `../native_host/native_host.py`. Only loopback/private-network page origins are trusted unless `OUTLOOK_HELPER_ALLOWED_ORIGINS` is set. |
| `installer/` | `outlook_bridge_installer.py` (tkinter GUI plus `--silent` CLI) and `installer_core.py`: detects Chrome-based browsers, copies the payload to `%LOCALAPPDATA%\CRProcessAutomation\OutlookBridge`, registers the native host for each selected browser (Chrome, Edge, Brave, Vivaldi, Opera, Chromium), and keeps the helper running at sign-in. |

## Quick install (client PC)

```powershell
# GUI: pick browsers, install, open the extension pages
python outlook_bridge\installer\outlook_bridge_installer.py

# Unattended (IT / packaging)
python outlook_bridge\installer\outlook_bridge_installer.py --silent
python outlook_bridge\installer\outlook_bridge_installer.py --silent --uninstall
```

The installer writes a per-user startup entry
(`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`,
value `CRProcessAutomationOutlookHelper`) that launches the helper with
`pythonw.exe` (no console window), starts it immediately, and prints the
helper's `/health` response. Loading the unpacked extension is still done in
each browser (`chrome://extensions` -> Developer mode -> Load unpacked).

## Architecture and routing rules

```
Django page (in the user's browser on the client PC)
   │
   │ 1) Preferred: extension bridge
   ├─ window.postMessage("outlook-native-bridge", { id, payload })
   │      └─ content_bridge.js  ──chrome.runtime.sendMessage──►  background.js (service worker)
   │                                                                 │
   │                                              chrome.runtime.sendNativeMessage
   │                                                                 ▼
   │                                          native host com.example.outlook_draft_helper
   │                                          (stdio, 4-byte length-prefixed JSON)
   │                                                                 │
   └─ 2) Fallback: ONLY if extension / native host is unreachable    ▼
          (bridgeUnavailable === true, timeout, or not injected)   Outlook COM (Outlook.exe)
          │
          └─ fetch POST http://127.0.0.1:8765/mail-task
                 └─ local_helper/helper.py (GET /health for probing)
                        └─ native_host.handle(payload)
                               └─ Outlook COM (Outlook.exe)
```

```mermaid
flowchart TD
    Page["Django page in the user's browser"] --> Ext{"Extension bridge available?"}
    Ext -- yes --> Content["content_bridge.js"]
    Content --> Bg["background.js service worker"]
    Bg --> Host["Native host com.example.outlook_draft_helper"]
    Host --> Com["Outlook COM (Outlook.exe)"]
    Ext -- "no: bridgeUnavailable" --> Helper["Local helper 127.0.0.1:8765"]
    Helper --> Com
    Com --> Result["Draft / send / reply result"]
    Result --> Page
```

**Never retry through the helper when a job returns `ok: false`.** Both routes run
the same COM code (`native_host.run_mail_task_guarded`). `content_bridge.js` sets
`bridgeUnavailable: true` only when the extension/native host never produced a job
result (Chrome `runtime.lastError`, no response, invalidated extension context, or
page-side timeout). An `ok: false` response with `bridgeUnavailable: false` came
from Outlook/COM itself — retrying could create a duplicate draft or send mail twice.

Timeouts: native host waits 25 s for Outlook startup and 140 s total per job;
`background.js` gives up after 150 s. Use a page-side extension timeout of at least
**180 s** (same as the demo).

## Payload contract (unchanged from the demo)

`payload` is a JSON object (max native message 64 MB; helper HTTP body max 200 MB):

| Field | Type / default | Notes |
| --- | --- | --- |
| `action` | `"create"` \| `"send"` \| `"reply"` (default `"create"`) | `"create"` opens a draft window (`Display`), `"send"` calls `Send()` immediately, `"reply"` builds a reply on an existing mail. Also `native_host.handle({"action": "ping"})` returns health info. |
| `to`, `cc`, `bcc` | string (`""`) | `;` or `,` separated addresses/names. For `reply`, merged per `recipient_mode`; own addresses removed from To/Cc. For `create`/`send`, `to`, `subject`, or `body` must be non-empty. |
| `subject` | string (`""`) | Replaces subject on create/send/reply when non-empty (reply otherwise keeps Outlook's `RE: ...`). Also used for reply search when needed. |
| `body` | string (`""`) | Plain text or HTML body. |
| `html` | bool (`false`) | Treat `body` as HTML. Auto-enabled when `inline_images` materializes items. For `reply`, prepended above Outlook's quoted original. |
| `attachments` | list | Items `{"name": "file.pdf", "url": "https://..."}` **or** `{"name": "file.pdf", "data_b64": "<base64>"}`. |
| `inline_images` | list | Items `{"name": "logo.png", "content_id": "logo1", "content_type": "image/png", "url": "..." \| "data_b64": "..."}` referenced as `<img src="cid:logo1">`. |
| `in_reply_to` | string (`""`) | Internet Message-ID (containing `@`) or a subject fallback for `reply`. Required unless `subject` is set for `reply`. |
| `reply_target` | `"current"` \| `"search"` (default `"current"`) | `"current"` = active explorer selection or open inspector item, then mailbox search fallback. |
| `reply_match` | `"message_id"` \| `"subject"` (default `"message_id"`) | Preferred search order during mailbox search; falls back to the other strategy. |
| `subject_match` | `"endswith"` \| `"startswith"` \| `"contains"` \| `"exact"` (default `"endswith"`) | Subject matching after stripping `RE:`/`FW:` prefixes. |
| `reply_within_days` | int (default `7`) | Recency window for subject search in Inbox (+subfolders), Sent Items, Drafts. |
| `reply_mode` | `"reply"` \| `"reply_all"` (default `"reply"`) | Calls Outlook `Reply()` or `ReplyAll()`. |
| `recipient_mode` | `"keep"` \| `"add"` \| `"replace"` (default `"keep"`) | How form `to`/`cc`/`bcc` combine with the original recipients and sender. |

Notes on remote URLs: `url` attachments/images are downloaded **from the client
PC** with `urllib` (`timeout=15`) and **no browser cookies/auth headers**. If a
Django media URL requires login or is only reachable on the server, send `data_b64`
instead (or a pre-signed/reachable URL). Files are written to `%TEMP%\outlook_host_*`
and deleted after the task.

Responses:
- Success: `{"ok": true, "message": "...", "to": "...", "subject": "..."}` (`reply` returns `message` describing the matched original).
- Job/COM failure: `{"ok": false, "error": "..."}`.
- Over HTTP helper: request errors return HTTP `400`/`403`/`404`/`413`; mail-task failures return HTTP `200` with `{"ok": false, "error": "..."}`. Always check `data.ok`, not only `resp.ok`.

### Page ↔ bridge wiring (for the Django page)

The page never imports native code; it talks to `content_bridge.js` via
`window.postMessage` and to the helper via `fetch`:

- Content script presence: `document.documentElement.dataset.outlookBridge === "1"`
  and message `{ channel: "outlook-native-bridge-ready" }` (page may broadcast
  `{ channel: "outlook-native-bridge-ping" }` to re-trigger `ready`).
- Request: `window.postMessage({ channel: "outlook-native-bridge", id, payload }, "*")`
  (`id` must be unique/non-empty).
- Reply: `{ channel: "outlook-native-bridge-result", id, ok, bridgeUnavailable, response, error }`.

Minimal dispatcher (keep this fallback semantics in the later page wiring):

```js
const HELPER = "http://127.0.0.1:8765";

function sendViaExtension(payload, timeoutMs = 180000) {
  return new Promise((resolve, reject) => {
    const id = crypto.randomUUID ? crypto.randomUUID() : String(Date.now() + Math.random());
    const timer = setTimeout(() => {
      window.removeEventListener("message", onMsg);
      reject(Object.assign(new Error("Extension timed out"), { bridgeUnavailable: true }));
    }, timeoutMs);
    function onMsg(event) {
      const d = event.data;
      if (event.source !== window || !d || d.channel !== "outlook-native-bridge-result" || d.id !== id) return;
      window.removeEventListener("message", onMsg);
      clearTimeout(timer);
      if (d.ok) resolve(d.response);
      else reject(Object.assign(new Error(d.error || "Bridge failed"), { bridgeUnavailable: d.bridgeUnavailable === true }));
    }
    window.addEventListener("message", onMsg);
    window.postMessage({ channel: "outlook-native-bridge", id, payload }, "*");
  });
}

async function sendViaHelper(payload) {
  const health = await fetch(`${HELPER}/health`, { cache: "no-store" }).then(r => r.json());
  if (!health.ok) throw new Error("Local helper is not healthy");
  const resp = await fetch(`${HELPER}/mail-task`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  const data = await resp.json();
  if (!resp.ok || data.ok === false) throw new Error(data.error || `HTTP ${resp.status}`);
  return data;
}

async function runClientMailTask(payload) {
  const detected = document.documentElement.dataset.outlookBridge === "1";
  if (!detected) return sendViaHelper(payload);
  try {
    return await sendViaExtension(payload);
  } catch (err) {
    if (!err.bridgeUnavailable) throw err; // real Outlook result: never retry
    return sendViaHelper(payload);         // bridge unreachable: safe fallback
  }
}
```

## Compatibility with `OutlookNativeBridge-1.1.0`

This folder intentionally preserves everything on the wire that the deployed
client package depends on:

| Item | Value (identical to 1.1.0) |
| --- | --- |
| Extension `key` / ID | `acciccdpiddkkoehcmdcocajbffjnlec` (`key` pinned in `extension/manifest.json`) |
| Native host name | `com.example.outlook_draft_helper` |
| Native manifest `allowed_origins` | `["chrome-extension://acciccdpiddkkoehcmdcocajbffjnlec/"]` |
| Helper address / endpoints / identity | `http://127.0.0.1:8765`, `GET /health` (`service: "outlook-local-helper"`, `version: "1.1.0"`), `POST /mail-task` |
| Single-instance mutex | `Local\OutlookNativeBridgeHelper` (shared with `OutlookHelper.exe`) |
| Payload, reply logic, postMessage channels | Identical COM logic and channel strings |

Differences (non-breaking):
- Manifest `name`/`description` and this README refer to CR Process Automation.
- Logs for source runs default to `%LOCALAPPDATA%\OutlookBridge\` instead of the
  package's `%LOCALAPPDATA%\OutlookNativeBridge\` (both are env-overridable).
- Source `helper.py` is not registered in `HKCU\...\Run`; `install.ps1` only manages
  `com.example.outlook_draft_helper` native messaging entries and files in its
  `InstallDir` (default `%LOCALAPPDATA%\OutlookBridge`).

Coexistence rules:
1. **One extension per pinned ID per browser profile.** Chrome/Edge identify an
   unpacked extension by its `key`. If the 1.1.0 `Outlook Native Bridge` extension
   is already loaded, either keep using it (it is 100% wire-compatible with this
   bridge) or remove/disable it before choosing **Load unpacked** on
   `outlook_bridge\extension`. Do not run both side by side.
2. **One native host registration per name/hive.** Running `native_host\install.ps1`
   overrides `HKCU` (or `HKLM` with `-Machine`) `com.example.outlook_draft_helper`
   entries that pointed at `OutlookNativeHost.exe`. To switch back to the packaged
   exe host, re-run `OutlookNativeBridge-1.1.0\Install-OutlookBridge.ps1`.
3. **Only one process can serve `127.0.0.1:8765` at a time.** The 1.1.0 package starts
   `OutlookHelper.exe` at sign-in (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`
   value `OutlookNativeBridgeHelper`). Before running `helper.py` from source, stop
   `OutlookHelper.exe` (the shared mutex/port would otherwise make the source helper
   exit immediately):
   ```powershell
   Get-Process OutlookHelper -ErrorAction SilentlyContinue | Stop-Process -Force
   # Optional: prevent the packaged exe from auto-restarting at next sign-in while testing source:
   # Remove-ItemProperty -Path "HKCU:\Software\Microsoft\Windows\CurrentVersion\Run" -Name OutlookNativeBridgeHelper
   ```

## Install and run from source

Prerequisites on the client PC:
- Classic desktop Outlook installed, configured with the user's mailbox, and working.
- Python 3.13+ with `pywin32` (this repo's `pyproject.toml` already includes `pywin32`
  on Windows; install into the project venv or pass any venv with pywin32).
  Verify: `& "<python>" -c "import pythoncom, win32com.client"`.

### 1. Load the extension (Chrome / Edge)

1. Open `chrome://extensions` (Chrome) or `edge://extensions` (Edge).
2. Enable **Developer mode**.
3. Click **Load unpacked** and select `<repo>\outlook_bridge\extension`.
4. Confirm the extension ID on the card is **`acciccdpiddkkoehcmdcocajbffjnlec`**.
   (If a 1.1.0 extension with that ID is already listed, remove it first or use it
   as-is — see coexistence rule 1.)

### 2. Register the native host (for Path 1)

In PowerShell from the `native_host` folder:

```powershell
cd outlook_bridge\native_host
.\install.ps1 -PythonPath "C:\path\to\CR_Process_Automation_Django\.venv\Scripts\python.exe"
```

- Default launcher: `run_host.bat` in `%LOCALAPPDATA%\OutlookBridge` (`-UseBat` is
  the default). Avoids endpoint-security blocks on freshly compiled unsigned exes.
- `-CompileExe`: compiles `native_host_launcher.exe` (hidden console) via `Add-Type`.
  Tracked source files in `native_host\` are never modified.
- `-InstallDir "D:\Tools\OutlookBridge"`: custom folder for launcher, generated
  manifest, and default native host log.
- `-Machine`: writes `HKLM` (Chrome/Edge machine-wide native messaging) instead of
  `HKCU`. Requires **Run as Administrator**. Use when policy
  `NativeMessagingUserLevelHosts=0` blocks per-user hosts.
- Uninstall: `.\uninstall.ps1` (add `-Machine` if installed with `-Machine`, and
  pass the same `-InstallDir` if customized). It only removes registry entries
  pointing at this install's manifest, never touches `OutlookHelper.exe` or its
  startup entry, and leaves log files. If an old `1.1.0` registration was
  overwritten, re-run the 1.1.0 `Install-OutlookBridge.ps1` to restore it.

Manual/template files (only needed without `install.ps1`): the checked-in
`com.example.outlook_draft_helper.json` is a **template** whose `path`
(`C:\OutlookBridge\run_host.bat`) is a placeholder. If registering manually,
replace `path` with the absolute path to `run_host.bat` (or an `.exe` launcher) and
point the Chrome/Edge `NativeMessagingHosts\com.example.outlook_draft_helper`
registry default value at that manifest. The checked-in `run_host.bat` runs
`native_host.py` next to itself using `OUTLOOK_BRIDGE_PYTHON` (or `python` on PATH).

### 3. Run the local helper from source (for Path 2 / fallback)

```powershell
# Stop the packaged OutlookHelper.exe first if OutlookNativeBridge-1.1.0 is installed:
Get-Process OutlookHelper -ErrorAction SilentlyContinue | Stop-Process -Force

# Optional but recommended in production (see Security notes):
$env:OUTLOOK_HELPER_ALLOWED_ORIGINS = "http://127.0.0.1:8000,http://localhost:8000"

& "C:\path\to\CR_Process_Automation_Django\.venv\Scripts\python.exe" outlook_bridge\local_helper\helper.py
```

- Serves `GET http://127.0.0.1:8765/health` and `POST http://127.0.0.1:8765/mail-task`
  on **127.0.0.1 only**. Pass `--background` only as a no-op marker (it is ignored by
  `helper.py` and supported for parity with the packaged exe).
- Imports COM logic from `..\native_host\native_host.py` by prepending that folder to
  `sys.path` (when run from source). When the helper handles a task, COM is initialized
  on the worker thread and `native_host.py` logs to `OUTLOOK_HOST_LOG_PATH`, which
  `helper.py` defaults to `<helper log dir>\native_host.log`.
- Keep this console/process running while testing. It must run as the **same
  interactive Windows user** as Outlook and the browser.

## Extending content-script matches for a LAN host

By default `manifest.json` injects `content_bridge.js` only into:

```json
["http://127.0.0.1/*", "http://localhost/*", "https://127.0.0.1/*", "https://localhost/*"]
```

If users open the CR app via a LAN name or IP (e.g. `http://cr-app.internal:8000/`
or `http://192.168.10.25:8000/`), the extension will not inject there (the helper
fallback can still work from any origin allowed by CORS). To enable Path 1 there:

1. Edit `outlook_bridge\extension\manifest.json` → `content_scripts[0].matches` and
   add match patterns **without port numbers** (Chrome match patterns omit ports and
   match any port on that host):
   ```json
   "matches": [
     "http://127.0.0.1/*",
     "http://localhost/*",
     "https://127.0.0.1/*",
     "https://localhost/*",
     "http://cr-app.internal/*",
     "http://192.168.10.25/*"
   ]
   ```
   Wildcards such as `"http://*.corp.example.com/*"` also work. Do **not** write
   `http://192.168.10.25:8000/*` — Chrome rejects ports in match patterns.
2. Do **not** change `"key"`; the extension ID and `allowed_origins` stay valid.
3. Click **Reload** on `chrome://extensions` / `edge://extensions`, then refresh
   (F5) the CR app tab. Verify in DevTools console:
   `document.documentElement.dataset.outlookBridge === "1"`.

When the browser calls `http://127.0.0.1:8765` from a non-loopback page origin,
`helper.py` already answers CORS preflights and `Access-Control-Request-Private-Network: true`
with `Access-Control-Allow-Private-Network: true`. Chrome's **Local Network Access**
permission/prompt (or enterprise policy controlling local network requests) may
still require user approval on newer Chrome/Edge versions.

## Security notes

- **Loopback-only HTTP:** `helper.py` binds exclusively to `HOST = "127.0.0.1"`,
  `PORT = 8765` (constants in code, not env-overridable to `0.0.0.0`). The native
  host uses stdin/stdout pipes owned by the browser. Remote machines cannot call
  port 8765 over the network; only web pages/processes on the client PC can.
- **Origin allowlist env (`OUTLOOK_HELPER_ALLOWED_ORIGINS`):** comma-separated
  browser origins (`scheme://host:port`, no trailing slash). When set, browser
  requests with an unlisted `Origin` header get HTTP `403 {"ok": false, "error": "origin not allowed"}`.
  Example:
  `http://127.0.0.1:8000,http://localhost:8000,http://cr-app.internal`
  - Unset/empty = allow any origin (demo default) for compatibility with any port.
    **Set it explicitly on shared/production machines.**
  - Requests with **no** `Origin` header (e.g. `curl`, PowerShell, local scripts)
    are not blocked by `ALLOWED_ORIGINS`; loopback binding is the boundary there.
- **Native host allowlist:** only extension ID `acciccdpiddkkoehcmdcocajbffjnlec` is
  in `allowed_origins`, so other browser extensions cannot invoke it. Keep `key`
  unchanged and do not add unknown origins to `allowed_origins`.
- **Environment variables must be inherited by the browser/helper process.** A
  `$env:...` set in one PowerShell window only affects children of that window.
  For the native host (launched by Chrome/Edge) or a logon-started helper, set
  persistent User environment variables and restart Chrome/Edge (or sign out/in):
  ```powershell
  [Environment]::SetEnvironmentVariable("OUTLOOK_HELPER_ALLOWED_ORIGINS", "http://cr-app.internal", "User")
  [Environment]::SetEnvironmentVariable("OUTLOOK_HOST_LOG_DIR", "D:\Logs\OutlookBridge", "User")
  ```
- **`action: "send"` sends real mail immediately.** `create` and `reply` display a
  compose window for review; `send` calls `mail.Send()` without opening a window.
  Outlook Object Model Guard or org Group Policy may show a security prompt or
  block programmatic sends.
- **URL fetching is server-side-from-the-client:** any job can cause `urlopen` to
  fetch an `attachments[].url` / `inline_images[].url` from the client PC. Treat
  job payloads as trusted application output and prefer `data_b64` for private files.

### Environment variables reference

| Variable | Used by | Meaning |
| --- | --- | --- |
| `OUTLOOK_HELPER_ALLOWED_ORIGINS` | `local_helper/helper.py` | Comma-separated origin allowlist (unset = any origin). |
| `OUTLOOK_HELPER_LOG_DIR` | `local_helper/helper.py` | Helper log directory (default `%LOCALAPPDATA%\OutlookBridge`, or next to frozen exe). Also becomes default `native_host.log` dir for helper-run jobs. |
| `OUTLOOK_HOST_LOG_PATH` | `native_host/native_host.py` | Full file path for native host log (overrides `OUTLOOK_HOST_LOG_DIR` and default). |
| `OUTLOOK_HOST_LOG_DIR` | `native_host/native_host.py` | Directory for `native_host.log` when run directly via browser/native messaging. |
| `OUTLOOK_BRIDGE_PYTHON` | `run_host.bat` (checked-in portable template only) | Python executable used when running the template `.bat` directly instead of `install.ps1`. |

## Troubleshooting

| Symptom | Likely cause and fix |
| --- | --- |
| `Access to the native messaging host was disabled by the system administrator` | Policy `NativeMessagingUserLevelHosts=0`. Either install with `install.ps1 -Machine` from elevated PowerShell, or rely on the local helper fallback (Path 2). |
| `Specified native messaging host not found` / extension times out | Native host not registered for that browser/hive, or HKLM and HKCU both define `com.example.outlook_draft_helper` pointing to different manifests. Check `HKCU:\Software\Google\Chrome\NativeMessagingHosts\com.example.outlook_draft_helper` (and `HKLM:` / Edge equivalents) and the manifest's `path`. Run `uninstall.ps1` / `install.ps1` cleanly. |
| Extension loaded but ID is not `acciccdpiddkkoehcmdcocajbffjnlec` | `key` in `manifest.json` was changed. Restore the pinned `key` (already set here) and reload the extension. |
| Another extension with the same ID is already installed | 1.1.0 unpacked extension is loaded from `%LOCALAPPDATA%\OutlookNativeBridge\OutlookNativeBridge-extension` or another folder. Keep using it (compatible) or remove it before loading ours. |
| Source `helper.py` starts and immediately exits (`Another Outlook local helper is already running` or port 8765 bind error) | Packaged `OutlookHelper.exe` is running. Stop it (`Get-Process OutlookHelper \| Stop-Process -Force`) and optionally remove/disable its HKCU `Run` value `OutlookNativeBridgeHelper`. Check port with `Get-NetTCPConnection -LocalPort 8765 -ErrorAction SilentlyContinue`. |
| `pywin32` missing / `Outlook COM initialization failed` / `No module named pythoncom` | Wrong Python used. Re-run `install.ps1 -PythonPath <venv python>` and launch helper with the same venv. Install: `<venv python> -m pip install pywin32`. |
| Extension not detected on a LAN URL (`dataset.outlookBridge` undefined) | URL doesn't match `content_scripts[0].matches`. Add host match pattern without a port, reload extension, refresh page. Or just use the helper fallback (no content script needed). |
| Helper returns HTTP `403 origin not allowed` | `OUTLOOK_HELPER_ALLOWED_ORIGINS` is set and doesn't include the exact page origin (including scheme and port). Add it, then restart the helper with the updated environment. |
| Browser blocks `fetch` to `http://127.0.0.1:8765` from an HTTPS/LAN page | Local Network Access / Private Network Access prompt or policy. Approve the site's local-network permission in the browser, and set `OUTLOOK_HELPER_ALLOWED_ORIGINS` to that page origin (also confirms CORS headers are returned for it). |
| `Outlook did not respond within 25 seconds` / `still busy after 140 seconds` | Outlook is showing a modal dialog (first-run, password prompt, Object Model Guard) or a hidden zombie `OUTLOOK.EXE` is hung. Check the user's desktop, dismiss dialogs, or restart Outlook from Task Manager. Do not retry a non-`bridgeUnavailable` failure blindly. |
| `Original message not found` on reply | `reply_target` defaulted to `current` with nothing usable selected, and message-id/subject search found nothing in Inbox/Sent/Drafts within `reply_within_days`. Select the mail in Outlook or supply a precise `subject` (and optionally `subject_match`) / `in_reply_to`. `reply` never falls back to a brand-new draft. |
| Attachments / inline images missing or task errors | `url` could not be fetched from the client PC within 15 s (auth required or server-only hostname). Send `data_b64` payloads or client-reachable URLs. |
| Logs not appearing where expected | Check persistent env vars (`OUTLOOK_HOST_LOG_PATH`, `OUTLOOK_HOST_LOG_DIR`, `OUTLOOK_HELPER_LOG_DIR`). Logs default to `%LOCALAPPDATA%\OutlookBridge\` (`helper.log`, `native_host.log`) when running from source. `helper.log` rotates to `helper.log.old` above 2 MB. |
