"""The Developer's Guide (docs/developer_guide.html) quotes the source code.
Every quoted excerpt must still appear, line for line, in the file it names,
so the guide can't silently drift from the code. Line numbers aren't checked:
an excerpt may move within its file, but its text must stay the same."""
import html
import os
import re
import textwrap

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GUIDE = os.path.join(ROOT, "docs", "developer_guide.html")
EXCERPT = re.compile(r'<pre data-src="([^"]+)">(.*?)</pre>', re.S)


def _excerpts():
    with open(GUIDE, encoding="utf-8") as f:
        page = f.read()
    return [(path, html.unescape(body)) for path, body in EXCERPT.findall(page)]


def _found(excerpt: str, source: str) -> bool:
    """True if the excerpt's lines appear consecutively in the source, at any
    common indentation (the guide removes the indentation they share)."""
    want = excerpt.split("\n")
    lines = source.split("\n")
    for i in range(len(lines) - len(want) + 1):
        chunk = lines[i:i + len(want)]
        if textwrap.dedent("\n".join(chunk)) == "\n".join(want):
            return True
    return False


def test_guide_has_excerpts():
    assert len(_excerpts()) >= 40


def test_every_excerpt_matches_its_source():
    missing = []
    for path, body in _excerpts():
        full = os.path.join(ROOT, path)
        assert os.path.isfile(full), f"the guide quotes a missing file: {path}"
        with open(full, encoding="utf-8") as f:
            if not _found(body, f.read()):
                missing.append(f"{path}: {body.splitlines()[0]!r}")
    assert not missing, "excerpts no longer in their source files:\n" + "\n".join(missing)


def test_the_check_catches_a_changed_line():
    path, body = _excerpts()[0]
    with open(os.path.join(ROOT, path), encoding="utf-8") as f:
        source = f.read()
    lines = body.split("\n")
    lines[-1] += "  # changed"
    assert not _found("\n".join(lines), source)
