#!/usr/bin/env node
/*
 * Live gate: POST /logout revokes only the logging-out browser (even after
 * flask.session expiry + remember_token self-heal), leaves another device live,
 * and preserves the remote tmux session when the last device signs out
 * (OWNER RULING 2026-09-19, Q1-A).
 */
import { launch, check, summary, W, C, BASE, onTarget } from './harness_live.mjs';

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const state = { pass: 0, fail: 0, failures: [] };
const ok = check(state);

async function loginRemember(page) {
    await page.goto(`${BASE}/login`, { waitUntil: 'load', timeout: 45000 });
    await page.fill('#username', C.LIVE_USER);
    await page.fill('#password', C.LIVE_PASS);
    await page.check('#remember');
    await Promise.all([
        page.waitForNavigation({ waitUntil: 'load', timeout: 45000 }),
        page.click('button[type="submit"]'),
    ]);
    await page.waitForFunction(
        () => typeof SessionManager !== 'undefined'
            && typeof TerminalManager !== 'undefined'
            && window.socket && window.socket.connected,
        null, { timeout: 30000 });
}

const devA = await launch({ width: 1440, height: 900 });
const devB = await launch({ width: 1440, height: 900 });
let sid = null;
let tmuxName = null;

try {
    await loginRemember(devA.page);
    await loginRemember(devB.page);

    const cookiesA = await devA.ctx.cookies();
    const cookiesB = await devB.ctx.cookies();
    const bidA = cookiesA.find(c => c.name === 'sshdeck_browser_id');
    const bidB = cookiesB.find(c => c.name === 'sshdeck_browser_id');
    ok('§1 both browsers receive distinct HttpOnly sshdeck_browser_id cookies',
        [Boolean(bidA?.httpOnly), Boolean(bidB?.httpOnly), bidA?.value !== bidB?.value],
        [true, true, true]);

    // Open a real tmux SSH session on Device A.
    const before = await devA.page.evaluate(() => Object.keys(SessionManager.sessions));
    await devA.page.evaluate((cfg) => {
        window.socket.emit('ssh_connect', {
            host: cfg.SSH_HOST, port: Number(cfg.SSH_PORT),
            username: cfg.SSH_USER, password: cfg.SSH_PASS,
            auth_type: 'password', use_tmux: true,
        });
    }, C);
    await devA.page.waitForFunction((before) => Object.values(SessionManager.sessions)
        .some(s => s.connected && s.tmuxSessionName && !before.includes(s.id)),
        before, { timeout: 45000 });
    const info = await devA.page.evaluate((before) => {
        const s = Object.values(SessionManager.sessions)
            .find(x => x.connected && x.tmuxSessionName && !before.includes(x.id));
        return { id: s.id, tmux: s.tmuxSessionName };
    }, before);
    sid = info.id;
    tmuxName = info.tmux;
    ok('§1 tmux session opened on live target', Boolean(sid && tmuxName), true);

    // Wait for Device B to receive the announced session.
    await devB.page.waitForFunction((id) => Boolean(SessionManager.sessions[id]?.connected),
        sid, { timeout: 30000 });

    // Write a unique sentinel into the tmux session.
    const sentinel = `LOGOUT_SURVIVAL_${Date.now()}`;
    await devA.page.evaluate(([id, cmd]) => {
        window.socket.emit('ssh_input', { session_id: id, data: cmd });
    }, [sid, `echo ${sentinel}\r`]);
    await sleep(1000);

    // QA #1: expire flask.session on Device A (keeping remember_token + sshdeck_browser_id)
    // and force socket reconnect so it self-heals via remember_token.
    await devA.ctx.clearCookies({ name: 'sshdeck_session' });
    await devA.page.evaluate(() => { window.socket.disconnect(); window.socket.connect(); });
    await devA.page.waitForFunction(() => window.socket && window.socket.connected,
        null, { timeout: 20000 });
    await sleep(500);

    // Click Logout on Device A (open #accountBtnHeader menu first, then #logoutBtn).
    await devA.page.click('#accountBtnHeader');
    await devA.page.waitForSelector('#logoutBtn', { state: 'visible', timeout: 10000 });
    await Promise.all([
        devA.page.waitForNavigation({ waitUntil: 'load', timeout: 30000 }),
        devA.page.click('#logoutBtn'),
    ]);
    ok('§2 Device A lands on /login after logout', /\/login/.test(devA.page.url()), true);
    const afterLogoutCookiesA = await devA.ctx.cookies();
    ok('§2 Device A sshdeck_browser_id cookie is cleared',
        afterLogoutCookiesA.some(c => c.name === 'sshdeck_browser_id'), false);

    // Device B must still be connected and able to talk to the live session.
    await sleep(1000);
    const devBConnected = await devB.page.evaluate((id) => ({
        sock: Boolean(window.socket?.connected),
        sess: Boolean(SessionManager.sessions[id]?.connected),
    }), sid);
    ok('§3 Device B stays connected while Device A logged out',
        [devBConnected.sock, devBConnected.sess], [true, true]);

    // Now Device B (last device) logs out too.
    await devB.page.click('#accountBtnHeader');
    await devB.page.waitForSelector('#logoutBtn', { state: 'visible', timeout: 10000 });
    await Promise.all([
        devB.page.waitForNavigation({ waitUntil: 'load', timeout: 30000 }),
        devB.page.click('#logoutBtn'),
    ]);
    ok('§4 Device B lands on /login after logout', /\/login/.test(devB.page.url()), true);
    await sleep(1000);

    // Verify directly on the OpenSSH target container that the tmux session STILL EXISTS!
    const tmuxList = onTarget(W, `tmux list-sessions -F '#{session_name}' 2>&1 || true`);
    ok('§4 remote tmux session survives last-device logout',
        tmuxList.includes(tmuxName), true);

    // Log back in on Device B and verify the persistent session is offered back.
    await loginRemember(devB.page);
    await devB.page.waitForFunction(
        (name) => Object.values(SessionManager.sessions).some(
            s => s.tmuxSessionName === name && s.isPersistentCandidate),
        tmuxName, { timeout: 30000 });
    ok('§5 signing back in offers the surviving tmux session', true, true);
} catch (e) {
    console.log(`PROBE ERROR: ${String(e).slice(0, 400)}`);
    state.fail++;
} finally {
    if (tmuxName) {
        try { onTarget(W, `tmux kill-session -t ${tmuxName} 2>/dev/null || true`); } catch {}
    }
    await devA.browser.close();
    await devB.browser.close();
}
summary('live_logout_tmux_survival', state);
process.exit(state.fail ? 1 : 0);
