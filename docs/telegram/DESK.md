# The desk: the dashboard's own service

The desk is a standalone Telegram bot with **no agent and no model** (design v2 §3.3). It reads
the swarm's group and store and serves the dashboard, so the page stays up when every worker is
stopped; the Mini App always signs its `initData` with the same bot token, the desk's. It writes
nothing except what an admin action asks for.

This page is the install: `desk.yaml`, `desk check`, and `desk install` for a systemd unit or a
Windows scheduled task.

## 1. `desk.yaml`

The desk has its own config, not a worker's `config.yaml`. Keep it mode 0600: it holds the bot
token unless `bot_token_env` is used.

```yaml
desk:
  name: SwarmDeskBot                # the bot's Telegram username, without @
  bot_token: "123456:ABC..."        # or bot_token_env: SWARM_DESK_BOT_TOKEN
  home_channel_id: -1001234567890   # the group, id or a t.me/c/... link
  admin_user_id: 1234567890         # the human the desk acts for
  # state_dir: ~/.swarmly           # optional: the desk's ledger and the local token
  # github:                         # optional: the account the workers poll with
  #   login: efty-swarm-bot         # project.add refuses a repo it cannot read (§5.4)
  #   token_env: GH_TOKEN
```

A `.env` beside the file is read too, so `bot_token_env` can name a variable kept there. When
neither `bot_token` nor `bot_token_env` is set, `A2A_DESK_BOT_TOKEN` is tried.

## 2. Check it, then run it

```bash
swarmly-telegram desk check            # validates desk.yaml, asks getMe and group membership
swarmly-telegram desk check --offline  # validates the file only
swarmly-telegram desk run              # connect as the desk bot and long-poll; no agent
```

`desk check` prints the desk's `user_id`: put it in every worker's `desk.user_id` so the workers
recognise the desk's CONTROL notes (§4.2) **and its health** (the pulse behind the pinned card's
`Desk: up` / `Desk: down since …` and the read-only fallback, §5). A desk that is a plain group
member with Group Privacy on would not see the machine lines; make it an admin or disable
privacy in @BotFather.

## 3. Install as a service

```bash
swarmly-telegram desk install                 # print the unit/task for this platform
swarmly-telegram desk install --write         # write it to its default path
swarmly-telegram desk install --write --path /tmp/desk.service
```

