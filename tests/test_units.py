"""Pure parts: configuration, cron, Markdown, setup and the service file."""

import curses
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from subpilot import cli, cron, setup, uninstall
from subpilot.config import ConfigError, load, load_env, require_telegram
from subpilot.daemon import AlreadyRunning, Lock
from subpilot.markdown import needs_rich, split, to_html, to_rich_html
from subpilot.paths import Paths
from subpilot.telegram import Telegram

PARIS = ZoneInfo("Europe/Paris")


@pytest.mark.parametrize("command", ["setup", "run"])
def test_root_refused_before_startup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str) -> None:
    monkeypatch.setattr("os.geteuid", lambda: 0)
    with pytest.raises(SystemExit, match="normal user, not root"):
        cli._run(command, Paths(tmp_path))
    assert not list(tmp_path.iterdir())


def write(tmp_path: Path, config: str, env: str = "") -> Paths:
    paths = Paths(tmp_path)
    paths.config.write_text(config)
    paths.env.write_text(env)
    return paths


def test_the_example_lists_the_default_settings(tmp_path: Path) -> None:
    example = (Path(__file__).parent.parent / "config.example.yaml").read_text()
    assert load(write(tmp_path, example)) == load(write(tmp_path, ""))


def test_an_empty_config_works(tmp_path: Path) -> None:
    config = load(write(tmp_path, "# nothing\n"))
    assert config.enabled_backends == ["claude", "agy", "opencode", "codex"]


@pytest.mark.parametrize(("text", "message"), [
    ("nonsense: 1", "unknown key nonsense"), ("voice: {loud: yes}", "unknown key voice.loud"),
    ("backends: {gpt: {}}", "unknown agent 'gpt'"), ("default_backend: gpt", "unknown agent 'gpt'"),
    ("backends: {claude: {enabled: false}}", "claude is disabled"), ("verbose: maybe", "verbose: expected bool"),
    ("effort: huge", "effort: expected one of"), ("timezone: Mars/Base", "unknown time zone"),
    ("voice: {replies: loud}", "voice.replies: expected one of off, mirror, always"), ("a: [", "not valid YAML"),
    ("mcp_servers: {x: {}}", "set either command or url"), ("mcp_servers: {subpilot: {url: x}}", "reserved"),
    ("mcp_servers: {x: {url: 'https://x/${KEY}'}}", "${KEY} is not set in .env"),
    ("webhook: {routes: {x: {backend: gpt}}}", "webhook.routes.x.backend"),
    ("updates: {schedule: daily}", "updates.schedule"),
    ("fallback: {agent: codex}", "fallback"), ("fallback: {agent: bogus, model: x}", "fallback.agent"),
    ("fallback: {agent: agy, model: ''}", "fallback"),
    ("webhook: {enabled: true}", "WEBHOOK_SECRET"), ("- a", "expected a mapping")])
def test_config_errors(tmp_path: Path, text: str, message: str) -> None:
    with pytest.raises(ConfigError) as raised:
        load(write(tmp_path, text))
    assert message in str(raised.value)


def test_config_values(tmp_path: Path) -> None:
    config = load(write(tmp_path, "voice: {replies: off}\nmcp_servers: {x: {url: 'https://x', headers: {A: 'Bearer ${K}'}}}",
                        "K='secret'\n# comment\nexport B=2\n"))
    assert config.mcp_servers["x"].headers == {"A": "Bearer secret"} and config.voice.replies == "off"
    with pytest.raises(ConfigError, match="TELEGRAM_BOT_TOKEN"):
        require_telegram(config)


def local(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=PARIS)


