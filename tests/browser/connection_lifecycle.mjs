/*
 * The connection form, the socket and the selection, from first press to last.
 *
 *   §1  every way out of the form is the same way out: Escape disarms a Reset
 *       and a Reconnect exactly as X, Cancel and the backdrop do;
 *   §2  one Escape closes one dialog, and the editor keeps its question about
 *       unsaved text;
 *   §3  Cancel during a connect cancels it: the late session is closed, the
 *       form in use stays, a reattach is left running;
 *   §4  the socket dropping ends every wait it leaves without an answer, and
 *       the restore settles what ended meanwhile;
 *   §5  a session that goes away moves neither the view nor the keyboard of
 *       the one being worked in, and a dialog keeps what is typed into it;
 *   §6  a connect leaves the keyboard in the terminal;
 *   §7  two missed latency answers say so on the chip;
 *   §8  a failed first attach asks for the scrollback again;
 *   §9  answers xterm gives to a replayed transcript never reach the shell;
 *   §10 a narrow desktop window still types into the terminal;
 *   §Z  no page errors.
 *
 * Run: node tests/browser/connection_lifecycle.mjs   (from the repo root)
 */
import { chromium } from 'playwright';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(import.meta.dirname, '../..');
let pass = 0;
let fail = 0;

function check(label, actual, expected) {
    if (JSON.stringify(actual) === JSON.stringify(expected)) {
        pass++;
        console.log(`PASS  ${label}`);
    } else {
        fail++;
        console.log(`FAIL  ${label}\n        expected ${JSON.stringify(expected)}`
            + `\n        actual   ${JSON.stringify(actual)}`);
    }
}

const MIME = {
    '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml',
    '.woff2': 'font/woff2', '.woff': 'font/woff', '.ttf': 'font/ttf',
    '.json': 'application/json',
};

function renderTemplate() {
    let html = fs.readFileSync(path.join(ROOT, 'templates/index.html'), 'utf8');
    html = html.replace(/\{\{\s*url_for\('static',\s*filename='([^']+)'\)\s*\}\}/g, '/static/$1');
    html = html.replace(/\{\{\s*url_for\('([a-z_.]+)'\)\s*\}\}/g, '/$1');
    // The real socket.io client would overwrite the stub's io factory.
    html = html.replace(/<script src="\/static\/vendor\/socketio\/[^"]*"><\/script>/g, '');
    html = html.replace(/\{%[^%]*%\}/g, '');
    html = html.replace(/\{\{[^{}]*\|\s*tojson\s*\}\}/g, '[]');
    html = html.replace(/\{\{\s*theme\|default\('glass'\)\s*\}\}/g, 'glass');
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
            res.writeHead(404);
            res.end('not found');
            return;
        }
        res.writeHead(200, { 'Content-Type': MIME[path.extname(fp)] || 'text/plain' });
        res.end(fs.readFileSync(fp));
    });
    s.listen(0, '127.0.0.1', () => resolve(s));
});
const base = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch();

const STUBS = `
    window.__handlers = {};
    window.__emits = [];
    window.__toasts = [];
    window.socket = {
        connected: true, active: true, id: 'stub',
        on: (name, cb) => { (window.__handlers[name] ||= []).push(cb); },
        off: () => {}, once: () => {}, connect: () => {},
        emit: (name, payload) => window.__emits.push({ name, payload }),
        io: { on: () => {} },
    };
    Object.defineProperty(window, 'io', { get: () => () => window.socket, configurable: false });
    window.__fire = (name, data) => (window.__handlers[name] || []).forEach(h => h(data));
    window.__sent = (name) => window.__emits.filter(e => e.name === name).map(e => e.payload);
    window.__session = (id, extra = {}) => ({
        snapshot_version: 1, session_id: id, host: id + '.example', port: 22,
        username: 'root', connected: true, auth_type: 'password', key_id: null,
        use_tmux: true, tmux_session_name: 'sshdeck_' + id, replay_total_chunks: 0,
        account_has_panes: true, ...extra,
    });
    window.__form = () => document.getElementById('connectionModal').classList.contains('show');
`;

