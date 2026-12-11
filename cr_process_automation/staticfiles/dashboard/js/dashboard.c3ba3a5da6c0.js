function getCookie(name) {
    let cookieValue = null;
    if (document.cookie && document.cookie !== "") {
        const cookies = document.cookie.split(";");
        for (let i = 0; i < cookies.length; i++) {
            const cookie = cookies[i].trim();
            if (cookie.substring(0, name.length + 1) === (name + "=")) {
                cookieValue = decodeURIComponent(cookie.substring(name.length + 1));
                break;
            }
        }
    }
    return cookieValue;
}

function showMessage(message) {
    if (message) {
        window.alert(message);
    }
}

function formatLogItem(log) {
    const timestamp = log.timestamp ? `<span class="log-sep">----</span> <span class="log-time">${log.timestamp}</span>` : '';
    return `<li class="task-log-entry"><span class="task-log-message">${log.message}</span>${timestamp}</li>`;
}

const LIVE_TASK_STATUSES = new Set([
    'Running',
    'Waiting for Password',
    'Waiting for OTP',
    'Waiting for Sign-in Approval',
]);

function updateDownloadArea(row, task) {
    const link = row.querySelector('.js-download-link');
    const placeholder = row.querySelector('.js-download-placeholder');
    if (!link) return;
    const wasReady = !link.classList.contains('hidden');
    if (task.download_ready) {
        link.href = task.download_url;
        link.classList.remove('hidden');
        if (placeholder) placeholder.classList.add('hidden');
        if (!wasReady) {
            link.classList.remove('just-ready');
            void link.offsetWidth;
            link.classList.add('just-ready');
            window.setTimeout(function () { link.classList.remove('just-ready'); }, 900);
        }
    } else {
        link.classList.add('hidden');
        link.classList.remove('just-ready');
        if (placeholder) placeholder.classList.remove('hidden');
    }
}

function updateStatusCell(row, task) {
    const status = (task && task.status) || 'Pending';
    const statusCell = row.querySelector('.js-task-status');

    const startBtn = row.querySelector('.js-start-task');
    if (startBtn) {
        const active = !!(task && task.is_active);
        startBtn.disabled = active;
        startBtn.textContent = active ? 'Running...' : 'Start';
    }

    if (!statusCell) return;

    const live = LIVE_TASK_STATUSES.has(status);
    let tone = '';
    if (status === 'Completed') tone = 'status-success';
    else if (status === 'Failed' || status === 'Unsuccessful') tone = 'status-failed';
    else if (live) tone = 'status-progress';

    statusCell.textContent = status;
    statusCell.dataset.status = status;
    statusCell.className = [
        'status-badge',
        'compact-status',
        'js-task-status',
        tone,
        live ? 'is-live' : '',
    ].filter(Boolean).join(' ');
}

function updateCountCells(row, task) {
    const body = document.body;
    const selectedOption = body ? body.dataset.selectedOption : null;
    if (selectedOption === 'cr_planning') {
        return;
    }
    
    const mappings = {
        '.js-total-crs': task.total_crs,
        '.js-north-crs': task.north_crs,
        '.js-west-crs': task.west_crs,
        '.js-east-crs': task.east_crs,
        '.js-south-crs': task.south_crs,
    };
    Object.entries(mappings).forEach(([selector, value]) => {
        const cell = row.querySelector(selector);
        if (cell) cell.textContent = value ?? 0;
    });
}

// Track which task/run currently has an iframe open, and what type,
// so we don't reset the iframe src while the user is typing. The run_key is
// part of the contract: a stale iframe must never set another run's event.
let activeIframeTaskId = null;
let activeIframeType = null;   // 'otp' | 'password' | 'notice' | 'alert'
let activeIframeRunKey = null;

// Prompts the user closed on purpose. They stay closed for the same
// (task, type, run) until the backend stops requesting them; otherwise the
// 500 ms poll reopened the overlay immediately and the page felt frozen.
const dismissedAuthKeys = new Set();

function authPromptKey(taskId, type, runKey) {
    return `${taskId}|${type}|${runKey || ''}`;
}

