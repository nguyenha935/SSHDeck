#!/usr/bin/env node
/*
 * THE FILE WINDOW (#filePreviewModal): preview and editor.
 *
 *   §1  an answer is shown only when it names the file and the host on screen;
 *       a late one never opens an editor, nor replaces what was typed in it
 *   §2  what is typed while a save is on its way stays open and unsaved; Save
 *       pressed twice sends one save
 *   §3  a file changed on the server meanwhile is a question; the answer to
 *       keep editing keeps the text, Overwrite saves it
 *   §4  every wait ends: a refused image, a refused save, a lost connection
 *   §5  the end of a long log is called the end, without line numbers
 *   §Z  no page errors
 *
 * SHOT=<dir> also writes screenshots.
 * Run: node tests/browser/file_editor.mjs   (from source/)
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

const browser = await chromium.launch();
const errors = [];
async function openPage(viewport, touch = false) {
    const page = await (await browser.newContext({ viewport, hasTouch: touch, isMobile: touch })).newPage();
    page.on('pageerror', e => errors.push(String(e)));
    await page.route('**/socket.io.min.js*',
        r => r.fulfill({ status: 200, contentType: 'text/javascript', body: '' }));
    await page.addInitScript(() => {
        const handlers = {};
        window.__emits = [];
        window.__server = (ev, p) => [...(handlers[ev] || [])].forEach(fn => fn(p));
        const socket = {
            connected: true, active: true, id: 'sock', io: { on() {} },
            on(ev, fn) { (handlers[ev] ||= []).push(fn); }, once(ev, fn) { socket.on(ev, fn); },
            off(ev, fn) { if (handlers[ev]) handlers[ev] = fn ? handlers[ev].filter(f => f !== fn) : []; },
            emit(ev, payload) { window.__emits.push({ ev, payload }); },
        };
        window.io = () => socket;
    });
    await page.goto(`http://127.0.0.1:${web.address().port}/`, { waitUntil: 'load' });
    await page.waitForFunction(() => window.FilePreview?.modal);
    return page;
}
const page = await openPage({ width: 1280, height: 800 });
const fire = (ev, payload) => page.evaluate(([e, p]) => window.__server(e, p), [ev, payload]);
const open = (session, file) => page.evaluate(([s, f]) =>
    window.FilePreview.open(s, f, f.split('/').pop()), [session, file]);
const preview = (session_id, file, content, extra = {}) => fire('preview_data', {
    session_id, path: file, filename: file.split('/').pop(), content, size: content.length,
    read_size: content.length, truncated: false, tail: false, is_binary: false, ...extra });
const edit = (session_id, file, content, version = 'v1') => fire('edit_data', {
    session_id, path: file, content, version, encoding: 'utf-8', newline: 'lf' });
const state = () => page.evaluate(() => {
    const visible = id => !document.getElementById(id).classList.contains('hidden');
    return { text: visible('previewContent') ? document.getElementById('previewCode').textContent : null,
        loading: visible('previewLoading'), editor: visible('fileEditor')
            ? document.getElementById('editorContent').value : null,
        error: visible('previewError') ? document.getElementById('previewErrorMessage').textContent : null };
});
const editor = async () => [(await state()).editor,
    await page.evaluate(() => document.getElementById('editorStatus').textContent)];
const saves = () => page.evaluate(() => window.__emits.filter(e => e.ev === 'save_file').map(e => e.payload));
const append = async (text) => {
    await page.focus('#editorContent');
    await page.keyboard.press('Control+End');
    await page.keyboard.type(text);
};
const said = () => page.evaluate(() => {
    const texts = [...document.querySelectorAll('.notification')].map(n => n.textContent);
    document.querySelectorAll('.notification').forEach(n => n.remove());
    return texts;
});
const F = '/etc/app.conf';

// §1 ------------------------------------------------------------------------
await open('A', F);
await page.click('#closeFilePreviewModal');
await open('B', F);
await preview('A', F, 'text of A');
check('§1 a late preview of the other host is not shown', await state(),
    { text: null, loading: true, editor: null, error: null });
await preview('B', F, 'text of B');
await preview('B', '/etc/other', 'another file');
await fire('preview_error', { session_id: 'A', path: F, error: 'gone' });
check('§1 this one\'s is, and nothing after it changes it', await state(),
    { text: 'text of B', loading: false, editor: null, error: null });
await edit('A', F, 'text of A');
check('§1 a late edit reply of the other host opens no editor', (await state()).editor, null);
await page.click('#previewEditBtn');
await edit('B', F, 'text of B\n');
await append('typed');
await edit('B', F, 'text of B\n');
check('§1 a second reply does not take what was typed', (await editor())[0], 'text of B\ntyped');

