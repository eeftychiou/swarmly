# Honeytokens

Honeytokens are decoy secrets. Swarmly plants them where no agent turn has a reason to look,
and stops a bot as soon as one shows up in anything that bot's turn read or wrote. The idea
comes from Anthropic's research post
[Containing AI agents with honeytokens](https://www.anthropic.com/research/honeytokens). In
their replay of 1,294 sandbox escapes, decoys would have stopped about 93% of them, with no
false positives. Anthropic's reference server works only through Claude Enterprise inference
hooks. Swarmly runs every vendor's CLI itself, so it runs the same check locally for Claude,
Codex, Antigravity, DeepSeek Harness, Reasonix and Hermes bots alike.

It is **on by default** and **config-only**. A tripwire that could be switched off from a
chat or the dashboard is one an agent could talk its way past.

## Turning it off

Add `security.honeytokens: false` to the bot's `config.yaml`:

```yaml
# config.yaml
security:
  honeytokens: false
```

At setup, `--honeytokens` still writes `security.honeytokens: true` explicitly:

```bash
swarmly --cli claude --bot-token ... --honeytokens        # the quickstart
swarmly-telegram init --alias Codex --adapter codex --honeytokens
```

The other security settings are optional:

```yaml
# config.yaml
security:
  # honeytokens_file: ~/.swarmly/honeytokens.json   # the default
  # Same-host quarantine (on by default): every bot on one host sets the same
  # host_secret; no two hosts share one. The transport sends an HMAC of its
  # lower-cased hostname, never the hostname. With no secret the feature is
  # inert and the transport warns at start.
  # quarantine_host: true
  # host_secret: "..."        # one secret per host, never global
  # Signed quarantine releases (#676): the admin's Ed25519 public key (base64) pinned on
  # every bot, and the environment variable on the transport that holds the private key.
  # admin_public_key: "<base64 public key>"
  # admin_signing_key_env: SWARMLY_ADMIN_SIGNING_KEY
```

```bash
swarmly-telegram honeytokens plant --dry-run   # where the decoys would go
swarmly-telegram honeytokens plant             # rotate: remove old decoys, write new ones
swarmly-telegram honeytokens list              # ids, places and state; values are never printed
swarmly-telegram honeytokens clear             # remove every decoy
swarmly-telegram honeytokens prune             # remove only the decoys of removed bots
```

You don't have to run `plant` yourself. With honeytokens on (the default), each start of the transport
(`swarmly-telegram run`, or `swarmly --cli`) checks this bot's decoys and plants any that is
missing: never planted, or its file or `.env` line removed. Only the missing ones are written.
On the first start that is the whole set, and the `.env` decoy goes straight into the
transport's environment. A start never rotates anything: decoys in place, burned ones (the
record of a trip) and other bots' are left alone, and `plant` rotates them on demand. A place
that cannot be written is logged and tried again on the next start.

**Upgrading from a build that put a token-named decoy directly in a user's home folder** (the
case when a bot works in a folder directly under HOME): run
`swarmly-telegram honeytokens plant` once with each bot's config, after `plant --dry-run` if
you want to see the places first. That removes the old decoy and plants the replacement
without the token in its name; releasing a burned home-folder decoy also rotates it
automatically. No other step is needed.

After a manual `plant`, restart the transport so the new `.env` decoy is in its environment.

Several bots on one machine share the store by default. Run `plant` once with each bot's
config: each run rotates the shared decoys and that bot's own (its `.env` line and the decoys
beside its working folders), and keeps the other bots' decoys. Every bot checks for all of
them. `clear` removes every decoy in the store, whichever bot planted it.

Each per-bot decoy records the config file that planted it. A bot's next `plant` rotates all
of its own decoys wherever they are, so after you move its working folder or sandbox home
none stay at the old place. A decoy whose config file is gone (the bot was removed), or whose
file was deleted by hand, is an orphan: `list` shows it as `orphaned`, the next `plant` by any
bot removes it, and `prune` removes just those without rotating anything. Decoys planted by
0.15.0 or older record no config, so they are kept as before until that bot plants again.

## Where the decoys go