function openAuthIframe(taskId, type, runKey = '') {
    const authOverlay = document.getElementById('auth-overlay');
    const authIframe = document.getElementById('auth-iframe');
    if (!authOverlay || !authIframe) return;
    if (dismissedAuthKeys.has(authPromptKey(taskId, type, runKey))) return;

    // Only (re)load the iframe when the task, run or type changes
    // (don't reload while user is typing)
    if (
        activeIframeTaskId !== taskId ||
        activeIframeType !== type ||
        activeIframeRunKey !== runKey
    ) {
        const query = new URLSearchParams({
            task_id: String(taskId),
            run_key: String(runKey || ''),
        }).toString();
        let url;
        if (type === 'password') {
            url = `/playwright-password-iframe/?${query}`;
        } else if (type === 'notice') {
            url = `/playwright-notice-iframe/?${query}`;
        } else if (type === 'alert') {
            url = `/playwright-alert-iframe/?${query}`;
        } else {
            url = `/playwright-auth-iframe/?${query}`;
        }
        authIframe.src = url;
        // The sign-in code needs a little more room than the auth form.
        authIframe.style.height =
            (type === 'notice') ? '340px' :
            (type === 'alert') ? '320px' : '';
        activeIframeTaskId = taskId;
        activeIframeType = type;
        activeIframeRunKey = runKey;
    }
    authOverlay.style.display = 'flex';
    authOverlay.classList.add('is-open');
    authOverlay.setAttribute('aria-hidden', 'false');
}

function closeAuthIframe(dismissed) {
    const authOverlay = document.getElementById('auth-overlay');
    const authIframe = document.getElementById('auth-iframe');
    if (dismissed && activeIframeTaskId !== null && activeIframeType) {
        dismissedAuthKeys.add(
            authPromptKey(activeIframeTaskId, activeIframeType, activeIframeRunKey)
        );
    }
    if (authOverlay) {
        authOverlay.style.display = 'none';
        authOverlay.classList.remove('is-open');
        authOverlay.setAttribute('aria-hidden', 'true');
    }
    if (authIframe) {
        authIframe.src = '';
        authIframe.style.height = '';
    }
    activeIframeTaskId = null;
    activeIframeType = null;
    activeIframeRunKey = null;
}

// The shared overlay lives in base_main.html; bind its close button once the
// DOM is ready (page scripts such as night_execution.js bind it as well).
function bindAuthCloseBtn() {
    const closeBtn = document.getElementById('auth-modal-close');
    if (closeBtn) {
        closeBtn.addEventListener('click', function () { closeAuthIframe(true); });
    }
}
if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bindAuthCloseBtn);
} else {
    bindAuthCloseBtn();
}

// Alert dialogs raised by the backend (e.g. missing/wrong NIAM credentials).
// They open in the same iframe overlay as the password / OTP prompts. Remember
// which ones were shown so the 3-second poll does not reopen them.
const seenAlertKeys = new Set();

function appAlertKey(task) {
    return `${task.id}:${task.run_key || ''}:${task.alert_seq || 0}`;
}

function showPendingAlert(tasks) {
    let alertTask = null;
    let alertKey = '';
    (tasks || []).forEach(task => {
        const needed =
            task.alert_required === true ||
            task.alert_required === 'true' ||
            task.alert_required === 1;
        if (!needed) return;
        const key = appAlertKey(task);
        if (seenAlertKeys.has(key)) return;
        // Prefer the most recent alert when several are pending.
        if (!alertTask || Number(task.alert_seq || 0) >= Number(alertTask.alert_seq || 0)) {
            alertTask = task;
            alertKey = key;
        }
    });
    if (!alertTask) return;
    if (!document.getElementById('auth-overlay')) return;
    openAuthIframe(alertTask.id, 'alert', alertTask.run_key || '');
    // The iframe now owns the dialog; only reopen it for a NEW alert
    // (different run / alert_seq), not on every poll.
    seenAlertKeys.add(alertKey);
}

let dashboardPollBusy = false;

const ACTIVE_TASK_STATUSES = new Set([
    "Running",
    "Waiting for Password",
    "Waiting for OTP",
    "Waiting for Sign-in Approval",
]);

function isActiveTaskStatus(status) {
    return ACTIVE_TASK_STATUSES.has(String(status || "").trim());
}

function renderRunningTasks(container, runningTasks) {
    if (!container) return;
    const items = Array.isArray(runningTasks) ? runningTasks : [];
    const signature = items
        .map(item => `${item.task_id}|${item.name}|${item.status}`)
        .join("~");
    if (container.dataset.signature === signature) return;
    container.dataset.signature = signature;
    container.replaceChildren();

    if (!items.length) {
        const empty = document.createElement("p");
        empty.className = "running-task-empty";
        empty.textContent = "No task is running currently.";
        container.appendChild(empty);
        return;
    }

    const list = document.createElement("ul");
    list.className = "running-task-list";
    items.forEach(function (item) {
        const entry = document.createElement("li");
        entry.className = "running-task-item";
        entry.dataset.taskId = item.task_id;
        const name = document.createElement("span");
        name.className = "running-task-name";
        name.textContent = item.name;
        const status = document.createElement("span");
        status.className = "running-task-status";
        status.textContent = item.status;
        entry.appendChild(name);
        entry.appendChild(status);
        list.appendChild(entry);
    });
    container.appendChild(list);
}