const allErrors = [];
async function newPage({ width = 1280, height = 800, sessions = [] } = {}) {
    const ctx = await browser.newContext({ viewport: { width, height } });
    const page = await ctx.newPage();
    page.setDefaultTimeout(5000);
    page.on('pageerror', e => allErrors.push(String(e)));
    await page.addInitScript(STUBS);
    await page.goto(base, { waitUntil: 'load' });
    await page.addStyleTag({
        content: '*,*::before,*::after{animation:none!important;transition:none!important}',
    });
    await page.waitForFunction(() => SessionManager.initialized);
    await page.evaluate((sessions) => {
        const toast = window.showNotification;
        window.showNotification = (m, ...rest) => { window.__toasts.push(m); toast(m, ...rest); };
        sessions.forEach(([id, extra]) => window.__fire('ssh_session_restored',
            window.__session(id, extra)));
    }, sessions);
    // The terminals become ready two frames and 50 ms after they attach.
    await page.waitForFunction((n) => Object.values(TerminalManager.terminalReady)
        .filter(Boolean).length >= n, sessions.length);
    await page.evaluate(() => { window.__emits.length = 0; window.__toasts.length = 0; });
    return { ctx, page };
}
// A section that cannot go on fails by itself; the others still answer.
async function section(name, run) {
    try {
        await run();
    } catch (e) {
        check(`${name} runs to its end`, String(e).split('\n')[0], null);
    }
}
const TWO_PANES = [['one', { pane_index: 0 }], ['two', { pane_index: 1 }]];
const split = (page) => page.evaluate(() => {
    SessionManager.setSplitLayout(2);
    SessionManager.assignSessionToPane('one', 0);
    SessionManager.assignSessionToPane('two', 1);
});
const fillForm = async (page, host = 'slow.example') => {
    await page.click('#newConnectionBtn');
    await page.fill('#hostInput', host);
    await page.fill('#usernameInput', 'root');
    await page.fill('#passwordInput', 'pw');
};
const lastConnect = (page) => page.evaluate(() => window.__sent('ssh_connect').pop());
const accept = (page) => page.click('#sessionConfirmAccept');
const label = (page) => page.evaluate(
    () => document.getElementById('connectBtn').textContent.trim());

// ── §1 the form's one way out ───────────────────────────────────────────────
const WAYS = {
    Escape: (page) => page.keyboard.press('Escape'),
    X: (page) => page.click('#closeConnectionModal'),
    Cancel: (page) => page.click('#cancelConnectionBtn'),
    backdrop: (page) => page.mouse.click(4, 400),
};
for (const [way, leave] of Object.entries(WAYS)) {
    const { ctx, page } = await newPage({ sessions: TWO_PANES });
    await page.evaluate(() => SessionManager.requestResetSession('one'));
    await accept(page);
    check(`§1 ${way}: the Reset form is open`, await page.evaluate(() => window.__form()), true);
    await leave(page);
    check(`§1 ${way}: it closes`, await page.evaluate(() => window.__form()), false);
    await page.evaluate(() => SessionManager.requestReconnect('two'));
    await accept(page);
    await page.fill('#passwordInput', 'pw');
    await page.click('#connectBtn');
    const sent = await page.evaluate(() => ({
        closed: window.__sent('ssh_disconnect'),
        connect: window.__sent('ssh_connect').map(p => [p.session_id, p.use_tmux, p.reconnect_tmux_name]),
    }));
    check(`§1 ${way}: a later Reconnect of the other session closes nothing and reattaches it`,
        sent, { closed: [], connect: [['two', true, 'sshdeck_two']] });
    await ctx.close();
}
await section('§1', async () => {
    const { ctx, page } = await newPage({ sessions: TWO_PANES });
    const reconnect = async (id) => {
        await page.evaluate((id) => SessionManager.requestReconnect(id), id);
        await accept(page);
        const open = await page.evaluate(() => window.__form());
        await page.keyboard.press('Escape');
        return open;
    };
    check('§1 Reconnect opens the form again after Escape, on this chip and on another',
        [await reconnect('one'), await reconnect('one'), await reconnect('two')], [true, true, true]);
    // A Reset confirmed while no dismissal ran at all: the reconnect disarms it.
    await page.evaluate(() => {
        SessionManager.pendingResetMeta = { sessionId: 'one', requestId: 'reset_x' };
        SessionManager.prefillLiveReconnectForm('two');
    });
    check('§1 opening a reconnect form drops an armed Reset',
        await page.evaluate(() => SessionManager.pendingResetMeta), null);
    // The form serves `two`: a dead plain session must not borrow it.
    check('§1 a form another reconnect owns is not refilled for a third session',
        await page.evaluate(() => { SessionManager.prefillConnectionForm('one');
            return document.getElementById('hostInput').value; }), 'two.example');
    await ctx.close();
});

