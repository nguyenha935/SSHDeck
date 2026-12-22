#!/usr/bin/env node
/*
 * Browser contract for downloads (static/js/file-transfer.js download()):
 *   §1 the transfer list closes each row by its own request: a refused file
 *      says Failed, the one that arrived says Done, whatever order they end in
 *   §2 two run at once; the rest wait their turn and then start
 *   §3 downloadFile(sessionId, remotePath), the Upload/Download window's entry
 *      point, shows its progress and follows the link
 *   §4 a socket that came back asks for its downloads again
 *   §5 a link the browser never followed ends the row
 *   §6 a folder that left something out says so
 *   §7 the image preview fills its <img> from the link; a refusal is shown
 *   §8 into a local folder: the bytes are written as they come, and a download
 *      that broke leaves no half file behind
 *   §9 a page left open renews its sign-in cookie, which a download needs
 *   §Z no file travels on the socket, no page errors
 */
import { chromium } from 'playwright';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(import.meta.dirname, '../..');
let pass = 0, fail = 0;
function check(label, actual, expected) {
    const a = JSON.stringify(actual), e = JSON.stringify(expected);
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
let renewals = 0;      // GET /api/auth/csrf
const followed = [];   // the links the browser asked for
const html = renderTemplate();
const server = await new Promise(resolve => {
    const s = http.createServer((req, res) => {
        const rel = decodeURIComponent(req.url.split('?')[0]);
        if (rel === '/' || rel === '/index.html') {
            res.writeHead(200, { 'Content-Type': MIME['.html'] }); res.end(html); return;
        }
        if (rel === '/api/auth/csrf') {
            renewals++;
            res.writeHead(200, { 'Content-Type': MIME['.json'] });
            res.end('{"csrf_token":"t"}'); return;
        }
        if (rel.startsWith('/api/files/download/')) {
            followed.push(rel.split('/download/')[1]);
            res.writeHead(200, { 'Content-Type': 'image/svg+xml',
                'Content-Disposition': 'attachment; filename="x.svg"' });
            res.end('<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"/>');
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

const INIT = `
    window.__handlers = {}; window.__sent = [];
    const on = (ev, fn) => { (window.__handlers[ev] = window.__handlers[ev] || []).push(fn); };
    window.__server = (ev, p) => { for (const fn of [...(window.__handlers[ev] || [])]) fn(p); };
    window.io = () => ({
        id: 'sock-1', connected: true, active: true, on, off: () => {}, once: on,
        io: { on: () => {} },
        emit: (ev, payload, ack) => { window.__sent.push({ ev, payload, ack }); },
    });
    // The download requests so far, and the reply to one of them.
    window.__asked = () => window.__sent.filter(s => s.ev === 'request_download');
    window.__reply = (path, reply) => window.__asked()
        .filter(s => s.payload.remote_path === path).pop()
        .ack(reply.error ? { success: false, ...reply }
            : { success: true, token: 'T' + path, filename: path.split('/').pop(), size: 10, ...reply });
    window.__end = (path, more = {}) => window.__server('download_ended', {
        token: 'T' + path, status: 'complete', error: null,
        filename: path.split('/').pop(), skipped: 0, ...more });
`;

const browser = await chromium.launch();
const errors = [];
async function openPage(prepare = async () => {}) {
    const ctx = await browser.newContext({ viewport: { width: 1440, height: 900 }, acceptDownloads: true });
    const page = await ctx.newPage();
    page.setDefaultTimeout(5000);
    page.on('pageerror', e => errors.push(String(e)));
    await page.route('**/socket.io.min.js*', r => r.fulfill({ status: 200, contentType: 'text/javascript', body: '' }));
    await page.addInitScript(INIT);
    await prepare(page);
    await page.goto(base, { waitUntil: 'load' });
    await page.waitForFunction(() => typeof FileTransferManager !== 'undefined' && window.sftpFileManager !== undefined
        || typeof SFTPFileManager !== 'undefined');
    await page.evaluate(() => {
        window.openFileManager?.();
        window.sftpFileManager = window.sftpFileManager || new SFTPFileManager();
        window.__toasts = [];
        const record = (text, type) => window.__toasts.push([type, text]);
        window.showNotification = record;
        window.sftpFileManager.showNotification = record;
        window.sftpFileManager.panes.inline = Object.assign(
            window.sftpFileManager.panes.inline || {}, { type: 'ssh', sessionId: 's1', path: '/d' });
        window.sftpFileManager.activePane = 'inline';
    });
    return page;
}
async function section(label, fn) {
    const page = await openPage();
    try {
        await fn(page);
    } catch (e) {
        fail++;
        console.log(`FAIL  ${label}: stopped\n        ${String(e.message).split('\n')[0]}`);
    } finally {
        await page.context().close();
    }
}
const FILE = (name, is_dir = false) => ({ name, is_dir, size: 10, mode: 0o100644, modified: 1 });
// Select these rows in the Files panel and press Download.
const press = (page, files) => page.evaluate((list) => {
    const state = window.sftpFileManager.panes.inline;
    state.files = list;
    state.selected = new Set(list.map((_, i) => i));
    window.sftpFileManager.downloadSelected();
}, files);
const settle = (page) => page.evaluate(() => new Promise(r => setTimeout(r, 120)));
const rows = (page) => page.evaluate(() => [...document.querySelectorAll('.fm-transfer-item')]
    .map(r => [r.querySelector('.fm-transfer-name').textContent,
               r.querySelector('.fm-transfer-status').textContent.trim()]));
const asked = (page) => page.evaluate(() => window.__asked().map(s => s.payload));

await section('§1', async (page) => {
    await press(page, [FILE('locked.txt'), FILE('ok.txt')]);
    await settle(page);
    check('§1 each file is requested by session and path', await asked(page), [
        { session_id: 's1', remote_path: '/d/locked.txt' }, { session_id: 's1', remote_path: '/d/ok.txt' }]);
    await page.evaluate(() => window.__reply('/d/ok.txt', {}));
    await page.evaluate(() => window.__reply('/d/locked.txt', { error: 'Permission denied' }));
    await settle(page);
    check('§1 only the allowed one has a link to follow', followed.splice(0), ['T/d/ok.txt']);
    await page.evaluate(() => window.__server('download_progress', { token: 'T/d/ok.txt', percent: 40 }));
    check('§1 the refused row says Failed, the other shows its own progress',
        await rows(page), [['locked.txt', '✗ Failed'], ['ok.txt', '40%']]);
    await page.evaluate(() => window.__end('/d/ok.txt'));
    await settle(page);
    check('§1 and closes by its own outcome', await rows(page),
        [['locked.txt', '✗ Failed'], ['ok.txt', '✓ Done']]);
    check('§1 no transfer is counted as running',
        await page.evaluate(() => document.getElementById('fmQueueBadge').textContent), '0');
    check('§1 the toast names the file and the reason', await page.evaluate(
        () => window.__toasts.filter(t => t[0] === 'error')),
        [['error', 'Transfer failed: locked.txt: Permission denied']]);
});

await section('§2', async (page) => {
    await press(page, ['a', 'b', 'c', 'd'].map(n => FILE(n)));
    await settle(page);
    const paths = async () => (await asked(page)).map(p => p.remote_path);
    check('§2 two of four are requested', await paths(), ['/d/a', '/d/b']);
    check('§2 the others wait', (await rows(page)).map(r => r[1]), ['0%', '0%', 'Waiting...', 'Waiting...']);
    await page.evaluate(() => window.__reply('/d/b', { error: 'gone' }));
    await settle(page);
    check('§2 one that ends, refused or not, lets the next one start', await paths(), ['/d/a', '/d/b', '/d/c']);
    await page.evaluate(() => { window.__reply('/d/a', {}); window.__reply('/d/c', {}); });
    await settle(page);
    await page.evaluate(() => { window.__end('/d/c'); window.__end('/d/a', { status: 'cancelled' }); });
    await settle(page);
    await page.evaluate(() => window.__reply('/d/d', {}));
    await settle(page);
    await page.evaluate(() => window.__end('/d/d'));
    await settle(page);
    check('§2 every row ends as its own file did', await rows(page),
        [['a', '✗ Cancelled'], ['b', '✗ Failed'], ['c', '✓ Done'], ['d', '✓ Done']]);
    followed.length = 0;
});

await section('§3', async (page) => {
    const shown = () => page.evaluate(() => [
        !document.getElementById('downloadProgress').classList.contains('hidden'),
        document.getElementById('downloadProgressText').textContent]);
    await page.evaluate(() => { window.__done = FileTransferManager.downloadFile('s1', '/d/r.bin'); });
    check('§3 the window shows its bar at once', await shown(), [true, '0%']);
    await page.evaluate(() => window.__reply('/d/r.bin', {}));
    await settle(page);
    check('§3 the browser follows the link', followed.splice(0), ['T/d/r.bin']);
    await page.evaluate(() => window.__server('download_progress', { token: 'T/d/r.bin', percent: 70 }));
    check('§3 the bar moves', await shown(), [true, '70%']);
    await page.evaluate(() => { window.__end('/d/r.bin'); return window.__done; });
    check('§3 and goes away with a word on it',
        [(await shown())[0], await page.evaluate(() => window.__toasts)],
        [false, [['success', 'Downloaded: r.bin']]]);
});

await section('§4', async (page) => {
    await page.evaluate(() => window.__server('connect'));
    check('§4 with nothing running a new socket asks for nothing', await page.evaluate(
        () => window.__sent.filter(s => s.ev === 'follow_downloads').length), 0);
    await press(page, [FILE('a')]);
    await settle(page);
    await page.evaluate(() => window.__reply('/d/a', {}));
    await settle(page);
    await page.evaluate(() => window.__server('connect'));
    check('§4 a socket that came back asks for the running one', await page.evaluate(
        () => window.__sent.filter(s => s.ev === 'follow_downloads').map(s => s.payload)),
        [{ tokens: ['T/d/a'] }]);
    followed.length = 0;
});

await section('§5', async (page) => {
    await page.evaluate(() => { FileTransferManager.DOWNLOAD_START_MS = 150; });
    await press(page, [FILE('a'), FILE('b')]);
    await settle(page);
    await page.evaluate(() => { window.__reply('/d/a', {}); window.__reply('/d/b', {}); });
    await settle(page);
    await page.evaluate(() => window.__server('download_progress', { token: 'T/d/b', percent: 0 }));
    await page.waitForTimeout(300);
    check('§5 the one that never began is over, the one that began goes on',
        await rows(page), [['a', '✗ Failed'], ['b', '0%']]);
    followed.length = 0;
});

await section('§6', async (page) => {
    await press(page, [FILE('proj', true)]);
    await settle(page);
    await page.evaluate(() => window.__reply('/d/proj', { filename: 'proj.zip' }));
    await settle(page);
    await page.evaluate(() => window.__end('/d/proj', { filename: 'proj.zip', skipped: 3 }));
    await settle(page);
    check('§6 the row is the ZIP', await rows(page), [['proj.zip', '✓ Done']]);
    const last = (await page.evaluate(() => window.__toasts)).pop();
    check('§6 the toast is a warning with the count and where the list is',
        [last[0], last[1].includes('proj.zip'), last[1].includes('3 items'),
            last[1].includes('_sshdeck_skipped.txt')], ['warning', true, true, true]);
    followed.length = 0;
});

await section('§7', async (page) => {
    const state = () => page.evaluate(() => ({
        shown: !document.getElementById('previewImage').classList.contains('hidden'),
        drawn: document.getElementById('previewImageElement').naturalWidth,
        error: document.getElementById('previewError').classList.contains('hidden')
            ? null : document.getElementById('previewErrorMessage').textContent,
    }));
    await page.evaluate(() => window.FilePreview.open('s1', '/d/logo.svg', 'logo.svg'));
    await page.evaluate(() => window.__reply('/d/logo.svg', {}));
    await page.waitForTimeout(150);
    check('§7 the picture is drawn from the link', await state(), { shown: true, drawn: 8, error: null });
    check('§7 which was followed once', followed.splice(0), ['T/d/logo.svg']);
    await page.evaluate(() => window.FilePreview.open('s1', '/d/no.png', 'no.png'));
    await page.evaluate(() => window.__reply('/d/no.png', { error: 'Permission denied' }));
    await page.waitForTimeout(100);
    check('§7 a refusal is said in the preview', await state(), { shown: false, drawn: 8, error: 'Permission denied' });
});

await section('§8', async (page) => {
    const run = (name, chunks, breaks) => page.evaluate(async ([name, chunks, breaks]) => {
        const fm = window.sftpFileManager;
        const root = await navigator.storage.getDirectory();
        fm.browserFS.rootHandle = fm.browserFS.currentHandle = root;
        fm.refreshBrowserPane = async () => {};
        window.fetch = async () => new Response(new ReadableStream({
            async start(c) {
                for (const chunk of chunks) c.enqueue(new TextEncoder().encode(chunk));
                if (breaks) c.error(new Error('network error')); else c.close();
            },
        }));
        const done = fm.transferSSHToBrowser(`/d/${name}`, { sessionId: 's1' }, { name });
        await new Promise(r => setTimeout(r, 30));
        window.__reply(`/d/${name}`, {});
        await new Promise(r => setTimeout(r, 60));
        window.__end(`/d/${name}`, breaks ? { status: 'failed', error: 'The SSH connection was closed' } : {});
        await done;
        // The row ends with the server's word; the half file goes just after.
        await new Promise(r => setTimeout(r, 300));
        const files = [];
        for await (const entry of root.values()) files.push([entry.name, await (await entry.getFile()).text()]);
        return files;
    }, [name, chunks, breaks]);
    check('§8 the file is written whole', await run('new.txt', ['one ', 'two'], false), [['new.txt', 'one two']]);
    check('§8 one that broke leaves no half file', await run('cut.txt', ['one '], true), [['new.txt', 'one two']]);
    check('§8 and keeps the file it would have replaced', await run('new.txt', ['three'], true), [['new.txt', 'one two']]);
    check('§8 the rows say what happened', await rows(page),
        [['new.txt', '✓ Done'], ['cut.txt', '✗ Failed'], ['new.txt', '✗ Failed']]);
});

{
    const page = await openPage(p => p.clock.install());
    renewals = 0;
    await page.clock.runFor(61 * 1000);
    await page.waitForTimeout(100);
    const first = renewals;
    for (let minute = 0; minute < 28; minute++) {
        await page.clock.runFor(60 * 1000);
        await page.waitForTimeout(20);
    }
    check('§9 the cookie is renewed at once, then every ten minutes or so, never every minute',
        [first, renewals >= 3 && renewals <= 4], [1, true]);
    await page.context().close();
}

check('§Z no page errors', errors, []);
await browser.close();
server.close();
console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
