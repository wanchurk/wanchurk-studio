// Exercise the original page's own HTMX receipt listener and its rendered button bindings, without navigation.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const {html, receipt, timer, buttons} = JSON.parse(require('node:fs').readFileSync(0, 'utf8'));
const nodes = new Map(), get = id => {
    if (!nodes.has(id)) {
        const node = new EventTarget();
        node.textContent = html.split(`id="${id}" type="application/json">`)[1]?.split('</script>')[0];
        nodes.set(id, node);
    }
    return nodes.get(id);
};
const document = {getElementById: get, body: new EventTarget()};
const form = get('composer-form'), clock = get('autosave-trigger');
const code = html.slice(html.indexOf('function composerRequestAction('), html.indexOf('/* ── Publish Split-Button'));
const app = vm.runInNewContext(code+'\ncomposerApp()', {document, gettext: s => s, location: {pathname: '/editing/'}});
app.$nextTick = () => {}; // No preview/timer or network in this component check.
app.$root = {addEventListener: (name, fn) => {form.addEventListener(name, fn); clock.addEventListener(name, fn);}};
app.init();
function available() {
    return buttons.filter(b => {
        const hidden = b[':hidden'] ? vm.runInNewContext(b[':hidden'], app) : 'hidden' in b;
        const disabled = b[':disabled'] ? vm.runInNewContext(b[':disabled'], app) : 'disabled' in b;
        return !hidden && !disabled;
    }).map(b => b[':value'] ? vm.runInNewContext(b[':value'], app) : b.value);
}
assert.deepEqual(available(), ['resubmit_for_approval']);
(timer ? clock : form).dispatchEvent(new CustomEvent('htmx:afterRequest', {detail: {
    successful: true, xhr: {getResponseHeader: () => JSON.stringify(receipt)},
    requestConfig: {parameters: timer ? {} : {action: 'save_draft'}},
}}));
assert.deepEqual(available(), [], 'the original page must drop the invalid action without reloading');
