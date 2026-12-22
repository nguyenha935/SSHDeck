/*
 * EVERY WAY TEXT REACHES THE CLIPBOARD, AND WHAT IS SAID WHEN IT DOES NOT.
 *
 * TerminalManager.writeClipboard is the one route: navigator.clipboard, then
 * the browser's copy command. navigator.clipboard does not exist on a plain
 * http address (docker-compose.yml documents http://<server>:5000), and Safari
 * refuses it outside a gesture, which is where the bytes of an OSC 52 arrive.
 * Both used to fail with no word, and the file preview's Copy threw.
 *
 *   §1 a copy from the host (OSC 52) lands silently when the browser takes it
 *   §2 on plain http it lands all the same, by the copy command: read back
 *      with a real paste, the focus and the caret where they were
 *   §3 refused outside a gesture, a notice keeps the text; its Copy button
 *      copies inside its own click; a newer copy replaces the notice; the
 *      field in use keeps its focus; 44 px on a touch shell
 *   §4 another device used the session last: this page leaves its clipboard
 *      alone and says nothing, until it is used again
 *   §5 the file preview offers Copy for the text on screen only, and copies on
 *      plain http too
 *   §6 a paste the host stopped taking is reported in the page's language
 *   §Z no page errors
 *
 * Run: node tests/browser/clipboard_routes.mjs   (from source/)
 */
import { chromium, webkit } from 'playwright';
import fs from 'node:fs';
import path from 'node:path';
import http from 'node:http';

const ROOT = path.resolve(import.meta.dirname, '../..');
const MIME = {
    '.html': 'text/html; charset=utf-8', '.css': 'text/css; charset=utf-8',
    '.js': 'text/javascript; charset=utf-8', '.json': 'application/json',
    '.png': 'image/png', '.svg': 'image/svg+xml', '.ico': 'image/x-icon',
    '.woff2': 'font/woff2',
};

function renderTemplate(rel, theme = 'glass') {
    let html = fs.readFileSync(path.join(ROOT, rel), 'utf8');
    html = html.replace(
        /\{\{\s*url_for\('static',\s*filename='([^']+)'\)\s*\}\}/g, '/static/$1');
    html = html.replace(/\{\{\s*url_for\('([a-z_.]+)'\)\s*\}\}/g, '/$1');
    html = html.replace(/\{\{\s*theme(\s*\|\s*default\([^)]*\))?\s*\}\}/g, theme);
    html = html.replace(/\{\{\s*csrf_token\(\)\s*\}\}/g, 'test-csrf-token');
    html = html.replace(/\{\{\s*current_user\.username\s*\}\}/g, 'nguyenha');
    html = html.replace(/\{\{\s*username\s*\}\}/g, 'nguyenha');
    html = html.replace(/\{\{\s*url_prefix\s*\}\}/g, '');
    html = html.replace(/\{%[^%]*%\}/g, '');
    html = html.replace(/\{\{[^{}]*\|\s*tojson\s*\}\}/g, '[]');
    return html.replace(/\{\{[^}]*\}\}/g, '');
}

