"""Draws a binder document as a page, with the quoted words marked.

The documents use a small part of Markdown: headings, paragraphs, lists, tables, bold and
italics. Every character of the text keeps its place in the file, so a quote can be marked
where it stands, across paragraphs and list items. Anything that looks like HTML is escaped.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from itertools import groupby

from markupsafe import Markup, escape

_ITEM = re.compile(r"(?:[-*]|\d+\.) +")


def draw(text: str, quotes: Iterable[str] = ()) -> Markup:
    return Markup(_Page(text, [span for quote in quotes if (span := find(quote, text))]).html())


def find(quote: str, text: str) -> tuple[int, int] | None:
    """Where the quote stands. Case, spacing and character encoding may differ, as in `binder.answer`."""
    words, places = _folded(text)
    wanted, _ = _folded(quote)
    wanted = wanted.strip()
    at = words.find(wanted) if wanted else -1
    return None if at < 0 else (places[at], places[at + len(wanted) - 1] + 1)


def _folded(text: str) -> tuple[str, list[int]]:
    letters: list[str] = []
    places: list[int] = []
    for place, char in enumerate(text):
        for letter in unicodedata.normalize("NFKC", char).casefold():
            if letter.isspace():
                if letters and letters[-1] == " ":
                    continue
                letter = " "
            letters.append(letter)
            places.append(place)
    return "".join(letters), places


class _Page:
    def __init__(self, text: str, marked: list[tuple[int, int]]) -> None:
        self.text, self.marked, self.first_mark = text, marked, True

    def html(self) -> str:
        lines, at = [], 0
        for line in self.text.split("\n"):
            lines.append((at, line))
            at += len(line) + 1
        out: list[str] = []
        for kind, group in groupby(lines, key=lambda line: self._kind(line[1])):
            group = list(group)
            if kind == "heading":
                for at, line in group:
                    level = len(line) - len(line.lstrip("#"))
                    out.append(f"<h{level + 1}>{self._inline(at + level + 1, line[level + 1:])}</h{level + 1}>")
            elif kind in ("ul", "ol"):
                items = "".join(
                    f"<li>{self._inline(at + skip, line[skip:])}</li>"
                    for at, line in group for skip in [_ITEM.match(line).end()]
                )
                out.append(f"<{kind}>{items}</{kind}>")
            elif kind == "table":
                out.append(self._table(group))
            elif kind == "text":
                out.append("<p>" + "<br>".join(self._inline(at, line) for at, line in group) + "</p>")
        return "\n".join(out)

    @staticmethod
    def _kind(line: str) -> str:
        if not line.strip():
            return ""
        if re.match(r"#{1,4} ", line):
            return "heading"
        if line.startswith("|"):
            return "table"
        if _ITEM.match(line):
            return "ol" if line[0].isdigit() else "ul"
        return "text"

    def _table(self, group: list[tuple[int, str]]) -> str:
        rows = []
        for number, (at, line) in enumerate(group):
            if number == 1 and not line.strip("|-: "):
                continue
            tag, cells = "td" if number else "th", []
            for cell in re.finditer(r"(?<=\|)[^|]+(?=\|)", line):
                inner = cell.group()
                start = at + cell.start() + len(inner) - len(inner.lstrip())
                cells.append(f"<{tag}>{self._inline(start, inner.strip())}</{tag}>")
            rows.append("<tr>" + "".join(cells) + "</tr>")
        return ('<div class="scroll" tabindex="0" role="region" aria-label="Table"><table><thead>'
                + rows[0] + "</thead><tbody>" + "".join(rows[1:]) + "</tbody></table></div>")

    def _inline(self, at: int, text: str) -> str:
        """Bold, italics and marks as runs of equal characters, so that tags always nest."""
        style: list[tuple[str, tuple[bool, bool, bool]]] = []
        bold = italic = False
        i = 0
        while i < len(text):
            if text.startswith("**", i) and (bold or "**" in text[i + 2 :]):
                bold, i = not bold, i + 2
                continue
            if text[i] == "*" and (italic or "*" in text[i + 1 :]):
                italic, i = not italic, i + 1
                continue
            marked = any(start <= at + i < end for start, end in self.marked)
            style.append((text[i], (marked, bold, italic)))
            i += 1
        out = []
        for marked, stretch in groupby(style, key=lambda s: s[1][0]):
            inner = ""
            for (_, bold, italic), run in groupby(stretch, key=lambda s: s[1]):
                part = str(escape("".join(char for char, _ in run)))
                part = f"<em>{part}</em>" if italic else part
                inner += f"<strong>{part}</strong>" if bold else part
            if marked:
                inner = f"<mark{' id=\"quote\"' if self.first_mark else ''}>{inner}</mark>"
                self.first_mark = False
            out.append(inner)
        return "".join(out)
