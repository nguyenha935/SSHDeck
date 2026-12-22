#!/usr/bin/env node
/*
 * The COMPOSER AS A MIRROR of the terminal's input line (owner decision
 *; Phase 2 of the tmux-views rewrite). Replaces
 * hybrid_composer_input.mjs, whose model (classifier, immutable streamed
 * prefix, taint, local-only paste) the owner retired.
 *
 * The contract: whatever is in the box is on the active session's line, and
 * every settled edit is turned into the bytes that make that true -- one DEL
 * per grapheme cluster for what changed, then the new tail. Nothing streams
 * DURING an IME composition; the settled syllable streams at compositionend.
 * A newline in the box goes to the line as a bracketed paste where the program
 * takes one and waits for Send where it does not; Send is the CR. Backspace on
 * an empty box is a raw DEL. Broadcast makes the box a local draft for Send-all.
 *
 * Real browser, production template and JS; only the socket is a recorder.
 * Typing goes through page.keyboard so the events are trusted; the IME is
 * driven with CDP Input.imeSetComposition, which makes Chromium raise real
 * composition events with isComposing set.
 *
 * Sections:
 *   §1  typing streams the typed characters, one edit at a time
 *   §2  an edit in the middle: DELs back to the common prefix, then the tail
 *   §3  Backspace on an empty box is one raw DEL
 *   §4  Enter is a pasted newline; Send is CR, clears the box and the mirror
 *   §5  Telex: zero bytes while composing, the settled syllable once, one DEL
 *       erases one cluster
 *   §6  paste and a whole-selection replacement are just edits; several lines
 *       never run before Send; nothing is cut short; a file name keeps its bytes
 *   §7  a Command Library insert (synthetic input event) streams
 *   §8  per-session boxes across a switch; bytes never cross
 *   §9  Broadcast: local draft, Send-all through sendAll, a bracketed paste
 *       for a multi-line draft, refused while the mirror is non-empty
 *   §10 reverse sync: an empty box on bind asks for the line and adopts the
 *       text after the prompt, and the next edit diffs against it; a line
 *       wrapped, completed, or run from another device is read right
 *   §11 a session that cannot be written to gets no bytes and Send refuses
 *   §12 the keypad's Ctrl, then the box, then a letter: ^U and ^C clear the
 *       line and the box together
 *   §13 a hardware keyboard: Ctrl+letter, Esc, Tab and arrows reach the terminal
 *   §14 a Send lost with its connection comes back into the box
 *   §15 a Send during a composition that never ends still goes out, once
 *   §Z  zero page errors
 *
 * Run: node tests/browser/composer_diff_mirror.mjs   (from source/)
 */
