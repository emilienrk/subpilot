"""/login: runs a CLI's own login command and relays its link and its code through Telegram.

The credentials stay between the CLI and its provider: only the link and a one-time code go through the chat."""

import asyncio
import re

from .backends import Backend
from .buttons import Button, Buttons, Card
from .process import stop_group, wait_exit
from .questions import Questions
from .telegram import Telegram

_START_S = 60.0  # for the CLI to print its link
QUIET_S = 1.0  # without output: the CLI now waits for the user
_FINISH_S = 60.0  # for the CLI to check the code
_ANSI = re.compile(r"\x1b\][^\x07]*\x07|\x1b\[[0-9;?]*[A-Za-z]")
_LINK = re.compile(r"https://\S+")
_ONE_TIME_CODE = re.compile(r"\b[A-Z0-9]{4}-[A-Z0-9]{4,5}\b")


class Login:
    def __init__(self, telegram: Telegram, buttons: Buttons, questions: Questions) -> None:
        self._telegram = telegram
        self._buttons = buttons
        self._questions = questions
        self._running: set[str] = set()
        self._tasks: set[asyncio.Task[None]] = set()

    async def run(self, backend: Backend, topic: int, account: str | None = None) -> None:
        """Sign an agent in. Asks which account when the agent knows several and none is given."""
        label = f"{backend.mark} {backend.label}"
        if problem := await backend.version_problem():
            await self._telegram.send(topic, f"{label}: {problem}")
        elif backend.name in self._running:
            await self._telegram.send(topic, f"{label}: a login is already waiting for you.")
        elif account is None and len(backend.logins) > 1:
            await self._choose_account(backend, topic)
        else:
            self._running.add(backend.name)
            try:
                outcome = await self._sign_in(backend, topic, backend.logins[account or next(iter(backend.logins))])
            finally:
                self._running.discard(backend.name)
            await self._telegram.send(topic, f"{label}: {outcome}")

    async def _choose_account(self, backend: Backend, topic: int) -> None:
        def choice(account: str) -> Button:
            async def choose() -> Card:
                self._tasks.add(task := asyncio.create_task(self.run(backend, topic, account)))
                task.add_done_callback(self._tasks.discard)
                return Card(f"{backend.label}: {account}")
            return Button(account, choose)

        await self._buttons.send(topic, Card(f"Which account for {backend.label}?",
                                             [[choice(account)] for account in backend.logins]))

    async def _sign_in(self, backend: Backend, topic: int, arguments: tuple[str, ...]) -> str:
        """What happened, in one line."""
        process = await backend.start(*arguments)
        output = _Output(process)
        try:
            await output.wait_for_link()
            link = _LINK.search(output.text)
            if link is None:
                return f"❌ {output.tail or 'its login command gave no link'}"
            answer = await self._ask(backend, topic, process, link[0], output.text)
            if answer is None:
                return "login cancelled."
            if answer and process.stdin is not None:
                output.forget()
                process.stdin.write(f"{answer}\n".encode())
            if not await wait_exit(process, _FINISH_S):
                return f"❌ no answer from its login command. {output.tail}"
            problem = output.tail if process.returncode else await backend.login_problem()
            return f"❌ {problem or 'login failed'}" if process.returncode or problem else "✅ signed in."
        finally:
            await stop_group(process)
            await output.close()

    async def _ask(self, backend: Backend, topic: int, process: asyncio.subprocess.Process, link: str,
                   output: str) -> str | None:
        """Show the link. The code that the user sends back, "" when the CLI ended by itself, None to give up."""
        steps = [f"1. Open [this page]({link}) and sign in."]
        if code := _ONE_TIME_CODE.search(_LINK.sub("", output)):
            steps.append(f"2. Enter this code there: `{code[0]}`")
        elif backend.login_takes_code:
            steps.append("2. Send me the code that it gives you.")
        asking = asyncio.create_task(self._questions.wait(
            topic, f"🔑 {backend.mark} **{backend.label}**\n" + "\n".join(steps), ["Cancel"],
            accept_text=backend.login_takes_code, login=True, withdrawn="", expired="⌛ Too late: send /login again."))
        ended = asyncio.create_task(wait_exit(process, float("inf")))
        try:
            await asyncio.wait((asking, ended), return_when=asyncio.FIRST_COMPLETED)
            if not asking.done():
                return ""
            answer = asking.result()
            return None if answer == "Cancel" else answer
        finally:
            for task in (asking, ended):
                task.cancel()
            await asyncio.gather(asking, ended, return_exceptions=True)


class _Output:
    """What the CLI prints, read as it comes."""

    def __init__(self, process: asyncio.subprocess.Process) -> None:
        self._process = process
        self._raw = b""
        self._at = asyncio.get_running_loop().time()
        self._reader = asyncio.create_task(self._read())

    @property
    def text(self) -> str:
        return _ANSI.sub("", self._raw.decode(errors="replace"))

    @property
    def tail(self) -> str:
        """Its last words, without the decoration that opencode draws."""
        lines = [line.strip("│┌└■●◇ \t\r") for line in self.text.splitlines()]
        return " ".join([line for line in lines if line][-2:])[-300:]

    def forget(self) -> None:
        """Only what comes next matters."""
        self._raw = b""

    async def wait_for_link(self) -> None:
        """Until the link is there and the CLI is silent, or it ended, or it takes too long."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + _START_S
        while not self._reader.done() and loop.time() < deadline:
            if _LINK.search(self.text) and loop.time() - self._at > QUIET_S:
                return
            await asyncio.sleep(0.05)

    async def _read(self) -> None:
        assert self._process.stdout is not None
        while chunk := await self._process.stdout.read(65536):
            self._raw += chunk
            self._at = asyncio.get_running_loop().time()

    async def close(self) -> None:
        self._reader.cancel()
        await asyncio.gather(self._reader, return_exceptions=True)
