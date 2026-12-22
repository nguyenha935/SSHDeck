#!/usr/bin/env node
/*
 * SMALL THINGS DONE EVERY DAY -- each one left the page in a state that said
 * something untrue, or took the keyboard away (audit 2026-12).
 *
 * A stub socket: the page is the app's own, the server's answers are fired by
 * hand. Keys are real key presses.
 *
 * Sections:
 *   §1  shortcuts with the cursor IN the terminal: the Ctrl+Shift set works
 *       and the shell gets none of it; every key a shell needs (F1, Ctrl+K,
 *       Ctrl+F) still reaches the shell; each key the list promises everywhere
 *       is in the set
 *   §2  terminal search has a visible way in, and its matches do not stay
 *       behind in a terminal that is left
 *   §3  the keyboard goes back to the terminal after a cancelled question, a
 *       layout choice and a chip drag -- and to Settings when asked from there
 *   §4  the Connect button: plain and translated after Cancel, X, the backdrop,
 *       Escape, a success and a failure
 *   §5  "+ New Connection" for two panes: one form after the other
 *   §6  Delete asks wherever the button is pressed, and declining leaves the
 *       form as it was
 *   §7  a refused edit of a saved command keeps the form and what was typed;
 *       one refusal is one message
 *   §8  the messages speak the page's language and name the session
 *   §9  the active chip is in the visible part of the strip
 *   §Z  no page errors
 *
 * Run: node tests/browser/everyday_actions.mjs   (from source/)
 */
import { chromium } from 'playwright';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(import.meta.dirname, '../..');
let pass = 0;
let fail = 0;
function check(label, actual, expected) {
    const a = JSON.stringify(actual);
    const e = JSON.stringify(expected);
    if (a === e) { pass++; console.log(`PASS  ${label}`); }
    else { fail++; console.log(`FAIL  ${label}\n        expected ${e}\n        actual   ${a}`); }
}

const MIME = {
    '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml',
    '.json': 'application/json', '.woff2': 'font/woff2', '.png': 'image/png',
};

function renderTemplate() {
    let html = fs.readFileSync(path.join(ROOT, 'templates/index.html'), 'utf8');
    html = html.replace(/\{\{\s*url_for\('static',\s*filename='([^']+)'\)\s*\}\}/g, '/static/$1');
    html = html.replace(/\{\{\s*url_for\('([a-z_.]+)'\)\s*\}\}/g, '/$1');
    html = html.replace(/\{%[^%]*%\}/g, '');
    html = html.replace(/\{\{[^{}]*\|\s*tojson\s*\}\}/g, '[]');
    html = html.replace(/\{\{\s*theme(\s*\|\s*default\([^)]*\))?\s*\}\}/g, 'glass');
    return html.replace(/\{\{[^}]*\}\}/g, '');
}

const html = renderTemplate();
const server = await new Promise(resolve => {
    const s = http.createServer((req, res) => {
        const rel = decodeURIComponent(req.url.split('?')[0]);
        if (rel === '/' || rel === '/index.html') {
            res.writeHead(200, { 'Content-Type': MIME['.html'] });
            res.end(html);
            return;
        }
        const fp = path.join(ROOT, rel.replace(/^\/+/, ''));
        if (!fp.startsWith(ROOT) || !fs.existsSync(fp) || !fs.statSync(fp).isFile()) {
            res.writeHead(404); res.end('not found'); return;
        }
        res.writeHead(200, { 'Content-Type': MIME[path.extname(fp)] || 'text/plain' });
        res.end(fs.readFileSync(fp));
    });
    s.listen(0, '127.0.0.1', () => resolve(s));
});
const base = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch();

