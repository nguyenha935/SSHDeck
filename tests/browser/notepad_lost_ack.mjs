#!/usr/bin/env node
/*
 * A NOTE SAVE WHOSE ANSWER IS LOST WITH THE CONNECTION is sent again.
 *
 * socket.io forgets the acknowledgement of an event that was on its way when
 * the link went. The notes wait for one save's answer before sending the next,
 * so one lost answer left "Saving…" on screen and kept everything typed from
 * then on in the box alone, until a reload threw it away.
 *
 * The page runs its own vendored socket.io client; the server is a WebSocket
 * route that speaks Engine.IO and answers save_notepad as socket_events.py
 * does, revision check included.
 *
 *   §1  the save never arrived: it goes again with what was typed since
 *   §2  the save arrived and only its answer was lost: the page's own text is
 *       not taken for another device's, even with the caret elsewhere
 *   §3  a note changed on another device meanwhile still wins over an idle box
 *   §4  a refused save says so instead of "Saving…"
 *
 * Run: node tests/browser/notepad_lost_ack.mjs   (from source/)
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
let html = fs.readFileSync(path.join(ROOT, 'templates/index.html'), 'utf8');
html = html.replace(/\{\{\s*url_for\('static',\s*filename='([^']+)'\)\s*\}\}/g, '/static/$1')
    .replace(/\{\{\s*url_for\('([a-z_.]+)'\)\s*\}\}/g, '/$1')
    .replace(/\{%[^%]*%\}/g, '')
    .replace(/\{\{[^{}]*\|\s*tojson\s*\}\}/g, '[]')
    .replace(/\{\{\s*theme(\s*\|\s*default\([^)]*\))?\s*\}\}/g, 'glass')
    .replace(/\{\{[^}]*\}\}/g, '');
const web = await new Promise(resolve => {
    const s = http.createServer((req, res) => {
        const rel = decodeURIComponent(req.url.split('?')[0]);
        if (rel === '/') { res.writeHead(200, { 'Content-Type': MIME['.html'] }); res.end(html); return; }
        const fp = path.join(ROOT, rel.replace(/^\/+/, ''));
        if (!fp.startsWith(ROOT) || !fs.existsSync(fp) || !fs.statSync(fp).isFile()) {
            res.writeHead(404); res.end('not found'); return;
        }
        res.writeHead(200, { 'Content-Type': MIME[path.extname(fp)] || 'text/plain' });
        res.end(fs.readFileSync(fp));
    });
    s.listen(0, '127.0.0.1', () => resolve(s));
});

// The note on the server. `link` is what happens to a save: answered, lost on
// the way there, stored without its answer getting back, or refused.
const note = { text: '', revision: 0 };
let link = 'up';
let socket = null;
let saves = 0;
const send = (event, data) => socket.send(`42${JSON.stringify([event, data])}`);
function onMessage(raw) {
    if (raw === '40') {
        socket.send('40{"sid":"s"}');
        send('connected', { status: 'success' });
        return;
    }
    const [, id, body] = raw.match(/^42(\d*)(\[.*)$/s) || [];
    if (!body) return;
    const [event, data] = JSON.parse(body);
    if (event === 'get_notepad') {
        send('notepad_data', { notepad: note.text, revision: note.revision, mode: 'global', target_id: null });
    }
    if (event !== 'save_notepad') return;
    saves++;
    if (link === 'dead') return;
    if (link === 'refusing') { socket.send(`43${id}[{"error":"no"}]`); return; }
    const applied = data.base_revision === note.revision;
    if (applied) { note.text = data.text; note.revision++; }
    if (link === 'one-way') return;
    socket.send(`43${id}${JSON.stringify([{ applied, notepad: note.text, revision: note.revision,
        mode: 'global', target_id: null }])}`);
}

const browser = await chromium.launch();
const page = await (await browser.newContext({ viewport: { width: 1280, height: 800 } })).newPage();
const errors = [];
page.on('pageerror', e => errors.push(String(e)));
await page.routeWebSocket(/socket\.io/, ws => {
    socket = ws;
    ws.onMessage(onMessage);
    ws.send('0{"sid":"e","upgrades":[],"pingInterval":25000,"pingTimeout":60000,"maxPayload":1000000}');
});
// WebSocket from the start, and a quick retry: neither is what is tested.
await page.addInitScript(() => {
    let real;
    Object.defineProperty(window, 'io', { configurable: true,
        set: (value) => { real = value; },
        get: () => real && (options => real({ ...options, transports: ['websocket'],
            reconnectionDelay: 200, reconnectionDelayMax: 200 })) });
});
await page.goto(`http://127.0.0.1:${web.address().port}/`, { waitUntil: 'load' });
await page.waitForFunction(() => window.socket?.connected);
await page.waitForTimeout(200);

const until = async (test, ms = 5000) => {
    const end = Date.now() + ms;
    while (Date.now() < end && !test()) await page.waitForTimeout(25);
    return test();
};
const type = async (text) => {
    await page.focus('#sessionNotepad');
    await page.keyboard.press('Control+End');
    await page.keyboard.type(text);
};
const box = () => page.evaluate(() => document.getElementById('sessionNotepad').value);
const status = () => page.evaluate(() => document.querySelector('.notepad-save-status').textContent);
const cut = async () => {
    await socket.close();
    await page.waitForFunction(() => !window.socket.connected);
    link = 'up';
    await page.waitForFunction(() => window.socket.connected);
};
const toasts = () => page.evaluate(() => {
    const texts = [...document.querySelectorAll('.notification')].map(n => n.textContent);
    document.querySelectorAll('.notification').forEach(n => n.remove());
    return texts.filter(t => !/Disconnected|Reconnected/.test(t));
});

await type('one ');
check('§0 a save is stored and answered', [await until(() => note.text === 'one '), saves], [true, 1]);

// §1
link = 'dead';
await type('two ');
await until(() => saves === 2);
await type('three ');
await page.waitForTimeout(500);
await cut();
await type('four ');
check('§1 everything typed reaches the server', [await until(() => note.text === 'one two three four '), note.text],
    [true, 'one two three four ']);
await page.waitForTimeout(100);
check('§1 the box holds it and says Saved', [await box(), await status()], ['one two three four ', '✓ Saved']);
check('§1 without a word about another device', await toasts(), []);

// §2
link = 'one-way';
saves = 0;
await type('five ');
await until(() => saves === 1);
await type('six ');
await page.waitForTimeout(500);
await page.evaluate(() => document.activeElement.blur());
await cut();
check('§2 what was typed after it reaches the server', [await until(() => note.text.endsWith('five six ')), note.text],
    [true, 'one two three four five six ']);
await page.waitForTimeout(100);
check('§2 the box keeps it, with no word about another device', [await box(), await toasts()],
    ['one two three four five six ', []]);

// §3
link = 'dead';
saves = 0;
await type('mine');
await until(() => saves === 1);
await page.evaluate(() => document.activeElement.blur());
note.text = 'written on the phone';
note.revision++;
await cut();
await until(() => saves === 2);
await page.waitForTimeout(300);
check('§3 another device\'s text is shown, and said to be', [note.text, await box(), await toasts()],
    ['written on the phone', 'written on the phone',
        ['Notepad was changed on another device; showing the latest version']]);

// §4
link = 'refusing';
await type('!');
await page.waitForTimeout(600);
check('§4 a refused save does not stay on "Saving…"', [await status(), await toasts()],
    ['Failed to save note', ['Failed to save note']]);
link = 'up';
await type('?');
check('§4 the next one is sent as usual', [await until(() => note.text === 'written on the phone!?'), note.text],
    [true, 'written on the phone!?']);

check('§Z no page errors', errors, []);
await browser.close();
web.close();
console.log(`\nnotepad_lost_ack: ${pass} passed, ${fail} failed`);
process.exit(fail === 0 ? 0 : 1);