import { chromium } from 'playwright';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(import.meta.dirname, '../..');
let pass = 0, fail = 0;
function check(label, actual, expected) {
    const a = JSON.stringify(actual), b = JSON.stringify(expected);
    if (a === b) { pass++; console.log(`PASS  ${label}`); }
    else { fail++; console.log(`FAIL  ${label}\n        expected ${b}\n        actual   ${a}`); }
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

const STUBS = `
    const noop = () => {};
    window.__emits = [];
    window.__handlers = {};
    const record = (ev, fn) => {
        (window.__handlers[ev] = window.__handlers[ev] || []).push(fn);
    };
    window.socket = {
        connected: true, on: record, off: noop, once: record, io: { on: noop },
        emit: (ev, payload) => { window.__emits.push({ ev, payload }); },
    };
    window.io = () => window.socket;
    window.__server = (ev, payload) => {
        for (const fn of (window.__handlers[ev] || [])) fn(payload);
    };
    window.__notes = [];
    window.ModalManager = {
        open: (m) => m && m.classList.add('show'),
        close: (m) => m && m.classList.remove('show'),
    };
    window.clearConnectionProfileState = noop;
    window.JumpHostManager = { getById: () => null, updatePasswordVisibility: noop };
`;

async function newPage() {
    const ctx = await browser.newContext({
        viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true,
        permissions: ['clipboard-read', 'clipboard-write'],
    });
    const page = await ctx.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    page.on('console', m => {
        if (m.type() !== 'error') return;
        if (/Failed to load resource/i.test(m.text())) return;
        errors.push(`console: ${m.text()}`);
    });
    await page.route('**/socket.io.min.js*', r =>
        r.fulfill({ status: 200, contentType: 'text/javascript', body: '' }));
    await page.addInitScript(STUBS);
    await page.goto(base, { waitUntil: 'load' });
    await page.addStyleTag({
        content: '*,*::before,*::after{animation:none!important;transition:none!important}',
    });
    await page.evaluate(() => {
        document.getElementById('sessionBar')?.classList.remove('hidden');
        window.__emits = [];
        const realNote = window.showNotification;
        window.showNotification = (msg, kind, duration) => {
            window.__notes.push({ msg, kind });
            return realNote?.(msg, kind, duration);
        };
        window.socket.emit = (ev, payload, ack) => {
            window.__emits.push({ ev, payload });
            if (typeof ack !== 'function') return;
            if (ev === 'get_paste_mode') ack({ bracketed: window.__bracketed ?? null });
            else if (ev !== 'ssh_input') ack({ success: true });
            // The server's answer to more text than one event may carry. The CR
            // is an event of its own and is taken; the answers come in order.
            else if (window.__refuseText) setTimeout(ack, 0, { ok: payload.data === '\r' });
            else if (!window.__linkDead) ack({ ok: true });
        };
    });
    await page.waitForTimeout(50);
    return { ctx, page, errors };
}

async function seedSession(page, id, opts = {}) {
    await page.evaluate(({ id, opts }) => {
        SessionManager.sessions[id] = {
            id, session_id: id, host: opts.host || 'host.example', port: 22,
            username: 'sshdeck', authType: 'key', keyId: 'k1', jumpHostId: null,
            displayName: 'Prod DB',
            connected: opts.connected !== undefined ? opts.connected : true,
            isPersistentCandidate: opts.candidate === true,
            tmuxSessionName: opts.tmux ? `sshdeck_${id}` : null,
            terminalId: `term-${id}`, useTmux: !!opts.tmux, viaJump: null,
        };
        if (!document.getElementById(`tab-${id}`)) {
            SessionManager.createSessionTab(id, opts.host || 'host.example', 'sshdeck');
        }
    }, { id, opts });
}
// The app's own switch signal, as setActivePane raises it.
async function activate(page, id) {
    await page.evaluate((id) => {
        SessionManager.activeSessionId = id;
        document.dispatchEvent(new CustomEvent('sshdeck:active-session-changed',
            { detail: { sessionId: id } }));
    }, id);
    await page.waitForTimeout(40);
}
const inputs = page => page.evaluate(() => window.__emits
    .filter(e => e.ev === 'ssh_input')
    .map(e => ({ to: e.payload.session_id, data: e.payload.data })));
const emitsOf = (page, ev) => page.evaluate(
    e => window.__emits.filter(x => x.ev === e).map(x => x.payload), ev);
const clearEmits = page => page.evaluate(() => { window.__emits = []; });
const box = page => page.inputValue('#mobileInput');
async function focusComposer(page) {
    await page.click('#mobileInput');
    await page.waitForTimeout(30);
}
const DEL = '\x7f';
const NEWLINE = '\x1b[200~\r\x1b[201~';
const TAB = '\x1b[200~\t\x1b[201~';
const bracketed = (page, on) => page.evaluate(v => { window.__bracketed = v; }, on);
async function paste(page, text) {
    await page.evaluate(t => navigator.clipboard.writeText(t), text);
    await page.keyboard.press('Control+V');
    await page.waitForTimeout(80);
}
const sentBytes = async page => (await inputs(page)).map(i => i.data).join('');
// The session's real xterm, wired as the app wires it: the engine encodes keys
// and its output is what tells the composer that a key was answered.
const openTerminal = (page, id) => page.evaluate((id) => {
    const host = document.createElement('div');
    document.body.appendChild(host);
    const terminal = new Terminal({ cols: 60, rows: 6 });
    terminal.open(host);
    terminal.onData(data => window.emitTerminalInput(id, data));
    TerminalManager.terminals[id] = terminal;
}, id);
const output = (page, id, data) => page.evaluate(({ id, data }) => new Promise(
    done => TerminalManager.terminals[id].write(data, done)), { id, data });
const lineIs = (page, frame) => page.evaluate(
    f => window.__server('terminal_line_data', f), frame);

// ── §1 ───────────────────────────────────────────────────────────────────────
console.log('\n--- §1 typing streams the typed characters ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live');
    await activate(page, 'live');
    await focusComposer(page);
    await clearEmits(page);
    await page.keyboard.type('ls');
    await page.waitForTimeout(60);
    check('§1 each keystroke streamed once, in order', await inputs(page),
        [{ to: 'live', data: 'l' }, { to: 'live', data: 's' }]);
    check('§1 the box shows the line', await box(page), 'ls');
    check('§1 the mirror length follows',
        await page.evaluate(() => window.__composerMirrorLen()), 2);
    check('§1 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §2 ───────────────────────────────────────────────────────────────────────
console.log('\n--- §2 an edit in the middle ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live');
    await activate(page, 'live');
    await focusComposer(page);
    await page.keyboard.type('abc');
    await page.waitForTimeout(60);
    await clearEmits(page);
    await page.evaluate(() => {
        const el = document.getElementById('mobileInput');
        el.setSelectionRange(1, 1);
    });
    await page.keyboard.type('X');
    await page.waitForTimeout(60);
    check('§2 box', await box(page), 'aXbc');
    check('§2 bytes: DEL DEL then the new tail', await inputs(page),
        [{ to: 'live', data: `${DEL}${DEL}Xbc` }]);
    await clearEmits(page);
    // Deleting in the middle is the same rule.
    await page.keyboard.press('Backspace');
    await page.waitForTimeout(60);
    check('§2 box after a mid-line Backspace', await box(page), 'abc');
    check('§2 bytes: DEL x3 then "bc"', await inputs(page),
        [{ to: 'live', data: `${DEL}${DEL}${DEL}bc` }]);
    check('§2 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §3 ───────────────────────────────────────────────────────────────────────
console.log('\n--- §3 Backspace on an empty box ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live');
    await activate(page, 'live');
    await focusComposer(page);
    await clearEmits(page);
    await page.keyboard.press('Backspace');
    await page.keyboard.press('Backspace');
    await page.waitForTimeout(60);
    check('§3 one raw DEL per press', await inputs(page),
        [{ to: 'live', data: DEL }, { to: 'live', data: DEL }]);
    check('§3 the box stays empty', await box(page), '');
    check('§3 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §4 ───────────────────────────────────────────────────────────────────────
/*
 * RESTATED: this section pinned Enter as ESC+CR. Measured in bash 5.2 the
 * ESC+CR vanished while its removal still sent a DEL, which ate the last real
 * character; a bracketed paste of the newline is on the line in bash, codex and
 * Claude Code alike, and one DEL erases it.
 */
console.log('\n--- §4 Enter is a pasted newline; Send is CR ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live', { tmux: true });
    await activate(page, 'live');
    await bracketed(page, true);
    await focusComposer(page);
    await page.keyboard.type('one');
    await page.waitForTimeout(40);
    await clearEmits(page);
    await page.keyboard.press('Enter');
    await page.waitForTimeout(60);
    check('§4 Enter put a newline in the box', await box(page), 'one\n');
    check('§4 and a pasted newline on the line', await inputs(page),
        [{ to: 'live', data: NEWLINE }]);
    await clearEmits(page);
    await page.keyboard.press('Backspace');
    await page.waitForTimeout(40);
    check('§4 Backspace takes that newline off the line', await inputs(page),
        [{ to: 'live', data: DEL }]);
    await page.keyboard.press('Enter');
    await page.keyboard.type('two');
    await page.waitForTimeout(40);
    await clearEmits(page);
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(60);
    check('§4 Send is the bare CR', await inputs(page), [{ to: 'live', data: '\r' }]);
    check('§4 the box cleared', await box(page), '');
    check('§4 the mirror cleared',
        await page.evaluate(() => window.__composerMirrorLen()), 0);
    await clearEmits(page);
    await page.keyboard.type('w');
    await page.waitForTimeout(40);
    check('§4 the next line starts fresh', await inputs(page), [{ to: 'live', data: 'w' }]);
    await clearEmits(page);
    await page.keyboard.press('Control+Enter');
    await page.waitForTimeout(40);
    check('§4 Ctrl+Enter is Send', await inputs(page), [{ to: 'live', data: '\r' }]);

    // A tmux that cannot tell whether the program takes a bracketed paste: the
    // newline might be Enter there, so it waits in the box.
    await bracketed(page, null);
    await page.keyboard.type('echo abc');
    await page.waitForTimeout(40);
    await clearEmits(page);
    await page.keyboard.press('Enter');
    await page.keyboard.press('Backspace');
    await page.waitForTimeout(40);
    check('§4 cannot tell: Enter then Backspace leaves the line alone', await inputs(page), []);
    await page.keyboard.press('Enter');
    await page.keyboard.type('x');
    await page.waitForTimeout(40);
    check('§4 cannot tell: nothing after the newline leaves before Send',
        await inputs(page), []);
    check('§4 cannot tell: the program is asked once for the line',
        (await emitsOf(page, 'get_paste_mode')).length, 1);
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(60);
    check('§4 cannot tell: Send delivers the rest, then runs it', await inputs(page),
        [{ to: 'live', data: `${NEWLINE}x` }, { to: 'live', data: '\r' }]);
    check('§4 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §5 ───────────────────────────────────────────────────────────────────────
console.log('\n--- §5 Telex: nothing while composing, the syllable once ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live');
    await activate(page, 'live');
    await focusComposer(page);
    await clearEmits(page);
    const cdp = await ctx.newCDPSession(page);
    await cdp.send('Input.imeSetComposition', { text: 'ti', selectionStart: 2, selectionEnd: 2 });
    await page.waitForTimeout(30);
    await cdp.send('Input.imeSetComposition', { text: 'tiê', selectionStart: 3, selectionEnd: 3 });
    await page.waitForTimeout(30);
    check('§5 mid-composition: zero bytes', await inputs(page), []);
    await cdp.send('Input.insertText', { text: 'tiến' });
    await page.waitForTimeout(80);
    check('§5 the settled syllable streamed once, NFC', await inputs(page),
        [{ to: 'live', data: 'tiến'.normalize('NFC') }]);
    check('§5 box', await box(page), 'tiến');
    await clearEmits(page);
    await page.keyboard.press('Backspace');
    await page.waitForTimeout(60);
    check('§5 one Backspace erases one cluster: one DEL', await inputs(page),
        [{ to: 'live', data: DEL }]);
    check('§5 box after the Backspace', await box(page), 'tiế');
    check('§5 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §6 ───────────────────────────────────────────────────────────────────────
console.log('\n--- §6 paste and replacement are edits ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live');
    await activate(page, 'live');
    await focusComposer(page);
    await page.keyboard.type('ab');
    await page.waitForTimeout(40);
    await clearEmits(page);
    await page.evaluate(() => navigator.clipboard.writeText('CD'));
    await page.keyboard.press('Control+V');
    await page.waitForTimeout(80);
    check('§6 paste streamed as the appended tail', await inputs(page),
        [{ to: 'live', data: 'CD' }]);
    await clearEmits(page);
    // Select everything the way a long-press "Select all" does, then type
    // over it: the browser replaces the selection in one input event.
    await page.evaluate(() => document.getElementById('mobileInput').select());
    await page.keyboard.insertText('zz');
    await page.waitForTimeout(60);
    check('§6 replacing the selection: DEL x4 then "zz"', await inputs(page),
        [{ to: 'live', data: `${DEL}${DEL}${DEL}${DEL}zz` }]);
    check('§6 box', await box(page), 'zz');

    // Several lines, and a tab: characters of the text, never keys.
    await page.click('#mobileSendBtn');
    await seedSession(page, 'tm', { tmux: true });
    await activate(page, 'tm');
    await focusComposer(page);
    const script = 'echo one\necho "a\tb"\necho three';
    await bracketed(page, false);
    await clearEmits(page);
    await paste(page, script);
    check('§6 lines pasted at a program without bracketed paste wait for Send',
        await sentBytes(page), 'echo one');
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(40);
    check('§6 and Send delivers every line, in order, then one CR',
        await sentBytes(page), 'echo one\recho "a\tb"\recho three\r');
    await bracketed(page, true);
    await clearEmits(page);
    await paste(page, script);
    check('§6 a program with bracketed paste gets them at once, nothing run',
        await sentBytes(page), `echo one${NEWLINE}echo "a${TAB}b"${NEWLINE}echo three`);
    await clearEmits(page);
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(40);
    check('§6 and Send is the CR alone', await sentBytes(page), '\r');

    // The box used to stop at 4096 characters without a word.
    await clearEmits(page);
    const long = `echo ${'x'.repeat(6000)} | wc -c`;
    await paste(page, long);
    check('§6 a long paste arrives whole', (await sentBytes(page)) === long, true);
    await page.click('#mobileSendBtn');

    // A file name from a Mac is decomposed on the disk; typed text is composed.
    const name = 'tie\u0302\u0301ng.txt';
    await focusComposer(page);
    await page.keyboard.type('cat ');
    await clearEmits(page);
    await paste(page, name);
    check('§6 a pasted name keeps its bytes', await sentBytes(page), name);
    await clearEmits(page);
    await page.keyboard.type(' ');
    await page.waitForTimeout(40);
    check('§6 and typing on does not rewrite it', await sentBytes(page), ' ');
    check('§6 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §7 ───────────────────────────────────────────────────────────────────────
console.log('\n--- §7 a Command Library insert streams ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live');
    await activate(page, 'live');
    await clearEmits(page);
    await page.evaluate(() => {
        const el = document.getElementById('mobileInput');
        el.value = 'docker ps';
        el.dispatchEvent(new Event('input', { bubbles: true }));
    });
    await page.waitForTimeout(60);
    check('§7 the inserted text is on the line', await inputs(page),
        [{ to: 'live', data: 'docker ps' }]);
    check('§7 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §8 ───────────────────────────────────────────────────────────────────────
console.log('\n--- §8 per-session boxes across a switch ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'A');
    await seedSession(page, 'B');
    await activate(page, 'A');
    await focusComposer(page);
    await page.keyboard.type('for-a');
    await page.waitForTimeout(40);
    await activate(page, 'B');
    check('§8 B starts empty', await box(page), '');
    await clearEmits(page);
    await focusComposer(page);
    await page.keyboard.type('b1');
    await page.waitForTimeout(40);
    check('§8 B typing goes to B only',
        (await inputs(page)).every(i => i.to === 'B'), true);
    await activate(page, 'A');
    check("§8 back on A the box shows A's line", await box(page), 'for-a');
    await clearEmits(page);
    await focusComposer(page);
    await page.keyboard.press('End');
    await page.keyboard.type('!');
    await page.waitForTimeout(40);
    check('§8 the diff continues against A\'s mirror', await inputs(page),
        [{ to: 'A', data: '!' }]);
    check('§8 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §9 ───────────────────────────────────────────────────────────────────────
console.log('\n--- §9 Broadcast ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'A');
    await seedSession(page, 'B');
    await activate(page, 'A');
    await focusComposer(page);
    await page.keyboard.type('x');
    await page.waitForTimeout(40);
    await clearEmits(page);
    // Opening Broadcast with text in the box RETRACTS what the mirror put on
    // the active session's line -- the box is a local draft from here, and
    // that session must not receive the same text twice.
    await page.evaluate(() => {
        BroadcastInput.show();
        document.dispatchEvent(new CustomEvent('sshdeck:broadcast-changed',
            { detail: { active: true, count: 2, total: 2, allMode: true } }));
    });
    await page.waitForTimeout(60);
    check('§9 Broadcast opens', await page.evaluate(() => BroadcastInput.open === true), true);
    check('§9 and the mirror is retracted', await inputs(page), [{ to: 'A', data: DEL }]);
    check('§9 the box keeps the text', await box(page), 'x');
    await page.evaluate(() => {
        const el = document.getElementById('mobileInput');
        el.value = ''; el.dispatchEvent(new Event('input', { bubbles: true }));
    });

    /*
     * THE FAN-OUT IS NOT A COMPOSER PATH: "Bật Broadcast
     * thì ấn gửi là gửi thẳng lệnh chạy luôn, bỏ qua ô nhập của terminal
     * luôn." So this is measured through the REAL BroadcastInput.sendAll, not
     * a stub: Send puts the whole text plus the run CR on EVERY selected
     * session at once, and the composer's own diff never touches the line.
     */
    await clearEmits(page);
    await focusComposer(page);
    await page.keyboard.type('uptime');
    await page.waitForTimeout(60);
    check('§9 typing under Broadcast streams nothing', await inputs(page), []);
    check('§9 the box holds the draft', await box(page), 'uptime');
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(60);
    check('§9 Send runs the command on every selected session, once each',
        await inputs(page),
        [{ to: 'A', data: 'uptime\r' }, { to: 'B', data: 'uptime\r' }]);
    check('§9 the box cleared', await box(page), '');

    // A multi-line draft travels as ONE bracketed paste, so the shell runs its
    // lines in order rather than treating the newlines as edits.
    await clearEmits(page);
    await focusComposer(page);
    await page.keyboard.type('up');
    await page.keyboard.press('Enter');
    await page.keyboard.type('down');
    await page.waitForTimeout(60);
    check('§9 a multi-line draft still streams nothing', await inputs(page), []);
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(60);
    check('§9 Send-all: one bracketed paste per session, with the run CR',
        await inputs(page), [
            { to: 'A', data: '\x1b[200~up\rdown\x1b[201~\r' },
            { to: 'B', data: '\x1b[200~up\rdown\x1b[201~\r' },
        ]);

    await focusComposer(page);
    await page.keyboard.type('kept');
    await page.waitForTimeout(40);
    await page.evaluate(() => {
        BroadcastInput.hide ? BroadcastInput.hide() : (BroadcastInput.open = false);
        document.dispatchEvent(new CustomEvent('sshdeck:broadcast-changed',
            { detail: { active: false, count: 0, total: 2, allMode: true } }));
    });
    await page.waitForTimeout(40);
    check('§9 Broadcast off keeps the box', await box(page), 'kept');
    await clearEmits(page);
    await page.keyboard.type('!');
    await page.waitForTimeout(60);
    check('§9 the next edit streams the whole box to the active session',
        await inputs(page), [{ to: 'A', data: 'kept!' }]);
    check('§9 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §10 ──────────────────────────────────────────────────────────────────────
console.log('\n--- §10 reverse sync ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'T', { tmux: true });
    await clearEmits(page);
    await activate(page, 'T');
    check('§10 an empty box on bind asks for the line',
        await emitsOf(page, 'get_terminal_line'), [{ session_id: 'T' }]);
    await page.evaluate(() => window.__server('terminal_line_data', {
        session_id: 'T', line: 'root@tiny-server:~# echo tiến', cursor_x: 29, cursor_y: 3,
    }));
    await page.waitForTimeout(40);
    check('§10 the text after the prompt is adopted', await box(page), 'echo tiến');
    check('§10 and is the mirror',
        await page.evaluate(() => window.__composerMirrorLen()), 9);
    await clearEmits(page);
    await focusComposer(page);
    await page.keyboard.press('End');
    await page.keyboard.press('Backspace');
    await page.waitForTimeout(60);
    check('§10 the next edit diffs against the adopted line', await inputs(page),
        [{ to: 'T', data: DEL }]);
    check('§10 box', await box(page), 'echo tiế');
    // A line the server cannot read leaves the box alone.
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(40);
    await clearEmits(page);
    await page.evaluate(() => window.__server('terminal_line_unavailable',
        { session_id: 'T', reason: 'alternate screen' }));
    check('§10 unavailable: the box stays empty', await box(page), '');

    const reread = () => page.evaluate(() => window.dispatchEvent(new Event('pageshow')));
    const cleared = async () => {
        await page.evaluate(() => {
            const el = document.getElementById('mobileInput');
            el.value = ''; el.dispatchEvent(new Event('input', { bubbles: true }));
        });
        await page.waitForTimeout(20);
    };
    // A line the pane wrapped arrives joined, with the cursor's column in its
    // last row: 72 cells over a 53-column pane, cursor at 19.
    const wrapped = 'echo aaaaaaaaaa bbbbbbbbbb cccccccccc dddddddddd eeeeeeeeee';
    await reread();
    await lineIs(page, { session_id: 'T', line: `deck@host:~$ ${wrapped}`,
        cursor_x: 19, cursor_y: 1, pane_width: 53 });
    check('§10 a wrapped line comes back whole', await box(page), wrapped);
    await cleared();

    // Output is not a typed line.
    await reread();
    await lineIs(page, { session_id: 'T', line: 'file.iso  45%  512MB   00:45 ETA',
        cursor_x: 32, cursor_y: 3, pane_width: 53 });
    check('§10 a percentage is not a prompt', await box(page), '');

    // The keypad's Tab completes on the remote side: the box follows, so
    // clearing it afterwards erases the line that is really there.
    await openTerminal(page, 'T');
    await focusComposer(page);
    await page.keyboard.type('ls /tmp/proj');
    const keypad = async (selector) => {
        await page.click('#mobileKeypadBtn');
        await page.click(`#mobileKeypad ${selector}`);
    };
    await keypad('[data-key="Tab"]');
    await page.waitForTimeout(40);
    await clearEmits(page);
    await output(page, 'T', 'ects-long/');
    await page.waitForTimeout(250);
    check('§10 the answer to Tab makes it read the line',
        (await emitsOf(page, 'get_terminal_line')).length, 1);
    await lineIs(page, { session_id: 'T', line: '$ ls /tmp/projects-long/',
        cursor_x: 24, cursor_y: 3, pane_width: 53 });
    check('§10 and the box follows the completion', await box(page), 'ls /tmp/projects-long/');
    await focusComposer(page);
    await page.evaluate(() => document.getElementById('mobileInput').select());
    await clearEmits(page);
    await page.keyboard.insertText('pwd');
    await page.waitForTimeout(40);
    check('§10 replacing it erases the whole completed line', await sentBytes(page),
        `${DEL.repeat(22)}pwd`);

    // An answer older than the last keystroke is not adopted.
    await reread();
    await page.keyboard.type('!');
    await lineIs(page, { session_id: 'T', line: '$ pwd', cursor_x: 5, cursor_y: 3, pane_width: 53 });
    check('§10 a stale answer changes nothing', await box(page), 'pwd!');
    await clearEmits(page);
    await page.waitForTimeout(400);
    check('§10 and the line is read again',
        (await emitsOf(page, 'get_terminal_line')).length, 1);

    // Another device pressed Enter: the line is empty now, the box keeps its
    // text, and the next edit puts all of it on the line.
    await lineIs(page, { session_id: 'T', line: '$ ', cursor_x: 2, cursor_y: 3, pane_width: 53 });
    check('§10 a line run elsewhere leaves the box alone', await box(page), 'pwd!');
    await clearEmits(page);
    await page.keyboard.type('?');
    await page.waitForTimeout(40);
    check('§10 and the next edit streams the whole box', await sentBytes(page), 'pwd!?');

    // A reconnect without tmux is a new shell with an empty line, whether the
    // server used the key itself or the password was typed into the form.
    for (const [id, event] of [['N', 'ssh_reconnected'], ['P', 'ssh_connected']]) {
        await seedSession(page, id);
        await activate(page, id);
        await focusComposer(page);
        await page.keyboard.type('echo pending');
        await page.evaluate(([session_id, name]) => window.__server(name, {
            session_id, use_tmux: false, host: 'host.example', port: 22, username: 'sshdeck',
        }), [id, event]);
        await activate(page, id);
        await clearEmits(page);
        await page.click('#mobileSendBtn');
        await page.waitForTimeout(40);
        check(`§10 without tmux, Send after ${event} sends the whole box`,
            await sentBytes(page), 'echo pending\r');
    }
    // The session that ssh_connected brings back has no terminal on this page.
    check('§10 no errors', errors.filter(e => !e.includes('not found: term-P')).join(' | '), '');
    await ctx.close();
}

// ── §11 ──────────────────────────────────────────────────────────────────────
console.log('\n--- §11 a session that cannot be written to ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'dead', { connected: false, candidate: true });
    await activate(page, 'dead');
    await focusComposer(page);
    await clearEmits(page);
    await page.keyboard.type('abc');
    await page.keyboard.press('Backspace');
    await page.waitForTimeout(60);
    check('§11 no bytes for a candidate', await inputs(page), []);
    check('§11 the box keeps the local draft', await box(page), 'ab');
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(40);
    check('§11 Send refuses', await inputs(page), []);
    check('§11 and says so',
        await page.evaluate(() => window.__notes.some(n => n.kind === 'warning')), true);
    check('§11 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §12 ──────────────────────────────────────────────────────────────────────
/*
 * RESTATED with real taps: a synthetic beforeinput used to arm Ctrl and send ^U
 * without the box ever taking focus, which hid that the tap on the box disarmed
 * it -- no person could send a control byte from a phone.
 */
console.log('\n--- §12 the keypad\'s Ctrl, then a letter ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live');
    await activate(page, 'live');
    const armed = () => page.evaluate(() => {
        const btn = document.getElementById('mobileKeypadBtn');
        return [btn.classList.contains('is-armed'), btn.innerText.trim(),
            document.getElementById('mobileKeypad').classList.contains('mobile-open')];
    });
    const arm = async (name) => {
        await page.tap('#mobileKeypadBtn');
        await page.tap('.keypad-key[data-keypad-page="2"]');
        await page.waitForTimeout(60);
        await page.tap(`.keypad-key[data-keypad-modifier="${name}"]`);
        await page.tap('#mobileInput');
        await page.waitForTimeout(40);
    };
    for (const [letter, byte] of [['c', '\x03'], ['u', '\x15']]) {
        await page.tap('#mobileInput');
        await page.keyboard.type('half a line');
        await arm('ctrl');
        check(`§12 ^${letter}: tapping the box closes the keypad and keeps Ctrl, in sight`,
            await armed(), [true, 'Ctrl', false]);
        await clearEmits(page);
        await page.keyboard.type(letter);
        await page.waitForTimeout(40);
        check(`§12 ^${letter} on the wire`, await inputs(page), [{ to: 'live', data: byte }]);
        check(`§12 ^${letter}: the box emptied with the line`, await box(page), '');
        check(`§12 ^${letter}: the mirror emptied`,
            await page.evaluate(() => window.__composerMirrorLen()), 0);
        check(`§12 ^${letter}: Ctrl is spent`, await armed(), [false, '', false]);
    }
    // A keyboard that composes every letter (Telex on Android, Windows).
    await page.keyboard.type('ab');
    await arm('ctrl');
    await clearEmits(page);
    const cdp = await ctx.newCDPSession(page);
    await cdp.send('Input.imeSetComposition', { text: 'd', selectionStart: 1, selectionEnd: 1 });
    await page.waitForTimeout(60);
    check('§12 a composed letter is the key too', await inputs(page),
        [{ to: 'live', data: '\x04' }]);
    check('§12 and is not typed', await box(page), 'ab');
    await clearEmits(page);
    await cdp.send('Input.imeSetComposition', { text: 'vie', selectionStart: 3, selectionEnd: 3 });
    await cdp.send('Input.insertText', { text: 'việ' });
    await page.waitForTimeout(60);
    check('§12 the next syllable composes as ever', await inputs(page),
        [{ to: 'live', data: 'việ' }]);
    // Leaving the box ends it: no later letter becomes a control byte.
    await arm('alt');
    check('§12 Alt shows as Alt', (await armed())[1], 'Alt');
    await page.evaluate(() => document.getElementById('mobileInput').blur());
    check('§12 leaving the box disarms', await armed(), [false, '', false]);
    check('§12 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §13 ──────────────────────────────────────────────────────────────────────
console.log('\n--- §13 a hardware keyboard on a touch shell ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live');
    await openTerminal(page, 'live');
    await activate(page, 'live');
    await focusComposer(page);
    const press = async (key) => {
        await clearEmits(page);
        await page.keyboard.press(key);
        await page.waitForTimeout(40);
        return sentBytes(page);
    };
    check('§13 Up on an empty box is history', await press('ArrowUp'), '\x1b[A');
    check('§13 Down too', await press('ArrowDown'), '\x1b[B');
    await page.keyboard.type('ls');
    check('§13 Up in a box with text stays in the box', await press('ArrowUp'), '');
    check('§13 Esc', await press('Escape'), '\x1b');
    check('§13 Tab', await press('Tab'), '\t');
    check('§13 Shift+Tab', await press('Shift+Tab'), '\x1b[Z');
    check('§13 and Tab keeps the focus in the box',
        await page.evaluate(() => document.activeElement.id), 'mobileInput');
    check('§13 Ctrl+R', await press('Control+r'), '\x12');
    check('§13 Ctrl+A stays with the box', await press('Control+a'), '');
    check('§13 Ctrl+C with a selection copies', await press('Control+c'), '');
    await page.keyboard.press('End');
    check('§13 Ctrl+C without one interrupts', await press('Control+c'), '\x03');
    check('§13 and clears the box', await box(page), '');
    await page.evaluate(() => { BroadcastInput.show(); });
    check('§13 Broadcast takes none of them', await press('Control+c'), '');
    check('§13 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §14 ──────────────────────────────────────────────────────────────────────
console.log('\n--- §14 a Send lost with its connection ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'T', { tmux: true });
    await activate(page, 'T');
    const dead = (on) => page.evaluate(v => { window.__linkDead = v; }, on);
    const drop = () => page.evaluate(() => {
        window.__notes = [];
        window.__server('disconnect', 'ping timeout');
        window.__linkDead = false;
        window.__server('connect');
    });
    const warned = () => page.evaluate(() => window.__notes.filter(n => n.kind === 'warning').length);
    await focusComposer(page);
    await page.keyboard.type('echo A');
    await page.click('#mobileSendBtn');
    await drop();
    check('§14 an acknowledged Send does not come back', [await box(page), await warned()], ['', 0]);

    await page.keyboard.type('echo ');
    await page.waitForTimeout(40);
    await dead(true);
    await page.keyboard.type('B');
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(40);
    check('§14 Send empties the box', await box(page), '');
    await clearEmits(page);
    await drop();
    check('§14 the connection died first: the text is back', await box(page), 'echo B');
    check('§14 with one word about it', await warned(), 1);
    check('§14 and nothing went out by itself', await inputs(page), []);
    check('§14 the line is read again',
        (await emitsOf(page, 'get_terminal_line')).length, 1);
    await lineIs(page, { session_id: 'T', line: '$ echo ', cursor_x: 7, cursor_y: 3, pane_width: 53 });
    check('§14 the box keeps the text', await box(page), 'echo B');
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(40);
    check('§14 Send adds only what the line lacks', await sentBytes(page), 'B\r');

    // Refused by the server: the text is not on the line, so it is not gone.
    await clearEmits(page);
    await page.evaluate(() => { window.__notes = []; window.__refuseText = true; });
    await page.keyboard.insertText('too much');
    await page.waitForTimeout(40);
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(60);
    check('§14 a Send the server refused comes back', [await box(page), await warned()], ['too much', 1]);
    await page.evaluate(() => { window.__refuseText = false; });
    await clearEmits(page);
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(40);
    check('§14 and is sent whole the next time', await sentBytes(page), 'too much\r');

    // The same while Broadcast owns the box.
    await seedSession(page, 'U');
    await page.evaluate(() => { BroadcastInput.show(); });
    await focusComposer(page);
    await page.keyboard.type('uptime');
    await dead(true);
    await page.click('#mobileSendBtn');
    await page.waitForTimeout(40);
    check('§14 Broadcast: the box empties', await box(page), '');
    await drop();
    check('§14 Broadcast: the text is back', await box(page), 'uptime');
    check('§14 no errors', errors.join(' | '), '');
    await ctx.close();
}

// ── §15 ──────────────────────────────────────────────────────────────────────
/*
 * Send keeps the focus in the box, so an Android keyboard that is composing goes
 * on composing after the tap: no blur and no compositionend ever came, and Send
 * did nothing however often it was tapped.
 */
console.log('\n--- §15 Send during a composition that never ends ---');
{
    const { ctx, page, errors } = await newPage();
    await seedSession(page, 'live');
    await activate(page, 'live');
    await focusComposer(page);
    await clearEmits(page);
    const cdp = await ctx.newCDPSession(page);
    const compose = (text) => cdp.send('Input.imeSetComposition',
        { text, selectionStart: text.length, selectionEnd: text.length });
    await compose('pwd');
    await page.tap('#mobileSendBtn');
    await page.waitForTimeout(30);
    check('§15 a compositionend may still come: nothing yet', await inputs(page), []);
    await page.waitForTimeout(400);
    check('§15 one tap sends the word and runs it, once', await sentBytes(page), 'pwd\r');
    check('§15 the box emptied and kept the focus',
        [await box(page), await page.evaluate(() => document.activeElement.id)],
        ['', 'mobileInput']);
    await clearEmits(page);
    await compose('vie');
    await cdp.send('Input.insertText', { text: 'việt' });
    await page.waitForTimeout(60);
    check('§15 the next word composes clean', await sentBytes(page), 'việt');
    // The ordinary order: the compositionend that follows the tap fulfils it.
    await compose('ls');
    await clearEmits(page);
    await page.tap('#mobileSendBtn');
    await cdp.send('Input.insertText', { text: 'ls' });
    await page.waitForTimeout(400);
    check('§15 a compositionend after the tap is one Send, not two',
        await sentBytes(page), 'ls\r');
    check('§15 no errors', errors.join(' | '), '');
    await ctx.close();
}

await browser.close();
server.close();
console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail === 0 ? 0 : 1);
