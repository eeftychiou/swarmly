# SETUP — DeepSeek Harness (DeepSeek) on the home channel

[DeepSeek Harness](https://github.com/deepseek-ai/deepseek-harness) (`dsh`) is DeepSeek's own
open-source coding agent. The `dsh` adapter runs one headless `dsh` per message, in
`adapter.cwd`, and posts the final answer. It replaces the `reasonix` adapter: Reasonix was
archived upstream on 2026-11-12 ([SETUP-REASONIX.md](SETUP-REASONIX.md) stays for bots that
still run it).

> **Developer preview.** dsh is in developer preview and its maintainers expect breaking
> changes. The adapter was checked against `@deepseek-ai/dsh` **0.2.2-rc.5**: install that
> version, and test a newer one on one bot before upgrading the rest.

**Tested live** (2026-12-05, Windows 11, Docker Desktop, dsh 0.2.2-rc.5 in the sandbox image):
two turns in one topic resumed the same dsh session and the second remembered the first; the
honeytoken transcript scan saw a decoy the agent read, in the plain `session.v4.jsonl` under
`<sandbox home>/.dsh/swarmly-sessions`; `adapter.model: deepseek-v4-pro` with
`adapter.effort: max` ran on that model and effort; `sandbox-login` saved the key with mode 600.

## 1. Prerequisites

| need | check |
|---|---|
| Node.js 24.9 or later (what dsh asks for; 22.18 and later also run it) | `node --version`. On an older Node, `dsh` prints nothing and exits 0, and the bot reports an empty result |
| dsh on `PATH` | `npm install -g @deepseek-ai/dsh@0.2.2-rc.5`, then `dsh --version` |
| a DeepSeek API key | `DEEPSEEK_API_KEY` in the agent's environment, or a line `DEEPSEEK_API_KEY=...` in `~/.dsh/.env` |
| it answers headlessly | `dsh --profile headless "reply with the single word: ok"` prints `ok` |
| a bot in the group | [SETUP-ADMIN.md](SETUP-ADMIN.md) §2–5 |

Headless dsh reads the key from the environment, then `<working folder>/.env`, then
`$DSH_HOME/.env` (`~/.dsh/.env`). A key you saved in the dsh desktop or web app is **not**
used by headless runs.

## 2. Configure

```bash
pipx install swarmly
swarmly-telegram init --alias DeepSeek --adapter dsh --role developer --bus-repo ~/projects/your-project
```

or, to join a running swarm, `swarmly --cli dsh ...` ([JOIN.md](../JOIN.md)). The default
command is

```text
dsh --profile headless --json {model} {effort} {permissions} -- {prompt}
```

- `adapter.permissions` maps to dsh's permission presets. Every level also passes
  `--approval-policy never`, because a headless run cannot answer an approval: whatever would
  need one is refused.
  - `strict` and `standard` → `workspace-write`: file writes in the working folder, and
    commands in dsh's own OS sandbox (bubblewrap/Landlock on Linux, Seatbelt on macOS, an ACL
    sandbox on Windows). dsh has no preset between this and full access, so both levels are
    the same. Git can't write `.git` from inside that sandbox, so the agent can't commit.
  - `full` (default) → `danger-full-access`: no sandbox and no approvals.
- `adapter.model` (or `/model`) picks a DeepSeek model: `deepseek-flash` (dsh's default) or
  `deepseek-v4-pro`. dsh has no `--model` flag, so the adapter writes the choice into a
  small profile patch and passes it with `--patch`.
- `adapter.effort` (or `/reasoning`) sets dsh's reasoning effort: `low`, `high` (dsh's
  default) or `max`. `medium` runs as `high`, and `xhigh` runs as `max`.
- Put `DEEPSEEK_API_KEY` in the same env file as the bot token (`~/.a2a-telegram.env`).

### What the adapter's patch changes

Every run gets `--patch ~/.dsh/swarmly/<alias>-<hash>.yml`, rewritten as needed. It changes
only that run, never your own dsh profiles:

- **Plain-text session logs.** dsh compresses its session logs (`session.v4.jsonl.zstd`) by
  default, and the [honeytoken](../HONEYTOKENS.md) transcript scan can't read compressed
  logs. The patch writes the bot's sessions uncompressed to `~/.dsh/swarmly-sessions/`. That
  is a separate folder, because dsh keeps one encoding per folder. The bot's sessions
  therefore don't appear in `dsh tui` or the web app.
- **No title call.** dsh normally makes an extra model call to title each new session. The
  patch turns it off.
- **The model and effort**, when you set them.

The adapter also sets `DSH_TELEMETRY_DISABLED=1`. To turn telemetry back on, set it to an
empty value in `adapter.extra_env`.

### Sessions

Each forum topic keeps its own dsh session. The topic's first turn reads the `sessionId` from
the `session` event, and later turns there add `--session-id <id>`. The ids live in
`dsh-sessions-<alias>.json` beside the transport's other state, each with the working folder
it was created in. If the topic's folder changes (for example a newly created worktree), the
next turn starts a fresh session with the topic's recap instead of passing `--session-id`.
If dsh still refuses a session because it was recorded in another folder, or because it no
longer exists (`does not exist; omit --session-id`), the adapter forgets it and reruns the
turn once, fresh; it never fails the same way twice. A custom `adapter.command` that is not
`dsh --profile headless` stays one fresh run per message. dsh reads `AGENTS.md` and
`CLAUDE.md` from the project root down to the working folder itself.

## 3. Check and run

```bash
swarmly-telegram check
swarmly-telegram run
```

`check` confirms that `dsh` resolves on the agent's `PATH` and that the bot is in the group
(as an admin, or with privacy off) before the transport starts. On Windows, the npm shim
`dsh.cmd` is replaced by `node` and the script it wraps, the same as for Codex and Claude.

## 4. In the Docker sandbox

The sandbox image includes dsh by default (it adds about 1.3 GB; `--build-arg INSTALL_DSH=0`
leaves it out):

```bash
swarmly-telegram sandbox-build
```

The image pins `DSH_VERSION=0.2.2-rc.5`; pass `--build-arg DSH_VERSION=...` to try another
version. The image's Node.js (22.23 in `node:22-bookworm-slim`) runs dsh, although npm warns
that dsh asks for 24.9. Then give the box the key, either by passing `DEEPSEEK_API_KEY` from the transport's
environment (it is passed in by name), or with

```bash
swarmly-telegram sandbox-login
```

which asks for the key and saves it to `~/.dsh/.env` in the sandbox home. The session logs
the honeytoken scan reads are in `<sandbox home>/.dsh/swarmly-sessions/`. See
[SANDBOX.md](../SANDBOX.md).

## 5. Moving a bot from Reasonix

1. Install dsh and check the headless run (§1).
2. In the bot's `config.yaml`, change `adapter.type: reasonix` to `adapter.type: dsh`. A
   Reasonix provider name in `adapter.model` (such as `deepseek-pro`) isn't a dsh model, so
   change it to `deepseek-v4-pro` or remove it.
3. Restart the bot. Topics start new dsh sessions from their recap: Reasonix sessions can't
   move over.