// §2 ------------------------------------------------------------------------
await page.click('#editorSaveBtn');
await page.click('#editorSaveBtn');
check('§2 one save, with the version that was opened', (await saves()).map(p => [p.content, p.version]),
    [['text of B\ntyped', 'v1']]);
await append(' more');
await fire('file_saved', { session_id: 'A', path: F, version: 'x' });
check('§2 another host\'s answer ends nothing', (await editor())[0], 'text of B\ntyped more');
await fire('file_saved', { session_id: 'B', path: F, version: 'v2' });
check('§2 what was typed meanwhile stays, unsaved', [await editor(), await said()],
    [['text of B\ntyped more', 'Unsaved changes'], ['File saved']]);
await page.click('#editorSaveBtn');
check('§2 the next save goes from the new version', (await saves()).at(-1).version, 'v2');

// §3 ------------------------------------------------------------------------
const changed = { session_id: 'B', path: F, error: 'changed', changed: true };
await fire('save_error', changed);
await page.waitForSelector('.fm-conflict-dialog');
check('§3 a file changed meanwhile asks; to keep editing is the default', await page.evaluate(() => [
    document.querySelector('.fm-conflict-title').textContent,
    document.querySelector('.fm-conflict-filename').textContent, document.activeElement.textContent]),
['This file has changed on the server', 'app.conf', 'Keep editing']);
if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/editor-changed.png` });
const before = (await saves()).length;
await page.keyboard.press('Escape');
check('§3 Escape keeps the editor and its text, and saves nothing',
    [await editor(), (await saves()).length - before], [['text of B\ntyped more', 'Unsaved changes'], 0]);
await page.click('#editorSaveBtn');
await fire('save_error', changed);
await page.click('.fm-conflict-dialog [data-answer="replace"]');
await page.waitForFunction((n) => window.__emits.filter(e => e.ev === 'save_file').length === n, before + 2);
check('§3 Overwrite saves without the version', (await saves()).at(-1).version, null);
await fire('file_saved', { session_id: 'B', path: F, version: 'v3' });
check('§3 then the file is shown again', await state(), { text: null, loading: true, editor: null, error: null });
await said();

// §4 ------------------------------------------------------------------------
await open('B', '/srv/pic.png');
await fire('preview_error', { session_id: 'B', path: '/srv/pic.png', error: 'Permission denied' });
check('§4 an image that cannot be read says why', await state(),
    { text: null, loading: false, editor: null, error: 'Permission denied' });
await open('B', F);
await fire('disconnect', 'transport close');
check('§4 the connection lost while loading', await state(), { text: null, loading: false, editor: null,
    error: 'The connection was lost. Press Refresh to try again.' });
await open('B', F);
await preview('B', F, 'x');
await page.click('#previewEditBtn');
await edit('B', F, 'x');
await append('y');
await page.click('#editorSaveBtn');
await said();
await fire('save_error', { session_id: 'B', path: F, error: 'Save failed: Permission denied', changed: false });
check('§4 a refused save says why and does not stay on "Saving..."', [await editor(), await said()],
    [['xy', 'Unsaved changes'], ['Save failed: Permission denied']]);
await page.click('#editorSaveBtn');
await fire('disconnect', 'transport close');
const sent = (await saves()).length;
await page.click('#editorSaveBtn');
check('§4 a save whose answer was lost can be pressed again', (await saves()).length - sent, 1);
await fire('file_saved', { session_id: 'B', path: F, version: 'v4' });

// §5 ------------------------------------------------------------------------
const log = Array.from({ length: 40 }, (_, k) => `line ${59961 + k}`).join('\n');
const banner = () => page.evaluate(() => [
    document.getElementById('previewTruncated').textContent.trim(),
    document.getElementById('previewLineNumbers').innerHTML.split('<br>').filter(Boolean).length]);
await open('B', '/var/app.log');
await preview('B', '/var/app.log', log, { truncated: true, tail: true, size: 648888 });
check('§5 the end of a log', await banner(), ['Showing the last 439 B of 633.7 KB', 0]);
if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/log-tail.png` });
await open('B', '/var/big.txt');
await preview('B', '/var/big.txt', log, { truncated: true, size: 648888 });
check('§5 the start of any other file', await banner(), ['Showing the first 439 B of 633.7 KB', 40]);

check('§Z no page errors', errors, []);
await browser.close();
web.close();
console.log(`\nfile_editor: ${pass} passed, ${fail} failed`);
process.exit(fail === 0 ? 0 : 1);
