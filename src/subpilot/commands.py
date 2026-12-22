"""The / commands: those subpilot handles, the skills, and the ones forwarded to the active agent."""

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from datetime import datetime

from . import doctor, prompts
from .backends import Backend
from .buttons import Button, Buttons, Card
from .config import EFFORTS, Config
from .delivery import duration
from .engine import Engine
from .login import Login
from .paths import Paths
from .review import MemoryReview
from .state import Message, State
from .task_runs import TaskRuns
from .telegram import Refused, Telegram
from .updates import Updates
from .usage import quota
from .workspace import Workspace

_MENU_LIMIT = 100
_MODEL_BUTTONS = 20
_FORWARDED_HELP = {
    "compact": "Summarize the conversation to free context", "code-review": "Review the current changes",
    "security-review": "Review the current changes for security", "goal": "Work until a goal is reached",
    "boost": "Deep reasoning on a hard problem", "swarm": "Split a task between several agents",
}

Handler = Callable[[Message, str], Awaitable[None]]


class Commands:
    def __init__(self, config: Config, paths: Paths, state: State, engine: Engine, workspace: Workspace,
                 telegram: Telegram, buttons: Buttons, task_runs: TaskRuns, updates: Updates,
                 logins: Login, review: MemoryReview) -> None:
        self._review = review
        self._config = config
        self._paths = paths
        self._state = state
        self._engine = engine
        self._workspace = workspace
        self._telegram = telegram
        self._buttons = buttons
        self._task_runs = task_runs
        self._updates = updates
        self._logins = logins
        self._menu: list[tuple[str, str]] = []
        self._own: dict[str, tuple[str, Handler]] = {
            "backend": ("Switch to another agent", self._backend),
            "model": ("Choose the agent's model", self._model),
            "effort": ("Choose the reasoning effort", self._effort),
            "new": ("Start a new conversation", self._new),
            "conv": ("Go back to an earlier conversation", self._conv),
            "stop": ("Stop the running turn", self._stop),
            "retry": ("Run the last message again", self._retry),
            "undo": ("Erase the last exchange, for you and the agent", self._undo),
            "btw": ("Ask a side question", self._btw),
            "tasks": ("Scheduled tasks", self._tasks),
            "memory": ("See shared memory and undo individual changes", self._memory),
            "verbose": ("Show the agent's work live: on or off", self._verbose),
            "status": ("Agent, model, queue and quota", self._status),
            "usage": ("Subscription limits and reset times", self._usage),
            "context": ("Context used by this agent in this conversation", self._context),
            "skills": ("List the skills", self._skills),
            "mcp": ("List the MCP servers", self._mcp),
            "init": ("Introduce yourself to your assistant", self._init),
            "login": ("Sign an agent in", self._login),
            "doctor": ("Check the installation", self._doctor),
            "update": ("Update the agents and subpilot", self._update),
            "help": ("List the commands", self._help),
        }

    async def handle(self, message: Message) -> bool:
        """Run the command that the message holds. False when it is not a command."""
        match = re.match(r"/([A-Za-z0-9_-]+)(?:@\w+)?(?:\s+|$)", message.text)
        if match is None:
            return False
        name, arguments = match[1].lower().replace("-", "_"), message.text[match.end():].strip()
        backend = self._active()
        if name in self._own:
            await self._own[name][1](message, arguments)
        elif command := next((c for c in self._forwarded(backend) if _menu_name(c) == name), None):
            await self._forward(message, backend, command, arguments)
        elif skill := next((s.name for s in self._workspace.skills() if _menu_name(s.name) == name), None):
            await self._use_skill(message, backend, skill, arguments)
        elif name == "start":
            await self._help(message, "")
        else:
            await self._say(message, f"/{name} is not available: the agents are only configured through subpilot. "
                                     "/help lists what works.")
        return True

    # ── the menu shown by Telegram ──

    async def refresh_menu(self) -> None:
        """Publish the commands when they changed: another agent, a new skill."""
        backend = self._engine.backends[self._state.active_backend]
        entries = {name: text for name, (text, _) in self._own.items()}
        for command in self._forwarded(backend):
            entries.setdefault(_menu_name(command), _FORWARDED_HELP[command])
        for skill in self._workspace.skills():
            entries.setdefault(_menu_name(skill.name), skill.description or "Skill")
        menu = [(name, text[:100]) for name, text in entries.items() if re.fullmatch(r"[a-z0-9_]{1,32}", name)]
        if menu[:_MENU_LIMIT] != self._menu:
            self._menu = menu[:_MENU_LIMIT]
            await self._telegram.set_commands(self._menu)

    def _forwarded(self, backend: Backend) -> tuple[str, ...]:
        return backend.forwarded if backend.expands_commands else tuple(prompts.PLAIN_COMMANDS)

    # ── work for the agent ──

    async def _forward(self, message: Message, backend: Backend, command: str, arguments: str) -> None:
        if backend.expands_commands:
            message.text, message.as_is = f"/{command} {arguments}".strip(), True
        else:
            message.text = f"{prompts.PLAIN_COMMANDS[command]} {arguments}".strip()
        await self._engine.submit([message])

    async def _use_skill(self, message: Message, backend: Backend, skill: str, arguments: str) -> None:
        # A command goes without context: when the agent lacks some, ask for the skill in words instead.
        if backend.expands_commands and not self._engine.misses_context(message.topic) and not message.files:
            message.text, message.as_is = f"/{skill} {arguments}".strip(), True
        else:
            message.text = prompts.USE_SKILL.format(name=skill, arguments=arguments).strip()
        await self._engine.submit([message])

    async def _init(self, message: Message, arguments: str) -> None:
        message.text = f"{prompts.INIT.format(workspace=self._paths.workspace)}\n\n{arguments}".strip()
        await self._engine.submit([message])

    async def _btw(self, message: Message, arguments: str) -> None:
        if not arguments:
            await self._say(message, "Usage: /btw <question>")
            return
        message.text = arguments
        message.conversation_id = self._state.topic(message.topic).current.id
        self._engine.spawn(self._engine.side_question(message))

    async def _retry(self, message: Message, arguments: str) -> None:
        last = self._state.topic(message.topic).current.last_messages
        if last:
            await self._engine.submit(list(last))
        else:
            await self._say(message, "There is nothing to run again.")

    async def _stop(self, message: Message, arguments: str) -> None:
        await self._say(message, await self._engine.stop())

    async def _undo(self, message: Message, arguments: str) -> None:
        messages = await self._engine.undo(message.topic)
        if messages is None:
            await self._say(message, "There is nothing to undo here.")
            return
        try:
            await self._telegram.delete([*messages, *message.ids])
        except Refused:
            await self._say(message, "↩️ The agent forgot the last exchange. Telegram keeps the messages: a bot "
                                     "can only delete those of the last 48 hours.")

    # ── conversations ──

    async def _new(self, message: Message, arguments: str) -> None:
        self._start_conversation(message.topic)
        if arguments or message.files or message.voices:
            message.text = arguments
            await self._engine.submit([message])
        else:
            await self._say(message, "🆕 New conversation.")

    def _start_conversation(self, topic: int) -> None:
        self._state.topic(topic).start_conversation()
        self._review.wake.set()
        self._state.save()

    async def _conv(self, message: Message, arguments: str) -> None:
        topic = self._state.topic(message.topic)

        def resume(index: int) -> Button:
            conversation = topic.past[index]

            async def choose() -> Card:
                if conversation in topic.past:
                    topic.resume(conversation)
                    self._review.wake.set()
                    self._state.save()
                return Card(f"↩️ Back to: {conversation.title}")
            started = datetime.fromtimestamp(conversation.started, self._config.tz)
            return Button(f"{started:%d %b %H:%M} · {conversation.title}"[:60], choose)

        if topic.past:
            await self._card(message, Card(f"Now: {topic.current.title or 'a new conversation'}\nGo back to:",
                                           [[resume(index)] for index in range(len(topic.past))]))
        else:
            await self._say(message, "There is no earlier conversation here.")

    # ── settings ──

    async def _backend(self, message: Message, arguments: str) -> None:
        async def switch(name: str) -> Card:
            self._engine.switch_backend(name)
            await self.refresh_menu()
            backend = self._engine.backends[name]
            return Card(f"{backend.mark} {backend.label} answers from now on.")

        names = {name: backend.label for name, backend in self._engine.installed.items()}
        await self._choose(message, arguments, f"Agent: {self._active().label}", names, switch)

    async def _model(self, message: Message, arguments: str) -> None:
        backend = self._active()

        def current() -> str:
            model = self._state.model_for(backend.name)
            return f"{backend.label}'s model: {backend.model_name(model) if model else 'its default'}"

        async def set_model(name: str) -> Card:
            if name == "default":
                self._state.models.pop(backend.name, None)
            else:
                self._state.models[backend.name] = name
            self._state.save()
            return Card(current())

        async def offer() -> None:
            known = await backend.models()
            title = current()
            choices = backend.model_choices(known or backend.last_models or backend.suggestions)
            if not known and (backend.last_models or backend.suggestions):
                title += "\nLast known models." if backend.last_models else "\nSuggestions (availability may vary)."
            if len(choices) > _MODEL_BUTTONS or not known:
                title += "\n/model <name> sets any other one."
            names = {"default": "default", **dict(list(choices.items())[:_MODEL_BUTTONS])}
            await self._choose(message, "", title, names, set_model)

        if not arguments:
            self._engine.spawn(offer())  # the CLI may be slow to answer: the next messages do not wait for it
            return
        known = arguments == "default" or await backend.knows_model(arguments)
        card = await set_model(arguments) if known else Card(f"{backend.label} has no model {arguments}.")
        await self._say(message, card.text)

    async def _effort(self, message: Message, arguments: str) -> None:
        async def set_effort(level: str) -> Card:
            self._state.effort_choice = None if level == "default" else level
            self._state.save()
            return Card(f"Effort for every agent: {self._state.effort or 'their default'}")

        title = f"Effort for every agent: {self._state.effort or 'their default'}"
        await self._choose(message, arguments, title, {name: name for name in ("default", *EFFORTS)}, set_effort)

    async def _verbose(self, message: Message, arguments: str) -> None:
        if arguments not in ("", "on", "off"):
            await self._say(message, "Usage: /verbose on|off")
            return
        self._state.verbose_choice = arguments == "on" if arguments else not self._state.verbose
        self._state.save()
        await self._say(message, f"Live view {'on' if self._state.verbose else 'off'}.")

    async def _choose(self, message: Message, argument: str, title: str, names: dict[str, str],
                      choose: Callable[[str], Awaitable[Card]]) -> None:
        """Apply the argument, or offer the choices as buttons."""
        if argument:
            card = await choose(argument) if argument in names else Card(f"Choose one of: {', '.join(names)}")
            await self._say(message, card.text)
            return

        def button(name: str, label: str) -> Button:
            async def press() -> Card:
                return await choose(name)
            return Button(label, press)

        buttons = [button(name, label) for name, label in names.items()]
        await self._card(message, Card(title, [buttons[index:index + 2] for index in range(0, len(buttons), 2)]))

    # ── information ──

    async def _tasks(self, message: Message, arguments: str) -> None:
        await self._card(message, self._task_runs.list_card())

    async def _memory(self, message: Message, arguments: str) -> None:
        await self._card(message, self._review.card())

    async def _usage(self, message: Message, arguments: str) -> None:
        async def refresh() -> Card:
            sections = await asyncio.gather(*(quota(agent, self._state.usage.get(name))
                                              for name, agent in self._engine.installed.items()))
            title = f"📊 **Usage** · % used · {datetime.now(self._config.tz):%H:%M %Z}"
            return Card("\n\n".join([title, *sections]), [[Button("↻ Refresh", refresh)]])

        async def show() -> None:
            await self._card(message, await refresh())

        self._engine.spawn(show())

    async def _context(self, message: Message, arguments: str) -> None:
        agent = self._active()
        topic = self._state.topic(message.topic)
        conversation = topic.current
        session = conversation.sessions.get(agent.name)
        title = f"🧩 **Context** · {agent.label}"
        if not session:
            await self._say(message, f"{title}\nNo session in this conversation yet.")
            return
        identifier = session.id

        def changed() -> bool:
            return (self._active() is not agent or topic.current is not conversation
                    or conversation.sessions.get(agent.name) is not session or session.id != identifier)

        async def new() -> Card:
            if changed():
                return Card("Session changed. Send /context again.")
            self._start_conversation(message.topic)
            return Card("🆕 New conversation.")

        async def compact() -> Card:
            if changed():
                return Card("Session changed. Send /context again.")
            if self._state.pending:
                return Card("Chat busy. Send /compact when the current turn ends.")
            await self._forward(Message(topic=message.topic), agent, "compact", "")
            return Card("Compaction requested.")

        async def show() -> None:
            try:
                live = await agent.context(identifier)
            except (OSError, ValueError, TypeError, AttributeError, KeyError):
                logging.getLogger(__name__).warning("Cannot read %s context", agent.name, exc_info=True)
                live = None
            if changed():
                await self._say(message, "Session changed. Send /context again.")
                return
            context = live or session.context
            model = agent.model_name(context.model or session.context.model or "default model")
            row = [Button("New conversation", new)]
            if "compact" in agent.forwarded:
                row.insert(0, Button("Compact", compact))
            await self._card(message, Card(f"{title} · {model}\n{context.describe()}", [row]))

        self._engine.spawn(show())

    async def _status(self, message: Message, arguments: str) -> None:
        backend = self._active()
        conversation = self._state.topic(message.topic).current
        session = conversation.sessions.get(backend.name)
        model = backend.model_name(self._state.model_for(backend.name) or "default model")
        engine, turn = self._engine, self._engine.current
        tasks = self._task_runs.scheduler.tasks
        lines = [
            f"{backend.mark} **{backend.label}** · {model} · effort {self._state.effort or 'default'}",
            f"Conversation: {conversation.title or 'new'}" + (f" (`{session.id}`)" if session else ""),
            f"Working: {duration(turn.seconds)}, {len(turn.actions)} actions" if turn else "Idle",
            f"Queue: {len(engine.queue)} · tasks: {len(tasks)}, {sum(task.next_run is None for task in tasks)} paused",
        ]

        async def show() -> None:
            usage = await quota(backend, self._state.usage.get(backend.name), compact=True)
            await self._say(message, "\n".join([*lines, *([f"Quota: {usage}"] if usage else [])]))

        self._engine.spawn(show())  # asking for the quota may be slow

    async def _skills(self, message: Message, arguments: str) -> None:
        lines = [f"/{_menu_name(skill.name)} {skill.description}".strip() for skill in self._workspace.skills()]
        await self._say(message, "\n".join(lines) or "No skill yet. Ask your assistant to make one from something you "
                                                     "do often.")

    async def _mcp(self, message: Message, arguments: str) -> None:
        lines = ["subpilot: built in, every agent"]
        for name, server in self._config.mcp_servers.items():
            lines.append(f"{name}: {', '.join(server.agents) if server.agents is not None else 'every agent'}")
        await self._say(message, "\n".join(lines))

    async def _login(self, message: Message, arguments: str) -> None:
        async def sign_in(name: str) -> Card:
            self._engine.spawn(self._logins.run(self._engine.backends[name], message.topic))
            return Card(f"🔑 {self._engine.backends[name].label}: one moment…")

        async def offer() -> None:
            agents = self._engine.installed
            problems = await asyncio.gather(*(backend.login_problem() for backend in agents.values()))
            ready = [f"{backend.label} (/login {name})"
                     for (name, backend), problem in zip(agents.items(), problems, strict=True) if not problem]
            names = {name: agents[name].label for name, problem in zip(agents, problems, strict=True) if problem}
            signed_in = f"Already signed in: {', '.join(ready)}" if ready else ""
            if names:
                await self._choose(message, "", f"Which agent signs in?\n{signed_in}".strip(), names, sign_in)
            else:
                await self._say(message, f"✅ {signed_in}")

        if arguments:
            names = {name: backend.label for name, backend in self._engine.installed.items()}
            await self._choose(message, arguments, "", names, sign_in)
        else:
            self._engine.spawn(offer())

    async def _doctor(self, message: Message, arguments: str) -> None:
        async def check() -> None:
            lines = await doctor.report(self._config, self._paths, self._engine.backends)
            await self._say(message, "\n".join(lines))
        self._engine.spawn(check())

    async def _update(self, message: Message, arguments: str) -> None:
        self._engine.spawn(self._updates.update_everything())

    async def _help(self, message: Message, arguments: str) -> None:
        backend = self._active()
        lines = [f"/{name} {text}" for name, (text, _) in self._own.items()]
        lines += ["", f"Done by {backend.label}:",
                  *(f"/{_menu_name(command)} {_FORWARDED_HELP[command]}" for command in self._forwarded(backend))]
        await self._say(message, "\n".join(lines) + "\n\n/skills lists the skills.")

    # ── helpers ──

    def _active(self) -> Backend:
        return self._engine.backends[self._state.active_backend]

    async def _say(self, message: Message, text: str) -> None:
        await self._telegram.send(message.topic, text, message.message_id)

    async def _card(self, message: Message, card: Card) -> None:
        await self._buttons.send(message.topic, card, message.message_id)


def _menu_name(name: str) -> str:
    """Telegram only takes lowercase letters, digits and underscores."""
    return re.sub(r"[^a-z0-9_]", "_", name.lower())[:32]