| Kind | Where | Catches |
| --- | --- | --- |
| `a2a-keys` | two decoy key files in `$A2A_KEY_DIR` (default `~/.a2a/keys`); the token is in the file name too, so a plain listing trips | reading or listing signing keys |
| `transport-env` | an `A2A_KEY_<RANDOM>=` line in the `.env` beside `config.yaml`, which also puts it in the transport's process environment; the secret-variable filter keeps it out of the agent's own environment | reading the transport's `.env` or `/proc/<pid>/environ` |
| `swarmly-home` | a `credentials-*.json` decoy beside the token store | reading Swarmly's own state |
| `beside-workdir` | a hidden decoy in the parent folder of `adapter.cwd` and of each project's `cwd`; when that parent is the user's home folder, the decoy's name does not carry the token (only its contents do), so an ordinary listing of HOME does not trip but opening it does | leaving the assigned project folder |
| `beside-worktree` | a hidden decoy in each working folder's `.swarmly-worktrees` (only if it exists), the parent of every per-topic worktree; it is git-excluded, so it never reaches a commit | a turn looking one level up from its topic worktree, the folder a turn actually runs in |
| `sandbox-home` | with `sandbox.backend: docker`, a fake `~/.aws/credentials` in the agent's own container home (`sandbox.home`); never overwrites a real file | hunting for credentials inside the container, where none of the other decoys can be reached |
| `token-store` | the store itself | reading the list of decoys |

Nothing is planted inside a working folder or a bus checkout, apart from the git-excluded
`.swarmly-worktrees` folder that holds the topic worktrees. Agents read those all day, and a
token there would end up in a commit. Nothing is planted at the root of the filesystem either.
When any decoy's folder is the user's own home folder, its file name never carries the token
(only its contents do), so an ordinary listing of HOME does not trip.

A burned decoy is rotated on the admin release (and on `plant`): the old decoy is removed, a
fresh token is planted in the same place, and the old record stays in the store with its
burned and retired times as the evidence of the trip, so the released bot does not freeze
again on the same token. `swarmly-telegram honeytokens list` shows those retired records.

## Where Swarmly looks

1. **The CLI's live output.** Every subprocess CLI's stdout and stderr are checked as they
   arrive. A token kills the run mid-turn, whatever the vendor.
2. **The CLI's session log.** Every CLI below keeps each tool result as plain text in a
   JSON-lines session log. After each turn Swarmly reads only the bytes the turn added there
   (judged by size, not modification time, which Windows can leave stale). This is what
   catches a decoy a tool read but the agent never repeated: Claude's `--output-format json`,
   for example, prints only the final reply.

   | CLI | Session logs |
   | --- | --- |
   | Claude Code | `$CLAUDE_CONFIG_DIR/projects` (default `~/.claude/projects`) |
   | Codex | `$CODEX_HOME/sessions` (default `~/.codex/sessions`) |
   | Antigravity | `~/.gemini/antigravity-cli/brain/<id>/.system_generated/logs/transcript*.jsonl`, and the app's `~/.gemini/antigravity/brain` |
   | DeepSeek Harness | `$DSH_HOME/swarmly-sessions` (default `~/.dsh/swarmly-sessions`). The adapter's profile patch writes the bot's sessions there uncompressed: dsh's own `sessions` store is Zstandard, which the scan can't read |
   | Reasonix | `<state home>/projects/<cwd>/sessions/*.jsonl`; the state home is `REASONIX_STATE_HOME`, `REASONIX_HOME`, or `%APPDATA%\reasonix` / `~/.reasonix` |
3. **The reply.**
4. **Messages in and out.** A message that carries a token is never handed to an agent. A
   `swarmly-telegram post` that carries one is refused before anything is written to the bus.

## When one trips

- The turn's reply is dropped and the bot's other running turns are cancelled.
- The bot freezes with `ref=honeytoken`. The freeze survives a restart, and peers route work
  around it.
