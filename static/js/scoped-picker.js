/* Action-free selection for one group. Callers supply the current eligible IDs,
 * their form model and a single setter; search results never replace hidden picks. */
function studioPicker(choices, selected, apply, limit = Infinity) {
    let scan, observer, sizeObserver;
    return {
        rendered: [],
        init() {
            if (choices) return; // reactive search results need no DOM observer
            const toolbar = this.$el, group = toolbar.parentElement;
            scan = () => {
                const ids = [...new Set([...group.querySelectorAll('[data-picker-item]')]
                    .filter(el => !el.matches(':disabled, [aria-disabled="true"]') && !el.closest('[inert]') &&
                        el.getClientRects().length && getComputedStyle(el).visibility === 'visible')
                    .map(el => el.value))];
                if (ids.length !== this.rendered.length || ids.some((id, i) => id !== this.rendered[i])) this.rendered = ids;
            };
            // HTMX can replace one processing card or an entire page. Grid/list
            // also render two copies of a record, only one of which is shown.
            observer = new MutationObserver(changes => { if (changes.some(m => !toolbar.contains(m.target))) scan(); });
            observer.observe(group, {subtree: true, childList: true, attributes: true,
                attributeFilter: ['class', 'style', 'hidden', 'disabled', 'aria-disabled', 'inert', 'value']});
            sizeObserver = new ResizeObserver(scan);
            sizeObserver.observe(group);
            this.$nextTick(scan);
        },
        destroy() { observer?.disconnect(); sizeObserver?.disconnect(); },
        get shown() { return new Set(choices ? choices() : this.rendered); },
        get total() { return this.shown.size; },
        get count() { const shown = this.shown; return selected().filter(id => shown.has(id)).length; },
        get complete() { return this.total > 0 && this.count === this.total; },
        get mixed() { return this.count > 0 && !this.complete; },
        get unavailable() { return !this.total || (!this.complete && selected().length >= limit); },
        activate(check, button) {
            const focused = document.activeElement === button;
            this.setShown(check);
            if (!focused) return;
            // When Clear (or a capped master) disables itself, keep the next
            // Tab / Escape inside this group. Don't steal focus after a swap.
            this.$nextTick(() => {
                if (!button.isConnected || !button.disabled || ![button, document.body].includes(document.activeElement)) return;
                const other = check ? '[data-picker-clear]:not(:disabled)' : '[data-picker-all]:not(:disabled)';
                button.closest('[data-picker]')?.querySelector(other)?.focus({preventScroll: true});
            });
        },
        invert() {
            if (scan) scan();
            const before = selected(), shown = this.shown;
            const kept = before.filter(id => !shown.has(id));
            const turnedOn = [...shown].filter(id => !before.includes(id));
            const next = [...kept, ...turnedOn].slice(0, Math.max(before.length, limit));
            const same = next.length === before.length && next.every((id, i) => id === before[i]);
            if (!same) apply(next);
        },
        setShown(check) {
            if (scan) scan(); // use the actual eligible DOM at click time
            const before = selected(), shown = this.shown;
            const next = check ? [...new Set([...before, ...shown])].slice(0, Math.max(before.length, limit)) : before.filter(id => !shown.has(id));
            if (next.length !== before.length) apply(next);
        },
    };
}