// ── §2 one Escape, one dialog ───────────────────────────────────────────────
await section('§2', async () => {
    const { ctx, page } = await newPage();
    const shown = () => page.evaluate(() => [...document.querySelectorAll('.modal.show')].map(m => m.id));
    await page.click('#newConnectionBtn');
    await page.evaluate(() => window.ModalManager.open(document.getElementById('keyManagementModal')));
    await page.keyboard.press('Escape');
    check('§2 Escape closes the dialog on top and keeps the one under it',
        await shown(), ['connectionModal']);
    check('§2 which holds the focus trap again',
        await page.evaluate(() => window.ModalManager.activeModal?.id), 'connectionModal');
    await page.keyboard.press('Escape');
    check('§2 a second Escape closes that one', await shown(), []);

    await page.evaluate(() => {
        FilePreview.open('one', '/tmp/a.txt', 'a.txt');
        FilePreview.handleEditData({ session_id: 'one', path: '/tmp/a.txt', content: 'body' });
    });
    await page.fill('#editorContent', 'MY LONG EDIT');
    const dialogs = [];
    let answer = false;
    page.on('dialog', d => { dialogs.push(d.type()); answer ? d.accept() : d.dismiss(); });
    await page.keyboard.press('Escape');
    check('§2 Escape in a changed file asks once and a No keeps the editor',
        [dialogs.length, await shown(), await page.inputValue('#editorContent')],
        [1, ['filePreviewModal'], 'MY LONG EDIT']);
    await page.mouse.click(3, 400);
    check('§2 so does a click outside', [dialogs.length, await shown()], [2, ['filePreviewModal']]);
    answer = true;
    await page.keyboard.press('Escape');
    check('§2 a Yes closes it', [dialogs.length, await shown()], [3, []]);
    await ctx.close();
});

// ── §3 cancelling a connect ─────────────────────────────────────────────────
await section('§3', async () => {
    const { ctx, page } = await newPage({ sessions: [['one', { pane_index: 0 }]] });
    await fillForm(page);
    await page.click('#connectBtn');
    const first = await lastConnect(page);
    check('§3 the button counts while connecting', (await label(page)).startsWith('Connecting... '), true);
    await page.click('#cancelConnectionBtn');
    check('§3 Cancel takes the connecting chip away',
        await page.evaluate(() => document.querySelectorAll('[data-pending-id]').length), 0);
    await fillForm(page, 'other.example');
    check('§3 the next form offers Connect', await label(page), 'Connect');
    await page.evaluate((id) => window.__fire('ssh_connected', {
        ...window.__session('late'), client_request_id: id }), first.client_request_id);
    const late = await page.evaluate(() => ({
        closed: window.__sent('ssh_disconnect'), held: Boolean(SessionManager.sessions.late),
        form: window.__form(), host: document.getElementById('hostInput').value,
        active: SessionManager.activeSessionId,
    }));
    check('§3 the session it opened after all is closed and shown nowhere', late,
        { closed: [{ session_id: 'late' }], held: false, form: true, host: 'other.example', active: 'one' });

    await page.click('#connectBtn');
    const second = await lastConnect(page);
    await page.keyboard.press('Escape');
    await page.evaluate((id) => { window.__toasts.length = 0; window.__fire('ssh_error',
        { error: 'timed out', client_request_id: id }); }, second.client_request_id);
    check('§3 the failure of a cancelled connect is not reported',
        await page.evaluate(() => window.__toasts), []);

    // The chip's own Cancel, on a direct Reset of a key session.
    await page.evaluate(() => {
        window.__emits.length = 0;
        SessionManager.sessions.one.authType = 'key';
        SessionManager.sessions.one.keyId = 'k1';
        SessionManager.requestResetSession('one');
    });
    await accept(page);
    const reset = await lastConnect(page);
    await page.evaluate((id) => {
        SessionManager.setPendingLifecycleTarget(id);
        SessionManager.dispatchLifecycleAction('close');
        window.__emits.length = 0;
        window.__fire('ssh_connected', { ...window.__session('fresh'), client_request_id: id });
    }, reset.client_request_id);
    check('§3 "Cancel connection" on the chip cancels it too',
        await page.evaluate(() => [window.__sent('ssh_disconnect'), Boolean(SessionManager.sessions.fresh)]),
        [[{ session_id: 'fresh' }], false]);
    await ctx.close();
});
await section('§3', async () => {
    // A reattach that is cancelled must not cost the session it reattached.
    const { ctx, page } = await newPage({ sessions: TWO_PANES });
    await split(page);
    await page.evaluate(() => { SessionManager.setActivePane(0); SessionManager.requestReconnect('two'); });
    await accept(page);
    await page.fill('#passwordInput', 'pw');
    await page.click('#connectBtn');
    const sent = await lastConnect(page);
    await page.keyboard.press('Escape');
    await page.evaluate((id) => {
        window.__toasts.length = 0;
        window.__fire('ssh_connected', { ...window.__session('two'), client_request_id: id });
    }, sent.client_request_id);
    check('§3 a cancelled reattach finishes in the background',
        await page.evaluate(() => ({ closed: window.__sent('ssh_disconnect'),
            two: SessionManager.sessions.two.connected, active: SessionManager.activeSessionId,
            toasts: window.__toasts, claims: Object.keys(SessionManager.reconnectingSessions || {}) })),
        { closed: [], two: true, active: 'one', toasts: [], claims: [] });
    await ctx.close();
});
await section('§3', async () => {
    // An answer to something else leaves a form in use alone.
    const { ctx, page } = await newPage({ sessions: TWO_PANES });
    await fillForm(page);
    await page.evaluate(() => window.__fire('ssh_connected',
        { ...window.__session('elsewhere'), client_request_id: 'reset_other' }));
    check('§3 another request completing does not close the form',
        await page.evaluate(() => [window.__form(), document.getElementById('hostInput').value]),
        [true, 'slow.example']);
    await ctx.close();
});

