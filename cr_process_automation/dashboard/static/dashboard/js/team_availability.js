/*
 * Team Availability page behaviour:
 * - "All Available" sets every member's segmented control to Available locally.
 * - "Submit" posts all rows as JSON to the bulk-update endpoint (CSRF header),
 *   disabling the button while a request is in flight.
 * - Live updates: connects to ws(s)://<host>/ws/team/availability/<date>/ and
 *   applies updates from other users. Reconnects with exponential backoff; when
 *   WebSockets are unavailable (or fail, e.g. WSGI serving) falls back to polling
 *   the list endpoint every 5 seconds and shows a "Polling" indicator.
 */
(function () {
    "use strict";

    var POLL_INTERVAL_MS = 5000;
    var INITIAL_RECONNECT_MS = 1000;
    var MAX_RECONNECT_MS = 30000;
    var MAX_TOASTS = 5;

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

    function boot() {
        var root = document.getElementById("team-availability-root");
        if (!root) return;

        var table = document.getElementById("availability-table");
        var allAvailableBtn = document.getElementById("all-available-btn");
        var submitBtn = document.getElementById("availability-submit-btn");
        var indicator = document.getElementById("availability-live-indicator");
        var saveStatus = document.getElementById("availability-save-status");
        var toastArea = document.getElementById("availability-toasts");

        var selectedDate = root.getAttribute("data-date") || "";
        var currentUsername = root.getAttribute("data-current-username") || "";
        var bulkUrl = root.getAttribute("data-bulk-url") || "";
        var listUrl = root.getAttribute("data-list-url") || window.location.pathname;

        var ws = null;
        var wsConnected = false;
        var reconnectDelay = INITIAL_RECONNECT_MS;
        var reconnectTimer = null;
        var pollTimer = null;
        var pollInFlight = false;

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

        function setRowNote(row, note) {
            if (!row || note === undefined || note === null) return;
            var noteInput = row.querySelector(".availability-note");
            if (noteInput) noteInput.value = note;
        }

        function memberName(row) {
            return row.getAttribute("data-user-name") || ("user #" + row.getAttribute("data-user-id"));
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

        function applyEntries(entries, skipFocusedNotes) {
            if (!Array.isArray(entries)) return;
            entries.forEach(function (entry) {
                if (!entry || entry.user_id === undefined) return;
                var row = findRow(entry.user_id);
                if (!row) return;
                setRowStatus(row, entry.status);
                if (skipFocusedNotes) {
                    var noteInput = row.querySelector(".availability-note");
                    if (noteInput && document.activeElement !== noteInput) {
                        setRowNote(row, entry.note);
                    }
                } else {
                    setRowNote(row, entry.note);
                }
            });
        }

        function setAllAvailable() {
            rows().forEach(function (row) {
                setRowStatus(row, "Available");
            });
            if (saveStatus) saveStatus.textContent = "All set to Available locally - click Submit to save.";
            showToast("All members marked Available (click Submit to save).", "info");
        }

        function submit() {
            if (!submitBtn || submitBtn.disabled) return;
            var selectedRows = rows();
            var entries = selectedRows.map(function (row) {
                var noteInput = row.querySelector(".availability-note");
                return {
                    user_id: parseInt(row.getAttribute("data-user-id"), 10),
                    status: getRowStatus(row),
                    note: noteInput ? noteInput.value : ""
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
                headers: {
                    "Content-Type": "application/json",
                    "X-CSRFToken": csrfToken()
                },
                body: JSON.stringify({ date: selectedDate, entries: entries })
            }).then(function (resp) {
                return resp.json().catch(function () { return {}; }).then(function (data) {
                    if (!resp.ok) {
                        throw new Error(data.error || ("Save failed (HTTP " + resp.status + ")"));
                    }
                    return data;
                });
            }).then(function (data) {
                var count = data.updated !== undefined ? data.updated : entries.length;
                if (saveStatus) saveStatus.textContent = "Saved " + count + " member(s).";
                showToast("Availability saved for " + count + " member(s).", "success");
            }).catch(function (err) {
                var msg = err && err.message ? err.message : "Network error while saving.";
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
                headers: { "X-Requested-With": "XMLHttpRequest" }
            }).then(function (resp) {
                if (!resp.ok) return null;
                return resp.json();
            }).then(function (data) {
                if (data && Array.isArray(data.entries)) {
                    applyEntries(data.entries, true);
                }
            }).catch(function () {
                /* Transient polling failures are non-fatal. */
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
                if (payload.updated_by && payload.updated_by === currentUsername) return;

                applyEntries(payload.entries, false);
                var entries = Array.isArray(payload.entries) ? payload.entries : [];
                var by = payload.updated_by || "Another user";
                var text;
                if (entries.length === 1) {
                    var targetRow = findRow(entries[0].user_id);
                    var who = targetRow ? memberName(targetRow) : ("member #" + entries[0].user_id);
                    text = by + " set " + who + " to " + entries[0].status + ".";
                } else {
                    text = by + " updated availability for " + entries.length + " member(s).";
                }
                showToast(text, "info");
            };

            ws.onclose = function () {
                wsConnected = false;
                ws = null;
                startPolling();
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

        // Immediate sync then open WebSocket (or fall back to polling under WSGI).
        setIndicator(true);
        connectWs();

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
