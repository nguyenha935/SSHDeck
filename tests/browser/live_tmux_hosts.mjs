#!/usr/bin/env node
/*
 * The two kinds of host whose tmux sessions were broken, against a real one.
 *
 *   §1 the account's login shell is zsh (every macOS account, many Linux ones).
 *      zsh expands a bare `=name` to the path of a command of that name, and
 *      every exact-match tmux target was sent bare: nothing attached, typing
 *      went nowhere, and Close left the session on the host.
 *   §2 the host has no tmux, so SSHDeck's own 3.8 runs there.
 *      - Esc reaches the program at once. With no pixel size on the PTY tmux
 *        3.8 waits for an answer the browser never gives, and holds every Esc
 *        500 ms: Esc took half a second and Esc, j arrived as Alt+j.
 *      - 24-bit colour arrives as the program sent it, not as one of 256.
 *      - the session keeps 10000 lines, what the Scrollback setting offers.
 *
 * Run (from source/): node tests/browser/live_tmux_hosts.mjs
 */
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { W, launch, login, connectSSH, settle, focusTerminal, onTarget, copyToTarget }
    from './harness_live.mjs';

let pass = 0, fail = 0;
function check(label, actual, expected) {
    const a = JSON.stringify(actual), e = JSON.stringify(expected);
    if (a === e) { pass++; console.log(`PASS  ${label}`); }
    else { fail++; console.log(`FAIL  ${label}\n        expected ${e}\n        actual   ${a}`); }
}

// Logs what the program in the pane reads, and when. Runs until `q`.
const LOG = `/tmp/keys.${process.pid}.log`;
const READER = path.join(fs.mkdtempSync(path.join(os.tmpdir(), 'sshdeck-keys-')), 'keys.py');
fs.writeFileSync(READER, `
import os, sys, termios, time, tty
old = termios.tcgetattr(0)
tty.setraw(0)
print('READY', flush=True)
with open('${LOG}', 'w', buffering=1) as log:
    while True:
        data = os.read(0, 64)
        log.write('%.0f %s\\n' % (time.time() * 1000, data.hex()))
        if data == b'q':
            break
termios.tcsetattr(0, termios.TCSADRAIN, old)
`);
const reads = () => onTarget(W, `cat ${LOG}`).trim().split('\n').filter(Boolean)
    .map(l => l.split(' ')).map(([at, hex]) => ({ at: Number(at), hex }));
const screen = (page, sid) => page.evaluate((s) => {
    const t = TerminalManager.terminals[TerminalManager.sessionTerminals[s][0]];
    return Array.from({ length: t.rows }, (_, i) =>
        t.buffer.active.getLine(t.buffer.active.baseY + i)?.translateToString(true) || '');
}, sid);
const waitForScreen = async (page, sid, pattern) => {
    for (let i = 0; i < 50; i++) {
        if ((await screen(page, sid)).some(l => pattern.test(l))) return true;
        await page.waitForTimeout(200);
    }
    return false;
};
const close = async (page, sid) => {
    await page.evaluate(s => window.socket.emit('ssh_disconnect', { session_id: s }), sid);
    await page.waitForTimeout(2500);
};

