const assert = require('node:assert/strict'), vm = require('node:vm');
const input = require('node:fs').readFileSync(0, 'utf8');
const fixture = process.argv[2] ? JSON.parse(input) : null;
const html = fixture ? fixture.html : input;
class Element extends EventTarget {
    constructor(dataset = {}) { super(); this.dataset = dataset; this.attrs = {}; this.disabled = false; this.hidden = false;
        this.classList = {add(){}, remove(){}, contains(){return true;}}; }
    setAttribute(k,v){ this.attrs[k]=v; }
    hasAttribute(k){ return k==='data-first-draft'; }
    querySelector(){ return null; }
    querySelectorAll(){ return []; }
    contains(){ return false; }
    click(){ this.dispatchEvent(new Event('click')); }
}
const source = html.split('/* ── Publish Split-Button')[1].split('*/').slice(1).join('*/').split('</script>')[0];
const actionHelper = (html.match(/function composerRequestAction\(config\) \{[\s\S]*?^\}/m)||[''])[0];
const gettext=s=>s;
function hydrateComposerData(el) {
    // Use what Django rendered in this response, including saved per-account text.
    for (const id of ['composer-selected-accounts','composer-char-limits','composer-platform-extras','composer-media-items','composer-account-overrides']) {
        const chunks = html.split(`id="${id}" type="application/json">`);
        assert.equal(chunks.length, 2, `expected exactly one rendered ${id} script`);
        el(id).textContent = chunks[1].split('</script>')[0];
    }
}
function setup(){
    const document=new Element(), form=new Element(), timer=new Element(), elements=new Map();
    document.getElementById=id=>{if(!elements.has(id)) elements.set(id,new Element()); return elements.get(id);};
    elements.set('composer-form',form); elements.set('autosave-trigger',timer);
    const el=id=>document.getElementById(id);
    const timeFields = [...html.matchAll(/<input\b[^>]*\bname="(scheduled_date|scheduled_time)"[^>]*>/g)].map(match => {
        const input = new Element(); input.name = match[1]; input.value = match[0].match(/\bvalue="([^"]*)"/)[1]; return input;
    });
    const view = el('publish-schedule-view');
    document.querySelector = view.querySelector = sel => timeFields.find(i => sel === `input[name="${i.name}"]`) || null;
    view.querySelectorAll = sel => sel === 'input[name]' ? timeFields : [];
    const main=el('publish-action-btn'); main.form=form; main.value='publish_now'; form.dataset.boundDraft='one';
    const opts=fixture ? Object.entries(fixture.choices).map(([mode, a]) => new Element({mode, publishChoice:mode, label:a['data-label'], actionLabel:a['data-action-label']})) :
        ['publish_now','add_to_queue','schedule'].map(mode=>new Element({mode,label:mode,actionLabel:mode}));
    document.querySelectorAll=el('publish-menu').querySelectorAll=()=>opts;
    el('composer-draft-mode').dataset=fixture ? fixture.draft : {mode:'save_draft',label:'Draft',actionLabel:'Save Draft'};
    vm.runInNewContext(actionHelper+'\n'+source,{document,gettext,CustomEvent,Event});
    const send=(target,name,detail)=>target.dispatchEvent(new CustomEvent(name,{detail}));
    function start(action,target=form){let receipt={action:'save_draft',postId:'one'};
        const xhr={getResponseHeader:()=>JSON.stringify({postSaved:receipt})};
        const requestConfig={parameters:new URLSearchParams(action?{action}:{})};
        send(target,'htmx:beforeRequest',{xhr,requestConfig});
        return (success,overrides={})=>{receipt={...receipt,...overrides};send(target,'htmx:afterRequest',{xhr,requestConfig,successful:success});};
    }
    return {main,opts,start,timer,form,document,el,send,review:()=>send(el('publish-anchor'),'review-required',{})};
}
if (!fixture) {
    const x=setup();x.start('save_draft',x.timer)(true);x.start(null)(true);x.start('publish_now')(true);
    x.start('save_draft')(false);x.start('save_draft')(true,{postId:'different'});x.start('save_draft')(true,{action:'submit_for_approval'});
    assert.equal(x.main.value,'publish_now','autosave, failed/missing action and mismatched receipts do not choose a mode');
    x.start('save_draft')(true);assert.equal(x.main.value,'save_draft','first explicit draft changes the live action');
    x.opts[0].click();x.start('save_draft')(true);assert.equal(x.main.value,'publish_now','respect a later intentional choice');
    x.review();assert.equal(x.main.value,'save_draft','a new review requirement still wins');
}
if (!fixture) {
    const x=setup(), finish=x.start('save_draft');x.opts[1].click();finish(true);
    assert.equal(x.main.value,'add_to_queue','a delayed response does not overwrite a newer manual choice');
}

