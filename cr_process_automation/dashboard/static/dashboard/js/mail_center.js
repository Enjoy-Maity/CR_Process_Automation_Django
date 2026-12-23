/*
 * Mail Center queue processor and compose UI.
 *
 * - Polls own pending jobs every 5s (plus WebSocket /ws/mail/jobs/ pushes with
 *   reconnect backoff) and dispatches ONE job at a time through window.MailBridge
 *   (Outlook COM is single-threaded), then reports to mail_job_result.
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
    var processing = false;
    var activeJobId = null;
    var attemptedJobIds = new Set();
    var knownStatuses = {};
    var statusesSeeded = false;
    var refreshTimer = null;
    var refreshInFlight = false;
    var ws = null;
    var wsRetryMs = 1000;
    var wsReconnectTimer = null;
    var wsStopped = false;
    var submitting = false;

    function csrfToken() {
        if (typeof window.getCookie === "function") {
            var t = window.getCookie("csrftoken");
            if (t) return t;
        }
        var parts = document.cookie.split(";");
        for (var i = 0; i < parts.length; i++) {
            var part = parts[i].trim();
            if (part.indexOf("csrftoken=") === 0) return decodeURIComponent(part.slice(10));
        }
        var csrfInput = form ? form.querySelector('input[name="csrfmiddlewaretoken"]') : null;
        return csrfInput ? csrfInput.value : "";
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
            var resp = await fetch(jobsUrl + "?limit=50", {
                credentials: "same-origin",
                cache: "no-store"
            });
            var data = await resp.json().catch(function () { return {}; });
            if (!resp.ok) throw new Error(data.error || ("HTTP " + resp.status));
            jobsCache = Array.isArray(data.jobs) ? data.jobs : [];
            noteStatusChanges(jobsCache);
            renderQueue(jobsCache);
        } catch (err) {
            log("Queue refresh failed: " + (err.message || String(err)), "err");
        } finally {
            refreshInFlight = false;
        }
        return jobsCache;
    }

    function scheduleRefresh() {
        if (refreshTimer) clearTimeout(refreshTimer);
        refreshTimer = setTimeout(function () {
            refreshTimer = null;
            refreshJobs().then(processNext);
        }, 150);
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
        var copy = Object.assign({}, payload);
        var attachments = Array.isArray(payload.attachments) ? payload.attachments : [];
        var inlineImages = Array.isArray(payload.inline_images) ? payload.inline_images : [];
        copy.attachments = await Promise.all(attachments.map(fetchItemAsDataB64));
        copy.inline_images = await Promise.all(inlineImages.map(fetchItemAsDataB64));
        if (copy.inline_images.length) copy.html = true;
        return copy;
    }

    async function reportResult(jobId, ok, response, error) {
        var url = jobsUrl + encodeURIComponent(jobId) + "/result/";
        var body = JSON.stringify({
            ok: !!ok,
            response: response || {},
            error: ok ? "" : (error || "unknown error")
        });
        var lastErr = null;
        // Retrying the result POST is safe (never re-runs COM); retry briefly on network hiccups.
        for (var attempt = 1; attempt <= 3; attempt++) {
            try {
                var resp = await fetch(url, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: {
                        "Content-Type": "application/json",
                        "X-CSRFToken": csrfToken()
                    },
                    body: body
                });
                var data = await resp.json().catch(function () { return {}; });
                if (!resp.ok) {
                    throw new Error(data.error || ("HTTP " + resp.status));
                }
                return true;
            } catch (err) {
                lastErr = err;
                if (attempt < 3) {
                    await new Promise(function (resolve) { setTimeout(resolve, 1200 * attempt); });
                }
            }
        }
        log("Job #" + jobId + ": bridge finished, but saving result failed: " +
            (lastErr && lastErr.message ? lastErr.message : String(lastErr)), "err");
        return false;
    }

    function pickNextPendingJob() {
        var candidates = jobsCache.filter(function (job) {
            if (job.status !== "pending") return false;
            if (attemptedJobIds.has(Number(job.id))) return false;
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

        var job = pickNextPendingJob();
        if (!job) return;

        processing = true;
        activeJobId = job.id;
        attemptedJobIds.add(Number(job.id));
        renderQueue(jobsCache);
        log("Job #" + job.id + " (" + job.action + "): loading payload...");

        var ok = false;
        var response = {};
        var errorText = "";
        var via = "";

        try {
            var pResp = await fetch(jobsUrl + encodeURIComponent(job.id) + "/payload/", {
                credentials: "same-origin",
                cache: "no-store",
                redirect: "error"
            });
            if (!pResp.ok) {
                throw new Error("Could not fetch payload (HTTP " + pResp.status + ")");
            }
            var payload = await pResp.json();
            var bridgePayload = await hydratePayload(payload);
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
            ok = false;
            errorText = (err && err.message) ? err.message : String(err);
            if (err && err.response && typeof err.response === "object") response = err.response;
        }

        if (ok) {
            var respSummary = (response && response.message) ? response.message : "Completed via " + (via || "client bridge");
            log("Job #" + job.id + " succeeded via " + (via || "bridge") + ": " + respSummary, "ok");
        } else {
            log("Job #" + job.id + " failed: " + errorText, "err");
        }

        await reportResult(job.id, ok, response, ok ? "" : errorText);

        processing = false;
        activeJobId = null;
        knownStatuses[job.id] = ok ? "done" : "failed";
        await refreshJobs();
        if (autoToggle && autoToggle.checked) {
            setTimeout(processNext, 250);
        }
    }

    function renderBridgeStatus(snapshot) {
        if (!bridgePill) return;
        bridgePill.classList.remove("is-ok", "is-err", "is-warn");
        if (!snapshot || snapshot.mode === "extension") {
            bridgePill.classList.add("is-ok");
            bridgePill.textContent = snapshot && snapshot.helperReady
                ? "Bridge: Extension (helper fallback ready)"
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
            refreshJobs().then(processNext);
        };
        ws.onmessage = function (event) {
            var data = null;
            try { data = JSON.parse(event.data); } catch (_) { return; }
            var payload = (data && data.payload) || {};
            var created = payload.job_created || (data && data.job_created);
            var updated = payload.job_updated || payload.job || (data && data.job_updated) || (data && data.job);
            if (created && created.id != null) {
                if (knownStatuses[created.id] === undefined) {
                    log("Job #" + created.id + " added to queue (" + (created.action || "mail") + ").");
                }
            } else if (updated && updated.id != null) {
                knownStatuses[updated.id] = updated.status;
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
            if (bodyMode === "html") previewFrame.srcdoc = bodyInput.value || "";
        }
        if (bodyMode === "html") {
            bodyInput.placeholder = "<p>HTML body...</p><img src=\"cid:...\"> (data:image/... base64 images are auto-embedded)";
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
                previewFrame.srcdoc = bodyInput.value || "";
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
            var inReplyToVal = (document.getElementById("mail-in-reply-to").value || "").trim();

            if (action !== "reply" && !toVal && !subjectVal && !bodyVal) {
                setFeedback("Provide at least one of To, Subject or Body.", true);
                return;
            }
            if (action === "reply" && !subjectVal && !inReplyToVal) {
                setFeedback("Reply needs a Subject (for search) or a Message-ID.", true);
                return;
            }

            setFeedback("", false);
            submitting = true;
            submitBtn.disabled = true;

            try {
                var fd = new FormData(form);
                fd.set("body_is_html", bodyMode === "html" ? "1" : "0");
                fd.set("channel", "client");

                var resp = await fetch(jobsUrl, {
                    method: "POST",
                    credentials: "same-origin",
                    headers: { "X-CSRFToken": csrfToken() },
                    body: fd
                });
                var data = await resp.json().catch(function () { return {}; });
                if (!resp.ok) {
                    throw new Error(data.error || ("HTTP " + resp.status));
                }

                var newId = data.job_id;
                log("Queued job #" + newId + " (" + action + ").", "ok");
                setFeedback("Job #" + newId + " queued successfully.", false);
                if (attachmentsInput) attachmentsInput.value = "";
                await refreshJobs();
                processNext();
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
        refreshJobs().then(processNext);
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
        log("Mail Center ready. Queue polled every 5s; processing runs one job at a time.");
        processNext();
    });
    connectWs();
})();
