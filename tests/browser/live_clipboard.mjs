#!/usr/bin/env node
/*
 * Live gate: copy and paste through real OpenSSH and real tmux, on the two
 * tmux a session can run in -- the host's own (Debian 12's 3.3a, older than
 * `send-keys -K`) and SSHDeck's (static, its own server, on no PATH).
 *
 *   §1 right click, then paste, at a prompt: the text goes to the prompt.
 *      tmux used to open its own menu on the press, and that menu took the
 *      text as commands: `h` split the pane, `X` killed the session.
 *   §2 a paste larger than one SSH packet (32 KB) arrives whole, ASCII and
 *      Vietnamese, inside its bracketed-paste markers.
 *   §3 typing and pasting after scrolling back reach the prompt.
 *   §4 a program's OSC 52 reaches the browser's clipboard on SSHDeck's own
 *      tmux.
 *   §5 with the session open on two devices, a copy lands on the one in use.
 */
import crypto from 'node:crypto';
import { launch, login, connectSSH, attachExisting, check, summary, num, onTarget, W, BASE }
    from './harness_live.mjs';

const state = { pass: 0, fail: 0, failures: [] };
const ok = check(state);
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const until = async (probe, timeout = 6000) => {
    const deadline = Date.now() + timeout;
    let value = await probe();
    while (!value && Date.now() < deadline) {
        await sleep(150);
        value = await probe();
    }
    return value;
};
const HOST_TMUX = 'tmux';
const OWN_TMUX = `/home/${W.sshUser}/.local/share/sshdeck/bin/tmux -L sshdeck`;

// One open session: the page, and the tmux that runs it, asked out of band.
const world = (page, sid, tmux, name) => {
    const ask = (args) => onTarget(W, `${tmux} ${args}`).trimEnd();
    return {
        page, sid,
        panes: () => { try { return ask(`list-panes -t '=${name}:' -F '#{pane_id}'`).split('\n').length; } catch { return 0; } },
        inMode: () => ask(`display-message -p -t '=${name}:' '#{pane_in_mode}'`) === '1',
        screen: () => ask(`capture-pane -p -J -t '=${name}:'`),
        async point() {
            const box = await page.evaluate((s) => {
                const key = TerminalManager.sessionTerminals[s][0];
                const r = TerminalManager.terminals[key].element
                    .querySelector('.xterm-screen').getBoundingClientRect();
                return { x: r.x + r.width / 2, y: r.y + r.height / 2 };
            }, sid);
            return [box.x, box.y];
        },
        async clear() {
            await page.evaluate(s => TerminalManager.terminals[
                TerminalManager.sessionTerminals[s][0]].focus(), sid);
            await page.keyboard.press('Control+KeyU');
            await page.keyboard.press('Control+KeyL');
            await sleep(300);
        },
        async paste(text) {
            await page.evaluate(t => navigator.clipboard.writeText(t), text);
            await page.keyboard.press('Control+KeyV');
        },
        async run(line) {
            await page.keyboard.type(line);
            await page.keyboard.press('Enter');
        },
    };
};
const clipboard = (page) => page.evaluate(() => navigator.clipboard.readText());
const tmuxName = (page, sid) => page.evaluate(
    s => SessionManager.sessions[s].tmuxSessionName, sid);
const device = async () => {
    const d = await launch();
    await d.ctx.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: BASE });
    await login(d.page);
    return d;
};
const osc52 = (text) => `printf '\\033]52;c;%s\\a' ${Buffer.from(text).toString('base64')}`;

async function rightClickThenPaste(s, label, text) {
    await s.clear();
    await s.page.mouse.move(...await s.point());
    await s.page.mouse.down({ button: 'right' });
    await sleep(100);   // a hand's press: long enough for tmux to answer it
    await s.page.mouse.up({ button: 'right' });
    await sleep(500);
    await s.paste(text);
    await until(() => s.panes() !== 1 || s.screen().includes(text));
    ok(`§1 [${label}] the session is still there, in one pane`, s.panes(), 1);
    ok(`§1 [${label}] and the text is at the prompt`,
        s.panes() === 1 && s.screen().includes(text), true);
    await s.clear();
}

