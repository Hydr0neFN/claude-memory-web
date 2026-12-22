"""Integrity checks over the whole store: what a write cannot check on its own.

A write is validated against the file it touches. Links between files, the roster
and files that arrive by git push drift without any request failing, so they are
checked here, on demand. Read-only: it reports and never repairs. Pure: the caller
hands in the texts, so there is no I/O and no cache to fall out of step.
"""
import re
from collections import Counter
from datetime import date

import mdsections as md

CAP_BYTES = 20 * 1024   # the protocol's soft cap per category
CHECKS = {
    "uncommitted": "files that differ from git HEAD (a commit failed)",
    "unrostered": "category not listed in protocol-roster",
    "dead-roster": "roster line for a category that does not exist",
    "broken-ref": "[[category]] link with no such category",
    "broken-doc-ref": "[[doc:slug]] link with no such doc",
    "unbound-handoff": "handoff doc that no category links",
    "duplicate-heading": "same '## ' heading twice: only the first is reachable",
    "bad-verified": "verified marker that is malformed, in the future or not read",
    "bad-skill-heading": "skill section without a valid '## msk-<id> <title>' heading",
    "oversize": "category over the %d KB soft cap" % (CAP_BYTES // 1024),
}
ROSTER_LINE_RE = re.compile(r"^\s*[-*+]\s+`([a-z0-9-]+)`")
VERIFIED_ANY_RE = re.compile(r"<!--\s*verified:\s*(.*?)\s*-->", re.IGNORECASE)


def _finding(check: str, ns: str, name: str, line: int, detail: str) -> dict:
    return {"check": check, "namespace": ns, "name": name, "line": line, "detail": detail}


def _duplicates(ns: str, name: str, text: str) -> list:
    seen, out = {}, []
    for i, heading in md.section_headers(text.splitlines()):
        if heading in seen:
            out.append(_finding("duplicate-heading", ns, name, i + 1,
                                "'%s' is also on line %d" % (heading, seen[heading])))
        else:
            seen[heading] = i + 1
    return out


def _bad_verified(value: str, today: str) -> str:
    if value == "never":
        return ""
    try:
        date.fromisoformat(value)
    except ValueError:
        return "not a YYYY-MM-DD date or 'never': %r" % value
    if len(value) != 10:
        return "not a YYYY-MM-DD date: %r" % value
    return "in the future: %s" % value if value > today else ""


def _unread_verified(lines: list) -> list:
    """(line number, reason) of markers in sections whose date nothing shows:
    only a lower-case marker in the two lines under the heading is read."""
    out = []
    prose = dict(md.prose_lines("\n".join(lines)))
    for start, end, name in md.section_spans(lines):
        if not name or md.verified_of(lines, start, end):
            continue
        for no in range(start + 1, end + 1):
            m = VERIFIED_ANY_RE.search(prose.get(no, ""))
            if m and (m.group(1) == "never" or re.fullmatch(r"\d{4}-\d{2}-\d{2}", m.group(1))):
                out.append((no, "not read: put a lower-case marker directly under '## %s'" % name))
                break
    return out


def _roster(memory: dict, exempt) -> list:
    rosters = {n: t for n, t in memory.items()
               if n == "protocol-roster" or n.startswith("protocol-roster-")}
    if "protocol-roster" not in rosters:
        return []   # no roster, no gate: same rule as the write path
    out = []
    listed = "\n".join(rosters.values())
    for name in memory:
        if not exempt(name) and "`%s`" % name not in listed:
            out.append(_finding("unrostered", "memory", name, 1, "add its line to protocol-roster"))
    for roster, text in rosters.items():
        lines = text.splitlines()
        mask = md.fence_mask(lines)
        for i, line in enumerate(lines):
            m = ROSTER_LINE_RE.match(line)
            if m and not mask[i] and m.group(1) not in memory:
                out.append(_finding("dead-roster", "memory", roster, i + 1,
                                    "`%s` does not exist" % m.group(1)))
    return out


def run(memory: dict, docs: dict, skills: dict, exempt=lambda name: False,
        dirty=(), today: str = "") -> list:
    """Every finding, in CHECKS order. The first three arguments map a name to
    its text; `exempt(name)` says which categories need no roster line and
    `dirty` lists the paths git reports as changed."""
    today = today or date.today().isoformat()
    out = [_finding("uncommitted", "git", path, 0, "not in git HEAD") for path in dirty]
    out += _roster(memory, exempt)
    linked = set()
    for name, text in memory.items():
        linked.update(md.doc_refs_of(text))
        for no, line in md.prose_lines(text):
            for ref in md.category_refs_of(line, name):
                if ref not in memory:
                    out.append(_finding("broken-ref", "memory", name, no, "[[%s]]" % ref))
            for ref in md.doc_refs_of(line):
                if ref not in docs:
                    out.append(_finding("broken-doc-ref", "memory", name, no, "[[doc:%s]]" % ref))
            for m in VERIFIED_ANY_RE.finditer(line):
                why = _bad_verified(m.group(1), today)
                if why:
                    out.append(_finding("bad-verified", "memory", name, no, why))
        out += [_finding("bad-verified", "memory", name, no, why)
                for no, why in _unread_verified(text.splitlines())]
        out += _duplicates("memory", name, text)
        size = len(text.encode("utf-8"))
        if size > CAP_BYTES:
            out.append(_finding("oversize", "memory", name, 0, "%d bytes" % size))
    for slug, text in docs.items():
        if slug not in linked and md.is_handoff_doc(slug, text):
            out.append(_finding("unbound-handoff", "docs", slug, 1,
                                "link it as [[doc:%s]] in the category that owns it" % slug))
        out += _duplicates("docs", slug, text)
    for domain, text in skills.items():
        for i, heading in md.section_headers(text.splitlines()):
            if not md.SKILL_HEADING_RE.match("## " + heading):
                out.append(_finding("bad-skill-heading", "skills", domain, i + 1, heading[:80]))
        out += _duplicates("skills", domain, text)
    order = {check: n for n, check in enumerate(CHECKS)}
    out.sort(key=lambda f: order[f["check"]])   # stable: file order within a check
    return out


def report(findings: list, checks=(), prefix: str = "") -> dict:
    """Counts per check plus the findings, narrowed to `checks` and `prefix`."""
    kept = [f for f in findings
            if (not checks or f["check"] in checks) and f["name"].startswith(prefix)]
    return {"counts": dict(Counter(f["check"] for f in kept)), "findings": kept}
