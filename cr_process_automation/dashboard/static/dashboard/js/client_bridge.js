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

  let detectionPromise = null;
  let detectionGeneration = 0;

  function detectOnce() {
    // Header and page containers may refresh together: share one detection.
    if (!detectionPromise) {
      detectionPromise = Promise.all([detectExtension(), detectHelper()])
        .then(([extension, helper]) => ({ extension, helper }))
        .finally(() => {
          detectionPromise = null;
        });
    }
    return detectionPromise;
  }

  function updateDots(status) {
    // On non-loopback origins the extension cannot be detected at all, so it
    // must not turn the dot amber - only the helper state is known there.
    const state = status.helper
      ? isLoopback && !status.extension
        ? "bridge-warn"
        : "bridge-ok"
      : status.extension
      ? "bridge-warn"
      : "bridge-missing";
    document.querySelectorAll("[data-bridge-dot]").forEach((dot) => {
      dot.classList.remove("bridge-ok", "bridge-warn", "bridge-missing");
      dot.classList.add(state);
      dot.setAttribute(
        "title",
        state === "bridge-ok"
          ? "Outlook bridge ready"
          : state === "bridge-warn"
          ? "Outlook bridge partially available"
          : "Outlook bridge not available"
      );
    });
  }

  async function refresh(container) {
    const generation = ++detectionGeneration;
    const containers = Array.from(
      document.querySelectorAll("[data-client-bridge]")
    );
    if (container && !containers.includes(container)) containers.push(container);
    if (!containers.length) return;
    containers.forEach((item) => {
      const out = item.querySelector("[data-bridge-status]") || item;
      out.textContent = "Checking the Outlook bridge...";
    });
    const status = await detectOnce();
    if (generation !== detectionGeneration) return; // a newer refresh won
    updateDots(status);
    containers.forEach((item) => render(item, status, {}));
  }

  function wireHeaderPanel() {
    const toggle = document.getElementById("header-bridge-toggle");
    const panel = document.getElementById("header-bridge-panel");
    if (!toggle || !panel) return;

    const close = (restoreFocus) => {
      panel.hidden = true;
      toggle.setAttribute("aria-expanded", "false");
      if (restoreFocus) toggle.focus();
    };

    toggle.addEventListener("click", () => {
      const opening = panel.hidden;
      panel.hidden = !opening;
      toggle.setAttribute("aria-expanded", opening ? "true" : "false");
      if (opening) refresh(panel.querySelector("[data-client-bridge]") || panel);
    });
    document.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !panel.hidden) close(true);
    });
    document.addEventListener("click", (event) => {
      if (panel.hidden) return;
      if (panel.contains(event.target) || toggle.contains(event.target)) return;
      close(false);
    });
  }

  function init() {
    document.querySelectorAll("[data-client-bridge]").forEach((container) => {
      const button = container.querySelector("[data-bridge-recheck]");
      if (button) button.addEventListener("click", () => refresh(container));
    });
    wireHeaderPanel();
    refresh();
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", init);
  } else {
    init();
  }

  window.ClientBridge = { detectExtension, detectHelper, refresh, refreshAll: () => refresh() };
})();