// ── §4 the socket drops ─────────────────────────────────────────────────────
await section('§4', async () => {
    const { ctx, page } = await newPage({ sessions: [...TWO_PANES,
        ['plain', { use_tmux: false, tmux_session_name: null }],
        ['keyed', { auth_type: 'key', key_id: 'k1' }]] });
    await fillForm(page);
    await page.click('#connectBtn');
    await page.evaluate(() => {
        SessionManager.performLiveReconnect('keyed');
        window.__toasts.length = 0;
        window.__fire('disconnect', 'transport close');
    });
    check('§4 a connect in flight fails with the socket: no counter, no chip, one message',
        [await label(page), await page.evaluate(() => document.querySelectorAll('[data-pending-id]').length),
            await page.evaluate(() => window.__toasts)],
        ['Connect', 0, ['Disconnected from server',
            'The connection to SSHDeck was lost while connecting. Try again.']]);
    check('§4 the form stays, ready to try again',
        await page.evaluate(() => [window.__form(), document.getElementById('connectBtn').disabled]),
        [true, false]);
    await page.keyboard.press('Escape');
    await page.evaluate(() => {
        window.__emits.length = 0;
        SessionManager.performLiveReconnect('keyed');
    });
    check('§4 Reconnect works again after the drop',
        await page.evaluate(() => window.__sent('ssh_reconnect')), [{ session_id: 'keyed' }]);

    // Back again: the server names `one` live and `two` as an offer.
    await page.evaluate(() => {
        window.__fire('disconnect', 'transport close');
        window.__fire('ssh_session_restored', window.__session('one'));
        window.__fire('persistent_session_available', { ...window.__session('two'), connected: false });
        window.__fire('connected', { status: 'success' });
        window.__fire('connect');
    });
    check('§4 the restore settles every session this page held',
        await page.evaluate(() => Object.fromEntries(Object.entries(SessionManager.sessions)
            .map(([id, s]) => [id, s.connected]))),
        { one: true, two: false, plain: false });
    await page.evaluate(() => {
        window.__emits.length = 0;
        SessionManager.setSolo('plain');
        TerminalManager.syncViews();
    });
    check('§4 a dead plain shell is not attached to',
        await page.evaluate(() => window.__sent('view_attach').filter(p => p.session_id === 'plain')), []);
    await ctx.close();
});
await section('§4', async () => {
    // A reconnect form still being filled in has sent nothing: it keeps its claim.
    const { ctx, page } = await newPage({ sessions: TWO_PANES });
    await page.evaluate(() => SessionManager.requestReconnect('one'));
    await accept(page);
    await page.evaluate(() => window.__fire('disconnect', 'transport close'));
    await page.fill('#passwordInput', 'pw');
    await page.click('#connectBtn');
    const sent = await lastConnect(page);
    check('§4 a reconnect submitted after the drop is still a reconnect',
        [sent.session_id, sent.reconnect_tmux_name], ['one', 'sshdeck_one']);
    await ctx.close();
});

