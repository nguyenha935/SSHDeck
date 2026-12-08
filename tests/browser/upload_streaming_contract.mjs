#!/usr/bin/env node
/*
 * Browser contract for streaming HTTP uploads:
 *   §1 FileTransferManager.uploadFile posts FormData with file_size + socket_sid
 *      to /api/upload, emits zero WebSocket upload_file frames, and hides
 *      #uploadProgress + shows error toast when HTTP returns 413/500 or rejects.
 *   §2 SFTPFileManager.uploadDirectoryToSSH awaits create_directory fm_result
 *      BEFORE sending child file POSTs to /api/upload, and queues files serially.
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
page.on('pageerror', e => errors.push(String(e)));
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
    const fm = new SFTPFileManager(window.socket);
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
            createReader: () => ({
                readEntries: (cb) => cb([mkFileEntry('a.txt', 'aaa'), mkFileEntry('b.txt', 'bbb')]),
            }),
        };
        await fm.uploadDirectoryToSSH(dirEntry, '/tmp', 'sess-1');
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
check('§Z no page errors', errors, []);

await browser.close();
server.close();
console.log(`\nupload_streaming_contract: ${pass} passed, ${fail} failed`);
process.exit(fail === 0 ? 0 : 1);
