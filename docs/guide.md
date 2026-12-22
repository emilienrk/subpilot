# Guide

- [The machine](#the-machine)
- [Agents and conversations](#agents-and-conversations)
- [Scheduled tasks](#scheduled-tasks)
- [Memory](#memory)
- [Settings](#settings)
- [MCP servers](#mcp-servers)
- [Voice](#voice)
- [Webhook](#webhook)
- [Updates](#updates)
- [When something is wrong](#when-something-is-wrong)
- [Uninstall](#uninstall)

## The machine

subpilot refuses to run as root. On a new server where you only have root, create an account, then log in as that user:

```bash
adduser subpilot
machinectl shell subpilot@      # or connect with SSH: `su` is not enough for systemd user services
```

Install subpilot from that account. The agents can do everything that it can do, without asking.

## Agents and conversations

The installer offers missing agents. Move with the arrow keys, toggle agents with Space and press Enter to install
the selection (or skip). Then pick the first agent with the arrows and Enter. On plain terminals, type agent names.
`/backend` switches at any time, `/login` shows
the agents that are not signed in, and `/model` lists the models that the agent offers now. Run `subpilot setup` again to install
another agent. If a model list is unavailable, `/model` shows the last list seen since startup, or three suggestions
for Antigravity. These are not guaranteed to be available on your plan. You can still use `/model <name>`.
Antigravity shows one button per model. Choose the reasoning level separately with `/effort`. If only variants
are listed and the chosen level is unavailable or unset, subpilot uses medium when offered, otherwise the first variant.

- A conversation is shared by all the agents. The one you switch to receives the messages that it missed, without a summary. When
  they are too long, it gets the latest ones and a file with the whole conversation.
- A conversation goes on until you send `/new`. `/conv` brings back one of the last ten.
- With Telegram topics, each topic has its own conversation. A topic that you create without a name gets one from the first answer.
- Edit a message while it waits or while the agent works on it, and the agent gets the correction. Once answered, editing changes
  nothing.
- `/undo` erases the last exchange: its messages in Telegram, and what subpilot kept of it. The agent starts a new session with the
  exchanges that are left. What it did, such as a changed file, stays done, and the agent's own logs are not touched. Telegram
  does not tell bots about the messages that you delete yourself, and does not let them delete messages older than 48 hours.
- `/context` shows the active agent's context in this topic without asking the model. It uses Codex's last
  recorded request, opencode's session measurement, or an estimate from the last model step (including Claude
  and Antigravity). The bar shows the percentage used, with free tokens below. Without a window size, only
  the token count is shown. `≈` marks estimates. **Compact** is offered only for agents with
  native compaction (Claude and Antigravity). **New conversation** works like `/new`.
- When a quota runs out in the chat, buttons offer the other agents.
- `/usage` shows the percentage **used** and local reset times for installed agents. Refresh updates the same card.
  Claude reports limits during turns, so its timestamp can be older. Antigravity, Codex and opencode Go are queried
  directly. Not all versions, plans or third-party providers expose quotas. Missing data is not a zero balance.

## Scheduled tasks

Ask in your own words: "every Monday at 9, list my meetings". A card shows the task, with buttons to change its agent or delete it.
`/tasks` shows them all, with their last run.

- A task missed while the machine was off runs once at the next start.
- A task cut by a restart does not run again by itself. You get a **Run again** button.
- When no judgment is needed, ask for a script: "every hour, warn me when the disk is over 90 % full, with a script". It
  runs without an agent and uses no quota. You get what it prints, nothing when it prints nothing, and its error when it fails.
  It has 10 minutes at most.
- The answer of a recurring task arrives without ringing. Failures, one-off tasks and scripts ring. Change it with **Mute** and
  **Unmute** in `/tasks`, or ask for "a reminder that rings".
- `fallback` names the agent and the model that take over when the chosen one has no quota left or does not answer.

## Memory

Every agent shares the same files, in `~/.subpilot/workspace`. You can edit them.

| | |
|---|---|
| `SOUL.md` | How the assistant speaks |
| `USER.md` | Who you are |
| `MEMORY.md` | Everything else worth remembering |
| `skills/` | Procedures that the agents can follow |

After a long conversation, the active agent looks for lasting facts that you stated. Most of the time there are none. Each change must
quote your exact words. `/memory` shows the latest ones, and undoes them one by one. `memory_review: false` turns this off.

## Settings

Write only what you change in `~/.subpilot/config.yaml`, then restart with `systemctl --user restart subpilot`:

```yaml
default_backend: codex
timezone: Europe/Paris
fallback: {agent: claude, model: sonnet}
backends:
  opencode: {enabled: false}
```

[config.example.yaml](../config.example.yaml) lists every setting. Secrets go in `~/.subpilot/.env`.
Set everything here: subpilot does not change the agents' own configuration.

## MCP servers

Declare a server once, and every agent gets it:

```yaml
mcp_servers:
  mail:
    url: https://mail.example/mcp
    headers: {Authorization: "Bearer ${MAIL_TOKEN}"}   # MAIL_TOKEN is in .env
```

## Voice

Run the installer again with `SUBPILOT_EXTRAS="tts stt"` before `bash`. `stt` transcribes your voice notes on the machine. `tts`
speaks the answers: choose when with `voice.replies`.

## Webhook

Other programs on the machine can wake an agent, and you receive its answer. Set `webhook.enabled`, and a `WEBHOOK_SECRET` of at least
16 characters in `.env`:

```bash
curl -H "X-Subpilot-Secret: $WEBHOOK_SECRET" -d '{"status": "down"}' http://127.0.0.1:8765/webhook/monitoring
```

## Updates

The agents update every night. `/update` updates them now, then subpilot, and shows where it is. If the new version of subpilot cannot load, the previous one
is put back. It does not check that the service works after the restart.

## When something is wrong

`/doctor` in Telegram, or `subpilot doctor` on the machine, checks the installation. The logs:

```bash
journalctl --user -u subpilot -f
```

## Uninstall

`subpilot uninstall` removes the service, the command and the code. It asks whether to keep your data or to delete it. The agents and
their logins stay.
