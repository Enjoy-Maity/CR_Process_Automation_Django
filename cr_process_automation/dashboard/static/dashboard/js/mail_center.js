/*
 * Mail Center queue processor and compose UI.
 *
 * - Polls own pending jobs via ?status=pending&limit=200 every 5s (plus
 *   WebSocket /ws/mail/jobs/ hints with reconnect backoff), atomically claims
 *   each job via /claim/ before dispatch, and dispatches ONE job at a time
 *   through window.MailBridge (Outlook COM is single-threaded).
 * - Reports each claimed job's result once; server enforces processing->done
 *   CAS (409 on late/duplicate results) and stale-lease reclaim (10 min).
 * - Hydrates attachment / inline-image URLs (authenticated via the browser
 *   session) into data_b64 before handing the payload to the native host,
 *   because the native host fetches URLs without Django cookies.
 */
(function () {
    "use strict";

    var root = document.querySelector(".mc-page");
    if (!root) return;

    var jobsUrl = root.dataset.jobsUrl || "/api/mail/jobs/";
    var userId = Number(root.dataset.userId || 0);
    var POLL_INTERVAL_MS = 5000;
    var HELPER_STATUS_INTERVAL_MS = 30000;
    var ATTEMPT_RETENTION_MS = 60 * 60 * 1000; // > 10 min server claim lease
    var MAX_ATTEMPT_ENTRIES = 2000;

    var form = document.getElementById("mail-compose-form");
    var actionSelect = document.getElementById("mail-action");
    var replyFields = document.getElementById("mc-reply-fields");
    var presetSelect = document.getElementById("mc-preset");
    var bodyInput = document.getElementById("mail-body");
    var bodyHtmlFlag = document.getElementById("mail-body-is-html");
    var previewFrame = document.getElementById("mc-html-preview");
    var attachmentsInput = document.getElementById("mail-attachments");
    var submitBtn = document.getElementById("mc-submit-btn");
    var resetBtn = document.getElementById("mc-reset-btn");
    var feedback = document.getElementById("mc-compose-feedback");

    var bridgePill = document.getElementById("mc-bridge-status");
    var wsPill = document.getElementById("mc-ws-status");
    var queueBody = document.getElementById("mc-queue-body");
    var logBox = document.getElementById("mc-log");
    var autoToggle = document.getElementById("mc-auto-toggle");

    var bodyMode = "plain";
    var jobsCache = [];
    var pendingJobs = [];
    var processing = false;
    var activeJobId = null;
    var attemptedJobIds = new Map(); // jobId -> timestamp first attempted
    var skipUntil = new Map(); // jobId -> timestamp until which claim-409s are skipped
    var knownStatuses = {};
    var statusesSeeded = false;
    var refreshTimer = null;
    var refreshInFlight = false;
    var ws = null;
    var wsRetryMs = 1000;
    var wsReconnectTimer = null;
    var wsStopped = false;
    var submitting = false;

    function safeDecode(value) {
        try { return decodeURIComponent(value); } catch (_) { return value; }
    }

    function csrfToken() {
        if (typeof window.getCookie === "function") {
            try {
                var t = window.getCookie("csrftoken");
                if (t) return t;
            } catch (_) { /* fall through */ }
        }
        var meta = document.querySelector('meta[name="csrf-token"]');
        if (meta && meta.getAttribute("content")) return meta.getAttribute("content");
        var csrfInput = document.querySelector('input[name="csrfmiddlewaretoken"]');
        if (csrfInput && csrfInput.value) return csrfInput.value;
        var parts = document.cookie.split(";");
        for (var i = 0; i < parts.length; i++) {
            var part = parts[i].trim();
            if (part.indexOf("csrftoken=") === 0) return safeDecode(part.slice(10));
        }
        return "";
    }

    function assertJson(resp) {
        var ct = (resp && resp.headers && resp.headers.get("content-type")) || "";
        if (ct.toLowerCase().indexOf("application/json") === -1) {
            throw new Error("Expected JSON response, received " + (ct || "unknown content-type") + " (session may have expired).");
        }
    }

    async function fetchJson(url, options) {
        var opts = Object.assign({
            method: "GET",
            credentials: "same-origin",
            cache: "no-store",
            redirect: "error"
        }, options || {});
        var headers = Object.assign({}, opts.headers || {});
        opts.headers = headers;
        var resp;
        try {
            resp = await fetch(url, opts);
        } catch (err) {
            throw new Error("Request failed or was redirected (session may have expired): " + (err.message || String(err)));
        }
        assertJson(resp);
        var data = await resp.json();
        return { resp: resp, data: data };
    }

    function pruneAttemptedJobs() {
        var now = Date.now();
        attemptedJobIds.forEach(function (ts, id) {
            if (now - ts > ATTEMPT_RETENTION_MS) attemptedJobIds.delete(id);
        });
        while (attemptedJobIds.size > MAX_ATTEMPT_ENTRIES) {
            var oldestKey = attemptedJobIds.keys().next().value;
            attemptedJobIds.delete(oldestKey);
        }
        skipUntil.forEach(function (untilTs, id) {
            if (untilTs <= now) skipUntil.delete(id);
        });
    }

    function nowLabel() {
        var d = new Date();
        function pad(n) { return n < 10 ? "0" + n : String(n); }
        return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
    }

    function log(text, kind) {
        if (!logBox) return;
        var line = document.createElement("div");
        line.className = "mc-log-line" + (kind ? " is-" + kind : "");
        line.textContent = "[" + nowLabel() + "] " + text;
        logBox.appendChild(line);
        while (logBox.children.length > 300) {
            logBox.removeChild(logBox.firstChild);
        }
        logBox.scrollTop = logBox.scrollHeight;
    }

    function setFeedback(text, isError) {
        if (!feedback) return;
        feedback.textContent = text || "";
        feedback.classList.toggle("is-ok", !!text && !isError);
        feedback.classList.toggle("is-err", !!text && !!isError);
    }

    function formatUpdated(value) {
        if (!value) return "-";
        var d = new Date(value);
        if (isNaN(d.getTime())) return String(value);
        return d.toLocaleString();
    }

    function effectiveStatus(job) {
        if (activeJobId !== null && Number(job.id) === Number(activeJobId)) return "processing";
        return job.status || "pending";
    }

    function renderQueue(jobs) {
        if (!queueBody) return;
        queueBody.textContent = "";
        if (!jobs.length) {
            var tr = document.createElement("tr");
            var td = document.createElement("td");
            td.colSpan = 6;
            td.className = "mc-muted";
            td.textContent = "No mail jobs yet. Compose a message above to get started.";
            tr.appendChild(td);
            queueBody.appendChild(tr);
            return;
        }

        jobs.forEach(function (job) {
            var st = effectiveStatus(job);
            var tr = document.createElement("tr");
            tr.dataset.jobId = String(job.id);

            function addTd(text, className) {
                var td = document.createElement("td");
                if (className) td.className = className;
                td.textContent = text == null || text === "" ? "-" : String(text);
                tr.appendChild(td);
            }

            addTd("#" + job.id);
            addTd(job.action || "-");
            addTd(job.subject || "(no subject)");

            var stTd = document.createElement("td");
            var badge = document.createElement("span");
            badge.className = "mc-badge mc-st-" + st;
            badge.textContent = st;
            stTd.appendChild(badge);
            tr.appendChild(stTd);

            var note = job.error || job.detail || "-";
            if (note.length > 90) note = note.slice(0, 90) + "...";
            var noteTd = document.createElement("td");
            noteTd.textContent = note;
            noteTd.title = job.error || job.detail || "";
            noteTd.className = job.error ? "mc-error-text" : "mc-muted";
            tr.appendChild(noteTd);

            addTd(formatUpdated(job.updated_at), "mc-muted");
            queueBody.appendChild(tr);
        });
    }

    function noteStatusChanges(jobs) {
        if (!statusesSeeded) {
            jobs.forEach(function (j) { knownStatuses[j.id] = j.status; });
            statusesSeeded = true;
            return;
        }
        jobs.forEach(function (j) {
            var prev = knownStatuses[j.id];
            if (prev !== j.status) {
                knownStatuses[j.id] = j.status;
                if (prev !== undefined && Number(j.id) !== Number(activeJobId)) {
                    log("Job #" + j.id + " status: " + prev + " -> " + j.status + (j.error ? " (" + j.error + ")" : ""), j.status === "failed" ? "err" : "ok");
                }
            }
        });
    }

    async function refreshJobs() {
        if (refreshInFlight) return jobsCache;
        refreshInFlight = true;
        try {
            var out = await fetchJson(jobsUrl + "?limit=50", { method: "GET" });
            if (!out.resp.ok) throw new Error(out.data.error || ("HTTP " + out.resp.status));
            jobsCache = Array.isArray(out.data.jobs) ? out.data.jobs : [];
            noteStatusChanges(jobsCache);
            renderQueue(jobsCache);
        } catch (err) {
            log("Queue refresh failed: " + (err.message || String(err)), "err");
        } finally {
            refreshInFlight = false;
        }
        return jobsCache;
    }

    async function pollPendingJobs() {
        var out = await fetchJson(jobsUrl + "?status=pending&limit=200", { method: "GET" });
        if (!out.resp.ok) throw new Error(out.data.error || ("HTTP " + out.resp.status));
        pendingJobs = Array.isArray(out.data.jobs) ? out.data.jobs : [];
        return pendingJobs;
    }

    function scheduleRefresh() {
        if (refreshTimer) clearTimeout(refreshTimer);
        refreshTimer = setTimeout(function () {
            refreshTimer = null;
            refreshJobs();
        }, 200);
    }

    function blobToBase64(blob) {
        return new Promise(function (resolve, reject) {
            var reader = new FileReader();
            reader.onload = function () {
                var result = String(reader.result || "");
                var idx = result.indexOf(",");
                resolve(idx >= 0 ? result.slice(idx + 1) : result);
            };
            reader.onerror = function () { reject(new Error("Could not read file data.")); };
            reader.readAsDataURL(blob);
        });
    }

    async function fetchItemAsDataB64(item) {
        var copy = Object.assign({}, item);
        if (!copy.url) return copy;
        var resp = await fetch(copy.url, {
            credentials: "same-origin",
            cache: "no-store",
            redirect: "error"
        });
        if (!resp.ok) {
            throw new Error("Could not download " + (item.name || "attachment") + " (HTTP " + resp.status + ")");
        }
        var blob = await resp.blob();
        copy.data_b64 = await blobToBase64(blob);
        // native_host prefers `url` over `data_b64` and fetches without cookies;
        // remove `url` so the browser-authenticated bytes are used.
        delete copy.url;
        return copy;
    }

    async function hydratePayload(payload) {
        var copy = Object.assign({}, payload || {});
        var attachments = Array.isArray(copy.attachments) ? copy.attachments : [];
        var inlineImages = Array.isArray(copy.inline_images) ? copy.inline_images : [];
        copy.attachments = await Promise.all(attachments.map(fetchItemAsDataB64));
        copy.inline_images = await Promise.all(inlineImages.map(fetchItemAsDataB64));
        if (copy.inline_images.length) copy.html = true;
        return copy;
    }

    async function claimJob(jobId) {
        var out = await fetchJson(jobsUrl + encodeURIComponent(jobId) + "/claim/", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": csrfToken()
            },
            body: "{}"
        });
        if (out.resp.status === 409) {
            return { claimed: false, data: out.data };
        }
        if (!out.resp.ok) {
            throw new Error(out.data.error || ("Claim failed with HTTP " + out.resp.status));
        }
        return out.data;
    }

    async function reportResultOnce(jobId, ok, response, error) {
        var out = await fetchJson(jobsUrl + encodeURIComponent(jobId) + "/result/", {
            method: "POST",
            headers: {
                "Content-Type": "application/json",
                "X-CSRFToken": csrfToken()
            },
            body: JSON.stringify({
                ok: !!ok,
                response: response || {},
                error: ok ? "" : (error || "unknown error")
            })
        });
        if (out.resp.status === 409) {
            log("Job #" + jobId + ": result not applied (409 - no longer processing / already recorded); server state kept.");
            return false;
        }
        if (!out.resp.ok) {
            throw new Error(out.data.error || ("HTTP " + out.resp.status));
        }
        return true;
    }

    function pickNextPendingJob() {
        var now = Date.now();
        var candidates = pendingJobs.filter(function (job) {
            if (job.status !== "pending") return false;
            if (attemptedJobIds.has(Number(job.id))) return false;
            var skipTs = skipUntil.get(Number(job.id));
            if (skipTs && skipTs > now) return false;
            if (job.created_by_id != null && Number(job.created_by_id) !== userId) return false;
            return true;
        });
        candidates.sort(function (a, b) { return Number(a.id) - Number(b.id); });
        return candidates.length ? candidates[0] : null;
    }

    async function processNext() {
        if (processing) return;
        if (autoToggle && !autoToggle.checked) return;
        if (!window.MailBridge) {
            log("mail_bridge.js is not loaded - cannot dispatch jobs.", "err");
            return;
        }

        processing = true;
        var job = null;
        var claimed = false;
        var ok = false;
        var response = {};
        var errorText = "";
        var via = "";

        try {
            pruneAttemptedJobs();
            await pollPendingJobs();
            job = pickNextPendingJob();
            if (!job) return;

            activeJobId = job.id;
            renderQueue(jobsCache);
            log("Job #" + job.id + " (" + job.action + "): claiming...");

            var claimResult = await claimJob(job.id);
            if (!claimResult || claimResult.claimed !== true) {
                skipUntil.set(Number(job.id), Date.now() + 60000);
                log("Job #" + job.id + ": skipped (409 / claimed by another client).");
                return;
            }
            claimed = true;
            attemptedJobIds.set(Number(job.id), Date.now());

            log("Job #" + job.id + ": claim acquired; preparing attachments...");
            var bridgePayload = await hydratePayload(claimResult.payload);
            log("Job #" + job.id + ": dispatching to Outlook via client bridge...");

            var outcome = await window.MailBridge.dispatch(bridgePayload);
            via = (outcome && outcome.via) || "";
            response = (outcome && outcome.response) || outcome || {};
            if (response && response.ok === false) {
                ok = false;
                errorText = response.error || "Bridge reported failure.";
            } else {
                ok = true;
            }
        } catch (err) {
            errorText = (err && err.message) ? err.message : String(err);
            if (err && err.deliveryUnknown) {
                errorText = "DELIVERY UNKNOWN (never auto-retried): " + errorText;
            }
            if (err && err.response && typeof err.response === "object") response = err.response;
        } finally {
            try {
                if (job && claimed) {
                    if (ok) {
                        var respSummary = (response && response.message) ? response.message : ("Completed via " + (via || "client bridge"));
                        log("Job #" + job.id + " succeeded via " + (via || "bridge") + ": " + respSummary, "ok");
                    } else {
                        log("Job #" + job.id + " failed: " + errorText, "err");
                    }
                    try {
                        await reportResultOnce(job.id, ok, response, ok ? "" : (errorText || "unknown error"));
                    } catch (reportErr) {
                        log("Job #" + job.id + ": bridge finished, but result POST failed (not re-run): " +
                            (reportErr && reportErr.message ? reportErr.message : String(reportErr)), "err");
                    }
                } else if (job && !claimed && errorText && !skipUntil.has(Number(job.id))) {
                    log("Job #" + job.id + ": could not claim - " + errorText, "err");
                }
            } finally {
                processing = false;
                activeJobId = null;
                try {
                    await refreshJobs();
                } catch (_) { /* refreshJobs handles its own errors */ }
                if (autoToggle && autoToggle.checked) {
                    setTimeout(function () { processNext(); }, 300);
                }
            }
        }
    }

    function renderBridgeStatus(snapshot) {
        if (!bridgePill) return;
        bridgePill.classList.remove("is-ok", "is-err", "is-warn");
        if (!snapshot || snapshot.mode === "extension") {
            bridgePill.classList.add("is-ok");
            bridgePill.textContent = snapshot && snapshot.helperReady
                ? "Bridge: Extension (local helper also online)"
                : "Bridge: Extension / Native Host";
        } else if (snapshot.mode === "helper") {
            bridgePill.classList.add("is-ok");
            bridgePill.textContent = "Bridge: Local Helper (127.0.0.1:8765)";
        } else {
            bridgePill.classList.add(snapshot.probing ? "is-warn" : "is-err");
            bridgePill.textContent = snapshot.probing
                ? "Bridge: Checking local helper..."
                : "Bridge: Offline (install extension or start local helper)";
        }
    }

    function setWsStatus(text, cls) {
        if (!wsPill) return;
        wsPill.classList.remove("is-ok", "is-err", "is-warn");
        if (cls) wsPill.classList.add(cls);
        wsPill.textContent = "Live updates: " + text;
    }

    function scheduleWsReconnect() {
        if (wsStopped || wsReconnectTimer) return;
        var delay = wsRetryMs;
        wsRetryMs = Math.min(wsRetryMs * 2, 30000);
        wsReconnectTimer = setTimeout(function () {
            wsReconnectTimer = null;
            connectWs();
        }, delay);
    }

    function connectWs() {
        if (wsStopped) return;
        if (!("WebSocket" in window)) {
            setWsStatus("unavailable (5s polling active)", "is-warn");
            return;
        }
        var proto = window.location.protocol === "https:" ? "wss://" : "ws://";
        var url = proto + window.location.host + "/ws/mail/jobs/";
        try {
            ws = new WebSocket(url);
        } catch (_) {
            setWsStatus("unavailable (5s polling active)", "is-warn");
            scheduleWsReconnect();
            return;
        }

        ws.onopen = function () {
            wsRetryMs = 1000;
            setWsStatus("connected", "is-ok");
            refreshJobs();
        };
        ws.onmessage = function (event) {
            var data = null;
            try { data = JSON.parse(event.data); } catch (_) { return; }
            var payload = (data && data.payload) || {};
            var info = payload.job_created || payload.job_updated || payload.job || (data && data.job);
            if (info && info.id != null) {
                var wasKnown = knownStatuses[info.id] !== undefined;
                if (info.status) knownStatuses[info.id] = info.status;
                if (payload.job_created && !wasKnown) {
                    log("Job #" + info.id + " added to queue (" + (info.action || "mail") + ").");
                }
            }
            scheduleRefresh();
        };
        ws.onclose = function (event) {
            if (event && event.code === 4403) {
                wsStopped = true;
                setWsStatus("forbidden (using 5s polling)", "is-warn");
                return;
            }
            setWsStatus("reconnecting... (5s polling active)", "is-warn");
            scheduleWsReconnect();
        };
        ws.onerror = function () {
            try { if (ws) ws.close(); } catch (_) { /* ignore */ }
        };
    }

    function buildPreviewSrcdoc(html) {
        var csp = "<meta http-equiv=\"Content-Security-Policy\" content=\"default-src 'none'; img-src data: cid:; style-src 'unsafe-inline'\">";
        var src = String(html || "");
        if (/<head[^>]*>/i.test(src)) {
            return src.replace(/<head[^>]*>/i, function (m) { return m + csp; });
        }
        if (/<html[^>]*>/i.test(src)) {
            return src.replace(/<html[^>]*>/i, function (m) { return m + "<head>" + csp + "</head>"; });
        }
        return "<!doctype html><html><head>" + csp + "</head><body style=\"margin:8px;font-family:Segoe UI,sans-serif;\">" + src + "</body></html>";
    }

    // Body format toggle (Plain / HTML)
    var modeButtons = document.querySelectorAll("[data-body-mode]");
    function setBodyMode(mode) {
        bodyMode = mode === "html" ? "html" : "plain";
        bodyHtmlFlag.value = bodyMode === "html" ? "1" : "0";
        modeButtons.forEach(function (btn) {
            var active = btn.getAttribute("data-body-mode") === bodyMode;
            btn.classList.toggle("active", active);
            btn.setAttribute("aria-pressed", active ? "true" : "false");
        });
        if (previewFrame) {
            previewFrame.hidden = bodyMode !== "html";
            if (bodyMode === "html") previewFrame.srcdoc = buildPreviewSrcdoc(bodyInput.value || "");
        }
        if (bodyMode === "html") {
            bodyInput.placeholder = "<p>HTML body...</p> (base64 PNG/JPEG/GIF/WebP data URIs are embedded as inline images)";
        } else {
            bodyInput.placeholder = "Plain text body";
        }
    }
    modeButtons.forEach(function (btn) {
        btn.addEventListener("click", function () { setBodyMode(btn.getAttribute("data-body-mode")); });
    });
    if (bodyInput) {
        bodyInput.addEventListener("input", function () {
            if (bodyMode === "html" && previewFrame && !previewFrame.hidden) {
                previewFrame.srcdoc = buildPreviewSrcdoc(bodyInput.value || "");
            }
        });
    }

    if (actionSelect && replyFields) {
        function syncActionFields() {
            replyFields.hidden = actionSelect.value !== "reply";
        }
        actionSelect.addEventListener("change", syncActionFields);
        syncActionFields();
    }

    if (presetSelect) {
        presetSelect.addEventListener("change", function () {
            var opt = presetSelect.options[presetSelect.selectedIndex];
            if (!opt || !opt.value) return;
            var to = opt.getAttribute("data-to") || "";
            var cc = opt.getAttribute("data-cc") || "";
            if (to) document.getElementById("mail-to").value = to;
            document.getElementById("mail-cc").value = cc;
        });
    }

    if (resetBtn && form) {
        resetBtn.addEventListener("click", function () {
            var keepAction = actionSelect ? actionSelect.value : "create";
            form.reset();
            if (actionSelect) {
                actionSelect.value = keepAction;
                actionSelect.dispatchEvent(new Event("change"));
            }
            setBodyMode("plain");
            setFeedback("", false);
            if (presetSelect) presetSelect.value = "";
        });
    }

    if (form) {
        form.addEventListener("submit", async function (event) {
            event.preventDefault();
            if (submitting) return;

            var action = actionSelect ? actionSelect.value : "create";
            var toVal = (document.getElementById("mail-to").value || "").trim();
            var subjectVal = (document.getElementById("mail-subject").value || "").trim();
            var bodyVal = (bodyInput.value || "").trim();

            if (action === "send" && !toVal) {
                setFeedback("To is required for Send.", true);
                return;
            }
            if (action !== "reply" && !toVal && !subjectVal && !bodyVal) {
                setFeedback("Provide at least one of To, Subject or Body.", true);
                return;
            }

            setFeedback("", false);
            submitting = true;
            submitBtn.disabled = true;

            try {
                var fd = new FormData(form);
                fd.set("body_is_html", bodyMode === "html" ? "1" : "0");
                fd.set("channel", "client");

                var out = await fetchJson(jobsUrl, {
                    method: "POST",
                    headers: { "X-CSRFToken": csrfToken() },
                    body: fd
                });
                var resp = out.resp;
                var data = out.data;
                if (!resp.ok) {
                    throw new Error(data.error || ("HTTP " + resp.status));
                }

                var newId = data.job_id;
                log("Queued job #" + newId + " (" + action + ").", "ok");
                setFeedback("Job #" + newId + " queued successfully.", false);
                if (attachmentsInput) attachmentsInput.value = "";
                await refreshJobs();
                setTimeout(processNext, 100);
            } catch (err) {
                var msg = err.message || String(err);
                setFeedback("Could not queue mail: " + msg, true);
                log("Compose failed: " + msg, "err");
            } finally {
                submitting = false;
                submitBtn.disabled = false;
            }
        });
    }

    var refreshQueueBtn = document.getElementById("mc-refresh-queue");
    if (refreshQueueBtn) {
        refreshQueueBtn.addEventListener("click", function () { refreshJobs(); });
    }
    var clearLogBtn = document.getElementById("mc-clear-log");
    if (clearLogBtn && logBox) {
        clearLogBtn.addEventListener("click", function () { logBox.textContent = ""; });
    }
    var bridgeRefreshBtn = document.getElementById("mc-bridge-refresh");
    if (bridgeRefreshBtn && window.MailBridge) {
        bridgeRefreshBtn.addEventListener("click", function () {
            bridgePill.textContent = "Checking bridge...";
            window.MailBridge.refreshStatus().then(function (s) {
                renderBridgeStatus(s);
                log("Bridge check: " + s.label + (s.helperReady ? " (helper online)" : ""));
            });
        });
    }

    if (window.MailBridge && typeof window.MailBridge.onStatus === "function") {
        window.MailBridge.onStatus(renderBridgeStatus);
        setTimeout(function () { window.MailBridge.refreshStatus(); }, 600);
    }

    setInterval(function () {
        refreshJobs().then(function () { processNext(); });
    }, POLL_INTERVAL_MS);
    setInterval(function () {
        if (window.MailBridge) window.MailBridge.refreshStatus();
    }, HELPER_STATUS_INTERVAL_MS);

    window.addEventListener("beforeunload", function () {
        wsStopped = true;
        if (wsReconnectTimer) clearTimeout(wsReconnectTimer);
        try { if (ws) ws.close(1000); } catch (_) { /* ignore */ }
    });

    refreshJobs().then(function () {
        log("Mail Center ready. Pending jobs polled every 5s (?status=pending); atomic claim before dispatch.");
        processNext();
    });
    connectWs();
})();
