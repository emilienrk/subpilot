"""Markdown as agents write it, turned into the HTML subset that Telegram accepts, and split to its message size."""

import html
import re
from collections.abc import Callable

MESSAGE_CHARS = 3800  # Telegram's limit is 4096 once the entities are parsed

_FENCE = re.compile(r"^\s*(```+|~~~+)\s*([\w+#.-]*)")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_CODE = re.compile(r"(`+)(.+?)\1", re.S)
_LINK = re.compile(r"!?\[([^\]\n]+)\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
_SLOT = re.compile("\x00(\\d+)\x00")


def to_html(text: str) -> str:
    """Telegram HTML. Unsupported syntax stays readable as plain text."""
    blocks: list[str] = []
    paragraph: list[str] = []
    lines = text.replace("\x00", "").split("\n")
    index = 0

    def flush() -> None:
        if paragraph:
            blocks.append(_inline("\n".join(map(_line, paragraph))))
            paragraph.clear()

    while index < len(lines):
        fence = _FENCE.match(lines[index])
        if fence:
            flush()
            end = _closing_fence(lines, index, fence[1])
            blocks.append(_code_block("\n".join(lines[index + 1:end]), fence[2]))
            index = end + 1
        elif _TABLE_ROW.match(lines[index]):
            flush()
            end = index
            while end < len(lines) and _TABLE_ROW.match(lines[end]):
                end += 1
            blocks.append(_code_block("\n".join(lines[index:end]), ""))
            index = end
        elif lines[index].startswith(">"):
            flush()
            end = index
            while end < len(lines) and lines[end].startswith(">"):
                end += 1
            quoted = "\n".join(line[1:].removeprefix(" ") for line in lines[index:end])
            blocks.append(f"<blockquote>{_inline(quoted)}</blockquote>")
            index = end
        else:
            paragraph.append(lines[index])
            index += 1
    flush()
    return "\n".join(blocks)


def split(text: str, limit: int = MESSAGE_CHARS) -> list[str]:
    """Pieces of at most `limit` characters, cut at line ends when possible. A cut code block is closed and reopened."""
    width = limit - 100  # room for the code fences added below
    pieces, current, fence = [], "", ""
    for whole_line in text.split("\n"):
        for start in range(0, max(len(whole_line), 1), width):
            line = whole_line[start:start + width]
            if current and len(current) + len(line) + 10 > limit:
                pieces.append(_close(current, fence))
                current = fence
            current = f"{current}\n{line}" if current else line
        if match := _FENCE.match(whole_line):
            fence = "" if fence else match[0].strip()
    pieces.append(current)
    return [piece for piece in pieces if piece.strip()]


def _close(piece: str, fence: str) -> str:
    return f"{piece}\n```" if fence else piece


def _closing_fence(lines: list[str], start: int, fence: str) -> int:
    return next((index for index in range(start + 1, len(lines)) if lines[index].strip() == fence), len(lines))


def _code_block(code: str, language: str) -> str:
    opening = f'<pre><code class="language-{html.escape(language)}">' if language else "<pre><code>"
    return f"{opening}{html.escape(code, quote=False)}</code></pre>"


def _line(line: str) -> str:
    if heading := re.match(r"\s*#{1,6}\s+(.+?)\s*#*$", line):
        return f"**{heading[1].replace('**', '')}**"
    if re.fullmatch(r"\s*([-*_])(\s*\1){2,}\s*", line):
        return "———"
    return re.sub(r"^(\s*)[-*+]\s+", r"\1• ", line)


def _inline(text: str) -> str:
    """Emphasis, links and code spans. Finished tags wait in slots, so that later rules cannot touch them."""
    slots: list[str] = []

    def keep(markup: str) -> str:
        slots.append(markup)
        return f"\x00{len(slots) - 1}\x00"

    text = _CODE.sub(lambda m: keep(f"<code>{html.escape(m[2].strip(), quote=False)}</code>"), text)
    text = html.escape(text, quote=False)
    text = _LINK.sub(lambda m: _link(m[1], m[2], keep), text)
    text = re.sub(r"\*\*(?=\S)(.+?)(?<=\S)\*\*", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"(?<!\w)__(?=\S)(.+?)(?<=\S)__(?!\w)", r"<b>\1</b>", text, flags=re.S)
    text = re.sub(r"(?<![\w*])\*(?=[^\s*])([^*\n]+?)(?<=\S)\*(?![\w*])", r"<i>\1</i>", text)
    text = re.sub(r"(?<!\w)_(?=[^\s_])([^_\n]+?)(?<=\S)_(?!\w)", r"<i>\1</i>", text)
    text = re.sub(r"~~(?=\S)(.+?)(?<=\S)~~", r"<s>\1</s>", text)
    while _SLOT.search(text):
        text = _SLOT.sub(lambda m: slots[int(m[1])], text)
    return text


def _link(label: str, url: str, keep: Callable[[str], str]) -> str:
    if not re.match(r"(?:https?|tg|mailto):", url):
        return label  # a local path is a dead end on a phone
    target = url.replace('"', "%22")
    return keep(f'<a href="{target}">') + label + keep("</a>")
