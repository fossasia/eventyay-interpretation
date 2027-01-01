let activePopup = null;
let popupChannel = null;
let popupKey = null;

function finishConnection() {
    if (!activePopup) return;
    activePopup = null;
    popupKey = null;
    popupChannel?.close();
    popupChannel = null;
    window.location.reload();
}

window.addEventListener('message', (event) => {
    if (event.origin === window.location.origin && event.source === activePopup && event.data === 'oauth_complete') {
        finishConnection();
    }
});

window.addEventListener('storage', (event) => {
    if (event.key === popupKey && event.newValue === 'oauth_complete') finishConnection();
});

function openVoxbentoPopup(url, width, height) {
    width = parseInt(width || '600', 10);
    height = parseInt(height || '700', 10);
    const left = Math.max(0, Math.round(window.screenX + (window.outerWidth - width) / 2));
    const top = Math.max(0, Math.round(window.screenY + (window.outerHeight - height) / 2));
    const popup = window.open(
        url,
        '_blank',
        'width=' + width + ',height=' + height + ',left=' + left + ',top=' + top + ',resizable=yes,scrollbars=yes,status=no'
    );
    if (popup && popup.focus) {
        popup.focus();
    }
    return popup;
}

document.addEventListener('click', (event) => {
    const link = event.target.closest?.('.js-voxbento-popup');
    if (!link) return;
    event.preventDefault();
    const url = new URL(link.href);
    // The browser may sever window.opener when we visit VoxBento. Only the initiating
    // document listens on this channel, so another settings tab keeps its edits.
    popupChannel?.close();
    popupChannel = null;
    popupKey = null;
    if (window.crypto?.getRandomValues) {
        // getRandomValues is available on older browsers and HTTP development hosts too.
        const bytes = window.crypto.getRandomValues(new Uint8Array(16));
        const attempt = Array.from(bytes, value => value.toString(16).padStart(2, '0')).join('');
        popupKey = 'voxbento_oauth_' + attempt;
        url.searchParams.set('popup', attempt);
        if ('BroadcastChannel' in window) {
            try {
                popupChannel = new BroadcastChannel(popupKey);
                popupChannel.onmessage = (message) => {
                    if (message.target === popupChannel && message.data === 'oauth_complete') finishConnection();
                };
            } catch (error) {
                console.warn('VoxBento popup will use its opener to complete sign-in.', error);
            }
        }
    }
    activePopup = openVoxbentoPopup(url.href, link.dataset.popupWidth, link.dataset.popupHeight);
    if (!activePopup) {
        popupChannel?.close();
        popupChannel = null;
        popupKey = null;
        // A same-origin Video iframe cannot display the external sign-in page.
        window.top.location.href = link.href;
    }
}, true);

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
        document.querySelector('.nav-tabs a[href="#rooms"]')?.click();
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
