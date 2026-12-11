(function () {
    // Prefer the blocking inline script in overview.html. This is a fallback
    // for pages that only load the external file (room settings, interpreters).
    if (window.self !== window.top) {
        document.documentElement.classList.add('embedded-view');
    }
})();