const INIT = `
    const noop = () => {};
    window.__emits = [];
    window.__handlers = {};
    const record = (ev, fn) => {
        (window.__handlers[ev] = window.__handlers[ev] || []).push(fn);
    };
    window.io = () => ({
        connected: true, on: record, off: noop, once: record,
        emit: (ev, payload, ack) => { window.__emits.push({ ev, payload, ack }); },
        io: { on: noop },
    });
    window.socket = window.io();
    window.__server = (ev, payload) => {
        for (const fn of (window.__handlers[ev] || [])) fn(payload);
    };
    window.showNotification = noop;
    window.ModalManager = {
        open: (m) => m && m.classList.add('show'),
        close: (m) => m && m.classList.remove('show'),
        trapFocus: noop,
    };
    window.clearConnectionProfileState = noop;
    window.JumpHostManager = { getById: () => null, updatePasswordVisibility: noop };
`;

const session = (id, host, extra = {}) => ({
    snapshot_version: 1, session_id: id, host, port: 22, username: 'root',
    connected: true, auth_type: 'tailscale', key_id: null, via_jump: null,
    use_tmux: true, tmux_session_name: `t_${id}`, display_name: null,
    pane_index: null, replay_total_chunks: 0, replay_truncated: false,
    replay_dropped_bytes: 0, replay_history_lines: 0, legacy_tmux_locale: null,
    ...extra,
});

const pageErrors = [];
// A section that stops is one red row; the others still say what they found.
async function section(name, fn) {
    try {
        await fn();
    } catch (e) {
        fail++;
        console.log(`FAIL  ${name}: stopped\n        ${String(e.message).split('\n')[0]}`);
    }
}
async function openPage(sessions, { lang = 'en', phone = false } = {}) {
    const ctx = await browser.newContext(phone
        ? { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true }
        : { viewport: { width: 1280, height: 820 } });
    await ctx.addCookies([{ name: 'lang', value: lang, url: base }]);
    const page = await ctx.newPage();
    page.on('pageerror', e => pageErrors.push(String(e)));
    page.dialogs = 0;
    page.on('dialog', d => { page.dialogs += 1; d.dismiss(); });
    page.setDefaultTimeout(4000);
    await page.route('**/socket.io.min.js*',
        r => r.fulfill({ status: 200, contentType: 'text/javascript', body: '' }));
    await page.addInitScript(INIT);
    await page.goto(base, { waitUntil: 'load' });
    await page.waitForFunction(() => typeof SessionManager !== 'undefined'
        && SessionManager.initialized && window.StatusBar, null, { timeout: 15000 });
    await page.evaluate(l => new Promise(done => {
        window.addEventListener('languageChanged', done, { once: true });
        i18n.setLanguage(l);
    }), lang);
    await page.addStyleTag({
        content: '*,*::before,*::after{animation:none!important;transition:none!important}' });
    page.fire = (ev, payload) => page.evaluate(
        ([e, p]) => window.__server(e, p), [ev, payload ?? null]);
    for (const s of sessions) await page.fire('ssh_session_restored', s);
    await page.waitForTimeout(400);
    page.emits = (ev) => page.evaluate(
        e => window.__emits.filter(x => x.ev === e).map(x => x.payload), ev);
    page.answer = (ev, response) => page.evaluate(
        ([e, r]) => window.__emits.filter(x => x.ev === e).pop().ack(r), [ev, response]);
    page.toasts = () => page.evaluate(() => {
        const all = [...document.querySelectorAll('.notification')];
        const texts = all.map(n => n.textContent);
        all.forEach(n => n.remove());
        return texts;
    });
    page.focusTerminal = () => page.evaluate(() => SessionManager.focusActivePane());
    page.focusAt = () => page.evaluate(() => {
        const el = document.activeElement;
        return el?.classList.contains('xterm-helper-textarea') ? 'terminal' : (el?.id || el?.tagName);
    });
    page.shown = (id) => page.evaluate(
        i => document.getElementById(i).classList.contains('show'), id);
    return page;
}

