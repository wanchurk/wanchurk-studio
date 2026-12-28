/* Only the existing same-origin sandbox endpoints may read or write a draft. */
(() => {
    const desk = document.querySelector('[data-blog-desk]');
    if (!desk) return;
    const zh = desk.dataset.lang === 'zh';
    const say = (cn, en) => zh ? cn : en;
    const revision = desk.dataset.revision;
    const status = desk.querySelector('[data-status]');
    const uuid = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
    const available = say('当前无法读取或操作这份草稿。请从工作区导航重新进入。', 'This draft is unavailable. Reopen the desk from workspace navigation.');
    const local = (value) => {
        const url = new URL(value, window.location.href);
        if (url.origin !== window.location.origin) throw new Error('not a local destination');
        return url;
    };
    const withId = (template, id) => {
        if (!uuid.test(id)) throw new Error('invalid local record');
        return local(template.replace('00000000-0000-0000-0000-000000000000', id));
    };
    const options = {credentials: 'same-origin', cache: 'no-store', redirect: 'error'};
    const detail = desk.querySelector('[data-detail-url]');
    if (detail) {
        (async () => {
            try {
                const res = await fetch(local(detail.dataset.detailUrl), {...options, headers: {'X-Sandbox-Revision': revision}});
                if (!res.ok) throw new Error('unreadable');
                const {mode, state, article} = await res.json();
                if (mode !== 'synthetic' || state !== 'hidden_draft' || article.isPublished !== false || 'publishDate' in article) throw new Error('not a hidden draft');
                detail.querySelector('[data-read-title]').textContent = article.title;
                // The existing receiver escapes body text once. Undo just those five entities, never insert HTML.
                const entities = {'&amp;': '&', '&lt;': '<', '&gt;': '>', '&quot;': '"', '&#x27;': "'"};
                detail.querySelector('[data-read-body]').textContent = article.body.replace(/&(amp|lt|gt|quot|#x27);/g, x => entities[x]);
                status.textContent = say('已从本机沙箱读取。', 'Read from the local sandbox.');
            } catch { status.textContent = available; }
        })();
        return;
    }
    const form = desk.querySelector('[data-write]');
    if (!form) return;
    const button = form.querySelector('[data-save]');
    const store = `studio:blog-desk:${revision}:${form.dataset.target}`;
    const uncertain = say('尚未确认保存结果。请核对原请求，不要另建草稿。', 'The save is unconfirmed. Check this request rather than starting another draft.');
    let pending, busy = false;
    function syncButton() {
        if (pending.handle) {
            button.textContent = say('核对保存结果', 'Check save result');
            button.formNoValidate = true;
            for (const input of [form.elements.title, form.elements.body]) input.readOnly = true;
            status.textContent = uncertain;
        }
    }
    form.addEventListener('submit', async event => {
        event.preventDefault();
        if (busy || !pending || button.disabled) return;
        busy = true; button.disabled = true;
        try {
            // Reserve the key in this tab before I/O. Reload or a lost reply must not mint another key.
            sessionStorage.setItem(store, JSON.stringify(pending));
            const headers = {'X-Sandbox-Revision': revision, 'X-CSRFToken': form.elements.csrfmiddlewaretoken.value};
            const body = new URLSearchParams();
            body.set('csrfmiddlewaretoken', form.elements.csrfmiddlewaretoken.value);
            let url = local(form.action);
            if (pending.handle) {
                url = withId(form.dataset.inquiryUrl, pending.handle);
            } else {
                // URL-encode the textarea value as-is; multipart would rewrite each LF to CRLF.
                body.set('title', form.elements.title.value); body.set('body', form.elements.body.value);
                headers['X-Sandbox-Request-Id'] = pending.key;
            }
            const res = await fetch(url, {...options, method: 'POST', headers, body});
            if (!res.ok) { status.textContent = res.status === 400 ? say('请检查标题和正文。', 'Check the article title and body.') : available; return; }
            const doc = await res.json();
            if (doc.mode !== 'synthetic' || !uuid.test(doc.request_id)) throw new Error('no local receipt');
            if (res.status === 202 && doc.state === 'outcome_unknown') {
                pending.handle = doc.request_id; sessionStorage.setItem(store, JSON.stringify(pending)); syncButton(); return;
            }
            if (![200, 201].includes(res.status) || doc.state !== 'hidden_draft') throw new Error('not confirmed');
            const destination = withId(form.dataset.openUrl, doc.id);
            sessionStorage.removeItem(store); pending = null; window.location.assign(destination);
        } catch { status.textContent = say('未取得回执。请用原内容重试；仍使用同一请求编号。', 'No receipt received. Retry with the original text and the same request ID.'); }
        finally { busy = false; if (pending) button.disabled = false; }
    });
    try {
        const old = sessionStorage.getItem(store);
        pending = old ? JSON.parse(old) : {key: form.dataset.key, handle: null};
        if (!uuid.test(pending.key) || (pending.handle !== null && !uuid.test(pending.handle))) throw new Error('invalid local reservation');
        if (old) status.textContent = say('上次保存尚未确认。重试时请保留原文。', 'Your last save is unconfirmed. Keep the original text when retrying.');
        for (const input of [form.elements.title, form.elements.body]) input.disabled = false;
        syncButton(); button.disabled = false;
    } catch { pending = null; status.textContent = say('此标签页无法保留请求编号，已停用保存。', 'Saving is disabled because this tab cannot retain the request ID.'); }
})();
