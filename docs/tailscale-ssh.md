# Tailscale

There are two, and they have nothing to do with each other:

- [**A Tailscale of one's own**](#a-tailscale-of-ones-own): any account connects its own
  Tailscale in Settings and reaches the machines in it. Nothing to set up on the
  server.
- [**The server's Tailscale**](#the-servers-tailscale): the machine SSHDeck runs on
  is in a tailnet, and administrators and allowed accounts use its identity.

## A Tailscale of one's own

*Settings → Tailscale → Connect Tailscale* opens Tailscale's own login page. After
the login SSHDeck is a machine in that account's tailnet, named
`sshdeck-<username>`, and the page lists the others. A connection to one of them,
by its name, its full name or its address, goes through that tailnet: terminals,
Files, file transfers and jump hosts, with a password, a key or *Tailscale SSH*.

- **Only that account uses it.** Each connected account has a `tailscaled` of its
  own, with its files in `DATA_DIR/users/user_<id>/tailscale`. Another account
  cannot reach through it, and the account gets nothing of the server's networks
  by it: a host that is not in its tailnet is decided by the
  [usual rule](hosting.md#security-boundary).
- **Nobody in the tailnet reaches the server.** The machine refuses every incoming
  connection, and Tailscale's remote configuration is off.
- **It speaks Tailscale's protocols only.** `tailscaled` connects to the
  addresses the tailnet names for its machines and relays, and the tailnet's owner
  can name one in the server's network. Nothing but WireGuard and relay traffic
  goes there. If that is too much, close those networks to the server's outgoing
  traffic or set `USER_TAILSCALE_MAX=0`.
- **Whoever runs the server can use the connection**, as they can use everything
  else SSHDeck holds. The page says so before the login. To limit it, give
  `sshdeck-<username>` few rights in the tailnet's access controls; SSH to the
  machines is all it needs.
- It runs while a connection uses it, rests five minutes after the last one, and
  starts again by itself, which takes a few seconds.
- *Disconnect* closes what goes through it, signs the machine out of the tailnet
  and deletes its files. Tailscale goes on listing the machine, as expired, until
  someone removes it in the admin console; connecting again adds a new one.
  Deleting the account does the same as *Disconnect*; locking it stops the
  connection and keeps the login.
- A tailnet's rules can want each Tailscale SSH login confirmed in a browser
  (`check`, as a new tailnet's do). SSHDeck then shows a button that opens the
  page, and waits three minutes.
- When the login ends (Tailscale's key expiry, 180 days by default, or the machine
  was removed there), the page asks to sign in again.

It runs on Linux and needs `tailscaled` on the `PATH`, no privileges and no
network device. The Docker image has it. `USER_TAILSCALE_MAX`
([configuration](configuration.md)), also in *Settings → System*, sets how many
accounts may be connected at once, and `0` turns it off. The server must reach
`controlplane.tailscale.com` and Tailscale's relays over HTTPS; `HTTPS_PROXY` is
passed on.

## The server's Tailscale

SSHDeck can authenticate to a target with the Tailscale identity of the machine
or container running SSHDeck. The browser user does not provide a password or a
private SSH key. The target must have Tailscale SSH enabled with
`tailscale set --ssh`, and the tailnet policy must authorize the SSHDeck node.

### Shared identity security model

Tailscale sees the SSHDeck node, not the individual SSHDeck account that clicked
Connect. Therefore every SSHDeck user authorized for this feature shares the
same tailnet identity and all permissions assigned to that node or tag.

Two rules keep that identity from every other account:

- An account that is not an administrator reaches public addresses only, and the
  tailnet counts as private. A password or key login goes there only after an
  administrator allows the private network for that account in Settings → Users.
  A Tailscale login needs the allowlist below and not that permission.
- Tailscale SSH accepts **any** password and any key, because it looks only at
  the calling machine. SSHDeck therefore recognises a Tailscale SSH server when
  it answers and stops a password or key login there, before it is sent, unless
  the account passes the same check as a Tailscale login. This applies to
  administrators too: with `TAILSCALE_SSH_ENABLED=false`, no login that SSHDeck
  makes from this server enters a Tailscale SSH server. Behind a jump host on
  another machine the target sees that machine, and its identity is used.

Use this mode only in a trusted homelab or similarly controlled environment:

1. Give SSHDeck a dedicated tag such as `tag:sshdeck`.
2. Limit that tag to TCP port 22 on only the required target tag or hosts.
3. Limit Tailscale SSH rules to the required remote OS usernames.
4. Keep SSHDeck registration disabled or tightly controlled.
5. Configure SSHDeck's optional target and remote-username allowlists as a
   second boundary. Tailnet ACL and SSH policy remain authoritative.

Every authorized or denied Tailscale SSH attempt is written to the security
audit log with the SSHDeck username, target, remote username, client IP, and the
`shared-node` identity marker. An attempt recognised only when the server
answered has no client IP in its entry.

### SSHDeck configuration

Tailscale SSH is off by default. Enable it explicitly:

```env
TAILSCALE_SSH_ENABLED=true
TAILSCALE_SSH_ALLOWED_SSHDECK_USERS=operator
TAILSCALE_SSH_ALLOWED_TARGETS=tiny-server,100.64.0.10
TAILSCALE_SSH_ALLOWED_REMOTE_USERS=root,ubuntu
```

Administrators are allowed when the feature is enabled. The
`TAILSCALE_SSH_ALLOWED_SSHDECK_USERS` list grants access to additional SSHDeck
usernames. Empty target or remote-user allowlists add no extra restriction;
they do not bypass Tailscale policy. Target matching is exact and
case-insensitive, while remote OS usernames are exact and case-sensitive.

### Example tailnet policy

Adapt tags, targets, and users to the deployment. This intentionally grants the
SSHDeck tag only SSH access to tagged servers:

```json
{
  "tagOwners": {
    "tag:sshdeck": ["autogroup:admin"],
    "tag:servers": ["autogroup:admin"]
  },
  "grants": [
    {
      "src": ["tag:sshdeck"],
      "dst": ["tag:servers"],
      "ip": ["tcp:22"]
    }
  ],
  "ssh": [
    {
      "action": "accept",
      "src": ["tag:sshdeck"],
      "dst": ["tag:servers"],
      "users": ["root"]
    }
  ]
}
```

### Docker sidecar with persistent state

The sidecar is a separate Tailscale container that shares its network namespace
with SSHDeck. Its `/var/lib/tailscale` volume preserves node registration across
container updates and restarts. Publish the SSHDeck port on the Tailscale service
because `network_mode: service:tailscale` gives both containers one network
namespace.

#### Safe first-time setup

Do not enable Tailscale SSH on a fresh, publicly reachable SSHDeck database. The
first SSHDeck account ever registered becomes an administrator, and administrators
can use Tailscale SSH whenever the feature is enabled.

Bootstrap the deployment in this order:

1. Save and start the sidecar configuration below as-is on a trusted network.
   It deliberately starts with `TAILSCALE_SSH_ENABLED=false` and leaves
   registration at its default so a fresh installation can create its first
   account.
2. Create the first SSHDeck account. This account becomes the administrator.
3. In the Admin Panel, disable self-registration. The setting is stored in the
   persistent `sshdeck_data` volume.
4. Configure narrow target and remote-user allowlists, then change
   `TAILSCALE_SSH_ENABLED` to `true`.
5. Apply the updated configuration with `docker compose up -d`.

Do not set `REGISTRATION_ENABLED=False` before the first account exists. If you
want an environment-level fallback in addition to the saved Admin Panel
setting, add it only after the administrator bootstrap is complete.

#### Homelab Compose example

This example follows the repository's existing homelab defaults: it permits
browser origins with `CORS_ORIGINS=*` and allows non-TLS HTTP cookies. Use it
only on a trusted network. The production HTTPS replacements are documented
immediately after the example.

```yaml
services:
  tailscale:
    image: tailscale/tailscale:stable
    hostname: sshdeck
    restart: unless-stopped
    ports:
      - "5000:5000"
    environment:
      - TS_AUTHKEY=${TS_AUTHKEY}
      - TS_AUTH_ONCE=true
      - TS_STATE_DIR=/var/lib/tailscale
      - TS_USERSPACE=false
      - TS_EXTRA_ARGS=--advertise-tags=tag:sshdeck
    volumes:
      - tailscale_state:/var/lib/tailscale
      - /dev/net/tun:/dev/net/tun
    cap_add:
      - NET_ADMIN
      - NET_RAW

  sshdeck:
    build: .
    image: sshdeck:local
    restart: unless-stopped
    network_mode: service:tailscale
    depends_on:
      - tailscale
    environment:
      - HOST=0.0.0.0
      - PORT=5000
      # Trusted homelab defaults, matching the repository Compose file.
      - CORS_ORIGINS=*
      - ALLOW_CORS_WILDCARD=true
      - SESSION_COOKIE_SECURE=false
      # Keep disabled until the first administrator exists and registration
      # has been disabled in the Admin Panel.
      - TAILSCALE_SSH_ENABLED=false
      # Leave empty to allow only existing SSHDeck administrators.
      - TAILSCALE_SSH_ALLOWED_SSHDECK_USERS=
      - TAILSCALE_SSH_ALLOWED_TARGETS=tiny-server
      - TAILSCALE_SSH_ALLOWED_REMOTE_USERS=root
    volumes:
      - sshdeck_data:/app/data

volumes:
  tailscale_state:
  sshdeck_data:
```

After the administrator bootstrap and allowlist configuration, enable the
feature by changing the value to `TAILSCALE_SSH_ENABLED=true`. Optionally add
`REGISTRATION_ENABLED=False` at that point as an environment-level fallback.

For an HTTPS deployment, replace the three homelab browser settings with the
public origin and secure cookies:

```yaml
      - CORS_ORIGINS=https://ssh.example.com
      - SESSION_COOKIE_SECURE=true
```

Remove `ALLOW_CORS_WILDCARD=true` when using a specific origin. If a reverse
proxy on the Docker host terminates TLS, also bind the published port to
loopback so clients cannot bypass HTTPS:

```yaml
    ports:
      - "127.0.0.1:5000:5000"
```

For a containerized reverse proxy, remove the `ports` block instead, attach the
`tailscale` service and proxy to the same internal Docker network, and proxy to
`tailscale:5000`. In both cases, configure `TRUSTED_PROXIES` as described in the
main README. Do not list both the wildcard and the specific origin.

Supply `TS_AUTHKEY` at deployment time through an environment file or secret
manager; do not commit it to Compose. Prefer a tagged, reusable or OAuth-issued
credential with the minimum required tag permission. After the persisted node
state exists, `TS_AUTH_ONCE=true` prevents unnecessary reauthentication on each
restart.