// ── §1 ───────────────────────────────────────────────────────────────────────
await section('§1', async () => {
    const page = await openPage([session('a1', 'one'), session('b2', 'two')]);
    const sent = async (key) => {
        await page.focusTerminal();
        await page.evaluate(() => { window.__emits.length = 0; });
        await page.keyboard.press(key);
        await page.waitForTimeout(60);
        return (await page.emits('ssh_input')).map(p => p.data).join('');
    };
    const active = () => page.evaluate(() => SessionManager.activeSessionId);
    const open = {
        'Control+Shift+F': () => page.evaluate(() => TerminalSearch.isOpen),
        'Control+Shift+K': () => page.shown('commandPaletteModal'),
        'Control+Shift+L': () => page.evaluate(() => CommandLibrary.isOpen?.()
            ?? document.getElementById('workspace').className.includes('command-open')),
        'Control+Shift+E': () => page.shown('connectionModal'),
        'Control+Shift+Slash': () => page.shown('shortcutsModal'),
    };
    for (const [key, isOpen] of Object.entries(open)) {
        const before = await isOpen();
        const bytes = await sent(key);
        check(`§1 ${key} opens from the terminal, and sends it nothing`,
            [before, await isOpen(), bytes], [false, true, '']);
        if (key === 'Control+Shift+F') await page.evaluate(() => TerminalSearch.close());
        else if (key === 'Control+Shift+L') await page.evaluate(() => CommandLibrary.closeLibrary());
        else await page.keyboard.press('Escape');
        await page.waitForTimeout(60);
    }
    check('§1 Ctrl+Shift+] and [ step through the sessions', await (async () => {
        const from = await active();
        await sent('Control+Shift+BracketRight');
        const next = await active();
        await sent('Control+Shift+BracketLeft');
        return [from !== next, (await active()) === from];
    })(), [true, true]);
    check('§1 the keys a shell needs still reach it',
        [await sent('F1'), await sent('Control+K'), await sent('Control+F')],
        ['\u001bOP', '\u000b', '\u0006']);
    check('§1 the list promises everywhere exactly the keys of the set', await page.evaluate(() => {
        const list = document.getElementById('shortcutsList');
        const rows = [...list.children];
        const second = rows.findIndex((el, i) => i > 0 && el.matches('h3'));
        return rows.slice(1, second).map(r => r.querySelector('strong').textContent);
    }), ['Ctrl+Shift+F', 'Ctrl+Shift+K', 'Ctrl+Shift+L', 'Ctrl+Shift+E', 'Ctrl+Shift+]',
        'Ctrl+Shift+[', 'Ctrl+?', 'Ctrl/Cmd+C', 'Ctrl/Cmd+V']);

    await page.context().close();
});

// ── §2 ──────────────────────────────────────────────────────────────────────
await section('§2', async () => {
    const page = await openPage([session('a1', 'one'), session('b2', 'two')]);
    const marks = (id) => page.evaluate(s => document.getElementById(
        SessionManager.sessions[s].terminalId).querySelectorAll('.xterm-find-result-decoration').length, id);
    await page.evaluate(() => SessionManager.applyPaneAssignments(2, ['a1', 'b2'], 'default'));
    await page.evaluate(() => SessionManager.setActivePane(0));
    await page.fire('ssh_output', { session_id: 'a1', data: 'needle one\r\nneedle two\r\n' });
    await page.waitForTimeout(150);
    await page.evaluate(() => TerminalSearch.open());
    await page.keyboard.type('needle');
    await page.waitForTimeout(500);
    const lit = await marks('a1');
    await page.evaluate(() => SessionManager.setActivePane(1));
    await page.waitForTimeout(300);
    check('§2 matches are marked, then gone when another pane is chosen',
        [lit > 0, await marks('a1')], [true, 0]);
    await page.evaluate(() => TerminalSearch.close());

    await page.click('#accountBtnHeader');
    await page.click('#searchTerminalBtn');
    check('§2 the account menu opens the search', await page.evaluate(() => [
        TerminalSearch.isOpen, document.activeElement?.id]), [true, 'terminalSearchInput']);
    await page.keyboard.press('Escape');
    await page.focusTerminal();
    await page.keyboard.press('Control+Shift+K');
    await page.fill('#commandPaletteInput', 'search in');
    await page.keyboard.press('Enter');
    check('§2 and so does the palette', await page.evaluate(() => TerminalSearch.isOpen), true);

    const phone = await openPage([session('a1', 'one')], { phone: true });
    await phone.tap('#mobileMoreBtn');
    await phone.tap('#searchTerminalBtn');
    check('§2 on a phone the bar opens from the menu, with targets for a finger',
        await phone.evaluate(() => [TerminalSearch.isOpen,
            ...[...document.querySelectorAll('#terminalSearchBar .search-btn')].map(b => {
                const r = b.getBoundingClientRect();
                return r.width >= 44 && r.height >= 44 && r.right <= innerWidth;
            })]), [true, true, true, true]);
    await phone.context().close();
    await page.context().close();
});

