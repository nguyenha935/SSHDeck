#!/usr/bin/env node
/*
 * Live gate: downloads against a real OpenSSH host, through the real browser.
 *
 *   §1 a 40 MB file arrives whole while keys typed in the terminal are still
 *      echoed at once and the Files listing still answers;
 *   §2 a folder with a pipe, a device, a locked file and a link arrives as a
 *      ZIP that names them, and its rows close by their own outcome;
 *   §3 an image preview is drawn from the link, and takes it once;
 *   §4 closing the SSH session ends a running download on the host too;
 *   §5 a 2 MB upload still arrives whole.
 */
import crypto from 'node:crypto';
import fs from 'node:fs';
import { execFileSync } from 'node:child_process';
import { launch, login, connectSSH, settle, check, num, summary, W, C, onTarget } from './harness_live.mjs';

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const state = { pass: 0, fail: 0, failures: [] };
const ok = check(state);
const DIR = `/home/${C.SSH_USER}/dl`;
const sha = (data) => crypto.createHash('sha256').update(data).digest('hex');
const saved = async (download) => fs.readFileSync(await download.path());

onTarget(W, `mkdir -p ${DIR}/proj/sub && cd ${DIR}
    head -c 41943040 /dev/urandom > big.bin
    echo hello > proj/a.txt; echo deep > proj/sub/b.txt
    echo secret > proj/locked.txt; chmod 000 proj/locked.txt
    mkfifo proj/pipe; ln -s /etc proj/link`);
onTarget(W, `mknod ${DIR}/proj/zero c 1 5; chmod 666 ${DIR}/proj/zero
    chown -R ${C.SSH_USER}: ${DIR} 2>/dev/null; true`, { root: true });
fs.writeFileSync('/tmp/sshdeck-live-dot.svg',
    '<svg xmlns="http://www.w3.org/2000/svg" width="8" height="8"><rect width="8" height="8"/></svg>');
execFileSync('docker', ['cp', '/tmp/sshdeck-live-dot.svg', `${W.container}:${DIR}/Ảnh đẹp.svg`]);
onTarget(W, `chmod 644 '${DIR}/Ảnh đẹp.svg'`, { root: true });
fs.rmSync('/tmp/sshdeck-live-dot.svg');

