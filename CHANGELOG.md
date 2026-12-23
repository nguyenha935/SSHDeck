# Changelog

All notable changes to SSHDeck are recorded here.

This project follows [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- A password profile can save its password and its jump host's password,
  encrypted on the server and never sent back to the browser. Such a profile
  connects in one tap, and its sessions reconnect (and come back after a
  restart) without asking again.
- **A Tailscale of one's own.** Settings → Tailscale connects the account's own
  tailnet; the machines in it are listed and reached through it, by that account
  only. The Docker image brings `tailscaled` (about 40 MB); `USER_TAILSCALE_MAX`,
  also in Settings → System, limits how many accounts are connected at once.
- **Allow private network** in Settings → Users, for an account that is not an
  administrator.
- **Sign out other devices** in Settings → Account ends every other login of the
  account. SSH sessions keep running.
- Shortcuts that work while you type in the terminal: Ctrl+Shift+F search,
  Ctrl+Shift+K palette, Ctrl+Shift+L command library, Ctrl+Shift+E new
  connection, Ctrl+Shift+] and [ to step through sessions, Ctrl+? for the list.
  Ctrl+Shift+N and Ctrl+Tab are gone: a browser tab never receives them.
- *Search in Terminal* in the account menu and the palette.
- Uploading or copying onto a name that is taken asks whether to skip or
  overwrite, for one file or for all of them. Saving a file that changed on the
  server since it was opened asks too.
- `MAX_DOWNLOADS_PER_USER`, `MAX_LISTING_ENTRIES`, `RATELIMIT_LOGIN_NAME_LIMIT`
  and the value `auto` for `SESSION_COOKIE_SECURE` (docs/configuration.md).

### Changed

- **An account that is not an administrator connects to public addresses only**
  until an administrator allows it the private network. Existing accounts need
  that permission too if they use hosts on the server's LAN or tailnet.
- Accepted host keys are kept per account, up to 5,000. An existing
  administrator gets a copy of the shared list, any other account the hosts it
  has saved or has a session on. The old file stays, unused.
- **Every browser signs in again once** after this update. A login now ends on
  the server after seven days, with a lock and with the account.
- The right mouse button in the terminal always opens the browser's menu;
  programs such as vim or mc no longer receive it.
- A copy ends the selection on Windows and Linux, so the next Ctrl+C interrupts
  the program. A copy a program makes goes to the device used last, not to every
  device showing the session.
- Downloads stream over HTTP and are saved by the browser itself. A folder that
  is over the size limit or holds more than `MAX_TRANSFER_MEMBERS` items is
  refused before anything is sent, and a ZIP that leaves something out says so.
- Notes on a server belong to `user@host:port` instead of the session's name.
  Notes shared until now are copied to each.
- New sessions on SSHDeck's own tmux keep 10,000 lines instead of 2,000, and
  24-bit colour reaches the browser (tmux 3.2 or newer).
- The Compose file publishes port 5000 on its own machine only and no longer
  allows every origin. Deployments with their own Compose file are unaffected.
- There are limits on what one account can store, on one input event (1 MB) and
  on uploaded keys: 10 a minute, RSA up to 4096 bits. Larger RSA keys that are
  already stored keep working.

### Fixed

- **Copy and paste.** Copies made by programs (Claude Code, vim) reach the
  clipboard on hosts where SSHDeck supplied tmux. Pastes over 32 KB arrive whole.
  Copying works on plain HTTP, and when the browser refuses a copy (Safari) a
  notice with a Copy button finishes it. Right-clicking to paste no longer closes
  the tmux session, and pasting works again after scrolling back on tmux older
  than 3.4.
- **Sessions.** Reconnecting with a typed password keeps the same session.
  Typing `exit` closes the chip. Cancel really cancels a connect. A host that
  stops answering is shown on its chip. Closing one session no longer moves the
  view or the keyboard away from another. Files and running transfers count as
  use of a session.
- **Memory.** One fast command no longer fills the server's memory while a page
  is asleep: the command waits, and a page that takes nothing for 15 seconds is
  disconnected if another one shows the same session. The last output of a shell
  that ends at once is no longer cut off.
- **Hosts that stop answering** no longer freeze other sessions, exhaust the
  database connections or leave SSH channels taken, and every wait has an end.
- **tmux.** Accounts whose shell is zsh, fish or tcsh can use persistent
  sessions. Esc acts at once on SSHDeck's own tmux. If tmux cannot start, the
  connection opens a plain shell and says why.
- **Files.** Saving, uploading and copying keep a file's mode, owner, links and
  hard links, and a write that fails leaves the old file in place. Uploads work
  on a page that has been open for hours. Dropping several files or a folder
  uploads all of it. Transfers are many times faster on distant hosts and no
  longer hold up the terminals or the Files listing.
- **Phone.** Ctrl then a letter reaches the program (Ctrl+C stops a command).
  Pasted lines stay separate lines. A Send the server did not confirm comes back
  into the box. A long press copies the whole word. Save transcript produces a
  readable file.
- **Names and messages.** A new session name is kept whole, survives a reload and
  shows on every device. Messages appear in the chosen language. The last row is
  no longer cut off at browser zooms such as 90 % or 110 %.

### Security

- A page runs no inline script and sends nothing to other hosts.
- Deleting an account also deletes its SSH keys and saved passwords; locking or
  deleting one ends its logins and its connections at once.
- Password sign-ins are limited per user name as well as per address.
- A password or key login enters a Tailscale SSH server only for an account that
  may use the server's own Tailscale identity: it accepts any password. For
  administrators too this now needs `TAILSCALE_SSH_ENABLED=true`.
- One account can no longer stop the server with an RSA key that takes long to
  test, or fill its memory with answers its pages never read.
- Refused requests and repeated sign-outs leave one audit line a minute for each
  source. Settings → Audit log shows and searches the whole log, accented names
  included.
- Unfinished uploads, slow name servers and shells that print nothing no longer
  hold the database connections every page needs.
- A changed host key is reported with both fingerprints.
- `BLOCK_INTERNAL_SSH` holds for the address a connection really uses.
- Changing a profile's jump host forgets the saved target password.

### Licence

- Everything outside `pro/` is now licensed under the GNU Affero General Public
  License v3.0 only, replacing the PolyForm Noncommercial License 1.0.0. Anyone
  may use, modify and share it for any purpose, commercial included.
- `pro/` is new and is under its own licence, the SSHDeck Pro License: personal,
  non-commercial use by individuals; organisations and paid use need a licence
  from the author (`pro/COMMERCIAL.md`). It is not part of the Docker image.
- `COMMERCIAL.md` is gone: the core no longer has a commercial licence.
- `/api/version` reports `copyright_notice` instead of `required_notice`, and no
  longer reports `commercial_licence_contact`.

## [0.2.0] - 2026-11-01

Six weeks of work, most of it on the two things SSHDeck is for: using a
terminal properly from a phone, and keeping one session alive across every
device you open it on.

### Touch

- **The keyboard opens when you mean it.** A tap on the terminal's own input
  line (the cursor's row, or one row either side) opens the keyboard; a tap
  anywhere else scrolls or reads without it popping up, and the terminal never
  takes focus behind the composer's back.
- **The keyboard and the keys panel push the content up; they do not resize
  the window.** The remote grid keeps its size, so full-screen programs do not
  redraw and other devices on the same session are not squeezed. The same
  holds for the app's own panels on a desktop: Notes, Files, Commands and the
  split divider shrink the text (never below 12 px) instead of the remote pane.
- **Input methods**: what a Vietnamese (or other) IME commits is sent once, in
  order, even when key events arrive in a burst — no more doubled or dropped
  stretches when typing fast.
- **Links in the output** open a small Open / Copy menu on a click, or a sheet
  above the keyboard on a tap.
- **Install as an app**: a web app manifest and icons, so Android, iOS and
  desktop Chrome/Edge can put SSHDeck on the home screen in its own window.
- Hover styles show only to a mouse; on touch a control lights up while it is
  pressed, instead of staying highlighted after the finger lifts.
- Dialog fields are 44 px tall with 16 px text on touch, and checkbox labels
  sit beside their boxes.

### Sessions

- **A restart keeps everything in place.** After an SSHDeck restart each
  session is reattached under its own id, in its own pane; sessions using a key
  or Tailscale reconnect without asking.
- **tmux where there is none.** A new persistent connection to a host without
  tmux installs the distribution's package when the account is root or has
  passwordless sudo, and otherwise places a static tmux 3.8 (Linux x86_64 and
  aarch64) in `~/.local/share/sshdeck/bin`, running on its own `sshdeck`
  socket. The static builds are reproducible and rebuilt by CI.
- A tmux session whose SSH connection drops is now shown as disconnected,
  instead of looking connected until the page reloaded.
- Programs that replay their whole screen on a size change (omp and similar)
  are covered until the replay has finished, instead of flickering.
- Page reloads attach each session once, with its history, instead of twice.

### Files

- A full **Files browser**: expand the Files panel to cover the workspace
  (full screen on a phone) with columns, sorting, filtering, multi-select,
  keyboard shortcuts, inline rename and create, batch delete, and a menu on
  every row.
- Every file type has its own icon, and touch devices get row actions that
  used to need a right-click.
- Deleting the home directory, or any directory that contains it, is refused;
  creating or renaming onto an existing name is refused instead of overwriting.
- File transfer progress goes only to the browser that started the transfer.

### Settings

- One **Settings** view inside the app replaces the separate admin page, the
  change-password page and the menus: appearance, terminal, account, and for
  administrators users, running sessions, the audit log, system limits and
  diagnostics. `/admin` and `/change-password` now open it.
- An optional **WebGL renderer** for the terminal, switchable in Settings.
- Diagnostics (performance probe, keyboard log, screen diagnostic) are
  administrator-only and live in Settings; the keyboard log switches itself
  off after an hour. The `?renderer=`, `?perf=` and `?kbdebug=` addresses no
  longer do anything.

### Fixes that matter

- **Resizing a session without tmux could lock the whole server** until it was
  restarted: every connect, keystroke and disconnect of every user waited on a
  lock that was never released. Fixed; it is the most likely cause of the
  outage on 2026-10-08.
- Every wait on a remote server in Files and in the latency probe is bounded
  (20 s of silence), so one unresponsive host can no longer exhaust the
  database connection pool for everyone.
- Request bodies are capped at 1 MB (`MAX_REQUEST_SIZE`), uploads excepted;
  Werkzeug 3.1.9 had stopped capping form bodies before sign-in.
- A file dragged over the window and not dropped no longer leaves the drop
  overlay on screen.

### Upgrading

- No configuration change is required. The Docker image is now published:
  `ghcr.io/nguyenha935/sshdeck:0.2.0` (and `:latest`).
- Changing the pane layout on one device no longer clears pane assignments on
  the server; panes beyond the new layout are hidden and come back when it
  grows again.
- The per-page first-attach report is off by default (Settings → Diagnostics).

### Dependencies

cryptography 48.0.1 → 50.0.2 (CVE-2026-69247, -69248, -69249), Werkzeug
3.1.8 → 3.1.9 (CVE-2026-102598), paramiko 5.0.0 → 5.1.0, eventlet 0.41.1 →
0.41.3, Flask-SocketIO 5.6.1 → 5.7.0, redis pinned at 8.1.0, socket.io-client
4.8.4, highlight.js 11.12.0, and `@xterm/addon-webgl` 0.19.0 added. Every
GitHub Action is pinned to a commit.

### Testing

88 pytest files carrying 1360 tests (1358 pass, 2 skip), and 134 browser
gates: 124 headless on Chromium and WebKit, 9 live, and one that compares
computed styles against a baseline it is handed. The live gates no longer use
any real account or host: each run builds a throwaway SSHDeck and OpenSSH
container and removes them afterwards. A required CI check rejects commits
that carry tool attribution instead of a person's name.

## [0.1.0] - 2026-09-20

First public release. SSHDeck has been running in private deployment since
July 2026; this is the point at which the repository itself is published.

### The session model

- **Every browser socket is its own tmux client.** A session is attached per
  socket (`view_attach` / `view_detach`), so tmux draws each device at that
  device's size instead of one shared PTY being re-sized under everyone. The
  window tmux draws is the component-wise minimum over the attached views, and
  it is announced (`tmux_window_geometry`) before the repaint that follows it.
- **The tmux frame always fills the pane; the text is what scales.** A device
  smaller than the shared window shrinks its glyphs rather than clipping the
  frame.
- **A panel of the app's own never resizes the remote pane** — opening the
  desktop Broadcast composer holds the grid and scales the text instead.
- **Persistence**: sessions survive a page reload, a reconnect and an app
  restart; a dropped socket re-attaches by itself, and an orphaned tmux client
  is released rather than holding everyone at its size.

### The terminal

- xterm 6 with the Unicode 11 width tables, so a row measures the same in the
  browser as it does in tmux.
- A shrink holds the pane on its last good frame until tmux repaints, instead
  of showing the left half of the old frame.
- Scrollback, copy-mode and mouse handling that stay correct inside
  full-screen programs (claude, codex, vim) and under touch.
- Vietnamese IME input, including a composition rescue path for WebKit.

### The rest

- SFTP file manager with dual-pane browsing, inline editing and
  server-to-server transfer over the existing SSH channels.
- Command library and command sets; broadcast to several sessions; notepad.
- Saved profiles, SSH key management, jump hosts, Tailscale SSH identity.
- Admin panel: users, limits, audit log.
- Ten themes, six interface languages, a touch-first shell.
- A screen diagnostic (`?kbdebug=1`) that records what the engine was given
  next to what tmux holds, so a wrong screen can be replayed.

### Licence

Released under the PolyForm Noncommercial License 1.0.0. Parts of the project
derive from WebSSH by H31mdall and keep their MIT notice; the bundled browser
libraries and Python packages keep their own terms. See `LICENSE` and
`NOTICE.md`.

### Testing

72 pytest files carrying 1180 tests, and 112 browser gates.
`node scripts/run_gates.mjs` runs 99 of them headless across Chromium and
WebKit; 12 more drive a real server and are opted into with `--live`, and one
compares computed styles against a baseline it has to be handed.

`.github/workflows/ci.yml` runs the pytest suite, the headless gates and an
audit of the vendored assets on every pull request and every push. The Docker
image job depends on all three, so nothing is published from a red build.
