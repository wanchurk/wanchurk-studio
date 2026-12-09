/* Local filters never set posting destinations. Only the existing composer picker
 * does that. Explicit group commands use a dedicated, CSRF-protected endpoint. */
function composerAccountPicker(data) {
    const fold = text => (text || '').normalize('NFKC').trim().replace(/\s+/g, ' ').toLowerCase();
    const rows = data.accounts.map(a => ({
        id: a.id, platform: a.platform,
        terms: [a.name, a.handle ? '@' + a.handle.replace(/^@/, '') : '', a.reference, a.platform, a.platform_label, a.platform_display].map(fold),
    }));
    // A draft can still list disconnected destinations. Search and platform filters are only views.
    const connectedIds = new Set(rows.map(a => a.id));
    return {
        groups: data.groups, platforms: [...new Map(data.accounts.map(a => [a.platform, a.platform_display])).entries()],
        query: '', platform: '', groupId: '', visibleIds: new Set(rows.map(a => a.id)),
        mode: '', groupName: '', busy: false, notice: '', groupError: '',
        get selectedGroupIds() { return this.selectedAccounts.filter(id => connectedIds.has(id)); },
        get activeGroup() { return this.groups.find(group => group.id === this.groupId); },
        get shownIds() {
            const query = fold(this.query);
            const members = this.groupId ? new Set(this.activeGroup?.account_ids || []) : null;
            return rows.filter(a => (!this.platform || a.platform === this.platform) &&
                (!members || members.has(a.id)) && (!query || a.terms.some(term => term.includes(query))))
                .map(a => a.id);
        },
        guardPickerEnter(event) {
            // A Chinese IME uses Enter to commit text. The detached UI form is
            // inert either way; suppress only the normal implicit-submit key.
            if (!event.isComposing && event.keyCode !== 229) event.preventDefault();
        },
        resetFilters() {
            if (this.busy) return;
            this.query = this.platform = this.groupId = '';
            this.mode = this.groupError = this.notice = '';
        },
        begin(mode) {
            if (this.busy || !data.can_manage || (mode !== 'create' && !this.activeGroup)) return;
            this.mode = mode;
            this.groupError = this.notice = '';
            if (mode === 'manage' || mode === 'create') this.groupName = mode === 'manage' ? this.activeGroup.name : '';
            this.$nextTick(() => {
                if (mode === 'manage' || mode === 'create') this.$refs.groupName.focus();
                else this.$refs.cancelGroup.focus(); // irreversible actions are never the default
            });
        },
        closePanel(focus = true) {
            if (this.busy) return;
            const opener = this.mode === 'create' ? this.$refs.newGroup : this.activeGroup ? this.$refs.manageGroup : this.$refs.groupFilter;
            this.mode = this.groupError = '';
            if (focus) this.$nextTick(() => (opener?.disabled ? this.$refs.groupFilter : opener)?.focus());
        },
        async saveGroup(action) {
            const requiredMode = {create: 'create', rename: 'manage', replace: 'replace', remove: 'remove'}[action];
            const endpoint = this.$root.dataset.groupsUrl;
            if (!endpoint || !data.can_manage || this.busy || !requiredMode || requiredMode !== this.mode) return;
            const group = this.activeGroup;
            if (action !== 'create' && !group) return;
            const body = new URLSearchParams({action});
            if (action !== 'create') body.set('group_id', group.id);
            if (action === 'create' || action === 'rename') {
                const name = this.groupName.trim();
                if (!name) return;
                body.set('name', name);
            }
            if (action === 'create' || action === 'replace') {
                const groupIds = this.selectedGroupIds;
                if (!groupIds.length) return;
                for (const id of groupIds) body.append('account_ids', id);
            }
            this.busy = true;
            this.groupError = this.notice = '';
            try {
                const response = await fetch(endpoint, {
                    method: 'POST', credentials: 'same-origin', mode: 'same-origin', redirect: 'error',
                    headers: {'X-CSRFToken': this.$root.dataset.csrf, 'Accept': 'application/json'}, body,
                });
                const result = await response.json();
                if (!response.ok) {
                    this.groupError = result.error || this.$refs.saveErrorFallback.textContent;
                    return;
                }
                if (action === 'remove') {
                    this.groups = this.groups.filter(g => g.id !== result.removed);
                    if (this.groupId === result.removed) this.groupId = '';
                } else {
                    this.groups = [...this.groups.filter(g => g.id !== result.group.id), result.group]
                        .sort((a, b) => a.name.localeCompare(b.name));
                }
                this.notice = action;
            } catch {
                this.groupError = this.$refs.saveErrorFallback.textContent;
            } finally {
                this.busy = false;
                if (this.notice) this.closePanel();
            }
        },
    };
}
