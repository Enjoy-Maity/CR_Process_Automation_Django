(function () {
    "use strict";

    var MONTHS = [
        "Jan", "Feb", "Mar", "Apr", "May", "Jun",
        "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"
    ];
    var nativeValue = Object.getOwnPropertyDescriptor(
        window.HTMLInputElement.prototype,
        "value"
    );

    function formatDate(isoValue) {
        var match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(isoValue || "");
        if (!match) return "";
        var month = Number(match[2]);
        if (month < 1 || month > 12) return "";
        return Number(match[3]) + "-" + MONTHS[month - 1] + "-" + match[1];
    }

    function enhance(input) {
        if (!input || input.dataset.dateDisplay === "true") return;
        input.dataset.dateDisplay = "true";

        var field = document.createElement("span");
        field.className = "date-field";
        input.parentNode.insertBefore(field, input);
        field.appendChild(input);

        var display = document.createElement("span");
        display.className = "date-field-display";
        display.setAttribute("aria-hidden", "true");
        field.appendChild(display);

        input.classList.add("date-field-native");

        function refresh() {
            var label = formatDate(input.value);
            display.textContent = label || "Select date";
            field.classList.toggle("is-empty", !label);
        }

        // Page scripts restore saved dates by assigning input.value directly.
        // Keep the visible label in sync without requiring them to fire events.
        try {
            Object.defineProperty(input, "value", {
                configurable: true,
                get: function () {
                    return nativeValue.get.call(this);
                },
                set: function (value) {
                    nativeValue.set.call(this, value);
                    refresh();
                }
            });
        } catch (error) {
            // The input still works; only programmatic updates need a change event.
        }

        input.addEventListener("input", refresh);
        input.addEventListener("change", refresh);
        // The native control is transparent and covers the whole field, but a
        // click on its text area only focuses it in most browsers. Open the
        // picker explicitly from the wrapper so every pixel of the field
        // (including its padding) triggers the widget.
        field.addEventListener("click", function () {
            if (input.disabled || input.readOnly) return;
            if (typeof input.showPicker !== "function") return;
            try {
                input.showPicker();
            } catch (error) {
                // Already open (clicked the native indicator) or unsupported.
            }
        });
        input._dateRefresh = refresh;
        refresh();
    }

    function init() {
        document.querySelectorAll('input[type="date"]').forEach(enhance);
    }

    if (document.readyState === "loading") {
        document.addEventListener("DOMContentLoaded", init);
    } else {
        init();
    }

    // Inline page scripts can set a restored value before this file runs.
    window.addEventListener("pageshow", function () {
        document.querySelectorAll('input[type="date"]').forEach(function (input) {
            if (input._dateRefresh) input._dateRefresh();
        });
    });
})();