`--target systemd|windows` picks the form on the other platform; `--name` sets the service/task
name (default `swarmly-desk`); `--python` chooses the interpreter (default: the one running the
command, so run it from the desk's own venv or pipx).

The generated unit holds the absolute path to `desk.yaml`, never the token.

### systemd (Linux)

`desk install --write` writes `~/.config/systemd/user/swarmly-desk.service`:

```bash
swarmly-telegram desk install --write
systemctl --user daemon-reload
systemctl --user enable --now swarmly-desk
journalctl --user -u swarmly-desk -f
```

The unit is a **user** unit. To start it at boot without the user logged in:

```bash
loginctl enable-linger "$USER"
```

The unit reads `%h/.a2a-desk.env` when it exists, for a token kept in `bot_token_env`.

### Windows (Task Scheduler)

`desk install --write` writes `%LOCALAPPDATA%\swarmly\swarmly-desk.xml`, then:

```bat
schtasks /Create /TN "swarmly-desk" /XML "%LOCALAPPDATA%\swarmly\swarmly-desk.xml" /F
schtasks /Run /TN "swarmly-desk"
```

The task starts at logon and at boot (one minute later), runs with least privilege, and restarts
the desk up to three times if it exits. By default it runs while the user is logged on; set the
task's principal to **S4U** in Task Scheduler to run it without a session. Its output is in the
task's history, and in the desk's log under `state_dir`.

The desk must run as its own OS user (or in its own container): it holds the Mini App bot token,
and the workers' `~/.swarmly` must not be readable from an agent's sandbox.

## 4. The local page

On the desk's host, `desk url` prints the loopback URL and its token:

```bash
swarmly-telegram desk url
# http://127.0.0.1:8787/#t=<token>
```

The token lives in `<state_dir>/dashboard.token` (32 bytes; mode 0600 on POSIX, an owner-only
ACL on Windows — `icacls` resets any pre-existing grants, removes the folder's inherited ones
and leaves only the owner's, and a token whose ACL cannot be restricted is refused rather than
served) and is accepted only from a loopback peer whose `Host`
is a loopback name, sent as `Authorization: Bearer`; a write also needs a loopback or absent
`Origin`. Rotate it while the desk runs (it re-reads the file):

```bash
swarmly-telegram desk token --rotate   # prints the path, never the token
```

`desk token` alone reports the path and whether a token is present.

### Project actions from the page

The project cards carry the 4.2/4.4 actions: **add**, **assign**, **unassign**, **order**, and
#607's **pause**, **resume** and **archive**. They POST to `/api/action` behind the same
admin login as the bot controls:

```jsonc
{"action": "project.add", "value": "owner/repo or https://github.com/o/r [key]"}
{"action": "project.assign", "target": "app", "value": "Codex developer,qa-tester"}
{"action": "project.unassign", "target": "app", "value": "Codex"}
{"action": "project.order", "target": "app", "value": "Claudebot Codex Reasonix"}
{"action": "project.pause", "target": "app"}
{"action": "project.resume", "target": "app"}
{"action": "project.archive", "target": "app"}
```

The desk writes `project/<key>` itself through the same compare-and-set the workers use, under
the command's rules: a key derived from the repo unless given, no duplicate key or repo, exactly
one coordinator, the role table, and every member once in the order. Pause/resume/archive write
the record's `state` (`paused`/`active`/`archived`) with `enabled` beside it, exactly as
`/project pause|resume|archive` (#607); `resume` is also the way back from archive, so the page
needs no separate `restore`. With `desk.github` set, `add` also makes the command's reachability
probe first (§5.4): a repo the named account cannot read is refused, with the account named in
the message. Without that block the desk cannot check, exactly like a worker with no `github`
section. This is the desk's one allowed store write: its reader is otherwise read-only
(`StateLink.admin_write` refuses any key outside one `project/<key>` segment), and the write is
opened only for the length of one admin press.

## 5. Desk health and the read-only fallback

The desk posts its own pulse every minute (a `STATUS intent=PULSE` line from the desk bot, in the
swarm's pulse topic). With `desk.user_id` set in the workers' config, that pulse is also the
desk's liveness:

- the pinned card carries `Desk: up`, or `Desk: down since Nm` once the desk has been silent for
  three minutes;
- while the desk is down, the worker that holds the lease serves the same page **read-only** on
  its loopback `web.port`, with the banner "Desk is down: read-only view from <bot>", and refuses
  every POST. It needs `web.enabled: true` (and normally the same `web.port`) on that worker;
  without it there is no fallback. The fallback answers on the loopback only -- the public name
  stays the desk's Mini App, whose `initData` a worker cannot verify;
- when the desk pulses again, the fallback stops on that worker's next beat and the desk takes
  `web.port` back on its next pulse. A worker that has just started waits one window before it
  calls a desk it has not heard from down, so a restart does not take the page from a healthy
  desk.

So a working fallback needs `desk.user_id` on the workers, `web.enabled` on the lease holder
(usually the coordinator), and the desk's own page on its host.

## 6. Logs and upgrades

`journalctl --user -u swarmly-desk -f` (Linux) or the task's history (Windows); `desk run` logs
to the desk's `state_dir` too. After an upgrade, restart the unit or task; the desk's token and
its `desk.yaml` stay where they are.

## 7. Security notes

- The desk reads everything in the group, but it logs only metadata (chat, message, sender, text
  length), never message text.
- The local token is a desktop credential, not a Telegram one: it never goes to Telegram, and the
  only line it is printed on is `desk url`. Treat a paste of that line as a secret.
- The desk never runs an agent CLI and never prompts a model, so a decoy in its input has nothing
  to escape to.
