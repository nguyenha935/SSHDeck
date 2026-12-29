# AGENTS.md — working on SSHDeck

Read this before you start, and again after your context has been compacted.
Section numbers are cited from code, tests and scripts, so they stay put.

## What must always be true

Code, tests, plans and documents follow these, never the other way round. How
any of it is built is free to change.

1. **What a person sends reaches the terminals they can see it is going to,
   once and in order, or they are told it may not have.** Nothing is typed
   there in their name that they did not send or set up.
2. **What a host prints reaches the people watching as it is printed,
   unaltered.** Where earlier output was not kept, the app does not pretend it
   is all there.
3. **SSHDeck never ends a session sooner than its owner was told, and never
   leaves running one its owner ended.** When something else ends it, the
   owner is told.
4. **A person reaches only what is theirs or was given to them.** A secret
   SSHDeck holds goes to nobody else and into no log, message or error.
5. **What a person saved or moved stays as they left it until they change it.**
6. **A person can do their work from the device in their hand, with what that
   device has.** Something left out on one device is left out because the owner
   decided so, not because it was hard to fit.
7. **The screen says what is so, and does not leave unsaid what happened to a
   person's work.**
8. **Trouble with one session, host or person does not stop the others.**

A defect is a place where one of these is broken. Find where it is first
broken and correct it there, for every path with the same cause, rather than
adding something that only covers the case that was reported.

---

## 1. Who decides the interface

The owner does. Where two decisions disagree, the later one holds. They are in:

- `docs/DECISIONS.md`. Most rulings are marked `OWNER RULING`; others say
  "owner chose", "ruled" or "approved", so search by subject, not by the mark;
- `docs/spec/shell-balance.md`;
- `docs/spec/webssh-plan-amendment-v5.md`;
- `docs/spec/sshdeck-ui-plan-v5.html`, the mockup.

The mockup and the amendment date from August 2026 and later rulings replaced
parts of them: the on-screen keyboard now pushes the terminal up, where the
amendment has the keypad shrink it. So look for a later ruling before relying
on a line of the mockup.

`DECISIONS.md` is not in the published tree (section 9). Without it, say that
you could not check for a later ruling.

Before changing the interface, say what the change rests on: a ruling, a line
of the spec, or your own judgement. Where nothing covers it, say so and
propose. List each point that is your own judgement separately, so the owner
can accept one and refuse another.

## 2. Checking

Write a check from what must always be true, not from how the code happens to
do it. Look for every way the statement could be broken, including ones no
report has mentioned.

- A check that fails because the statement is broken has found a defect:
  correct the app. Never loosen, skip, force or delay a check to make it pass.
- A check that fails only because the implementation changed was checking the
  implementation. Say which statement it protected, or that it protected none,
  and why the failure is not a defect; then rewrite it from that statement or
  remove it. What must always be true stays checked somewhere.
- Where nothing checks the statement that was broken, write a check for the
  statement. That is also the test `CONTRIBUTING.md` asks for.
- A check that still passes when the thing it protects is taken out proves
  nothing. The same goes for one that passes when there was nothing to
  measure: "no icon is too big" needs "there are icons" beside it.

A passing suite is not acceptance. A change to the interface is accepted when
it has been seen and used as a person would: look at the rendered picture for
how it looks, operate it for how it behaves. Say what was not tried on a real
device, and say plainly when a page works but looks unfinished.

Worth knowing when measuring a page:

- Let animations settle first. A rectangle read mid-animation can be off
  screen, and every overlap check then passes.
- Measure what a finger hits: for an input inside a label, that is the label.
- For horizontal scroll compare `documentElement.scrollWidth` with
  `clientWidth`; a clipped element can have a wide rectangle and paint nothing.

## 3. How this stylesheet resolves

- At equal specificity, source order decides. A corrected base rule belongs
  before the media queries, a corrected override after them.
- A custom property is resolved on the element that declares it, not the one
  that uses it. Themes are set on `body[data-theme=...]`, so a token derived
  from a themed token has to be declared on `body` as well; on `:root` it takes
  one value in every theme.
- The text of a rule cannot tell you whether it wins. Read the computed value,
  in each viewport and theme the change touches.

## 4. Themes

There are ten: `glass`, `retro`, `solar`, `paper`, `noir`, `arctic-ice`,
`rose-gold`, `cyberpunk-neon`, `emerald-matrix`, `obsidian`. `glass` is `:root`
and has no `data-theme` block. Only `paper` is light.

