"""What agents ask of the daemon: questions, messages and tasks, through the real MCP server."""

import asyncio
import json
import subprocess
import sys

import pytest

from subpilot import buttons
from subpilot.config import BACKENDS
from subpilot.telegram import TelegramError

from .conftest import Harness

AGENTS = pytest.mark.parametrize("agent", BACKENDS)


async def start_with(bot: Harness, agent: str, **settings: object) -> None:
    bot.configure(default_backend=agent, **settings)
    await bot.start()


@AGENTS
async def test_commands_run_without_any_prompt(bot: Harness, agent: str) -> None:
    await start_with(bot, agent)
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")
    bypass = {"claude": "bypassPermissions", "agy": "--dangerously-skip-permissions", "opencode": "--auto",
              "codex": "--dangerously-bypass-approvals-and-sandbox"}
    assert bypass[agent] in bot.calls()[0]["args"]


async def test_stop_withdraws_a_question(bot: Harness) -> None:
    await bot.start()
    bot.telegram.say('TOOL ask_user {"question": "Sure?", "options": ["Yes"]}')
    await bot.until(bot.telegram.labels)
    bot.telegram.say("/stop")
    await bot.shows("Withdrawn")
    assert bot.telegram.labels() == []


@AGENTS
async def test_ask_user(bot: Harness, agent: str) -> None:
    await start_with(bot, agent)
    bot.telegram.say('TOOL ask_user {"question": "Which colour?", "options": ["Red", "Blue"]}', topic=3)
    await bot.shows("❓ Which colour?", topic=3)
    bot.telegram.press("Blue")
    await bot.answers("Blue", topic=3)
    await bot.idle()
    bot.telegram.say('TOOL ask_user {"question": "Which size?"}', topic=3)
    await bot.shows("❓ Which size?")
    bot.telegram.say("the big one", topic=3)
    await bot.answers("the big one", topic=3)
    await bot.idle()
    assert len(bot.calls()) == 2  # the answer did not open a turn


async def test_ask_user_answered_with_a_file(bot: Harness) -> None:
    await start_with(bot, "codex")
    bot.telegram.say('TOOL ask_user {"question": "Which logo?"}')
    await bot.shows("❓ Which logo?")
    bot.telegram.say(photo=[bot.telegram.file(b"logo")])
    await bot.shows("The user answered with a voice message or a file")
    await bot.until(lambda: len(bot.calls()) == 2)
    assert "Files attached by the user" in bot.calls()[1]["prompt"]