const { browser, page } = await launch();
let sid = null;
try {
    await login(page);

    // §1 -- .zshrc exists, or zsh opens its first-use questionnaire.
    onTarget(W, `touch /home/${W.sshUser}/.zshrc; chown ${W.sshUser}: /home/${W.sshUser}/.zshrc;`
        + ` usermod --shell /usr/bin/zsh ${W.sshUser}`, { root: true });
    sid = await connectSSH(page);
    await focusTerminal(page, sid);
    await page.keyboard.type('echo zsh-$((40+2))');
    await page.keyboard.press('Enter');
    check('§1 zsh: what is typed runs in the session', await waitForScreen(page, sid, /^zsh-42/), true);
    check('§1 zsh: the session is on the host',
        onTarget(W, 'tmux ls -F "#{session_name}"').startsWith('sshdeck_'), true);
    await close(page, sid);
    sid = null;
    check('§1 zsh: Close ends the tmux session on the host',
        onTarget(W, 'tmux ls 2>/dev/null || true').trim(), '');

    // §2 -- the host loses its tmux; the account may not install one.
    onTarget(W, `usermod --shell /bin/bash ${W.sshUser}; mv /usr/bin/tmux /usr/bin/tmux.away`,
        { root: true });
    const own = '"$HOME/.local/share/sshdeck/bin/tmux" -L sshdeck';
    sid = await connectSSH(page);
    await focusTerminal(page, sid);
    check('§2 SSHDeck\'s own tmux runs the session',
        /^tmux 3\.8/.test(onTarget(W, `HOME=/home/${W.sshUser}; ${own} -V`)), true);
    check('§2 it keeps as many lines as the Scrollback setting offers',
        onTarget(W, `HOME=/home/${W.sshUser}; ${own} list-panes -a -F "#{history_limit}"`).trim(),
        '10000');

    await page.keyboard.type("clear; printf '\\033[38;2;18;52;86mTRUE\\033[0m\\n'");
    await page.keyboard.press('Enter');
    await waitForScreen(page, sid, /^TRUE/);
    check('§2 a 24-bit colour is that colour on the page', await page.evaluate((s) => {
        const t = TerminalManager.terminals[TerminalManager.sessionTerminals[s][0]];
        const b = t.buffer.active;
        for (let y = 0; y < t.rows; y++) {
            const line = b.getLine(b.baseY + y);
            if (!line || !line.translateToString(true).startsWith('TRUE')) continue;
            const cell = line.getCell(0);
            return { rgb: cell.isFgRGB(), color: cell.getFgColor().toString(16) };
        }
        return null;
    }, sid), { rgb: true, color: '123456' });

    const reader = copyToTarget(W, READER);
    await page.keyboard.type(`clear; python3 ${reader}`);
    await page.keyboard.press('Enter');
    check('§2 the reader is up', await waitForScreen(page, sid, /^READY/), true);
    // tmux asks its own start-up questions for 5 s after an attach and holds
    // Esc meanwhile; what is measured is every Esc after that.
    await page.waitForTimeout(6000);
    const pressed = [];
    for (let i = 0; i < 3; i++) {
        pressed.push(await page.evaluate(() => Date.now()));
        await page.keyboard.press('Escape');
        await page.waitForTimeout(700);
    }
    const escapes = reads();
    const delays = escapes.map((r, i) => r.at - pressed[i]);
    console.log(`      Esc reached the program after ${delays.join(', ')} ms`);
    check('§2 each Esc arrives on its own', escapes.map(r => r.hex), ['1b', '1b', '1b']);
    check('§2 and within 200 ms', delays.every(ms => ms < 200), true);
    await page.keyboard.press('Escape');
    await page.waitForTimeout(200);
    await page.keyboard.press('j');
    await page.waitForTimeout(700);
    check('§2 Esc, then j: two keys, not Alt+j',
        reads().slice(3).map(r => r.hex), ['1b', '6a']);
    await page.keyboard.press('q');
    await settle(page, sid);
} finally {
    if (sid) await close(page, sid);
    await browser.close();
    fs.rmSync(path.dirname(READER), { recursive: true, force: true });
    onTarget(W, `rm -f ${LOG} /home/${W.sshUser}/keys.py /home/${W.sshUser}/.zshrc;`
        + ` rm -rf /home/${W.sshUser}/.local/share/sshdeck;`
        + ` usermod --shell /bin/bash ${W.sshUser};`
        + ' [ ! -e /usr/bin/tmux.away ] || mv /usr/bin/tmux.away /usr/bin/tmux', { root: true });
}
console.log(`live_tmux_hosts: ${pass} pass / ${fail} fail`);
process.exit(fail ? 1 : 0);
