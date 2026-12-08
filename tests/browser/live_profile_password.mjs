#!/usr/bin/env node
/*
 * Live gate: a profile that saved its password connects in one step against
 * a real OpenSSH host, and a live Reconnect of that session needs no form
 * (OWNER RULING 2026-12-08).
 *
 *   §1 save_profile with a password: the ack and the reloaded profile list
 *      carry has_password, never the password;
 *   §2 launchProfileForPane connects for real; no frame the page sends
 *      carries the password;
 *   §3 Reconnect of the live session swaps the transport without the form;
 *   §4 forgetting the password brings the form back (password_required).
 */
import { launch, login, check, summary, C } from './harness_live.mjs';

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const state = { pass: 0, fail: 0, failures: [] };
const ok = check(state);

// Every payload the page hands to socket.emit, recorded before it is sent.
const RECORD = () => {
    if (window.__sentWrapped) return;
    window.__sentWrapped = true;
    window.__sent = [];
    const emit = window.socket.emit.bind(window.socket);
    window.socket.emit = (name, ...rest) => {
        window.__sent.push({ name, payload: JSON.stringify(rest[0] ?? null) });
        return emit(name, ...rest);
    };
};

const saveProfile = (page, payload) => page.evaluate((payload) => new Promise(resolve => {
    window.socket.emit('save_profile', payload, resolve);
}), payload);

const { browser, page } = await launch({ width: 1440, height: 900 });
let sid = null;
let profileId = null;
try {
    await login(page);
    const saved = await saveProfile(page, {
        name: 'Live saved password', host: C.SSH_HOST, port: Number(C.SSH_PORT),
        username: C.SSH_USER, auth_type: 'password', password: C.SSH_PASS,
    });
    profileId = saved?.profile?.id;
    ok('§1 the save succeeds and reports has_password',
        [saved?.success, saved?.profile?.has_password], [true, true]);
    ok('§1 the ack never carries the password',
        JSON.stringify(saved).includes(C.SSH_PASS), false);

    await page.reload({ waitUntil: 'load' });
    await page.waitForFunction((id) => typeof ProfileManager !== 'undefined'
        && ProfileManager.getProfile(id), profileId, { timeout: 30000 });
    const listed = await page.evaluate((id) => ProfileManager.getProfile(id), profileId);
    ok('§1 the reloaded list says saved, without the password',
        [listed.has_password, JSON.stringify(listed).includes(C.SSH_PASS),
            'password_enc' in listed], [true, false, false]);

    await page.evaluate(RECORD);
    const before = await page.evaluate(() => Object.keys(SessionManager.sessions));
    await page.evaluate((id) => window.launchProfileForPane(id, 0), profileId);
    await page.waitForFunction((before) => Object.values(SessionManager.sessions)
        .some(s => s.connected && !before.includes(s.id)), before, { timeout: 45000 });
    sid = await page.evaluate((before) => Object.values(SessionManager.sessions)
        .find(s => s.connected && !before.includes(s.id)).id, before);
    ok('§2 one tap on the profile connects for real', Boolean(sid), true);
    const sent = await page.evaluate(() => window.__sent);
    const connect = sent.find(f => f.name === 'ssh_connect');
    ok('§2 ssh_connect names the profile', JSON.parse(connect.payload).profile_id, profileId);
    ok('§2 no frame the page sent carries the password',
        sent.some(f => f.payload.includes(C.SSH_PASS)), false);

    const swap = (id) => page.evaluate((id) => new Promise(resolve => {
        const done = (name) => (data) => {
            if (data?.session_id !== id) return;
            window.socket.off('ssh_reconnected', ok1);
            window.socket.off('ssh_reconnect_failed', bad);
            resolve({ name, code: data.code || null });
        };
        const ok1 = done('ssh_reconnected');
        const bad = done('ssh_reconnect_failed');
        window.socket.on('ssh_reconnected', ok1);
        window.socket.on('ssh_reconnect_failed', bad);
        window.socket.emit('ssh_reconnect', { session_id: id });
    }), id);
    ok('§3 Reconnect swaps the transport with the saved password',
        await swap(sid), { name: 'ssh_reconnected', code: null });
    ok('§3 the session is still connected under its id',
        await page.evaluate((id) => SessionManager.sessions[id]?.connected, sid), true);

    const forgot = await saveProfile(page, {
        id: profileId, name: 'Live saved password', host: C.SSH_HOST,
        port: Number(C.SSH_PORT), username: C.SSH_USER, auth_type: 'password',
        clear_password: true,
    });
    ok('§4 forgetting the password is saved', forgot?.profile?.has_password, false);
    await sleep(3000);
    ok('§4 without it Reconnect asks for the password again',
        await swap(sid), { name: 'ssh_reconnect_failed', code: 'password_required' });
    ok('§4 and the session keeps running', await page.evaluate(
        (id) => SessionManager.sessions[id]?.connected, sid), true);
} catch (e) {
    console.log(`PROBE ERROR: ${String(e).slice(0, 400)}`);
    state.fail++;
} finally {
    if (sid) {
        await page.evaluate((s) => window.socket.emit('ssh_disconnect', { session_id: s }), sid);
        await sleep(1500);
    }
    if (profileId) {
        await page.evaluate((id) => window.socket.emit('delete_profile', { profile_id: id }),
            profileId).catch(() => {});
        await sleep(500);
    }
    await browser.close();
}
summary('live_profile_password', state);
process.exit(state.fail ? 1 : 0);