@pytest.mark.parametrize(("expression", "after", "expected"), [
    ("0 8 * * *", "2026-06-01 07:00", "2026-06-01 08:00"), ("0 8 * * *", "2026-06-01 08:00", "2026-06-02 08:00"),
    ("*/15 9-10 * * mon-fri", "2026-06-05 10:45", "2026-06-08 09:00"), ("0 0 29 2 *", "2026-03-01 00:00", "2028-02-29 00:00"),
    ("0 9 13 * 5", "2026-06-06 00:00", "2026-06-12 09:00"), ("0 20 * * 0", "2026-12-17 12:00", "2026-12-20 20:00"),
    ("0 9 * * fri-sun", "2026-06-06 10:00", "2026-06-07 09:00"), ("@daily", "2026-06-01 07:00", "2026-06-02 00:00"),
    # 29 March 2026: 02:00 to 03:00 does not exist. 25 October: 02:00 to 03:00 happens twice.
    ("30 2 * * *", "2026-03-28 12:00", "2026-03-29 03:30"), ("0 8 * * *", "2026-03-28 08:00", "2026-03-29 08:00"),
    ("30 2 * * *", "2026-10-24 12:00", "2026-10-25 02:30")])
def test_cron(expression: str, after: str, expected: str) -> None:
    assert cron.parse(expression).next_after(local(after), PARIS) == local(expected).astimezone(UTC)


def test_cron_runs_once_or_every_hour_when_the_clock_goes_back() -> None:
    first = datetime(2026, 10, 25, 0, 30, tzinfo=UTC)  # 02:30 summer time
    daily = cron.parse("30 2 * * *").next_after(first, PARIS)
    assert daily.astimezone(PARIS).day == 26
    assert cron.parse("30 * * * *").next_after(first, PARIS) == datetime(2026, 10, 25, 1, 30, tzinfo=UTC)


@pytest.mark.parametrize("expression", ["", "* * * *", "60 * * * *", "a * * * *", "*/0 * * * *", "5-1 * * * *"])
def test_cron_errors(expression: str) -> None:
    with pytest.raises(ValueError, match=r"cron expression|range|cannot read"):
        cron.parse(expression)


def test_cron_that_never_comes() -> None:
    with pytest.raises(ValueError, match="never runs"):
        cron.parse("0 0 31 2 *").next_after(local("2026-01-01 00:00"), PARIS)


@pytest.mark.parametrize(("text", "html"), [
    ("**a** *b* __c__ _d_ ~~e~~ `f<g`", "<b>a</b> <i>b</i> <b>c</b> <i>d</i> <s>e</s> <code>f&lt;g</code>"),
    ("# Title", "<b>Title</b>"), ("- a\n  - b", "• a\n  • b"), ("a < b & c", "a &lt; b &amp; c"),
    ("snake_case_name 2*3*4", "snake_case_name 2*3*4"), ("> quoted\nnot", "<blockquote>quoted</blockquote>\nnot"),
    ("[a_b_](https://x.y/a_b_c)", '<a href="https://x.y/a_b_c">a_b_</a>'), ("[main.py](file:///a/main.py)", "main.py"),
    ("```py\nx = '<b>'\n```", "<pre><code class=\"language-py\">x = '&lt;b&gt;'</code></pre>"),
    ("| a | b |\n|---|---|", "<pre><code>| a | b |\n|---|---|</code></pre>"), ("**[x](https://y)**", '<b><a href="https://y">x</a></b>')])
def test_markdown(text: str, html: str) -> None:
    assert to_html(text) == html


@pytest.mark.parametrize(("text", "html"), [
    ("# A **b**\n\none\n  - two\n\n---", "<h1>A <b>b</b></h1><p>one<br>&nbsp;&nbsp;• two</p><hr/>"),
    ("| a | b |\n|:-:|---|\n| `x` \\| y |\n| 1 | 2 | 3 |", '<table bordered><tr><th align="center">a</th><th align="left">b</th></tr>'
     '<tr><td align="center"><code>x</code> | y</td><td align="left"></td></tr>'
     '<tr><td align="center">1</td><td align="left">2</td></tr></table>'),
    ("<details>\n<summary>More & more</summary>\n\n> q\n> r\n</details>",
     "<details><summary>More &amp; more</summary><blockquote>q<br>r</blockquote></details>"),
    ("```sh\n# a\n\n$x < 1\n```\n$5 <b>", '<pre><code class="language-sh"># a\n\n$x &lt; 1</code></pre><p>$5 &lt;b&gt;</p>')])
def test_rich_markdown(text: str, html: str) -> None:
    assert to_rich_html(text) == html


