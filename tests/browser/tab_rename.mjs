#!/usr/bin/env node
/*
 * RENAMING A CONNECTION CHIP -- two owner reports, pinned.
 *
 *   "Khi đổi tên chip connect thì đang gõ đã bị lưu, chưa gõ xong cũng đã lưu."
 *   The input committed on ANY blur, and this app takes focus back by itself:
 *   focusActiveTerminal calls terminal.focus (session-manager.js:4511) and the
 *   tap paths focus the composer. So the app, not the person, decided when a
 *   half-typed name was final.
 *
 *   "Tạo connect mới tên chip bị đặt theo tên chip được đổi tên cuối cùng."
 *   The name was stored under `host:port:username` as well as under the
 *   session id, and every pane on one server shares that key -- so a new
 *   connection to that server inherited whichever chip was renamed last.
 *
 * Sections:
 *   §A  a rename stays with ITS session: a new session on the same
 *       host/port/user gets no name at all
 *   §B  focus taken by the app (terminal, its hidden textarea, the composer)
 *       does not commit and does not close the input
 *   §C  focus going to something the person clicked still commits
 *   §D  Enter commits, Escape cancels (the existing contract, unchanged), and
 *       the terminal has the keyboard back after either
 *   §E  the chip is repainted while the box is open -- a latency reply, the
 *       session dropping, a language change: the box stays, with every key
 *       typed so far, and nothing is saved. The first version of this gate set
 *       input.value and moved focus, but no repaint ever reached the chip, so
 *       the first report came back through the 15 s latency poll
 *   §F  a repaint that changes nothing does not touch the DOM
 *   §G  the name goes everywhere it is shown: the pane label, this page when
 *       ANOTHER device renames (or the page was offline while it did), and it
 *       is taken back, with the reason said, when the server refuses it
 *   §Z  no page errors
 *
 * Run: node tests/browser/tab_rename.mjs   (from source/)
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

const S1 = 'aaaa1111-name-4aaa-8aaa-000000000001';
const S2 = 'bbbb2222-name-4bbb-8bbb-000000000002';
const snapshot = (id) => ({
    snapshot_version: 1, session_id: id, host: 'h1', port: 22, username: 'root',
    connected: true, auth_type: 'password', key_id: null, via_jump: null,
    use_tmux: true, tmux_session_name: `t-${id.slice(0, 4)}`, display_name: null,
    pane_index: null, replay_total_chunks: 0, replay_truncated: false,
    replay_dropped_bytes: 0, replay_history_lines: 0, legacy_tmux_locale: null,
});

const pageErrors = [];
const ctx = await browser.newContext({ viewport: { width: 1280, height: 820 } });
const page = await ctx.newPage();
page.on('pageerror', e => pageErrors.push(String(e)));
await page.route('**/socket.io.min.js*',
    r => r.fulfill({ status: 200, contentType: 'text/javascript', body: '' }));
await page.addInitScript(INIT);
await page.goto(base, { waitUntil: 'load' });
await page.waitForFunction(
    () => typeof SessionManager !== 'undefined' && typeof TerminalManager !== 'undefined',
    null, { timeout: 15000 });
await page.addStyleTag({
    content: '*,*::before,*::after{animation:none!important;transition:none!important}' });

const fire = (ev, payload) => page.evaluate(
    ([e, p]) => window.__server(e, p), [ev, payload ?? null]);

// The app's own route into the rename: pick the chip, then the sheet action.
const openRename = (id) => page.evaluate((s) => {
    SessionManager.setLifecycleActionTarget(s);
    SessionManager.dispatchLifecycleAction('rename');
    return !!document.querySelector('.tab-rename-input');
}, id);
/*
 * Typing must not THROW when the input is gone: an input that vanished is the
 * defect this suite is about, and a gate that crashes there prints no rows at
 * all. It reports the row and carries on.
 */
