(() => {
    const HIDE_DELAY_MS = 600;
    const initializedPiles = new WeakSet();
    let activePopup = null;

    function createPopup(pile) {
        const cover = pile.querySelector('.files-icon-pile-cover');
        const icons = JSON.parse(pile.dataset.filesIcons);
        const popup = document.createElement('span');
        popup.className = 'files-icon-pile-popup';
        popup.popover = 'manual';
        popup.style.setProperty('--files-icon-rows', Math.ceil(icons.length / 5));
        icons.forEach((member, index) => {
            const [plugin, fragment] = Array.isArray(member) ? member : [member, null];
            const artwork = document.getElementById('abx-file-icon-' + plugin);
            const link = document.createElement('a');
            link.href = new URL(fragment ?? artwork?.dataset.fragment ?? '', cover.href);
            link.className = 'files-icon-plugin--' + plugin;
            link.dataset.tooltip = plugin;
            link.setAttribute('aria-label', artwork?.dataset.label || plugin);
            const row = Math.floor(index / 5);
            const count = Math.min(5, icons.length - row * 5);
            link.style.setProperty('--files-icon-member-left', (6 + (5 - count) * 11 + (index % 5) * 22) + 'px');
            if (row) link.style.setProperty('--files-icon-member-top', (8 + row * 18) + 'px');
            if (artwork) link.append(artwork.content.cloneNode(true));
            popup.append(link);
        });
        const caption = document.createElement('span');
        caption.className = 'files-icon-pile-label';
        caption.textContent = cover.dataset.tooltip;
        popup.append(caption);
        // Reuse the caption so the plugin name never covers the other icons.
        // When one input leaves, the other may still be pointing at a link.
        function updateCaption(event) {
            // Updating the caption under a stationary pointer can itself fire pointer events.
            let link = event.target.closest('a');
            if (!link) return;
            if (event.type === 'pointerout') link = popup.querySelector('a:focus-visible');
            if (event.type === 'focusout') link = popup.querySelector('a:hover');
            const plugin = link?.dataset.tooltip;
            caption.textContent = plugin ? plugin[0].toUpperCase() + plugin.slice(1).replaceAll('_', ' ') : cover.dataset.tooltip;
        }
        for (const type of ['pointerover', 'pointerout', 'focusin', 'focusout']) {
            popup.addEventListener(type, updateCaption);
        }
        pile.append(popup);
        return popup;
    }

    function initializePile(pile) {
        if (initializedPiles.has(pile)) return;
        const cover = pile.querySelector('.files-icon-pile-cover');
        const popup = createPopup(pile);
        initializedPiles.add(pile);
        let hideTimer;
        let trackingPosition = false;

        function updatePosition() {
            const pileRect = pile.getBoundingClientRect();
            const pileStyle = window.getComputedStyle(pile);
            const popupWidth = Number.parseFloat(pileStyle.getPropertyValue('--files-icon-card-width')) || 116;
            const popupOffset = Number.parseFloat(pileStyle.getPropertyValue('--files-icon-popup-left')) || 0;
            const maxLeft = Math.max(4, window.innerWidth - popupWidth - 4);
            const left = Math.max(4, Math.min(maxLeft, pileRect.left + popupOffset));
            popup.style.left = `${left}px`;
            popup.style.top = `${pileRect.top + 20}px`;
            popup.style.setProperty('--files-icon-caret-x', `${Math.max(8, Math.min(popupWidth - 8, pileRect.left + pileRect.width / 2 - left))}px`);
        }

        function openPopup() {
            window.clearTimeout(hideTimer);
            if (activePopup && activePopup !== controller) activePopup.closeImmediately();
            activePopup = controller;
            cover.setAttribute('aria-expanded', 'true');
            pile.classList.add('is-open');
            updatePosition();
            if (!popup.matches(':popover-open')) popup.showPopover();
            if (!trackingPosition) {
                window.addEventListener('scroll', updatePosition, true);
                window.addEventListener('resize', updatePosition);
                trackingPosition = true;
            }
        }

        function closePopup() {
            cover.setAttribute('aria-expanded', 'false');
            if (popup.matches(':popover-open')) popup.hidePopover();
            if (trackingPosition) {
                window.removeEventListener('scroll', updatePosition, true);
                window.removeEventListener('resize', updatePosition);
                trackingPosition = false;
            }
            popup.style.removeProperty('left');
            popup.style.removeProperty('top');
            popup.style.removeProperty('--files-icon-caret-x');
            pile.classList.remove('is-open');
            if (activePopup === controller) activePopup = null;
        }

        function scheduleClose() {
            window.clearTimeout(hideTimer);
            hideTimer = window.setTimeout(() => {
                if (pile.matches(':hover') || popup.matches(':hover') || pile.contains(document.activeElement)) return;
                closePopup();
            }, HIDE_DELAY_MS);
        }

        const controller = {
            closeImmediately() {
                window.clearTimeout(hideTimer);
                closePopup();
            },
        };

        popup.addEventListener('toggle', (event) => {
            if (event.newState === 'closed' && trackingPosition && !popup.matches(':popover-open')) {
                closePopup();
            }
        });

        pile.addEventListener('keydown', event => {
            if (event.key !== 'Escape' || activePopup !== controller) return;
            // Focus opens the pile, so return focus before dismissing the manual popover.
            event.preventDefault();
            event.stopPropagation();
            cover.focus({preventScroll: true});
            controller.closeImmediately();
        });
        pile.addEventListener('pointerenter', openPopup);
        pile.addEventListener('pointerleave', scheduleClose);
        pile.addEventListener('focusin', openPopup);
        pile.addEventListener('focusout', scheduleClose);
        popup.addEventListener('pointerenter', openPopup);
        popup.addEventListener('pointerleave', scheduleClose);
        openPopup();
    }

    function openFirstTime(event) {
        const pile = event.target.closest('.files-icon-pile[data-files-icons]');
        if (pile) initializePile(pile);
    }

    document.addEventListener('pointerover', openFirstTime);
    document.addEventListener('focusin', openFirstTime);
    window.archiveboxCloseFilesIconPile = () => activePopup?.closeImmediately();
})();