@pytest.mark.parametrize(("text", "rich"), [
    ("**bold**\n- list", False), ("```sh\n# comment\n```", False), ("a | b", False), ("intro\n## Title", True),
    ("| a |\n|---|", True), ("<details><summary>s</summary>", True), ("x" * 4000, True)])
def test_only_what_needs_it_is_rich(text: str, rich: bool) -> None:
    assert needs_rich(text) is rich


def test_split_keeps_code_blocks_whole() -> None:
    text = "intro\n```py\n" + "\n".join(f"line {number}" for number in range(100)) + "\n```\nend"
    pieces = split(text, 300)
    assert all(len(piece) <= 300 and piece.count("```") % 2 == 0 for piece in pieces)
    assert all(f"line {number}" in "\n".join(pieces).splitlines() for number in range(100))
    assert "".join(split("x" * 1000, 300)) == "x" * 1000


async def test_setup_writes_private_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                          capsys: pytest.CaptureFixture[str]) -> None:
    answers = iter(["123456:TEST-token", "4242"])

    async def call(self: Telegram, method: str, **params: object) -> dict[str, object]:
        return {"username": "test_bot", "message_id": 1}

    monkeypatch.setattr("builtins.input", lambda _: next(answers))
    monkeypatch.setattr("sys.stdin.isatty", lambda: False)
    monkeypatch.setattr(Telegram, "call", call)
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = Paths(tmp_path / "home")
    assert await setup.setup(paths) == 0
    assert "@test_bot" in capsys.readouterr().out
    assert load_env(paths.env) == {"TELEGRAM_BOT_TOKEN": "123456:TEST-token", "TELEGRAM_ALLOWED_USER_ID": "4242"}
    assert paths.env.stat().st_mode & 0o777 == 0o600
    assert (paths.workspace / ".claude/skills").resolve() == (paths.workspace / ".agents/skills").resolve() == paths.skills
    assert not (paths.workspace / "CLAUDE.md").exists()


async def test_setup_asks_nothing_when_the_environment_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def call(self: Telegram, method: str, **params: object) -> dict[str, object]:
        return {"username": "test_bot", "message_id": 1}

    monkeypatch.setattr(Telegram, "call", call)
    monkeypatch.setenv("PATH", "")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "4242")
    codex = tmp_path / ".local/bin/codex"
    codex.parent.mkdir(parents=True)
    codex.write_text("#!/bin/sh\necho 'test 1.0'\n")
    codex.chmod(0o700)
    assert await setup.setup(Paths(tmp_path / "home")) == 0
    assert load(Paths(tmp_path / "home")).default_backend == "codex"
    assert load_env(tmp_path / "home/.env")["TELEGRAM_ALLOWED_USER_ID"] == "4242"


async def test_setup_installs_agents_and_asks_which_one_answers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    async def call(self: Telegram, method: str, **params: object) -> dict[str, object]:
        return {"username": "test_bot", "message_id": 1}

    def add(name: str, script: str) -> None:
        file = tmp_path / ".local/bin" / name
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(f"#!/bin/sh\n{script}\n")
        file.chmod(0o700)

    def install(command: list[str], **options: object) -> subprocess.CompletedProcess[bytes]:
        installed.append(command[-1])
        add("codex", "echo 'codex 1.0'")
        return subprocess.CompletedProcess(command, 0)

    installed: list[str] = []
    questions: list[str] = []
    answers = iter(["codex claude unknown", "codex codex", "", "nothing", "claude"])
    monkeypatch.setattr("builtins.input", lambda question: (questions.append(question), next(answers))[1])
    monkeypatch.setattr("sys.stdin.isatty", lambda: True)
    monkeypatch.setenv("TERM", "dumb")
    monkeypatch.setattr(subprocess, "run", install)
    monkeypatch.setattr(Telegram, "call", call)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "123456:TEST-token")
    monkeypatch.setenv("TELEGRAM_ALLOWED_USER_ID", "4242")
    add("claude", "echo '2.0 {}'")  # not signed in
    assert await setup.setup(Paths(tmp_path / "home")) == 0
    assert len(installed) == 1 and "https://chatgpt.com/codex/install.sh" in installed[0]
    assert "agy, opencode, codex" in questions[0] and questions[-1].endswith("claude, codex [codex]: ")
    assert load(Paths(tmp_path / "home")).default_backend == "claude"


