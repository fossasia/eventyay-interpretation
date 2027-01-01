document.addEventListener("DOMContentLoaded", function () {
    const bodyEl = document.getElementById("oauth-callback-body") || document.getElementById("oauth-error-body");
    const redirectUrl = bodyEl ? bodyEl.getAttribute("data-redirect-url") : "";
    const isSuccess = bodyEl && bodyEl.id === "oauth-callback-body" && bodyEl.getAttribute("data-success") === "true";

    if (isSuccess) {
        const attempt = bodyEl.dataset.popup;
        if (!attempt && !window.opener && redirectUrl) {
            window.location.replace(redirectUrl);
            return;
        }
        if (attempt) {
            const key = 'voxbento_oauth_' + attempt;
            try {
                if ('BroadcastChannel' in window) {
                    const channel = new BroadcastChannel(key);
                    channel.postMessage('oauth_complete');
                    channel.close();
                } else {
                    // Only a completion signal. Never put authorization data in browser storage.
                    localStorage.setItem(key, 'oauth_complete');
                    localStorage.removeItem(key);
                }
            } catch (error) {
                console.warn('Could not notify the VoxBento sign-in tab.', error);
            }
        }
        if (window.opener && !window.opener.closed) {
            window.opener.postMessage('oauth_complete', window.location.origin);
        }
    }

    const closeBtn = document.getElementById("btn-close-window");
    if (closeBtn) {
        closeBtn.addEventListener("click", function () {
            window.close();
            setTimeout(function () {
                if (!window.closed && redirectUrl) {
                    window.location.href = redirectUrl;
                }
            }, 300);
        });
    }

    if (isSuccess) {
        setTimeout(function () {
            window.close();

            // Fallback for full tabs where window.close is forbidden: navigate to redirectUrl
            setTimeout(function () {
                if (!window.closed && redirectUrl) {
                    window.location.href = redirectUrl;
                }
            }, 800);
        }, 600);
    }
});
