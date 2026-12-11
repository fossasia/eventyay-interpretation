if (typeof BroadcastChannel !== 'undefined') {
    const handleOAuthComplete = function (event) {
        if (event.data === 'oauth_complete') {
            window.location.reload();
        }
    };
    try {
        const bcPrimary = new BroadcastChannel('voxbento_oauth');
        bcPrimary.onmessage = handleOAuthComplete;
    } catch (e) {}
    try {
        const bcLegacy = new BroadcastChannel('oauth_channel');
        bcLegacy.onmessage = handleOAuthComplete;
    } catch (e) {}
}

window.addEventListener('message', function (event) {
    if (event.origin === window.location.origin && event.data === 'oauth_complete') {
        window.location.reload();
    }
});

function openVoxbentoPopup(url, width, height) {
    width = parseInt(width || '600', 10);
    height = parseInt(height || '700', 10);
    const left = Math.max(0, Math.round(window.screenX + (window.outerWidth - width) / 2));
    const top = Math.max(0, Math.round(window.screenY + (window.outerHeight - height) / 2));
    const popup = window.open(
        url,
        'voxbento_oauth',
        'width=' + width + ',height=' + height + ',left=' + left + ',top=' + top + ',resizable=yes,scrollbars=yes,status=no'
    );
    if (popup && popup.focus) {
        popup.focus();
    }
    return popup;
}

// Global capture-phase click handler (CSP-safe, captures clicks before default navigation)
document.addEventListener('click', function (e) {
    const link = e.target && e.target.closest ? e.target.closest('.js-voxbento-popup') : null;
    if (link) {
        e.preventDefault();
        e.stopPropagation();
        const popup = openVoxbentoPopup(
            link.href,
            link.getAttribute('data-popup-width'),
            link.getAttribute('data-popup-height')
        );
        if (!popup || popup.closed || typeof popup.closed === 'undefined') {
            window.location.href = link.href;
        }
        return false;
    }
}, true);

// jQuery delegation fallback
if (typeof $ !== 'undefined') {
    $(document).on('click', '.js-voxbento-popup', function (e) {
        e.preventDefault();
        e.stopPropagation();
        const popup = openVoxbentoPopup(
            this.href,
            this.getAttribute('data-popup-width'),
            this.getAttribute('data-popup-height')
        );
        if (!popup || popup.closed || typeof popup.closed === 'undefined') {
            window.location.href = this.href;
        }
        return false;
    });
}

document.addEventListener('click', function (event) {
    const button = event.target && event.target.closest ? event.target.closest('.interpretation-room-toggle') : null;
    if (!button) return;
    event.preventDefault();
    event.stopPropagation();
    const selector = button.getAttribute('data-target');
    const panel = selector ? document.querySelector(selector) : null;
    if (!panel) return;
    const open = !panel.classList.contains('in');
    panel.classList.toggle('in', open);
    panel.classList.remove('collapsing');
    panel.style.height = '';
    button.setAttribute('aria-expanded', open ? 'true' : 'false');
}, true);

function placeInterpretationMessages() {
    const showingRooms = window.location.hash === '#rooms' || window.location.search.indexOf('room=') !== -1;
    const messageTarget = document.getElementById(showingRooms ? 'rooms' : 'services');
    if (!messageTarget) return;
    const flashes = [];
    document.querySelectorAll('.flash-message-text').forEach(function (text) {
        const alert = text.closest ? text.closest('.alert') : null;
        if (!alert || alert.closest('.interpretation-content')) return;
        flashes.push(alert);
    });
    if (!flashes.length) return;
    let holder = messageTarget.querySelector('.interpretation-tab-messages');
    if (!holder) {
        holder = document.createElement('div');
        holder.className = 'interpretation-tab-messages';
        messageTarget.insertBefore(holder, messageTarget.firstChild);
    }
    flashes.forEach(function (alert) {
        holder.appendChild(alert);
    });
}

document.addEventListener('DOMContentLoaded', function () {
    placeInterpretationMessages();

    // Auto-dismiss success alerts after 5 seconds
    const successAlerts = document.querySelectorAll('.alert-success');
    successAlerts.forEach(function (alert) {
        setTimeout(function () {
            alert.style.transition = 'opacity 0.8s ease-out';
            alert.style.opacity = '0';
            setTimeout(function () {
                if (alert.parentNode) {
                    alert.parentNode.removeChild(alert);
                } else {
                    alert.style.display = 'none';
                }
            }, 800);
        }, 5000);
    });

    // Deep-linking to rooms tab and specific room panel
    if (window.location.hash === '#rooms' || window.location.search.indexOf('room=') !== -1) {
        if (typeof $ !== 'undefined' && $('.nav-tabs a[href="#rooms"]').length) {
            $('.nav-tabs a[href="#rooms"]').tab('show');
        }
    }
    const match = window.location.search.match(/room=(\d+)/);
    if (match && match[1]) {
        const panel = document.getElementById('room-panel-' + match[1]);
        if (panel) {
            panel.classList.add('in');
            panel.classList.remove('collapsing');
            panel.style.height = '';
            const toggle = document.querySelector('[data-target="#room-panel-' + match[1] + '"]');
            if (toggle) toggle.setAttribute('aria-expanded', 'true');
            if (panel.scrollIntoView) {
                panel.scrollIntoView({ block: 'center' });
            }
        }
    }

    const roomsList = document.getElementById('interpretation-rooms-list');
    const roomsSearch = document.getElementById('interpretation-rooms-search');
    const roomsStatusFilter = document.getElementById('interpretation-rooms-status-filter');
    if (roomsList && (roomsSearch || roomsStatusFilter)) {
        const applyRoomsFilter = function () {
            const query = (roomsSearch && roomsSearch.value ? roomsSearch.value : '').trim().toLowerCase();
            const status = roomsStatusFilter && roomsStatusFilter.value ? roomsStatusFilter.value : 'all';
            const blocks = roomsList.querySelectorAll('.interpretation-room-block');
            blocks.forEach(function (block) {
                const title = block.querySelector('.room-title');
                const name = ((title && title.textContent) || block.getAttribute('data-room-name') || '').trim().toLowerCase();
                const roomStatus = block.getAttribute('data-room-status') || '';
                const matchesQuery = !query || name.indexOf(query) !== -1;
                const matchesStatus = status === 'all' || roomStatus === status;
                block.classList.toggle('is-hidden', !(matchesQuery && matchesStatus));
            });
        };
        if (roomsSearch) {
            roomsSearch.addEventListener('input', applyRoomsFilter);
        }
        if (roomsStatusFilter) {
            roomsStatusFilter.addEventListener('change', applyRoomsFilter);
        }
    }

    const servicesSearch = document.getElementById('interpretation-services-search');
    if (servicesSearch) {
        const applyServicesFilter = function () {
            const query = (servicesSearch.value || '').trim().toLowerCase();
            const cards = document.querySelectorAll('.interpretation-service-card');
            cards.forEach(function (card) {
                const name = (card.getAttribute('data-service-name') || '').toLowerCase();
                const id = (card.getAttribute('data-service-id') || '').toLowerCase();
                const matches = !query || name.indexOf(query) !== -1 || id.indexOf(query) !== -1;
                card.classList.toggle('is-hidden', !matches);
            });
        };
        servicesSearch.addEventListener('input', applyServicesFilter);
    }
});
