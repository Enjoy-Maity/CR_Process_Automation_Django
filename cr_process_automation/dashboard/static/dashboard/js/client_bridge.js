/*
 * Outlook mail bridge check for the Mail pages.
 *
 * Detects (a) the browser extension via the same window.postMessage handshake
 * the content bridge uses and (b) the local background helper on
 * http://127.0.0.1:8765. When something is missing it offers the client-side
 * downloads served by the Django endpoints.
 *
 * Usage: a container with [data-client-bridge] and the data-* download URLs;
 * optional [data-bridge-recheck] button and [data-bridge-status] output node.
 */
(() => {
  "use strict";

  const PING = "outlook-native-bridge-ping";
  const READY = "outlook-native-bridge-ready";
  const HELPER_URL = "http://127.0.0.1:8765/health";
  const LOOPBACK_HOSTS = ["127.0.0.1", "localhost", "[::1]", "::1"];

  const isLoopback = LOOPBACK_HOSTS.includes(window.location.hostname);

  function detectExtension(timeoutMs) {
    return new Promise((resolve) => {
      if (!isLoopback) {
        resolve(false);
        return;
      }
      if (document.documentElement.dataset.outlookBridge === "1") {
        resolve(true);
        return;
      }
      let settled = false;
      const finish = (ok) => {
        if (settled) return;
        settled = true;
        window.removeEventListener("message", onMessage);
        resolve(ok);
      };
      const onMessage = (event) => {
        if (event.source !== window || !event.data) return;
        if (event.data.channel === READY) finish(true);
      };
      window.addEventListener("message", onMessage);
      try {
        window.postMessage({ channel: PING }, window.location.origin);
      } catch (err) {
        finish(false);
        return;
      }
      window.setTimeout(
        () => finish(document.documentElement.dataset.outlookBridge === "1"),
        timeoutMs || 2000
      );
    });
  }

  async function detectHelper(timeoutMs) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), timeoutMs || 2500);
    try {
      const resp = await fetch(HELPER_URL, {
        mode: "cors",
        cache: "no-store",
        signal: controller.signal,
      });
      if (!resp.ok) return false;
      const data = await resp.json();
      return Boolean(data && data.ok === true);
    } catch (err) {
      return false;
    } finally {
      window.clearTimeout(timer);
    }
  }

  function buildRow(label, state, detail) {
    const row = document.createElement("div");
    row.className = "bridge-row bridge-" + state;
    const dot = document.createElement("span");
    dot.className = "bridge-dot";
    dot.setAttribute("aria-hidden", "true");
    const name = document.createElement("span");
    name.className = "bridge-label";
    name.textContent = label;
    const text = document.createElement("span");
    text.className = "bridge-detail";
    text.textContent = detail;
    row.append(dot, name, text);
    return row;
  }

  function render(container, status, downloads) {
    const out = container.querySelector("[data-bridge-status]") || container;
    out.textContent = "";

    const helperOk = status.helper;
    const extensionOk = status.extension;

    if (!isLoopback) {
      out.appendChild(
        buildRow(
          "Browser extension",
          "unknown",
          "Open this app via http://127.0.0.1 or http://localhost to detect it."
        )
      );
    } else {
      out.appendChild(
        buildRow(
          "Browser extension",
          extensionOk ? "ok" : "missing",
          extensionOk ? "Installed and connected." : "Not detected in this browser."
        )
      );
    }
    out.appendChild(
      buildRow(
        "Background helper",
        helperOk ? "ok" : "missing",
        helperOk
          ? "Running on 127.0.0.1:8765."
          : "Not running on 127.0.0.1:8765."
      )
    );

    const downloadsBox = container.querySelector("[data-bridge-downloads]");
    if (downloadsBox) {
      const needsExtension = isLoopback && !extensionOk;
      const needsPackage = !helperOk || needsExtension;
      downloadsBox.hidden = !needsPackage;
      const extensionLink = downloadsBox.querySelector("[data-bridge-extension-download]");
      const packageLink = downloadsBox.querySelector("[data-bridge-package-download]");
      if (extensionLink && container.dataset.extensionUrl) {
        extensionLink.href = container.dataset.extensionUrl;
        extensionLink.hidden = !needsExtension;
      }
      if (packageLink && container.dataset.packageUrl) {
        packageLink.href = container.dataset.packageUrl;
        packageLink.hidden = !needsPackage;
      }
    }
  }

  async function refresh(container) {
    const out = container.querySelector("[data-bridge-status]") || container;
    out.textContent = "Checking the Outlook bridge...";
    const [extension, helper] = await Promise.all([
      detectExtension(),
      detectHelper(),
    ]);
    render(container, { extension, helper }, {});
  }

  function init() {
    document.querySelectorAll("[data-client-bridge]").forEach((container) => {
      refresh(container);
      const button = container.querySelector("[data-bridge-recheck]");
      if (button) button.addEventListener("click", () => refresh(container));
    });
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  window.ClientBridge = { detectExtension, detectHelper, refresh };
})();