def test_setup_keyboard_selection(monkeypatch: pytest.MonkeyPatch) -> None:
    class Screen:
        keys = iter([32, curses.KEY_DOWN, 32, curses.KEY_UP, 32, 10, curses.KEY_UP, 10, 10])

        def getmaxyx(self) -> tuple[int, int]:
            return 24, 80

        def erase(self) -> None:
            pass

        def addnstr(self, *args: object) -> None:
            pass

        def getch(self) -> int:
            return next(self.keys)

    monkeypatch.setattr("sys.stdout.isatty", lambda: True)
    monkeypatch.setenv("TERM", "xterm")
    monkeypatch.setattr(curses, "wrapper", lambda draw: draw(Screen()))
    options = {"agy": "Antigravity", "codex": "Codex"}
    assert setup.choose("Install", options) == ["codex"]
    assert setup.choose("Default", options, "codex") == ["agy"]
    assert setup.choose("Install", options) == []


@pytest.mark.parametrize(("answers", "left"), [
    (["1"], {".env", "workspace", "mine.txt"}), (["2", "yes"], {"mine.txt"}),
    (["2", "no"], {".env", "workspace", "mine.txt", "app"}), ([""], {".env", "workspace", "mine.txt", "app"})])
def test_uninstall(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answers: list[str], left: set[str]) -> None:
    commands: list[str] = []
    replies = iter(answers)
    monkeypatch.setattr("builtins.input", lambda _: next(replies))
    monkeypatch.setattr(subprocess, "run", lambda command, **_: commands.append(" ".join(command)))
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    paths = Paths(tmp_path / "home")
    command, unit = tmp_path / ".local/bin/subpilot", tmp_path / "config/systemd/user/subpilot.service"
    for directory in (paths.workspace, paths.home / "app/bin", command.parent, unit.parent):
        directory.mkdir(parents=True)
    for file in (paths.env, paths.home / "mine.txt", paths.home / "app/bin/subpilot"):
        file.touch()
    unit.write_text(f'Environment="SUBPILOT_HOME={paths.home}"')
    command.symlink_to(paths.home / "app/bin/subpilot")
    removed = "app" not in left
    assert uninstall.uninstall(paths) == (0 if removed else 1)
    assert {path.name for path in paths.home.iterdir()} == left
    assert command.is_symlink() is unit.exists() is not removed
    assert any("disable --now subpilot.service" in line for line in commands) is removed


def test_uninstall_leaves_another_installation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    unit = tmp_path / "systemd/user/subpilot.service"
    unit.parent.mkdir(parents=True)
    unit.write_text(f'Environment="SUBPILOT_HOME={tmp_path}/other"')
    monkeypatch.setattr("builtins.input", lambda _: "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    paths = Paths(tmp_path / "home")
    assert uninstall.uninstall(paths) == 1
    paths.workspace.mkdir(parents=True)
    assert uninstall.uninstall(paths) == 0 and unit.exists()


def test_uninstall_refuses_while_the_daemon_runs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    paths = Paths(tmp_path / "home")
    paths.workspace.mkdir(parents=True)
    monkeypatch.setattr("builtins.input", lambda _: "1")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    with Lock(paths.lock), pytest.raises(AlreadyRunning):
        uninstall.uninstall(paths)
    assert paths.workspace.is_dir()


def test_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    commands: list[str] = []

    def succeeds(command: list[str]) -> bool:
        commands.append(" ".join(command))
        return command[0] != "loginctl"

    monkeypatch.setattr(setup, "_succeeds", succeeds)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("PATH", "/a/bin:/b%c")
    assert setup.service(Paths(tmp_path / "home")) == 1
    unit = (tmp_path / "systemd/user/subpilot.service").read_text()
    assert 'Environment="PATH=/a/bin:/b%%c"' in unit and "-m subpilot run" in unit
    assert "systemctl --user enable subpilot.service" in commands
    assert "run it yourself: loginctl enable-linger" in capsys.readouterr().err
