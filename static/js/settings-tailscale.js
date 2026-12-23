/*
 * SETTINGS → TAILSCALE: a tailnet of the account's own. The server side is
 * app/user_tailscale.py; this file is on the page only when it offers one.
 *
 * The section shows one of: not connected, signing in (Tailscale's own page is
 * opened by a link, and the server says when the login is done), waiting for
 * the tailnet's administrator, connected with its machines, login ended. The
 * connection form asks window.OwnTailscale which hosts are in the tailnet.
 */
(() => {
    const LOGIN_SELECTS = ['authTypeSelect', 'profileEditorAuthType'];
    // The server waits up to half a minute for Tailscale to start and answer.
    const ANSWER_MS = 60000;
    const FRESH_MS = 10000;

    const { el, icon } = window.SettingsView;
    const byId = id => document.getElementById(id);
    const t = key => (window.i18n ? i18n.t(key) : key);
    const say = (key, values = {}) => t(key).replace(/\{(\w+)\}/g, (all, name) => (name in values ? values[name] : all));
    const notify = (text, type, duration) => window.showNotification?.(text, type, duration);

    let now = { state: 'off', machines: [] };
    let busy = false;
    let refreshed = 0;
    // The pressed button is gone while the server is asked; the focus goes to
    // what comes in its place, unless it went somewhere else meanwhile.
    let focusDue = false;

    // ── the server ─────────────────────────────────────────────────────────
    function take(answer) {
        const before = now.state;
        now = { machines: [], ...answer };
        if (now.state === 'on' && ['signing_in', 'approval'].includes(before)) {
            notify(t('ownTailscale.connected'), 'success');
        }
        offerLogin();
        render();
    }

    function ask(event) {
        return new Promise(resolve => {
            const late = setTimeout(() => resolve(null), ANSWER_MS);
            window.socket.emit(event, {}, answer => {
                clearTimeout(late);
                resolve(answer?.state ? answer : null);
            });
        });
    }

    // One of the section's buttons: nothing else can be pressed meanwhile.
    async function act(event) {
        if (busy) return null;
        busy = true;
        render();
        const answer = await ask(event);
        busy = false;
        take(answer || now);
        if (!answer || answer.error) {
            notify(errorText(answer || { code: 'tailscale_no_answer' }), 'error', 6000);
        }
        return answer;
    }

    function errorText(answer) {
        const key = `ownTailscale.error.${answer.code}`;
        const text = say(key, { host: answer.host });
        return text === key ? answer.error : text;
    }

    async function refresh() {
        const answer = await act('tailscale_refresh');
        if (answer && !answer.error) refreshed = Date.now();
    }

    function disconnect() {
        // SessionManager is a `const` of a classic script, not on window.
        if (typeof SessionManager === 'undefined') return;
        SessionManager.openSessionConfirm({
            title: t('ownTailscale.disconnectTitle'),
            body: t('ownTailscale.disconnectBody'),
            acceptLabel: t('ownTailscale.disconnect'),
            icon: 'circle-alert',
            danger: true,
            onAccept: async () => {
                const answer = await act('tailscale_sign_out');
                if (!answer || answer.error) return;
                notify(t(answer.still_listed ? 'ownTailscale.stillListed' : 'ownTailscale.disconnected'),
                    answer.still_listed ? 'warning' : 'success', answer.still_listed ? 12000 : undefined);
            },
        });
    }

    // ── the connection form ────────────────────────────────────────────────
    function find(host) {
        const name = String(host || '').trim().replace(/\.$/, '').toLowerCase();
        if (now.state !== 'on' || !name) return null;
        return now.machines.find(machine => name === machine.name
            || name === `${machine.name}.${now.suffix}` || machine.addresses.includes(name)) || null;
    }

    // "Tailscale SSH" among the login methods while the account has a tailnet;
    // the template puts it there for one that may use the server's identity.
    function offerLogin() {
        LOGIN_SELECTS.map(byId).filter(Boolean).forEach(select => {
            const option = select.querySelector('option[value="tailscale"]');
            if (now.state === 'on' && !option) {
                const added = el('option', null, t('connection.tailscaleSSH'));
                added.value = 'tailscale';
                added.dataset.i18n = 'connection.tailscaleSSH';
                added.dataset.own = '';
                select.append(added);
            } else if (['off', 'unavailable'].includes(now.state) && option && 'own' in option.dataset) {
                const chosen = option.selected;
                option.remove();
                if (chosen) select.dispatchEvent(new Event('change'));
            }
        });
    }

    function connectTo(machine) {
        window.SettingsView.close();
        byId('newConnectionBtn').click();
        const put = (id, value, event) => {
            const field = byId(id);
            field.value = value;
            field.dispatchEvent(new Event(event));
        };
        put('hostInput', machine.name, 'input');
        put('portInput', '22', 'input');
        put('authTypeSelect', machine.ssh ? 'tailscale' : 'password', 'change');
        byId('usernameInput').focus();
    }

    // ── the section ────────────────────────────────────────────────────────
    function button(key, run, { primary = false, iconName } = {}) {
        const node = el('button', `sv-btn${primary ? ' sv-btn-primary' : ''}`);
        node.type = 'button';
        node.disabled = busy;
        if (iconName) node.append(icon(iconName));
        node.append(document.createTextNode(t(key)));
        node.addEventListener('click', run);
        return node;
    }

    function row(label, hint, right, { wide = false, error = false } = {}) {
        const text = el('span', 'sv-text');
        text.append(el('span', 'sv-label', label));
        if (hint) text.append(el('span', `sv-hint${error ? ' is-error' : ''}`, hint));
        const node = el('div', `sv-row${wide ? ' sv-row-wide' : ''}`);
        node.append(text, right);
        return node;
    }

    function card(...rows) {
        const node = el('div', 'sv-card');
        node.append(...rows);
        return node;
    }

    const value = text => el('span', 'sv-value', text);
    const scope = () => el('p', 'sv-scope', t('ownTailscale.scope'));
    const note = () => el('p', 'sv-note', t('ownTailscale.note'));
    const disconnectCard = () => card(row(t('ownTailscale.disconnect'), t('ownTailscale.disconnectHint'),
        button('ownTailscale.disconnect', disconnect), { wide: true }));

    function machineRow(machine) {
        const avatar = el('span', 'sv-avatar');
        avatar.append(icon('square-terminal'));
        const name = el('span', 'sv-arow-name');
        name.append(el('span', 'sv-arow-title', machine.name));
        const main = el('span', 'sv-arow-main');
        main.append(name, el('span', 'sv-arow-meta', machine.address));
        const chips = el('span', 'sv-arow-chips');
        if (machine.ssh) chips.append(el('span', 'sv-chip is-accent', 'Tailscale SSH'));
        if (!machine.online) chips.append(el('span', 'sv-chip', t('ownTailscale.offline')));
        let last = el('span', 'sv-row-menu-slot');
        if (machine.online) {
            last = el('button', 'sv-icon-btn');
            last.type = 'button';
            last.setAttribute('aria-label', say('ownTailscale.connectTo', { name: machine.name }));
            last.append(icon('plug-zap'));
            last.addEventListener('click', () => connectTo(machine));
        }
        const node = el('div', 'sv-arow');
        node.setAttribute('role', 'listitem');
        node.append(avatar, main, chips, last);
        return node;
    }

    const views = {
        off: () => [scope(),
            card(row(t('ownTailscale.yours'), t(busy ? 'ownTailscale.starting' : 'ownTailscale.off'),
                button('ownTailscale.connect', () => act('tailscale_sign_in'), { primary: true }), { wide: true })),
            note()],

        signing_in: () => {
            const open = el('a', 'sv-btn sv-btn-primary', t('ownTailscale.openPage'));
            open.href = now.login;
            open.target = '_blank';
            open.rel = 'noopener noreferrer';
            const both = el('span', 'sv-control is-buttons');
            both.append(button('ownTailscale.copyLink', () => TerminalManager.reportCopyResult(now.login)), open);
            return [scope(),
                card(row(t('ownTailscale.signIn'), t('ownTailscale.signInHint'), both, { wide: true }),
                    row(t('ownTailscale.waiting'), '', button('common.cancel', () => act('tailscale_cancel')))),
                note()];
        },

        approval: () => [scope(),
            card(row(t('ownTailscale.approval'), t('ownTailscale.approvalHint'),
                button('common.cancel', () => act('tailscale_cancel')), { wide: true })),
            note()],

        on: () => {
            const head = el('div', 'sv-head');
            head.append(el('p', 'sv-scope', say('ownTailscale.machines', { n: now.machines.length })),
                button('admin.refresh', refresh, { iconName: 'refresh-cw' }));
            const list = el('div', 'sv-card sv-list');
            list.setAttribute('role', 'list');
            list.append(...(now.machines.length ? now.machines.map(machineRow)
                : [el('p', 'sv-empty', t('ownTailscale.noMachines'))]));
            return [
                card(row(t('ownTailscale.account'), '', value(now.account)),
                    row(t('ownTailscale.hostname'), '', value(now.hostname)),
                    row(t('ownTailscale.status'), t('ownTailscale.statusHint'),
                        el('span', 'sv-chip is-ok', t('ownTailscale.on')))),
                head, list, disconnectCard()];
        },

        signed_out: () => [
            card(row(t('ownTailscale.ended'), t('ownTailscale.endedHint'),
                button('ownTailscale.signInAgain', () => act('tailscale_sign_in'), { primary: true }),
                { wide: true, error: true }),
            row(t('ownTailscale.account'), '', value(now.account))),
            disconnectCard()],
    };

    const words = { off: 'ownTailscale.offShort', signing_in: 'ownTailscale.waitingShort',
        approval: 'ownTailscale.waitingShort', on: 'ownTailscale.on', signed_out: 'ownTailscale.signInAgain' };

    function render() {
        const slot = document.querySelector('#settingsView .sv-nav-value[data-value="tailscale"]');
        if (slot) slot.textContent = words[now.state] ? t(words[now.state]) : '';
        const section = byId('sv-tailscale');
        if (!section) return;
        focusDue = section.contains(document.activeElement)
            || (focusDue && document.activeElement === document.body);
        section.setAttribute('aria-busy', String(busy));
        section.replaceChildren(...(views[now.state] || views.off)());
        if (focusDue && !busy) {
            focusDue = false;
            section.querySelector('a.sv-btn, .sv-btn')?.focus();
        }
    }

    // Shown with what is known at once, then with what tailscaled says now.
    document.addEventListener('sshdeck:settings-section', event => {
        if (event.detail?.section !== 'tailscale') return;
        render();
        if (now.state === 'on' && Date.now() - refreshed > FRESH_MS) refresh();
    });
    window.addEventListener('languageChanged', render);

    window.OwnTailscale = {
        find,
        // Not connected but on offer: said where a private address was refused.
        get couldHelp() {
            return now.state === 'off';
        },
    };

    window.socket.on('tailscale_changed', take);
    const look = async () => take(await ask('tailscale_state') || now);
    window.socket.on('connect', look);
    if (window.socket.connected) look();
    render();
})();