// ── §3 ──────────────────────────────────────────────────────────────────────
await section('§3', async () => {
    const page = await openPage([session('a1', 'one'), session('b2', 'two')]);
    const ask = () => page.evaluate(() => {
        SessionManager.setLifecycleActionTarget('a1');
        SessionManager.dispatchLifecycleAction('close');
    });
    await ask();
    await page.click('#sessionConfirmCancel');
    check('§3 Cancel gives the terminal the keyboard', await page.focusAt(), 'terminal');
    await ask();
    await page.keyboard.press('Escape');
    check('§3 so does Escape', await page.focusAt(), 'terminal');
    await page.click('#layoutMenuBtn');
    await page.click('.touch-layout-option[data-layout="1"]');
    check('§3 a layout choice too', await page.focusAt(), 'terminal');
    const from = await page.locator('#tab-a1').boundingBox();
    const to = await page.locator('#tab-b2').boundingBox();
    await page.mouse.move(from.x + 20, from.y + 10);
    await page.mouse.down();
    await page.mouse.move(to.x + to.width - 4, to.y + 10, { steps: 6 });
    await page.mouse.up();
    check('§3 and a chip drag', [(await page.emits('save_tab_order')).length > 0,
        await page.focusAt()], [true, 'terminal']);
    await page.click('#accountBtnHeader');
    await page.click('#settingsBtn');
    await page.waitForTimeout(100);
    await page.evaluate(() => {
        const button = [...document.querySelectorAll('#settingsView button')]
            .find(b => b.getClientRects().length > 0);
        button.id = button.id || 'asked-from-here';
        window.__asked = button.id;
        button.focus();
        SessionManager.openSessionConfirm({ title: 'T', body: 'B', acceptLabel: 'A' });
    });
    await page.click('#sessionConfirmCancel');
    check('§3 a question asked in Settings returns there', await page.focusAt(),
        await page.evaluate(() => window.__asked));
    await page.context().close();
});

// ── §4 ──────────────────────────────────────────────────────────────────────
await section('§4', async () => {
    const page = await openPage([], { lang: 'vi' });
    const label = () => page.evaluate(() => {
        const button = document.getElementById('connectBtn');
        return [button.textContent.trim(), button.disabled,
            document.getElementById('connectSpinner')?.classList.contains('hidden') ?? 'gone'];
    });
    const connect = async () => {
        await page.click('#newConnectionBtn');
        await page.selectOption('#authTypeSelect', 'password');
        await page.fill('#hostInput', 'h');
        await page.fill('#usernameInput', 'u');
        await page.fill('#passwordInput', 'p');
        await page.click('#connectBtn');
        await page.waitForTimeout(30);
    };
    const requestId = async () => (await page.emits('ssh_connect')).pop().client_request_id;
    const ways = {
        Cancel: () => page.click('#cancelConnectionBtn'),
        X: () => page.click('#closeConnectionModal'),
        'the backdrop': () => page.mouse.click(5, 400),
        Escape: () => page.keyboard.press('Escape'),
        'a failure': async () => page.fire('ssh_error',
            { error: 'no', client_request_id: await requestId() }),
        'a success': async () => page.fire('ssh_connected', { ...session('n1', 'h'),
            client_request_id: await requestId() }),
    };
    for (const [name, end] of Object.entries(ways)) {
        await connect();
        const running = await label();
        await end();
        await page.waitForTimeout(1100);
        check(`§4 after ${name} the button is plain again, in Vietnamese`,
            [running, await label()],
            [['Đang kết nối... 0s', true, false], ['Kết nối', false, true]]);
        if (await page.shown('connectionModal')) await page.click('#cancelConnectionBtn');
    }
    await page.context().close();
});