const { browser, page, pageErrors } = await launch({ width: 1440, height: 900 });
try {
    await login(page);
    const sid = await connectSSH(page);
    await settle(page, sid);
    await page.evaluate(() => window.openFileManager());
    await page.waitForFunction(() => window.sftpFileManager?.panes.inline?.files?.length > 0);
    const list = (path) => page.evaluate((path) => {
        const fm = window.sftpFileManager;
        fm.navigatePaneTo('inline', path);
        const started = performance.now();
        return new Promise(resolve => {
            const poll = () => {
                const s = fm.panes.inline;
                if (s.path === path && !s.loading) resolve(Math.round(performance.now() - started));
                else if (s.error || performance.now() - started > 15000) resolve(s.error || 'no listing');
                else setTimeout(poll, 20);
            };
            poll();
        });
    }, path);
    const press = (names) => page.evaluate((names) => {
        const fm = window.sftpFileManager;
        const s = fm.panes.inline;
        fm.activePane = 'inline';
        s.selected = new Set(names.map(n => s.files.findIndex(f => f.name === n)));
        fm.downloadSelected();
    }, names);
    const rows = () => page.evaluate(() => window.sftpFileManager.transferQueue
        .map(t => [t.filename, t.status]));
    const ended = (n) => page.waitForFunction((n) => window.sftpFileManager.transferQueue
        .filter(t => ['complete', 'error', 'cancelled'].includes(t.status)).length >= n, n, { timeout: 60000 });
    await list(DIR);

    // §1
    let arrives = page.waitForEvent('download');
    const started = Date.now();
    await press(['big.bin']);
    const big = await arrives;
    const echo = await page.evaluate((sid) => new Promise(resolve => {
        const t = performance.now();
        const seen = (d) => {
            if (d.session_id !== sid) return;
            window.socket.off('ssh_output', seen);
            resolve(Math.round(performance.now() - t));
        };
        window.socket.on('ssh_output', seen);
        window.socket.emit('ssh_input', { session_id: sid, data: 'x' });
        setTimeout(() => resolve('no echo'), 10000);
    }), sid);
    const listed = await list(`${DIR}/proj`);
    const meanwhile = await rows();
    await ended(1);
    num('§1 echo ms', echo); num('§1 listing ms', listed); num('§1 40 MB ms', Date.now() - started);
    ok('§1 the download is still running after both', meanwhile, [['big.bin', 'active']]);
    ok('§1 a key is echoed within a second meanwhile', echo < 1000, true);
    ok('§1 a folder opens within two seconds meanwhile', listed < 2000, true);
    ok('§1 the file is the one on the host', sha(await saved(big)),
        onTarget(W, `sha256sum ${DIR}/big.bin`).split(' ')[0]);
    ok('§1 its row is done', await rows(), [['big.bin', 'complete']]);

    // §2
    await press(['locked.txt', 'a.txt']);
    await ended(3);
    ok('§2 the locked file fails, the other arrives', (await rows()).slice(1),
        [['locked.txt', 'error'], ['a.txt', 'complete']]);
    await list(DIR);
    arrives = page.waitForEvent('download');
    await press(['proj']);
    const zip = await arrives;
    await ended(4);
    ok('§2 the ZIP has the folder\'s name', zip.suggestedFilename(), 'proj.zip');
    const file = await zip.path();
    ok('§2 it holds what could be read, and the list of the rest',
        execFileSync('unzip', ['-Z1', file]).toString().trim().split('\n').sort(),
        ['proj/', 'proj/_sshdeck_skipped.txt', 'proj/a.txt', 'proj/sub/', 'proj/sub/b.txt']);
    execFileSync('unzip', ['-tq', file]);
    const left = execFileSync('unzip', ['-p', file, 'proj/_sshdeck_skipped.txt']).toString();
    ok('§2 the list names the link, the pipe, the device and the locked file',
        ['link', 'pipe', 'zero', 'locked.txt'].map(n => left.includes(`proj/${n}'`)), [true, true, true, true]);

    // §3
    await page.evaluate(([sid, dir]) => window.FilePreview.open(sid, `${dir}/Ảnh đẹp.svg`, 'Ảnh đẹp.svg'), [sid, DIR]);
    await page.waitForFunction(() => document.getElementById('previewImageElement').naturalWidth === 8);
    const src = await page.evaluate(() => document.getElementById('previewImageElement').src);
    ok('§3 the picture is drawn; its link works no second time',
        [src.includes('/api/files/download/'), (await page.request.get(src)).status()], [true, 404]);
    await page.evaluate(() => window.FilePreview.close());

    // §5 (before §4 closes the session)
    const bytes = crypto.randomBytes(2_000_000);
    await page.setInputFiles('#fmInlineUploadInput',
        { name: 'up.bin', mimeType: 'application/octet-stream', buffer: bytes });
    await page.waitForFunction(() => window.sftpFileManager.transferQueue
        .some(t => t.type === 'upload' && t.status === 'complete'), null, { timeout: 30000 });
    ok('§5 the upload is the file', onTarget(W, `sha256sum ${DIR}/up.bin`).split(' ')[0], sha(bytes));

    // §4
    onTarget(W, `head -c 100000000 /dev/zero > ${DIR}/slow.bin`);
    await list(DIR);
    await press(['slow.bin']);
    await page.waitForEvent('download');
    const channels = () => Number(onTarget(W, 'pgrep -c sftp-server || true', { root: true }));
    const during = channels();
    await page.evaluate((s) => window.socket.emit('ssh_disconnect', { session_id: s }), sid);
    for (let i = 0; i < 40 && channels() > 0; i++) await sleep(250);
    ok('§4 its channel is one more than the listing\'s, and none is left on the host',
        [during, channels()], [2, 0]);
    ok('§Z no page errors', pageErrors, []);
} catch (e) {
    console.log(`PROBE ERROR: ${String(e).slice(0, 600)}`);
    state.fail++;
} finally {
    await browser.close();
}
summary('live_downloads', state);
process.exit(state.fail ? 1 : 0);
