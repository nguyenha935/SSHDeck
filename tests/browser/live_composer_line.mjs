#!/usr/bin/env node
/*
 * Live gate: what the phone's box says is what the remote line holds, against
 * a real bash and dash in a real tmux: SSHDeck's own, which says whether the
 * program takes a bracketed paste, and (§8) the host's tmux 3.3a, which cannot.
 *
 *   §1 lines pasted at bash are all on the line, none of them run; Send runs
 *      them in order; Enter then Backspace leaves the line as it was
 *   §2 the same paste at dash, which has no bracketed paste, stays in the box
 *      until Send
 *   §3 Ctrl on the keypad, a tap on the box, c: the running command stops
 *   §4 a command wrapped over the pane's width comes back whole after a reload,
 *      and clearing the box clears the line
 *   §5 Tab on the keypad: the box follows the completion
 *   §6 a Send the connection took with it comes back, and sending it again
 *      runs it once and whole
 *   §7 the saved transcript holds the lines that were printed
 *   §8 a tmux that cannot say: pasted lines wait in the box, and Send runs them
 *      in order in bash and in dash
 */
import crypto from 'node:crypto';
import path from 'node:path';
import { launch, login, settle, check, summary, C, W, copyToTarget, onTarget }
    from './harness_live.mjs';

const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const state = { pass: 0, fail: 0, failures: [] };
const ok = check(state);

// An account of its own for SSHDeck's tmux: with it in place SSHDeck uses it
// for every session of that account, and the other gates share `deck`.
const OWN = { user: 'decktmux', pass: crypto.randomBytes(12).toString('hex') };
const arch = process.arch === 'arm64' ? 'aarch64' : 'x86_64';
const binary = copyToTarget(W, path.resolve(import.meta.dirname,
    `../../vendor/tmux/tmux-3.8-linux-${arch}`));
const bin = `/home/${OWN.user}/.local/share/sshdeck/bin`;
onTarget(W, `useradd --create-home --shell /bin/bash ${OWN.user}`
    + ` && echo ${OWN.user}:${OWN.pass} | chpasswd && mkdir -p ${bin}`
    + ` && mv ${binary} ${bin}/tmux && chmod 755 ${bin}/tmux`
    + ` && chown -R ${OWN.user}: /home/${OWN.user}`, { root: true });

