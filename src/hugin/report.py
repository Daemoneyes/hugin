"""Worker result presentation: safe Markdown rendering, one-line summaries and the card result view.

Worker output is untrusted. The renderer HTML-escapes the whole source before parsing any Markdown, so the
only tags in its output are the ones it emits itself, and links are limited to web and mail URLs. SVG fences
are parsed as XML and re-serialized from an element and attribute allowlist, never passed through.
"""

from __future__ import annotations

import hashlib
import html
import re
import xml.etree.ElementTree as ET
from typing import Any

from hugin.models import Card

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
# Quote markers and callout tags are matched against already escaped text.
_QUOTE = re.compile(r"^ {0,3}&gt; ?")
_CALLOUT = re.compile(r"^\s*\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*$", re.IGNORECASE)
# Quotes nested deeper than this stay literal text, so hostile input cannot exhaust the recursion limit.
MAX_QUOTE_DEPTH = 16

_SVG_NS = "http://www.w3.org/2000/svg"
_XLINK_HREF = "{http://www.w3.org/1999/xlink}href"
_SVG_TAGS = frozenset(
    "svg g defs path rect circle ellipse line polyline polygon text tspan marker linearGradient stop clipPath".split()
)
# No "style", "class" or "filter": they reach dashboard CSS or external resources.
_SVG_ATTRS = frozenset(
    """id x y x1 y1 x2 y2 cx cy r rx ry dx dy width height d points transform viewBox preserveAspectRatio
    fill fill-opacity fill-rule stroke stroke-width stroke-linecap stroke-linejoin stroke-dasharray
    stroke-dashoffset stroke-opacity stroke-miterlimit opacity color vector-effect paint-order
    font-family font-size font-weight font-style letter-spacing text-anchor dominant-baseline alignment-baseline
    marker-start marker-mid marker-end markerWidth markerHeight markerUnits refX refY orient
    offset stop-color stop-opacity gradientUnits gradientTransform spreadMethod
    clip-path clip-rule clipPathUnits""".split()
)
_SVG_URL_REF = re.compile(r"""url\(\s*(["']?)#([\w.:-]+)\1\s*\)""")
_SVG_FRAGMENT = re.compile(r"#([\w.:-]+)")
# Hex digits of the source hash that scope the ids of one drawing.
SVG_ID_HASH_LENGTH = 8

# Review severities, most severe first.
SEVERITIES = ("Critical", "High", "Medium", "Low")
_SEVERITY = "|".join(SEVERITIES)
# "[High] title", "(High) title", "High: title" or "High — title"; never prose such as "High-Risk ...".
_SEVERITY_TITLE = re.compile(
    rf"^(?:\d+[.)]\s*)?(?:\*\*)?(?:\[({_SEVERITY})\]|\(({_SEVERITY})\)|({_SEVERITY})(?=\*{{0,2}}\s*(?:[:：|·—–]|-\s|$)))"
    r"[\s*:：|·—–-]*",
    re.IGNORECASE,
)
_SEVERITY_ITEM = re.compile(rf"^(?:[-*+]|\d+[.)])\s+(?=(?:\*\*)?\[(?:{_SEVERITY})\])", re.IGNORECASE)
_SEVERITY_FIELD = re.compile(
    rf"^\s*(?:[-*+]\s+)?\**severity\**\s*[:：][\s*`]*({_SEVERITY})\b", re.IGNORECASE
)
_NO_FINDINGS = re.compile(r"no actionable findings", re.IGNORECASE)
_RCA_HEADINGS = {
    "root_cause": re.compile(r"root[\s-]*cause|根因", re.IGNORECASE),
    "evidence": re.compile(r"\bevidence\b|证据", re.IGNORECASE),
}

_OVNFS_FILE = re.compile(r"^[A-Z]\t(.+)\t\+(\d+) -(\d+)$")
_OVNFS_TOTAL = re.compile(r"^(\d+) paths? changed, \+(\d+) -(\d+)$")
_GIT_FILE = re.compile(r"^\s*(.+?)\s+\|\s+(?:(Bin\b.*)|(\d+)(?:\s+(\+*)(-*))?)$")
_GIT_TOTAL = re.compile(
    r"^\s*(\d+) files? changed(?:, (\d+) insertions?\(\+\))?(?:, (\d+) deletions?\(-\))?$"
)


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
        or any(p.match(line) for p in (_FENCE, _HEADING, _RULE, _LIST_ITEM, _QUOTE))
        or _starts_table(lines, at)
    )


def _fence_end(lines: list[str], at: int, marker: str) -> int:
    """Index of the line closing the fence opened at `at`, or len(lines) when it is never closed."""
    for end in range(at + 1, len(lines)):
        closer = lines[end].strip()
        if closer.startswith(marker) and not closer.strip(marker[0]):
            return end
    return len(lines)


