"""Markdown as agents write it, turned into the HTML of plain or rich Telegram messages, and split to their size."""

import html
import re
from collections.abc import Callable
from itertools import zip_longest

MESSAGE_CHARS = 3800  # Telegram's limit is 4096 once the entities are parsed

_FENCE = re.compile(r"^\s*(```+|~~~+)\s*([\w+#.-]*)")
_TABLE_ROW = re.compile(r"^\s*\|.*\|\s*$")
_TABLE_RULE = re.compile(r"^\s*\|(?:\s*:?-+:?\s*\|)+\s*$")
_HEADING = re.compile(r"\s*(#{1,6})\s+(.+?)\s*#*$")
_RULE = re.compile(r"\s*([-*_])(\s*\1){2,}\s*")
_DETAILS = re.compile(r"\s*(</?details>)?\s*(?:<summary>(.*?)</summary>)?\s*")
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


def needs_rich(text: str) -> bool:
    """A plain message would lose its layout, or be cut in several pieces."""
    lines = re.sub(r"^\s*```.*?^\s*```", "", text, flags=re.S | re.M).split("\n")
    return len(text) > MESSAGE_CHARS or any(
        _TABLE_RULE.match(line) or _HEADING.fullmatch(line) or line.strip().startswith("<details>") for line in lines)


def to_rich_html(text: str) -> str:
    """The HTML of sendRichMessage, where line ends do not count: tables, headings and <details> blocks are real."""
    blocks: list[str] = []
    paragraph: list[str] = []
    lines = text.replace("\x00", "").split("\n")
    index = 0

    def flush() -> None:
        if paragraph:
            blocks.append(f"<p>{_rich_lines(paragraph)}</p>")
            paragraph.clear()

    while index < len(lines):
        line, end = lines[index], index + 1
        if fence := _FENCE.match(line):
            flush()
            close = _closing_fence(lines, index, fence[1])
            blocks.append(_code_block("\n".join(lines[index + 1:close]), fence[2]))
            end = close + 1
        elif _TABLE_ROW.match(line) and end < len(lines) and _TABLE_RULE.match(lines[end]):
            flush()
            while end < len(lines) and _TABLE_ROW.match(lines[end]):
                end += 1
            blocks.append(_table(lines[index:end]))
        elif line.startswith(">"):
            flush()
            while end < len(lines) and lines[end].startswith(">"):
                end += 1
            quoted = [quote[1:].removeprefix(" ") for quote in lines[index:end]]
            blocks.append(f"<blockquote>{_rich_lines(quoted)}</blockquote>")
        elif heading := _HEADING.fullmatch(line):
            flush()
            level = len(heading[1])
            blocks.append(f"<h{level}>{_inline(heading[2])}</h{level}>")
        elif not line.strip():
            flush()
        elif _RULE.fullmatch(line):
            flush()
            blocks.append("<hr/>")
        elif details := _DETAILS.fullmatch(line):
            flush()
            blocks.append((details[1] or "") + (f"<summary>{_inline(details[2])}</summary>" if details[2] else ""))
        else:
            paragraph.append(line)
        index = end
    flush()
    return "".join(blocks)


def _rich_lines(lines: list[str]) -> str:
    shown = _inline("\n".join(map(_line, lines)))
    return re.sub(r"^ +", lambda m: "&nbsp;" * len(m[0]), shown, flags=re.M).replace("\n", "<br>")


def _table(lines: list[str]) -> str:
    def cells(line: str) -> list[str]:
        return [cell.strip().replace("\\|", "|") for cell in re.split(r"(?<!\\)\|", line.strip()[1:-1])]

    def row(line: str, tag: str) -> str:
        shown = (f'<{tag} align="{align}">{_inline(cell)}</{tag}>'
                 for cell, align in zip_longest(cells(line)[:len(aligns)], aligns, fillvalue=""))
        return f"<tr>{''.join(shown)}</tr>"

    aligns = ["center" if rule[0] == rule[-1] == ":" else "right" if rule[-1] == ":" else "left"
              for rule in cells(lines[1])]
    return f"<table bordered>{row(lines[0], 'th')}{''.join(row(line, 'td') for line in lines[2:])}</table>"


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
    if heading := _HEADING.match(line):
        return f"**{heading[2].replace('**', '')}**"
    if _RULE.fullmatch(line):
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
