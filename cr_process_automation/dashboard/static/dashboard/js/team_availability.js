/*
 * Team Availability page behaviour:
 * - "All Available" sets every member's segmented control to Available locally.
 * - "Submit" posts all rows as JSON to the bulk-update endpoint (CSRF header),
 *   disabling the button while a request is in flight. Success is only reported
 *   on an HTTP 200 JSON response with the expected contract (never on a login
 *   redirect / HTML page after session expiry).
 * - Dirty tracking: locally edited radios/notes are marked dirty per row+field
 *   and are NEVER overwritten by WebSocket or polling updates until the user
 *   saves successfully or reloads. Remote changes skipped because of dirty
 *   inputs surface a "remote changes pending" hint.
 * - Live updates: connects to ws(s)://<host>/ws/team/availability/<date>/.
 *   Reconnects with exponential backoff (stops on close code 4403 forbidden);
 *   falls back to polling every 5s while WS is down and shows "Polling".
 *   Echo suppression uses a per-tab nonce so a second tab of the same user
 *   still receives live updates.
 * - Holiday tools (when an office is selected): import an EGI holiday
 *   calendar file (xlsx/csv/pdf) via the JSON endpoint, showing server errors
 *   in #holiday-status and reloading shortly after a successful import.
 */
(function () {
    "use strict";

    var POLL_INTERVAL_MS = 5000;
    var INITIAL_RECONNECT_MS = 1000;
    var MAX_RECONNECT_MS = 30000;
    var MAX_TOASTS = 5;

    function makeTabNonce() {
        if (window.crypto && typeof window.crypto.randomUUID === "function") {
            return window.crypto.randomUUID();
        }
        var rand = Math.random().toString(36).slice(2, 12);
        return "tab-" + Date.now().toString(36) + "-" + rand;
    }

    function csrfToken() {
        if (document.cookie) {
            var parts = document.cookie.split(";");
            for (var i = 0; i < parts.length; i++) {
                var part = parts[i].trim();
                if (part.indexOf("csrftoken=") === 0) {
                    return decodeURIComponent(part.slice("csrftoken=".length));
                }
            }
        }
        if (typeof window.getCookie === "function") {
            return window.getCookie("csrftoken") || "";
        }
        return "";
    }

    function isJsonResponse(resp) {
        var contentType = resp.headers && typeof resp.headers.get === "function"
            ? (resp.headers.get("Content-Type") || "")
            : "";
        return contentType.toLowerCase().indexOf("application/json") !== -1;
    }

    function bootHolidayTools(root) {
        if (!root) return;
        var office = root.getAttribute("data-office") || "";
        var uploadUrl = root.getAttribute("data-upload-url") || "";
        var selectedDate = root.getAttribute("data-date") || "";

        var fileInput = document.getElementById("holiday-file");
        var uploadBtn = document.getElementById("holiday-upload-btn");
        var statusEl = document.getElementById("holiday-status");
        var fileNameEl = document.getElementById("holiday-file-name");

        if (fileInput && fileNameEl) {
            fileInput.addEventListener("change", function () {
                var file = fileInput.files && fileInput.files[0];
                fileNameEl.textContent = file ? file.name : "No file selected";
            });
        }

        function setStatus(message, ok) {
            if (!statusEl) return;
            statusEl.textContent = message;
            statusEl.className = "ta-result " + (ok ? "ok" : "err");
        }

        function runRequest(btn, fetchUrl, options, workingText, label) {
            if (!btn || btn.disabled || !fetchUrl) return;
            btn.disabled = true;
            if (statusEl) {
                statusEl.textContent = workingText;
                statusEl.className = "ta-result";
            }
            fetch(fetchUrl, options).then(function (resp) {
                if (resp.redirected || !isJsonResponse(resp)) {
                    throw new Error("Session expired or non-JSON response (HTTP " + resp.status + "). Please reload and log in again.");
                }
                return resp.json().then(function (data) {
                    return { ok: resp.ok, status: resp.status, data: data || {} };
                });
            }).then(function (result) {
                if (!result.ok) {
                    var data = result.data;
                    throw new Error((data && typeof data.error === "string" && data.error)
                        ? data.error
                        : (label + " failed (HTTP " + result.status + ")."));
                }
                var data = result.data;
                setStatus("Imported " + data.parsed + " (new " + data.created + ", updated " + data.updated + "). Reloading...", true);
                window.setTimeout(function () { window.location.reload(); }, 900);
            }).catch(function (err) {
                if (err && err.name === "TypeError") {
                    setStatus(label + " failed (session expired or connection lost). Please reload and try again.", false);
                } else {
                    setStatus((err && err.message) ? err.message : (label + " failed. Please try again."), false);
                }
                // Keep the button disabled after success (the page reloads);
                // only a failure re-enables it for a retry.
                btn.disabled = false;
            });
        }

        if (uploadBtn) {
            uploadBtn.addEventListener("click", function () {
                if (!office) { setStatus("Select an office first.", false); return; }
                if (!fileInput || !fileInput.files || !fileInput.files.length) {
                    setStatus("Choose a file first.", false);
                    return;
                }
                var form = new FormData();
                form.append("holiday_file", fileInput.files[0]);
                form.append("office", office);
                form.append("year", selectedDate.slice(0, 4));
                runRequest(uploadBtn, uploadUrl, {
                    method: "POST",
                    redirect: "error",
                    headers: { "X-CSRFToken": csrfToken() },
                    body: form
                }, "Importing...", "Import");
            });
        }
    }

    function boot() {
        var root = document.getElementById("team-availability-root");
        if (!root) return;

        var table = document.getElementById("availability-table");
        var allAvailableBtn = document.getElementById("all-available-btn");
        var submitBtn = document.getElementById("availability-submit-btn");
        var indicator = document.getElementById("availability-live-indicator");
        var saveStatus = document.getElementById("availability-save-status");
        var remoteHint = document.getElementById("availability-remote-hint");
        var toastArea = document.getElementById("availability-toasts");

        var selectedDate = root.getAttribute("data-date") || "";
        var bulkUrl = root.getAttribute("data-bulk-url") || "";
        var listUrl = root.getAttribute("data-list-url") || window.location.pathname;
        var dayCategory = root.getAttribute("data-day-category") || "working";
        var nonWorkingReason = root.getAttribute("data-non-working") || "";
        var tabNonce = makeTabNonce();

        var ws = null;
        var wsConnected = false;
        var reconnectDelay = INITIAL_RECONNECT_MS;
        var reconnectTimer = null;
        var pollTimer = null;
        var pollInFlight = false;
        // Dirty state keyed by "<userId>:status" / "<userId>:note".
        var dirtyFields = Object.create(null);
        var remotePending = false;

        // Last committed control values per row, used to revert a cancelled
        // edit on a holiday/weekend.
        var lastKnown = Object.create(null);
        var warningConfirmed = false;
        var pendingAction = null;
        var warningModal = document.getElementById("ta-holiday-warning");
        var warningText = document.getElementById("ta-warning-text");
        var warningProceed = document.getElementById("ta-warning-proceed");
        var warningCancel = document.getElementById("ta-warning-cancel");

        function rows() {
            if (!table) return [];
            return Array.prototype.slice.call(
                table.querySelectorAll("tbody tr[data-user-id]")
            );
        }

        function findRow(userId) {
            var all = rows();
            for (var i = 0; i < all.length; i++) {
                if (String(all[i].getAttribute("data-user-id")) === String(userId)) {
                    return all[i];
                }
            }
            return null;
        }

        function dirtyKey(userId, field) {
            return String(userId) + ":" + field;
        }

        function isDirty(userId, field) {
            return !!dirtyFields[dirtyKey(userId, field)];
        }

        function markDirty(userId, field) {
            dirtyFields[dirtyKey(userId, field)] = true;
            updateRemoteHint();
        }

        function clearDirty() {
            dirtyFields = Object.create(null);
            remotePending = false;
            updateRemoteHint();
        }

        function updateRemoteHint() {
            if (!remoteHint) return;
            if (remotePending) {
                remoteHint.textContent = "Remote changes pending on rows you are editing - submit your changes or reload to see them.";
                remoteHint.hidden = false;
            } else {
                remoteHint.textContent = "";
                remoteHint.hidden = true;
            }
        }

        function noteFieldState(target) {
            if (!target || !target.classList) return null;
            if (target.classList.contains("availability-status")) return "status";
            if (target.classList.contains("availability-note")) return "note";
            return null;
        }

        function onFieldEdited(event) {
            var field = noteFieldState(event.target);
            if (!field) return;
            var row = event.target.closest ? event.target.closest("tr[data-user-id]") : null;
            if (!row) return;
            var uid = row.getAttribute("data-user-id");
            if (needsHolidayWarning()) {
                var snapshot = lastKnown[uid] || {
                    status: getRowStatus(row),
                    note: getRowNote(row)
                };
                showWarning(function () {
                    rememberRow(row);
                    markDirty(uid, field);
                }, function () {
                    setRowStatus(row, snapshot.status);
                    setRowNote(row, snapshot.note);
                });
                return;
            }
            rememberRow(row);
            markDirty(uid, field);
        }

        function rememberRow(row) {
            if (!row) return;
            var uid = row.getAttribute("data-user-id");
            lastKnown[uid] = { status: getRowStatus(row), note: getRowNote(row) };
        }

        function needsHolidayWarning() {
            return dayCategory !== "working" && !warningConfirmed;
        }

        function holidayWarningMessage() {
            var reason;
            if (dayCategory === "weekend") {
                reason = "a weekend";
            } else if (nonWorkingReason) {
                reason = "a holiday (" + nonWorkingReason + ")";
            } else {
                reason = "a non-working day";
            }
            return "The selected date, " + selectedDate + ", is " + reason +
                ". Team availability for this date defaults to Absent. " +
                "Any changes you make will override that default and will be " +
                "included in Team Availability analysis. Do you still want to proceed?";
        }

        function closeWarning() {
            if (warningModal) warningModal.hidden = true;
            pendingAction = null;
        }

        function showWarning(onProceed, onCancel) {
            if (!needsHolidayWarning()) {
                onProceed();
                return;
            }
            if (!warningModal) {
                if (window.confirm(holidayWarningMessage())) {
                    warningConfirmed = true;
                    onProceed();
                } else if (onCancel) {
                    onCancel();
                }
                return;
            }
            pendingAction = { proceed: onProceed, cancel: onCancel };
            if (warningText) warningText.textContent = holidayWarningMessage();
            warningModal.hidden = false;
            if (warningProceed) warningProceed.focus();
        }

        if (warningProceed) {
            warningProceed.addEventListener("click", function () {
                warningConfirmed = true;
                var action = pendingAction;
                closeWarning();
                if (action) action.proceed();
            });
        }
        if (warningCancel) {
            warningCancel.addEventListener("click", function () {
                var action = pendingAction;
                closeWarning();
                if (action && action.cancel) action.cancel();
            });
        }
        if (warningModal) {
            warningModal.addEventListener("keydown", function (event) {
                if (event.key === "Escape") {
                    event.preventDefault();
                    if (warningCancel) warningCancel.click();
                }
            });
        }

        function setRowStatus(row, status) {
            if (!row || !status) return;
            var radios = row.querySelectorAll('input.availability-status[type="radio"]');
            for (var i = 0; i < radios.length; i++) {
                radios[i].checked = radios[i].value === status;
            }
            var select = row.querySelector("select.availability-status");
            if (select) select.value = status;
        }

        function getRowStatus(row) {
            var checked = row.querySelector("input.availability-status:checked");
            if (checked) return checked.value;
            var select = row.querySelector("select.availability-status");
            return select ? select.value : "Available";
        }

        function getRowNote(row) {
            var noteInput = row ? row.querySelector(".availability-note") : null;
            return noteInput ? noteInput.value : "";
        }

        function setRowNote(row, note) {
            if (!row || note === undefined || note === null) return;
            var noteInput = row.querySelector(".availability-note");
            if (noteInput && noteInput.value !== note) noteInput.value = note;
        }

        function showToast(message, kind) {
            if (!toastArea || !message) return;
            var toast = document.createElement("div");
            toast.className = "ta-toast ta-toast-" + (kind || "info");
            toast.setAttribute("role", "status");
            toast.textContent = message;
            toastArea.appendChild(toast);
            while (toastArea.children.length > MAX_TOASTS) {
                toastArea.removeChild(toastArea.firstChild);
            }
            window.setTimeout(function () {
                if (toast.parentNode) toast.parentNode.removeChild(toast);
            }, 4500);
        }

        function setIndicator(live) {
            if (!indicator) return;
            indicator.textContent = live ? "Live updates" : "Polling";
            indicator.setAttribute("data-mode", live ? "live" : "polling");
            indicator.classList.toggle("is-live", live);
            indicator.classList.toggle("is-polling", !live);
        }

        // Applies incoming entries without ever touching dirty (unsaved) inputs.
        function applyEntries(entries) {
            if (!Array.isArray(entries)) return;
            var skippedDirty = false;
            entries.forEach(function (entry) {
                if (!entry || entry.user_id === undefined) return;
                var row = findRow(entry.user_id);
                if (!row) return;
                var uid = row.getAttribute("data-user-id");

                if (isDirty(uid, "status")) {
                    if (entry.status && getRowStatus(row) !== entry.status) {
                        skippedDirty = true;
                    }
                } else {
                    setRowStatus(row, entry.status);
                }

                if (isDirty(uid, "note")) {
                    if (entry.note !== undefined && entry.note !== null &&
                            getRowNote(row) !== entry.note) {
                        skippedDirty = true;
                    }
                } else {
                    setRowNote(row, entry.note);
                }
                rememberRow(row);
            });
            if (skippedDirty) {
                remotePending = true;
                updateRemoteHint();
            }
        }

        function setAllAvailable() {
            if (needsHolidayWarning()) {
                showWarning(doSetAllAvailable, null);
                return;
            }
            doSetAllAvailable();
        }

        function doSetAllAvailable() {
            rows().forEach(function (row) {
                setRowStatus(row, "Available");
                rememberRow(row);
                markDirty(row.getAttribute("data-user-id"), "status");
            });
            if (saveStatus) saveStatus.textContent = "All set to Available locally - click Submit to save.";
            showToast("All members marked Available (click Submit to save).", "info");
        }

        function submit() {
            if (!submitBtn || submitBtn.disabled) return;
            if (needsHolidayWarning()) {
                showWarning(doSubmit, null);
                return;
            }
            doSubmit();
        }

        function doSubmit() {
            var selectedRows = rows();
            var entries = selectedRows.map(function (row) {
                return {
                    user_id: parseInt(row.getAttribute("data-user-id"), 10),
                    status: getRowStatus(row),
                    note: getRowNote(row)
                };
            });

            if (!entries.length) {
                showToast("No active team members to submit.", "error");
                return;
            }

            submitBtn.disabled = true;
            var originalLabel = submitBtn.textContent;
            submitBtn.textContent = "Saving...";
            if (saveStatus) saveStatus.textContent = "";

            fetch(bulkUrl, {
                method: "POST",
                redirect: "error",
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": csrfToken(),
                    "X-Requested-With": "XMLHttpRequest"
                },
                body: JSON.stringify({
                    date: selectedDate,
                    entries: entries,
                    client_nonce: tabNonce
                })
            }).then(function (resp) {
                if (resp.redirected) {
                    throw new Error("SESSION_EXPIRED");
                }
                if (!isJsonResponse(resp)) {
                    if (resp.ok) throw new Error("SESSION_EXPIRED");
                    throw new Error("Availability was not saved (HTTP " + resp.status + "). Please try again.");
                }
                return resp.json().then(function (data) {
                    return { ok: resp.ok, status: resp.status, data: data || {} };
                });
            }).then(function (result) {
                var data = result.data;
                var validShape = data && typeof data.updated === "number" &&
                    typeof data.date === "string" &&
                    data.statuses && typeof data.statuses === "object" &&
                    !Array.isArray(data.statuses);
                if (result.ok) {
                    if (!validShape) {
                        throw new Error("Availability was not saved (unexpected server response).");
                    }
                    clearDirty();
                    if (saveStatus) saveStatus.textContent = "Saved " + data.updated + " member(s).";
                    showToast("Availability saved for " + data.updated + " member(s).", "success");
                    return;
                }
                if (data && typeof data.error === "string" && data.error) {
                    throw new Error(data.error);
                }
                throw new Error("Availability was not saved (HTTP " + result.status + "). Please try again.");
            }).catch(function (err) {
                var msg;
                if (err && err.message === "SESSION_EXPIRED") {
                    msg = "Session expired - availability was NOT saved. Reload the page and log in again.";
                } else if (err && err.name === "Error" && err.message) {
                    // Our own thrown Error messages (server validation / contract errors).
                    msg = err.message;
                } else {
                    // fetch() network failures / redirect:"error" TypeErrors / bad JSON.
                    msg = "Availability was not saved (session expired or connection lost). Please reload and try again.";
                }
                if (saveStatus) saveStatus.textContent = msg;
                showToast(msg, "error");
            }).then(function () {
                submitBtn.disabled = false;
                submitBtn.textContent = originalLabel;
            });
        }

        function pollNow() {
            if (pollInFlight) return;
            pollInFlight = true;
            var url = listUrl + (listUrl.indexOf("?") === -1 ? "?" : "&") +
                "format=json&date=" + encodeURIComponent(selectedDate);
            fetch(url, {
                redirect: "error",
                headers: { "X-Requested-With": "XMLHttpRequest" }
            }).then(function (resp) {
                if (!resp.ok || resp.redirected || !isJsonResponse(resp)) return null;
                return resp.json();
            }).then(function (data) {
                if (data && data.date === selectedDate && Array.isArray(data.entries)) {
                    applyEntries(data.entries);
                }
            }).catch(function () {
                /* Transient/session-expiry polling failures are non-fatal. */
            }).then(function () {
                pollInFlight = false;
            });
        }

        function startPolling() {
            setIndicator(false);
            if (pollTimer) return;
            pollTimer = window.setInterval(pollNow, POLL_INTERVAL_MS);
            pollNow();
        }

        function stopPolling() {
            if (pollTimer) {
                window.clearInterval(pollTimer);
                pollTimer = null;
            }
        }

        function scheduleReconnect() {
            if (reconnectTimer) return;
            var delay = reconnectDelay;
            reconnectDelay = Math.min(reconnectDelay * 2, MAX_RECONNECT_MS);
            reconnectTimer = window.setTimeout(function () {
                reconnectTimer = null;
                connectWs();
            }, delay);
        }

        function connectWs() {
            if (typeof window.WebSocket !== "function") {
                startPolling();
                return;
            }
            var scheme = window.location.protocol === "https:" ? "wss://" : "ws://";
            var url = scheme + window.location.host + "/ws/team/availability/" +
                encodeURIComponent(selectedDate) + "/";

            try {
                ws = new WebSocket(url);
            } catch (e) {
                ws = null;
                startPolling();
                scheduleReconnect();
                return;
            }

            ws.onopen = function () {
                wsConnected = true;
                reconnectDelay = INITIAL_RECONNECT_MS;
                // Refresh any gap that happened while disconnected BEFORE
                // stopping the polling safety net (dirty inputs are skipped).
                pollNow();
                stopPolling();
                setIndicator(true);
            };

            ws.onmessage = function (event) {
                var message;
                try {
                    message = JSON.parse(event.data);
                } catch (e) {
                    return;
                }
                if (!message || message.type !== "availability.update" || !message.payload) {
                    return;
                }
                var payload = message.payload;
                if (payload.date && payload.date !== selectedDate) return;
                // Per-tab echo suppression (other tabs of the same user still apply).
                if (payload.client_nonce && payload.client_nonce === tabNonce) return;

                applyEntries(payload.entries);
                var entries = Array.isArray(payload.entries) ? payload.entries : [];
                var by = payload.updated_by || "Another user";
                var text;
                if (entries.length === 1) {
                    text = by + " set a member's status to " + entries[0].status + ".";
                } else {
                    text = by + " updated availability for " + entries.length + " member(s).";
                }
                showToast(text, "info");
            };

            ws.onclose = function (event) {
                wsConnected = false;
                ws = null;
                startPolling();
                // 4403 = forbidden role: reconnecting will never succeed.
                if (event && event.code === 4403) {
                    if (reconnectTimer) {
                        window.clearTimeout(reconnectTimer);
                        reconnectTimer = null;
                    }
                    return;
                }
                scheduleReconnect();
            };

            ws.onerror = function () {
                if (ws) {
                    try {
                        ws.close();
                    } catch (e) { /* ignore close errors */ }
                }
            };
        }

        if (allAvailableBtn) allAvailableBtn.addEventListener("click", setAllAvailable);
        if (submitBtn) submitBtn.addEventListener("click", submit);
        rows().forEach(rememberRow);
        if (table) {
            table.addEventListener("input", onFieldEdited);
            table.addEventListener("change", onFieldEdited);
        }
        document.addEventListener("visibilitychange", function () {
            if (!document.hidden) pollNow();
        });

        // Open WebSocket (or fall back to polling under WSGI).
        setIndicator(true);
        connectWs();

        bootHolidayTools(root);

        // Progressive enhancement for GET filters (noscript buttons otherwise).
        var officeSelect = document.getElementById("ta-office");
        if (officeSelect && officeSelect.form) {
            officeSelect.addEventListener("change", function () {
                officeSelect.form.submit();
            });
        }
        var dateInput = document.getElementById("availability-date");
        if (dateInput && dateInput.form) {
            dateInput.addEventListener("change", function () {
                if (dateInput.value) dateInput.form.submit();
            });
        }

        window.TeamAvailability = {
            setAllAvailable: setAllAvailable,
            submit: submit,
            pollNow: pollNow,
            applyEntries: applyEntries,
            isWebSocketConnected: function () { return wsConnected; }
        };
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }
})();