async def test_unsent_question_does_not_take_text(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    await bot.start()

    async def offline(*args: object, **kwargs: object) -> None:
        raise TelegramError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(bot.daemon.buttons, "send", offline)
        with pytest.raises(TelegramError):
            await bot.daemon.questions.ask(0, "Invisible?", [])
    bot.telegram.say("hello")
    await bot.shows("ECHO hello")


async def test_two_open_questions_in_one_topic(bot: Harness) -> None:
    await bot.start()
    first = asyncio.create_task(bot.daemon.questions.ask(4, "Colour?", ["Blue"]))
    await bot.shows("Colour?")
    second = asyncio.create_task(bot.daemon.questions.ask(4, "Size?", ["Small"]))
    await bot.shows("Size?")
    bot.telegram.say("red", topic=4)
    bot.telegram.say("large", topic=4)
    async with asyncio.timeout(3):
        assert await asyncio.gather(first, second) == ["red", "large"]
    assert not bot.calls() and not bot.telegram.labels()


async def test_ask_user_without_answer(bot: Harness, monkeypatch: pytest.MonkeyPatch) -> None:
    await bot.start()
    monkeypatch.setattr(buttons, "LIFETIME_S", 0.3)
    bot.telegram.say('TOOL ask_user {"question": "Sure?", "options": ["Yes"]}')
    await bot.shows("No answer after 10 minutes. Take it as a no.")
    await bot.shows("You can still send it as a message")
    await bot.idle()
    bot.telegram.say("yes after all")
    await bot.shows("ECHO yes after all")
    assert bot.calls()[-1]["session"]


async def test_telegram_send(bot: Harness) -> None:
    await bot.start()
    (bot.paths.out / "a.txt").write_text("x")
    bot.telegram.say("TOOL telegram_send " + json.dumps({"text": "Half done", "file": str(bot.paths.out / "a.txt")}))
    await bot.shows("Sent.")
    await bot.shows("Half done")
    assert bot.telegram.sent("sendDocument")
    bot.telegram.say('TOOL telegram_send {"file": "/no/file"}')
    await bot.answers("/no/file does not exist")


@AGENTS
async def test_task_created_by_an_agent(bot: Harness, agent: str) -> None:
    await start_with(bot, agent)
    create = {"action": "create", "name": "News", "schedule": "0 8 * * *", "prompt": "SAY the news"}
    bot.telegram.say(f"TOOL task {json.dumps(create)}", topic=5)
    card = await bot.shows("New task: News", topic=5)
    assert "0 8 * * *" in card and "SAY the news" in card
    assert bot.telegram.labels() == ["Agent", "Delete", "OK"]
    bot.telegram.press("Agent")
    await bot.shows("Which agent runs")
    bot.telegram.press("Codex")
    await bot.shows("Agent: Codex")
    bot.telegram.press("OK")
    await bot.until(lambda: not bot.telegram.labels())
    task = bot.daemon.scheduler.tasks[-1]
    assert (task.name, task.backend, task.topic) == ("News", "codex", 5)


async def test_script_task_by_an_agent(bot: Harness) -> None:
    async def call(answer: str, **arguments: str) -> None:
        bot.telegram.say(f"TOOL task {json.dumps(arguments)}")
        await bot.shows(answer)
        await bot.idle()

    await bot.start()
    await call("New task: Disk", action="create", name="Disk", schedule="0 8 * * *", command="echo 91 %")
    assert bot.telegram.labels() == ["Delete", "OK"]
    task = bot.daemon.scheduler.tasks[-1]
    await call("command: echo 91 %", action="list")
    await call("Disk: started.", action="run", id=task.id)
    await bot.answers("91 %")
    await call("Task changed: Disk", action="update", id=task.id, schedule="0 9 * * *", prompt="SAY hi")
    assert (task.schedule, task.prompt, task.command) == ("0 9 * * *", "SAY hi", "")
    await call("either a prompt or a command", action="update", id=task.id, prompt="a", command="b")
    await call("is built in", action="update", id="updates", command="b")


async def test_task_actions_and_errors(bot: Harness) -> None:
    await bot.start()
    task = bot.daemon.scheduler.add("News", "0 8 * * *", "SAY hi")
    for arguments, answer in (
            ({"action": "list"}, "News (0 8 * * *)"), ({"action": "pause", "id": task.id}, "News: pause done"),
            ({"action": "resume", "id": task.id}, "News: resume done"), ({"action": "delete", "id": "nope"}, "no task 'nope'"),
            ({"action": "delete", "id": "review"}, "no task 'review'"), ({"action": "delete", "id": task.id}, "News: delete done"),
            ({"action": "delete", "id": "updates"}, "is built in"),
            ({"action": "create", "name": "x", "prompt": "y", "schedule": "99 * * * *"}, "out of range"),
            ({"action": "create", "name": "x", "prompt": "y", "schedule": "2020-01-01 10:00"}, "in the past")):
        bot.telegram.say(f"TOOL task {json.dumps(arguments)}")
        await bot.shows(answer)
        await bot.idle()
    assert [known.id for known in bot.daemon.scheduler.tasks] == ["updates"]


def test_mcp_server_protocol(tmp_path: object) -> None:
    requests = [{"id": 1, "method": "ping"}, {"id": 2, "method": "server/discover"}, {"method": "notifications/cancelled"},
                {"id": 3, "method": "tools/list"}]
    output = subprocess.run([sys.executable, "-I", "-m", "subpilot.mcp_server", "claude", str(tmp_path)], text=True,
                            input="not json\n" + "".join(json.dumps(request) + "\n" for request in requests),
                            capture_output=True, check=True).stdout
    parse_error, ping, unknown, tools = map(json.loads, output.splitlines())
    assert parse_error["error"]["code"] == -32700 and ping["result"] == {} and unknown["error"]["code"] == -32601
    assert [tool["name"] for tool in tools["result"]["tools"]] == ["task", "telegram_send", "ask_user"]
