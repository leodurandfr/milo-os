"""CLAUDE.md stays an index, and every rule file it points to can load.

`CLAUDE.md` is read whole by every Claude Code session, so the detail lives in
`.claude/rules/`, where a file loads only when a path its `paths` globs match is
opened. Three failures there are silent: a glob that matches nothing any more
(the rule never loads), a rule file with no row in the index (nobody working
through grep ever reads it), and a symbol the prose still names after the code
dropped it (`path::symbol`, a function given as the example to follow).
"""
import json
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
RULES_DIR = REPO_ROOT / ".claude" / "rules"
INDEX = REPO_ROOT / "CLAUDE.md"

# The index had grown to 109 KB before it was split. Past this, move detail to
# the rule file of its area rather than raising the number.
INDEX_MAX_BYTES = 24_000

_LINK = re.compile(r"\]\(([^)\s#]+)(?:#[^)]*)?\)")
_SYMBOL = re.compile(r"`((?:[\w.-]+/)*[\w.-]+\.(?:py|js|vue))::(\w+)")


def _tracked():
    out = subprocess.run(
        ["git", "ls-files", "-z"], cwd=REPO_ROOT, capture_output=True, text=True, check=True
    ).stdout
    return [name for name in out.split("\0") if name]


def _globs(rule):
    """The `paths` of a rule's frontmatter, which is written as JSON strings."""
    _, front, _ = rule.read_text().split("---\n", 2)
    lines = front.splitlines()
    assert lines[0] == "paths:", f"{rule.name}: frontmatter must open with `paths:`"
    return [json.loads(line.removeprefix("  - ")) for line in lines[1:]]


def _expand(glob):
    brace = re.search(r"\{([^{}]*)\}", glob)
    if not brace:
        return [glob]
    return [
        expanded
        for choice in brace.group(1).split(",")
        for expanded in _expand(glob[: brace.start()] + choice + glob[brace.end():])
    ]


def _regex(glob):
    parts = re.split(r"(\*\*/|\*\*|\*)", glob)
    wild = {"**/": r"(?:.*/)?", "**": r".*", "*": r"[^/]*"}
    return re.compile("".join(wild.get(part, re.escape(part)) for part in parts))


def _rules():
    rules = sorted(RULES_DIR.glob("*.md"))
    assert len(rules) > 5, f"only {len(rules)} rule files read"
    return rules


def test_the_index_stays_short():
    assert INDEX.stat().st_size <= INDEX_MAX_BYTES


def test_every_rule_glob_matches_a_tracked_file():
    tracked = _tracked()
    assert len(tracked) > 1000, f"only {len(tracked)} tracked files listed"
    dead = [
        f"{rule.name}: {glob}"
        for rule in _rules()
        for written in _globs(rule)
        for glob in _expand(written)
        if not any(_regex(glob).fullmatch(name) for name in tracked)
    ]
    assert not dead, "globs that match nothing, so load nothing:\n  " + "\n  ".join(dead)


def test_the_index_names_every_rule():
    linked = set(_LINK.findall(INDEX.read_text()))
    missing = [rule.name for rule in _rules() if f".claude/rules/{rule.name}" not in linked]
    assert not missing, f"rule files with no row in CLAUDE.md: {missing}"


def test_every_link_resolves():
    broken, read = [], 0
    for page in (INDEX, *_rules()):
        for target in _LINK.findall(page.read_text()):
            if target.startswith("http"):
                continue
            read += 1
            if not (page.parent / target).exists():
                broken.append(f"{page.name}: {target}")
    assert read > 30, f"only {read} links read"
    assert not broken, "broken links:\n  " + "\n  ".join(broken)


def test_every_symbol_named_exists():
    tracked = _tracked()
    gone, read = [], 0
    for page in (INDEX, *_rules()):
        for path, symbol in _SYMBOL.findall(page.read_text()):
            read += 1
            files = [n for n in tracked if n == path or n.endswith("/" + path)]
            if not any(re.search(rf"\b{symbol}\b", (REPO_ROOT / n).read_text()) for n in files):
                gone.append(f"{page.name}: {path}::{symbol}")
    assert read > 10, f"only {read} symbols read"
    assert not gone, "symbols the code no longer has:\n  " + "\n  ".join(gone)