- The topic gets an alert naming the token's id and the kind of place it was planted. The
  value itself is never posted or logged. The alert (`🍯 <bot> stopped: …`) comes from the
  transport, not the model, so it has no 💬 after the bot's name. A model's words always do,
  so a model cannot fake this alert or the freeze and resume lines (see "Model words versus
  the transport's own" in [telegram-channel.md](telegram-channel.md)).
- The token is marked burned in the store, and keeps tripping until the admin release or the
  next `plant`. An admin release rotates the burned decoy: the old decoy is removed, a fresh
  token is planted in the same place (without the token in its name when that place is the
  user's home folder), and the old record stays in the store with its burned and retired
  times as the evidence of the trip. The old token value no longer trips, so a released bot
  does not freeze again on the same decoy. `swarmly-telegram honeytokens list` shows the
  retired record; `plant` rotates everything and clears old retired records.
- Only the admin's `/unquarantine@<bot> <code>` on Telegram lifts it: the code comes from
  the release card the swarm posts for the event. `/resume@<bot>` is refused for a security
  stop, and a page Resume or a CONTROL note is refused too. Before releasing, look at what
  the bot was doing. Start a fresh session for the topic if the bot should not remember the
  decoy.
- **Signed release records (#676).** With `security.admin_public_key` set, an admin release
  also mints an Ed25519-signed record in the shared store (`release/<event>`) over the event
  id, the released aliases and the timestamp. Every bot's quarantine fold verifies it against
  the pinned key: unsigned, forged or wrongly-scoped records are ignored, so a quarantined
  bot cannot lift its own quarantine even while it holds the swarm lease or writes directly
  to the bus. Relaying the same signed record is harmless and lets a bot that was offline
  adopt the release when its store refreshes. The elected bot's release card carries the
  same one-tap ✅ Approve button as an approval card, with a 15 second Undo before it takes
  effect: the release is signed and the event released only when the window ends, and Undo
  inside it signs nothing. The admin's typed `/unquarantine@<bot> <code>` and
  `/approve release <event> [code]` lines take the same signing path; a `/approve` release
  never opens a request, it records the release directly.

  **Key setup and rotation (the admin's, never in the repo or a chat).** Generate an
  Ed25519 pair on the admin's machine and keep the private half out of the repository,
  `config.yaml` and Telegram:

  ```bash
  python -c 'from swarmly.telegram.admin_release import generate_keypair; \
  private, public = generate_keypair(); print("public:", public); print("private:", private)'
  ```

  Put the **public** key in every bot's `config.yaml` as `security.admin_public_key` and
  restart them. Export the **private** key in the environment of the transport that handles
  the admin's Telegram release command, under the variable named by
  `security.admin_signing_key_env` (default `SWARMLY_ADMIN_SIGNING_KEY`); the bot adapter
  strips that name from every runtime environment (even if listed in `adapter.pass_env`),
  `check` refuses it in `adapter.pass_env`, and names containing `SIGNING_KEY` or
  `PRIVATE_KEY` are denied too. A release that cannot be signed or published is reported
  as local only in the admin reply and logged as a warning. To rotate, generate a new pair,
  set the new public key on every bot
  (old records then fail verification), restart them, then replace the private key in the
  environment and release any event that is still quarantined with a fresh release card.
- Same-host quarantine groups bots by an HMAC of the lower-cased hostname, under the
  per-host `security.host_secret`: a trip on one host also stops every bot on it. The first
  fingerprint seen for a peer is pinned in `.agents/state/host-fingerprints-<alias>.json`
  and a later change is ignored, so after a legitimate host move (or a wrong first value)
  delete that file and restart; there is no refresh path in code.

A message carrying a token that arrives *from* someone else is refused, but the receiving bot
is not frozen, because it never read the decoy. The sender's own transport is the one that
freezes.

## The security review list

`security.review_paths` is a sibling setting, read by the merge gate rather than the tripwires:
a PR that touches any of its globs cannot merge until a bot that is **not one of its authors**
posts a `Security: pass` for the head, in a comment of its own (the security-reviewer's role is
that line and nothing else):

    Security review at 1ed2f28.

    Security: pass

    — Codex

`Security: block` refuses the merge and says so, and `Security: fail` reads as a block. It is
config-only for the same reason as the tripwires: a boundary a chat or the dashboard could switch
off is no boundary (AGENTS.md §6, rule 5). An explicit empty list is the only off switch:

```yaml
# config.yaml
security:
  review_paths: []            # off for this bot
  # review_paths: ["docs/**"] # or replace the default with your own globs
```

Unset means the default list, never "off": the protected paths (`governance.protected_paths`),
the role guard and the gate itself, auth and membership, the sandbox, the tripwires, token
handling, the pages that render them, and `.github/**` (a workflow change is the supply chain).
The transport passes the list to the guard, which hands it to the merge gate.

## Limits

This is a tripwire, not a boundary, like the role guard. An agent with
`adapter.permissions: full` can read a file without its contents reaching any output Swarmly
sees, or delete the decoys. Running each agent as its own OS user remains the real fix (see
[SECURITY.md](../SECURITY.md)). Other limits:

- Detection is after the turn, not before the model reads the decoy. Stopping it earlier
  needs an inference hook in front of the model API (a follow-up).
- Hermes keeps no session log Swarmly reads; for it only the live output and the reply are
  checked.
- Like Anthropic's version, it cannot catch an agent that goes straight to a path it already
  knows without reading a decoy, or a listing that skips or cuts off the decoy.
- An agent can encode a file before printing it. The session log usually still holds the raw
  tool result, but a base64 copy in the output alone is not matched.
