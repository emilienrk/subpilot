# subpilot

Turn the CLI agents you already pay for into one personal assistant on Telegram: Claude Code, Antigravity (`agy`), opencode
and Codex. subpilot is a small self-hosted daemon. It runs the official CLIs on your machine with your own subscriptions:
no API key, no token extraction, no proxy.

The agents already browse, code, run commands and use skills. subpilot adds what they lack:

- **Telegram**: text, files, albums, voice notes, topics, live view. A message sent during a turn joins it.
- **One assistant**: the same personality, memory, skills and MCP servers for every agent. Switch with `/backend`, the
  recent messages follow. When a quota runs out, another agent takes over.
- **Scheduled tasks**: "every morning at 8, sum up my mail". A weekly review keeps the memory up to date, and can be undone.
- **Approvals**: dangerous commands wait for your Allow or Deny.
- **Webhook and nightly updates** of the agents.

## Install

You need Linux with systemd, git, at least one of the CLIs, and a Telegram bot of its own from @BotFather (two programs cannot
share one).

```bash
curl -fsSL https://raw.githubusercontent.com/emilienrk/subpilot/main/install.sh | bash
```

It installs [uv](https://docs.astral.sh/uv/) if needed, clones this repository into `~/.subpilot/app`, adds the `subpilot` command to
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

Then, in Telegram: `/login` signs your agents in, and `/init` introduces you. `/update` updates the agents and subpilot, and goes back
to the previous version when the new one does not start. `/doctor` (or `subpilot doctor`) checks everything.

## Use

`/help` lists the commands. The main ones: `/backend`, `/model`, `/effort`, `/new`, `/conv`, `/stop`, `/retry`, `/btw` (a side
question during a turn), `/tasks`, `/verbose`, `/status`, `/login`, `/update`. Skills and the agent's own work commands (`/compact`,
`/code_review`, `/goal`…) are in the menu too. Commands that configure a single agent are refused: subpilot is the only place
where settings live, and it never touches the agents' own configuration.

Everything is in `~/.subpilot` (or `SUBPILOT_HOME`). In `workspace/`, the folder where the agents work, you can edit `SOUL.md`
(how they speak), `USER.md` (who you are), `MEMORY.md` and `skills/`.

## Settings

`~/.subpilot/config.yaml`, read at startup. Every key is optional; these are the defaults, with examples in comments.

```yaml
default_backend: claude        # claude, agy, opencode or codex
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
approvals:
  enabled: true
  patterns: [...]              # regular expressions, replaces the built-in list
  extra_patterns: []           # added to it
webhook:
  enabled: false
  port: 8765
  routes: {}                   # name: {prompt: what to do with the event, backend: claude}
memory_review: {enabled: true, schedule: "0 20 * * 0"}
updates: {enabled: true, schedule: "0 4 * * *"}
env_passthrough: []            # variables the agents may see in spite of the filter below
```

`~/.subpilot/.env` holds the secrets: `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_ID`, `WEBHOOK_SECRET`, and whatever
`mcp_servers` and `env_passthrough` use.

The webhook listens on localhost. Any name works, with or without a route:

```bash
curl -H "X-Subpilot-Secret: $WEBHOOK_SECRET" -d '{"status": "down"}' http://127.0.0.1:8765/webhook/monitoring
```

## Security

- Only your private chat is heard. Everything else is ignored silently.
- The agents run unattended, with your user account and without a sandbox. **Whoever controls your Telegram account controls
  the machine.**
- Approvals are a safety net against mistakes, not a sandbox: they recognize commands by their text, and a script can hide one.
  Blocking was checked with the real Claude Code, opencode and Codex. It is not confirmed for Antigravity, whose hooks let the
  command through when they fail.
- `/login` runs the CLI's own login command. Only its link and a one-time code go through the chat, never a credential.
- `TELEGRAM_*`, `ANTHROPIC_*` and `*_API_KEY` variables are removed from the agents' environment.

## Development

```bash
uv run ruff check . && uv run mypy && uv run pytest
```

The tests drive the whole daemon against fake CLIs and a fake Telegram: no network, no model.
