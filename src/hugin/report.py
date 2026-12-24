"""Worker result presentation: safe Markdown rendering, one-line summaries and the card result view.

Worker output is untrusted. The renderer HTML-escapes the whole source before parsing any Markdown, so the
only tags in its output are the ones it emits itself, and links are limited to web and mail URLs.
"""

from __future__ import annotations

import html
import re
from typing import Any

from hugin.models import Card, CardStatus

# A backtick fence cannot have backticks after it: such a line is inline code.
_FENCE = re.compile(r"^(\s*)(`{3,}(?=[^`]*$)|~{3,})")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:\s+|$)(.*)$")
_HEADING_CLOSER = re.compile(r"(^|\s)#+\s*$")
_RULE = re.compile(r"^ {0,3}([-*_=])(?:\s*\1){2,}\s*$")
_LIST_ITEM = re.compile(r"^(\s*)([-*+]|\d+[.)])\s+(.*)$")
_TABLE_DIVIDER = re.compile(r"^\s*\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?\s*$")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")

_CODE_SPAN = re.compile(r"(`+)(.+?)\1")
_LINK = re.compile(r"\[([^\[\]]+)\]\(((?:https?://|mailto:)[^\s()]+)\)")
# Emphasis must open after whitespace or a bracket, so globs and snake_case names stay literal.
_BOLD = re.compile(r"(?<![^\s(\[{])(\*\*|__)(?=\S)(.+?)(?<=\S)\1(?!\w)")
_ITALIC = re.compile(r"(?<![^\s(\[{])([*_])(?=[^\s*_])(.+?)(?<=[^\s*_])\1(?!\w)")
# NUL never survives into the parsed source, so it safely marks spans that are already rendered.
_STASHED = re.compile("\x00(\\d+)\x00")


def _emphasis(text: str) -> str:
    return _ITALIC.sub(r"<em>\2</em>", _BOLD.sub(r"<strong>\2</strong>", text))


def _inline(text: str) -> str:
    """Render inline Markdown in already escaped text."""
    stash: list[str] = []

    def keep(rendered: str) -> str:
        stash.append(rendered)
        return f"\x00{len(stash) - 1}\x00"

    text = _CODE_SPAN.sub(lambda m: keep(f"<code>{m[2]}</code>"), text)
    text = _LINK.sub(
        lambda m: keep(f'<a href="{m[2]}" target="_blank" rel="noopener noreferrer">{_emphasis(m[1])}</a>'),
        text,
    )

    def restore(m: re.Match[str]) -> str:
        return _STASHED.sub(restore, stash[int(m[1])])

    return _STASHED.sub(restore, _emphasis(text))


def _cells(row: str) -> list[str]:
    row = row.strip().removeprefix("|")
    if row.endswith("|") and not row.endswith("\\|"):
        row = row[:-1]
    return [cell.strip().replace("\\|", "|") for cell in _CELL_SPLIT.split(row)]


def _starts_table(lines: list[str], at: int) -> bool:
    return (
        "|" in lines[at]
        and at + 1 < len(lines)
        and "|" in lines[at + 1]
        and _TABLE_DIVIDER.match(lines[at + 1]) is not None
    )


def _starts_block(lines: list[str], at: int) -> bool:
    line = lines[at]
    return (
        not line.strip()
        or any(p.match(line) for p in (_FENCE, _HEADING, _RULE, _LIST_ITEM))
        or _starts_table(lines, at)
    )


def _fence_end(lines: list[str], at: int, marker: str) -> int:
    """Index of the line closing the fence opened at `at`, or len(lines) when it is never closed."""
    for end in range(at + 1, len(lines)):
        closer = lines[end].strip()
        if closer.startswith(marker) and not closer.strip(marker[0]):
            return end
    return len(lines)


def _code_block(lines: list[str], at: int, fence: re.Match[str]) -> tuple[str, int]:
    end = _fence_end(lines, at, fence[2])
    indent = len(fence[1])
    body = "\n".join(line[min(indent, len(line) - len(line.lstrip())) :] for line in lines[at + 1 : end])
    return f"<pre><code>{body}</code></pre>", end + 1


def _table(lines: list[str], at: int) -> tuple[str, int]:
    header = _cells(lines[at])
    out = ["<table><thead><tr>", *(f"<th>{_inline(c)}</th>" for c in header), "</tr></thead><tbody>"]
    at += 2
    while at < len(lines) and lines[at].strip() and "|" in lines[at]:
        row = _cells(lines[at])[: len(header)]
        row += [""] * (len(header) - len(row))
        out += ["<tr>", *(f"<td>{_inline(c)}</td>" for c in row), "</tr>"]
        at += 1
    out.append("</tbody></table>")
    return "".join(out), at


