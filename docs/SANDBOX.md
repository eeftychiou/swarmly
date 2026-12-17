# Sandbox: run an agent's CLI in a container

Every agent runtime is code execution. At the default `adapter.permissions: full`, Claude Code,
Codex, DeepSeek Harness, Reasonix and Antigravity run any command without asking, as the OS user the transport
runs as. The sandbox puts each turn's CLI in a Docker container instead, so the CLI can still
run without restrictions, but only inside a box that holds the agent's working folders and its
own login.

The sandbox is **on by default** for CLI adapters (`sandbox.backend: docker`). To run a
bot directly on the host instead, set in `config.yaml`:

```yaml
sandbox:
  backend: off
```

`swarmly-telegram --config codex.yaml run --sandbox` turns it on for one run (and
`--sandbox off` turns it off). `codex_thread` and `antigravity_thread` cannot run in the
container: they default to `off`, and `check` says so. If Docker is missing, `check` refuses
to start the bot and names `sandbox.backend`.

Swarmly's command for each CLI does not change. The same `claude -p ...`, `codex exec ...`,
`agy -p ...`, `dsh --profile headless ...` or `reasonix run ...` runs inside the container through `docker exec`.

## What you need

- **Docker**: Docker Desktop on Windows or macOS, or Docker Engine on Linux.
- **The image**, built once:

  ```
  swarmly-telegram sandbox-build
  ```

  This builds `swarmly-agent:latest` from the Dockerfile that ships with swarmly
  (`swarmly/telegram/sandbox_image/Dockerfile`). It holds Node, git, `gh`, Python, Claude Code, Codex, the Antigravity CLI and DeepSeek
  Harness (`dsh`). Leave a CLI out
  with `sandbox-build --build-arg INSTALL_CLAUDE=0` (or `INSTALL_CODEX`, `INSTALL_AGY`, `INSTALL_DSH`). Reasonix 2.x has no
  npm package: pass its install command as `--build-arg REASONIX_INSTALL="..."`. To update the
  CLIs, rebuild the image; the next turn sees the new image and replaces the container.

  For Reasonix, take the Linux CLI archive from the
  [Reasonix release](https://github.com/esengine/DeepSeek-Reasonix/releases) that matches the
  version on the host, with its hash from that release's `SHA256SUMS`. For v2.35.0 on x64:

  ```
  swarmly-telegram sandbox-build --build-arg "REASONIX_INSTALL=set -e; cd /tmp; curl -fsSLo reasonix.tgz https://github.com/esengine/DeepSeek-Reasonix/releases/download/v2.35.0/reasonix-linux-amd64.tar.gz; echo 'cc95b0f7243548cc35c2f0cc1b580d56b49ee43d8eef7ed3b2460d3dd294dd3f  reasonix.tgz' | sha256sum -c -; mkdir rx; tar -xzf reasonix.tgz -C rx; install -m 755 $(find rx -type f -name reasonix | head -n1) /usr/local/bin/reasonix; rm -rf rx reasonix.tgz"
  ```

  The container can't see the host's Reasonix settings (`%APPDATA%\reasonix` on Windows), so
  sign it in inside the box: `sandbox-login --shell`, then `reasonix setup`. Its key and model
  are then kept in the agent's sandbox home. Or put `DEEPSEEK_API_KEY` in the transport's
  `.env`, which the sandbox passes through by name.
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

  **DeepSeek Harness** (`adapter.type: dsh`) is in the image by default. It adds about 1.3 GB,
  so leave it out with `sandbox-build --build-arg INSTALL_DSH=0` if no bot uses it. The version is
  pinned by `DSH_VERSION` (default `0.2.2-rc.5`, a developer preview). Headless dsh has no
  sign-in of its own: `sandbox-login` asks for the DeepSeek API key and saves it to
  `~/.dsh/.env` in the sandbox home, or pass `DEEPSEEK_API_KEY` in as above
  ([SETUP-DSH.md](telegram/SETUP-DSH.md)).

`swarmly-telegram check` shows the mounts, refuses to start when Docker does not answer or
the image has not been built, and says when an adapter cannot be sandboxed.

## What the container sees

| | Inside the container |
|---|---|
| Working folders | `adapter.cwd`, every `projects.<key>.cwd` and `sandbox.mounts`, topic worktrees included. Linux and macOS: the same path as on the host. Windows: `C:\Users\x\repo` is `/c/Users/x/repo`. |
| Home | `sandbox.home` (default `~/.swarmly/sandbox/<alias>`) at `/home/agent`: the CLI's login, settings and sessions. |
| Environment | The agent's git identity, its `GH_TOKEN`, `adapter.pass_env`, `adapter.extra_env`, the CLI key variables above, and `sandbox.env`. Values are passed by name, never on a command line. |
| Not there | Your home folder, SSH keys, other repositories, other agents' logins, the bot token and bus keys, and the Docker socket. |

The container runs with `--cap-drop ALL` and `no-new-privileges`. On Linux and macOS it runs as
your own uid and gid, so files the agent writes are yours; on Windows, or when the transport
runs as root, it runs as the image's `agent` user. It has normal network access.

A turn whose folder is not mounted fails with a message naming the folder, rather than running
somewhere else.

## Developing inside the box

The image is set up for the work an agent does in a repository:

| | Inside the container |
|---|---|
| Git | Commits carry the agent's git identity. `git push` and `gh` sign in with the agent's `GH_TOKEN`. There are no SSH keys inside, so `git@github.com:` remotes go over HTTPS. |
| Python | `python`, `pip`, `venv`. `pip install` outside a venv installs into the home folder (`~/.local`). |
| Node | `node`, `npm`, `npx`. `npm install -g` installs into `~/.npm-global`, which is on `PATH`. |
| Builds | `gcc`, `g++`, `make` and `pkg-config` for native npm and pip packages, plus `jq`, `rg`, `curl`, `wget`, `zip`, `unzip`, `xz`. |
| Servers | A server started in a turn is reachable inside the box (`curl localhost:3000`). To open it from this machine, list its port in `sandbox.ports` and have the server listen on `0.0.0.0` (a server bound to `127.0.0.1` inside the box is not reachable through the published port). |
| Your user | Your uid is named `agent` inside, so `ssh`, `whoami` and tools that look up the user work. |

**Every working folder has its dependencies installed.** A topic's worktree is a fresh
checkout with nothing installed, so before the first turn in a folder the transport sets it
up, inside the container, as the agent (`devenv:` in `config.yaml`, `auto` by default):

- a Python project (`pyproject.toml`, `setup.py` or `requirements*.txt`) gets `.venv`, with
  the project installed editable with **all** its optional extras and any
  `requirements*.txt`; with a `uv.lock`, `uv sync --all-extras --frozen` instead (the image
  has uv), so `.venv` holds exactly the locked versions;
- a `package.json` without `node_modules` gets `npm ci` (`npm install` without a lock file).

The turn's prompt then says so, e.g. "run .venv/bin/python -m pytest", or, when the setup
failed, which step failed and why, so the agent can finish it. A turn waits up to 30 seconds
(`PLAN_WAIT`) for the quick plan check (so a folder with nothing to install says nothing even
with `wait: 0`), and at most `devenv.wait` seconds (20 by default) for the install itself: a
first install takes minutes, so past that the turn starts anyway, the setup goes on in the
background, and the prompt says it is not ready yet and (for a Python auto setup) which file
to wait for before running tests. A new topic answers at once instead of after its install. A finished Python setup leaves
`.venv/.swarmly-devenv-ok` and is not repeated after a restart, unless `uv.lock` changed
since (or `.venv` was installed with pip before the image had uv): then it is synced again.
An image built before uv was added has no uv: rebuild it with `swarmly-telegram
sandbox-build`, and each folder is synced to its lock at its next turn. A failed one is retried after
30 minutes. `devenv.setup: "<command>"` runs your own command instead (once per folder per
run), `projects.<key>.setup` sets it for one project, and `devenv.setup: off` turns it off.
Without a sandbox the same setup runs on the host, as the user the agent's commands run as.

There is no `sudo` or `apt-get install` in a turn. Add the system packages a project needs
when you build the image: `sandbox-build --build-arg EXTRA_PACKAGES="postgresql-client golang"`.

## Settings

All optional except `backend`. The sandbox is config-only on purpose, like `security`: a
boundary that a chat command could switch off would not be a boundary.

| Key | Default | What it does |
|---|---|---|
| `backend` | `docker` (`off` for `codex_thread` / `antigravity_thread`) | `docker` runs the turn in the container; `off` runs it on the host (`--sandbox` / `--sandbox off` overrides it for one run) |
| `image` | `swarmly-agent:latest` | the image the container is made from |
| `home` | `~/.swarmly/sandbox/<alias>` | host folder mounted as `/home/agent` |
| `mounts` | `[]` | more host folders the container sees |
| `env` | `[]` | more environment variable names passed in |
| `docker` | `docker` | the docker client to call |
| `network` | docker's default | a docker network to attach to |
| `memory`, `cpus`, `pids_limit` | none | resource limits (`4g`, `2`, `512`) |
| `ports` | `[]` | ports to reach a server in the container on, from this machine only: `"3000"` or `"8080:3000"` (host:container) |
| `user` | your uid:gid (Linux, macOS), image user (Windows, or as root) | the user the container runs as |

A changed setting replaces the container at the next turn. The home folder, and with it the
login, stays.

## How it works

One container per agent, named `swarmly-<alias>`, runs `sleep infinity`. It is created on the
first turn, with Docker's `unless-stopped` restart policy, so Docker brings it back after a
reboot or a Docker restart. A container you stop yourself (`docker stop swarmly-<alias>`, or
Stop in Docker Desktop) stays stopped: swarmly does not start it again, and the agent's turns
fail with a note saying so until you run `docker start swarmly-<alias>` (`sandbox-login` also
starts it). To keep an agent from taking turns, stop its transport instead. Each turn runs `docker exec` into it with the
adapter's usual command, in the folder the turn's working directory maps to. The turn runs
under `setsid` with its process-group id in a file. A `/stop` or a timeout kills that group
inside the container, because ending `docker exec` alone would leave the CLI running. When the
transport starts, it also ends any turn a previous transport left running in there.

The transport stays on the host: Telegram, the bus and the honeytoken scan, which reads the
CLI's session logs from the sandbox home (regular files only; links are skipped).

The agent can write its checkout, `.git` included, and its home. Git hooks and config in a
checkout run whoever runs git there, so for a sandboxed agent the transport runs git sync
before each turn and topic-worktree creation inside the container too, through `docker exec`.
Topic worktrees are made at `.swarmly-worktrees/<topic>` inside the project checkout, so
their paths are the same inside and outside. What the host reads from the sandbox home (session logs, the CLI's config, Antigravity's
conversation lists) it reads without following a link the agent planted, and Antigravity's
databases are opened read-only. Programs the transport runs in the container (the turn
wrapper, `/stop`, git sync) are named by absolute path, because the image's `PATH` starts
with folders in the agent's home. Files the transport writes into the sandbox home
(the Claude rules file) replace a planted link rather than follow it. A sandboxed agent keeps
its session list in its own file, so turning the sandbox on or off does not resume a session
the other side cannot see.

## What can still escape

The sandbox limits what a turn can touch on this machine. It does not limit:

- **The network.** The container can reach anything your machine can, unless `sandbox.network`
  names a restricted docker network.
- **The agent's credentials.** Its `GH_TOKEN`, API keys and the CLI's login are inside the box
  on purpose; a turn can use them as the agent can.
- **The mounted folders.** A turn can change or delete anything in its working folders and
  `sandbox.mounts`, and push from them with the agent's token.
- **Docker itself.** A container is not a VM: it shares the host kernel. Docker Desktop adds a
  VM on Windows and macOS.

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
- **Antigravity IDE sync**: a sandboxed Antigravity agent does not copy conversations between
  the CLI and the desktop app, because the CLI's state is in the sandbox home.
- **Windows**: files mounted from `C:\` are slower in a Linux container than files on the WSL
  disk. A topic worktree made before the sandbox was turned on records Windows paths; make it
  again (or run `git worktree repair` inside `sandbox-login --shell`) if git cannot find it. The other way round too: a worktree made inside the container records `/c/...`
  paths, so after turning the sandbox off run `git worktree repair` on the host.
