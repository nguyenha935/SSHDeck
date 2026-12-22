#!/usr/bin/env node
/*
 * Live gate: the pages under the policy the server really sends, and the two
 * answers an owner needs when something about a login or a host is wrong.
 *
 *   §1 register, sign-in, the app and Settings run with no inline script
 *      allowed and break no rule of the policy; what the server says with a
 *      page (a flashed message) and the register page's own script still work;
 *   §2 a picture on a remote host is previewed (a blob: address);
 *   §3 a host whose key changed: the connection is refused and the page names
 *      the host and both fingerprints;
 *   §4 "Sign out other devices" in Settings > Account ends the other browser's
 *      login and leaves this one, its remembered login included.
 */
import { launch, login, connectSSH, check, summary, onTarget, W, C, BASE } from './harness_live.mjs';

const state = { pass: 0, fail: 0, failures: [] };
const ok = check(state);
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const KEYS = '/root/kept-host-keys';
const newKeys = (command) => onTarget(W, `${command} && kill -HUP 1`, { root: true });
const fingerprint = () => onTarget(W,
    'ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub', { root: true }).split(' ')[1];

const { browser, ctx, page, pageErrors } = await launch({ width: 1440, height: 900 });
const broken = [];
await ctx.exposeBinding('__policyBroken', (_source, text) => broken.push(text));
await ctx.addInitScript(() => document.addEventListener('securitypolicyviolation',
    e => window.__policyBroken(`${e.violatedDirective} ${e.blockedURI} ${e.sourceFile}:${e.lineNumber}`)));
const toast = (text) => page.waitForFunction((text) => [...document.querySelectorAll('.notification')]
    .map(n => n.textContent).find(t => t.includes(text)), text, { timeout: 45000 })
    .then(handle => handle.jsonValue());
let other = null;
let sid = null;
let keysChanged = false;
try {
    // ── §1 ─────────────────────────────────────────────────────────────────
    const policy = (await fetch(`${BASE}/login`)).headers.get('content-security-policy');
    ok('§1 the policy runs no inline script', /script-src 'self';/.test(policy), true);
    await page.goto(`${BASE}/register`, { waitUntil: 'load' });
    await page.fill('#username', `reg${Date.now() % 1e6}`);
    await page.fill('#password', 'one-password-1');
    await page.fill('#confirm_password', 'another-one');
    ok('§1 register: a mismatch is marked while typing', await page.evaluate(() =>
        [document.getElementById('passwordMatchIndicator').className.includes('no-match'),
            !!document.querySelector('#passwordMatchIndicator use')?.getAttribute('href')
                .endsWith('icons.svg?v=8#icon-circle-alert')]), [true, true]);
    await page.click('#submitBtn');
    ok('§1 register: and stops the form', /\/register$/.test(page.url()), true);
    await page.fill('#confirm_password', 'one-password-1');
    await page.click('#submitBtn');
    ok('§1 the message flashed for the next page is shown',
        await toast('Account created successfully!'), 'Account created successfully!');
    await ctx.clearCookies();

    await page.goto(`${BASE}/login`, { waitUntil: 'load' });
    await page.fill('#username', C.LIVE_USER);
    await page.fill('#password', C.LIVE_PASS);
    await page.check('#remember');
    await Promise.all([page.waitForNavigation({ waitUntil: 'load' }),
        page.click('button[type="submit"]')]);
    await page.goto(`${BASE}/#settings/account`, { waitUntil: 'load' });
    await page.reload({ waitUntil: 'load' });
    ok('§1 Settings opens', await page.isVisible('#signOutOthersBtn'), true);
    await page.keyboard.press('Escape');
    sid = await connectSSH(page);

    // ── §2 ─────────────────────────────────────────────────────────────────
    const picture = await page.screenshot({ clip: { x: 0, y: 0, width: 8, height: 8 } });
    onTarget(W, `echo ${picture.toString('base64')} | base64 -d > ~/dot.png`);
    await page.evaluate(([sid, path]) => window.FilePreview.open(sid, path, 'dot.png'),
        [sid, `/home/${C.SSH_USER}/dot.png`]);
    ok('§2 the picture is drawn', await page.waitForFunction(() => {
        const img = document.getElementById('previewImageElement');
        return img.src && img.complete && img.naturalWidth;
    }, null, { timeout: 20000 }).then(h => h.jsonValue(), () => 'not drawn'), 8);
    await page.click('#closeFilePreviewModal');

    // ── §3 ─────────────────────────────────────────────────────────────────
    const before = fingerprint();
    keysChanged = true;
    newKeys(`mkdir -p ${KEYS} && cp -p /etc/ssh/ssh_host_* ${KEYS}/`
        + ' && rm /etc/ssh/ssh_host_* && ssh-keygen -A >/dev/null');
    const after = fingerprint();
    await sleep(1500);
    await page.evaluate((form) => window.socket.emit('ssh_connect', form), {
        host: C.SSH_HOST, port: Number(C.SSH_PORT), username: C.SSH_USER,
        password: C.SSH_PASS, use_tmux: false, client_request_id: 'changed-key',
    });
    const said = await toast('has changed');
    ok('§3 the page names the host and both fingerprints',
        [`server ${C.SSH_HOST}:${C.SSH_PORT}`, before, after].map(part => said.includes(part)),
        [true, true, true]);
    ok('§3 the keys really differ', before !== after, true);

    // ── §4 ─────────────────────────────────────────────────────────────────
    other = await launch({ width: 390, height: 844, touch: true });
    await login(other.page);
    await page.evaluate(() => window.SettingsView.open('account'));
    await page.click('#signOutOthersBtn');
    ok('§4 the page says it is done', await toast('signed out'), 'Your other devices are signed out.');
    ok('§4 the other browser lost its socket', await other.page.waitForFunction(
        () => window.socket.connected === false, null, { timeout: 10000 }).then(() => true, () => false), true);
    await other.page.goto(BASE, { waitUntil: 'load' });
    ok('§4 and has to sign in again', /\/login/.test(other.page.url()), true);
    ok('§4 this one keeps its socket', await page.evaluate(() => window.socket.connected), true);
    await ctx.clearCookies({ name: 'sshdeck_session' });
    await page.reload({ waitUntil: 'load' });
    ok('§4 and its remembered login', /\/login/.test(page.url()), false);

    ok('§1 nothing broke a rule of the policy', broken, []);
    ok('§Z no page errors', pageErrors, []);
} catch (e) {
    console.log(`PROBE ERROR: ${String(e).slice(0, 600)}`);
    state.fail++;
} finally {
    // The world is shared: the next gate expects the keys it has stored, and no
    // session of this account.
    await page.evaluate(id => window.socket.emit('ssh_disconnect', { session_id: id }), sid)
        .catch(() => {});
    await sleep(1500);
    if (keysChanged) newKeys(`cp -p ${KEYS}/* /etc/ssh/ && rm -r ${KEYS}`);
    await other?.browser.close();
    await browser.close();
}
summary('live_account_security', state);
process.exit(state.fail ? 1 : 0);
