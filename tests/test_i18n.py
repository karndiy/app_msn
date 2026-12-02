import glob
import os
import re

import pytest

import app as appmod
from i18n import JS_KEYS, TH, translate

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PY_OR_JINJA = re.compile(r'''\b_\(\s*(?:'((?:[^'\\]|\\.)*)'|"((?:[^"\\]|\\.)*)")''')
JS = re.compile(r"""\bt\(\s*'((?:[^'\\]|\\.)*)'""")


def used_strings():
    found = set()
    files = glob.glob(os.path.join(ROOT, "templates", "*.html")) + [os.path.join(ROOT, "app.py")]
    for f in files:
        for m in PY_OR_JINJA.finditer(open(f, encoding="utf-8").read()):
            raw = m.group(1) if m.group(1) is not None else m.group(2)
            found.add(raw.replace("\\'", "'").replace('\\"', '"'))
        for m in JS.finditer(open(f, encoding="utf-8").read()):
            found.add(m.group(1))
    for m in JS.finditer(open(os.path.join(ROOT, "static", "app.js"), encoding="utf-8").read()):
        found.add(m.group(1))
    # labels translated through a variable: _(name), _(label), ...
    found |= set(appmod.LANGUAGES.values()) | set(appmod.THEMES.values()) | set(appmod.SOURCES.values())
    found |= set(appmod.CHIMES.values()) | {lbl for _v, lbl in appmod.SPEED_LEVELS} | set(appmod.WEEKDAYS)
    found |= set(appmod.ROLES.values())
    found |= set(appmod.CATEGORIES.values()) | set(appmod.LEVEL_LABELS.values())
    found |= {note for fields in appmod.MESSAGE_FIELDS.values() for _f, _r, note in fields}
    found |= {"Text", "Link", "Alert", "SMS", "Stop", "Speaks the text on the Pi.",
              "Downloads the MP3 (or plays the video / radio link) on the Pi.",
              "Alert sound, then the title and text are spoken; highlighted in History and shown as a pop-up in open browsers. critical also plays during quiet hours.",
              'Reads an incoming SMS aloud: "SMS from <name or number>: <text>". The sender is kept in History.',
              "Stops playback at once and clears the queue.",
              "Urgent alert", "Warning", "SMS from {who}", "New SMS"}
    found |= {"Women", "Men", "Man", "Woman", "Audio link", "Video link", "All"}
    return found


def test_every_string_has_thai():
    missing = sorted(s for s in used_strings() if s not in TH)
    assert not missing, f"Add Thai for: {missing}"


def test_js_keys_exist_and_placeholders_match():
    assert all(k in TH for k in JS_KEYS)
    for en, th in TH.items():
        assert set(re.findall(r"\{(\w+)\}", en)) == set(re.findall(r"\{(\w+)\}", th)), en


def test_translate():
    assert translate("Speak", "th") == "พูด"
    assert translate("Speak", "en") == "Speak"
    assert translate("Play {n}×", "th", n=2) == "เล่น 2 ครั้ง"


@pytest.mark.parametrize("path", ["/", "/history", "/keys", "/settings", "/phrases", "/schedule", "/help"])
def test_pages_in_thai(client, path):
    client.set_cookie("ui_lang", "th")
    html = client.get(path).get_data(as_text=True)
    assert 'lang="th"' in html and "แดชบอร์ด" in html


def test_lang_switch_cookie_and_accept_language(client):
    r = client.get("/lang/th?next=/history")
    assert r.status_code == 302 and r.headers["Location"].endswith("/history")
    assert "ui_lang=th" in r.headers["Set-Cookie"]
    assert client.get("/lang/xx").status_code == 404
    assert client.get("/lang/th?next=//evil.example").headers["Location"] == "/"


def test_browser_language_default(app):
    c = app.test_client()
    assert 'lang="th"' in c.get("/login", headers={"Accept-Language": "th-TH,th;q=0.9"}).get_data(as_text=True)
    assert 'lang="en"' in c.get("/login", headers={"Accept-Language": "en-US"}).get_data(as_text=True)


def test_errors_in_thai(client):
    client.set_cookie("ui_lang", "th")
    r = client.post("/speak", json={"text": "", "lang": "th"})
    assert r.get_json()["error"] == "กรุณาพิมพ์ข้อความ"
    r = client.post("/speak", json={"text": "x", "lang": "th", "repeat": 9})
    assert r.get_json()["error"] == "จำนวนครั้งต้องเป็นตัวเลข 1 ถึง 5"


def test_help_manual_follows_language(client):
    html = client.get("/help").get_data(as_text=True)
    assert "appmsn User Guide" in html and 'href="#dashboard"' in html
    client.set_cookie("ui_lang", "th")
    html = client.get("/help").get_data(as_text=True)
    assert "คู่มือการใช้งาน appmsn" in html
    # the manual language can be chosen separately from the interface language
    html = client.get("/help?doc=en").get_data(as_text=True)
    assert "appmsn User Guide" in html and 'lang="th"' in html
    assert "คู่มือการใช้งาน appmsn" in client.get("/help?doc=xx").get_data(as_text=True)


def test_markdown_renderer_escapes_html():
    import docs
    title, toc, html = docs.render("# T\n\n## A <b>\n\n<script>x</script> **b** `c` [l](https://x.y)\n")
    assert title == "T" and toc[0][1] == "A <b>"
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<strong>b</strong>" in html and "<code>c</code>" in html and '<a href="https://x.y">l</a>' in html