const typeName = async (text) => {
    const got = await page.evaluate((t) => {
        const input = document.querySelector('.tab-rename-input');
        if (!input) return null;
        input.value = t;
        return input.value;
    }, text);
    if (got === null) {
        fail++;
        console.log(`FAIL  the rename input was gone when "${text}" should have been typed`);
    }
    return got;
};
const state = (id) => page.evaluate((s) => ({
    displayName: SessionManager.sessions[s] ? SessionManager.sessions[s].displayName : '(gone)',
    inputOpen: !!document.querySelector('.tab-rename-input'),
    stored: (() => {
        try { return JSON.parse(localStorage.getItem('sessionDisplayNames') || '{}'); }
        catch (e) { return {}; }
    })(),
}), id);

await fire('ssh_session_restored', snapshot(S1));
await page.waitForTimeout(400);

// ── §D first: it establishes the baseline contract the others build on ──────
check('§D the rename input opens from the sheet action', await openRename(S1), true);
await typeName('ALPHA');
await page.evaluate(() => document.querySelector('.tab-rename-input')
    .dispatchEvent(new KeyboardEvent('keydown', { key: 'Enter', bubbles: true })));
await page.waitForTimeout(200);
let s = await state(S1);
check('§D Enter commits the name', s.displayName, 'ALPHA');
check('§D and closes the input', s.inputOpen, false);

check('§D the rename input reopens after a commit', await openRename(S1), true);
await typeName('THROWN AWAY');
await page.evaluate(() => document.querySelector('.tab-rename-input')
    .dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true })));
await page.waitForTimeout(200);
check('§D Escape keeps the previous name', (await state(S1)).displayName, 'ALPHA');

/*
 * §B THE APP TAKING FOCUS IS NOT A DECISION. terminal.focus() moves focus to
 * xterm's hidden textarea; the old handler read that blur as "done" and
 * committed whatever was typed so far.
 */
check('§B the rename input reopens', await openRename(S1), true);
await typeName('HALF TYP');
await page.evaluate((sid) => {
    const keys = TerminalManager.sessionTerminals[sid] || [];
    const term = TerminalManager.terminals[keys[0]];
    term.focus();
}, S1);
await page.waitForTimeout(300);
s = await state(S1);
check('§B the terminal taking focus does not commit', s.displayName, 'ALPHA');
check('§B and the input stays open', s.inputOpen, true);
const backOnInput = await page.evaluate(() => document.activeElement
    && document.activeElement.classList.contains('tab-rename-input'));
check('§B focus is handed back to the input', backOnInput, true);

// ── §C a person clicking elsewhere still commits ────────────────────────────
await typeName('BETA');
await page.evaluate(() => {
    const target = document.getElementById('newConnectionBtn')
        || document.querySelector('header button');
    target.focus();
});
await page.waitForTimeout(300);
s = await state(S1);
check('§C focus to a control the person clicked commits', s.displayName, 'BETA');
check('§C and closes the input', s.inputOpen, false);

/*
 * §A A NAME BELONGS TO ITS SESSION. S2 is a different session on the SAME
 * host/port/user -- the case the owner hit with three panes on one server.
 */
await fire('ssh_session_restored', snapshot(S2));
await page.waitForTimeout(400);
const s2 = await state(S2);
check('§A a new session on the same endpoint has no name', s2.displayName, null);
check('§A and nothing is stored under host:port:user',
    Object.keys(s2.stored).filter(k => k.includes('h1:22:root')), []);
check('§A while the renamed session keeps its own name',
    (await state(S1)).displayName, 'BETA');

/*
 * §E THE CHIP IS REPAINTED UNDER THE BOX. Real keys, because what is lost is
 * the keys typed after the repaint.
 */
const openEdit = async () => {
    await openRename(S1);
    await page.keyboard.press('Control+A');
};
const boxState = () => page.evaluate(() => ({
    value: document.querySelector('.tab-rename-input')?.value ?? null,
    focused: !!document.activeElement?.classList.contains('tab-rename-input'),
    saved: window.__emits.filter(e => e.ev === 'save_session_name').map(e => e.payload.display_name),
}));
const repaints = [
    ['a latency reply', () => fire('session_latency', { session_id: S1, latency_ms: 34 })],
    ['the session dropping', () => fire('ssh_disconnected', { session_id: S1, reason: 'x' })],
    ['a language change', () => page.evaluate(() => i18n.setLanguage('en'))],
];
for (const [what, repaint] of repaints) {
    await openEdit();
    await page.evaluate(() => { window.__emits.length = 0; });
    await page.keyboard.type('prod-da');
    await repaint();
    await page.waitForTimeout(80);
    await page.keyboard.type('tabase');
    check(`§E ${what} leaves the box, the keys and the name alone`, await boxState(),
        { value: 'prod-database', focused: true, saved: [] });
    await page.keyboard.press('Escape');
}
await openEdit();
await page.keyboard.type('prod-database');
await page.keyboard.press('Enter');
check('§E Enter then saves the whole name', (await boxState()).saved.slice(-1), ['prod-database']);
check('§E and the chip shows it', await page.evaluate(s =>
    document.querySelector(`#tab-${s} strong`).textContent, S1), 'prod-database');
