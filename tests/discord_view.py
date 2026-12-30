"""
What a reader sees, for the tests of the Slack -> Discord conversion (phase 38).

shown(): Discord's inline markdown, using the rules of simple-markdown (the parser Discord's
markdown is built on), tried at each position in this order: escape, inline code, **strong**,
__underline__, _em_ (only around words: \\b on both sides, read from the current position as
simple-markdown does) and *em*, ~~strike~~, ||spoiler||, then plain text up to the next
punctuation. Enough for alert text; not a full Discord renderer.
It reproduces the bug seen on 30 Dec: "prompt_version ... overall _(V1)_" shows as
"promptversion ... overall (V1)_".

shown_slack(): Slack's view: `code` keeps its text, *bold* / _italic_ / ~strike~ lose their
markers when the markers are not inside a word and not doubled (**x** is shown as written).
"""
import re

_RULES = [
    re.compile(r"\\([^0-9A-Za-z\s])"),
    re.compile(r"(`+)([\s\S]*?[^`])\1(?!`)"),
    re.compile(r"\*\*([\s\S]+?)\*\*(?!\*)"),
    re.compile(r"__([\s\S]+?)__(?!_)"),
    re.compile(r"\b_((?:__|\\[\s\S]|[^\\_])+?)_\b"),
    re.compile(r"\*(?=\S)((?:\*\*|\\[\s\S]|\s+(?:\\[\s\S]|[^\s*\\]|\*\*)|[^\s*\\])+?)\*(?!\*)"),
    re.compile(r"~~([\s\S]+?)~~"),
    re.compile(r"\|\|([\s\S]+?)\|\|"),
]
_TEXT = re.compile(r"[\s\S]+?(?=[^0-9A-Za-z\s\u00c0-\uffff]|\n\n| {2,}\n|\w+:\S|$)")
_URL = re.compile(r"https?://[^\s<]+[^<.,:;\"')\]\s]")


def shown(text):
    out, i = [], 0
    while i < len(text):
        rest = text[i:]
        m = _URL.match(rest)
        if m:
            out.append(m.group(0)); i += m.end(); continue
        for n, rule in enumerate(_RULES):
            m = rule.match(rest)
            if m:
                if n == 0:
                    out.append(m.group(1))
                elif n == 1:
                    out.append(m.group(2))
                else:
                    out.append(shown(m.group(1)))
                i += m.end()
                break
        else:
            m = _TEXT.match(rest)
            out.append(m.group(0)); i += m.end()
    return "".join(out)


def shown_slack(text):
    parts = re.split(r"(```[\s\S]*?```|`[^`\n]+`)", text)
    out = []
    for n, part in enumerate(parts):
        if n % 2:
            out.append(part.strip("`"))
            continue
        before = None
        while before != part:
            before = part
            for m in map(re.escape, "*_~"):
                part = re.sub(rf"(?<![\w{m}]){m}(?![\s{m}])(.+?)(?<![\s{m}]){m}(?![\w{m}])", r"\1", part)
        out.append(part)
    return "".join(out)
