// alert.js: Simple alert/loader system for LocalRAG

(function () {
    const alertBlock = document.getElementById('alert-block');
    const loaderOverlay = document.getElementById('global-loader');

    function clearAlert() {
        if (alertBlock) {
            alertBlock.replaceChildren();
        }
    }

    function showAlert(message, type = 'info', timeout = 3500) {
        if (!alertBlock) {
            return;
        }
        const notice = document.createElement('div');
        notice.className = 'alert alert-' + type;
        notice.setAttribute('role', 'status');
        notice.textContent = message;
        alertBlock.replaceChildren(notice);
        if (timeout > 0) {
            setTimeout(() => notice.remove(), timeout);
        }
    }

    function showLoader() {
        if (!loaderOverlay) {
            return;
        }
        loaderOverlay.hidden = false;
        loaderOverlay.setAttribute('aria-hidden', 'false');
        requestAnimationFrame(function () {
            loaderOverlay.classList.add('is-active');
        });
    }

    function hideLoader() {
        if (!loaderOverlay) {
            return;
        }
        loaderOverlay.classList.remove('is-active');
        loaderOverlay.setAttribute('aria-hidden', 'true');
        setTimeout(function () {
            if (loaderOverlay && !loaderOverlay.classList.contains('is-active')) {
                loaderOverlay.hidden = true;
            }
        }, 220);
    }

    function hideAlert() {
        clearAlert();
        hideLoader();
    }

    window.showAlert = showAlert;
    window.hideAlert = hideAlert;
    window.showLoader = showLoader;
    window.hideLoader = hideLoader;

    // htmx global events for loader UX
    if (window.htmx) {
        document.body.addEventListener('htmx:beforeRequest', function (evt) {
            if (!['ask-form', 'status-card', 'reindex-btn'].includes(evt.detail.elt.id)) showLoader();
        });
        document.body.addEventListener('htmx:afterSwap', function () {
            hideLoader();
        });
        document.body.addEventListener('htmx:afterRequest', function () {
            hideLoader();
        });
        document.body.addEventListener('htmx:responseError', function (evt) {
            hideLoader();
            const target = evt.detail.target;
            if (target && (['ask-response', 'status-card', 'reindex-btn'].includes(target.id) ||
                    (target.id === 'model' && target.disabled))) {
                return; // The form shows a localized failure next to the affected field.
            }
            showAlert(document.getElementById('app').dataset.requestFailed, 'error', 5000);
        });
    }
})();
