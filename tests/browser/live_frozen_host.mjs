#!/usr/bin/env node
/*
 * Live gate: a host that stopped answering for a while is usable again once it
 * does (real OpenSSH, whose MaxSessions is what used to run out), and the
 * page's socket is a WebSocket the server knows the owner of.
 *
 *   §1 the page upgrades to a WebSocket, and does so again when only the
 *      remember cookie is left (the Flask session ends after 30 minutes);
 *   §2 a dozen requests time out while the host is frozen. Once it thaws it
 *      confirms every channel they had asked for; those are closed again, so
 *      the host runs no more channels than before and still accepts new ones;
 *   §3 what was typed as it froze reaches the shell, and a reloaded page gets
 *      its terminal back.
 */
import { execFileSync } from 'node:child_process';
import { launch, check, summary, onTarget, W, C, BASE } from './harness_live.mjs';

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const state = { pass: 0, fail: 0, failures: [] };
const ok = check(state);
const docker = (...args) => execFileSync('docker', args, { stdio: 'ignore' });

const transport = (page) => page.waitForFunction(
    () => window.socket.connected && window.socket.io.engine.transport.name === 'websocket',
    null, { timeout: 15000 }).then(() => 'websocket', () => 'not a websocket');

/* One listing over an exec channel: true, or the error the server gave. */
const listing = (page, sid) => page.evaluate((sid) => new Promise(resolve => {
    const done = (value) => {
        window.socket.off('directory_listing', good);
        window.socket.off('error', bad);
        resolve(value);
    };
    const good = () => done(true);
    const bad = (data) => done(data.error);
    window.socket.on('directory_listing', good);
    window.socket.on('error', bad);
    window.socket.emit('list_directory', { session_id: sid, remote_path: '/', transport: 'exec' });
}), sid);

/* The tmux clients the host counts, once they are `wanted` or 20 s passed. */
async function clients(wanted) {
    let seen = -1;
    for (let i = 0; i < 40 && seen !== wanted; i++) {
        if (i) await sleep(500);
        seen = Number(onTarget(W, "tmux list-clients -F '#{client_name}' 2>/dev/null | wc -l"));
    }
    return seen;
}

const { browser, ctx, page } = await launch({ width: 1200, height: 800 });
let sid = null;
let frozen = false;
try {
    // harness login() cannot tick "Remember me".
    await page.goto(`${BASE}/login`, { waitUntil: 'load', timeout: 45000 });
    await page.fill('#username', C.LIVE_USER);
    await page.fill('#password', C.LIVE_PASS);
    await page.check('#remember');
    await Promise.all([
        page.waitForNavigation({ waitUntil: 'load', timeout: 45000 }),
        page.click('button[type="submit"]'),
    ]);
    ok('§1 signed in, the page runs on a WebSocket', await transport(page), 'websocket');

    await page.waitForFunction(() => typeof SessionManager !== 'undefined'
        && SessionManager.initialized && window.socket.connected, null, { timeout: 30000 });
    await page.evaluate((c) => window.socket.emit('ssh_connect', {
        host: c.SSH_HOST, port: Number(c.SSH_PORT), username: c.SSH_USER,
        password: c.SSH_PASS, auth_type: 'password', use_tmux: true,
    }), C);
    sid = await page.waitForFunction(() => Object.values(SessionManager.sessions)
        .find(s => s.connected && s.tmuxSessionName)?.id, null, { timeout: 45000 })
        .then(handle => handle.jsonValue());
    ok('§2 CONTROL: one tmux client, the page', await clients(1), 1);
    ok('§2 CONTROL: a listing over exec works', await listing(page, sid), true);

    docker('pause', W.container);
    frozen = true;
    await page.evaluate((sid) => {
        window.socket.emit('ssh_input', { session_id: sid, data: 'echo typed > /tmp/frozen\r' });
        for (let i = 0; i < 12; i++) {
            window.socket.emit('get_home_directory', { session_id: sid, transport: 'exec' });
        }
    }, sid);
    await sleep(12000); // each of them gives up after 8 s
    docker('unpause', W.container);
    frozen = false;
    await sleep(3000);
    ok('§2 the thawed host accepts a new channel', await listing(page, sid), true);
    ok('§3 what was typed as it froze reached the shell',
        onTarget(W, 'cat /tmp/frozen 2>/dev/null || echo missing').trim(), 'typed');

    await page.reload({ waitUntil: 'load' });
    await page.waitForFunction((sid) => typeof SessionManager !== 'undefined'
        && SessionManager.sessions[sid]?.connected, sid, { timeout: 30000 });
    ok('§3 the reloaded page has its terminal back', await clients(1), 1);

    const cookies = await ctx.cookies();
    await ctx.clearCookies();
    await ctx.addCookies(cookies.filter(c => c.name !== 'sshdeck_session'));
    await page.evaluate(() => { window.socket.disconnect(); window.socket.connect(); });
    ok('§1 with the remember cookie alone it is a WebSocket again',
        await transport(page), 'websocket');
} catch (e) {
    console.log(`PROBE ERROR: ${String(e).slice(0, 400)}`);
    state.fail++;
} finally {
    if (frozen) docker('unpause', W.container);
    if (sid) {
        await page.evaluate((s) => window.socket.emit('ssh_disconnect', { session_id: s }), sid)
            .catch(() => {});
        await sleep(1500);
    }
    await browser.close();
}
summary('live_frozen_host', state);
process.exit(state.fail ? 1 : 0);
