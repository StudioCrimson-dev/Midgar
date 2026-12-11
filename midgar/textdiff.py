"""Line + word diffs of chapter text, shown like a unified diff on GitHub.

Lines that changed are paired up where they still resemble each other, and the
words that changed inside them are highlighted. Long unchanged stretches are
folded into a "N unchanged lines" bar. No GTK here, so it can be tested headlessly.
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from difflib import SequenceMatcher

CONTEXT = 3                 # unchanged lines shown around each change
PAIR_SIMILARITY = 0.35      # below this, a changed line is shown as wholly removed + added
_TOKEN = re.compile(r"\s+|[\w'’-]+|[^\w\s]")
_WORD = re.compile(r"[\w'’-]+")

Part = tuple[str, bool]     # (text, changed)


@dataclass
class Line:
    kind: str               # "ctx", "del" or "add"
    old_no: int | None
    new_no: int | None
    parts: list[Part]


@dataclass
class Gap:
    count: int              # unchanged lines folded away


@dataclass
class Diff:
    rows: list[Line | Gap] = field(default_factory=list)
    words_added: int = 0
    words_removed: int = 0
    lines_added: int = 0
    lines_removed: int = 0

    @property
    def identical(self) -> bool:
        return not (self.lines_added or self.lines_removed)


def _words(text: str) -> int:
    return len(_WORD.findall(text))


def _lines(text: str) -> list[str]:
    return text.split("\n") if text else []


def _merge(parts: list[Part]) -> list[Part]:
    """Join neighbours with the same flag; spaces between two changes count as changed,
    so "the old brown" → "the new red" highlights "new red", not "new" and "red"."""
    flagged = list(parts)
    for i in range(1, len(flagged) - 1):
        text, changed = flagged[i]
        if not changed and not text.strip() and flagged[i - 1][1] and flagged[i + 1][1]:
            flagged[i] = (text, True)
    trimmed: list[Part] = []        # spaces at the edges of a change stay unhighlighted
    for text, changed in flagged:
        core = text.strip() if changed else text
        if changed and core:
            lead, trail = text[: len(text) - len(text.lstrip())], text[len(text.rstrip()):]
            trimmed += [(lead, False), (core, True), (trail, False)]
        else:
            trimmed.append((text, changed))
    out: list[Part] = []
    for text, changed in trimmed:
        if out and out[-1][1] == changed:
            out[-1] = (out[-1][0] + text, changed)
        elif text:
            out.append((text, changed))
    return out


def word_diff(old: str, new: str) -> tuple[list[Part], list[Part]]:
    """The two lines split into unchanged and changed runs."""
    a, b = _TOKEN.findall(old), _TOKEN.findall(new)
    old_parts: list[Part] = []
    new_parts: list[Part] = []
    for op, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            old_parts.append(("".join(a[i1:i2]), False))
            new_parts.append(("".join(b[j1:j2]), False))
        else:
            if i2 > i1:
                old_parts.append(("".join(a[i1:i2]), True))
            if j2 > j1:
                new_parts.append(("".join(b[j1:j2]), True))
    return _merge(old_parts), _merge(new_parts)


def _similar(a: str, b: str) -> bool:
    if not a.strip() or not b.strip():
        return False
    sm = SequenceMatcher(None, _TOKEN.findall(a), _TOKEN.findall(b), autojunk=False)
    return sm.quick_ratio() >= PAIR_SIMILARITY and sm.ratio() >= PAIR_SIMILARITY


def diff(old: str, new: str, context: int = CONTEXT) -> Diff:
    """Compare ``old`` with ``new`` (Markdown source)."""
    a, b = _lines(old), _lines(new)
    out = Diff()
    ops = SequenceMatcher(None, a, b, autojunk=False).get_opcodes()
    for n, (op, i1, i2, j1, j2) in enumerate(ops):
        if op == "equal":
            span = i2 - i1
            first, last = n == 0, n == len(ops) - 1
            head = 0 if first else context
            tail = 0 if last else context
            if head + tail >= span or len(ops) == 1:
                head, tail = (span, 0) if len(ops) > 1 else (0, 0)
            for k in range(head):
                out.rows.append(Line("ctx", i1 + k + 1, j1 + k + 1, [(a[i1 + k], False)]))
            hidden = span - head - tail
            if hidden:
                out.rows.append(Gap(hidden))
            for k in range(span - tail, span):
                out.rows.append(Line("ctx", i1 + k + 1, j1 + k + 1, [(a[i1 + k], False)]))
            continue
        dels, adds = a[i1:i2], b[j1:j2]
        del_rows = [Line("del", i1 + k + 1, None, [(t, False)]) for k, t in enumerate(dels)]
        add_rows = [Line("add", None, j1 + k + 1, [(t, False)]) for k, t in enumerate(adds)]
        paired_d: set[int] = set()
        paired_a: set[int] = set()
        for k in range(min(len(dels), len(adds))):
            if _similar(dels[k], adds[k]):
                del_rows[k].parts, add_rows[k].parts = word_diff(dels[k], adds[k])
                paired_d.add(k)
                paired_a.add(k)
                out.words_removed += sum(_words(t) for t, c in del_rows[k].parts if c)
                out.words_added += sum(_words(t) for t, c in add_rows[k].parts if c)
        for k, row in enumerate(del_rows):
            if k not in paired_d:
                out.words_removed += _words(dels[k])
        for k, row in enumerate(add_rows):
            if k not in paired_a:
                out.words_added += _words(adds[k])
        out.rows += del_rows + add_rows
        out.lines_removed += len(dels)
        out.lines_added += len(adds)
    return out


# ── HTML ──────────────────────────────────────────────────────
def _esc(s: str) -> str:
    return html.escape(s, quote=True)


def _plural(n: int, word: str) -> str:
    return f"{n:,} {word}{'' if n == 1 else 's'}"


def to_html(d: Diff, old_label: str, new_label: str, title_change: tuple[str, str] | None = None) -> str:
    """A self-contained fragment (styled by the reader's diff CSS)."""
    head = ['<div class="diff-head">',
            f'<span class="diff-labels">{_esc(old_label)} <span class="arrow">→</span> {_esc(new_label)}</span>',
            '<span class="diff-stats">']
    if d.identical and not title_change:
        head.append('<span class="same">No changes</span>')
    else:
        head.append(f'<span class="plus">+{_plural(d.words_added, "word")}</span>')
        head.append(f'<span class="minus">−{_plural(d.words_removed, "word")}</span>')
    head.append("</span></div>")
    if title_change:
        head.append(f'<p class="diff-title">Title: <del>{_esc(title_change[0])}</del> '
                    f'<span class="arrow">→</span> <ins>{_esc(title_change[1])}</ins></p>')
    if d.identical:
        msg = "The text is the same." if title_change else "The two versions are the same."
        return "".join(head) + f'<p class="empty">{msg}</p>'

    # explicit column widths: with table-layout: fixed the first row (maybe a fold bar) would set them
    rows = ['<table class="diff"><colgroup><col class="ln"><col class="ln"><col class="sign"><col></colgroup>']
    for r in d.rows:
        if isinstance(r, Gap):
            rows.append(f'<tr class="gap"><td colspan="4">⋯ {_plural(r.count, "unchanged line")}</td></tr>')
            continue
        tag = {"del": "del", "add": "ins"}.get(r.kind)
        body = "".join(f"<{tag}>{_esc(t)}</{tag}>" if changed and tag else _esc(t) for t, changed in r.parts)
        sign = {"del": "−", "add": "+"}.get(r.kind, "")
        rows.append(f'<tr class="{r.kind}"><td class="ln">{r.old_no or ""}</td><td class="ln">{r.new_no or ""}</td>'
                    f'<td class="sign">{sign}</td><td class="code">{body or "&nbsp;"}</td></tr>')
    rows.append("</table>")
    return "".join(head) + "".join(rows)