// ── §5 ──────────────────────────────────────────────────────────────────────
await section('§5', async () => {
    const page = await openPage([session('a1', 'one')]);
    await page.evaluate(() => SessionManager.showPaneAssignmentModal(3, 'default'));
    await page.selectOption('select[name="pane-1"]', '__new__');
    await page.selectOption('select[name="pane-2"]', '__new__');
    await page.click('#applyPaneAssignment');
    for (const [id, host] of [['n1', 'first'], ['n2', 'second']]) {
        await page.waitForTimeout(250);
        check(`§5 the form for ${host} is open`, await page.shown('connectionModal'), true);
        if (!await page.shown('connectionModal')) break;
        await page.selectOption('#authTypeSelect', 'password');
        await page.fill('#hostInput', host);
        await page.fill('#usernameInput', 'u');
        await page.fill('#passwordInput', 'p');
        await page.click('#connectBtn');
        const request = (await page.emits('ssh_connect')).pop().client_request_id;
        await page.fire('ssh_connected', { ...session(id, host), client_request_id: request });
    }
    check('§5 each new session is in the pane it was asked for',
        await page.evaluate(() => SessionManager.paneAssignments), ['a1', 'n1', 'n2']);
    check('§5 and no form is left', await page.shown('connectionModal'), false);
    await page.context().close();
});

// ── §6, §7 ──────────────────────────────────────────────────────────────────
await section('§6', async () => {
    const page = await openPage([]);
    await page.fire('profiles_list', { profiles: [{ id: 'P1', name: 'prod', host: 'h', port: 22,
        username: 'u', auth_type: 'password', has_password: true }] });
    await page.click('#newConnectionBtn');
    await page.selectOption('#profileSelect', 'P1');
    const form = () => page.evaluate(() => [document.getElementById('profileSelect').value,
        document.getElementById('hostInput').value,
        document.getElementById('deleteProfileBtn').getClientRects().length > 0]);
    const before = await form();
    await page.click('#deleteProfileBtn span');  // the dialog is dismissed
    check('§6 a press on the word Delete asks', page.dialogs, 1);
    await page.evaluate(() => document.getElementById('deleteProfileBtn').click());
    check('§6 a declined delete changes nothing in the form',
        [page.dialogs, before, await form(), await page.emits('delete_profile')],
        [2, ['P1', 'h', true], ['P1', 'h', true], []]);
    await page.click('#cancelConnectionBtn');

    await page.fire('commands_list', { commands: [{ id: 'c1', name: 'list', command: 'ls',
        parameters: '', description: 'd', os: ['all'], category: 'custom', isSystem: false }] });
    await page.evaluate(() => CommandLibrary.editCommand('c1'));
    await page.fill('#commandFormCommand', 'ls -la --typed');
    await page.evaluate(() => CommandLibrary.saveCommand());
    await page.toasts();
    const waiting = await page.shown('commandFormModal');
    await page.answer('update_command', { success: false, error: 'Failed to update command' });
    check('§7 a refused edit keeps the form and the text, and says it once',
        [waiting, await page.shown('commandFormModal'), await page.inputValue('#commandFormCommand'),
            await page.toasts()],
        [true, true, 'ls -la --typed', ['Failed to update command']]);
    await page.evaluate(() => CommandLibrary.saveCommand());
    await page.answer('update_command', { success: true, command_id: 'c1' });
    check('§7 an accepted one closes it', await page.shown('commandFormModal'), false);
    await page.evaluate(() => ProfileManager.saveProfile({ name: 'x' }));
    await page.answer('save_profile', { success: false, error: 'Profile storage is unreadable' });
    check('§7 a refused "save as profile" is told once', await page.toasts(),
        ['Profile storage is unreadable']);
    await page.context().close();
});