function currentCrPlanningFilters() {
    const body = document.body;
    if (!body || body.dataset.selectedOption !== 'cr_planning') return null;

    const filters = { cr_planning: '1' };
    const dateInput = document.getElementById('cr_filter_date');
    const date = dateInput ? dateInput.value.trim() : '';
    const regions = Array.prototype.slice
        .call(document.querySelectorAll('.region-checkbox:checked'))
        .map(function (cb) { return cb.value; });
    if (!date || regions.length === 0) return filters;
    filters.date = date;
    filters.regions = regions.join(',');
    return filters;
}

async function refreshTaskPanels() {
    // The 500 ms interval must never pile requests up: a slow dashboard-data
    // response used to queue dozens of overlapping fetches and starve the
    // region/filter endpoints behind them.
    if (dashboardPollBusy) return;
    dashboardPollBusy = true;
    try {
        // CR Planning sends the selected night/regions so the backend can
        // decide download readiness from actual per-region files (AND).
        const filters = currentCrPlanningFilters();
        const url = filters
            ? `/api/task/dashboard-data/?${new URLSearchParams(filters).toString()}`
            : '/api/task/dashboard-data/';
        const response = await fetch(url);
        const data = await response.json();
        const runningBox = document.getElementById('running-task-box');
        const logBox = document.getElementById('task-log-box');

        if (runningBox) renderRunningTasks(runningBox, data.running_tasks);
        if (logBox) {
            const logs = data.logs || [];
            const signature = logs.slice(0, 3).map(item => item.message).join('|');
            if (logBox.dataset.signature !== signature) {
                logBox.dataset.signature = signature;
                logBox.innerHTML = `<ul class="log-list">${logs.map(formatLogItem).join('')}</ul>`;
                const newest = logBox.querySelector('.task-log-entry');
                if (newest) newest.classList.add('log-enter');
            }
        }

        // Track whether ANY task still needs input this cycle
        let anyInputRequired = false;
        // Prompts the backend still wants this cycle; anything else a user
        // dismissed may be forgotten so a later re-request can reopen it.
        const requiredPromptKeys = new Set();

        // Read-only notices (Microsoft Authenticator sign-in code) may belong to
        // a task that has no table row on this page, so scan every task.
        const noticeTask = (data.tasks || []).find(task => {
            const noticeNeeded =
                task.notice_required === true ||
                task.notice_required === 'true' ||
                task.notice_required === 1;
            return noticeNeeded &&
                isActiveTaskStatus(task.status) &&
                String(task.notice_text || '').trim() !== '';
        });

        if (noticeTask) {
            anyInputRequired = true;
            requiredPromptKeys.add(
                authPromptKey(noticeTask.id, 'notice', noticeTask.run_key || '')
            );
            openAuthIframe(noticeTask.id, 'notice', noticeTask.run_key || '');
        }

        document.querySelectorAll('tr[data-task-id]').forEach(row => {
        const taskId = parseInt(row.getAttribute('data-task-id'), 10);
        const task = (data.tasks || []).find(item => Number(item.id) === taskId);
        if (!task) return;

        updateStatusCell(row, task);
        updateDownloadArea(row, task);
        updateCountCells(row, task);

        const passwordNeeded =
            task.password_required === true ||
            task.password_required === 'true' ||
            task.password_required === 1;

        const otpNeeded =
            task.otp_required === true ||
            task.otp_required === 'true' ||
            task.otp_required === 1;

        // Debug (remove after confirming)
        if (passwordNeeded || otpNeeded) {
            console.log(`Task ${taskId} needs input:`,
                { passwordNeeded, otpNeeded,
                raw_pwd: task.password_required, raw_otp: task.otp_required });
        }

        const taskStatus = String(task.status || "").trim();
        if (passwordNeeded && taskStatus === "Waiting for Password") {
            anyInputRequired = true;
            requiredPromptKeys.add(
                authPromptKey(task.id, 'password', task.run_key || '')
            );
            openAuthIframe(task.id, 'password', task.run_key || '');
        } else if (otpNeeded && taskStatus === "Waiting for OTP") {
            anyInputRequired = true;
            requiredPromptKeys.add(
                authPromptKey(task.id, 'otp', task.run_key || '')
            );
            openAuthIframe(task.id, 'otp', task.run_key || '');
        }
    });

        for (const key of Array.from(dismissedAuthKeys)) {
            if (!requiredPromptKeys.has(key)) dismissedAuthKeys.delete(key);
        }

        // Blocking alert dialog (e.g. missing/wrong NIAM credentials) opens in
        // the same overlay as the password / OTP prompts. Interactive prompts
        // and the time-sensitive sign-in code keep priority; the alert shows
        // once they are done.
        if (
            activeIframeType !== 'password' &&
            activeIframeType !== 'otp' &&
            activeIframeType !== 'notice'
        ) {
            showPendingAlert(data.tasks);
        }

        // If the backend cleared both flags (input submitted or timed out)
        // and an iframe is still showing, close it automatically. The alert
        // dialog stays until the user dismisses it (OK / X) or it is cleared.
        if (
            !anyInputRequired &&
            activeIframeTaskId !== null &&
            activeIframeType !== 'alert'
        ) {
            closeAuthIframe();
        }
    } catch (err) {
        console.error("Failed to fetch dashboard data:", err);
    } finally {
        dashboardPollBusy = false;
    }
}