if (fixture) {
    const {document,el,main,opts,timer,form,send}=setup();
    const option=mode=>opts.find(o=>o.dataset.mode===mode);
    main.value=fixture.initial;
    el('publish-menu').querySelector=s=>s.includes('schedule')?option('schedule'):null;
    const timeInputs = () => ['scheduled_date', 'scheduled_time'].map(name => {
        const field = document.querySelector(`input[name="${name}"]`); assert.ok(field, `missing rendered ${name}`); return field;
    });
    const enterTime = (date, time) => { const [d,t] = timeInputs(); d.value=date; t.value=time; };
    if (['proposal','proposal-intent'].includes(process.argv[2])) {
        const confirm=()=>el('publish-schedule-confirm').click();
        assert.equal(vm.runInNewContext(fixture.proposeHidden,{reviewBlocked:false}),false,'eligible authors can also propose a time');
        assert.ok(option('schedule'),'the author can choose a real schedule');
        option('schedule').click();enterTime('2099-11-01','10:00');confirm();assert.equal(main.value,'schedule');
        el('publish-propose-time').click();
        if (process.argv[2]==='proposal-intent') assert.notEqual(el('composer-time-intent').value,'proposal','opening is not confirming');
        confirm();assert.equal(main.value,'save_draft','a proposal must disarm the previous schedule');
        if (process.argv[2]==='proposal-intent') assert.equal(el('composer-time-intent').value,'proposal');
        option('schedule').click();confirm();assert.equal(main.value,'schedule','returning to the schedule can arm it again');
        if (process.argv[2]==='proposal-intent') assert.equal(el('composer-time-intent').value,'');
    } else if (process.argv[2] === 'cancel-time') {
        const open = () => el('publish-propose-time').click();
        const payload = () => {
            const data = new FormData(); timeInputs().forEach(i => data.append(i.name, i.value));
            form.dispatchEvent(Object.assign(new Event('formdata'), {formData:data}));
            return [data.get('scheduled_date'),data.get('scheduled_time')];
        };
        const original = timeInputs().map(i => i.value);
        open(); enterTime('2099-11-02', '11:45');
        assert.deepEqual(payload(), original, 'saving with the time panel still open must not send its trial values');
        el('publish-schedule-back').click(); open();
        assert.deepEqual(timeInputs().map(i=>i.value), original, 'back must restore the original picker values');
        enterTime('2099-11-03','12:30'); el('publish-schedule-confirm').click();
        assert.deepEqual(payload(), ['2099-11-03','12:30']); assert.equal(el('composer-time-intent').value,'proposal');
        open(); enterTime('2099-11-04','13:15'); el('publish-schedule-back').click();
        assert.deepEqual(payload(), ['2099-11-03','12:30'], 'cancel must retain a confirmed unsaved proposal');
    } else if (process.argv[2]==='selection') {
        document.body=new Element();
        hydrateComposerData(el);
        const appCode=html.slice(html.indexOf('function composerApp()'),html.indexOf('/* ── Publish Split-Button'));
        const app=vm.runInNewContext(actionHelper+'\n'+appCode+'\ncomposerApp()', {document,gettext,location:{pathname:'/editing/'}});
        app.$nextTick=()=>{};
        app.$root={addEventListener:(name,fn)=>{timer.addEventListener(name,fn);form.addEventListener(name,fn);}};
        app.init();
        function choices(expected,stage) {
            const offered=[];
            for (const opt of opts) {
                const attrs=fixture.choices[opt.dataset.publishChoice], ctx={reviewBlocked:app.reviewBlocked,$el:opt};
                if (!vm.runInNewContext(attrs[':hidden'],ctx) && !vm.runInNewContext(attrs[':disabled'],ctx))
                    offered.push(vm.runInNewContext(attrs[':data-mode'],ctx));
            }
            assert.deepEqual(offered.sort(),expected ? ['add_to_queue','add_to_queue_priority','schedule'] : [],stage);
        }
        function receipt(target,events) {
            send(target,'htmx:afterRequest',{successful:true,xhr:{getResponseHeader:()=>JSON.stringify(events)},requestConfig:{parameters:{action:'save_draft'}}});
        }
        const {first,kept,firstAllowed,keptAllowed,newAllowed}=fixture;
        choices(firstAllowed && keptAllowed,'original selection');
        app.toggleAccount(first);choices(keptAllowed,'only the kept account');
        receipt(timer,fixture.tick);app.toggleAccount(first);choices(firstAllowed && keptAllowed,'autosave did not remove the destination');
        app.toggleAccount(first);receipt(form,fixture.saved);choices(keptAllowed,'kept after explicit save');
        app.toggleAccount(first);choices(newAllowed && keptAllowed,'same page: reselect after explicit save');
        app.toggleAccount(kept);choices(newAllowed,'only the readded account, now a new draft');
    } else {
        form.dataset.boundDraft=fixture.reopened ? fixture.id : '';
        document.body=new Element();
        hydrateComposerData(el);
        const appCode=html.slice(html.indexOf('function composerApp()'),html.indexOf('/* ── Publish Split-Button'));
        // The first real receipt replaces the pending library picker. Track its new target, not a network call.
        const pickerId='composer-media-picker', pendingPicker=el(pickerId), processed=[];
        let currentPicker=pendingPicker;
        const byId=document.getElementById;
        document.getElementById=id=>id===pickerId ? currentPicker : byId(id);
        pendingPicker.cloneNode=deep=>{assert.equal(deep,true); const copy=new Element(); copy.id=pickerId; return copy;};
        pendingPicker.replaceWith=copy=>{assert.notEqual(copy,pendingPicker); currentPicker=copy;};
        const htmx={process:node=>{assert.equal(node,currentPicker); processed.push(node.attrs['hx-get']);}};
        const app=vm.runInNewContext(actionHelper+'\n'+appCode+'\ncomposerApp()',{document,gettext,htmx});
        // Model bubbling to the real root listeners; no preview, form submission or timer runs in Node.
        app.$nextTick=()=>{};
        app.$root={addEventListener:(name,fn)=>{timer.addEventListener(name,fn);form.addEventListener(name,fn);}};
        app.init();
        function tick(receipt) {
            send(timer,'htmx:afterRequest',{successful:true,xhr:{getResponseHeader:()=>JSON.stringify({autosaved:receipt})}});
            vm.runInNewContext(fixture.effect,{reviewBlocked:app.reviewBlocked,$dispatch:name=>send(el('publish-anchor'),name,{})});
        }
        if(fixture.reopened){
            option('publish_now').click();
            tick({postId:fixture.id,isNew:false});
            assert.equal(main.value,'publish_now','legacy receipt without a review change preserves the mode');
            tick(fixture.receipt);
            assert.equal(main.value,'save_draft','the selected, reopened account disarms the live action');
            assert.equal(el('publish-action-label').textContent,fixture.draft.actionLabel);
            const now=fixture.choices.publish_now, bindings={reviewBlocked:app.reviewBlocked,$el:option('publish_now')};
            assert.equal(vm.runInNewContext(now[':hidden'],bindings),true);
            assert.equal(vm.runInNewContext(now[':data-mode'],bindings),null);
            assert.equal(app.charLimits[fixture.reopened].requires_review,true);
            assert.equal(app.charLimits[fixture.other].requires_review,false,'unaffected sibling is still eligible');
            app.selectedAccounts=[fixture.other];assert.equal(app.reviewBlocked,false);
            assert.deepEqual(processed,[],'reopening an existing post must not rebind its picker');
        } else {
            assert.equal(app.autosavedPostId,'');
            assert.equal(main.value,'publish_now');
            tick(fixture.receipt);
            assert.equal(app.autosavedPostId,fixture.id);
            assert.equal(form.dataset.boundDraft,fixture.id);
            assert.equal(processed.length,1);
            assert.ok(processed[0].endsWith(`/compose/${fixture.id}/media-picker/`));
            assert.equal(main.value,'publish_now','an ordinary draft receipt does not choose a publishing method');
        }
    }
}
