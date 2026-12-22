"""Markdown structure of a store file: fences, '## ' sections, titles, references.

Pure functions over text and lists of lines, no I/O and no HTTP. This is the one
heading parser of the service: main.py, mcpserver.py and vaultlint.py all use it,
so a '## ' line inside a fenced example is never a section for one and text for
another.
"""
import re

SECTION_RE = re.compile(r"^##\s+(.*?)\s*$")
TITLE_RE = re.compile(r"^#(?!#)\s+(.*?)\s*$")
VERIFIED_RE = re.compile(r"<!--\s*verified:\s*(\d{4}-\d{2}-\d{2}|never)\s*-->")
FENCE_RE = re.compile(r"^\s*```")
DOC_REF_RE = re.compile(r"\[\[doc:([a-z][a-z0-9-]*)\]\]")
CODE_SPAN_RE = re.compile(r"`[^`]*`")
# Deliberately the same shape as the UI's [[category]] rule in md.js: a name may
# start with a digit but holds a letter, so [[1]] is not a link. On
# "[[doc:slug]]" the capture group reads "doc" and then stops at ':', which isn't in the class, so the immediately-following "]]"
# check fails and DOC_REF_RE owns that syntax instead. The *_refs_of functions
# are not fence-aware: they build additive index metadata, not a place where a
# stray "[[name]]" inside a code example matters. vaultlint.py is stricter.
CATEGORY_REF_RE = re.compile(r"\[\[((?=[0-9-]*[a-z])[a-z0-9][a-z0-9-]*)\]\]")
# A skill heading is `## msk-<12 hex> <title>`: an immutable id and a title a
# write may change. Sections are addressed by id (see skill_find_bounds), so
# renaming a skill never breaks a caller that reads it by id.
SKILL_ID_RE = re.compile(r"^## (msk-[0-9a-f]{12}) (.*)$")
SKILL_HEADING_RE = re.compile(r"^## msk-[0-9a-f]{12} \S.{0,79}$")
SKILL_REF_RE = re.compile(r"^msk-[0-9a-f]{12}$")


def fence_mask(lines: list) -> list:
    """bool per line: True if that line is inside, or is itself a delimiter
    of, a fenced ``` code block. Every section scanner below is built on
    this, so a '## ' inside a fenced example is never mistaken for a real
    heading."""
    mask = [False] * len(lines)
    open_ = False
    for i, line in enumerate(lines):
        if FENCE_RE.match(line):
            mask[i] = True
            open_ = not open_
        else:
            mask[i] = open_
    return mask


def prose_lines(text: str) -> list:
    """[(line number, line)] outside fences, with inline code blanked: a
    [[name]] or a marker shown as an example is not a link or a marker."""
    lines = text.splitlines()
    mask = fence_mask(lines)
    return [(i + 1, CODE_SPAN_RE.sub("", line))
            for i, line in enumerate(lines) if not mask[i]]


def section_headers(lines: list) -> list:
    """[(index, name)] for every real '## ' heading, in document order,
    skipping anything inside a fenced code block. Duplicate names: whichever
    appears first wins in every lookup below, since callers scan this list
    in order and stop at the first match."""
    mask = fence_mask(lines)
    out = []
    for i, line in enumerate(lines):
        if mask[i]:
            continue
        m = SECTION_RE.match(line)
        if m:
            out.append((i, m.group(1)))
    return out


def _trim(lines: list, start: int, end: int) -> int:
    """end moved back past trailing blank lines, never past start's own line.
    The blank separator before the next heading (or EOF) belongs to neither
    section, so a GET/PUT/DELETE round-trip never touches it."""
    while end > start + 1 and lines[end - 1].strip() == "":
        end -= 1
    return end


def section_spans(lines: list) -> list:
    """[(start, end, name)] for every real '## ' section, trailing blanks
    trimmed. Non-blank preamble above the first heading becomes its own span
    with name "", so text there is still searchable."""
    headers = section_headers(lines)
    spans = []
    first = headers[0][0] if headers else len(lines)
    if any(line.strip() for line in lines[:first]):
        spans.append((0, _trim(lines, 0, first), ""))
    for pos, (i, name) in enumerate(headers):
        end = headers[pos + 1][0] if pos + 1 < len(headers) else len(lines)
        spans.append((i, _trim(lines, i, end), name))
    return spans


def verified_of(lines: list, start: int, end: int):
    """The date (or 'never') of a section's verified marker, which sits within
    two lines of its heading at `start`; None without one."""
    for line in lines[start + 1 : min(start + 3, end)]:
        if FENCE_RE.match(line):
            break
        m = VERIFIED_RE.search(CODE_SPAN_RE.sub("", line))
        if m:
            return m.group(1)
    return None


def sections_of(text: str) -> list:
    """Return [{name, verified}] for every '## ' header in the document."""
    lines = text.splitlines()
    return [{"name": name, "verified": verified_of(lines, start, end)}
            for start, end, name in section_spans(lines) if SECTION_RE.match(lines[start])]


def section_at(lines: list, idx: int, headers: list = None) -> str:
    """Name of the nearest real '## ' header at or above line idx. Pass
    `headers` (section_headers(lines)) when asking about many lines."""
    name = ""
    for i, hname in section_headers(lines) if headers is None else headers:
        if i > idx:
            break
        name = hname
    return name


def section_body(lines: list, idx: int) -> str:
    """Full text of the '## ' section containing line idx; the preamble when
    idx is above every heading."""
    start, end = 0, len(lines)
    for i, _name in section_headers(lines):
        if i > idx:
            end = i
            break
        start = i
    return "\n".join(lines[start:_trim(lines, start, end)])


def find_section_bounds(lines: list, name: str):
    """(start, end) of the first '## ' section with this exact name, or None."""
    for start, end, hname in section_spans(lines):
        if hname and hname == name:
            return start, end
    return None


def skill_find_bounds(lines: list, ref: str):
    """(start, end, name) of the skill section with the id `ref`, or None. The
    title may change without breaking a caller that addresses it by id. A ref
    that is not a whole id finds nothing: matching by prefix let 'msk-' delete
    the first skill of a file."""
    if not SKILL_REF_RE.fullmatch(ref):
        return None
    for start, end, hname in section_spans(lines):
        if hname.startswith(ref + " ") or hname == ref:
            return start, end, hname
    return None


def title_of(text: str, default: str = "") -> str:
    """The first '# ' heading outside a fence, else default."""
    lines = text.splitlines()
    mask = fence_mask(lines)
    for i, line in enumerate(lines):
        m = TITLE_RE.match(line)
        if m and not mask[i]:
            return m.group(1)
    return default


def is_handoff_doc(slug: str, text: str) -> bool:
    """A doc whose slug or first heading holds 'handoff'."""
    return "handoff" in slug or "handoff" in title_of(text).lower()


def _unique(pattern, text: str) -> list:
    return list(dict.fromkeys(m.group(1) for m in pattern.finditer(text)))


def doc_refs_of(text: str) -> list:
    """[[doc:<slug>]] references, deduplicated, in first-appearance order."""
    return _unique(DOC_REF_RE, text)


def category_refs_of(text: str, self_name: str) -> list:
    """[[category-name]] references, deduplicated, in first-appearance order,
    without self_name: a category that mentions its own name does not
    'reference' itself in the sense the UI's backlink view cares about."""
    return [n for n in _unique(CATEGORY_REF_RE, text) if n != self_name]
