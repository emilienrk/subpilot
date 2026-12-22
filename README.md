# subpilot

**Your Claude Code, Codex, Antigravity and opencode subscriptions, as one personal assistant on Telegram.**

subpilot runs the official CLIs on your own machine, with the accounts you already have. No API key, no proxy. Write to it from
your phone, and it works on your server.

| | |
|---|---|
| **One chat, four agents** | Switch with `/backend`. The conversation, memory, skills and MCP servers follow. |
| **Made for Telegram** | Text, files, photos, voice notes and topics. Add a message while the agent works, and it takes it into account. |
| **Scheduled tasks** | "Every morning at 8, sum up my mail." Another agent can take over when a quota runs out. |
| **Memory you control** | It keeps the lasting facts you tell it. `/memory` shows them, and undoes them one by one. |
| **It asks you** | When an agent needs a decision, you get a question with buttons. |
| **Always up to date** | The agents update every night, and `/update` updates everything. |

## Requirements

- A Linux machine that stays on, with systemd and git: a small VPS or a home server. No GPU and no open port.
- A normal user account, [not root](docs/guide.md#the-machine). A dedicated one is best.
- A subscription to at least one agent: [Claude Code](https://code.claude.com/docs), [Codex](https://github.com/openai/codex),
  [Antigravity](https://antigravity.google) or [opencode](https://opencode.ai) version 2.
- A new Telegram bot from [@BotFather](https://t.me/BotFather), and your user id from [@userinfobot](https://t.me/userinfobot).

Python, the agents and the rest are installed for you.

## Install

```bash
curl -fsSL https://raw.githubusercontent.com/emilienrk/subpilot/main/install.sh | bash
```

It asks for the bot token and your user id, installs the agents you want, then starts the service. For voice, put `SUBPILOT_EXTRAS="tts stt"` before `bash`.
To install without questions, do the same with `TELEGRAM_BOT_TOKEN` and `TELEGRAM_ALLOWED_USER_ID`.

Then, in Telegram: `/login` signs your agents in, `/init` introduces you, and you can start talking.

## Commands

| | |
|---|---|
| `/backend` `/model` `/effort` | Choose who answers, and how |
| `/context` `/new` `/conv` | Check context, start a conversation or resume an old one |
| `/stop` `/retry` `/undo` `/btw` | Stop, run again, erase the last exchange, or ask a side question |
| `/tasks` `/memory` `/skills` | See and change what it does and knows |
| `/usage` `/status` `/login` `/update` `/doctor` | Check subscriptions and look after it |

`/help` lists them all, with the agent's own commands.

## Going further

The defaults work as they are. The [guide](docs/guide.md) explains the tasks, the memory, voice, MCP servers and the webhook, and
[config.example.yaml](config.example.yaml) lists every setting.

## Security

**The agents run without confirmation, with all the rights of your user account. Whoever controls your Telegram account
controls that account.** Only your private chat is heard. Signing an agent in sends
only a link and a one-time code through it, never a password.

## Development

```bash
git clone https://github.com/emilienrk/subpilot && cd subpilot
uv sync && uv run ruff check . && uv run mypy && uv run pytest
```

[MIT license](LICENSE)
