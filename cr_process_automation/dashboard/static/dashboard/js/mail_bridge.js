/*
 * Page <-> Outlook COM bridge dispatcher (client architecture).
 *
 * Safety rules (prevent duplicate Outlook actions):
 * - Fallback to the local helper (127.0.0.1:8765) happens ONLY when a request
 *   was NEVER handed to the extension: bridge not ready/detected, or postMessage
 *   threw synchronously before posting. Once postMessage returns, Outlook may
 *   execute the job even if the response never arrives -> deliveryUnknown=true,
 *   bridgeUnavailable=false, NEVER auto-retried via the helper.
 * - For the local helper, only a failed /health check counts as "unavailable".
 *   Errors after POST /mail-task starts (network drop, timeout, HTTP error,
 *   ok:false COM result) are never retried and never clobber bridgeUnavailable.
 */
(function () {
    "use strict";

    var HELPER_URL = "http://127.0.0.1:8765";
    var CHANNEL_REQUEST = "outlook-native-bridge";
    var CHANNEL_RESULT = "outlook-native-bridge-result";
    var CHANNEL_PING = "outlook-native-bridge-ping";
    var CHANNEL_READY = "outlook-native-bridge-ready";
    var EXTENSION_TIMEOUT_MS = 180000;
    var HELPER_PROBE_TIMEOUT_MS = 2500;
    var HELPER_HEALTH_TIMEOUT_MS = 5000;
    var HELPER_TASK_TIMEOUT_MS = 180000;

    var extensionReady = false;
    var helperReady = false;
    var helperProbed = false;
    var probingHelper = false;
    var lastVia = null;
    var statusListeners = [];
    var probePromise = null;

    function bridgePresent() {
        try {
            return document.documentElement.dataset.outlookBridge === "1";
        } catch (_) {
            return false;
        }
    }

    function extensionAvailable() {
        return extensionReady || bridgePresent();
    }

    function makeRequestId() {
        try {
            if (window.crypto && typeof window.crypto.randomUUID === "function") {
                return window.crypto.randomUUID();
            }
        } catch (_) { /* ignore */ }
        return "mb-" + Date.now().toString(36) + "-" + Math.random().toString(36).slice(2, 10);
    }

    function makeError(message, bridgeUnavailable, extra) {
        var err = new Error(message || "Bridge error");
        err.bridgeUnavailable = bridgeUnavailable === true;
        err.handedOver = !(bridgeUnavailable === true);
        err.deliveryUnknown = false;
        if (extra) {
            for (var k in extra) {
                if (Object.prototype.hasOwnProperty.call(extra, k)) err[k] = extra[k];
            }
        }
        return err;
    }

    function notifyStatus() {
        var snapshot = getStatus();
        statusListeners.slice().forEach(function (cb) {
            try { cb(snapshot); } catch (_) { /* listener isolation */ }
        });
    }

    function getStatus() {
        var mode;
        var label;
        if (extensionAvailable()) {
            mode = "extension";
            label = helperReady
                ? "Extension bridge detected (local helper available)"
                : "Extension bridge detected";
        } else if (helperReady) {
            mode = "helper";
            label = "Local helper ready (127.0.0.1:8765)";
        } else {
            mode = "offline";
            label = (!helperProbed || probingHelper)
                ? "Checking bridge / local helper..."
                : "Bridge offline (no extension or local helper detected)";
        }
        return {
            mode: mode,
            label: label,
            extensionDetected: extensionAvailable(),
            extensionReady: extensionReady,
            helperReady: helperReady,
            helperProbed: helperProbed,
            probing: probingHelper,
            lastVia: lastVia,
            helperUrl: HELPER_URL
        };
    }

    function fetchWithTimeout(url, options, timeoutMs) {
        var controller = null;
        var timer = null;
        var opts = Object.assign({}, options || {});
        if (typeof AbortController !== "undefined") {
            controller = new AbortController();
            opts.signal = controller.signal;
            timer = setTimeout(function () { controller.abort(); }, timeoutMs);
        }
        return fetch(url, opts).finally(function () {
            if (timer) clearTimeout(timer);
        });
    }

    function announcePing() {
        try {
            window.postMessage({ channel: CHANNEL_PING }, "*");
        } catch (_) { /* ignore */ }
    }

    window.addEventListener("message", function (event) {
        if (event.source !== window) return;
        var d = event.data;
        if (d && d.channel === CHANNEL_READY) {
            extensionReady = true;
            notifyStatus();
        }
    });

    function sendViaExtension(payload, timeoutMs) {
        var limit = typeof timeoutMs === "number" ? timeoutMs : EXTENSION_TIMEOUT_MS;
        return new Promise(function (resolve, reject) {
            if (!extensionAvailable()) {
                // Never handed to the extension: safe to fall back to helper.
                reject(makeError("Extension bridge is not ready.", true, { handedOver: false }));
                return;
            }

            var id = makeRequestId();
            var finished = false;
            var handedOver = false;
            var timer = null;

            function cleanup() {
                if (finished) return;
                finished = true;
                window.removeEventListener("message", onMessage);
                if (timer) clearTimeout(timer);
            }

            function onMessage(event) {
                if (event.source !== window) return;
                var d = event.data;
                if (!d || d.channel !== CHANNEL_RESULT || d.id !== id) return;
                cleanup();
                if (d.ok && !(d.response && d.response.ok === false)) {
                    resolve(d.response || { ok: true });
                    return;
                }
                var msg = d.error || (d.response && d.response.error) || "Outlook bridge reported an error";
                // Request WAS handed over -> never auto-fallback (avoid duplicate sends).
                reject(makeError(msg, false, {
                    handedOver: true,
                    deliveryUnknown: false,
                    response: d.response || null
                }));
            }

            timer = setTimeout(function () {
                cleanup();
                reject(makeError(
                    "Extension bridge timed out after " + Math.round(limit / 1000) +
                        "s. Delivery status is unknown - check Outlook before retrying manually (not retried via helper).",
                    false,
                    { handedOver: true, deliveryUnknown: true }
                ));
            }, limit);

            window.addEventListener("message", onMessage);
            try {
                window.postMessage({ channel: CHANNEL_REQUEST, id: id, payload: payload }, "*");
                handedOver = true;
            } catch (err) {
                cleanup();
                if (handedOver) {
                    reject(makeError("Bridge handover error: " + (err && err.message ? err.message : err), false, {
                        handedOver: true,
                        deliveryUnknown: true
                    }));
                } else {
                    // postMessage threw before posting: nothing was handed over.
                    reject(makeError("Could not message the browser extension: " + (err && err.message ? err.message : err), true, {
                        handedOver: false
                    }));
                }
            }
        });
    }

    function probeHelper(timeoutMs) {
        if (probePromise) return probePromise;
        var limit = typeof timeoutMs === "number" ? timeoutMs : HELPER_PROBE_TIMEOUT_MS;
        probingHelper = true;
        notifyStatus();

        probePromise = fetchWithTimeout(HELPER_URL + "/health", { cache: "no-store" }, limit)
            .then(function (resp) { return resp.ok ? resp.json() : null; })
            .then(function (data) {
                helperReady = !!(data && data.ok);
            })
            .catch(function () {
                helperReady = false;
            })
            .then(function () {
                helperProbed = true;
                probingHelper = false;
                probePromise = null;
                notifyStatus();
                return helperReady;
            });

        return probePromise;
    }

    function helperHealthCheck() {
        return fetchWithTimeout(HELPER_URL + "/health", { cache: "no-store" }, HELPER_HEALTH_TIMEOUT_MS)
            .then(function (resp) {
                return resp.json().catch(function () { return null; }).then(function (data) {
                    if (!resp.ok || !data || !data.ok) {
                        throw new Error("unhealthy");
                    }
                });
            })
            .catch(function () {
                helperReady = false;
                helperProbed = true;
                notifyStatus();
                // Only /health failures mean the helper is unavailable before any task POST.
                throw makeError("Local helper is not reachable on http://127.0.0.1:8765.", true, {
                    handedOver: false,
                    deliveryUnknown: false
                });
            });
    }

    async function sendViaHelper(payload) {
        await helperHealthCheck();
        helperReady = true;
        helperProbed = true;
        notifyStatus();

        var resp;
        try {
            resp = await fetchWithTimeout(HELPER_URL + "/mail-task", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(payload)
            }, HELPER_TASK_TIMEOUT_MS);
        } catch (err) {
            // POST already attempted: never retry; Outlook may still process the task.
            notifyStatus();
            throw makeError(
                "Local helper connection failed during /mail-task; delivery status is unknown (not retried): " +
                    (err && err.message ? err.message : String(err)),
                false,
                { handedOver: true, deliveryUnknown: true }
            );
        }

        var data = await resp.json().catch(function () { return null; });
        if (!data) {
            throw makeError(
                "Local helper returned a non-JSON response during /mail-task (HTTP " + resp.status + "); delivery status unknown.",
                false,
                { handedOver: true, deliveryUnknown: true }
            );
        }
        if (!resp.ok || !data.ok) {
            // Genuine COM / helper task error (ok:false): preserve bridgeUnavailable=false.
            notifyStatus();
            throw makeError(data.error || ("Local helper task failed (HTTP " + resp.status + ")"), false, {
                handedOver: true,
                deliveryUnknown: false,
                response: data
            });
        }

        lastVia = "helper";
        helperReady = true;
        notifyStatus();
        return data;
    }

    async function runViaHelper(payload, note) {
        var helperResponse = await sendViaHelper(payload);
        if (helperResponse && helperResponse.ok === false) {
            // Defensive only; sendViaHelper already rejects ok:false without retrying.
            throw makeError(helperResponse.error || "Local helper task failed.", false, {
                handedOver: true,
                deliveryUnknown: false,
                response: helperResponse
            });
        }
        var result = { ok: true, via: "helper", response: helperResponse };
        if (note) result.note = note;
        return result;
    }

    async function dispatch(payload) {
        if (!payload || typeof payload !== "object") {
            throw makeError("MailBridge.dispatch expects a payload object.", false);
        }

        if (extensionAvailable()) {
            try {
                var extResponse = await sendViaExtension(payload);
                if (extResponse && extResponse.ok === false) {
                    throw makeError(extResponse.error || "Outlook task failed.", false, {
                        handedOver: true,
                        deliveryUnknown: false,
                        response: extResponse
                    });
                }
                lastVia = "extension";
                extensionReady = true;
                notifyStatus();
                return { ok: true, via: "extension", response: extResponse };
            } catch (err) {
                // Fallback ONLY when never handed over to the extension.
                if (!err || err.bridgeUnavailable !== true || err.handedOver !== false) {
                    throw err;
                }
                return runViaHelper(
                    payload,
                    "Extension bridge not reached (" + (err.message || String(err)) + "); used local helper."
                );
            }
        }

        return runViaHelper(payload, "Extension bridge not detected; used local helper.");
    }

    window.addEventListener("online", function () { probeHelper(); });
    announcePing();
    setTimeout(announcePing, 400);
    setTimeout(announcePing, 1500);
    probeHelper();

    window.MailBridge = {
        dispatch: dispatch,
        status: getStatus,
        onStatus: function (cb) {
            if (typeof cb !== "function") return function () {};
            statusListeners.push(cb);
            try { cb(getStatus()); } catch (_) { /* ignore */ }
            return function () {
                statusListeners = statusListeners.filter(function (fn) { return fn !== cb; });
            };
        },
        refreshStatus: function () {
            announcePing();
            return probeHelper().then(function () { return getStatus(); });
        },
        probeHelper: probeHelper
    };
})();