const server = await new Promise(resolve => {
    const s = http.createServer((req, res) => {
        const rel = decodeURIComponent(new URL(req.url, 'http://x').pathname);
        if (rel === '/' || rel === '/index.html') {
            res.writeHead(200, { 'Content-Type': MIME['.html'] });
            res.end(renderTemplate('templates/index.html'));
            return;
        }
        if (rel === '/static/vendor/socketio/socket.io.min.js') {
            res.writeHead(200, { 'Content-Type': MIME['.js'] });
            res.end(SOCKET_IO_FIXTURE);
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
const BASE = `http://127.0.0.1:${server.address().port}`;

/*
 * Socket.IO client fixture, served at the vendored path the production template
 * actually loads (templates/index.html:1565).
 *
 * It has to define io() rather than assign window.socket: app.js:15 runs
 * `window.socket = io(...)` at startup, so a socket injected by addInitScript is
 * overwritten and captures nothing. That failure is silent -- it looks exactly
 * like the app not emitting -- which is why the fixture lives at the real path.
 *
 * ssh_input is echoed back as ssh_output so the terminal renders what was
 * transmitted, closing the same loop a remote shell would.
 */
const SOCKET_IO_FIXTURE = `
(() => {
    const handlers = {};
    const sock = {
        connected: true,
        io: { on() {}, off() {} },
        on(evt, fn) { (handlers[evt] = handlers[evt] || []).push(fn); return sock; },
        off() { return sock; },
        once(evt, fn) { return sock.on(evt, fn); },
        emit(evt, payload) {
            window.__emits.push({ evt, payload, t: performance.now() });
            if (evt === 'ssh_input' && payload && payload.data) {
                (handlers.ssh_output || []).forEach(fn => fn({
                    session_id: payload.session_id, data: payload.data,
                }));
            }
            return sock;
        },
        disconnect() { return sock; },
        __fire(evt, payload) { (handlers[evt] || []).forEach(fn => fn(payload)); },
    };
    window.io = () => sock;
})();
`;

const EMIT_PRELUDE = 'window.__emits = [];';

let pass = 0;
let fail = 0;
const check = (label, actual, expected) => {
    const a = JSON.stringify(actual);
    const e = JSON.stringify(expected);
    if (a === e) { pass++; console.log(`PASS  ${label}`); }
    else { fail++; console.log(`FAIL  ${label}\n        expected ${e}\n        actual   ${a}`); }
};

let browser;

async function shell({ width, height, touch }) {
    const ctx = await browser.newContext({
        viewport: { width, height }, hasTouch: touch, isMobile: touch,
        deviceScaleFactor: 1,
    });
    const page = await ctx.newPage();
    const pageErrors = [];
    page.on('pageerror', e => pageErrors.push(String(e)));
    await page.addInitScript(EMIT_PRELUDE);
    await page.goto(BASE, { waitUntil: 'load' });
    await page.waitForFunction(() => typeof SessionManager !== 'undefined'
        && typeof TerminalManager !== 'undefined' && !!window.socket,
    null, { timeout: 15000 });
    await page.evaluate(() => {
        SessionManager.setSplitLayout(1, 'default');
        SessionManager.createSession({
            session_id: 's1', host: 'tiny', port: 22, username: 'root',
            auth_type: 'key', key_id: 'k1', display_name: 'tiny',
            use_tmux: true, tmux_session_name: 'visual-s1', via_jump: null,
        });
        SessionManager.assignSessionToPane('s1', 0);
        SessionManager.setActivePane(0);
    });
    await page.waitForTimeout(600);
    return { ctx, page, pageErrors };
}

// The page's own clipboard object, and one per browser it has to live with.
const CLIPBOARD = `
    window.__written = [];
    window.__copyCommand = document.execCommand.bind(document);
    window.__inGesture = false;
    window.addEventListener('click', e => {
        window.__inGesture = e.isTrusted;
        setTimeout(() => { window.__inGesture = false; }, 0);
    }, true);
    window.useClipboard = (mode) => {
        const refused = () => mode === 'gesture' && !window.__inGesture;
        const value = mode === 'http' ? undefined : {
            writeText: async (text) => {
                if (refused()) throw new DOMException('refused', 'NotAllowedError');
                window.__written.push(text);
            },
        };
        Object.defineProperty(navigator, 'clipboard', { configurable: true, value });
        document.execCommand = (...args) => !refused() && window.__copyCommand(...args);
    };
`;
const errors = [];
const osc52 = (page, text) => page.evaluate(t => {
    const bytes = String.fromCharCode(...new TextEncoder().encode(t));
    return new Promise(done => TerminalManager.terminals.s1.write(
        `\x1b]52;c;${btoa(bytes)}\x07`, () => setTimeout(done, 60)));
}, text);
const use = (page, mode) => page.evaluate((m) => {
    window.useClipboard(m);
    window.__written.length = 0;
    document.getElementById('notificationContainer').replaceChildren();
}, mode);
const written = page => page.evaluate(() => window.__written);
const notices = page => page.evaluate(() =>
    [...document.querySelectorAll('#notificationContainer .notification')].map(n => ({
        text: n.firstChild.textContent,
        button: n.querySelector('button')?.textContent ?? null,
    })));
const t = (page, key) => page.evaluate(k => window.i18n.t(k), key);
const fire = (page, evt, payload) => page.evaluate(
    ([e, p]) => window.socket.__fire(e, p), [evt, payload]);
// The checks after it say what was missing, so a notice that is not there does
// not end the run.
const pressCopy = (page, how) => page.locator('.notification-action')[how]({ timeout: 2000 })
    .catch(() => {});
// What a user gets from Ctrl+V in some other field.
const pasted = async (page) => {
    await page.evaluate(() => {
        const box = document.createElement('textarea');
        box.id = '__paste';
        box.style.cssText = 'position:fixed;top:0;left:0;z-index:99999';
        document.body.append(box);
        box.focus();
    });
    await page.keyboard.press('Control+KeyV');
    await page.waitForTimeout(100);
    return page.evaluate(() => {
        const box = document.getElementById('__paste');
        box.remove();
        return box.value;
    });
};

for (const type of [chromium, webkit]) {
    const name = type.name();
    browser = await type.launch();

    // ── desktop ──────────────────────────────────────────────────────────
    {
        const { ctx, page, pageErrors } = await shell({ width: 1280, height: 800, touch: false });
        await page.evaluate(CLIPBOARD);

        await use(page, 'secure');
        await osc52(page, 'chép ăâđ');
        check(`§1 [${name}] a copy from the host lands`, await written(page), ['chép ăâđ']);
        check(`§1 [${name}] silently`, await notices(page), []);

        await use(page, 'http');
        await page.evaluate(() => {
            const field = document.createElement('textarea');
            field.id = '__field';
            field.value = 'typing here';
            field.style.position = 'fixed';
            document.body.append(field);
            field.focus();
            field.setSelectionRange(3, 6);
        });
        await osc52(page, 'chép qua http');
        check(`§2 [${name}] the focus and the caret stay where they were`,
            await page.evaluate(() => {
                const f = document.activeElement;
                return [f.id, f.selectionStart, f.selectionEnd];
            }), ['__field', 3, 6]);
        await page.evaluate(() => document.getElementById('__field').remove());
        check(`§2 [${name}] a copy from the host lands on plain http`,
            await pasted(page), 'chép qua http');
        check(`§2 [${name}] silently`, await notices(page), []);

        await use(page, 'gesture');
        const press = await t(page, 'clipboard.pressCopy');
        const copy = await t(page, 'terminal.linkCopy');
        await osc52(page, 'first');
        await osc52(page, 'second');
        check(`§3 [${name}] refused, one notice holds the newest copy`,
            await notices(page), [{ text: press, button: copy }]);
        await page.evaluate(() => TerminalManager.terminals.s1.focus());
        await pressCopy(page, 'click');
        await page.waitForTimeout(60);
        check(`§3 [${name}] its button copies it`, await written(page), ['second']);
        check(`§3 [${name}] says so, and the notice is gone`, await notices(page),
            [{ text: await t(page, 'clipboard.copied'), button: null }]);
        check(`§3 [${name}] the terminal keeps its focus`, await page.evaluate(() =>
            document.activeElement.classList.contains('xterm-helper-textarea')), true);

        await use(page, 'secure');
        await fire(page, 'session_used_elsewhere', { session_id: 's1' });
        await osc52(page, 'theirs');
        check(`§4 [${name}] another device's copy is not taken`,
            [await written(page), await notices(page)], [[], []]);
        await page.evaluate(() => window.emitTerminalInput('s1', 'x'));
        await osc52(page, 'ours');
        check(`§4 [${name}] used again, this page takes it`, await written(page), ['ours']);

        const open = (file, payload, event = 'preview_data') => page.evaluate(
            ([f, p, e]) => {
                window.FilePreview.open('s1', '/root/' + f, f);
                if (p) window.socket.__fire(e, {
                    session_id: 's1', path: '/root/' + f, filename: f, ...p });
            }, [file, payload, event]);
        const copyShown = () => page.locator('#previewCopyBtn').isVisible();
        await use(page, 'http');
        await open('a.txt', null);
        check(`§5 [${name}] no Copy while the file is loading`, await copyShown(), false);
        await open('a.txt', { content: 'AAA\n', size: 4 });
        check(`§5 [${name}] a text file offers it`, await copyShown(), true);
        await page.click('#previewCopyBtn');
        await page.waitForTimeout(60);
        check(`§5 [${name}] and says it copied`, await notices(page),
            [{ text: await t(page, 'clipboard.copied'), button: null }]);
        check(`§5 [${name}] on plain http: the file is on the clipboard`,
            await pasted(page), 'AAA\n');
        await open('blob.dat', { is_binary: true, size: 9 });
        check(`§5 [${name}] a binary file after it offers none`, await copyShown(), false);
        await open('gone.txt', { error: 'No such file' }, 'preview_error');
        check(`§5 [${name}] nor does an error`, await copyShown(), false);
        await open('pic.png', null);
        check(`§5 [${name}] nor an image`, await copyShown(), false);
        await open('b.txt', { content: 'BBB\n', size: 4 });
        await fire(page, 'edit_data', { session_id: 's1', path: '/root/b.txt', content: 'BBB\n' });
        check(`§5 [${name}] the editor has no Copy`, await copyShown(), false);
        await page.evaluate(() => window.FilePreview.cancelEdit());
        check(`§5 [${name}] leaving it brings Copy back`, await copyShown(), true);
        await page.evaluate(() => window.FilePreview.close());

        await use(page, 'secure');
        await fire(page, 'ssh_error', {
            session_id: 's1', error: 'server words', code: 'input_stalled' });
        check(`§6 [${name}] a stalled paste is reported in the page's language`,
            await notices(page), [{ text: await t(page, 'terminal.inputStalled'), button: null }]);

        errors.push(...pageErrors.map(e => `${name} desktop: ${e}`));
        await ctx.close();
    }

    // ── touch ────────────────────────────────────────────────────────────
    {
        const { ctx, page, pageErrors } = await shell({ width: 390, height: 844, touch: true });
        await page.evaluate(CLIPBOARD);
        await use(page, 'gesture');
        await page.evaluate(() => document.getElementById('mobileInput').focus());
        await osc52(page, 'từ máy chủ');
        await page.waitForTimeout(600);   // the notice slides in over 0.4 s
        if (process.env.SHOT_DIR) {
            await page.screenshot({ path: path.join(process.env.SHOT_DIR, `notice-${name}.png`) });
        }
        const box = await page.locator('.notification-action')
            .boundingBox({ timeout: 2000 }).catch(() => ({ height: 0 }));
        check(`§3 [${name}] touch: the button is 44 px and on the screen`,
            [box.height >= 44, box.x >= 0, box.x + box.width <= 390, box.y >= 0],
            [true, true, true, true]);
        await pressCopy(page, 'tap');
        await page.waitForTimeout(100);
        check(`§3 [${name}] touch: a tap copies`, await written(page), ['từ máy chủ']);
        check(`§3 [${name}] touch: the composer keeps its focus, and the keyboard with it`,
            await page.evaluate(() => document.activeElement.id), 'mobileInput');
        errors.push(...pageErrors.map(e => `${name} touch: ${e}`));
        await ctx.close();
    }
    await browser.close();
}

check('§Z no page errors', errors, []);
server.close();
console.log(`\nclipboard_routes: ${pass} pass / ${fail} fail`);
process.exit(fail ? 1 : 0);
