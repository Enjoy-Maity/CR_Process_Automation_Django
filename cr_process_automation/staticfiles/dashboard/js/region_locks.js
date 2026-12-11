/*
 * Cross-user region locking shared by every logged-in page.
 *
 * When a user selects a region it is locked in the database; every other
 * logged-in user polls (every 3s, same cadence as the task dashboard) and sees
 * that region disabled with the holder's name. A user's persisted selection is
 * renewed on every heartbeat on every page, so navigating between pages does
 * not release the locks (that used to make another user's checkboxes flicker).
 * Locks are released only by an explicit uncheck, logout, or the idle timeout;
 * a browser close simply lets the 120s TTL expire. Pages without CR Planning
 * checkboxes may expose window.getRegionLockRegions() to manage locks on
 * behalf of their own UI.
 */
(function () {
    "use strict";

    const REGION_KEYS = ["north", "west", "east", "south"];
    const ACQUIRE_URL = "/api/region-locks/acquire/";
    const RELEASE_URL = "/api/region-locks/release/";
    const STATUS_URL = "/api/region-locks/status/";
    const HEARTBEAT_MS = 3000;

    let suppressChange = false;
    let currentLocks = {};
    let lastLockSignature = null;
    let heartbeatBusy = false;
    // Regions with a user-triggered acquire still in flight.
    const pendingAcquire = new Set();

    function csrfToken() {
        return (typeof getCookie === "function") ? getCookie("csrftoken") : "";
    }

    function regionCheckbox(region) {
        return document.querySelector('.region-checkbox[value="' + region + '"]');
    }

    function setNote(region, text) {
        const cb = regionCheckbox(region);
        if (!cb) return;
        const label = cb.closest("label");
        if (!label) return;
        let note = label.querySelector(".region-lock-note");
        if (!text) {
            if (note) note.remove();
            return;
        }
        if (!note) {
            note = document.createElement("span");
            note.className = "region-lock-note";
            label.appendChild(note);
        }
        note.textContent = " " + text;
    }

    function applyLockMap(locks) {
        currentLocks = locks || {};
        REGION_KEYS.forEach(function (region) {
            const info = currentLocks[region] || { locked: false };
            const cb = regionCheckbox(region);
            if (!cb) return;

            // While our own acquire is in flight, a stale status response must
            // not disable or uncheck the region we just selected.
            const pending = pendingAcquire.has(region);
            const lockedByOther = !!info.locked && !info.mine && !pending;
            suppressChange = true;
            cb.disabled = lockedByOther;
            // A temporary lock held by someone else must not silently clear the
            // user's durable selection. Keep the checkbox checked (but disabled)
            // when the Django session still owns that region.
            if (lockedByOther && !isPersistedSelection(region)) cb.checked = false;
            suppressChange = false;

            if (lockedByOther) {
                setNote(region, "(in use by " + (info.by || "another user") + ")");
            } else if (info.locked && info.mine) {
                setNote(region, "(yours)");
            } else {
                setNote(region, "");
            }
        });

        // Pages without CR Planning checkboxes (Region CRs, NIAM) subscribe to
        // this event to re-render their rows as read-only while another user
        // holds a selected region. Only notify when the lock state actually
        // changes; the heartbeat otherwise fires every 3 seconds.
        const signature = JSON.stringify(currentLocks);
        if (signature !== lastLockSignature) {
            lastLockSignature = signature;
            document.dispatchEvent(new CustomEvent("region-locks:updated", {
                detail: { locks: currentLocks },
            }));
        }
    }

    function selectedRegions() {
        return Array.prototype.slice
            .call(document.querySelectorAll(".region-checkbox:checked"))
            .map(function (cb) { return cb.value; });
    }

    function persistedSelection() {
        const persisted = Array.isArray(window.SELECTED_REGIONS)
            ? window.SELECTED_REGIONS
            : [];
        return persisted
            .map(function (value) { return String(value).toLowerCase(); })
            .filter(function (value, index, all) {
                return value && REGION_KEYS.indexOf(value) !== -1 &&
                    all.indexOf(value) === index;
            });
    }

    function managedRegions() {
        // Region CRs and NIAM have no CR Planning checkboxes; they expose their
        // persisted selection through window.getRegionLockRegions so the same
        // heartbeat can renew and release their locks. An explicit empty list
        // (e.g. a read-only role) is respected and never falls back.
        if (typeof window.getRegionLockRegions === "function") {
            try {
                const provided = window.getRegionLockRegions();
                if (Array.isArray(provided)) {
                    return provided
                        .map(function (value) { return String(value).toLowerCase(); })
                        .filter(function (value, index, all) {
                            return value && all.indexOf(value) === index;
                        });
                }
            } catch (e) { /* fall back below */ }
        }
        if (document.querySelector(".region-checkbox")) {
            return selectedRegions();
        }
        // Every other page renews the persisted session selection so locks
        // survive navigation; without this, moving from CR Planning to any
        // other page released every lock and let a second user take regions
        // in the gap, which made the checkboxes flicker on return.
        return persistedSelection();
    }

    function isPersistedSelection(region) {
        const persisted = Array.isArray(window.SELECTED_REGIONS)
            ? window.SELECTED_REGIONS
            : [];
        return persisted.some(function (value) {
            return String(value).toLowerCase() === region;
        });
    }

    function postForm(url, regions) {
        const body = new FormData();
        body.append("regions", (regions || []).join(","));
        return fetch(url, {
            method: "POST",
            headers: { "X-CSRFToken": csrfToken() },
            body: body,
        }).then(function (resp) { return resp.json(); });
    }

    function refreshStatus() {
        return fetch(STATUS_URL, { headers: { "X-Requested-With": "XMLHttpRequest" } })
            .then(function (resp) { return resp.json(); })
            .then(function (data) {
                if (data && data.locks) applyLockMap(data.locks);
                return data;
            })
            .catch(function () { /* poll failures are non-fatal */ });
    }

    function acquire(regions, notify) {
        if (!regions || !regions.length) return Promise.resolve(true);
        return postForm(ACQUIRE_URL, regions)
            .then(function (data) {
                if (data && data.locks) applyLockMap(data.locks);
                if (data && data.conflicts && data.conflicts.length) {
                    if (notify) {
                        const names = data.conflicts
                            .map(function (c) { return c.region + " (held by " + c.locked_by + ")"; })
                            .join(", ");
                        window.alert("Some region(s) are already selected by another user: " + names);
                    }
                    return false;
                }
                return true;
            })
            .catch(function () {
                if (notify) window.alert("Could not lock the selected region(s). Please retry.");
                return false;
            });
    }

    function release(regions) {
        return postForm(RELEASE_URL, regions)
            .then(function () { return refreshStatus(); })
            .catch(function () { /* best effort */ });
    }

    function heartbeat() {
        // Never stack heartbeats: on a slow server the 3 s interval used to
        // queue acquire requests faster than they completed.
        if (document.hidden || heartbeatBusy) return;
        heartbeatBusy = true;
        const done = function () { heartbeatBusy = false; };
        const regions = managedRegions();
        if (regions.length) {
            acquire(regions, false).then(done, done);
        } else {
            refreshStatus().then(done, done);
        }
    }

    function onChange(event) {
        if (suppressChange) return;
        const cb = event.target;
        if (!cb || !cb.classList || !cb.classList.contains("region-checkbox")) return;

        const region = cb.value;
        if (cb.checked) {
            pendingAcquire.add(region);
            acquire([region], true).then(function (ok) {
                pendingAcquire.delete(region);
                if (!ok) cb.checked = false;
            });
        } else {
            release([region]);
        }
    }

    // Reconcile the checkbox state with the persisted session selection after
    // the async /api/region-selection/ fetch. Single writer (this script) plus
    // suppressChange avoids the change-event feedback loop that flickered the
    // checkboxes when the page restore raced the lock heartbeat.
    function syncPersistedSelection(regions) {
        window.SELECTED_REGIONS = Array.isArray(regions) ? regions : [];
        applyLockMap(currentLocks || {});
        REGION_KEYS.forEach(function (region) {
            const cb = regionCheckbox(region);
            if (!cb) return;
            const info = currentLocks[region] || { locked: false };
            if (!!info.locked && !info.mine) return; // keep the conflict state
            suppressChange = true;
            cb.checked = isPersistedSelection(region);
            suppressChange = false;
        });
    }

    function boot() {
        refreshStatus();
        document.addEventListener("change", onChange, true);
        setInterval(heartbeat, HEARTBEAT_MS);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", boot);
    } else {
        boot();
    }

    // Expose for other scripts / debugging.
    window.RegionLocks = {
        refreshStatus: refreshStatus,
        acquire: acquire,
        release: release,
        managedRegions: managedRegions,
        syncPersistedSelection: syncPersistedSelection,
        getLocks: function () { return currentLocks; },
    };
})();