// ── §8 ──────────────────────────────────────────────────────────────────────
await section('§8', async () => {
    const page = await openPage([session('d38fe5ec-0000', 'one', { display_name: 'cơ sở dữ liệu' })],
        { lang: 'vi' });
    await page.toasts();
    await page.fire('session_timeout_warning', { session_id: 'd38fe5ec-0000' });
    const idle = await page.toasts();
    check('§8 the idle warning names the session, not its id',
        [idle.length, idle[0].includes('cơ sở dữ liệu'), idle[0].includes('d38fe5ec')],
        [1, true, false]);
    const english = {};
    for (const [ev, payload] of [
        ['profile_saved', {}], ['profile_deleted', {}], ['key_uploaded', {}], ['key_deleted', {}],
        ['command_added', {}], ['command_updated', {}], ['command_deleted', {}],
        ['ssh_disconnected', { session_id: 'd38fe5ec-0000', reason: '#' }],
        ['ssh_error', { error: '#' }], ['error', { error: '#' }], ['disconnect', 'x'],
    ]) {
        await page.fire(ev, payload);
        const [text] = await page.toasts();
        // Every Vietnamese message here has an accented letter; English has none.
        if (!/[^\x00-\x7f]/.test(text ?? '')) english[ev] = text ?? null;
    }
    check('§8 no message is English on a Vietnamese page', english, {});
    check('§8 the reconnect bar neither', await page.evaluate(() =>
        document.querySelector('#reconnectBar .reconnect-text').textContent),
        'Mất kết nối. Đang kết nối lại...');
    await page.evaluate(() => { ConnectionHistory.addConnection('h', 22, 'u');
        ConnectionHistory.renderHistoryDropdown(); });
    check('§8 a connection made just now says so in words', await page.evaluate(() =>
        document.querySelector('.recent-conn-time').textContent), 'vừa xong');
    await page.context().close();
});

// ── §9 ──────────────────────────────────────────────────────────────────────
await section('§9', async () => {
    const ids = Array.from({ length: 14 }, (_, i) => `s${i + 1}`);
    const page = await openPage(ids.map(id => session(id, `host-number-${id}`)));
    const visible = () => page.evaluate(() => {
        const strip = document.getElementById('sessionTabs').getBoundingClientRect();
        const chip = document.querySelector('.session-tab.active').getBoundingClientRect();
        return chip.left >= strip.left - 1 && chip.right <= strip.right + 1;
    });
    check('§9 the strip overflows (else nothing is proven)', await page.evaluate(() => {
        const strip = document.getElementById('sessionTabs');
        return strip.scrollWidth > strip.clientWidth;
    }), true);
    await page.evaluate(() => SessionManager.switchSession('s14'));
    check('§9 a session chosen in code brings its chip into view', await visible(), true);
    await page.fire('tab_order', { order: ['s14', ...ids.slice(0, 13)] });
    check('§9 an order arriving from the server keeps it there', await visible(), true);
    await page.context().close();
});

check('§Z no page errors', pageErrors, []);

await browser.close();
server.close();
console.log(`\neveryday_actions: ${pass} passed, ${fail} failed`);
process.exit(fail === 0 ? 0 : 1);