const { browser, page } = await launch({ width: 390, height: 844, touch: true });
let sid = null;
const profiles = [];
const connect = async (username, password) => {
    const saved = await page.evaluate((payload) => new Promise(resolve => {
        window.socket.emit('save_profile', payload, resolve);
    }), {
        name: `Live composer ${username}`, host: C.SSH_HOST, port: Number(C.SSH_PORT),
        username, auth_type: 'password', password, use_tmux: true,
    });
    const id = saved.profile.id;
    profiles.push(id);
    await page.waitForFunction((id) => ProfileManager.getProfile(id), id);
    await page.evaluate((id) => window.launchProfileForPane(id, 0), id);
    const session = await page.waitForFunction((user) => Object.values(SessionManager.sessions)
        .find(s => s.connected && s.username === user)?.id, username, { timeout: 45000 });
    sid = await session.jsonValue();
    await page.waitForFunction((id) => SessionManager.getActiveSession() === id, sid);
    await settle(page, sid);
};
try {
    await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
    await login(page);
    await connect(OWN.user, OWN.pass);

    const screen = () => page.evaluate((id) => {
        const { active } = TerminalManager.terminals[id].buffer;
        return Array.from({ length: active.length }, (_, i) => {
            const line = active.getLine(i);
            return (line.isWrapped ? '' : '\n') + line.translateToString(true);
        }).join('');
    }, sid);
    const seen = async (what, timeout = 8000) => {
        const until = Date.now() + timeout;
        for (;;) {
            const text = await screen();
            if (what.test(text)) return true;
            if (Date.now() > until) {
                console.log(`      not seen: ${what}\n${text.trimEnd()}`);
                return false;
            }
            await sleep(100);
        }
    };
    const box = () => page.inputValue('#mobileInput');
    const send = async () => { await page.tap('#mobileSendBtn'); await sleep(300); };
    const type = async (text) => {
        await page.tap('#mobileInput');
        await page.keyboard.type(text, { delay: 5 });
        await sleep(400);
    };
    const paste = async (text) => {
        await page.tap('#mobileInput');
        await page.evaluate(t => navigator.clipboard.writeText(t), text);
        await page.keyboard.press('Control+V');
        await sleep(800);
    };
    const clear = async () => {
        await type('clear');
        await send();
        await sleep(400);
    };
    const keypad = async (...selectors) => {
        await page.tap('#mobileKeypadBtn');
        for (const selector of selectors) {
            await page.tap(`#mobileKeypad ${selector}`);
            await sleep(120);
        }
    };
    const prompt = async (label) => {
        ok(label, await seen(/\$ ?$/m, 20000), true);
        await type("PS1='$ '");
        await send();
        await clear();
    };
    const dash = async (label) => {
        await type("PS1='% ' dash");
        await send();
        ok(`${label} dash is waiting`, await seen(/\n% ?$/m), true);
        await paste('echo aa$((1+1))\necho bb$((1+1))');
        ok(`${label} dash: nothing ran`, /aa2/.test(await screen()), false);
        ok(`${label} dash: the box holds both lines`, await box(),
            'echo aa$((1+1))\necho bb$((1+1))');
        await send();
        ok(`${label} dash: Send runs both in order`,
            await seen(/aa2[^]*bb2/), true);
        await type('exit');
        await send();
        await clear();
    };
    await prompt('§1 a prompt');

    await paste('echo one\necho "a\tb" | wc -c\necho three');
    ok('§1 bash: every pasted line is on the line',
        await seen(/\$ echo one\necho "a +b" \| wc -c\necho three$/m), true);
    ok('§1 bash: none of them ran', /^one$/m.test(await screen()), false);
    await send();
    ok('§1 bash: Send runs them in order', await seen(/\none\n4\nthree\n\$/), true);
    await clear();
    await type('echo abc');
    await page.keyboard.press('Enter');
    await sleep(400);
    await page.keyboard.press('Backspace');
    await sleep(400);
    ok('§1 bash: Enter then Backspace leaves the box', await box(), 'echo abc');
    await send();
    ok('§1 bash: and the line, whole', await seen(/\nabc\n/), true);

    await clear();
    await dash('§2');

    await type('sleep 300');
    await send();
    await keypad('[data-keypad-page="2"]', '[data-keypad-modifier="ctrl"]');
    await type('c');
    ok('§3 the command is stopped', await seen(/sleep 300\n\^C\n\$/), true);
    ok('§3 and the box is empty', await box(), '');
    await clear();

    const long = 'echo aaaaaaaaaa bbbbbbbbbb cccccccccc dddddddddd eeeeeeeeee ffff';
    await type(long);
    await page.reload({ waitUntil: 'load' });
    await page.waitForFunction((id) => typeof SessionManager !== 'undefined'
        && SessionManager.sessions[id]?.connected, sid, { timeout: 45000 });
    await settle(page, sid);
    await page.waitForFunction(() => document.getElementById('mobileInput').value !== '',
        null, { timeout: 15000 }).catch(() => {});
    ok('§4 the wrapped command comes back whole', await box(), long);
    await page.tap('#mobileInput');
    await page.evaluate(() => document.getElementById('mobileInput').select());
    await page.keyboard.press('Backspace');
    await sleep(500);
    await type('echo clean$((1+1))');
    ok('§4 clearing the box clears the line', await seen(/\n\$ echo clean/), true);
    await send();
    ok('§4 and the next command is only itself', await seen(/\nclean2\n/), true);

    await type('mkdir -p /tmp/deckproj-long && cd /tmp');
    await send();
    await clear();
    await type('ls deckpro');
    await keypad('[data-key="Tab"]');
    await sleep(1500);
    ok('§5 the box follows Tab', await box(), 'ls deckproj-long/');
    await page.tap('#mobileInput');
    await page.evaluate(() => document.getElementById('mobileInput').select());
    await page.keyboard.insertText('pwd');
    await sleep(500);
    await send();
    ok('§5 replacing it ran only the new command', await seen(/\$ pwd\n\/tmp\n/), true);
    await type('rmdir deckproj-long; cd');
    await send();
    await clear();

    // The link dies under the page: what it writes from here on is lost.
    await type('echo HALF');
    await page.evaluate(() => { window.socket.io.engine.transport.send = () => {}; });
    await page.keyboard.type('$((1+1))');
    await send();
    ok('§6 Send empties the box', await box(), '');
    await page.evaluate(() => window.socket.io.engine.transport.ws.close());
    await page.waitForFunction(() => window.socket.connected
        && document.getElementById('mobileInput').value !== '', null, { timeout: 20000 })
        .catch(() => {});
    ok('§6 the text is back in the box', await box(), 'echo HALF$((1+1))');
    await sleep(2500);
    ok('§6 and did not run by itself', /HALF2/.test(await screen()), false);
    await send();
    ok('§6 sent again, it runs whole, once', await seen(/\$ echo HALF\$\(\(1\+1\)\)\nHALF2\n\$ $/m), true);

    // Paced: of a burst tmux paints only the end, so the rest never arrives.
    await type('for i in $(seq 1 60); do echo OUT-$i; sleep 0.05; done');
    await send();
    ok('§7 the output is there', await seen(/OUT-60/, 15000), true);
    const transcript = await page.evaluate((id) => TerminalManager.getCleanTranscript(id), sid);
    // By the marker, not by the line: the clock in tmux's status bar may be
    // painted into the middle of the stream.
    ok('§7 the transcript holds every line', Array.from({ length: 60 },
        (_, i) => `OUT-${i + 1}`).filter(l => !new RegExp(`${l}\\b`).test(transcript)), []);
    await connect(C.SSH_USER, C.SSH_PASS);
    await prompt('§8 a prompt');
    await paste('echo one$((1+1))\necho three$((1+1))');
    ok('§8 bash: only the first line is on the line',
        await seen(/\$ echo one\$\(\(1\+1\)\)\s*(\n\[|$)/), true);
    ok('§8 bash: nothing ran', /one2/.test(await screen()), false);
    await send();
    ok('§8 bash: Send runs them in order', await seen(/\none2\nthree2\n\$/), true);
    await clear();
    await dash('§8');
} catch (e) {
    console.log(`PROBE ERROR: ${String(e).slice(0, 400)}`);
    state.fail++;
} finally {
    await page.evaluate((ids) => {
        for (const id of Object.keys(SessionManager.sessions)) {
            window.socket.emit('ssh_disconnect', { session_id: id });
        }
        for (const id of ids) window.socket.emit('delete_profile', { profile_id: id });
    }, profiles).catch(() => {});
    await sleep(2000);
    await browser.close();
}
summary('live_composer_line', state);
process.exit(state.fail ? 1 : 0);
