# Sandbox: run an agent's CLI in a container

Every agent runtime is code execution. At the default `adapter.permissions: full`, Claude Code,
Codex, Reasonix and Antigravity run any command without asking, as the OS user the transport
runs as. The sandbox puts each turn's CLI in a Docker container instead, so the CLI can still
run without restrictions, but only inside a box that holds the agent's working folders and its
own login.

```
swarmly-telegram --config codex.yaml run --sandbox
```

or, so the flag is not needed each time, in `config.yaml`:

```yaml
sandbox:
  backend: docker
```

Swarmly's command for each CLI does not change. The same `claude -p ...`, `codex exec ...`,
`agy -p ...` or `reasonix run ...` runs inside the container through `docker exec`.

## What you need

- **Docker**: Docker Desktop on Windows or macOS, or Docker Engine on Linux.
- **The image**, built once from this repository:

  ```
  docker build -t swarmly-agent:latest docker/sandbox
  ```

  It holds Node, git, `gh`, Python, Claude Code, Codex and the Antigravity CLI. Leave a CLI out
  with `--build-arg INSTALL_CLAUDE=0` (or `INSTALL_CODEX`, `INSTALL_AGY`). Reasonix 2.x has no
  npm package: pass its install command as `--build-arg REASONIX_INSTALL="..."`. To update the
  CLIs, rebuild the image; the next turn replaces the container.
- **A login per agent**, once:

  ```
  swarmly-telegram --config codex.yaml sandbox-login
  ```

  This starts the container and opens the CLI's own sign-in inside it: Claude Code's login
  prompt, `codex login --device-auth`, or Antigravity's copy-and-paste Google sign-in (open the
  printed URL, sign in, paste the `localhost` URL back). The login is kept in the sandbox home
  and survives restarts and rebuilt containers. `sandbox-login --shell` opens a shell instead.
  An API key works too: a CLI's own key variable (`ANTHROPIC_API_KEY`,
  `CLAUDE_CODE_OAUTH_TOKEN`, `OPENAI_API_KEY`, `CODEX_API_KEY`, `GEMINI_API_KEY`,
  `DEEPSEEK_API_KEY`) is passed in when the transport has it.

`swarmly-telegram check` shows the mounts and tells you when Docker does not answer.

## What the container sees

| | Inside the container |
|---|---|
| Working folders | `adapter.cwd`, every `projects.<key>.cwd` and `sandbox.mounts`, topic worktrees included. Linux and macOS: the same path as on the host. Windows: `C:\Users\x\repo` is `/c/Users/x/repo`. |
| Home | `sandbox.home` (default `~/.swarmly/sandbox/<alias>`) at `/home/agent`: the CLI's login, settings and sessions. |
| Environment | The agent's git identity, its `GH_TOKEN`, `adapter.pass_env`, `adapter.extra_env`, the CLI key variables above, and `sandbox.env`. Values are passed by name, never on a command line. |
| Not there | Your home folder, SSH keys, other repositories, other agents' logins, the bot token and bus keys, and the Docker socket. |

The container runs with `--cap-drop ALL` and `no-new-privileges`. On Linux and macOS it runs as
your own uid and gid, so files the agent writes are yours; on Windows it runs as the image's
`agent` user. It has normal network access.

A turn whose folder is not mounted fails with a message naming the folder, rather than running
somewhere else.

## Settings

All optional except `backend`. The sandbox is config-only on purpose, like `security`: a
boundary that a chat command could switch off would not be a boundary.

| Key | Default | What it does |
|---|---|---|
| `backend` | `off` | `docker` turns the sandbox on (`run --sandbox` does the same for one run; `--sandbox off` turns it off) |
| `image` | `swarmly-agent:latest` | the image the container is made from |
| `home` | `~/.swarmly/sandbox/<alias>` | host folder mounted as `/home/agent` |
| `mounts` | `[]` | more host folders the container sees |
| `env` | `[]` | more environment variable names passed in |
| `docker` | `docker` | the docker client to call |
| `network` | docker's default | a docker network to attach to |
| `memory`, `cpus`, `pids_limit` | none | resource limits (`4g`, `2`, `512`) |
| `user` | your uid:gid (Linux, macOS), image user (Windows) | the user the container runs as |

A changed setting replaces the container at the next turn. The home folder, and with it the
login, stays.

## How it works

One container per agent, named `swarmly-<alias>`, runs `sleep infinity`. It is created on the
first turn, or started when it was stopped. Each turn runs `docker exec` into it with the
adapter's usual command, in the folder the turn's working directory maps to. The turn runs
under `setsid` with its process-group id in a file. A `/stop` or a timeout kills that group
inside the container, because ending `docker exec` alone would leave the CLI running. When the
transport starts, it also ends any turn a previous transport left running in there.

The transport stays on the host: Telegram, git sync before each turn, and the honeytoken scan,
which reads the CLI's session logs from the sandbox home.

## Limits

- **Desktop-session adapters** (`codex_thread`, `antigravity_thread`) drive a desktop app's live
  session rather than starting a CLI, so they cannot be sandboxed. Use `codex` or `antigravity`.
  An Antigravity agent therefore uses `agy -p`, not the app's `agentapi`.
- **The role guard** (the `gh` and `git push` wrappers of `agent.role`) runs on the host and is
  not installed in the container. `check` notes this.
- **The swarm MCP server** is not configured inside the container. Run `swarmly mcp-setup`
  there (`sandbox-login --shell`) if the agent needs it.
- **Model lists** (`/model`) are read by running the CLI on the host, so a CLI installed only in
  the image shows no list.
- **Windows**: files mounted from `C:\` are slower in a Linux container than files on the WSL
  disk. Topic worktrees are created with relative links (git 2.48 or later on the host) so
  they work at `/c/...`; a worktree made before the sandbox was turned on may need
  `git worktree repair --relative-paths`.