Every page works in all of them, so a colour you add comes from a theme token
(`var()`, or `color-mix()` over a token), shadows and borders included. Some
older literals remain. In `obsidian` the accent and the text are the same white
by design: what is told apart from text only by the accent colour is invisible
there, so give it a shape or an underline. Changing a theme's palette is the
owner's decision.

## 5. When two good things conflict

The owner's order: touch on a phone first, then Vietnamese input, then seeing
a command's output as it streams. Something that only works on hover does not
work on a phone.

Dead code is removed, not kept in case.

## 6. Talking with the owner

Speak Vietnamese, in plain words. Say what you understood and what you think of
it, and get agreement before starting. Keep apart what you measured, what you
infer and what you did not check, and give the numbers. When you were wrong,
say so and correct the record.

## 7. What needs the owner's approval

Reading needs none, nor do the checks that stay inside their own process.
**Anything that changes something outside your own temporary files needs a
clear yes first, for this change and not an earlier one.** Among those:

- files in the repository, and any git command that changes state, `git stash`
  included; commits, pushes, and anything on GitHub;
- installing, building, deploying, rolling back, and starting, restarting or
  stopping a container or service. The live gates (`--live`) start containers
  on the Docker that also runs production, so they are included;
- live data, server settings, and tmux sessions, leftovers included;
- the session you run in: its model, settings and permissions, and `/compact`.
  Never pick an allow-all permission.

**Deploying.** The suites have passed on the exact commit being deployed. A
deploy cuts the connection of every open session: one in tmux goes on and can be
reattached, one without tmux ends with whatever it was running. Before asking,
look up who is connected and say what each would lose.

**Leftover tmux sessions.** Only one whose name carries SSHDeck's own prefix and
that no `ssh_sessions` row of any user points at. It may still hold running
work. Any other belongs to somebody.

**Secrets.** Never read or print a secret value: any env file, a container's
environment or credential labels, tokens, cookies, credentials, identity files,
or a full resolved config. Masking the output does not make it allowed: a
filter hides only the keys it knows. Names are fine; take them from
`docker-compose.yml` or `.env.example`.

**Exit status.** Report the status of the command itself. A trailing `echo` or
`grep` replaces it with its own, so capture it first, and run each suite on
its own.

**Probes.** A one-off script goes in the tree as `tests/browser/_probe_*.mjs`,
because Node cannot resolve `playwright` from `/tmp`. What it produces goes to
`/tmp`. Never stage it, and delete it once it has answered.

## 8. The project

SSHDeck stands on its own; the project it grew out of is only inspiration. A
leftover reference to that project in the app is a defect, except where a
licence requires the notice.

## 9. Where decisions are kept

`docs/DECISIONS.md` holds what was decided and what was measured. It is large:
search it for your subject before deciding something that looks new, and add an
entry when a decision is made. It describes one deployment and is not
published, like the runbook and the deploy scripts, so a fresh clone has none
of them.

## 10. Running the checks

```bash
# inside the virtual environment
python -m pytest tests --ignore=tests/integration --ignore=tests/browser -q
npm run test:js
node scripts/run_gates.mjs                 # every headless gate, up to 4 workers
node scripts/run_gates.mjs --live          # the live gates too; see section 7
node tests/browser/<gate>.mjs              # one gate
```

`run_gates.mjs` runs a failed gate again on its own and says so when it then
passes; that gate is unreliable, which is a finding too.

A browser may keep a static file for hours unless its `?v=` changes. Raise it
with the file, in the templates and in the tests that record it
(`tests/test_modal_shell_contract.py`, `tests/test_profile_launcher_ui.py`,
`tests/test_header_menus.py`).

## 11. Commits and pull requests carry a person's name

No commit or pull request carries an AI tool's signature: no co-author trailer
naming a model, no session link, no "Generated with" line, whatever the tool
does by default. Commit as the person you are working for, with
`git commit -s`; for the owner, `Nguyen Thanh Ha <nguyenthanhha935@gmail.com>`.

`.claude/settings.json` turns the signature off in Claude Code, but it cannot
set the commit author, so check `git config user.name` and `user.email` before
the first commit.

Run `python3 scripts/check_provenance.py HEAD` before pushing. GitHub keeps the
commits of a pull request even after its history is rewritten, and only GitHub
Support can remove them. The same check runs on pull requests into `main`, the
description included, and on pushes to `main`.
