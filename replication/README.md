# Vault replication

Each memory vault (one per instance: `yu-i`, `second`) lives on the primary node
(TW) and is copied on every commit to a standby node (NL) and to a private
GitHub repository. **Replication is automatic; failover is not.** Promoting
the standby and handing back are two operator scripts.

```
 write ─► app commit ─► post-commit hook touches repl/push.<inst>
                          └─► memsync-push@<inst>.path ─► memsync-push <inst>
                                 ├─ git push peer  (NL bare repo, Tailscale)   ff-only
                                 └─ git push gh    (GitHub, deploy key)        ff-only
 NL /srv/memvault/<inst>.git ─post-receive─► memvault-update@<inst> ─► ff standby tree
 TW state files (.env, auth/apikeys/mcpoauth/passkeys.json) ─► memstate-sync ─► NL
 TW memheartbeat (1/min) ─► NL memctl heartbeat ─► memheartbeat-check: flag + notify
```

## The lease

`/var/lib/claude-memory/ROLE` on each node is `primary`, `standby` or `fenced`.
`memgate` is the `ExecCondition=` of every memory unit, so a unit starts only
where `ROLE=primary`. A crash-restart or a reboot on the wrong node is skipped,
never started. Unknown or missing ROLE counts as `fenced`.

The only automatic lease move reduces writers: a primary that sees the public
hostnames served by its peer (`X-Memory-Node`), or hears the peer claim
primary, fences itself.

## When something is wrong

| Signal | Where | Meaning |
|---|---|---|
| `X-Memory-Alert` header, `ALERT:` line in MCP list/index | any response | read it: standby serving, handback failed, DIVERGED |
| writes return 503 "read-only on this node" | `<flagdir>/READONLY` | a push was rejected non-ff (another writer), or a handback is in progress |
| `repl/PEER_SILENT`, ntfy "tw silent for …" | NL | no heartbeat for 5 min. **Nothing happens automatically.** |
| `repl/PEER_DEGRADED` | NL | TW alive but app, tunnel or public URL down |

## Promote NL (TW down, or TW must go down)

```bash
ssh nl-pi mem-promote-nl "why"
```
If TW answers over Tailscale, it is fenced first: it stops, pushes, and gives up
the lease. If TW does not answer and TW still serves the public hostnames, the
script refuses. The script then fast-forwards NL, moves BOTH hostnames' DNS or
neither, starts the units and verifies `X-Memory-Node: nl`. It is safe to
re-run; a finished promotion only re-verifies. A cut-off TW fences itself on
its first heartbeat after reconnecting.

## Hand back to TW

```bash
ssh rpi4 mem-handback-tw
```
The steps run in this order:
1. NL goes read-only, drains, and makes a final push.
2. TW fetches and fast-forwards. A DIVERGED history aborts here: NL stays primary and writable, and an ALERT is raised on TW.
3. NL's state files (grants, keys, passkeys) are copied to TW.
4. DNS for both hostnames moves back to TW.
5. TW starts and is verified.
6. NL is released to standby, but only after the public hostnames have answered from TW for 2 minutes straight. Cloudflare's edge keeps routing some requests to the old tunnel for 45–80 s after a CNAME change; until the release, NL answers those read-only.

A promotion has the same edge window in the other direction. Requests that still reach a stopped TW get a 502 for up to about a minute.

The script is resumable: re-run it after a crash at any step.

**DIVERGED** means both nodes took writes. Nothing merges automatically.
Compare `git log tw..nl` and `git log nl..tw` in the vault, keep what should
survive, then re-run.

## State files

`STATE_FILES` in `lib.sh` -- `.env`, `auth.json`, `apikeys.json`,
`mcpoauth.json`, `passkeys.json` -- follow the lease and never go to GitHub.
`memstate-sync` copies them from the primary to the standby on a timer; a
handback copies them the other way before TW starts. Only those names are
installed from a transfer, each as the instance's own user.

Between timer runs, a `memstate-sync-<inst>.path` unit on the primary fires the
sync when one of those files changes. Those units are written by hand, one
`PathChanged=` per file, so adding a name to `STATE_FILES` also means adding
its line there; until then the new file only travels on the timer.

A copied `.env` becomes the peer unit's `EnvironmentFile`, so it is checked
line by line against `ENV_KEYS` and refused whole on the first line outside it.
`MEMORY_RP_ID` and `MEMORY_RP_ORIGIN` are on that list: the passkey relying
party is the public hostname, which is the same on whichever node serves it,
and a passkey registered on one node has to verify on the other. Passkeys
themselves are in `passkeys.json` (public keys and sign counters). A standby
promoted between two syncs has the previous copy: a passkey registered or
deleted in that window is not reflected until it is redone on the new primary.

## A relative's protocol (read-only, owner-managed)

A relative's `protocol` is not theirs to edit, and it is not a second copy
the owner has to keep in step: `memprotocol-sync` renders it from the owner's
own `protocol`, taking only the `## ` sections the owner marked for sharing
with a line `<!-- shared -->`. Sharing is opt-in because the rest of that file
maps the owner's categories and infrastructure; a new section stays private
until it is marked.

```
 owner commit touching protocol.md
   └─ post-commit hook touches repl/protocol-sync ─► memprotocol-sync.path
        └─ memprotocol-sync:  /etc/claude-memory/protocol/<t>.header.md
                              + owner HEAD:protocol.md, marked sections only
             └─ file write + git commit as the target's user ─► normal replication
```

- The target instance runs with `MEMORY_READONLY_CATEGORIES=protocol`
  (`systemd/relative-readonly.conf`): every PUT/DELETE on it is 403 for every
  credential, over REST and MCP alike. `protocol-roster` stays writable.
- The header is per instance: vault name, the wrong-vault stop rule, language.
  Until a section is marked, `<t>.fallback.md` stands in for the body.
- It runs on the lease holder only, is a no-op when nothing changed, and
  repairs a hand-edited file. `memprotocol-sync.timer` is the hourly backstop.
- Configured in `replication.conf`: `PROTO_SOURCE=yu-i PROTO_TARGETS=second`.
  Header and fallback live on both nodes, outside the vault. The hook gets
  `@PROTO@=protocol.md` in the owner vault only.
- Nothing ever flows back into the owner vault.

## Where things are

| | TW | NL |
|---|---|---|
| scripts | `/usr/local/lib/memrepl/` (+ links in `/usr/local/sbin`) | same |
| config | `/etc/claude-memory/replication.conf` | same |
| per-vault ssh | `/etc/claude-memory/ssh/<inst>{.conf,/nl,/gh}` (owned by the instance user) | `/<inst>/gh` only |
| control key | `/root/.ssh/memvault/ctl` → peer `memctl` (forced command) | same |
| bare repos | — | `/srv/memvault/<inst>.git` (user `memvault`, `memvault-shell` forced command, denyNonFastForwards + denyDeletes) |
| GitHub | `Hydr0neFN/claude-memory-vault-<inst>` (private, ruleset: no force-push, no deletion) | |
| CF DNS token | `/etc/claude-memory/cf-dns.token` (Zone DNS Edit, one zone) | same |

Tests: `bash replication/tests/test_replication.sh` runs two simulated nodes on
real git repos with stubbed ssh, systemctl, DNS and clock.
