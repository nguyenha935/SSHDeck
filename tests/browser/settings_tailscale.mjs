#!/usr/bin/env node
/*
 * SETTINGS → TAILSCALE (settings-tailscale.js): a tailnet of the account's own.
 * The server's answers are this gate's; tests/test_user_tailscale.py has the
 * server side.
 *
 * Sections:
 *   §1  not connected: one button; it asks the server and nothing else can be
 *       pressed until the answer; then the login page is a link of its own
 *       tab, its address can be copied, Cancel takes it back
 *   §2  the server says the login is done: the machines, those online first as
 *       they came; a name is text whatever it is; showing the section again
 *       asks for the machines as they are now
 *   §3  a machine's button opens the connection form for it, with Tailscale SSH
 *       where the machine has it; one that is offline has none
 *   §4  the form says when a host goes through the tailnet, by name, full name
 *       and address; the login method is there while the tailnet is
 *   §5  Disconnect asks first; Cancel sends nothing; what Tailscale could not
 *       be told is said
 *   §6  the login has ended, the administrator has not let it in, and why
 *       something did not work, in the reader's language
 *   §6b a login Tailscale wants confirmed: a notice whose button opens
 *       Tailscale's page and no other, gone with the answer; a refusal says why
 *   §7  a server that offers none has neither the section nor its script
 *   §8  a phone and a desktop: nothing cut or wider than the screen, controls a
 *       44 px target, in every state and in the languages with the longest words
 *   §Z  no page errors
 *
 * Run: node tests/browser/settings_tailscale.mjs   (from source/)
 */
import { chromium } from 'playwright';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(import.meta.dirname, '../..');
let pass = 0;
let fail = 0;
function check(label, actual, expected) {
    const a = JSON.stringify(actual);
    const e = JSON.stringify(expected);
    if (a === e) {
        pass++;
        console.log(`PASS  ${label}`);
    } else {
        fail++;
        console.log(`FAIL  ${label}\n        expected ${e}\n        actual   ${a}`);
    }
}

const MIME = {
    '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml',
    '.json': 'application/json', '.woff2': 'font/woff2', '.png': 'image/png',
};

// The page of an account that is no administrator, on a server that offers a
// tailnet of one's own or does not, as Jinja would render it.
function renderTemplate(offered) {
    let html = fs.readFileSync(path.join(ROOT, 'templates/index.html'), 'utf8');
    const without = condition => {
        html = html.replace(new RegExp(`\\{%\\s*if ${condition}\\s*%\\}[\\s\\S]*?\\{%\\s*endif\\s*%\\}`, 'g'), '');
    };
    html = html.replace(/\{% if not tailscale_ssh_allowed %\} data-own\{% endif %\}/g, '');
    without('current_user\\.is_admin');
    without('tailscale_ssh_allowed or own_tailscale_signed_in');
    if (!offered) without('own_tailscale_offered');
    html = html.replace(/\{\{\s*current_user\.username\s*\}\}/g, 'pwuser');
    html = html.replace(/\{\{\s*url_for\('static',\s*filename='([^']+)'\)\s*\}\}/g, '/static/$1');
    html = html.replace(/\{\{\s*url_for\('([a-z_.]+)'\)\s*\}\}/g, '/$1');
    html = html.replace(/\{%[^%]*%\}/g, '');
    html = html.replace(/\{\{[^{}]*\|\s*tojson\s*\}\}/g, '[]');
    html = html.replace(/\{\{\s*theme(\s*\|\s*default\([^)]*\))?\s*\}\}/g, 'glass');
    return html.replace(/\{\{[^}]*\}\}/g, '');
}

