"""Render the user guides in docs/ as HTML for the in-app Help page.

A small Markdown subset is enough for our own guides (no extra package on the Pi):
headings, paragraphs, bullet / numbered lists, tables, fenced code, quotes,
**bold**, `code` and [links](url). All text is HTML-escaped.
"""
import os
import re

from markupsafe import Markup, escape

DOCS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs")
GUIDES = {"en": "USER_GUIDE.md", "th": "USER_GUIDE.th.md"}

_INLINE = re.compile(r"`([^`]+)`|\*\*(.+?)\*\*|\[([^\]]+)\]\(([^)\s]+)\)")
_TABLE_SEP = re.compile(r"^\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?$")
_LANG_LINK = re.compile(r"^\[[^\]]+\]\(USER_GUIDE[^)]*\.md\)$")


def _inline(text):
    out, pos = [], 0
    for m in _INLINE.finditer(text):
        out.append(str(escape(text[pos:m.start()])))
        code, bold, label, url = m.groups()
        if code is not None:
            out.append(f"<code>{escape(code)}</code>")
        elif bold is not None:
            out.append(f"<strong>{_inline(bold)}</strong>")
        elif url.startswith(("http://", "https://", "/", "#")):
            out.append(f'<a href="{escape(url)}">{_inline(label)}</a>')
        else:
            out.append(_inline(label))   # links to repo files mean nothing inside the app
        pos = m.end()
    out.append(str(escape(text[pos:])))
    return "".join(out)


def _cells(line):
    return [c.strip() for c in line.strip().strip("|").split("|")]


def _slug(text, used):
    base = re.sub(r"[^\w฀-๿]+", "-", text.lower()).strip("-") or "section"
    slug, n = base, 2
    while slug in used:
        slug, n = f"{base}-{n}", n + 1
    used.add(slug)
    return slug


def render(md):
    """Return (title, toc, html): toc is [(anchor, heading)] of the ## sections."""
    lines = md.splitlines()
    html, toc, used, title = [], [], set(), ""
    i = 0
    while i < len(lines):
        line = lines[i]
        s = line.strip()
        if not s or _LANG_LINK.match(s):
            i += 1
        elif s.startswith("```"):
            j = i + 1
            while j < len(lines) and not lines[j].strip().startswith("```"):
                j += 1
            html.append(f'<pre class="code">{escape(chr(10).join(lines[i + 1:j]))}</pre>')
            i = j + 1
        elif m := re.match(r"^(#{1,4})\s+(.*)$", s):
            level, text = len(m.group(1)), m.group(2).strip()
            if level == 1 and not title:
                title = text
            else:
                anchor = _slug(text, used)
                if level == 2:
                    toc.append((anchor, text))
                html.append(f'<h{level} id="{anchor}">{_inline(text)}</h{level}>')
            i += 1
        elif s.startswith("|") and i + 1 < len(lines) and _TABLE_SEP.match(lines[i + 1].strip()):
            head = "".join(f"<th>{_inline(c)}</th>" for c in _cells(s))
            rows, i = [], i + 2
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in _cells(lines[i])) + "</tr>")
                i += 1
            html.append(f'<div class="table-wrap"><table><thead><tr>{head}</tr></thead>'
                        f'<tbody>{"".join(rows)}</tbody></table></div>')
        elif s.startswith(">"):
            quote = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                quote.append(lines[i].strip()[1:].strip())
                i += 1
            html.append(f"<blockquote><p>{_inline(' '.join(quote))}</p></blockquote>")
        elif re.match(r"^([-*]|\d+\.)\s+", s):
            tag = "ol" if s[0].isdigit() else "ul"
            items = []
            while i < len(lines):
                cur = lines[i]
                if m := re.match(r"^\s*([-*]|\d+\.)\s+(.*)$", cur):
                    items.append(m.group(2))
                elif cur.strip() and cur.startswith((" ", "\t")) and items:
                    items[-1] += " " + cur.strip()   # wrapped continuation line
                else:
                    break
                i += 1
            html.append(f"<{tag}>" + "".join(f"<li>{_inline(t)}</li>" for t in items) + f"</{tag}>")
        else:
            para = []
            while i < len(lines):
                cur = lines[i].strip()
                if not cur or cur.startswith(("#", "```", "|", ">")) or re.match(r"^([-*]|\d+\.)\s+", cur):
                    break
                para.append(cur)
                i += 1
            html.append(f"<p>{_inline(' '.join(para))}</p>")
    return title, toc, Markup("\n".join(html))


_cache = {}


def guide(lang):
    """The rendered guide for `lang` ('en' or 'th'); re-read when the file changes."""
    path = os.path.join(DOCS_DIR, GUIDES.get(lang, GUIDES["en"]))
    mtime = os.path.getmtime(path)
    hit = _cache.get(path)
    if not hit or hit[0] != mtime:
        with open(path, encoding="utf-8") as f:
            hit = _cache[path] = (mtime, render(f.read()))
    return hit[1]
