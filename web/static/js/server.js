// The server exposes a query form only. Keep drafts in memory for a language swap.
(() => {
    const byId = id => document.getElementById(id);
    let draft;

    function updateSubmit() {
        byId("ask-btn").disabled = !byId("question").value.trim() ||
            !!byId("ask-form").querySelector("option:checked:disabled");
        byId("auto-model-hint").hidden = !!byId("model").value || byId("model").selectedOptions[0]?.disabled;
        byId("query-limit").textContent = byId("topk").validity.valid ? byId("topk").value : "—";
    }

    function setBusy(busy, failed = false) {
        byId("query-fields").disabled = busy;
        byId("language-switch").disabled = busy;
        byId("response").setAttribute("aria-busy", String(busy));
        const status = byId("request-status");
        status.textContent = busy ? status.dataset.loading : failed ? status.dataset.failure : "";
        status.classList.toggle("failed", failed);
        updateSubmit();
    }

    function validateLimit(field) {
        const error = byId("topk-error");
        // The API expects a decimal integer. Number inputs also accept e.g. 1e1.
        field.setCustomValidity(field.value && !/^\d+$/.test(field.value) ? error.textContent : "");
        if (field.validity.valid) {
            error.hidden = true;
            field.removeAttribute("aria-invalid");
        }
    }

    // Native validation runs before submit, even when <details> is closed.
    document.addEventListener("invalid", event => {
        if (event.target.id !== "topk") return;
        event.preventDefault();
        byId("query-options").open = true;
        byId("topk-error").hidden = false;
        event.target.setAttribute("aria-invalid", "true");
        event.target.focus();
    }, true);

    document.addEventListener("input", event => {
        if (event.target.form !== byId("ask-form")) return;
        if (event.target.id === "topk") validateLimit(event.target);
        byId("response").replaceChildren();
        byId("request-status").textContent = "";
        byId("request-status").classList.remove("failed");
        updateSubmit();
    });

    document.addEventListener("htmx:beforeRequest", event => {
        if (event.detail.elt.id === "language-switch") {
            draft = {fields: new FormData(byId("ask-form")), expanded: byId("query-options").open};
        } else {
            byId("response").replaceChildren();
        }
        setBusy(true);
    });

    document.addEventListener("htmx:afterSettle", () => {
        if (!draft) return;
        const app = byId("app");
        document.documentElement.lang = app.lang;
        document.documentElement.dir = app.dir;
        document.title = app.querySelector("h1").textContent + " · LocalRAG Server";
        const form = byId("ask-form");
        for (const control of form.elements) {
            if (!control.name) continue;
            const value = draft.fields.get(control.name);
            if (control.type === "checkbox") control.checked = value !== null;
            else if (control.options) {
                if (value !== null) control.value = value;
                // A removed choice must not become Automatic. A disabled prompt
                // is absent from FormData on subsequent language switches.
                if (value === null || control.selectedIndex < 0) {
                    const prompt = new Option(form.dataset.reselect, "");
                    prompt.disabled = true;
                    control.add(prompt);
                    prompt.selected = true;
                }
            } else if (value !== null) control.value = value;
        }
        validateLimit(byId("topk"));
        byId("query-options").open = draft.expanded;
        draft = undefined;
        updateSubmit();
        byId("language-switch").focus();
    });

    document.addEventListener("htmx:afterRequest", event => {
        const failed = !event.detail.successful || event.detail.xhr.status === 204;
        if (failed) {
            draft = undefined;
            byId("language-switch").value = byId("app").lang;
        }
        setBusy(false, failed);
    });

    updateSubmit();
})();
