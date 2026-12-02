(function () {
    "use strict";

    const STORAGE_KEY = "cr-theme";

    function systemTheme() {
        return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
            ? "dark"
            : "light";
    }

    function savedTheme() {
        try {
            const value = localStorage.getItem(STORAGE_KEY);
            return value === "light" || value === "dark" ? value : "";
        } catch (err) {
            return "";
        }
    }

    function currentTheme() {
        return document.documentElement.dataset.theme || savedTheme() || systemTheme();
    }

    function syncButtons() {
        const dark = currentTheme() === "dark";
        const label = dark ? "Use light theme" : "Use dark theme";
        document.querySelectorAll("[data-theme-toggle]").forEach(function (button) {
            button.setAttribute("aria-pressed", String(dark));
            button.setAttribute("aria-label", label);
            button.title = label;
        });
    }

    function syncThemeColor() {
        const meta = document.querySelector('meta[name="theme-color"]');
        if (!meta) {
            return;
        }
        meta.setAttribute("content", currentTheme() === "dark" ? "#123039" : "#0b6bb8");
    }

    function apply(theme, persist) {
        const next = theme === "dark" || theme === "light" ? theme : systemTheme();
        document.documentElement.dataset.theme = next;
        if (persist) {
            try {
                localStorage.setItem(STORAGE_KEY, next);
            } catch (err) {
                // Storage can be disabled; the in-page choice still works.
            }
        }
        syncButtons();
        syncThemeColor();
    }

    function init() {
        apply(currentTheme(), false);

        document.querySelectorAll("[data-theme-toggle]").forEach(function (button) {
            button.addEventListener("click", function () {
                apply(currentTheme() === "dark" ? "light" : "dark", true);
            });
        });

        const media = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)");
        if (media) {
            const onChange = function (event) {
                if (!savedTheme()) apply(event.matches ? "dark" : "light", false);
            };
            if (typeof media.addEventListener === "function") {
                media.addEventListener("change", onChange);
            } else if (typeof media.addListener === "function") {
                media.addListener(onChange);
            }
        }

        window.addEventListener("storage", function (event) {
            if (event.key === STORAGE_KEY) apply(event.newValue || systemTheme(), false);
        });
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }
})();
