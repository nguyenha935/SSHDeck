#!/usr/bin/env node
/*
 * A LONG PRESS ON A PHONE COPIES THE WORD UNDER THE FINGER.
 *
 * It used to select the one cell it landed on, and lifting the finger put that
 * single letter over whatever the clipboard held. Real page, real xterm, touch
 * through CDP so the gesture is trusted.
 *
 *   §1 a held word, lifted without moving, is what the clipboard gets: a path,
 *      a Vietnamese word, a word the row wrapped
 *   §2 dragging extends from the whole word, in both directions
 *   §3 a double-width character counts from either half of it
 *   §4 a blank cell copies nothing, and a short tap never touches the clipboard
 *   §5 output that arrives under the finger waits: the pressed line is the
 *      copied line, and nothing of the output is lost
 *   §Z no page errors
 *
 * Run: node tests/browser/touch_selection.mjs
 */
import { chromium } from 'playwright';
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';

const ROOT = path.resolve(import.meta.dirname, '../..');
const MIME = {
    '.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8',
    '.js': 'text/javascript; charset=utf-8', '.json': 'application/json',
    '.png': 'image/png', '.svg': 'image/svg+xml', '.ico': 'image/x-icon',
    '.woff2': 'font/woff2',
};

function renderTemplate(rel, theme = 'glass') {
    let html = fs.readFileSync(path.join(ROOT, rel), 'utf8');
    html = html.replace(
        /\{\{\s*url_for\('static',\s*filename='([^']+)'\)\s*\}\}/g, '/static/$1');
    html = html.replace(/\{\{\s*url_for\('([a-z_.]+)'\)\s*\}\}/g, '/$1');
    html = html.replace(/\{\{\s*theme(\s*\|\s*default\([^)]*\))?\s*\}\}/g, theme);
    html = html.replace(/\{\{\s*csrf_token\(\)\s*\}\}/g, 'test-csrf-token');
    html = html.replace(/\{\{\s*current_user\.username\s*\}\}/g, 'deck');
    html = html.replace(/\{\{\s*username\s*\}\}/g, 'deck');
    html = html.replace(/\{\{\s*url_prefix\s*\}\}/g, '');
    html = html.replace(/\{%[^%]*%\}/g, '');
    html = html.replace(/\{\{[^{}]*\|\s*tojson\s*\}\}/g, '[]');
    return html.replace(/\{\{[^}]*\}\}/g, '');
}