const first = await device();
let second = null;
let moved = false;
const sids = [];
try {
    const { page } = first;
    let sid = await connectSSH(page);
    sids.push(sid);
    const s = world(page, sid, HOST_TMUX, await tmuxName(page, sid));
    num('the host\'s tmux', onTarget(W, 'tmux -V').trim());

    await rightClickThenPaste(s, 'host tmux', 'hello world');

    onTarget(W, `cat > /tmp/receive.py <<'PY'
import os, sys, tty
tty.setraw(0)
sys.stdout.write('\\x1b[?2004hREADY'); sys.stdout.flush()
got = b''
while not got.endswith(b'\\x1b[201~') and not got.endswith(b'\\x03'):
    got += os.read(0, 65536)
open(sys.argv[1], 'wb').write(got)
sys.stdout.write('\\x1b[?2004l\\r\\n')
os.system('stty sane')
PY`);
    for (const [label, text] of [['ASCII', 'x'.repeat(100000)],
        ['Vietnamese', 'Tôi muốn sao chép. '.repeat(2000)]]) {
        await s.clear();
        await s.run(`python3 /tmp/receive.py /tmp/got-${label}`);
        await until(() => page.evaluate(id => TerminalManager.terminals[
            TerminalManager.sessionTerminals[id][0]].modes.bracketedPasteMode, sid)
            && s.screen().includes('READY'));
        await s.paste(text);
        await until(() => onTarget(W, `test -s /tmp/got-${label} && echo y || true`).trim(), 8000);
        const got = onTarget(W, `test -s /tmp/got-${label} && sha256sum < /tmp/got-${label} || true`)
            .split(' ')[0];
        ok(`§2 a paste of ${Buffer.byteLength(text)} bytes arrives whole (${label})`, got,
            crypto.createHash('sha256').update(`\x1b[200~${text}\x1b[201~`).digest('hex'));
        if (!got) await page.keyboard.press('Control+KeyC');
        await sleep(300);
    }

    for (const how of ['typed', 'pasted']) {
        await s.clear();
        await s.run('seq 1 200');
        await until(() => /^200$/m.test(s.screen()));
        await page.mouse.move(...await s.point());
        for (let i = 0; i < 3; i++) { await page.mouse.wheel(0, -120); await sleep(120); }
        ok(`§3 the wheel scrolls back into tmux's history (${how})`,
            await until(() => s.inMode()), true);
        if (how === 'typed') {
            await page.keyboard.type('uptime');
            await until(() => s.screen().includes('uptime'));
            ok('§3 what is typed then is at the prompt',
                [s.inMode(), /\$ uptime$/.test(s.screen())], [false, true]);
            continue;
        }
        // Several lines, because tmux 3.3a turns bracketed paste off while it
        // scrolls: sent bare, the first line would run.
        await s.paste('echo one\necho two');
        await until(() => s.screen().includes('echo two'));
        await sleep(300);
        ok('§3 what is pasted then is at the prompt, and has not run',
            [s.inMode(), /\$ echo one\necho two$/.test(s.screen())], [false, true]);
    }

    // The host loses its tmux, so the next session gets SSHDeck's.
    moved = true;
    onTarget(W, 'mv /usr/bin/tmux /usr/bin/tmux.away', { root: true });
    sid = await connectSSH(page);
    sids.push(sid);
    const name = await tmuxName(page, sid);
    const own = world(page, sid, OWN_TMUX, name);
    num('SSHDeck\'s tmux', onTarget(W, `${OWN_TMUX} -V; command -v tmux || echo not on PATH`).trim());

    await rightClickThenPaste(own, 'SSHDeck\'s tmux', 'export X=1');

    await page.evaluate(() => navigator.clipboard.writeText('SENTINEL'));
    await own.clear();
    await own.run(osc52('chép từ chương trình'));
    ok('§4 a program\'s copy reaches the clipboard on SSHDeck\'s own tmux',
        await until(async () => (await clipboard(page)) !== 'SENTINEL')
            ? await clipboard(page) : 'nothing arrived', 'chép từ chương trình');

    second = await device();
    const joined = await attachExisting(second.page);
    if (joined.sid !== sid) {
        await second.page.evaluate(id => SessionManager.switchSession(id), sid);
    }
    const there = world(second.page, sid, OWN_TMUX, name);
    ok('§5 both devices show the session', Boolean(await until(() =>
        onTarget(W, `${OWN_TMUX} list-clients -t '=${name}:'`).trim().split('\n').length === 2)), true);
    for (const [label, from, other] of [['first', own, there], ['second', there, own]]) {
        await from.page.evaluate(() => navigator.clipboard.writeText('SENTINEL'));
        await other.page.evaluate(() => navigator.clipboard.writeText('MINE'));
        await from.clear();
        await from.run(osc52(`from the ${label}`));
        await until(async () => (await clipboard(from.page)) !== 'SENTINEL');
        await sleep(500);
        ok(`§5 a copy made on the ${label} device lands there, and only there`,
            [await clipboard(from.page), await clipboard(other.page)],
            [`from the ${label}`, 'MINE']);
    }
    ok('no page errors', [...first.pageErrors, ...second.pageErrors], []);
} catch (e) {
    console.log(`PROBE ERROR: ${String(e.stack || e).slice(0, 700)}`);
    state.fail++;
} finally {
    for (const sid of sids) {
        await first.page.evaluate(
            (id) => window.socket.emit('ssh_disconnect', { session_id: id }), sid).catch(() => {});
    }
    await sleep(1500);
    if (moved) {
        onTarget(W, 'mv /usr/bin/tmux.away /usr/bin/tmux; rm -rf '
            + `/home/${W.sshUser}/.local/share/sshdeck`, { root: true });
    }
    await second?.browser.close();
    await first.browser.close();
}
summary('live_clipboard', state);
process.exit(state.fail ? 1 : 0);