const pages = { offered: renderTemplate(true), none: renderTemplate(false) };
const server = await new Promise(resolve => {
    const s = http.createServer((req, res) => {
        const rel = decodeURIComponent(req.url.split('?')[0]);
        if (rel === '/' || rel === '/index.html') {
            res.writeHead(200, { 'Content-Type': MIME['.html'] });
            res.end(req.url.includes('offer=none') ? pages.none : pages.offered);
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
const browser = await chromium.launch();


/* A socket.io stand-in. `__answers` holds what the server says to each event;
 * an event without an answer there is never answered. */
const INIT = `
    const noop = () => {};
    window.__emits = []; window.__handlers = {}; window.__toasts = []; window.__copied = [];
    window.__answers = { tailscale_state: { state: 'off', machines: [] } };
    window.socket = {
        connected: false, connect: noop, off: noop, onAny: noop, onAnyOutgoing: noop,
        offAny: noop, offAnyOutgoing: noop,
        io: { on: noop, engine: { transport: { name: 'websocket' } } },
        on: (ev, fn) => { (window.__handlers[ev] = window.__handlers[ev] || []).push(fn); },
        once: noop,
        emit: (ev, payload, ack) => {
            window.__emits.push(ev);
            if (typeof ack === 'function' && window.__answers[ev]) {
                setTimeout(() => ack(structuredClone(window.__answers[ev])), 20);
            }
        },
    };
    window.io = () => window.socket;
    window.__server = (ev, payload) => (window.__handlers[ev] || []).forEach(fn => fn(payload));
`;

const LOGIN = 'https://login.tailscale.com/a/0123';
const OFF = { state: 'off', account: '', hostname: '', suffix: '', machines: [] };
const ON = {
    state: 'on', account: 'an@example.com', hostname: 'sshdeck-an', suffix: 'tail0123.ts.net',
    machines: [
        { name: 'build-server', address: '100.101.4.12', addresses: ['100.101.4.12'], online: true, ssh: false },
        { name: 'nas', address: '100.101.4.7', addresses: ['100.101.4.7', 'fd7a:115c:a1e0::7'], online: true, ssh: true },
        { name: 'laptop', address: '100.101.4.30', addresses: ['100.101.4.30'], online: false, ssh: true },
    ],
};
const SIGNING_IN = { ...OFF, state: 'signing_in', login: LOGIN };
const APPROVAL = { ...OFF, state: 'approval' };
const ENDED = { ...ON, state: 'signed_out' };

const DESKTOP = { viewport: { width: 1180, height: 760 } };
const PHONE = { viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true };
const SMALL = { viewport: { width: 359, height: 780 }, hasTouch: true, isMobile: true };

const pageErrors = [];
async function openPage(ctx, { state = OFF, query = '' } = {}) {
    const page = await ctx.newPage();
    page.setDefaultTimeout(5000);
    page.on('pageerror', e => pageErrors.push(String(e)));
    await page.route('**/socket.io.min.js*',
        r => r.fulfill({ status: 200, contentType: 'text/javascript', body: '' }));
    await page.addInitScript(INIT);
    await page.goto(`${base}/${query}`, { waitUntil: 'load' });
    await page.waitForFunction(() => typeof SessionManager !== 'undefined'
        && typeof SettingsView !== 'undefined', null, { timeout: 15000 });
    await page.addStyleTag({ content: '*,*::before,*::after{transition:none!important;animation:none!important}' });
    await page.evaluate(() => {
        const shown = window.showNotification;
        window.showNotification = (...said) => { window.__toasts.push(said.slice(0, 2)); return shown(...said); };
        TerminalManager.writeClipboard = async text => { window.__copied.push(text); return true; };
    });
    await answer(page, { tailscale_state: state });
    await page.evaluate(() => window.__server('connect'));
    await page.waitForTimeout(60);
    return page;
}
async function withContext(label, fn, options = DESKTOP) {
    const ctx = await browser.newContext(options);
    try {
        await fn(ctx);
    } catch (e) {
        fail++;
        console.log(`FAIL  ${label}: stopped\n        ${String(e.message).split('\n')[0]}`);
    } finally {
        await ctx.close();
    }
}
const answer = (page, answers) => page.evaluate(a => Object.assign(window.__answers, a), answers);
const tell = (page, state) => page.evaluate(s => window.__server('tailscale_changed', s), state);
const settle = (page, ms = 80) => page.waitForTimeout(ms);
const sent = (page) => page.evaluate(() => window.__emits.filter(ev => ev.startsWith('tailscale_')).splice(0));
const forget = (page) => page.evaluate(() => { window.__emits.length = 0; window.__toasts.length = 0; });
const toasts = (page) => page.evaluate(() => window.__toasts.slice());
const show = (page) => page.evaluate(() => SettingsView.open('tailscale'));
const press = (page, name) => page.click(`#sv-tailscale button:has-text("${name}")`);
const text = (page, selector = '#sv-tailscale') => page.evaluate(s =>
    document.querySelector(s).innerText.replace(/\s+/g, ' ').trim(), selector);
const rows = (page) => page.evaluate(() => [...document.querySelectorAll('#sv-tailscale .sv-arow')].map(row => [
    row.querySelector('.sv-arow-title').textContent, row.querySelector('.sv-arow-meta').textContent,
    [...row.querySelectorAll('.sv-chip')].map(chip => chip.textContent).join(),
    row.querySelector('button')?.getAttribute('aria-label') ?? null]));
const field = (page, id) => page.evaluate(i => document.getElementById(i).value, id);
const methods = (page) => page.evaluate(() => ['authTypeSelect', 'profileEditorAuthType'].map(id =>
    [...document.getElementById(id).options].map(option => option.value).join()));

// ── §1 ──────────────────────────────────────────────────────────────────────
await withContext('§1', async (ctx) => {
    const page = await openPage(ctx);
    await show(page);
    check('§1 opening Settings asks nothing of Tailscale', await sent(page), ['tailscale_state']);
    check('§1 it says what the server becomes', (await text(page)).includes('whoever runs this server can use it'), true);
    await forget(page);
    await press(page, 'Connect Tailscale');
    check('§1 the button waits for the answer', await page.evaluate(() => [
        document.querySelector('#sv-tailscale .sv-btn-primary').disabled,
        document.querySelector('#sv-tailscale .sv-hint').textContent]), [true, 'Asking Tailscale…']);
    await answer(page, { tailscale_sign_in: SIGNING_IN });
    await page.evaluate(() => window.__server('tailscale_changed', window.__answers.tailscale_sign_in));
    check('§1 the login page is a link of its own tab', await page.evaluate(() => {
        const link = document.querySelector('#sv-tailscale a');
        return [link.href, link.target, link.rel, link.textContent];
    }), [LOGIN, '_blank', 'noopener noreferrer', 'Open the sign-in page']);
});
await withContext('§1 cancel', async (ctx) => {
    const page = await openPage(ctx);
    await answer(page, { tailscale_sign_in: SIGNING_IN, tailscale_cancel: OFF });
    await show(page);
    await press(page, 'Connect Tailscale');
    await settle(page);
    await press(page, 'Copy link');
    await settle(page);
    check('§1 its address can be copied', await page.evaluate(() => window.__copied), [LOGIN]);
    await forget(page);
    await press(page, 'Cancel');
    await settle(page);
    check('§1 Cancel takes it back', [await sent(page), await page.evaluate(() =>
        document.querySelector('#sv-tailscale .sv-btn-primary').textContent)],
    [['tailscale_cancel'], 'Connect Tailscale']);
    check('§1 the focus stays in the section', await page.evaluate(() =>
        document.getElementById('sv-tailscale').contains(document.activeElement)), true);
});

// ── §2, §3, §4 ──────────────────────────────────────────────────────────────
await withContext('§2', async (ctx) => {
    const page = await openPage(ctx, { state: SIGNING_IN });
    await show(page);
    await forget(page);
    await tell(page, ON);
    check('§2 the page is told that the login is done', await toasts(page),
        [['Your Tailscale is connected.', 'success']]);
    check('§2 the machines as they came', await rows(page), [
        ['build-server', '100.101.4.12', '', 'Connect to build-server'],
        ['nas', '100.101.4.7', 'Tailscale SSH', 'Connect to nas'],
        ['laptop', '100.101.4.30', 'Tailscale SSH,Offline', null]]);
    const evil = '<img src=x onerror=window.__ran=1>';
    await answer(page, { tailscale_refresh: { ...ON,
        machines: [{ ...ON.machines[0], name: evil }] } });
    await page.evaluate(() => SettingsView.close());
    await show(page);
    await settle(page);
    check('§2 showing the section again asks for the machines', await sent(page), ['tailscale_refresh']);
    check('§2 a name is text', [(await rows(page))[0][0], await page.evaluate(() =>
        [document.querySelectorAll('#sv-tailscale img').length, window.__ran ?? null])], [evil, [0, null]]);
});
await withContext('§3', async (ctx) => {
    const page = await openPage(ctx, { state: ON });
    await answer(page, { tailscale_refresh: ON });
    for (const [name, method] of [['nas', 'tailscale'], ['build-server', 'password']]) {
        await show(page);
        await settle(page);
        await page.click(`#sv-tailscale button[aria-label="Connect to ${name}"]`);
        await settle(page);
        check(`§3 ${name}: the form is open for it`, [
            await page.evaluate(() => [SettingsView.isOpen, document.getElementById('connectionModal').classList.contains('show'),
                document.activeElement.id]),
            await field(page, 'hostInput'), await field(page, 'portInput'), await field(page, 'authTypeSelect'),
            await page.evaluate(() => document.getElementById('passwordGroup').classList.contains('hidden'))],
        [[false, true, 'usernameInput'], name, '22', method, method === 'tailscale']);
        await page.click('#closeConnectionModal');
        await settle(page);
    }
});
await withContext('§4', async (ctx) => {
    const page = await openPage(ctx);
    check('§4 no Tailscale login without a tailnet', await methods(page), ['password,key', 'password,key']);
    await tell(page, ON);
    check('§4 it is there with one', await methods(page), ['password,key,tailscale', 'password,key,tailscale']);
    await page.click('#newConnectionBtn');
    const hint = async (host) => {
        await page.fill('#hostInput', host);
        return text(page, '#hostHint');
    };
    for (const host of ['nas', 'NAS.tail0123.ts.net', '100.101.4.7']) {
        check(`§4 ${host} goes through it`, await hint(host), 'Goes through your Tailscale (100.101.4.7)');
    }
    check('§4 another host does not', [await hint('nas2'), await hint('example.com')], ['✓ Valid host', '✓ Valid host']);
    await page.selectOption('#authTypeSelect', 'tailscale');
    await tell(page, OFF);
    check('§4 it goes with the tailnet', [await methods(page), await field(page, 'authTypeSelect'),
        await page.evaluate(() => document.getElementById('passwordGroup').classList.contains('hidden'))],
    [['password,key', 'password,key'], 'password', false]);
});

// ── §5 ──────────────────────────────────────────────────────────────────────
await withContext('§5', async (ctx) => {
    const page = await openPage(ctx, { state: ON });
    await answer(page, { tailscale_refresh: ON, tailscale_sign_out: { ...OFF, still_listed: true } });
    await show(page);
    await settle(page);
    await forget(page);
    await press(page, 'Disconnect');
    check('§5 it asks first', [await sent(page), await text(page, '#sessionConfirmTitle'), await text(page, '#sessionConfirmAccept')],
        [[], 'Disconnect your Tailscale?', 'Disconnect']);
    await page.click('#sessionConfirmCancel');
    await settle(page);
    check('§5 Cancel sends nothing', [await sent(page), (await rows(page)).length], [[], 3]);
    await press(page, 'Disconnect');
    await page.click('#sessionConfirmAccept');
    await settle(page);
    const said = (await toasts(page))[0];
    check('§5 what Tailscale was not told is said', [await sent(page), said[1], said[0].includes('Remove SSHDeck')],
        [['tailscale_sign_out'], 'warning', true]);
    await forget(page);
    await tell(page, ON);
    await answer(page, { tailscale_sign_out: { ...OFF, still_listed: false } });
    await press(page, 'Disconnect');
    await page.click('#sessionConfirmAccept');
    await settle(page);
    check('§5 disconnected', await toasts(page), [['Your Tailscale is disconnected.', 'success']]);
});

// ── §6 ──────────────────────────────────────────────────────────────────────
await withContext('§6', async (ctx) => {
    const page = await openPage(ctx, { state: ENDED });
    await answer(page, { tailscale_sign_in: { ...ENDED, error: 'busy, in English', code: 'tailscale_busy' } });
    await show(page);
    check('§6 an ended login', [await page.evaluate(() => [...document.querySelectorAll('#sv-tailscale .sv-btn')].map(b => b.textContent)),
        await methods(page)], [['Sign in again', 'Disconnect'], ['password,key', 'password,key']]);
    await page.evaluate(() => i18n.setLanguage('vi'));
    await page.waitForFunction(() => document.querySelector('#sv-tailscale .sv-btn').textContent === 'Đăng nhập lại');
    await forget(page);
    await press(page, 'Đăng nhập lại');
    await settle(page);
    check('§6 why not, in the reader’s language', await toasts(page),
        [['Máy chủ này đang chạy đủ số Tailscale cho phép. Thử lại sau.', 'error']]);
    await tell(page, APPROVAL);
    check('§6 not let in yet', (await text(page)).includes('Đang chờ được duyệt'), true);
    await forget(page);
    const refused = (code, more) => page.evaluate(([c, m]) => {
        window.__toasts.length = 0;
        showConnectError('SSH', { code: c, error: 'in English', ...m });
        return window.__toasts[0][0];
    }, [code, more]);
    check('§6 a host that is not in it', await refused('tailscale_absent', { host: 'nas2' }),
        'SSH: nas2 không phải máy nào trong Tailscale của bạn.');
    check('§6 a private address, for one who has a tailnet to connect', [
        (await refused('private_network', {})).includes('mục Tailscale'),
        (await tell(page, OFF), await refused('private_network', {})).includes('mục Tailscale')], [false, true]);
});

await withContext('§6b', async (ctx) => {
    const page = await openPage(ctx, { state: ON });
    await page.evaluate(() => { window.__opened = []; window.open = (...args) => { window.__opened.push(args); }; });
    const progress = (id, address) => page.evaluate(([i, a]) => window.__server('ssh_connect_progress',
        { client_request_id: i, stage: 'tailscale_confirm', host: 'nas', page: a }), [id, address]);
    const notices = () => page.evaluate(() => [...document.querySelectorAll('.notification')].map(n => n.textContent));
    await progress('r1', 'javascript:alert(1)');
    await progress('r1', 'https://login.tailscale.com.evil.example/a/1');
    check('§6b only a page of Tailscale’s own is offered', await notices(), []);
    await progress('r1', 'https://login.tailscale.com/a/l01');
    check('§6b the notice names the host', await notices(), ['Tailscale asks you to confirm the login to nas.Open the pageClose']);
    await page.click('.notification-action');
    check('§6b its button opens the page', await page.evaluate(() => window.__opened),
        [['https://login.tailscale.com/a/l01', '_blank', 'noopener']]);
    await progress('r1', 'https://login.tailscale.com/a/l01');
    await page.click('.notification-action >> nth=1');
    check('§6b it can be closed, and opens nothing then', [await notices(),
        await page.evaluate(() => window.__opened.length)], [[], 1]);
    await progress('r1', 'https://login.tailscale.com/a/l01');
    await progress('r2', 'https://login.tailscale.com/a/l02');
    await page.evaluate(() => window.__server('ssh_error', { client_request_id: 'r1', error: 'in English',
        code: 'tailscale_refused', host: 'nas', said: 'tailscale: tailnet policy does not permit you' }));
    check('§6b the answer takes that notice away, and says why not', await notices(), [
        'Tailscale asks you to confirm the login to nas.Open the pageClose',
        'SSH Error: Tailscale on nas refused this login. tailscale: tailnet policy does not permit you']);
});

// ── §7 ──────────────────────────────────────────────────────────────────────
await withContext('§7', async (ctx) => {
    const page = await openPage(ctx, { query: '?offer=none' });
    await page.evaluate(() => SettingsView.open());
    check('§7 a server that offers none', await page.evaluate(() => [
        document.querySelectorAll('[data-section="tailscale"]').length, typeof window.OwnTailscale,
        [...document.querySelectorAll('.sv-nav-item[data-section]')].map(item => item.dataset.section).join()]),
    [0, 'undefined', 'appearance,terminal,account']);
    await page.evaluate(() => SettingsView.close());
    await page.click('#newConnectionBtn');
    await page.fill('#hostInput', 'nas');
    check('§7 the form does without it', await text(page, '#hostHint'), '✓ Valid host');
});

// ── §8 ──────────────────────────────────────────────────────────────────────
const LONG = { ...ON, account: 'someone.with.a.long.name@a-long-company.example.com',
    machines: [{ ...ON.machines[1], name: `a-machine-with-${'long-'.repeat(8)}name`, online: false }, ...ON.machines] };
for (const [name, options] of [['desktop', DESKTOP], ['phone 390', PHONE], ['phone 359', SMALL]]) {
    await withContext(`§8 ${name}`, async (ctx) => {
        const page = await openPage(ctx, { state: LONG });
        const wrong = [];
        for (const lang of ['vi', 'de', 'fr']) {
            await page.evaluate(l => i18n.setLanguage(l), lang);
            await page.waitForFunction(l => i18n.getLanguage() === l, lang);
            for (const state of [OFF, SIGNING_IN, APPROVAL, LONG, ENDED]) {
                await tell(page, state);
                await answer(page, { tailscale_refresh: state });
                await show(page);
                await settle(page, 50);
                wrong.push(...await page.evaluate(([l, s, touch]) => {
                    const section = document.getElementById('sv-tailscale');
                    const out = [];
                    if (document.documentElement.scrollWidth > innerWidth) out.push('page wider');
                    for (const node of section.querySelectorAll('*')) {
                        const r = node.getBoundingClientRect();
                        if (!r.width) continue;
                        if (r.right > innerWidth + 0.5 || r.left < 0) out.push(`outside: ${node.className}`);
                    }
                    for (const node of section.querySelectorAll('.sv-btn, .sv-icon-btn')) {
                        const r = node.getBoundingClientRect();
                        if (touch && (r.height < 43.5 || r.width < 43.5)) out.push(`small: ${node.textContent}`);
                        if (node.scrollWidth > node.clientWidth + 1 || node.scrollHeight > node.clientHeight + 1) out.push(`cut: ${node.textContent}`);
                    }
                    for (const node of section.querySelectorAll('.sv-label, .sv-hint, .sv-value')) {
                        if (node.scrollWidth > node.clientWidth + 1 && getComputedStyle(node).overflow !== 'visible'
                            && getComputedStyle(node).display !== 'inline') out.push(`cut: ${node.textContent}`);
                    }
                    return [...new Set(out)].map(o => `${l} ${s}: ${o}`);
                }, [lang, state.state, name !== 'desktop']));
            }
        }
        check(`§8 ${name} nothing cut, outside or too small`, wrong, []);
        check(`§8 ${name} there was something to measure`, await page.evaluate(() =>
            document.querySelectorAll('#sv-tailscale .sv-btn').length), 2);
        await tell(page, SIGNING_IN);
        check(`§8 ${name} the link looks like the button beside it`, await page.evaluate(() => {
            const [button, link] = document.querySelectorAll('#sv-tailscale .sv-control > *');
            const words = document.createRange();
            words.selectNodeContents(link);
            const [box, inside] = [link.getBoundingClientRect(), words.getBoundingClientRect()];
            return [link.tagName, getComputedStyle(link).textDecorationLine,
                Math.abs((box.top + box.bottom) / 2 - (inside.top + inside.bottom) / 2) < 2,
                Math.abs((box.left + box.right) / 2 - (inside.left + inside.right) / 2) < 2,
                Math.abs(box.height - button.getBoundingClientRect().height) < 1];
        }), ['A', 'none', true, true, true]);
        if (name === 'desktop') return;
        await tell(page, ENDED);
        await page.click('#settingsView [data-act="back"]');
        check(`§8 ${name} the list says how it stands`, await text(page, '.sv-nav-value[data-value="tailscale"]'), 'Se reconnecter');
    }, options);
}

// ── §Z ──────────────────────────────────────────────────────────────────────
check('§Z no page errors', pageErrors, []);

await browser.close();
server.close();
console.log(`\n${pass} passed, ${fail} failed`);
process.exit(fail ? 1 : 0);