def _svg_value(value: str, scope: str) -> str | None:
    """`value` with local url() references scoped, or None when it could reach outside the drawing."""
    # CSS escapes could spell url() past the check below.
    if "\\" in value or "javascript:" in value.lower():
        return None
    if "url(" not in value.lower():
        return value
    ref = _SVG_URL_REF.fullmatch(value.strip())
    return f"url(#{scope}{ref[2]})" if ref else None


def _svg_open_tag(element: ET.Element, tag: str, scope: str) -> str:
    out = [f"<{tag}"]
    for name, value in element.attrib.items():
        safe: str | None = None
        if name in ("href", _XLINK_HREF):
            ref = _SVG_FRAGMENT.fullmatch(value.strip())
            name, safe = "href", f"#{scope}{ref[1]}" if ref else None
        elif name == "id":
            safe = scope + value
        elif name in _SVG_ATTRS:
            safe = _svg_value(value, scope)
        if safe is not None:
            out.append(f' {name}="{html.escape(safe)}"')
    out.append(">")
    return "".join(out)


def _svg_tag(element: ET.Element) -> str | None:
    """Local name of an allowed SVG element, or None."""
    tag = element.tag.removeprefix(f"{{{_SVG_NS}}}")
    return tag if tag in _SVG_TAGS else None


def _sanitize_svg(source: str) -> str | None:
    """Rebuild an SVG drawing from the allowlist, or None when `source` is not a parseable one.

    Disallowed elements are dropped with their content. Ids are prefixed so that a drawing can neither
    shadow dashboard elements nor borrow the gradients and markers of another drawing.
    """
    # Entity declarations allow expansion attacks and a drawing never needs a document type.
    if "<!DOCTYPE" in source or "<!ENTITY" in source:
        return None
    try:
        root = ET.fromstring(source.strip())
    except (ET.ParseError, ValueError):
        return None
    if _svg_tag(root) != "svg":
        return None
    scope = f"svg-{hashlib.sha256(source.encode()).hexdigest()[:SVG_ID_HASH_LENGTH]}-"
    out: list[str] = []
    # An explicit stack keeps deeply nested drawings away from the recursion limit.
    pending: list[ET.Element | str] = [root]
    while pending:
        node = pending.pop()
        if isinstance(node, str):
            out.append(node)
            continue
        tag = _svg_tag(node)
        if tag is None:
            continue
        out.append(_svg_open_tag(node, tag, scope))
        out.append(html.escape(node.text or ""))
        pending.append(f"</{tag}>")
        for child in reversed(node):
            pending.append(html.escape(child.tail or ""))
            pending.append(child)
    return "".join(out)


def _code_block(lines: list[str], at: int, fence: re.Match[str]) -> tuple[str, int]:
    end = _fence_end(lines, at, fence[2])
    indent = len(fence[1])
    body = "\n".join(line[min(indent, len(line) - len(line.lstrip())) :] for line in lines[at + 1 : end])
    info = lines[at][fence.end() :].split()
    language = info[0] if info else ""
    kind = language.lower()
    if kind == "mermaid":
        return f'<div class="mermaid-block" data-mermaid>{body}</div>', end + 1
    if kind == "svg" and (drawing := _sanitize_svg(html.unescape(body))) is not None:
        return f'<div class="svg-block">{drawing}</div>', end + 1
    attr = f' class="lang-{language}"' if language else ""
    return f"<pre><code{attr}>{body}</code></pre>", end + 1


def _quote(lines: list[str], at: int, depth: int) -> tuple[str, int]:
    inner: list[str] = []
    while at < len(lines) and (marker := _QUOTE.match(lines[at])):
        inner.append(lines[at][marker.end() :])
        at += 1
    if callout := _CALLOUT.match(inner[0]):
        kind = callout[1].lower()
        title = f'<div class="callout-title">{kind.title()}</div>'
        return f'<div class="callout callout-{kind}">{title}{_blocks(inner[1:], depth + 1)}</div>', at
    return f"<blockquote>{_blocks(inner, depth + 1)}</blockquote>", at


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


def _blocks(lines: list[str], depth: int = 0) -> str:
    """Render escaped source lines; `depth` counts the enclosing quotes."""
    out: list[str] = []
    at = 0
    while at < len(lines):
        line = lines[at]
        if not line.strip():
            at += 1
        elif fence := _FENCE.match(line):
            block, at = _code_block(lines, at, fence)
            out.append(block)
        elif depth < MAX_QUOTE_DEPTH and _QUOTE.match(line):
            block, at = _quote(lines, at, depth)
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


def render_markdown(source: str) -> str:
    """Render the Markdown subset used by worker reports into HTML that is safe to inject."""
    return _blocks(html.escape(source.replace("\x00", ""), quote=True).splitlines())


def _outline(lines: list[str]) -> list[tuple[int, int, str]]:
    """(line index, level, title) of every heading outside code fences.

    A top-level `[Severity]` list item counts as a heading below all `#` levels.
    """
    found: list[tuple[int, int, str]] = []
    at = 0
    while at < len(lines):
        line = lines[at]
        if fence := _FENCE.match(line):
            at = _fence_end(lines, at, fence[2])
        elif heading := _HEADING.match(line):
            found.append((at, len(heading[1]), _HEADING_CLOSER.sub("", heading[2]).strip()))
        elif item := _SEVERITY_ITEM.match(line):
            found.append((at, 7, line[item.end() :].strip()))
        at += 1
    return found