await fire('ssh_session_restored', snapshot(S1));
const inTerminal = () => page.evaluate(() =>
    !!document.activeElement?.classList.contains('xterm-helper-textarea'));
await openEdit();
await page.keyboard.press('Enter');
check('§D after Enter the keyboard is the terminal\'s again', await inTerminal(), true);
await openEdit();
await page.keyboard.press('Escape');
check('§D and after Escape', await inTerminal(), true);

// ── §F idle repaints ────────────────────────────────────────────────────────
const writes = await page.evaluate(async (s) => {
    SessionManager.updateSessionStatus(s, 'connected');
    SessionManager.applySessionLatency(s, 34);
    let count = 0;
    const watcher = new MutationObserver(list => { count += list.length; });
    watcher.observe(document.querySelector(`#tab-${s} .tab-label`),
        { childList: true, subtree: true, characterData: true });
    for (let i = 0; i < 5; i++) SessionManager.applySessionLatency(s, 34);
    await new Promise(r => setTimeout(r, 0));
    const same = count;
    SessionManager.applySessionLatency(s, 35);
    await new Promise(r => setTimeout(r, 0));
    watcher.disconnect();
    return { same, changed: count > same,
             text: document.querySelector(`#tab-${s} small`).textContent };
}, S1);
check('§F the same figure again writes nothing; a new one is shown', writes,
    { same: 0, changed: true, text: 'root · 35 ms' });

// ── §G everywhere the name is shown ─────────────────────────────────────────
const shown = (id) => page.evaluate((s) => ({
    chip: document.querySelector(`#tab-${s} strong`).textContent,
    pane: document.querySelector(`.terminal-pane[data-pane-index="${
        SessionManager.paneAssignments.indexOf(s)}"] .pane-name`)?.textContent ?? null,
}), id);
await page.evaluate(([a, b]) => SessionManager.applyPaneAssignments(2, [a, b], 'default'), [S1, S2]);
await openEdit();
await page.keyboard.type('gamma');
await page.keyboard.press('Enter');
check('§G the pane label follows the chip', await shown(S1), { chip: 'gamma', pane: 'gamma' });
await fire('session_renamed', { session_id: S2, display_name: 'from-the-phone' });
check('§G another device\'s rename is shown here', await shown(S2),
    { chip: 'from-the-phone', pane: 'from-the-phone' });
await fire('session_renamed', { session_id: S2, display_name: null });
check('§G and so is a name taken away', await shown(S2), { chip: 'h1', pane: 'root@h1' });
await fire('ssh_session_restored', { ...snapshot(S2), display_name: 'renamed-while-offline' });
check('§G a snapshot after a dropped connection brings the current name', await shown(S2),
    { chip: 'renamed-while-offline', pane: 'renamed-while-offline' });
const refused = await page.evaluate((s) => {
    SessionManager.saveSessionDisplayName(s, 'refused');
    const before = SessionManager.sessions[s].displayName;
    window.__emits.filter(e => e.ev === 'save_session_name').pop()
        .ack({ success: false, error: 'no' });
    return { before, after: SessionManager.sessions[s].displayName,
             said: [...document.querySelectorAll('.notification')].length > 0 };
}, S1);
check('§G a refused name is taken back, and said', refused,
    { before: 'refused', after: 'gamma', said: true });

check('§Z no page errors', pageErrors, []);

await browser.close();
server.close();
console.log(`\ntab_rename: ${pass} passed, ${fail} failed`);
process.exit(fail === 0 ? 0 : 1);
