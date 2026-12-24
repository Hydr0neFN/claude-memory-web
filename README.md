**English** · [繁體中文](README.zh-TW.md)

# claude-memory-web

Claude forgets between sessions, and what it learned on the laptop is unknown on the desktop. This is one memory store that all of them share: Markdown files, one git commit per write, served to Claude over [MCP](#connecting-claude-mcp) and to me in a browser. It runs on a Raspberry Pi 4, with four Python packages and no build step.

<img src="docs/img/read.png" width="820" alt="The web UI showing a backups note: category tree on the left, a table and pinned decisions in the middle, sections with their last-verified dates on the right, one of them red because it is stale">

Each `## ` section can carry the date it was last checked, and an old one turns red. Lines marked as a decision stay findable, so a settled question does not get argued again. The screenshots use an invented store.

## How it fits together

```mermaid
flowchart LR
  A["Claude Code,<br/>claude.ai, apps"] -->|"/mcp"| R["REST API<br/>one set of rules"]
  B["Browser"] -->|"/"| R
  R --> F["Markdown files"]
  F --> G["git commit<br/>per write"]
```

The store has three kinds of file: facts in `/memory/{category}` (short, one topic each), working documents in `/docs/{slug}` (handoffs, runbooks), and reusable procedures in `/skills/{domain}`. Search can rank whole sections with BM25, so a question still finds its section when one word does not match. Details are in the [API reference](docs/api.md).

## Two writers, one file

With several agents writing, the dangerous case is a save that silently replaces someone else's. Every write must carry the ETag of the version it was based on (the git blob SHA). If the file moved on, the API answers `409`, and the browser shows what would be lost:

<img src="docs/img/conflict.png" width="820" alt="Save conflict dialog: a diff between the other writer's version and mine, with buttons to keep editing, load theirs or overwrite with mine">

History is git too: any revision can be read, compared and restored, and a restore is a new commit.

## Connecting Claude (MCP)

`POST /mcp` is an MCP server (Streamable HTTP, stateless, plain JSON) with fourteen tools: `memory_list`, `memory_index`, `memory_search`, `memory_get`, `memory_get_many`, `memory_lint`, `memory_write`, `memory_edit`, `memory_delete`, `memory_history`, `memory_pins`, `memory_recent`, `memory_issue_pass`, `memory_revoke_pass`. With `MEMORY_GRAB_URL` set there is a thirteenth, `memory_grab`, which asks a separate service for just the lines that answer a question and falls back to ranked search. Nothing is installed on the client.

- **claude.ai and the Claude apps:** Settings → Connectors → Add custom connector, URL `https://<host>/mcp`. Sign in with Google or GitHub and click Allow. The connection is listed, and can be cut, on the UI's MCP page (`/#/keys`).
- **Claude Code:** mint a key on that page and it hands you the command:

  ```bash
  claude mcp add --transport http --scope user memory https://<host>/mcp \
    --header "Authorization: Bearer <mem_ key>"
  ```

  Without `--header` it goes through the same OAuth sign-in.

## Who can touch what

| Credential | Used by | Reach |
|---|---|---|
| Sign-in (GitHub, Google, passkey) | people | the web UI, limited to an allowlist |
| `mem_` key | agents | named, revocable one at a time |
| OAuth grant | MCP clients | `/mcp` only; access tokens last an hour |
| Pass | a sandbox moving a large document | `/docs` only, chosen names, no delete; dies after 5 idle minutes |
| `dst_` token | delegated jobs that read untrusted input | read-only, only categories the owner allows |

[Auth and access](docs/auth.md) has the rest.

## Running it

Deploying is copying files and restarting a service. One code directory can serve several separate stores, and `/mcp` can be turned into an authenticating proxy to another one: see [Operations](docs/operations.md). [replication/](replication/README.md) holds the scripts that copy a store to a standby machine after each commit; failover is manual.

To try the UI without a server or a login, `devstub.py` serves it on `:8123` against a fake API. It reads two files that are not in the repo, so make them first:

```bash
printf '## Notes\n\n- hello\n' > protocol.md
cp protocol.md projects-web.md
python3 devstub.py
```

`node rendertest.js` checks the renderer, diff, navigation and passkey code. The offline tests are in `tests/`; see [Development](docs/development.md).

| Topic | English | 繁體中文 |
|---|---|---|
| REST API, namespaces, search | [api.md](docs/api.md) | [api.zh-TW.md](docs/api.zh-TW.md) |
| Auth, keys, passkeys, providers | [auth.md](docs/auth.md) | [auth.zh-TW.md](docs/auth.zh-TW.md) |
| Deploy, instances, forwarding | [operations.md](docs/operations.md) | [operations.zh-TW.md](docs/operations.zh-TW.md) |
| Files, develop, notes | [development.md](docs/development.md) | [development.zh-TW.md](docs/development.zh-TW.md) |

## Licence

Apache-2.0, see [LICENSE](LICENSE). Versions before this change stay available under MIT.
