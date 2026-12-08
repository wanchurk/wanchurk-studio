/* Filters only read the eligible rows. Explicit bulk choices use the composer's existing setter. */
function composerAccountPicker(data) {
    const fold = text => (text || '').normalize('NFKC').trim().replace(/\s+/g, ' ').toLowerCase();
    const rows = data.accounts.map(a => ({
        id: a.id, platform: a.platform,
        terms: [a.name, a.handle ? '@' + a.handle.replace(/^@/, '') : '', a.reference, a.platform, a.platform_label, a.platform_display].map(fold),
    }));
    return {
        platforms: [...new Map(data.accounts.map(a => [a.platform, a.platform_display])).entries()],
        query: '', platform: '', visibleIds: new Set(rows.map(a => a.id)),
        get shownIds() {
            const query = fold(this.query);
            return rows.filter(a => (!this.platform || a.platform === this.platform) &&
                (!query || a.terms.some(term => term.includes(query)))).map(a => a.id);
        },
        guardPickerEnter(event) {
            // A Chinese IME uses Enter to commit text. The detached UI form is
            // inert either way; suppress only the normal implicit-submit key.
            if (!event.isComposing && event.keyCode !== 229) event.preventDefault();
        },
        resetFilters() { this.query = this.platform = ''; },
    };
}