// ── §5 the view and the keyboard stay where the work is ─────────────────────
await section('§5', async () => {
    const { ctx, page } = await newPage({ sessions: [...TWO_PANES, ['three'], ['four'], ['five']] });
    await split(page);
    await page.evaluate(() => SessionManager.setActivePane(1));
    const view = () => page.evaluate(() => [SessionManager.activeSessionId,
        SessionManager.activePaneIndex, SessionManager.soloSessionId || null]);
    const typed = () => page.evaluate(() => window.__sent('ssh_input').map(p => p.session_id + ':' + p.data));
    await page.keyboard.type('rm ');
    await page.evaluate(() => window.__fire('ssh_session_removed', { session_id: 'three' }));
    await page.keyboard.type('-rf x');
    check('§5 a session closed elsewhere leaves the active pane alone', await view(), ['two', 1, null]);
    check('§5 and every key of the word goes to the same shell',
        [...new Set((await typed()).map(t => t.split(':')[0]))], ['two']);
    await page.evaluate(() => { SessionManager.setSolo('four');
        window.__fire('ssh_session_removed', { session_id: 'five' }); });
    check('§5 a session shown full screen stays on screen', await view(), ['four', 1, 'four']);
    await page.evaluate(() => window.__fire('ssh_session_removed', { session_id: 'four' }));
    check('§5 closing it returns to the pane that was active', await view(), ['two', 1, null]);

    await page.click('#newConnectionBtn');
    await page.focus('#passwordInput');
    await page.keyboard.type('hunt');
    await page.evaluate(() => { window.__emits.length = 0;
        window.__fire('ssh_session_removed', { session_id: 'two' }); });
    await page.keyboard.type('er2');
    check('§5 a password being typed stays in its box when the active session goes',
        [await page.inputValue('#passwordInput'), await typed()], ['hunter2', []]);
    check('§5 and the remaining pane is the active one', (await view()).slice(0, 2), ['one', 0]);
    await ctx.close();
});

// ── §6 the keyboard after a connect ─────────────────────────────────────────
await section('§6', async () => {
    const { ctx, page } = await newPage({ sessions: [['one', { pane_index: 0 }]] });
    await fillForm(page);
    await page.click('#connectBtn');
    const sent = await lastConnect(page);
    await page.evaluate((id) => { window.__emits.length = 0; window.__fire('ssh_connected',
        { ...window.__session('new'), client_request_id: id }); }, sent.client_request_id);
    check('§6 the form is closed by its own answer', await page.evaluate(() => window.__form()), false);
    await page.keyboard.type('ls x');
    check('§6 the first command typed reaches the new shell',
        [await page.evaluate(() => window.__sent('ssh_input').map(p => p.data).join('')),
            await page.evaluate(() => window.__form())], ['ls x', false]);
    await ctx.close();
});

// ── §7 a host that stops answering ──────────────────────────────────────────
await section('§7', async () => {
    const { ctx, page } = await newPage({ sessions: [['one', { pane_index: 0 }]] });
    const chip = () => page.evaluate(() => {
        const dot = document.querySelector('#tab-one .status-dot');
        return [document.querySelector('#tab-one small').textContent,
            getComputedStyle(dot).backgroundColor === getComputedStyle(
                Object.assign(document.querySelector('#tab-one').appendChild(document.createElement('i')),
                    { className: 'status-dot connecting' })).backgroundColor,
            SessionManager.sessions.one.connected];
    });
    const probe = (ms) => page.evaluate((ms) => window.__fire('session_latency',
        { session_id: 'one', latency_ms: ms }), ms);
    await probe(30);
    check('§7 an answering host shows its latency', await chip(), ['root · 30 ms', false, true]);
    await probe(null);
    check('§7 one missed answer is not an alarm', await chip(), ['root', false, true]);
    await probe(null);
    check('§7 two in a row say so, and the session is kept', await chip(), ['Not answering', true, true]);
    if (process.env.SHOT) await page.screenshot({ path: process.env.SHOT, clip: { x: 0, y: 0, width: 640, height: 130 } });
    await probe(41);
    check('§7 the next answer clears it', await chip(), ['root · 41 ms', false, true]);
    await ctx.close();
});

