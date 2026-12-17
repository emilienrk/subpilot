# subpilot

Turn the CLI agents you already pay for into one personal assistant on Telegram: Claude Code, Antigravity (`agy`), opencode
and Codex. subpilot is a small self-hosted daemon. It runs the official CLIs on your machine with your own subscriptions:
no API key, no token extraction, no proxy.

The agents already browse, code, run commands and use skills. subpilot adds what they lack:

- **Telegram**: text, files, albums, voice notes, topics, live view. A message sent during a turn joins it.
- **One assistant**: the same personality, memory, skills and MCP servers for every agent. Switch with `/backend`, the
  unseen exchanges follow. When a quota runs out, choose another installed agent with a button.
- **Scheduled tasks**: "every morning at 8, sum up my mail".
- **Memory**: after substantial conversations, review lasting facts. `/memory` shows the evidence and individual undo buttons.
- **Questions**: when an agent needs your choice, it asks with buttons and waits for your answer.
- **Webhook and nightly updates** of the agents.

## Install

You need Linux with systemd, git, at least one of the CLIs, and a Telegram bot of its own from @BotFather (two programs cannot
share one).

Run subpilot as a normal user, never as root. We recommend a dedicated Linux account with access only to the files and
services your assistant needs. Install and sign in to the CLIs under that account.

```bash
curl -fsSL https://raw.githubusercontent.com/emilienrk/subpilot/main/install.sh | bash
```

It installs [uv](https://docs.astral.sh/uv/) if needed, uses Python 3.14 with or without voice support,
clones this repository into `~/.subpilot/app`, adds the `subpilot` command to
`~/.local/bin`, asks for the bot token and your Telegram user id, and starts the service. With `TELEGRAM_BOT_TOKEN` and
`TELEGRAM_ALLOWED_USER_ID` in the environment, it asks nothing. `SUBPILOT_EXTRAS="tts stt"` adds voice.

Or step by step, from a clone:

```bash
git clone https://github.com/emilienrk/subpilot && cd subpilot
uv sync                      # add --extra tts --extra stt for voice
uv run subpilot setup        # asks for the bot token and your Telegram user id
uv run subpilot run          # try it, then stop it with Ctrl+C
uv run subpilot service      # run it in the background, now and at every boot
```

On first setup the first installed CLI in the order Claude, Antigravity, opencode, Codex becomes the default.
Only installed, enabled agents are offered. If none is found, the bot explains what to install and checks again
on your next message. Changes to config.yaml itself still require a restart.

Then, in Telegram: `/login` signs your agents in, and `/init` introduces you. `/doctor` (or `subpilot doctor`) checks the
installation.

## Updates

`/update` updates the installed, enabled CLIs first. As with nightly updates, if a CLI reports a different version,
subpilot sends it one real request ("Reply with OK"). A successful turn whose answer contains `OK` (case insensitive)
passes. Failure is reported, not rolled back.

`/update` then updates subpilot itself. In a Git checkout it pulls fast-forward only. If the revision changed, it runs
`uv sync --inexact --no-dev`, imports the CLI and loads the configuration. If either step fails, it attempts to restore
the old revision with `git reset --keep` and sync again. Outside a checkout it delegates to `uv tool upgrade subpilot`
without that check or rollback. After a change it requests a restart under systemd, or asks you to restart manually.
It does not verify that the new daemon starts or connects to Telegram, or roll back a failed restart.

## Use

Switching agents passes up to 48,000 characters of whole unseen exchanges, leaving room for the request and tools.
If they do not fit, the newest complete exchanges travel with the path to a private, unabridged transcript under
`~/.subpilot/conversations/`. Nothing is summarized.

`/help` lists the commands. The main ones: `/backend`, `/model`, `/effort`, `/new`, `/conv`, `/stop`, `/retry`, `/btw` (a side
question during a turn), `/tasks`, `/verbose`, `/status`, `/login`, `/update`. Skills and the agent's own work commands (`/compact`,
`/code_review`, `/goal`…) are in the menu too. Commands that configure a single agent are refused: subpilot is the only place
where settings live, and it never touches the agents' own configuration.