def _section_end(outline: list[tuple[int, int, str]], index: int, total: int) -> int:
    level = outline[index][1]
    return next((at for at, other, _ in outline[index + 1 :] if other <= level), total)


def review_findings(source: str) -> dict[str, Any]:
    """Findings of a review report; `clean` means the reviewer stated there are none."""
    lines = source.splitlines()
    outline = _outline(lines)
    findings: list[dict[str, str]] = []
    for index, (at, _level, title) in enumerate(outline):
        end = _section_end(outline, index, len(lines))
        if match := _SEVERITY_TITLE.match(title):
            severity = next(group for group in match.groups() if group)
            title = title[match.end() :]
        else:
            # A `Severity:` field belongs to the nearest heading above it.
            own_end = outline[index + 1][0] if index + 1 < len(outline) else len(lines)
            field = next((m for line in lines[at + 1 : own_end] if (m := _SEVERITY_FIELD.match(line))), None)
            if field is None:
                continue
            severity = field[1]
        findings.append(
            {
                "severity": severity.capitalize(),
                "title": title.replace("**", "").replace("`", "").strip(),
                "html": render_markdown("\n".join(lines[at + 1 : end])),
            }
        )
    return {"findings": findings, "clean": not findings and bool(_NO_FINDINGS.search(source))}


def rca_highlights(source: str) -> dict[str, str]:
    """Rendered root-cause and evidence sections of an RCA report, for the headings it has."""
    lines = source.splitlines()
    outline = _outline(lines)
    found: dict[str, str] = {}
    for key, pattern in _RCA_HEADINGS.items():
        matches = [i for i, (_, _, title) in enumerate(outline) if pattern.search(title)]
        if not matches:
            continue
        # A level-1 heading is the document title, which may name the root cause itself.
        index = next((i for i in matches if outline[i][1] > 1), matches[0])
        body = lines[outline[index][0] + 1 : _section_end(outline, index, len(lines))]
        found[key] = render_markdown("\n".join(body))
    return found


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
            if plain and not _CALLOUT.match(plain):
                return plain
            at += 1
    return ""


def diff_footprint(diff_stat: str) -> dict[str, Any]:
    """Per-file line counts from `git diff --stat` or `ovnfs diff --stat` output.

    Totals come from the summary line when there is one. git scales the graph of large changes, so its
    per-file split is apportioned from the graph and may be off by rounding.
    """
    files: list[dict[str, Any]] = []
    totals: tuple[int, int, int] | None = None
    for line in diff_stat.splitlines():
        if ovnfs := _OVNFS_FILE.match(line):
            files.append({"path": ovnfs[1], "add": int(ovnfs[2]), "del": int(ovnfs[3])})
        elif total := _OVNFS_TOTAL.match(line) or _GIT_TOTAL.match(line):
            totals = (int(total[1]), int(total[2] or 0), int(total[3] or 0))
        elif git := _GIT_FILE.match(line):
            changed = 0 if git[2] else int(git[3])
            plus, minus = len(git[4] or ""), len(git[5] or "")
            add = round(changed * plus / (plus + minus)) if plus + minus else 0
            files.append({"path": git[1], "add": add, "del": changed - add if plus + minus else 0})
    files_changed, total_add, total_del = totals or (
        len(files),
        sum(f["add"] for f in files),
        sum(f["del"] for f in files),
    )
    return {
        "diff_stat": diff_stat,
        "diff_files": files,
        "files_changed": files_changed,
        "total_add": total_add,
        "total_del": total_del,
    }


def result_view(card: Card) -> dict[str, Any] | None:
    """Structured outcome of the latest worker turn, or None when the card has none yet."""
    decisions = [d.to_dict() for d in card.decisions]
    if card.is_failed_run:
        return {
            "failed": True,
            "exit_code": card.last_exit_code or None,
            "commit_sha": "",
            "test_cmd": "",
            "summary": summary_line(card.last_stderr_tail),
            "decisions": decisions,
            "decision_ack_required": card.decision_ack_required,
            **diff_footprint(card.last_diff_stat),
        }
    ev = card.evidence
    if ev is None:
        if not card.last_output_path and not decisions:
            return None
        return {
            "failed": False,
            "exit_code": None,
            "commit_sha": "",
            "test_cmd": "",
            "summary": "",
            "decisions": decisions,
            "decision_ack_required": card.decision_ack_required,
            **diff_footprint(""),
        }
    return {
        "failed": False,
        "exit_code": ev.exit_code,
        "commit_sha": ev.commit_sha,
        "test_cmd": ev.test_cmd,
        "summary": summary_line(ev.summary),
        "decisions": decisions,
        "decision_ack_required": card.decision_ack_required,
        **diff_footprint(ev.diff_stat),
    }
