#!/usr/bin/env node
/*
 * Browser contract for streaming HTTP uploads:
 *   §1 FileTransferManager.uploadFile posts FormData with file_size + socket_sid
 *      to /api/upload, emits zero WebSocket upload_file frames, and hides
 *      #uploadProgress + shows error toast when HTTP returns 413/500 or rejects.
 *   §2 A dropped folder awaits create_directory's fm_result BEFORE sending
 *      child file POSTs to /api/upload, and queues files serially.
 *   §3 A name that is taken is a question: Skip is the safe default, one answer
 *      can be given for the whole pick, and nothing is replaced unasked.
 *   §4 The CSRF token is renewed before the first POST, not before each; signed
 *      out, the user is told to sign in.
 *   §5 The Upload / Download window's two forms work.
 *   §6 Files dropped on the workspace, through Chromium's own drag pipeline: all
 *      of them, folders whole (more than the 100 entries one readEntries gives),
 *      into the folder on screen. The progress bar always ends, with the truth.
 *   §7 One upload is one message.
 */
import { chromium } from 'playwright';
import http from 'node:http';
import fs from 'node:fs';
import os from 'node:os';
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
const html = renderTemplate();
const server = await new Promise(resolve => {
    const s = http.createServer((req, res) => {
        const rel = decodeURIComponent(req.url.split('?')[0]);
        if (rel === '/' || rel === '/index.html') {
            res.writeHead(200, { 'Content-Type': MIME['.html'] }); res.end(html); return;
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
    window.__handlers = {}; window.__emits = []; window.__toasts = [];
    const on = (ev, fn) => { (window.__handlers[ev] = window.__handlers[ev] || []).push(fn); };
    const off = (ev, fn) => {
        if (!window.__handlers[ev]) return;
        window.__handlers[ev] = window.__handlers[ev].filter(f => f !== fn);
    };
    window.__server = (ev, p) => { for (const fn of [...(window.__handlers[ev] || [])]) fn(p); };
    window.io = () => ({
        id: 'sock-test-123', connected: true, active: true, on, off, once: on,
        io: { on: () => {} },
        emit: (ev, p) => { window.__emits.push({ ev, p, t: performance.now() }); },
    });
    window.socket = window.io();
    window.showNotification = (msg, type) => { window.__toasts.push({ msg, type }); };
`;

const browser = await chromium.launch();
const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
const page = await ctx.newPage();
const errors = [];
page.on('pageerror', e => errors.push(String(e.stack)));
await page.route('**/socket.io.min.js*', r => r.fulfill({ status: 200, contentType: 'text/javascript', body: '' }));
await page.addInitScript(INIT);
await page.goto(base, { waitUntil: 'load' });
await page.waitForFunction(() => typeof FileTransferManager !== 'undefined' && typeof SFTPFileManager !== 'undefined');

// §1 FileTransferManager.uploadFile: error hides #uploadProgress, no arrayBufferToBase64
const r1 = await page.evaluate(async () => {
    const hasLegacyBase64 = typeof FileTransferManager.arrayBufferToBase64 !== 'undefined';
    const seen = [];
    const origFetch = window.fetch;
    const origNotify = window.showNotification;
    window.showNotification = (msg, type) => {
        window.__toasts.push({ msg, type });
        if (typeof origNotify === 'function') return origNotify(msg, type);
    };
    window.fetch = async (url, opts) => {
        seen.push({
            url,
            fileSize: opts.body.get('file_size'),
            socketSid: opts.body.get('socket_sid'),
            remotePath: opts.body.get('remote_path'),
        });
        return { ok: false, status: 413, json: async () => ({ error: 'File too large. Maximum: 100MB' }) };
    };
    try {
        window.__emits.length = 0;
        window.__toasts.length = 0;
        const file = new File(['hello'], 'hello.txt', { type: 'text/plain' });
        await FileTransferManager.uploadFile('sess-1', file, '/tmp/hello.txt');
        const hiddenAfterErr = document.getElementById('uploadProgress').classList.contains('hidden');
        const wsUploads = window.__emits.filter(e => e.ev === 'upload_file' || e.ev === 'upload_file_binary').length;
        return { hasLegacyBase64, seen, hiddenAfterErr, wsUploads, toasts: [...window.__toasts] };
    } finally {
        window.fetch = origFetch;
        window.showNotification = origNotify;
    }
});
check('§1 arrayBufferToBase64 is removed', r1.hasLegacyBase64, false);
check('§1 uploadFile sends FormData with file_size + socket_sid and zero WS upload frames',
    [r1.seen.length, r1.seen[0]?.fileSize, r1.seen[0]?.socketSid, r1.wsUploads],
    [1, '5', 'sock-test-123', 0]);
check('§1 HTTP 413 error hides #uploadProgress and notifies error',
    [r1.hiddenAfterErr, r1.toasts.some(t => t.type === 'error' && t.msg.includes('100MB'))],
    [true, true]);

// §2 SFTPFileManager waits for create_directory fm_result before uploading child files, and serializes uploads
const r2 = await page.evaluate(async () => {
    const fm = ensureFileManager();
    const events = [];
    const origEmit = window.socket.emit;
    const origFetch = window.fetch;
    let inFlight = 0, maxConcurrent = 0;

    window.socket.emit = (ev, p) => {
        origEmit(ev, p);
        if (ev === 'create_directory') {
            events.push(`mkdir_emit:${p.remote_path}`);
            setTimeout(() => {
                events.push(`mkdir_ack:${p.remote_path}`);
                window.__server('fm_result', {
                    request_id: p.request_id,
                    op: 'create_directory',
                    session_id: p.session_id,
                    results: [{ path: p.remote_path, ok: true, error: null }],
                });
            }, 60);
        }
    };
    window.fetch = async (url, opts) => {
        if (!opts.body) return { ok: false, status: 404 };      // the CSRF token
        inFlight++;
        maxConcurrent = Math.max(maxConcurrent, inFlight);
        events.push(`upload_start:${opts.body.get('remote_path')}`);
        await new Promise(r => setTimeout(r, 30));
        events.push(`upload_end:${opts.body.get('remote_path')}`);
        inFlight--;
        return { ok: true, status: 200, json: async () => ({ success: true, filename: 'f' }) };
    };
    try {
        const mkFileEntry = (name, text) => ({
            isFile: true, isDirectory: false, name,
            file: (cb) => cb(new File([text], name)),
        });
        const dirEntry = {
            isFile: false, isDirectory: true, name: 'sub',
            // As the real one: some entries, then an empty list.
            createReader: () => {
                const parts = [[mkFileEntry('a.txt', 'aaa'), mkFileEntry('b.txt', 'bbb')], []];
                return { readEntries: (cb) => cb(parts.shift()) };
            },
        };
        await fm.uploadDesktopItemsToSSH([dirEntry], { sessionId: 'sess-1', path: '/tmp' });
        return { events, maxConcurrent };
    } finally {
        window.socket.emit = origEmit;
        window.fetch = origFetch;
    }
});
check('§2 child upload waits until create_directory fm_result arrives',
    r2.events.indexOf('mkdir_ack:/tmp/sub') >= 0
    && r2.events.indexOf('mkdir_ack:/tmp/sub') < r2.events.indexOf('upload_start:/tmp/sub/a.txt'),
    true);
check('§2 child uploads run sequentially (maxConcurrent === 1)',
    r2.maxConcurrent, 1);

/*
 * A server in the page from here on: `files` is what is on it, `denied` the
 * paths it refuses, `posts` what reached /api/upload.
 */
await page.evaluate(() => {
    const world = window.__world = { files: new Set(), denied: new Set(), posts: [], csrf: 0,
        signedOut: false };
    const reply = (status, data) => ({ ok: status === 200, status, json: async () => data });
    window.fetch = async (url, opts = {}) => {
        if (String(url).endsWith('/api/auth/csrf')) {
            world.csrf++;
            return world.signedOut
                ? { redirected: true, url: location.origin + '/login?next=x', ok: true, status: 200 }
                : reply(200, { csrf_token: `fresh-${world.csrf}` });
        }
        const at = opts.body.get('remote_path');
        const overwrite = opts.body.get('overwrite') === '1';
        world.posts.push({ at, overwrite, token: opts.headers['X-CSRFToken'],
            session: opts.body.get('session_id') });
        if (world.denied.has(at)) return reply(403, { error: 'Permission denied' });
        if (world.files.has(at) && !overwrite) {
            return reply(409, { error: `${at.split('/').pop()} already exists` });
        }
        world.files.add(at);
        const done = { session_id: opts.body.get('session_id'), type: 'upload',
            filename: opts.body.get('file').name, remote_path: at };
        window.__server('file_progress', { ...done, percent: 100 });
        window.__server('file_complete', done);
        return reply(200, { success: true, filename: done.filename });
    };
    const emit = window.socket.emit;
    window.socket.emit = (ev, p, ack) => {
        emit(ev, p, ack);
        if (ev === 'create_directory') {
            const ok = !world.denied.has(p.remote_path);
            setTimeout(() => window.__server('fm_result', { request_id: p.request_id,
                results: [{ path: p.remote_path, ok, error: ok ? null : 'Permission denied' }] }), 0);
        }
    };
    window.__reset = (files = [], denied = []) => {
        world.files = new Set(files); world.denied = new Set(denied); world.posts = [];
        document.querySelectorAll('.notification').forEach(n => n.remove());
    };
    window.__said = () => [...document.querySelectorAll('.notification')].map(n => n.textContent);
    window.__fm = ensureFileManager();
    window.__fm.panes.inline = window.__fm.createEmptyPaneState();
});
const world = (field) => page.evaluate((f) => (window.__world[f] instanceof Set
    ? [...window.__world[f]] : window.__world[f]), field);
const said = () => page.evaluate(() => window.__said());
const posts = async () => (await world('posts')).map(p => `${p.at}${p.overwrite ? ' !' : ''}`);
const dialog = () => page.evaluate(() => {
    const d = document.querySelector('.fm-conflict-dialog');
    return d && { file: d.querySelector('.fm-conflict-filename').textContent,
        all: !!d.querySelector('input'), focus: document.activeElement.dataset.answer || null };
});
const pick = (names) => page.evaluate((list) => {
    window.__fm.uploadFilesTo(list.map(n => new File([n], n)), '/srv', 's1', 'inline');
}, names);
const answer = async (choice, all = false) => {
    await page.waitForSelector('.fm-conflict-dialog');
    if (all) await page.click('.fm-conflict-dialog input');
    await page.click(`.fm-conflict-dialog [data-answer="${choice}"]`);
};
const settled = () => page.waitForFunction(() => !window.__fm._uploadQueues?.size
    && !document.querySelector('.fm-conflict-dialog'));

// §3 ------------------------------------------------------------------------
await page.evaluate(() => window.__reset(['/srv/a.txt']));
await pick(['a.txt']);
await page.waitForSelector('.fm-conflict-dialog');
check('§3 a taken name asks, naming the file; Skip has the focus; no "all" for one file',
    await dialog(), { file: 'a.txt', all: false, focus: 'skip' });
if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/conflict-desktop.png` });
await page.keyboard.press('Escape');
await settled();
check('§3 Escape keeps the file on the server', await posts(), ['/srv/a.txt']);
await pick(['a.txt']);
await answer('replace');
await settled();
check('§3 Overwrite sends it again, asking for it', await posts(),
    ['/srv/a.txt', '/srv/a.txt', '/srv/a.txt !']);

await page.evaluate(() => window.__reset(['/srv/a', '/srv/b', '/srv/d']));
await pick(['a', 'b', 'c', 'd']);
await page.waitForSelector('.fm-conflict-dialog');
check('§3 several files: one answer can be for all', (await dialog()).all, true);
await answer('skip');
await answer('replace', true);
await settled();
check('§3 the first is skipped, the rest replaced with one more question', await posts(),
    ['/srv/a', '/srv/b', '/srv/b !', '/srv/c !', '/srv/d !']);

// §4 ------------------------------------------------------------------------
check('§4 one token for all of that, and every POST carried it',
    [await world('csrf'), [...new Set((await world('posts')).map(p => p.token))]], [1, ['fresh-1']]);
await page.evaluate(() => {
    window.__reset();
    window.__now = Date.now;
    Date.now = () => window.__now() + 11 * 60 * 1000;
});
await pick(['later.txt']);
await settled();
check('§4 ten minutes on it is renewed', (await world('posts')).map(p => p.token), ['fresh-2']);
await page.evaluate(() => {
    window.__reset();
    window.__world.signedOut = true;
    Date.now = () => window.__now() + 22 * 60 * 1000;
});
await pick(['out.txt']);
await settled();
check('§4 signed out: nothing is sent, and the message says what to do', [await posts(), await said()],
    [[], ['Upload error: Session expired. Sign in again.']]);
await page.evaluate(() => { window.__world.signedOut = false; });

// §5 ------------------------------------------------------------------------
const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'upload-contract-'));
const disk = (name, text = name) => {
    const at = path.join(dir, name);
    fs.mkdirSync(path.dirname(at), { recursive: true });
    fs.writeFileSync(at, text);
    return at;
};
await page.evaluate(() => {
    window.__reset();
    window.__stay = true;
    SessionManager.getAllSessions = () => [{ id: 's1', connected: true, username: 'u', host: 'h', port: 22 }];
    window.__downloads = [];
    window.FileTransferManager.downloadFile = (...args) => window.__downloads.push(args);
    FileTransferManager.openModal();
});
await page.selectOption('#uploadSessionSelect', 's1');
await page.setInputFiles('#uploadFileInput', disk('from-modal.txt'));
await page.fill('#uploadRemotePathInput', '/srv/up/');
await page.click('#uploadForm [type="submit"]');
await page.waitForFunction(() => window.__world.posts.length === 1);
await page.selectOption('#downloadSessionSelect', 's1');
await page.fill('#downloadRemotePathInput', '/srv/report.txt');
await page.click('#downloadForm [type="submit"]');
check('§5 both forms do their work and the page stays', [await posts(),
    await page.evaluate(() => [window.__stay, window.__downloads])],
[['/srv/up/from-modal.txt'], [true, [['s1', '/srv/report.txt']]]]);
await page.waitForTimeout(100);
check('§5 the form is empty again, the bar gone', await page.evaluate(() => [
    document.getElementById('uploadRemotePathInput').value,
    document.getElementById('uploadProgress').classList.contains('hidden')]), ['', true]);

// §7 ------------------------------------------------------------------------
check('§7 one upload, one message', await said(), ['from-modal.txt uploaded']);
await page.evaluate(() => { FileTransferManager.closeModal(); window.__reset(); });
await pick(['one.txt']);
await settled();
check('§7 from the Files browser too', await said(), ['one.txt uploaded']);

// §6 ------------------------------------------------------------------------
await page.evaluate(() => { SessionManager.getActiveSession = () => 's1'; });
const cdp = await ctx.newCDPSession(page);
const drop = async (...files) => {
    const data = { items: [], files, dragOperationsMask: 1 };
    const drag = (type) => cdp.send('Input.dispatchDragEvent', { type, x: 600, y: 400, data });
    await page.waitForFunction(() => !document.querySelector('.modal.show'));
    // A steady stream of moves, as from a hand: the overlay the first one shows
    // is a new target, and only a target that took a dragover gets the drop.
    await drag('dragEnter');
    for (let k = 0; k < 8; k++) {
        await drag('dragOver');
        await page.waitForTimeout(30);
    }
    await drag('drop');
    await page.waitForSelector('#dropUploadModal.show', { timeout: 5000 });
    return page.evaluate(() => [document.getElementById('dropUploadFileName').value,
        document.getElementById('dropUploadPath').value]);
};
const upload = () => page.click('#dropUploadForm [type="submit"]');
const bar = () => page.evaluate(() => document.querySelector('.upload-progress-notification')
    ?.textContent.replace(/\s+/g, ' ').trim() || null);
const batchDone = () => page.waitForFunction(() => window.__fm.currentUploadBatch === null
    && !window.__fm._uploadQueues?.size);

await page.evaluate(() => window.__reset());
const three = ['one.txt', 'two.txt', 'three.txt'].map(n => disk(n));
check('§6 three files: the dialog names all three and one folder', await drop(...three),
    ['3: one.txt, two.txt, three.txt', './']);
if (process.env.SHOT) await page.screenshot({ path: `${process.env.SHOT}/drop-many.png` });
await upload();
await batchDone();
check('§6 all three are uploaded', await posts(), ['./one.txt', './two.txt', './three.txt']);
check('§6 one file keeps its own name field', await drop(three[0]), ['one.txt', './one.txt']);
await page.click('#cancelDropUploadBtn');

await page.evaluate(() => {
    window.__reset();
    window.__fm.openInline();
    Object.assign(window.__fm.panes.inline, { type: 'ssh', sessionId: 's1', path: '/srv/demo' });
});
check('§6 with a folder on screen, that is where it goes', await drop(three[0]),
    ['one.txt', '/srv/demo/one.txt']);
await page.click('#cancelDropUploadBtn');
await page.evaluate(() => { window.__fm.panes.inline.sessionId = 'other'; });
check('§6 ...but not the folder of another host', await drop(three[0]), ['one.txt', './one.txt']);
await page.click('#cancelDropUploadBtn');
await page.evaluate(() => window.__fm.closeInline());

for (let k = 0; k < 250; k++) disk(`big/f${k}.txt`);
disk('big/sub/deep.txt');
check('§6 a folder is taken as one', await drop(path.join(dir, 'big')), ['big', './']);
await upload();
await batchDone();
check('§6 every file of a folder of 251 arrives', [(await world('files')).length,
    (await world('files')).includes('./big/sub/deep.txt')], [251, true]);
check('§6 ...and that is what it says', await bar(), 'Upload complete! 251 files uploaded');

for (const n of ['a', 'b', 'c']) disk(`part/${n}`);
await page.evaluate(() => window.__reset(['./part/b'], ['./part/a']));
await drop(path.join(dir, 'part'));
await upload();
await answer('skip');
await batchDone();
check('§6 one refused and one skipped: the bar goes, one message has the numbers',
    [await bar(), await said()],
    [null, ['1 of 3 files uploaded, 1 failed · 1 skipped: Permission denied']]);
await page.evaluate(() => window.__reset([], ['./part']));
await drop(path.join(dir, 'part'));
await upload();
await batchDone();
check('§6 a folder that cannot be made: nothing sent, and it is said', [await posts(), await bar(), await said()],
    [[], null, ['0 of 3 files uploaded, 3 failed: part: Permission denied']]);
await page.evaluate(() => {
    window.__reset();
    window.__server('directory_created', { path: '/srv/new' });
});
check('§6 later messages are shown again', await said(), ['Folder created: /srv/new']);
fs.rmSync(dir, { recursive: true });

if (process.env.SHOT) {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.evaluate(() => window.__reset(['/srv/a', '/srv/b']));
    await pick(['Báo cáo tháng mười hai - bản cuối cùng đã duyệt.docx', 'a']);
    await page.waitForSelector('.fm-conflict-dialog');
    await page.screenshot({ path: `${process.env.SHOT}/conflict-phone.png` });
}
check('§Z no page errors', errors, []);

await browser.close();
server.close();
console.log(`\nupload_streaming_contract: ${pass} passed, ${fail} failed`);
process.exit(fail === 0 ? 0 : 1);