async function startTask(taskId, row) {
    const dateInput = document.getElementById('cr_filter_date');
    const selectedDate = dateInput ? dateInput.value : '';

    // Never race a pending region-selection save: the server validates the
    // posted regions against the persisted session selection, and a start
    // that lands first would be rejected with "Region Not Selected".
    if (typeof window.waitForRegionSelection === 'function') {
        try {
            await window.waitForRegionSelection();
        } catch (err) {
            // Proceed with the start; the server re-validates anyway.
        }
    }

    const regions = document.querySelectorAll('input[class="region-checkbox"]:checked:not(:disabled)');
    const regionValues = Array.from(regions).map(input => input.value).join(',');

    const formData = new FormData();
    formData.append('date', selectedDate);
    // Send both spellings during the rollout: the backend now treats the
    // plural value as authoritative, while older handlers still read singular.
    formData.append('regions', regionValues);
    formData.append('region', regionValues);

    try {
        const response = await fetch(`/api/task/start/${taskId}/`, {
            method: 'POST',
            headers: { 'X-CSRFToken': getCookie('csrftoken') },
            body: formData,
        });
        
        const data = await response.json();
        
        if (!response.ok || !data.ok) {
            // Show error with title and message
            showErrorAlert(data.title || 'Error', data.message || 'Task start failed.');
            const btn = document.querySelector(`button[data-task-id="${taskId}"]`);
            if (btn) {
                btn.disabled = false;
                btn.textContent = 'Start';
            }
            return;
        }

        // Success handling
        if (row) {
            updateStatusCell(row, { status: data.status || 'Running', is_active: true });
        }
        await refreshTaskPanels();
        
    } catch (error) {
        const btn = document.querySelector(`button[data-task-id="${taskId}"]`);
        if (btn) {
            btn.disabled = false;
            btn.textContent = 'Start';
        }
        console.error("Error:", error);
        showErrorAlert('Network Error', 'Failed to communicate with server.');
    }
}

function showErrorAlert(title, message) {
    // You can use your existing showMessage function or create a more detailed one
    window.alert(`${title}\n\n${message}`);
    // Or use a better UI component like Bootstrap modal, Toastr, etc.
}

document.addEventListener('click', async function (e) {
    const startBtn = e.target.closest('.js-start-task');
    if (!startBtn) return;

    // 1. STOP everything else immediately
    e.preventDefault();
    e.stopImmediatePropagation();

    // 2. Guard Clause: Don't do anything if already processing
    if (startBtn.disabled) return;

    // 3. Visual feedback
    startBtn.disabled = true;
    startBtn.textContent = 'Starting...';

    const row = startBtn.closest('tr');
    await startTask(startBtn.dataset.taskId, row);
}, true);

// Listener for when the Iframe successfully posts the password or 2FA code
window.addEventListener('message', function (event) {
    if (event.data && event.data.action === 'close_iframe') {
        closeAuthIframe();

        // Force an immediate refresh to clear the "otp_required" /
        // "password_required" state visually
        refreshTaskPanels();
    }
});

// Allow closing the modal via the X button too (keeps tracking vars in sync)
// document.addEventListener('DOMContentLoaded', function () {
//     const authOverlay = document.getElementById('auth-overlay');
//     if (authOverlay) {
//         const closeBtn = authOverlay.querySelector('button');
//         if (closeBtn) {
//             closeBtn.addEventListener('click', function () {
//                 closeAuthIframe();
//             });
//         }
//     }
// });

// Initial load
document.addEventListener('DOMContentLoaded', refreshTaskPanels);

// POLL THE SERVER EVERY 3 SECONDS  (required so the iframe auto-opens on
// password_required / otp_required)

async function waitForReplicaSync(syncId) {
    while (true) {
        const resp = await fetch(`/api/replica-sync-status/${syncId}/`);
        const data = await resp.json();
        
        if (data.status === 'complete') {
            console.log('Replica is ready!');
            break;
        } else if (data.status.startsWith('failed')) {
            console.error('Replica sync failed:', data.status);
            break;
        }
        
        await new Promise(resolve => setTimeout(resolve, 500));  // Poll every 500ms
    }
}

setInterval(function () {
    if (document.hidden) return;
    refreshTaskPanels();
}, 500);
