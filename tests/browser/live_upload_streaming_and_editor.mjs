#!/usr/bin/env node
/*
 * Live gate: verifies streaming HTTP POST /api/upload (0-byte file and >2 MB
 * file matching SHA-256 on the real OpenSSH target container) AND WebSocket
 * inline editor `save_file` of a 1.6 MB file (>1 MB, <5 MB MAX_EDITOR_FILE_SIZE)
 * under the 10 MB Engine.IO buffer ceiling.
 */
import crypto from 'node:crypto';
import { launch, login, check, summary, W, C, BASE, onTarget } from './harness_live.mjs';

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const state = { pass: 0, fail: 0, failures: [] };
const ok = check(state);

const { browser, page } = await launch({ width: 1440, height: 900 });
let sid = null;
const remoteDir = `/tmp/sshdeck_live_pr3_${Date.now()}`;

try {
    await login(page);
    const before = await page.evaluate(() => Object.keys(SessionManager.sessions));
    await page.evaluate((cfg) => {
        window.socket.emit('ssh_connect', {
            host: cfg.SSH_HOST, port: Number(cfg.SSH_PORT),
            username: cfg.SSH_USER, password: cfg.SSH_PASS,
            auth_type: 'password', use_tmux: true,
        });
    }, C);
    await page.waitForFunction((before) => Object.values(SessionManager.sessions)
        .some(s => s.connected && !before.includes(s.id)), before, { timeout: 45000 });
    sid = await page.evaluate((before) => Object.values(SessionManager.sessions)
        .find(s => s.connected && !before.includes(s.id)).id, before);
    ok('§1 live SSH session connected', Boolean(sid), true);
    onTarget(W, `mkdir -p ${remoteDir}`);

    // §2 Upload 0-byte file via POST /api/upload
    const resZero = await page.evaluate(async ([sessionId, path]) => {
        const fd = new FormData();
        fd.append('file', new File([], 'zero.txt'));
        fd.append('file_size', '0');
        fd.append('session_id', sessionId);
        fd.append('remote_path', path);
        fd.append('socket_sid', window.socket?.id || '');
        const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
        const r = await fetch('/api/upload', {
            method: 'POST', body: fd, headers: csrf ? { 'X-CSRFToken': csrf } : {},
            credentials: 'same-origin',
        });
        return { status: r.status, body: await r.json() };
    }, [sid, `${remoteDir}/zero.txt`]);
    const zeroSize = onTarget(W, `stat -c '%s' ${remoteDir}/zero.txt`).trim();
    ok('§2 0-byte HTTP upload succeeds and creates 0-byte remote file',
        [resZero.status, resZero.body?.success, zeroSize], [200, true, '0']);

    // §3 Upload 2.2 MB binary file via POST /api/upload and verify SHA-256 on target
    const bigBytes = crypto.randomBytes(2_200_000);
    const expectedSha = crypto.createHash('sha256').update(bigBytes).digest('hex');
    const resBig = await page.evaluate(async ([sessionId, path, b64]) => {
        const bin = atob(b64);
        const arr = new Uint8Array(bin.length);
        for (let i = 0; i < bin.length; i++) arr[i] = bin.charCodeAt(i);
        const fd = new FormData();
        fd.append('file', new File([arr], 'big.bin'));
        fd.append('file_size', String(arr.byteLength));
        fd.append('session_id', sessionId);
        fd.append('remote_path', path);
        fd.append('socket_sid', window.socket?.id || '');
        const csrf = document.querySelector('meta[name="csrf-token"]')?.content || '';
        const r = await fetch('/api/upload', {
            method: 'POST', body: fd, headers: csrf ? { 'X-CSRFToken': csrf } : {},
            credentials: 'same-origin',
        });
        return { status: r.status, body: await r.json() };
    }, [sid, `${remoteDir}/big.bin`, bigBytes.toString('base64')]);
    const remoteSha = onTarget(W, `sha256sum ${remoteDir}/big.bin`).trim().split(/\s+/)[0];
    ok('§3 2.2 MB streaming upload succeeds and matches remote SHA-256',
        [resBig.status, resBig.body?.success, remoteSha === expectedSha],
        [200, true, true]);

    // §4 Inline editor save_file over WebSocket for 1.6 MB (>1 MB, <5 MB MAX_EDITOR_FILE_SIZE)
    const editText = 'L'.repeat(1_600_000) + '\n';
    const expectedEditSha = crypto.createHash('sha256').update(editText).digest('hex');
    const saveRes = await page.evaluate(([sessionId, path, content]) => new Promise((resolve) => {
        const done = (okFlag) => (data) => {
            if (okFlag && data?.path !== path) return;
            window.socket.off('file_saved', onOk);
            window.socket.off('error', onErr);
            resolve({ ok: okFlag, data });
        };
        const onOk = done(true);
        const onErr = done(false);
        window.socket.on('file_saved', onOk);
        window.socket.on('error', onErr);
        window.socket.emit('save_file', { session_id: sessionId, path, content });
    }), [sid, `${remoteDir}/editor_1_6mb.txt`, editText]);
    const remoteEditSha = saveRes.ok
        ? onTarget(W, `sha256sum ${remoteDir}/editor_1_6mb.txt`).trim().split(/\s+/)[0]
        : '';
    ok('§4 inline editor save_file (1.6 MB) succeeds under 10 MB Engine.IO cap',
        [saveRes.ok, remoteEditSha === expectedEditSha], [true, true]);
} catch (e) {
    console.log(`PROBE ERROR: ${String(e).slice(0, 400)}`);
    state.fail++;
} finally {
    try { onTarget(W, `rm -rf ${remoteDir}`); } catch {}
    if (sid) {
        await page.evaluate((s) => window.socket.emit('ssh_disconnect', { session_id: s }), sid).catch(() => {});
        await sleep(500);
    }
    await browser.close();
}
summary('live_upload_streaming_and_editor', state);
process.exit(state.fail ? 1 : 0);
