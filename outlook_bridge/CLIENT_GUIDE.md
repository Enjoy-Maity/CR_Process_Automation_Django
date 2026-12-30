# Outlook Bridge - Client Setup Guide

This guide is written for the person using the CR Process Automation app on a
work PC. No technical background is needed - just follow the steps in order.

## What this is and why you need it

The app can prepare mails (draft, send, reply) for you, but it never sends mail
from the server. The actual mail is created in **your own Outlook**, on your
own PC, so it goes out from your account with your normal signature and
threading.

For that, two small pieces run on your PC:

| Piece | What it is | Why it is needed |
| --- | --- | --- |
| Background helper | A small program that talks to Outlook | It is the "hands" that create the draft or send the mail in Outlook |
| Browser extension | A small add-on for Chrome or Edge | It is the "bridge" between the app page and the helper |

```mermaid
flowchart LR
    App["CR Process Automation page<br/>in your browser"] --> Ext["Browser extension"]
    Ext --> Helper["Outlook helper<br/>on your PC"]
    Helper --> Outlook["Your Outlook"]
```

Everything stays on your PC: the helper only listens on `127.0.0.1` (your own
machine) and has no internet access of its own.

## Before you start

- Windows 10 or 11, with **classic Outlook** installed and signed in at least once.
- **Chrome** or **Edge** as your browser.
- This package folder (the one containing this guide).

## Step 1 - Install the background helper

1. Open the `installer` folder in this package.
2. Double-click **`outlook_bridge_installer.cmd`** (or run
   `python outlook_bridge_installer.py`).
   - If Windows shows a blue "Windows protected your PC" box, click
     **More info** then **Run anyway** (the program is unsigned, like many
     internal tools).
3. Tick the browsers you use, keep **"Start the Outlook helper automatically
   at Windows sign-in"** enabled, and click **Install**.
4. The app copies the bridge files, registers the helper for the selected
   browsers and starts it. The log shows "Helper running" when it is up.

Why: this installs the helper and tells Windows to keep it running in the
background, so you never have to start it by hand.

## Step 2 - Add the browser extension

1. In the installer click **Open extension pages** (or go to
   `chrome://extensions` / `edge://extensions` yourself).
2. Turn on **Developer mode** (a switch in the top-right corner).
3. Click **Load unpacked**.
4. Select the `extension` folder - the installer shows its exact path and the
   **Open extension folder** button opens it.
5. The "CR Process Automation - Outlook Bridge" card appears - leave it enabled.

Why: browsers only allow extensions you added yourself when they are loaded
like this; it takes one minute and only has to be done once per browser.

## Step 3 - Check that it works

1. Open the CR app in the same browser and go to **Mail → Mail ID Database**.
2. Look at the **Outlook mail bridge** card at the top:
   - **Browser extension** - green dot when the extension is active.
   - **Background helper** - green dot when the helper answers on your PC.
3. If a dot is red, click **Re-check** once. Still red? See the table below.

## What the Mail ID Database is for

It keeps the To/Cc mail addresses your team uses, grouped by **domain**,
**circle** and **NOC**. When the app prepares a mail for a domain/circle/NOC,
it takes the addresses from this table - so you only update addresses in one
place instead of retyping them into every mail.

- **Add Recipient Mapping** - creates a new row (domain, circle, NOC, To, Cc).
- **Reload** - re-reads the table from the server.
- **Filter** - quickly finds a row by domain, circle, NOC or address.
- Separate several addresses with commas, semicolons or new lines.

## Troubleshooting

| What you see | What to do |
| --- | --- |
| Extension dot is red | Check `chrome://extensions` (or `edge://extensions`) that "Outlook Native Bridge" is enabled. If it is missing, redo Step 2. |
| Helper dot is red | The helper is not running. Sign out and back in to Windows, or ask IT to run `Install-OutlookBridge.cmd` again. |
| Both dots green, but nothing happens in Outlook | Open classic Outlook once and sign in, then try again. "New Outlook" does not work - use classic Outlook. |
| You opened the app from a different address | The extension only works on `127.0.0.1` or `localhost` pages. Open the app via one of those addresses. |
| Drafts open but are not sent | Some Outlook setups ask you to confirm sending - accept the prompt in Outlook. |

## Uninstalling

1. Open the installer and click **Uninstall** (removes the browser registrations,
   the sign-in startup entry and stops the helper). Or run
   `python outlook_bridge_installer.py --silent --uninstall`.
2. Remove the extension in `chrome://extensions` (or `edge://extensions`).
