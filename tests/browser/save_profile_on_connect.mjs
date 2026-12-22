/*
 * W14 item 8 — save-as-profile from the connection modal.
 *
 * The connection modal gains a #saveProfileCheck checkbox (default OFF) plus a
 * profile-name input. Only a SUCCESSFUL connect submitted with the box checked
 * turns the form into a profile, through ProfileManager.saveProfile — app.js
 * never emits save_profile itself. This suite pins:
 *
 *   §A the controls exist, the box defaults UNCHECKED and the name field is
 *      hidden until the box is checked;
 *   §B checking + a successful connect emits EXACTLY ONE save_profile carrying
 *      host/port/user/auth (+ post-connect mode) — and nothing before success;
 *   §C OWNER RULING 2026-12-08: the save carries the password while "Save the
 *      password" is ticked (the default) and never once it is unticked; no
 *      proxy_jump block ever rides along;
 *   §D an unchecked submit saves nothing even on success;
 *   §E a FAILED connect saves nothing — and the pending save is consumed by the
 *      failure, so a late success frame cannot resurrect it;
 *   §F the auto-launch path (launchProfileForPane -> requestSubmit) emits zero
 *      save_profile frames: a launch is never coupled to a save;
 *   §G a profile whose password is saved launches in one step: ssh_connect
 *      carries the profile id and NO password field;
 *   §H the profile editor takes a password, never shows a saved one, and a
 *      blank field keeps what is saved;
 *   §I a password session reconnects (and an offer is restored on its own)
 *      without the form only when the server holds its password;
 *   §Z no page errors.
 *
 * Run: node tests/browser/save_profile_on_connect.mjs   (from source/)
 * Exit 0 = all passed, 1 = a failure.
 */
import { chromium } from 'playwright';
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';

const ROOT = path.resolve(import.meta.dirname, '../..');
let pass = 0;
let fail = 0;

function check(label, actual, expected) {
    if (Array.isArray(actual)) actual = actual.join(', ');
    if (Array.isArray(expected)) expected = expected.join(', ');
    if (JSON.stringify(actual) === JSON.stringify(expected)) {
        pass++;
        console.log(`PASS  ${label}`);
    } else {
        fail++;
        console.log(`FAIL  ${label}\n        expected ${JSON.stringify(expected)}`
            + `\n        actual   ${JSON.stringify(actual)}`);
    }
}

const MIME = {
    '.html': 'text/html; charset=utf-8', '.js': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8', '.svg': 'image/svg+xml',
    '.woff2': 'font/woff2', '.woff': 'font/woff', '.ttf': 'font/ttf',
    '.json': 'application/json',
};