def _list(lines: list[str], at: int) -> tuple[str, int]:
    out: list[str] = []
    open_lists: list[tuple[int, str]] = []  # (indent, tag), outermost first
    item: list[str] = []

    def flush() -> None:
        if item:
            out.append(_inline("\n".join(item)))
            item.clear()

    while at < len(lines):
        line = lines[at]
        found = _LIST_ITEM.match(line)
        if found and not _RULE.match(line):
            flush()
            indent, marker = len(found[1]), found[2]
            tag = "ol" if marker[0].isdigit() else "ul"
            while open_lists and indent < open_lists[-1][0]:
                out.append(f"</li></{open_lists.pop()[1]}>")
            if open_lists and indent == open_lists[-1][0] and tag != open_lists[-1][1]:
                out.append(f"</li></{open_lists.pop()[1]}>")
            if open_lists and indent == open_lists[-1][0]:
                out.append("</li><li>")
            else:
                start = int(marker[:-1]) if tag == "ol" else 1
                out.append(f'<{tag} start="{start}"><li>' if start != 1 else f"<{tag}><li>")
                open_lists.append((indent, tag))
            item.append(found[3])
        elif not line.strip():
            # A blank line ends the list unless another item follows it.
            ahead = next((n for n in range(at + 1, len(lines)) if lines[n].strip()), None)
            if ahead is None or not _LIST_ITEM.match(lines[ahead]):
                break
        elif line[0].isspace() and not _FENCE.match(line):
            item.append(line.strip())
        else:
            break
        at += 1
    flush()
    out.extend(f"</li></{tag}>" for _, tag in reversed(open_lists))
    return "".join(out), at


def render_markdown(source: str) -> str:
    """Render the Markdown subset used by worker reports into HTML that is safe to inject."""
    lines = html.escape(source.replace("\x00", ""), quote=True).splitlines()
    out: list[str] = []
    at = 0
    while at < len(lines):
        line = lines[at]
        if not line.strip():
            at += 1
        elif fence := _FENCE.match(line):
            block, at = _code_block(lines, at, fence)
            out.append(block)
        elif heading := _HEADING.match(line):
            level = len(heading[1])
            out.append(f"<h{level}>{_inline(_HEADING_CLOSER.sub('', heading[2]).strip())}</h{level}>")
            at += 1
        elif _RULE.match(line):
            out.append("<hr>")
            at += 1
        elif _starts_table(lines, at):
            block, at = _table(lines, at)
            out.append(block)
        elif _LIST_ITEM.match(line):
            block, at = _list(lines, at)
            out.append(block)
        else:
            end = at + 1
            while end < len(lines) and not _starts_block(lines, end):
                end += 1
            out.append(f"<p>{_inline(chr(10).join(x.strip() for x in lines[at:end]))}</p>")
            at = end
    return "\n".join(out)


def summary_line(text: str) -> str:
    """First line of prose in `text` as plain text, or "" when it only holds headings, rules or code."""
    lines = text.splitlines()
    at = 0
    while at < len(lines):
        line = lines[at]
        if fence := _FENCE.match(line):
            at = _fence_end(lines, at, fence[2]) + 1
        elif _starts_table(lines, at):
            at += 2
        elif not line.strip() or _HEADING.match(line) or _RULE.match(line):
            at += 1
        else:
            item = _LIST_ITEM.match(line)
            plain = (item[3] if item else line).strip().lstrip("> ")
            plain = _LINK.sub(r"\1", _CODE_SPAN.sub(r"\2", plain))
            plain = _ITALIC.sub(r"\2", _BOLD.sub(r"\2", plain)).strip()
            if plain:
                return plain
            at += 1
    return ""


def result_view(card: Card) -> dict[str, Any] | None:
    """Structured outcome of the latest worker turn, or None when the card has none yet."""
    if card.status == CardStatus.FAILED:
        # Evidence belongs to an earlier turn, so a failed attempt never borrows its gates. A run lost
        # without an exit status keeps whatever code preceded it, hence zero is not reported.
        return {
            "failed": True,
            "exit_code": card.last_exit_code or None,
            "commit_sha": "",
            "test_cmd": "",
            "summary": summary_line(card.last_stderr_tail),
            "diff_stat": card.last_diff_stat,
        }
    ev = card.evidence
    if ev is None:
        if not card.last_output_path:
            return None
        return {"failed": False, "exit_code": None, "commit_sha": "", "test_cmd": "", "summary": "", "diff_stat": ""}
    return {
        "failed": False,
        "exit_code": ev.exit_code,
        "commit_sha": ev.commit_sha,
        "test_cmd": ev.test_cmd,
        "summary": summary_line(ev.summary),
        "diff_stat": ev.diff_stat,
    }