const server = await new Promise(resolve => {
    const s = http.createServer((req, res) => {
        const rel = decodeURIComponent(new URL(req.url, 'http://x').pathname);
        if (rel === '/' || rel === '/index.html') {
            res.writeHead(200, { 'Content-Type': MIME['.html'] });
            res.end(renderTemplate('templates/index.html'));
            return;
        }
        if (rel === '/static/vendor/socketio/socket.io.min.js') {
            res.writeHead(200, { 'Content-Type': MIME['.js'] });
            res.end(SOCKET_IO_FIXTURE);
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
const BASE = `http://127.0.0.1:${server.address().port}`;

/*
 * Socket.IO client fixture, served at the vendored path the production template
 * actually loads (templates/index.html:1565).
 *
 * It has to define io() rather than assign window.socket: app.js:15 runs
 * `window.socket = io(...)` at startup, so a socket injected by addInitScript is
 * overwritten and captures nothing. That failure is silent -- it looks exactly
 * like the app not emitting -- which is why the fixture lives at the real path.
 *
 * ssh_input is echoed back as ssh_output so the terminal renders what was
 * transmitted, closing the same loop a remote shell would.
 */
const SOCKET_IO_FIXTURE = `
(() => {
    const handlers = {};
    const sock = {
        connected: true,
        io: { on() {}, off() {} },
        on(evt, fn) { (handlers[evt] = handlers[evt] || []).push(fn); return sock; },
        off() { return sock; },
        once(evt, fn) { return sock.on(evt, fn); },
        emit(evt, payload) {
            window.__emits.push({ evt, payload, t: performance.now() });
            if (evt === 'ssh_input' && payload && payload.data) {
                (handlers.ssh_output || []).forEach(fn => fn({
                    session_id: payload.session_id, data: payload.data,
                }));
            }
            return sock;
        },
        disconnect() { return sock; },
        __fire(evt, payload) { (handlers[evt] || []).forEach(fn => fn(payload)); },
    };
    window.io = () => sock;
})();
`;

const EMIT_PRELUDE = 'window.__emits = [];';

let pass = 0;
let fail = 0;
const check = (label, actual, expected) => {
    const a = JSON.stringify(actual);
    const e = JSON.stringify(expected);
    if (a === e) { pass++; console.log(`PASS  ${label}`); }
    else { fail++; console.log(`FAIL  ${label}\n        expected ${e}\n        actual   ${a}`); }
};

let browser;

async function shell({ width, height, touch }) {
    const ctx = await browser.newContext({
        viewport: { width, height }, hasTouch: touch, isMobile: touch,
        deviceScaleFactor: 1,
    });
    const page = await ctx.newPage();
    const pageErrors = [];
    page.on('pageerror', e => pageErrors.push(String(e)));
    await page.addInitScript(EMIT_PRELUDE);
    await page.goto(BASE, { waitUntil: 'load' });
    await page.waitForFunction(() => typeof SessionManager !== 'undefined'
        && typeof TerminalManager !== 'undefined' && !!window.socket,
    null, { timeout: 15000 });
    await page.evaluate(() => {
        SessionManager.setSplitLayout(1, 'default');
        SessionManager.createSession({
            session_id: 's1', host: 'tiny', port: 22, username: 'root',
            auth_type: 'key', key_id: 'k1', display_name: 'tiny',
            use_tmux: true, tmux_session_name: 'visual-s1', via_jump: null,
        });
        SessionManager.assignSessionToPane('s1', 0);
        SessionManager.setActivePane(0);
    });
    await page.waitForTimeout(600);
    return { ctx, page, pageErrors };
}


browser = await chromium.launch();
const { ctx, page, pageErrors } = await shell({ width: 390, height: 844, touch: true });
const cdp = await ctx.newCDPSession(page);
await page.evaluate(() => {
    window.__copied = [];
    TerminalManager.reportCopyResult = (text) => { window.__copied.push(text); };
});
const COLS = await page.evaluate(() => TerminalManager.terminals.s1.cols);
const show = (text) => page.evaluate((t) => new Promise(done => {
    TerminalManager.terminals.s1.write(`\x1b[H\x1b[2J${t}`, done);
}), text);
const cell = (col, row) => page.evaluate(({ col, row }) => {
    const t = TerminalManager.terminals.s1;
    const box = t.element.querySelector('.xterm-screen').getBoundingClientRect();
    return { x: box.left + (col + 0.5) * box.width / t.cols,
        y: box.top + (row + 0.5) * box.height / t.rows };
}, { col, row });
const touch = (type, at) => cdp.send('Input.dispatchTouchEvent',
    { type, touchPoints: at ? [{ x: at.x, y: at.y, id: 1 }] : [] });
// Press a cell, drag over others, lift: what the clipboard was given.
async function press(from, path = [], { hold = 620, during } = {}) {
    await page.evaluate(() => { window.__copied = []; });
    await touch('touchStart', await cell(...from));
    await page.waitForTimeout(hold);
    for (const to of path) {
        await touch('touchMove', await cell(...to));
        await page.waitForTimeout(30);
    }
    if (during) await during();
    await touch('touchEnd');
    await page.waitForTimeout(80);
    return page.evaluate(() => window.__copied);
}

const PATH = '/var/log/syslog.1';
// Row 1 is filled to its last cell, so the long word goes on in row 2.
const LONG = 'w'.repeat(COLS + 10);
await show(`hello world alpha\r\ncat ${PATH} tiếng việt\r\n${LONG}\r\nX你好Y end`);
check('§1 the middle of a word copies the word', await press([8, 0]), ['world']);
check('§1 a path is one word', await press([12, 1]), [PATH]);
check('§1 Vietnamese letters belong to it', await press([4 + PATH.length + 3, 1]), ['tiếng']);
check('§1 a word the row wrapped is whole', await press([3, 3]), [LONG]);

check('§2 dragging right goes on from the word', await press([8, 0], [[12, 0], [14, 0]]),
    ['world alp']);
check('§2 dragging left keeps the word', await press([8, 0], [[4, 0], [2, 0]]), ['llo world']);
check('§2 and coming back is the word again', await press([8, 0], [[14, 0], [8, 0]]), ['world']);

const WIDE = 4;   // the row of X你好Y: 你 is cells 1-2, 好 is 3-4
check('§3 the right half of a wide character is that character',
    await press([2, WIDE]), ['X你好Y']);
check('§3 and a drag that ends on one takes it',
    await press([8, WIDE], [[4, WIDE]]), ['好Y end']);

check('§4 a blank cell copies nothing', await press([COLS - 1, 0]), []);
check('§4 a short tap copies nothing', await press([8, 0], [], { hold: 100 }), []);

// tmux scrolls the text through the cells: a full repaint, one row up.
await show('row-1\r\nrow-2\r\nrow-3');
const repaint = (text) => page.evaluate((t) => TerminalManager.writeOutput('s1',
    `\x1b[H\x1b[2J${t}`), text);
check('§5 the pressed line is the copied line, whatever arrives meanwhile',
    await press([2, 1], [], {
        during: async () => {
            await repaint('row-2\r\nrow-3\r\nrow-4');
            await repaint('row-3\r\nrow-4\r\nrow-5');
            await page.waitForTimeout(60);
        },
    }), ['row-2']);
const rows = () => page.evaluate(() => [0, 1, 2].map(row => TerminalManager.terminals.s1
    .buffer.active.getLine(TerminalManager.terminals.s1.buffer.active.viewportY + row)
    .translateToString(true)));
check('§5 and the output is on screen once the finger lifts', await rows(),
    ['row-3', 'row-4', 'row-5']);
await press([2, 1], [], {
    during: async () => {
        await page.evaluate(() => { TerminalManager.HELD_OUTPUT_MAX = 100; });
        await repaint(`${'row-9\r\n'.repeat(30)}\x1b[Hrow-a\r\nrow-b\r\nrow-c`);
        await page.waitForTimeout(60);
        check('§5 a flood is not held for ever', await rows(), ['row-a', 'row-b', 'row-c']);
    },
});

check('§Z no page errors', pageErrors, []);
await browser.close();
server.close();
console.log(`\ntouch_selection: ${pass} passed / ${fail} failed`);
process.exit(fail ? 1 : 0);