function renderTemplate() {
    let html = fs.readFileSync(path.join(ROOT, 'templates/index.html'), 'utf8');
    html = html.replace(/\{\{\s*url_for\('static',\s*filename='([^']+)'\)\s*\}\}/g, '/static/$1');
    html = html.replace(/\{\{\s*url_for\('([a-z_.]+)'\)\s*\}\}/g, '/$1');
    // The real socket.io client would overwrite the stub's io factory.
    html = html.replace(/<script src="\/static\/vendor\/socketio\/[^"]*"><\/script>/g, '');
    html = html.replace(/\{%[^%]*%\}/g, '');
    html = html.replace(/\{\{[^{}]*\|\s*tojson\s*\}\}/g, '[]');
    html = html.replace(/\{\{\s*theme\|default\('glass'\)\s*\}\}/g, 'glass');
    return html.replace(/\{\{[^}]*\}\}/g, '');
}

const html = renderTemplate();
const server = await new Promise(resolve => {
    const s = http.createServer((req, res) => {
        const rel = decodeURIComponent(req.url.split('?')[0]);
        if (rel === '/' || rel === '/index.html') {
            res.writeHead(200, { 'Content-Type': MIME['.html'] });
            res.end(html);
            return;
        }
        const fp = path.join(ROOT, rel.replace(/^\/+/, ''));
        if (!fp.startsWith(ROOT) || !fs.existsSync(fp) || !fs.statSync(fp).isFile()) {
            res.writeHead(404);
            res.end('not found');
            return;
        }
        res.writeHead(200, { 'Content-Type': MIME[path.extname(fp)] || 'text/plain' });
        res.end(fs.readFileSync(fp));
    });
    s.listen(0, '127.0.0.1', () => resolve(s));
});
const base = `http://127.0.0.1:${server.address().port}`;
const browser = await chromium.launch();

const STUBS = `
    const noop = () => {};
    window.__socketHandlers = {};
    window.__emits = [];
    window.socket = {
        connected: false,
        on: (name, cb) => { (window.__socketHandlers[name] ||= []).push(cb); },
        off: noop, once: noop,
        emit: (name, payload) => window.__emits.push({ name, payload }),
        io: { on: noop },
    };
    Object.defineProperty(window, 'io', {
        get: () => () => window.socket,
        configurable: false,
    });
    window.showNotification = noop;
    window.ModalManager = { open: (m) => m && m.classList.add('show'), close: (m) => m && m.classList.remove('show') };
    window.JumpHostManager = { getById: () => null, updatePasswordVisibility: noop, jumpHosts: [] };
`;

async function newPage() {
    const ctx = await browser.newContext({ viewport: { width: 1280, height: 800 } });
    const page = await ctx.newPage();
    const errors = [];
    page.on('pageerror', e => errors.push(String(e)));
    await page.addInitScript(STUBS);
    await page.goto(base, { waitUntil: 'load' });
    await page.addStyleTag({
        content: '*,*::before,*::after{animation:none!important;transition:none!important}',
    });
    await page.waitForTimeout(150);
    return { ctx, page, errors };
}

const saveProfileEmits = (page) => page.evaluate(() =>
    window.__emits.filter(e => e.name === 'save_profile').map(e => e.payload));

const connectRequestIds = (page) => page.evaluate(() =>
    window.__emits.filter(e => e.name === 'ssh_connect')
        .map(e => e.payload.client_request_id));

const driveConnected = (page, extra = {}) => page.evaluate((extra) => {
    const id = window.__emits.filter(e => e.name === 'ssh_connect')
        .map(e => e.payload.client_request_id).pop();
    const handlers = window.__socketHandlers['ssh_connected'] || [];
    handlers.forEach(h => h({
        session_id: 'sp-session-1', host: 'save.example', port: 22,
        username: 'root', client_request_id: id, ...extra,
    }));
    return id;
}, extra);

const fillForm = async (page, { check } = {}) => {
    await page.evaluate(() => {
        document.getElementById('newConnectionBtn').click();
    });
    await page.waitForTimeout(80);
    await page.fill('#hostInput', 'save.example');
    await page.fill('#portInput', '22');
    await page.fill('#usernameInput', 'root');
    await page.selectOption('#authTypeSelect', 'password');
    await page.fill('#passwordInput', 'hunter2-secret');
    if (check) {
        await page.check('#saveProfileCheck');
    } else {
        await page.uncheck('#saveProfileCheck');
    }
};

// ── §A default state ────────────────────────────────────────────────────────
{
    const { ctx, page, errors } = await newPage();
    const state = await page.evaluate(() => ({
        checkExists: !!document.getElementById('saveProfileCheck'),
        checkDefault: document.getElementById('saveProfileCheck').checked,
        nameExists: !!document.getElementById('profileNameInput'),
        nameHidden: document.getElementById('profileNameGroup')
            .classList.contains('hidden'),
    }));
    check('§A the save-as-profile controls exist',
        [state.checkExists, state.nameExists], [true, true]);
    check('§A the checkbox defaults UNCHECKED', state.checkDefault, false);
    check('§A the name field starts hidden', state.nameHidden, true);

    await page.evaluate(() => document.getElementById('newConnectionBtn').click());
    await page.waitForTimeout(80);
    await page.check('#saveProfileCheck');
    check('§A checking the box reveals the name field',
        await page.evaluate(() => document.getElementById('profileNameGroup')
            .classList.contains('hidden')), false);

    // Re-open the modal: the box must be back to OFF (no stale state).
    await page.evaluate(() => {
        document.getElementById('closeConnectionModal').click();
    });
    await page.waitForTimeout(60);
    await page.evaluate(() => document.getElementById('newConnectionBtn').click());
    await page.waitForTimeout(80);
    check('§A re-opening the modal resets the box to OFF',
        await page.evaluate(() => document.getElementById('saveProfileCheck')
            .checked), false);
    check('§A no page errors (§A)', errors, []);
    await ctx.close();
}

// ── §B/§C one successful save, no secret ────────────────────────────────────
{
    const { ctx, page, errors } = await newPage();
    await fillForm(page, { check: true });
    await page.fill('#profileNameInput', 'My Saved Box');
    await page.evaluate(() => window.__emits.length = 0);
    await page.click('#connectBtn');
    await page.waitForTimeout(100);

    const savesBefore = await saveProfileEmits(page);
    check('§B connect emits ssh_connect but nothing is saved before success',
        [(await connectRequestIds(page)).length > 0 ? 'sent' : 'missing', savesBefore.length],
        ['sent', 0]);

    await driveConnected(page);
    await page.waitForTimeout(120);
    const saves = await saveProfileEmits(page);
    check('§B exactly one save_profile after success', saves.length, 1);
    check('§B the save carries the form fields + name',
        saves[0] ? {
            name: saves[0].name, host: saves[0].host, port: saves[0].port,
            username: saves[0].username, auth_type: saves[0].auth_type,
        } : null,
        { name: 'My Saved Box', host: 'save.example', port: 22,
            username: 'root', auth_type: 'password' });
    check('§C "Save the password" defaults ON and the save carries it',
        saves[0] ? saves[0].password : 'no-save', 'hunter2-secret');
    check('§C no proxy/jump credentials ride along either',
        saves[0] ? Object.prototype.hasOwnProperty.call(saves[0], 'proxy_jump')
            : 'no-save', false);
    check('§Z no page errors (§B/§C)', errors, []);
    await ctx.close();
}

// ── §C2 unticking "Save the password" keeps it out ──────────────────────────
{
    const { ctx, page, errors } = await newPage();
    await fillForm(page, { check: true });
    await page.uncheck('#saveProfilePasswordCheck');
    await page.click('#connectBtn');
    await page.waitForTimeout(100);
    await driveConnected(page);
    await page.waitForTimeout(120);
    const saves = await saveProfileEmits(page);
    check('§C2 unticked: one save, without the password',
        [saves.length, saves[0] && 'password' in saves[0]], [1, false]);
    check('§Z no page errors (§C2)', errors, []);
    await ctx.close();
}

// ── §D unchecked submit saves nothing ───────────────────────────────────────
{
    const { ctx, page, errors } = await newPage();
    await fillForm(page, { check: false });
    await page.evaluate(() => window.__emits.length = 0);
    await page.click('#connectBtn');
    await page.waitForTimeout(100);
    await driveConnected(page);
    await page.waitForTimeout(120);
    check('§D an unchecked connect saves nothing on success',
        await saveProfileEmits(page), []);
    check('§Z no page errors (§D)', errors, []);
    await ctx.close();
}

// ── §E a failed connect saves nothing, ever ─────────────────────────────────
{
    const { ctx, page, errors } = await newPage();
    await fillForm(page, { check: true });
    await page.fill('#profileNameInput', 'Never Saved');
    await page.evaluate(() => window.__emits.length = 0);
    await page.click('#connectBtn');
    await page.waitForTimeout(100);
    await page.evaluate(() => {
        const id = window.__emits.filter(e => e.name === 'ssh_connect')
            .map(e => e.payload.client_request_id).pop();
        (window.__socketHandlers['ssh_error'] || []).forEach(h =>
            h({ error: 'auth failed', client_request_id: id }));
    });
    await page.waitForTimeout(100);
    check('§E a failed connect saves nothing', await saveProfileEmits(page), []);
    // A LATE success frame for the same request cannot resurrect the save:
    // the failure already consumed the pending record.
    await driveConnected(page);
    await page.waitForTimeout(120);
    check('§E a late success frame cannot resurrect a failed request\'s save',
        await saveProfileEmits(page), []);
    check('§Z no page errors (§E)', errors, []);
    await ctx.close();
}

// ── §F auto-launch is decoupled from save ───────────────────────────────────
{
    const { ctx, page, errors } = await newPage();
    await page.evaluate(() => {
        ProfileManager.setProfiles([{
            id: 'p-launch', name: 'Launch Only', host: 'launch.example',
            port: 22, username: 'root', auth_type: 'key', key_id: 'k-launch',
            jump_host_id: null,
        }]);
        // hasKey() (profile-launcher-utils.js) only accepts keys marked
        // usable:true -- without it the launch resolves to 'review' mode and
        // never submits, which is not what this arm measures.
        ProfileManager.setKeys([{ id: 'k-launch', name: 'Launch Key', usable: true }]);
        document.getElementById('keySelect').innerHTML +=
            '<option value="k-launch">Launch Key</option>';
        window.__emits.length = 0;
        window.launchProfileForPane('p-launch', 0);
    });
    await page.waitForTimeout(150);
    check('§F auto-launch submits the connection',
        (await connectRequestIds(page)).length, 1);
    await driveConnected(page, { host: 'launch.example' });
    await page.waitForTimeout(120);
    check('§F auto-launch emits ZERO save_profile frames',
        await saveProfileEmits(page), []);
    check('§Z no page errors (§F)', errors, []);
    await ctx.close();
}

// ── §G a saved password launches in one step ───────────────────────────────
{
    const { ctx, page, errors } = await newPage();
    const result = await page.evaluate(() => {
        ProfileManager.setProfiles([{
            id: 'p-pw', name: 'Saved Password', host: 'pw.example', port: 22,
            username: 'root', auth_type: 'password', jump_host_id: null,
            has_password: true, has_jump_password: false,
        }]);
        window.__emits.length = 0;
        window.launchProfileForPane('p-pw', 0);
        const input = document.getElementById('passwordInput');
        return { placeholder: input.placeholder, value: input.value,
            required: input.required };
    });
    await page.waitForTimeout(150);
    const frames = await page.evaluate(() =>
        window.__emits.filter(e => e.name === 'ssh_connect').map(e => e.payload));
    check('§G one ssh_connect, straight from the launcher', frames.length, 1);
    check('§G it names the profile and carries no password',
        frames[0] ? [frames[0].profile_id, 'password' in frames[0]] : null,
        ['p-pw', false]);
    check('§G the field says the password is saved and is not required',
        [result.placeholder, result.value, result.required],
        ['Saved with the profile', '', false]);
    // Choosing no profile afterwards puts the field back the way it was.
    const reset = await page.evaluate(() => {
        window.clearConnectionProfileState();
        const input = document.getElementById('passwordInput');
        return [input.placeholder, input.required];
    });
    check('§G clearing the profile restores the field', reset, ['Password', true]);
    check('§Z no page errors (§G)', errors, []);
    await ctx.close();
}

// ── §H the profile editor ───────────────────────────────────────────────────
{
    const { ctx, page, errors } = await newPage();
    const visible = (id) => page.evaluate(
        (id) => !document.getElementById(id).classList.contains('hidden'), id);
    await page.evaluate(() => {
        ProfileManager.setProfiles([{
            id: 'p-ed', name: 'Editor', host: 'ed.example', port: 22,
            username: 'root', auth_type: 'password', jump_host_id: null,
            has_password: true, has_jump_password: false,
        }]);
        window.ModalManager.open(document.getElementById('profileManagementModal'));
        ProfileManager.openEditor('p-ed');
    });
    check('§H a password profile shows the password field',
        await visible('profileEditorPasswordGroup'), true);
    check('§H the saved password is never put in the field',
        await page.inputValue('#profileEditorPassword'), '');
    check('§H a saved password offers "forget"',
        await visible('profileEditorClearPasswordRow'), true);
    const savesOf = () => page.evaluate(() =>
        window.__emits.filter(e => e.name === 'save_profile').map(e => e.payload));
    await page.evaluate(() => { window.__emits.length = 0; ProfileManager.saveFromEditor(); });
    let saves = await savesOf();
    check('§H blank keeps: the save carries no password and no clear flag',
        saves[0] ? ['password' in saves[0], 'clear_password' in saves[0]] : null,
        [false, false]);
    await page.fill('#profileEditorPassword', 'typed-secret');
    await page.evaluate(() => { window.__emits.length = 0; ProfileManager.saveFromEditor(); });
    saves = await savesOf();
    check('§H a typed password is sent once, to save',
        saves[0] ? saves[0].password : null, 'typed-secret');
    await page.fill('#profileEditorPassword', '');
    await page.check('#profileEditorClearPassword');
    await page.evaluate(() => { window.__emits.length = 0; ProfileManager.saveFromEditor(); });
    saves = await savesOf();
    check('§H "forget" sends clear_password',
        saves[0] ? saves[0].clear_password : null, true);
    await page.selectOption('#profileEditorAuthType', 'key');
    check('§H a key profile hides the password field',
        await visible('profileEditorPasswordGroup'), false);
    await page.evaluate(() => ProfileManager.openEditor());
    check('§H a new profile: field shown, no "forget"',
        [await visible('profileEditorPasswordGroup'),
            await visible('profileEditorClearPasswordRow')], [true, false]);
    check('§Z no page errors (§H)', errors, []);
    await ctx.close();
}

// ── §I reconnect and auto-restore of password sessions ─────────────────────
{
    const { ctx, page, errors } = await newPage();
    const result = await page.evaluate(() => {
        const base = { host: 'pw.example', port: 22, username: 'root',
            authType: 'password', connected: false, isPersistentCandidate: true,
            useTmux: true, tmuxSessionName: 'sshdeck_root_pw_example_22_abcd1234' };
        SessionManager.sessions.live = { ...base, id: 'live' };
        const before = SessionManager.reconnectNeedsCredentials('live');
        ProfileManager.setProfiles([{ id: 'p', name: 'P', host: 'pw.example',
            port: 22, username: 'root', auth_type: 'password', has_password: true }]);
        const after = SessionManager.reconnectNeedsCredentials('live');
        ProfileManager.setProfiles([]);
        SessionManager.sessions.plain = { ...base, id: 'plain', savedPassword: false };
        SessionManager.sessions.saved = { ...base, id: 'saved', savedPassword: true };
        window.__emits.length = 0;
        return {
            before, after,
            plain: SessionManager.maybeAutoRestore('plain', 'password'),
            saved: SessionManager.maybeAutoRestore('saved', 'password'),
        };
    });
    await page.waitForTimeout(100);
    const frames = await page.evaluate(() =>
        window.__emits.filter(e => e.name === 'ssh_connect').map(e => e.payload));
    check('§I reconnect asks for the password only while none is saved',
        [result.before, result.after], [true, false]);
    check('§I only an offer whose password is saved is restored on its own',
        [result.plain, result.saved], [false, true]);
    check('§I the restore reattaches by name and carries no password',
        frames.map(f => [f.session_id, f.reconnect_tmux_name, 'password' in f]),
        [['saved', 'sshdeck_root_pw_example_22_abcd1234', false]]);
    check('§Z no page errors (§I)', errors, []);
    await ctx.close();
}


// ── §G2 manual host edit clears stale profile binding + Q2-A duplicate hint ──
{
    const { ctx, page, errors } = await newPage();
    await page.evaluate(() => {
        ProfileManager.setProfiles([{
            id: 'p-edit-sync', name: 'Origin', host: 'origin.example', port: 22,
            username: 'root', auth_type: 'password', jump_host_id: null,
            has_password: true, has_jump_password: false,
        }]);
        window.openConnectionModalForPane(0);
        window.selectConnectionProfile('p-edit-sync');
    });
    // Edit host manually: saved placeholder/required must revert, and submit must NOT carry stale profile_id.
    await page.fill('#hostInput', 'other.example');
    const afterEdit = await page.evaluate(() => {
        const input = document.getElementById('passwordInput');
        return { placeholder: input.placeholder, required: input.required };
    });
    check('§G2 editing host clears "Saved with the profile" and restores required',
        [afterEdit.placeholder, afterEdit.required], ['Password', true]);
    await page.fill('#passwordInput', 'fresh-pass');
    await page.evaluate(() => {
        window.__emits.length = 0;
        document.getElementById('connectionForm').requestSubmit();
    });
    await page.waitForTimeout(100);
    const frames = await page.evaluate(() =>
        window.__emits.filter(e => e.name === 'ssh_connect').map(e => e.payload));
    check('§G2 manual host edit does not attach the stale profile_id',
        frames[0] ? [frames[0].host, 'profile_id' in frames[0]] : null,
        ['other.example', false]);

    // Q2-A duplicate endpoint hint when ticking Save as profile on existing endpoint.
    await page.fill('#hostInput', 'origin.example');
    await page.fill('#usernameInput', 'root');
    await page.check('#saveProfileCheck');
    const dupHint = await page.textContent('#profileHint');
    check('§G2 ticking save-as-profile on existing endpoint shows Q2-A info hint',
        dupHint.trim().length > 0, true);
    check('§Z no page errors (§G2)', errors, []);
    await ctx.close();
}

// ── §H2 profile editor warns and hides "forget" when endpoint or jump changes ─
{
    const { ctx, page, errors } = await newPage();
    const visible = (id) => page.evaluate(
        (id) => !document.getElementById(id).classList.contains('hidden'), id);
    await page.evaluate(() => {
        JumpHostManager.setJumpHosts([
            { id: 'jh-1', name: 'Bastion 1', host: 'b1.example', port: 22, username: 'hop', auth_type: 'password' },
            { id: 'jh-2', name: 'Bastion 2', host: 'b2.example', port: 22, username: 'hop', auth_type: 'password' },
        ]);
        ProfileManager.setProfiles([{
            id: 'p-ed2', name: 'Editor2', host: 'ed2.example', port: 22,
            username: 'root', auth_type: 'password', jump_host_id: 'jh-1',
            has_password: true, has_jump_password: true,
        }]);
        window.ModalManager.open(document.getElementById('profileManagementModal'));
        ProfileManager.openEditor('p-ed2');
    });
    const beforeHint = await page.textContent('#profileEditorPasswordHint');
    await page.fill('#profileEditorHost', 'changed.example');
    const afterHint = await page.textContent('#profileEditorPasswordHint');
    check('§H2 changing host hides "forget password" row',
        await visible('profileEditorClearPasswordRow'), false);
    check('§H2 changing host switches hint to endpoint-changed warning',
        afterHint !== beforeHint && afterHint.includes('Target changed'), true);
    await page.fill('#profileEditorHost', 'ed2.example');
    check('§H2 the old host typed back keeps the password',
        await page.textContent('#profileEditorPasswordHint'), beforeHint);
    await page.selectOption('#profileEditorJumpHostSelect', 'jh-2');
    check('§H2 changing jump host hides "forget jump password" row',
        await visible('profileEditorClearJumpPasswordRow'), false);
    check('§H2 another jump host is another machine: the target password goes too',
        [await visible('profileEditorClearPasswordRow'),
            (await page.textContent('#profileEditorPasswordHint')).includes('Target changed')],
        [false, true]);
    check('§Z no page errors (§H2)', errors, []);
    await ctx.close();
}

// ── §I2 & §I3 jump-host reconnect isolation + prefill bastion restore/guard ──
{
    const { ctx, page, errors } = await newPage();
    const state = await page.evaluate(() => {
        JumpHostManager.setJumpHosts([
            { id: 'jh-a', name: 'Bastion A', host: 'bastion-a.example', port: 22, username: 'hop', auth_type: 'password' },
        ]);
        ProfileManager.setProfiles([{
            id: 'p-jh-a', name: 'Behind A', host: 'inner.example', port: 22,
            username: 'root', auth_type: 'password', jump_host_id: 'jh-a',
            has_password: true, has_jump_password: false,
        }]);
        // Direct lookup must ignore bastion profile.
        const directHas = ProfileManager.hasSavedPassword({ host: 'inner.example', port: 22, username: 'root' });
        const bastionHas = ProfileManager.hasSavedPassword({ host: 'inner.example', port: 22, username: 'root', jumpHostId: 'jh-a' });

        // Persistent offer carrying via_jump + jump_host_id must never auto-restore or directReconnect.
        SessionManager.showPersistentSessionTab({
            session_id: 'cand-jh', host: 'inner.example', port: 22, username: 'root',
            auth_type: 'key', key_id: 'k1', use_tmux: true,
            tmux_session_name: 'sshdeck_root_inner_example_22_abcd1234',
            via_jump: 'bastion-a.example', jump_host_id: 'jh-a', saved_password: false,
        });
        window.__emits.length = 0;
        const autoRes = SessionManager.maybeAutoRestore('cand-jh', 'key');
        const needsCred = SessionManager.reconnectNeedsCredentials('cand-jh');

        // Prefill connection form for a bastion session must re-select #jumpHostSelect and reveal bastion password group.
        SessionManager.sessions['s-jh-pw'] = {
            id: 's-jh-pw', host: 'inner.example', port: 22, username: 'root',
            authType: 'password', connected: false, isPersistentCandidate: true,
            useTmux: true, tmuxSessionName: 'sshdeck_root_inner_example_22_11112222',
            viaJump: 'bastion-a.example', jumpHostId: 'jh-a',
        };
        SessionManager.prefillConnectionForm('s-jh-pw');
        const selectedJh = document.getElementById('jumpHostSelect').value;
        const jhPwVisible = !document.getElementById('jumpHostPasswordGroup').classList.contains('hidden');
        const pwPlaceholder = document.getElementById('passwordInput').placeholder;

        return { directHas, bastionHas, autoRes, needsCred, selectedJh, jhPwVisible, pwPlaceholder };
    });
    check('§I2 direct hasSavedPassword ignores bastion profile; bastion lookup matches',
        [state.directHas, state.bastionHas], [false, true]);
    check('§I2 jump-host candidate never auto-restores and always needs credentials form',
        [state.autoRes, state.needsCred], [false, true]);
    check('§I3 prefillConnectionForm restores #jumpHostSelect and shows bastion password input',
        [state.selectedJh, state.jhPwVisible], ['jh-a', true]);
    check('§I3 prefillConnectionForm keeps target password marked saved for matching bastion profile',
        state.pwPlaceholder, 'Saved with the profile');

    // Missing/deleted bastion: prefill warns and blocks direct-connect submit until user explicitly chooses.
    const missingState = await page.evaluate(() => {
        SessionManager.sessions['s-jh-gone'] = {
            id: 's-jh-gone', host: 'inner2.example', port: 22, username: 'root',
            authType: 'password', connected: false, isPersistentCandidate: true,
            useTmux: true, tmuxSessionName: 'sshdeck_root_inner2_example_22_33334444',
            viaJump: 'deleted-bastion.example', jumpHostId: 'jh-deleted',
        };
        // Restated: the form still served the reconnect above, and it is no
        // longer refilled for another session while it does.
        document.getElementById('closeConnectionModal').click();
        SessionManager.prefillConnectionForm('s-jh-gone');
        document.getElementById('passwordInput').value = 'some-pw';
        window.__emits.length = 0;
        document.getElementById('connectionForm').requestSubmit();
        const warnVisible = !document.getElementById('jumpHostMissingWarning').classList.contains('hidden');
        const blockedEmits = window.__emits.filter(e => e.name === 'ssh_connect').length;
        // User explicitly selects Bastion A -> clears warning & allows submit with proxy_jump + jump_host_id.
        const sel = document.getElementById('jumpHostSelect');
        sel.value = 'jh-a';
        sel.dispatchEvent(new Event('change'));
        document.getElementById('jumpHostPasswordInput').value = 'bastion-pw';
        document.getElementById('connectionForm').requestSubmit();
        const afterEmits = window.__emits.filter(e => e.name === 'ssh_connect').map(e => e.payload);
        const warnAfter = !document.getElementById('jumpHostMissingWarning').classList.contains('hidden');
        return { warnVisible, blockedEmits, warnAfter, afterEmits };
    });
    check('§I3 deleted bastion shows warning and blocks accidental direct submit',
        [missingState.warnVisible, missingState.blockedEmits], [true, 0]);
    check('§I3 explicitly picking a jump host clears warning and emits proxy_jump + jump_host_id',
        [missingState.warnAfter, missingState.afterEmits.length,
            missingState.afterEmits[0]?.jump_host_id, missingState.afterEmits[0]?.proxy_jump?.host],
        [false, 1, 'jh-a', 'bastion-a.example']);
    check('§Z no page errors (§I2/§I3)', errors, []);
    await ctx.close();
}

await browser.close();
server.close();
console.log(`\n${pass} passed, ${fail} failed.`);
process.exit(fail === 0 ? 0 : 1);