`/tasks` shows the last start time, agent, outcome and delivery status for each task. A missed run catches up once.
If the daemon stopped during a run, use **Run again** only after checking what was already done. Undelivered answers
are retried separately, including after a restart.

Everything is in `~/.subpilot` (or `SUBPILOT_HOME`). In `workspace/`, the folder where the agents work, you can edit `SOUL.md`
(how they speak), `USER.md` (who you are), `MEMORY.md` and `skills/`.

After `/new`, switching conversations or 45 quiet minutes, the active agent can review a conversation when idle.
It takes at least eight new typed messages **and** 3,000 characters. A successful review, even with no changes,
runs at most once per conversation per local day. After a failure it waits 6 hours, and it gives up after three.
This uses your CLI quota.
Only changes backed by exact quotes are applied to `USER.md` and `MEMORY.md`. `/memory` lists the last ten changes.
Undo refuses to overwrite a changed entry. Set `memory_review: false` to disable automatic reviews.

## Settings

`~/.subpilot/config.yaml`, read at startup. Every key is optional; these are the defaults, with examples in comments.

```yaml
default_backend: claude        # claude, agy, opencode or codex
fallback: null                 # e.g. {agent: codex, model: gpt-5}; tasks and webhooks only
backends:                      # for each agent:
  claude:
    enabled: true
    path: null                 # when it is not on the PATH
    model: null                # the CLI's own default
    extra_args: []
effort: null                   # none, low, medium, high, xhigh or max, for every agent
timezone: null                 # the machine's, or Europe/Paris
projects_dir: ~/projects
turn_timeout_minutes: 60
verbose: false                 # show the agent's work live
footer: true
voice:
  replies: off                 # off, mirror (answer voice with voice) or always; needs the tts extra
  name: en-US-AriaNeural       # an Edge TTS voice
  stt_model: small             # a Whisper model; needs the stt extra
mcp_servers: {}
#  mail:
#    url: https://mail.example/mcp
#    headers: {Authorization: "Bearer ${MAIL_TOKEN}"}   # from .env
#    agents: [claude, agy]     # every agent by default
#  files:
#    command: npx
#    args: [-y, some-mcp-server]
#    env: {KEY: value}
webhook:
  enabled: false
  port: 8765
  routes: {}                   # name: {prompt: what to do with the event, backend: claude}
memory_review: true
updates: {enabled: true, schedule: "0 4 * * *"}
env_passthrough: []            # variables the agents may see in spite of the filter below
```

Tasks and webhooks use their chosen agent, or the active one if none was chosen. For an exhausted quota, missing CLI,
login failure or unavailable service, only the configured fallback agent and model may take over. This does not switch
the chat. Without a working fallback you get an error. A successful `[SILENT]` result still sends nothing.

`~/.subpilot/.env` holds the secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_ID`, `WEBHOOK_SECRET`, and whatever
`mcp_servers` and `env_passthrough` use.

The webhook listens on localhost. Any name works, with or without a route:

```bash
curl -H "X-Subpilot-Secret: $WEBHOOK_SECRET" -d '{"status": "down"}' http://127.0.0.1:8765/webhook/monitoring
```

## Security

- Only your private chat is heard. Everything else is ignored silently.
- The agents run in their bypass mode: every command runs with your user account, without a sandbox or a confirmation. They
  are told to ask you before anything destructive, but nothing enforces it. **Whoever controls your Telegram account controls
  the machine.**
- `/login` runs the CLI's own login command. Only its link and a one-time code go through the chat, never a credential.
- `TELEGRAM_*`, `ANTHROPIC_*` and `*_API_KEY` variables are removed from the agents' environment.

## Development

```bash
uv run ruff check . && uv run mypy && uv run pytest
```

The tests drive the whole daemon against fake CLIs and a fake Telegram: no network, no model.