// ── §8 the scrollback of a first attach that failed ─────────────────────────
await section('§8', async () => {
    const { ctx, page } = await newPage({ sessions: [['one', { pane_index: 0 }]] });
    const attach = () => page.evaluate(() => {
        window.__emits.length = 0;
        TerminalManager.noteViewDropped('one');
        TerminalManager.syncViews();
        return window.__sent('view_attach').map(p => p.history);
    });
    const fail2 = () => page.evaluate(() => { window.__emits.length = 0;
        window.__fire('view_error', { session_id: 'one', error: 'SSH transport is not active' });
        return window.__sent('view_attach').map(p => p.history); });
    check('§8 the retry of a failed first attach asks for the scrollback again', await fail2(), [true]);
    await fail2();
    check('§8 an answering host brings the spaced-out retry forward',
        await page.evaluate(() => { window.__emits.length = 0;
            window.__fire('session_latency', { session_id: 'one', latency_ms: 20 });
            return window.__sent('view_attach').map(p => p.history); }), [true]);
    await page.evaluate(() => window.__fire('view_attached', { session_id: 'one', cols: 80, rows: 24 }));
    check('§8 once attached, the scrollback is not fetched twice', await attach(), [false]);
    await ctx.close();
});

// ── §9 a replayed transcript asks nothing ───────────────────────────────────
await section('§9', async () => {
    const { ctx, page } = await newPage({ sessions: [['plain',
        { use_tmux: false, tmux_session_name: null, pane_index: 0 }]] });
    const QUERIES = 'vim\x1b[6n\x1b[5n\x1b]11;?\x07\x1b[?2026$p\x1bP$qm\x1b\\done\r\n$ ';
    const input = () => page.evaluate(() => window.__sent('ssh_input').map(p => p.data).join(''));
    await page.evaluate((data) => {
        SessionManager.focusActivePane();
        window.__fire('ssh_replay_chunk', { session_id: 'plain', seq: 1, total: 1, data, final: true });
    }, QUERIES);
    await page.keyboard.type('ok');
    await page.waitForTimeout(300);
    check('§9 only what was typed reaches the shell during a replay', await input(), 'ok');
    await page.evaluate(() => { window.__emits.length = 0;
        window.__fire('ssh_output', { session_id: 'plain', data: '\x1b[5n' }); });
    await page.waitForTimeout(200);
    check('§9 a live question is still answered', await input(), '\x1b[0n');
    await ctx.close();
});

// ── §10 a desktop window narrower than the phone layout ─────────────────────
await section('§10', async () => {
    const { ctx, page } = await newPage({ width: 730, height: 800, sessions: [['one', { pane_index: 0 }]] });
    check('§10 the narrow window has the phone layout',
        await page.evaluate(() => TerminalManager.isTouchShell()), true);
    await page.click('#terminal-one .xterm-screen');
    await page.keyboard.type('ls');
    await page.keyboard.press('Control+c');
    check('§10 a click gives the terminal the keyboard',
        await page.evaluate(() => window.__sent('ssh_input').map(p => p.data)), ['l', 's', '\x03']);
    await ctx.close();
});

// ── §11 a target the account may not use ────────────────────────────────────
await section('§11', async () => {
    const { ctx, page } = await newPage({ sessions: [['one', { pane_index: 0 }]] });
    // What the server sends (app/ssh_target.py, tailscale_ssh.py, ssh_manager.py).
    const said = (details) => page.evaluate((payload) => {
        window.__toasts.length = 0;
        showConnectError('SSH', { error: 'the server\'s English', ...payload });
        return window.__toasts;
    }, details);
    const word = (key, values = {}) => page.evaluate(([key, values]) => Object.entries(values)
        .reduce((text, [name, value]) => text.replace(`{${name}}`, value), i18n.t(key)), [key, values]);
    check('§11 a private address is refused in the reader\'s words', await said({ code: 'private_network' }),
        // This page's account has no tailnet of its own yet, and could.
        [`SSH: ${await word('connection.privateNetwork')} ${await word('ownTailscale.couldHelp')}`]);
    check('§11 a Tailscale SSH host is named', await said({ code: 'tailscale_identity', host: 'nas' }),
        [`SSH: ${await word('connection.tailscaleIdentity', { host: 'nas' })}`]);
    const [key] = await said({ code: 'host_key_changed', host: 'web', port: 22, stored: 'AAA',
        offered: 'BBB', known_hosts: 'users/user_3/known_hosts' });
    check('§11 a changed host key names the account\'s own file, with nothing left unfilled',
        [key.includes('users/user_3/known_hosts'), key.includes('{')], [true, false]);
    check('§11 any other error is the server\'s own', await said({}), ['SSH: the server\'s English']);
    await ctx.close();
});

check('§Z no page errors', allErrors, []);
await browser.close();
server.close();
console.log(`\nconnection_lifecycle: ${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
