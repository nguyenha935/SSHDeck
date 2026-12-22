#!/usr/bin/env node
/*
 * Live gate: a session ends when its shell does, and a Reconnect through the
 * password form leaves exactly one session behind.
 *
 *   §1 Reconnect of a live tmux session through the form keeps its id, its
 *      tmux session and the program in it, and the host and the server hold
 *      one connection for it, also after a reload;
 *   §2 the same for a plain shell: one connection, one session;
 *   §3 `exit` ends the session: one message, the chip goes, nothing attaches
 *      again, and a reload offers nothing;
 *   §4 closing a session whose tmux ended unseen says nothing was kept.
 */
import { launch, login, connectSSH, check, summary, C, W, onTarget } from './harness_live.mjs';

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const state = { pass: 0, fail: 0, failures: [] };
const ok = check(state);

const { browser, page, pageErrors } = await launch({ width: 1440, height: 900 });

// Counts what the server says, and keeps every toast.
const WATCH = () => {
    window.__seen = {};
    window.__toasts = [];
    ['view_closed', 'view_attached', 'view_error', 'ssh_session_kept', 'ssh_session_removed'].forEach(
        name => window.socket.on(name, () => { window.__seen[name] = (window.__seen[name] || 0) + 1; }));
    const toast = window.showNotification;
    window.showNotification = (m, ...rest) => { window.__toasts.push(m); toast(m, ...rest); };
};
// Interactive logins only: the server's own exec channels come and go.
const connections = () => Number(onTarget(W,
    `ps -eo args | grep -c "^sshd.*: ${C.SSH_USER}\\b" || true`).trim());
const tmuxSessions = () => onTarget(W, 'tmux ls -F "#{session_name}" 2>/dev/null || true')
    .split('\n').filter(Boolean);
const held = () => page.evaluate(() => Object.values(SessionManager.sessions)
    .map(s => [s.id, s.connected, s.tmuxSessionName]));
const onServer = () => page.evaluate(() => new Promise(resolve => {
    window.socket.once('sessions_list', d => resolve((d.sessions || []).map(s => s.session_id)));
    window.socket.emit('get_sessions');
}));
const type = async (text) => {
    await page.evaluate(() => SessionManager.focusActivePane());
    await page.keyboard.type(text);
    await page.keyboard.press('Enter');
};
const reload = async () => {
    await page.reload({ waitUntil: 'load' });
    await page.waitForFunction(() => typeof SessionManager !== 'undefined'
        && SessionManager.initialized && window.socket.connected, null, { timeout: 30000 });
    await sleep(2500);
    await page.evaluate(WATCH);
};
const reconnectThroughForm = async (sid) => {
    await page.evaluate((id) => SessionManager.requestReconnect(id), sid);
    await page.click('#sessionConfirmAccept');
    await page.waitForSelector('#passwordInput', { state: 'visible' });
    await page.fill('#passwordInput', C.SSH_PASS);
    await page.click('#connectBtn');
    await page.waitForFunction(() => !document.getElementById('connectionModal')
        .classList.contains('show'), null, { timeout: 45000 });
    await sleep(1500);
};

try {
    await login(page);
    await page.evaluate(WATCH);

    const sid = await connectSSH(page);
    const tmux = (await held())[0][2];
    await type('sleep 4242 &');
    await sleep(800);
    const before = connections();
    await reconnectThroughForm(sid);
    ok('§1 the session keeps its id and its tmux session', await held(), [[sid, true, tmux]]);
    ok('§1 the server holds one session for it', await onServer(), [sid]);
    ok('§1 the host holds as many connections as before', connections(), before);
    ok('§1 the program in it still runs',
        onTarget(W, 'pgrep -fc "sleep 4242" || true').trim() !== '0', true);
    await type('echo SWAPPED-$((40+2))');
    await page.waitForFunction((id) => {
        const b = TerminalManager.terminals[id].buffer.active;
        for (let i = 0; i < b.length; i++) {
            if (b.getLine(i)?.translateToString(true).startsWith('SWAPPED-42')) return true;
        }
        return false;
    }, sid, { timeout: 15000 }).catch(() => {});
    ok('§1 and its terminal answers', await page.evaluate((id) => {
        const b = TerminalManager.terminals[id].buffer.active;
        return Array.from({ length: b.length }, (_, i) => b.getLine(i)?.translateToString(true))
            .some(line => line?.startsWith('SWAPPED-42'));
    }, sid), true);
    await reload();
    ok('§1 a reload shows one chip', await held(), [[sid, true, tmux]]);

    await page.click('#newConnectionBtn');
    await page.uncheck('#useTmuxCheck');
    await page.click('#cancelConnectionBtn');
    const plain = await connectSSH(page);
    ok('§2 a plain shell', (await held()).find(s => s[0] === plain), [plain, true, null]);
    const two = connections();
    await reconnectThroughForm(plain);
    ok('§2 the plain shell keeps its id', (await held()).map(s => s[0]).sort(), [sid, plain].sort());
    ok('§2 the server holds two sessions, the host as many connections as before',
        [(await onServer()).length, connections()], [2, two]);
    await page.evaluate((id) => SessionManager.closeSession(id), plain);
    await sleep(800);

    await page.evaluate((id) => { SessionManager.switchSession(id); }, sid);
    await sleep(1500);
    await page.evaluate(() => { window.__seen = {}; window.__toasts.length = 0; });
    await type('exit');
    await sleep(5000);
    const seen = await page.evaluate(() => window.__seen);
    ok('§3 the chip is gone and the host has no tmux session', [await held(), tmuxSessions()], [[], []]);
    ok('§3 one message names the end', await page.evaluate(() => window.__toasts),
        [`"${C.SSH_USER}@${C.SSH_HOST}" ended: its shell exited.`]);
    ok('§3 nothing attached again', [seen.view_attached || 0, seen.view_closed || 0, seen.view_error || 0], [0, 0, 0]);
    await reload();
    ok('§3 a reload offers nothing', [await held(), await onServer()], [[], []]);

    await page.click('#newConnectionBtn');
    await page.check('#useTmuxCheck');
    await page.click('#cancelConnectionBtn');
    const unseen = await connectSSH(page);
    await page.waitForFunction((id) => TerminalManager.views[id] === 'attached', unseen,
        { timeout: 15000 });
    // Watched by nobody, so nothing tells the server that it ended.
    await page.evaluate((id) => {
        TerminalManager.attachView = () => false;
        TerminalManager.detachViews([id]);
    }, unseen);
    await sleep(800);
    onTarget(W, `tmux kill-session -t ${(await held())[0][2]}`);
    await page.evaluate((id) => { window.__toasts.length = 0; SessionManager.closeSession(id); }, unseen);
    await sleep(1500);
    ok('§4 Close reports a close, and keeps nothing', [
        await page.evaluate(() => [window.__seen.ssh_session_kept || 0, window.__toasts]), await held()],
        [[0, ['Session disconnected: User requested disconnect']], []]);
    ok('§Z no page errors', pageErrors, []);
} catch (e) {
    console.log(`PROBE ERROR: ${String(e.stack || e).slice(0, 700)}`);
    state.fail++;
} finally {
    await browser.close();
}
summary('live_session_end_and_swap', state);
process.exit(state.fail ? 1 : 0);
