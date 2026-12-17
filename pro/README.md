# SSHDeck Pro

This directory holds SSHDeck Pro: the parts of SSHDeck that are not in the
community build. It is under its own licence, the
[SSHDeck Pro License](LICENSE), not the GNU AGPL v3.0 that covers the rest of
the repository.

## The boundary

- **The core** is everything in the repository outside `pro/`. It is the
  community build, and it runs on its own.
- **`pro/`** builds on the core. Code here may call into the core; code in the
  core never imports from `pro/`, so removing this directory leaves a working
  SSHDeck.
- **SSHDeck Pro** is the core together with `pro/`.
- The Docker image built from this repository leaves `pro/` out
  (`.dockerignore`).

## What is here today

Only the licence, [COMMERCIAL.md](COMMERCIAL.md) and this file. There is no Pro
code yet, no extension point in the core for it to use, and no Pro image.

## Licence

| Who and what | Allowed under [LICENSE](LICENSE) |
| --- | --- |
| An individual, for their own personal, non-commercial use | Yes |
| Any organisation, or any use to earn money | No — see [COMMERCIAL.md](COMMERCIAL.md) |
