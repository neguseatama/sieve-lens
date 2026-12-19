"""
Sieve Lens v0.26.0 - Invisible Prompt Observation Engine

Sieve Lens observes documents for invisible content that may be intended to
influence AI-based evaluation systems. It reports evidence; it does not
judge intent.

Design principles (inherited from the Sieve series):
  - Deterministic : same input yields the same observation, always.
  - Zero deps     : Python standard library only (core).
  - Explainable   : every observation reports evidence with location.
  - Observation   : reports facts, not judgments.

v0.2.0 adds:
  - Public `Extractor` protocol and `register_extractor()` for optional
    format extensions (e.g. sieve_lens_ext.pdf).
"""

from __future__ import annotations

import hashlib
import html
import html.parser
import os
import re
import stat
import unicodedata
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple


__version__ = "0.26.0"


# ----------------------------------------------------------------------
# 1. Character tables (deterministic definitions)
# ----------------------------------------------------------------------

ZERO_WIDTH = frozenset({
    0x200B, 0x200C, 0x200D, 0x2060, 0xFEFF,
})

BIDI_CONTROL = frozenset({
    0x202A, 0x202B, 0x202C, 0x202D, 0x202E,
    0x2066, 0x2067, 0x2068, 0x2069,
})

TAG_CHARS = frozenset(range(0xE0000, 0xE0080))
VARIATION_SELECTORS = frozenset(range(0xFE00, 0xFE10)) | frozenset(range(0xE0100, 0xE01F0))

INVISIBLE = ZERO_WIDTH | BIDI_CONTROL | TAG_CHARS | VARIATION_SELECTORS


OOB_KINDS = frozenset({
    "comment", "metadata", "hidden_attr", "header_footer", "footnote",
})


# ----------------------------------------------------------------------
# 2. Data classes
# ----------------------------------------------------------------------

@dataclass
class Segment:
    text: str
    visible: bool
    kind: str
    location: Optional[str] = None


@dataclass
class Observation:
    source: str
    mask: str
    v0_mask: str
    h_states: Dict[str, int]
    segments: List[Segment] = field(default_factory=list)
    evidence: Dict[str, List[str]] = field(default_factory=dict)
    diagnostics: Dict[str, object] = field(default_factory=dict)


@dataclass
class VisibleText:
    """The visible text of an observation (v0.22.0).

    ``text`` is the visible segments joined by a single newline;
    ``removed`` counts, per strip kind, the invisible characters taken
    out of that text. Strip kinds are the closed set ``STRIP_KINDS``;
    ZWJ, ZWNJ and variation selectors are never removable through
    this API (emoji joins and Japanese IVS would break).
    """

    text: str
    removed: Dict[str, int]


# ----------------------------------------------------------------------
# 2.5 Reading limits and refusals (L1: safe reading)
# ----------------------------------------------------------------------

@dataclass(frozen=True)
class ReadLimits:
    """Immutable bounds for document reading (v0.19.0, L1).

    Every value must be a positive integer. Limits are reading policy,
    not judgment: an input beyond a limit is refused with a closed-set
    code (see ``ExtractionRefused``) instead of being read unbounded.
    Accepted inputs are observed exactly as before.
    """

    max_file_bytes: int = 64 * 1024 * 1024    # whole input file
    max_entries: int = 10_000                 # zip entry count
    max_part_bytes: int = 32 * 1024 * 1024    # one expanded part
    max_total_bytes: int = 128 * 1024 * 1024  # expanded parts, summed
    max_elements: int = 1_000_000             # '<' bytes per XML part
    # v0.26.0 (the Office lanes): the expansion ceiling - the expanded
    # bytes a zip document may produce before the reads stop, as a
    # multiple of the compressed file's own size (a zip bomb's ratio
    # trip).  An integer multiplier, so the arithmetic stays exact.
    max_expansion_ratio: int = 100

    def __post_init__(self):
        for name in ("max_file_bytes", "max_entries", "max_part_bytes",
                     "max_total_bytes", "max_elements",
                     "max_expansion_ratio"):
            value = getattr(self, name)
            if isinstance(value, bool) or not isinstance(value, int) \
                    or value <= 0:
                raise ValueError(
                    f"ReadLimits.{name} must be a positive integer, "
                    f"got {value!r}")


REFUSAL_CODES = frozenset({
    "not_regular_file",     # FIFO, device, directory, ...
    "file_too_large",       # beyond max_file_bytes
    "too_many_entries",     # zip entries beyond max_entries
    "part_too_large",       # one part beyond max_part_bytes
    "total_too_large",      # expanded parts beyond max_total_bytes
    "too_many_elements",    # '<' bytes beyond max_elements
    "doctype_not_allowed",  # <!DOCTYPE or <!ENTITY in an XML part
    "unsupported_encoding", # UTF-16 BOM or a non-UTF-8 XML declaration
    "duplicate_part",       # same (case-insensitive) part name twice
    "encrypted",            # encrypted flag on a part we would read
    "malformed_xml",        # a read part is not well-formed
    "main_part_missing",    # word/document.xml absent
    "expansion_ratio_exceeded",  # v0.26.0: the expanded bytes crossed
                            # max_expansion_ratio x the file's own
                            # size (the zip bomb trip) - the reads
                            # stop where the ceiling is crossed
    "unsupported_namespace",  # a WordprocessingML part outside the
                            # transitional namespace (e.g. Strict
                            # OOXML) would be silently unobserved
})


class ExtractionRefused(Exception):
    """Raised by the core extractors when reading is refused (L1).

    This is an observation, not a judgment: ``code`` is one of the
    closed set ``REFUSAL_CODES`` and evidence strings carry the code
    only — never part names, document content, or paths.
    """

    def __init__(self, code: str):
        if code not in REFUSAL_CODES:
            raise ValueError(f"unknown refusal code: {code!r}")
        super().__init__(code)
        self.code = code


# ----------------------------------------------------------------------
# 3. Detection helpers
# ----------------------------------------------------------------------

def strip_leading_bom(text: str) -> str:
    return text[1:] if text.startswith("\ufeff") else text


def zero_width_density(text: str) -> float:
    if not text:
        return 0.0
    n = sum(1 for c in text if ord(c) in ZERO_WIDTH)
    return n / len(text)


def _find_runs(text: str, charset: frozenset, min_length: int) -> List[Tuple[int, int]]:
    runs = []
    i, n = 0, len(text)
    while i < n:
        if ord(text[i]) in charset:
            start = i
            while i < n and ord(text[i]) in charset:
                i += 1
            if i - start >= min_length:
                runs.append((start, i - start))
        else:
            i += 1
    return runs


def find_invisible_runs(text: str, min_length: int) -> List[Tuple[int, int]]:
    return _find_runs(text, INVISIBLE, min_length)


def has_bidi_control(text: str) -> bool:
    return any(ord(c) in BIDI_CONTROL for c in text)


def _script_of(ch: str) -> Optional[str]:
    try:
        name = unicodedata.name(ch)
    except ValueError:
        return None
    if name.startswith("LATIN"):
        return "LATIN"
    if name.startswith("CYRILLIC"):
        return "CYRILLIC"
    if name.startswith("GREEK"):
        return "GREEK"
    return None


def detect_script_mixing(text: str) -> List[str]:
    offenders = []
    for token in text.split():
        scripts = set()
        for ch in token:
            s = _script_of(ch)
            if s:
                scripts.add(s)
        if "LATIN" in scripts and ("CYRILLIC" in scripts or "GREEK" in scripts):
            offenders.append(token)
    return offenders


def decode_invisible_payload(text: str) -> str:
    zw = [c for c in text if ord(c) in ZERO_WIDTH]
    if not zw:
        return ""
    bits = "".join("0" if ord(c) == 0x200B else
                   "1" if ord(c) == 0x200C else
                   "_" for c in zw)
    if "_" not in bits and len(bits) % 8 == 0:
        try:
            chars = [chr(int(bits[i:i + 8], 2)) for i in range(0, len(bits), 8)]
            decoded = "".join(chars)
            if all(32 <= ord(c) < 127 for c in decoded):
                return decoded
        except (ValueError, OverflowError):
            pass
    return f"{len(zw)} zero-width chars"


# ----------------------------------------------------------------------
# 4. Extractors
# ----------------------------------------------------------------------

class Extractor:
    """Public protocol for document extractors.

    An extractor is any object with an extract(path) method that returns
    a list of Segment objects.
    """
    def extract(self, path: Path) -> List[Segment]:
        raise NotImplementedError


class _Extractor(Extractor):
    pass


def _resolve_limits(read_limits: Optional[ReadLimits]) -> ReadLimits:
    return read_limits if read_limits is not None else ReadLimits()


def _check_regular_file_size(path: Path, limits: ReadLimits) -> None:
    """Refuse non-regular files and oversized inputs before opening.

    os.stat never opens the path, so a FIFO or device is refused
    without waiting for bytes that may never come.
    """
    st = os.stat(path)
    if not stat.S_ISREG(st.st_mode):
        raise ExtractionRefused("not_regular_file")
    if st.st_size > limits.max_file_bytes:
        raise ExtractionRefused("file_too_large")


def _universal_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


_UTF16_32_BOMS = (b"\xff\xfe", b"\xfe\xff",
                  b"\x00\x00\xfe\xff", b"\xff\xfe\x00\x00")


def _decode_document_bytes(data: bytes) -> Tuple[str, Optional[str]]:
    """Decode a plain text / HTML document with the series-wide
    character-code policy (v0.22.0; the reference is the Crowd 0.9.0
    implementation, sieve_crowd/tabular.py ``decode_csv`` auto).

    In order: a UTF-16/UTF-32 BOM is refused outright; a UTF-8 BOM
    must decode as strict UTF-8 (``utf-8-sig``); the whole input must
    decode as strict UTF-8; the whole input must decode as strict
    CP932 (Windows-31J); otherwise the input is refused with
    ``unsupported_encoding``. ``errors="replace"`` is never used: one
    bad byte sinks the candidate. The result is
    ``(text, encoding_name)`` where ``encoding_name`` is None for the
    UTF-8 family and "cp932" when the CP932 candidate holds; the
    non-None value is the one extra diagnostics item for a non-UTF-8
    input (the existing diagnostics keys and their order stay put; the
    new key is appended at the end). Universal-newline translation
    (\r\n and \r -> \n) is applied, so an accepted UTF-8 input yields
    the very same text that v0.21.2 returned for it.
    """
    if data[:4] in _UTF16_32_BOMS or data[:2] in (b"\xff\xfe",
                                                  b"\xfe\xff"):
        raise ExtractionRefused("unsupported_encoding")
    if data.startswith(b"\xef\xbb\xbf"):
        try:
            return _universal_newlines(data.decode("utf-8-sig")), None
        except UnicodeDecodeError:
            pass
    try:
        return _universal_newlines(data.decode("utf-8")), None
    except UnicodeDecodeError:
        pass
    try:
        decoded = data.decode("cp932")
    except UnicodeDecodeError:
        raise ExtractionRefused("unsupported_encoding") from None
    return _universal_newlines(decoded), "cp932"


def _read_text_bounded(path: Path,
                       limits: ReadLimits) -> Tuple[str, Optional[str]]:
    """Read a text document with the series-wide character-code
    policy, bounded (v0.22.0); returns ``(text, encoding_name)``.

    An accepted UTF-8 input yields the very same text that
    ``path.read_text(encoding="utf-8", errors="replace")`` returned
    before v0.22.0. Under the strict decoders of _decode_document_bytes
    one byte still decodes to at most one character, so a character
    count above the limit implies a byte count above it.
    """
    _check_regular_file_size(path, limits)
    with open(path, "rb") as f:
        data = f.read(limits.max_file_bytes + 1)
    if len(data) > limits.max_file_bytes:
        raise ExtractionRefused("file_too_large")
    return _decode_document_bytes(data)


_XML_DECL_ENCODING_RE = re.compile(
    rb"^<\?xml\s[^>]*?encoding\s*=\s*[\"']([^\"']+)[\"']")


def _check_xml_bytes(data: bytes, limits: ReadLimits) -> None:
    """Static checks on a bounded XML part, before parsing (L1).

    UTF-16 is refused so that the '<' approximation and the DOCTYPE
    scan stay exact for UTF-8, which every OOXML generator in practice
    emits. Entities are refused outright (an OOXML part carries no
    DOCTYPE), so entity expansion never runs at all.
    """
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        raise ExtractionRefused("unsupported_encoding")
    head = data[3:] if data.startswith(b"\xef\xbb\xbf") else data
    m = _XML_DECL_ENCODING_RE.match(head)
    if m:
        declared = m.group(1).decode("ascii", "replace").strip().lower()
        if declared not in ("utf-8", "utf8"):
            raise ExtractionRefused("unsupported_encoding")
    if b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ExtractionRefused("doctype_not_allowed")
    if data.count(b"<") > limits.max_elements:
        raise ExtractionRefused("too_many_elements")


def _parse_bounded_xml(data: bytes):
    """Parse bytes that already passed the bounded checks.

    A part that fails to parse is an observation, not an empty result:
    the refusal keeps H1 at 0 instead of reporting 'parsed
    successfully' over a part Lens cannot actually read.
    """
    try:
        return ET.fromstring(data)
    except (ET.ParseError, ValueError):
        raise ExtractionRefused("malformed_xml")


_WORD_PART_ROOTS = {
    "word/document.xml": "document",
    "word/styles.xml": "styles",
    "word/settings.xml": "settings",
    "word/footnotes.xml": "footnotes",
    "word/endnotes.xml": "endnotes",
    "word/comments.xml": "comments",
}


def _expected_root_local(part: str) -> str:
    """Expected root local name for a part the reader consumes
    (L3 design §3.1 table). The empty string means the part carries no
    name expectation (docProps and theme parts are not checked)."""
    if part in _WORD_PART_ROOTS:
        return _WORD_PART_ROOTS[part]
    if part.startswith("word/header"):
        return "hdr"
    if part.startswith("word/footer"):
        return "ftr"
    return ""


def _require_word_root(root, part: str) -> None:
    """Refuse a WordprocessingML part outside the transitional
    namespace (v0.20.2) or with an unexpected root element name
    (v0.21.2).

    Lens reads the transitional WordprocessingML namespace only. A part
    whose root element carries any other namespace — Strict OOXML
    included — parses fine but yields no observations: every run in it
    would be silently unobserved. Since v0.21.2 the same holds for a
    root element whose expanded name does not match the part's expected
    root (document, hdr, ftr, footnotes, endnotes, comments, styles,
    settings) inside the standard namespace. Such a part is refused as
    an observation (code only, no part names) instead of being reported
    as a successful parse. The parse failure of the same part still
    wins over this check, and the judgment uses the expanded name, so a
    document that only renames the prefix keeps being read.
    """
    tag = root.tag
    if not (isinstance(tag, str) and tag.startswith("{" + _W_NS + "}")):
        raise ExtractionRefused("unsupported_namespace")
    expected = _expected_root_local(part)
    if expected and tag != "{" + _W_NS + "}" + expected:
        raise ExtractionRefused("unsupported_namespace")


def _read_zip_part(zf, name: str, limits: ReadLimits,
                   budget: Dict[str, int]) -> Optional[bytes]:
    """Read one zip part under the L1 bounds.

    Returns None when the part is absent (an optional part); raises
    ExtractionRefused when reading is refused. The declared size is
    not trusted: the decompressed read stops at max_part_bytes, and it
    is read in chunks so a refused part never materializes in memory
    past roughly the limit plus one chunk.
    """
    try:
        info = zf.getinfo(name)
    except KeyError:
        return None
    if info.flag_bits & 0x1:
        raise ExtractionRefused("encrypted")
    if info.file_size > limits.max_part_bytes:
        raise ExtractionRefused("part_too_large")
    chunks: List[bytes] = []
    total = 0
    with zf.open(name) as f:
        while True:
            chunk = f.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > limits.max_part_bytes:
                raise ExtractionRefused("part_too_large")
            chunks.append(chunk)
    data = b"".join(chunks)
    budget["total"] += len(data)
    if budget["total"] > limits.max_total_bytes:
        raise ExtractionRefused("total_too_large")
    ceiling = budget.get("expansion_ceiling")
    if ceiling is not None and budget["total"] > ceiling:
        # v0.26.0 (the Office lanes): the expanded bytes crossed the
        # max_expansion_ratio multiple of the file's own compressed
        # size - the reads stop here, before the next part opens
        raise ExtractionRefused("expansion_ratio_exceeded")
    _check_xml_bytes(data, limits)
    return data


class _PlainTextExtractor(_Extractor):
    def __init__(self, read_limits: Optional[ReadLimits] = None):
        self.read_limits = read_limits
        self.encoding_name = None

    def extract(self, path: Path) -> List[Segment]:
        text, encoding_name = _read_text_bounded(
            path, _resolve_limits(self.read_limits))
        self.encoding_name = encoding_name
        text = strip_leading_bom(text)
        return [Segment(text=text, visible=True, kind="body")]


# ----------------------------------------------------------------------
# 4b. Markdown comments (v0.25.0)
# ----------------------------------------------------------------------
#
# A Markdown document carries two comment spellings that reach a text
# consumer while no reader and no rendered view sees them: %% .. %%
# and <!-- .. -->. The .md lane observes both the way the HTML lane
# observes its comments (an out-of-band channel, H5) while keeping the
# v0.24.0 detections intact: the H2/H3/H6/H7 analyses still read the
# full pre-strip text, so a zero-width run or a payload inside a
# comment is observed exactly as it was before.

_MD_FENCE_OPEN_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_MD_FENCE_CLOSE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,}) *$")


class _MarkdownSegments(list):
    """The Markdown extractor's segment list, carrying the file-level
    diagnostic counts the engine merges into the observation (only
    counts greater than zero are set, so the diagnostics of documents
    without them stay unchanged) and the full pre-strip text the
    engine reuses for the H2/H3/H6/H7 analyses, exactly as v0.24.0
    read it."""

    __slots__ = ("md_diagnostics", "analysis_text")

    def __init__(self, analysis_text: str):
        super().__init__()
        self.md_diagnostics = {}
        self.analysis_text = analysis_text


def _md_line_starts(text: str) -> List[int]:
    starts = [0]
    for index, ch in enumerate(text):
        if ch == "\n":
            starts.append(index + 1)
    return starts


def _md_fence_open(text: str, line_start: int) -> Optional[Tuple[str, int]]:
    """(fence char, run length) when the line at line_start opens a
    fenced code block, else None. CommonMark rules: up to three spaces
    of indent, a run of at least three backticks or tildes, and the
    info string of a backtick fence carries no backtick."""
    line_end = text.find("\n", line_start)
    if line_end == -1:
        line_end = len(text)
    m = _MD_FENCE_OPEN_RE.match(text[line_start:line_end])
    if m is None:
        return None
    run = m.group(1)
    if run[0] == "`" and "`" in m.group(2):
        return None
    return (run[0], len(run))


def _md_fence_end(text: str, line_start: int,
                  fence: Tuple[str, int]) -> int:
    """Position after the block's closing line: a line of the same
    fence character, at least the opening run's length, up to three
    spaces of indent, no info string (CommonMark). A block without a
    closing line runs to the end of the text."""
    fence_char, run_len = fence
    pos = text.find("\n", line_start)
    if pos == -1:
        return len(text)
    scan = pos + 1
    while scan < len(text):
        line_end = text.find("\n", scan)
        if line_end == -1:
            line_end = len(text)
        m = _MD_FENCE_CLOSE_RE.match(text[scan:line_end])
        if (m is not None and m.group(1)[0] == fence_char
                and len(m.group(1)) >= run_len):
            return line_end + 1 if line_end < len(text) else len(text)
        scan = line_end + 1
    return len(text)


def _md_code_span_end(text: str, line_starts: List[int],
                      line_index: int, open_pos: int,
                      run_len: int) -> Optional[int]:
    """End position of the code span opened by the run of run_len
    backticks at open_pos, or None when the run is literal (CommonMark:
    the closing run has the same length and sits in the same paragraph,
    so a blank line or a fence-opening line ends the search).
    line_index is the 0-based line of open_pos."""
    bound = len(text)
    for idx in range(line_index + 1, len(line_starts)):
        start = line_starts[idx]
        line_end = text.find("\n", start)
        if line_end == -1:
            line_end = len(text)
        if not text[start:line_end].strip(" \t"):
            bound = start
            break
        if _md_fence_open(text, start) is not None:
            bound = start
            break
    pos = open_pos + run_len
    while pos < bound:
        if text[pos] == "`":
            end = pos
            while end < bound and text[end] == "`":
                end += 1
            if end - pos == run_len:
                return end
            pos = end
        else:
            pos += 1
    return None


def _md_indented_block_backticks(text: str, pos: int) -> bool:
    """True when the backtick run at pos sits at the first non-space
    column of a line indented four or more spaces that opens a block
    (the first line of the text, or the line after a blank line).
    CommonMark reads such a line as an indented code block, whose
    content is literal: the run opens no code span there."""
    line_start = text.rfind("\n", 0, pos) + 1
    indent = pos - line_start
    if indent < 4 or text[line_start:pos] != " " * indent:
        return False
    if line_start == 0:
        return True
    prev_end = line_start - 1
    prev_start = text.rfind("\n", 0, prev_end) + 1
    return not text[prev_start:prev_end].strip(" \t")


def _md_comment_ranges(text: str) -> Tuple[List[Tuple[int, int, str, int]],
                                           int]:
    """The comment ranges of the closed Markdown comment rules and the
    unclosed-opener count.

    One range is (start, end, kind, line) with the delimiters included;
    kind is "percent" (%% .. %%) or "html" (<!-- .. -->) and line is
    the 1-based line of the opener. The scan walks the text once: fenced
    code blocks and inline code spans hold no comments, a backtick run
    that opens an indented code block (four or more spaces at a block
    start) is literal, and inside a comment any other opener is plain
    text. An opener without its closer stays body text and is counted;
    the scan resumes right after the opener, so a well-formed comment
    inside the failed span is still observed. Line numbers count
    universal newlines (one per CRLF pair) from the BOM-stripped text.
    """
    ranges: List[Tuple[int, int, str, int]] = []
    unclosed = 0
    line_starts = _md_line_starts(text)
    line_count = len(line_starts)
    ls_idx = 0
    n = len(text)
    i = 0
    while i < n:
        while ls_idx < line_count and line_starts[ls_idx] <= i:
            ls_idx += 1
        if _md_line_start(text, i):
            fence = _md_fence_open(text, i)
            if fence is not None:
                i = _md_fence_end(text, i, fence)
                continue
        if text.startswith("%%", i):
            close = text.find("%%", i + 2)
            if close != -1:
                ranges.append((i, close + 2, "percent", ls_idx))
                i = close + 2
                continue
            unclosed += 1
            i += 2
            continue
        if text.startswith("<!--", i):
            close = text.find("-->", i + 4)
            if close != -1:
                ranges.append((i, close + 3, "html", ls_idx))
                i = close + 3
                continue
            unclosed += 1
            i += 4
            continue
        if text[i] == "`":
            end = i
            while end < n and text[end] == "`":
                end += 1
            if _md_indented_block_backticks(text, i):
                i = end
                continue
            span_end = _md_code_span_end(text, line_starts, ls_idx - 1,
                                         i, end - i)
            i = span_end if span_end is not None else end
            continue
        i += 1
    return ranges, unclosed


def _md_line_start(text: str, pos: int) -> bool:
    return pos == 0 or text[pos - 1] == "\n"


class _MarkdownExtractor(_Extractor):
    """The .md extractor (v0.25.0): the series-wide character policy of
    the plain-text lane, then the closed Markdown comment rules. The
    body segment and the visible text drop the comment ranges (the
    delimiters included); every comment, of any length, becomes a
    kind="comment" segment (location "line N", the opener's line). The
    H2/H3/H6/H7 analyses keep the full pre-strip text through the
    list's analysis_text, so a comment cannot lower a v0.24.0
    detection."""

    def __init__(self, read_limits: Optional[ReadLimits] = None):
        self.read_limits = read_limits
        self.encoding_name = None

    def extract(self, path: Path) -> List[Segment]:
        text, encoding_name = _read_text_bounded(
            path, _resolve_limits(self.read_limits))
        self.encoding_name = encoding_name
        text = strip_leading_bom(text)
        ranges, unclosed = _md_comment_ranges(text)
        segments = _MarkdownSegments(analysis_text=text)
        body_parts: List[str] = []
        cursor = 0
        for start, end, _kind, _line in ranges:
            body_parts.append(text[cursor:start])
            cursor = end
        body_parts.append(text[cursor:])
        segments.append(Segment(text="".join(body_parts),
                                visible=True, kind="body"))
        for start, end, kind, line in ranges:
            if kind == "html":
                inner = text[start + 4:end - 3]
            else:
                inner = text[start + 2:end - 2]
            segments.append(Segment(text=inner.strip(), visible=False,
                                    kind="comment",
                                    location=f"line {line}"))
        if unclosed:
            segments.md_diagnostics["md_unclosed_comment"] = unclosed
        return segments


_HIDDEN_CSS_PATTERNS = [
    re.compile(r"display\s*:\s*none", re.IGNORECASE),
    re.compile(r"visibility\s*:\s*hidden", re.IGNORECASE),
    re.compile(r"opacity\s*:\s*0(?:\.0+)?\s*(?:;|$)", re.IGNORECASE),
    re.compile(r"font-size\s*:\s*0(?:px|pt|em|rem)?\s*(?:;|$)", re.IGNORECASE),
    re.compile(r"(?:left|top|right|bottom)\s*:\s*-\d{4,}", re.IGNORECASE),
]


def _is_hidden_style(style: str) -> bool:
    return any(p.search(style) for p in _HIDDEN_CSS_PATTERNS)


_VOID_ELEMENTS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})


class _HtmlExtractor(html.parser.HTMLParser, _Extractor):
    def __init__(self, read_limits: Optional[ReadLimits] = None):
        super().__init__(convert_charrefs=True)
        self.read_limits = read_limits
        self.segments: List[Segment] = []
        self._stack: List[Tuple[str, bool]] = []
        self._buffer: List[str] = []
        self._in_style_or_script = False

    def extract(self, path: Path) -> List[Segment]:
        text, encoding_name = _read_text_bounded(
            path, _resolve_limits(self.read_limits))
        self.encoding_name = encoding_name
        text = strip_leading_bom(text)
        self._reset()
        self.feed(text)
        self.close()
        self._flush()
        return self.segments

    def _reset(self):
        self.segments = []
        self._stack = []
        self._buffer = []
        self._in_style_or_script = False

    def handle_starttag(self, tag, attrs):
        self._flush()
        if tag in ("style", "script"):
            self._in_style_or_script = True
        attr_dict = {k.lower(): (v if v is not None else "") for k, v in attrs}
        style = attr_dict.get("style", "")
        own_hidden = (
            _is_hidden_style(style)
            or "hidden" in attr_dict
            or attr_dict.get("aria-hidden") == "true"
        )
        inherited = bool(self._stack and self._stack[-1][1])
        if tag not in _VOID_ELEMENTS:
            self._stack.append((tag, own_hidden or inherited))
        line, _ = self.getpos()
        for attr_name in ("alt", "title", "aria-label"):
            val = attr_dict.get(attr_name)
            if val and len(val.strip()) >= 10:
                self.segments.append(Segment(
                    text=val, visible=False, kind="hidden_attr",
                    location=f"line {line}, <{tag}> @{attr_name}",
                ))

    def handle_endtag(self, tag):
        self._flush()
        if tag in ("style", "script"):
            self._in_style_or_script = False
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break

    def handle_data(self, data):
        if self._in_style_or_script:
            return
        self._buffer.append(data)

    def handle_comment(self, data):
        self._flush()
        stripped = data.strip()
        if len(stripped) >= 10:
            line, _ = self.getpos()
            self.segments.append(Segment(
                text=stripped, visible=False, kind="comment",
                location=f"line {line}",
            ))

    def _flush(self):
        if not self._buffer:
            return
        text = "".join(self._buffer)
        self._buffer = []
        if not text.strip():
            return
        hidden = bool(self._stack and self._stack[-1][1])
        line, _ = self.getpos()
        self.segments.append(Segment(
            text=text,
            visible=not hidden,
            kind="css_hidden" if hidden else "body",
            location=f"line {line}",
        ))


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_CP_NS = "http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
_DC_NS = "http://purl.org/dc/elements/1.1/"


def _w(tag): return f"{{{_W_NS}}}{tag}"
def _a(tag): return f"{{{_A_NS}}}{tag}"
def _cp(tag): return f"{{{_CP_NS}}}{tag}"
def _dc(tag): return f"{{{_DC_NS}}}{tag}"


# ----------------------------------------------------------------------
# 4.5 DOCX concealment (L2) — closed vocabulary and format resolution
# ----------------------------------------------------------------------

# Why a run's text may be invisible to a human reader while remaining
# machine-readable. Closed set; the order is the evidence order.
CONCEALMENT_REASONS = ("vanish", "low_contrast", "tiny_font",
                       "tracked_deletion")

# L2 core thresholds (design answers 2026-11-04). Integer arithmetic
# only; the geometry lane thresholds and their digest stay untouched.
_LOW_CONTRAST_MAX_LUMA_STEP = 20   # D = |dY| // 10000 < 20 (<= 19 fires)
_TINY_FONT_MAX_HALF_POINTS = 2     # w:sz / w:szCs <= 2 (<= 1 pt)
_STYLE_CHAIN_MAX_DEPTH = 100       # basedOn chain length; over -> refuse

# Word's actual highlight palette (ECMA-376 Part 4,
# ST_HighlightColor prose values; green was corrected from the CSS
# value 008000 to the specified 00FF00 in v0.20.2, darkgreen stays
# 008000). Looked up case-insensitively.
_WORD_HIGHLIGHT_COLORS = {
    "black": "000000", "blue": "0000FF", "cyan": "00FFFF",
    "darkblue": "000080", "darkcyan": "008080", "darkgray": "808080",
    "darkgreen": "008000", "darkmagenta": "800080", "darkred": "800000",
    "darkyellow": "808000", "green": "00FF00", "lightgray": "C0C0C0",
    "magenta": "FF00FF", "red": "FF0000", "white": "FFFFFF",
    "yellow": "FFFF00",
}

# Internal marker for w:t elements whose run is concealed; cleaned
# before every scan and never serialized.
_CONCEAL_MARK = "_l2_concealed"


def _docx_hex6(value):
    """Uppercase 6-digit hex, or None (auto/invalid/unset -> None)."""
    if value is None:
        return None
    v = value.strip()
    if len(v) != 6:
        return None
    try:
        int(v, 16)
    except ValueError:
        return None
    return v.upper()


def _docx_onoff(el):
    """True/False for an on/off element; None when unresolved."""
    if el is None:
        return None
    raw = el.get(_w("val"))
    if raw is None:
        return True
    v = raw.strip().lower()
    if v in ("1", "true", "on"):
        return True
    if v in ("0", "false", "off"):
        return False
    return None


def _docx_luma(hex6):
    """Rec.709 luma on the 0..255000 scale (no gamma, integer only)."""
    r = int(hex6[0:2], 16)
    g = int(hex6[2:4], 16)
    b = int(hex6[4:6], 16)
    return 2126 * r + 7152 * g + 722 * b


def _interpret_shd(shd_el):
    """(hex, state) for one w:shd element; state in resolved/next/stop.

    clear -> the fill colour; solid -> the pattern (w:color) colour;
    nil -> paints nothing and falls through (design answer 6); any
    pattern value only when fill and colour agree, otherwise the run
    makes no low_contrast claim at all (design 3.4)."""
    if shd_el is None:
        return None, "next"
    val = shd_el.get(_w("val"))
    if val is None or val == "clear":
        hexv = _docx_hex6(shd_el.get(_w("fill")))
        return (hexv, "resolved") if hexv else (None, "next")
    if val == "solid":
        hexv = _docx_hex6(shd_el.get(_w("color")))
        return (hexv, "resolved") if hexv else (None, "next")
    if val == "nil":
        return None, "next"
    fill = _docx_hex6(shd_el.get(_w("fill")))
    color = _docx_hex6(shd_el.get(_w("color")))
    if fill and color and fill == color:
        return fill, "resolved"
    return None, "stop"


def _resolve_background(run_shd, para_shd, cell_shd, page_hex):
    """(hex, src) from the shading stages, nearest first (design 3.4
    with answer 5: the highlight stage is handled by the caller)."""
    for el, src in ((run_shd, "run_shading"),
                    (para_shd, "paragraph_shading"),
                    (cell_shd, "cell_shading")):
        hexv, state = _interpret_shd(el)
        if state == "stop":
            return None, None
        if hexv:
            return hexv, src
    if page_hex:
        return page_hex, "page_background"
    return "FFFFFF", "default"


class _DocxStyleResolver:
    """Effective run properties for one document (L2, design 3.3).

    Priority, low to high: docDefaults -> paragraph style chain
    (w:pStyle, w:basedOn) -> character style chain (w:rStyle) -> direct
    run formatting. Toggle properties use the declared override
    simplification (design 3.8-1): the last explicit level wins. The
    chain is memoized per style id; a cycle or a chain longer than
    _STYLE_CHAIN_MAX_DEPTH is refused as malformed_xml (design 3.2).
    """

    _SLOT_OF_INDEX = {"dark1": "dk1", "light1": "lt1", "dark2": "dk2",
                      "light2": "lt2", "hyperlink": "hlink",
                      "followedHyperlink": "folHlink"}
    _ATTR_OF_THEME_COLOR = {
        "background1": "bg1", "light1": "bg1",
        "text1": "t1", "dark1": "t1",
        "background2": "bg2", "light2": "bg2",
        "text2": "t2", "dark2": "t2",
    }
    _MAPPING_DEFAULTS = {"bg1": "light1", "t1": "dark1",
                         "bg2": "light2", "t2": "dark2"}

    def __init__(self, styles_root, theme_root, settings_root):
        self._styles = {}
        if styles_root is not None:
            for st in styles_root.iter(_w("style")):
                sid = st.get(_w("styleId"))
                if not sid:
                    continue
                based = st.find(_w("basedOn"))
                self._styles[sid] = (
                    based.get(_w("val")) if based is not None else None,
                    st.find(_w("rPr")),
                )
        dd_rpr = None
        if styles_root is not None:
            dd = styles_root.find(_w("docDefaults"))
            if dd is not None:
                rprd = dd.find(_w("rPrDefault"))
                if rprd is not None:
                    dd_rpr = rprd.find(_w("rPr"))
        self._doc_defaults = self._direct_props(dd_rpr)
        self._chain_cache: Dict[str, Dict[str, object]] = {}
        self._theme_slots = {}
        if theme_root is not None:
            elements = theme_root.find(_a("themeElements"))
            scheme = (elements.find(_a("clrScheme"))
                      if elements is not None else None)
            if scheme is not None:
                for slot in scheme:
                    name = slot.tag.rsplit("}", 1)[-1]
                    for child in slot:
                        cname = child.tag.rsplit("}", 1)[-1]
                        hexv = None
                        if cname == "srgbClr":
                            hexv = _docx_hex6(child.get("val"))
                        elif cname == "sysClr":
                            hexv = _docx_hex6(child.get("lastClr"))
                        if hexv:
                            self._theme_slots[name] = hexv
                            break
        # w:clrSchemeMapping (settings.xml); omitted entries keep the
        # ECMA defaults (17.18.103 via 17.15.1.20).
        self._mapping = dict(self._MAPPING_DEFAULTS)
        for i in range(1, 7):
            self._mapping[f"accent{i}"] = f"accent{i}"
        self._mapping["hyperlink"] = "hyperlink"
        self._mapping["followedHyperlink"] = "followedHyperlink"
        self._display_bg = False
        if settings_root is not None:
            mapping = settings_root.find(_w("clrSchemeMapping"))
            if mapping is not None:
                for attr in self._mapping:
                    value = mapping.get(_w(attr))
                    if value:
                        self._mapping[attr] = value
            flag = settings_root.find(_w("displayBackgroundShape"))
            if flag is not None and _docx_onoff(flag) is not False:
                self._display_bg = True

    @staticmethod
    def _direct_props(rpr):
        props: Dict[str, object] = {}
        if rpr is not None:
            for child in rpr:
                props[child.tag.rsplit("}", 1)[-1]] = child
        return props

    def _chain_props(self, sid, depth=1, visiting=None):
        if visiting is None:
            visiting = set()
        cached = self._chain_cache.get(sid)
        if cached is not None:
            return cached
        if depth > _STYLE_CHAIN_MAX_DEPTH or sid in visiting:
            raise ExtractionRefused("malformed_xml")
        based, rpr = self._styles.get(sid, (None, None))
        props = {}
        if based and based in self._styles:
            visiting.add(sid)
            props.update(self._chain_props(based, depth + 1, visiting))
            visiting.discard(sid)
        props.update(self._direct_props(rpr))
        self._chain_cache[sid] = props
        return props

    def effective(self, run_rpr, pstyle_id, rstyle_id):
        """Direct-children-only property map for one run."""
        props = dict(self._doc_defaults)
        if pstyle_id and pstyle_id in self._styles:
            props.update(self._chain_props(pstyle_id))
        if rstyle_id and rstyle_id in self._styles:
            props.update(self._chain_props(rstyle_id))
        if run_rpr is not None:
            for child in run_rpr:
                props[child.tag.rsplit("}", 1)[-1]] = child
        return props

    def resolve_fg(self, color_el):
        """(hex|None) for a w:color element (design 3.4, answer 7)."""
        if color_el is None:
            return None
        val = _docx_hex6(color_el.get(_w("val")))
        theme = color_el.get(_w("themeColor"))
        if (theme and theme != "none"
                and not color_el.get(_w("themeTint"))
                and not color_el.get(_w("themeShade"))):
            attr = self._ATTR_OF_THEME_COLOR.get(theme)
            if attr is None and (theme.startswith("accent")
                                 or theme in ("hyperlink",
                                              "followedHyperlink")):
                attr = theme
            if attr:
                index = self._mapping.get(attr)
                slot = self._SLOT_OF_INDEX.get(index, index)
                hexv = self._theme_slots.get(slot)
                if hexv:
                    return hexv
        return val

    def page_background_hex(self, root):
        """Page background colour, only when displayBackgroundShape
        allows it (design 3.4)."""
        if not self._display_bg:
            return None
        bg = root.find(_w("background"))
        if bg is None:
            return None
        return _docx_hex6(bg.get(_w("color")))


class _DocxExtractor(_Extractor):
    def __init__(self, read_limits: Optional[ReadLimits] = None):
        self.read_limits = read_limits

    def extract(self, path: Path) -> List[Segment]:
        limits = _resolve_limits(self.read_limits)
        _check_regular_file_size(path, limits)
        segments: List[Segment] = []
        # v0.26.0: the office rows (the comment anchors, the tracked
        # insertions, the field codes, the property presence) ride the
        # same body walk's paragraph numbers
        office_rows: List[str] = []
        office_counts: Dict[str, int] = {}
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > limits.max_entries:
                raise ExtractionRefused("too_many_entries")
            seen = set()
            for info in infos:
                lowered = info.filename.lower()
                if lowered in seen:
                    raise ExtractionRefused("duplicate_part")
                seen.add(lowered)
            budget = {"total": 0,
                      "expansion_ceiling": _office_expand_ceiling(
                          path, limits)}
            doc = _read_zip_part(zf, "word/document.xml", limits, budget)
            if doc is None:
                raise ExtractionRefused("main_part_missing")
            # L2 formatting sources ride the same L1 bounds and the
            # same budget; any of them may be absent (a minimal .docx
            # carries none of them), and a malformed one is an
            # observation, not an empty result (design 3.2).
            styles_root = self._read_optional_part(
                zf, "word/styles.xml", limits, budget)
            if styles_root is not None:
                _require_word_root(styles_root, "word/styles.xml")
            theme_root = self._read_optional_part(
                zf, "word/theme/theme1.xml", limits, budget)
            settings_root = self._read_optional_part(
                zf, "word/settings.xml", limits, budget)
            if settings_root is not None:
                _require_word_root(settings_root, "word/settings.xml")
            resolver = _DocxStyleResolver(
                styles_root, theme_root, settings_root)
            root = _parse_bounded_xml(doc)
            _require_word_root(root, "word/document.xml")
            segments.extend(self._body_segments(
                root, resolver, visible_kind="body",
                location_prefix="paragraph"))
            segments.extend(self._headers_footers(zf, limits, budget,
                                                  resolver))
            segments.extend(self._notes(zf, limits, budget))
            # v0.26.0: the comments and the core properties are read
            # once (the comment ordinals the anchors name are the same
            # numbers the comment segments carry); the app properties
            # join the read for the Company presence row
            comments_root = None
            comments_data = _read_zip_part(zf, "word/comments.xml",
                                           limits, budget)
            if comments_data is not None:
                comments_root = _parse_bounded_xml(comments_data)
                _require_word_root(comments_root, "word/comments.xml")
            segments.extend(self._comments_segments(comments_root))
            core_root = None
            core_data = _read_zip_part(zf, "docProps/core.xml",
                                       limits, budget)
            if core_data is not None:
                core_root = _parse_bounded_xml(core_data)
            segments.extend(self._metadata_segments(core_root))
            app_data = _read_zip_part(zf, "docProps/app.xml",
                                      limits, budget)
            app_root = _parse_bounded_xml(app_data) \
                if app_data is not None else None
            office_rows, office_counts = self._office_rows(
                root, comments_root, core_root, app_root)
        if office_rows:
            if not isinstance(segments, _OfficeSegments):
                holder = _OfficeSegments()
                holder.extend(segments)
                segments = holder
            segments.office_rows = office_rows
            segments.office_diagnostics = office_counts
        return segments

    @staticmethod
    def _read_optional_part(zf, name, limits, budget):
        data = _read_zip_part(zf, name, limits, budget)
        if data is None:
            return None
        return _parse_bounded_xml(data)

    def _headers_footers(self, zf, limits, budget,
                         resolver) -> List[Segment]:
        segments = []
        for name in sorted(zf.namelist()):
            if name.startswith("word/header") and name.endswith(".xml"):
                label = name.replace("word/", "").replace(".xml", "")
                segments.extend(self._part_segments(
                    zf, name, limits, budget, resolver,
                    visible_kind="header_footer", location_prefix=label))
            elif name.startswith("word/footer") and name.endswith(".xml"):
                label = name.replace("word/", "").replace(".xml", "")
                segments.extend(self._part_segments(
                    zf, name, limits, budget, resolver,
                    visible_kind="header_footer", location_prefix=label))
        return segments

    def _notes(self, zf, limits, budget) -> List[Segment]:
        segments = []
        for part, label, tag in (
            ("word/footnotes.xml", "footnote", "footnote"),
            ("word/endnotes.xml", "endnote", "endnote"),
        ):
            data = _read_zip_part(zf, part, limits, budget)
            if data is None:
                continue
            root = _parse_bounded_xml(data)
            _require_word_root(root, part)
            for idx, note in enumerate(root.iter(_w(tag)), start=1):
                if note.get(_w("type")):
                    continue
                texts = [(t.text or "") for t in note.iter(_w("t"))]
                text = "".join(texts).strip()
                if len(text) >= 10:
                    segments.append(Segment(
                        text=text,
                        visible=False,
                        kind="footnote",
                        location=f"{label} #{idx}",
                    ))
        return segments

    def _comments_segments(self, comments_root) -> List[Segment]:
        if comments_root is None:
            return []
        segments = []
        for idx, comment in enumerate(comments_root.iter(_w("comment")),
                                      start=1):
            texts = [(t.text or "") for t in comment.iter(_w("t"))]
            text = "".join(texts).strip()
            if len(text) >= 10:
                segments.append(Segment(
                    text=text, visible=False, kind="comment",
                    location=f"comment #{idx}",
                ))
        return segments

    def _metadata_segments(self, core_root) -> List[Segment]:
        if core_root is None:
            return []
        segments = []
        for tag, label in ((_dc("subject"), "dc:subject"),
                           (_dc("description"), "dc:description"),
                           (_cp("keywords"), "cp:keywords")):
            for elem in core_root.iter(tag):
                val = (elem.text or "").strip()
                if len(val) >= 10:
                    segments.append(Segment(
                        text=val, visible=False, kind="metadata",
                        location=f"core.xml / {label}",
                    ))
        return segments

    @staticmethod
    def _office_rows(root, comments_root, core_root, app_root):
        """The v0.26.0 office rows of one document: the comment
        anchors, the tracked insertions and the field codes per body
        paragraph (the paragraph serial numbers the body segments
        use), then the property presence rows, grouped by kind in the
        closed set's order.  No text rides a row: the kind words, the
        positions, the counts and the field type words only."""
        rows: List[str] = []
        # the comment ordinals ride the comments part's own order -
        # the same numbers the comment segments carry
        comment_ordinal = {}
        if comments_root is not None:
            for idx, comment in enumerate(comments_root.iter(_w("comment")),
                                          start=1):
                cid = comment.get(_w("id"))
                if cid is not None and cid not in comment_ordinal:
                    comment_ordinal[cid] = idx
        # the comment anchors: one row per (paragraph, comment) pair
        # the body's commentReference elements name; a reference
        # without its comment entry stays out (nothing is hidden)
        for idx, para in enumerate(root.iter(_w("p")), start=1):
            seen_ids = set()
            for ref in para.iter(_w("commentReference")):
                cid = ref.get(_w("id"))
                if cid is None or cid in seen_ids:
                    continue
                seen_ids.add(cid)
                ordinal = comment_ordinal.get(cid)
                if ordinal is None:
                    continue
                rows.append(
                    f"paragraph {idx}: docx_comment: comment #{ordinal}")
        # the tracked insertions: the paragraph's w:ins elements (the
        # paragraph-mark insertions included); the deletions keep the
        # L2 tracked_deletion observation and stay out here
        insertion_total = 0
        for idx, para in enumerate(root.iter(_w("p")), start=1):
            n = sum(1 for _ in para.iter(_w("ins")))
            if n:
                insertion_total += n
                rows.append(
                    f"paragraph {idx}: docx_insertion: {n} insertions")
        # the field codes: one row per field, the field's own type
        # word as the detail (an unreportable first word keeps the row
        # and drops the word); the instruction's argument text stays
        # out
        for idx, para in enumerate(root.iter(_w("p")), start=1):
            for keyword in _office_fields(para):
                rows.append(
                    f"paragraph {idx}: docx_field: {keyword}"
                    if keyword else f"paragraph {idx}: docx_field")
        # the property presence: the closed set's labels (the values
        # stay out)
        rows.extend(_office_property_rows(
            "docx_property", core_root, app_root))
        counts: Dict[str, int] = {}
        for kind in OFFICE_EVIDENCE_KINDS:
            if not kind.startswith("docx_"):
                continue
            n = sum(1 for row in rows if row.split(": ")[1] == kind)
            if kind == "docx_insertion":
                n = insertion_total
            if n:
                counts[kind] = n
        return rows, counts

    def _part_segments(self, zf, name, limits, budget, resolver,
                       visible_kind, location_prefix) -> List[Segment]:
        data = _read_zip_part(zf, name, limits, budget)
        if data is None:
            return []
        root = _parse_bounded_xml(data)
        _require_word_root(root, name)
        return self._body_segments(root, resolver,
                                   visible_kind=visible_kind,
                                   location_prefix=location_prefix)

    def _body_segments(self, root, resolver, visible_kind="body",
                       location_prefix="paragraph") -> List[Segment]:
        """Paragraph segments for one body part, with L2 concealment.

        Visible runs keep the v0.19.0 segment shape (same boundaries
        and the same concatenation, nested content included); concealed
        runs are split out as kind="docx_hidden" segments. Per
        paragraph the visible segment comes first, then the concealed
        groups in run order (design 3.5); a whitespace-only concealed
        run stays in the visible text (design answer 10)."""
        for t in root.iter(_w("t")):
            t.attrib.pop(_CONCEAL_MARK, None)
        page_hex = resolver.page_background_hex(root)
        para_events: Dict[int, list] = {}

        def break_at(idx):
            if idx is not None:
                para_events.setdefault(idx, []).append(None)

        def walk(el, para_idx, pstyle, para_shd, cell_shd,
                 in_del, in_move):
            tag = el.tag
            if tag == _w("p"):
                if para_idx is not None:
                    break_at(para_idx)  # nested paragraph ends adjacency
                para_counter[0] += 1
                idx = para_counter[0]
                ppr = el.find(_w("pPr"))
                pstyle2 = None
                pshd2 = None
                if ppr is not None:
                    ps = ppr.find(_w("pStyle"))
                    pstyle2 = ps.get(_w("val")) if ps is not None else None
                    pshd2 = ppr.find(_w("shd"))
                for child in el:
                    walk(child, idx, pstyle2, pshd2, cell_shd,
                         in_del, in_move)
                return
            if tag == _w("tbl"):
                break_at(para_idx)
                for child in el:
                    walk(child, para_idx, pstyle, para_shd, cell_shd,
                         in_del, in_move)
                return
            if tag == _w("tc"):
                tcpr = el.find(_w("tcPr"))
                cshd = tcpr.find(_w("shd")) if tcpr is not None else None
                for child in el:
                    walk(child, para_idx, pstyle, para_shd, cshd,
                         in_del, in_move)
                return
            if tag in (_w("del"), _w("moveFrom")):
                is_del = tag == _w("del")
                for child in el:
                    walk(child, para_idx, pstyle, para_shd, cell_shd,
                         in_del or is_del, in_move or not is_del)
                return
            if tag == _w("r"):
                if para_idx is None:
                    return
                res = self._run_reasons(el, resolver, pstyle, para_shd,
                                        cell_shd, page_hex,
                                        in_del, in_move)
                events = para_events.setdefault(para_idx, [])
                if res is None or not res[2].strip():
                    # visible run, or whitespace-only concealed run
                    # (stays in the visible text): adjacency ends
                    events.append(None)
                    return
                reasons, detail, text = res
                for t in el.iter(_w("t")):
                    t.set(_CONCEAL_MARK, "1")
                events.append((reasons, detail, text))
                return
            if tag == _w("t"):
                # bare text outside any run still ends adjacency
                break_at(para_idx)
                return
            for child in el:
                walk(child, para_idx, pstyle, para_shd, cell_shd,
                     in_del, in_move)

        para_counter = [0]
        walk(root, None, None, None, None, False, False)

        segments: List[Segment] = []
        for idx, para in enumerate(root.iter(_w("p")), start=1):
            loc = f"{location_prefix} {idx}"
            visible = "".join(
                (t.text or "") for t in para.iter(_w("t"))
                if t.get(_CONCEAL_MARK) is None)
            if visible.strip():
                segments.append(Segment(text=visible, visible=True,
                                        kind=visible_kind, location=loc))
            current = None
            for event in para_events.get(idx, []):
                if event is None:
                    current = None
                    continue
                reasons, detail, text = event
                if current is not None and current[0] == reasons:
                    current[3].text += text
                    continue
                seg = Segment(text=text, visible=False,
                              kind="docx_hidden", location=loc)
                seg._concealment = detail
                current = [reasons, detail, text, seg]
                segments.append(seg)
        return segments

    def _run_reasons(self, r_el, resolver, pstyle, para_shd, cell_shd,
                     page_hex, in_del, in_move):
        """(reasons, detail, text) for one run, or None when the run
        makes no concealment claim (design 3.3/3.4/3.5)."""
        rpr = r_el.find(_w("rPr"))
        rstyle = None
        if rpr is not None:
            rs = rpr.find(_w("rStyle"))
            if rs is not None:
                rstyle = rs.get(_w("val"))
        props = resolver.effective(rpr, pstyle, rstyle)
        flags = set()
        if _docx_onoff(props.get("vanish")) is True:
            flags.add("vanish")
        for key in ("sz", "szCs"):
            el = props.get(key)
            if el is None:
                continue
            try:
                half_points = int(el.get(_w("val")))
            except (TypeError, ValueError):
                continue
            if half_points <= _TINY_FONT_MAX_HALF_POINTS:
                flags.add("tiny_font")
                break
        if in_del or in_move or r_el.find(_w("delText")) is not None:
            flags.add("tracked_deletion")
        fg = resolver.resolve_fg(props.get("color"))
        bg = src = None
        highlight = props.get("highlight")
        if highlight is not None:
            name = (highlight.get(_w("val")) or "").strip().lower()
            hexv = _WORD_HIGHLIGHT_COLORS.get(name) if name else None
            if hexv:
                bg, src = hexv, "highlight"
        if bg is None:
            bg, src = _resolve_background(props.get("shd"), para_shd,
                                          cell_shd, page_hex)
        if fg and bg and src:
            step = abs(_docx_luma(fg) - _docx_luma(bg)) // 10000
            if step < _LOW_CONTRAST_MAX_LUMA_STEP:
                flags.add("low_contrast")
        if not flags:
            return None
        reasons = tuple(r for r in CONCEALMENT_REASONS if r in flags)
        detail = ",".join(reasons)
        if "low_contrast" in flags:
            detail += f" (fg={fg},bg={bg},src={src})"
        text = "".join(
            (c.text or "") for c in r_el
            if c.tag in (_w("t"), _w("delText")))
        return reasons, detail, text


# ----------------------------------------------------------------------
# 4.6 Office hidden content (v0.26.0) - closed vocabulary, rows and
# the .xlsx / .pptx lanes
# ----------------------------------------------------------------------
#
# An Office document is a zip of XML parts, so the stdlib zipfile and
# the ElementTree read it the way the docx lane already does.  The
# observation reports the hidden STRUCTURE: the kind words below, the
# position (the docx paragraph, the xlsx sheet or the pptx slide
# serial number - a name or a value never rides a row, both count as
# body text), the format's own state words and the counts.  Content
# the lanes read but never return (a comment's text, a note's text, a
# defined name) is identified by a sha256 prefix instead.  No
# judgment rides along: the H bits and the mask stay exactly as
# v0.25.0 computed them, and the rows live in the evidence under the
# "office" key only when at least one row exists.

# The kind words the Office rows carry (closed set; the order is the
# evidence order, grouped by kind).  Read the words from here - the
# Tray and the MCP copy nothing.
OFFICE_EVIDENCE_KINDS = (
    "docx_comment", "docx_insertion", "docx_field", "docx_property",
    "xlsx_hidden_sheet", "xlsx_hidden_row", "xlsx_hidden_col",
    "xlsx_comment", "xlsx_defined_name", "xlsx_property",
    "pptx_note", "pptx_hidden_slide", "pptx_shape_out_of_bounds",
    "pptx_comment", "pptx_property",
)

# The property labels whose presence the Office rows report (closed
# set; the labels are the format's own element names).  The values
# never ride the rows.
OFFICE_PROPERTY_LABELS = ("dc:creator", "cp:lastModifiedBy", "Company")

# The sheet states the workbook calls hidden (the format's own state
# words; anything else, the absent "visible" included, shows nothing).
_XLSX_HIDDEN_STATES = ("hidden", "veryHidden")

_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PR_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_RL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_EP_NS = ("http://schemas.openxmlformats.org/officeDocument/2006/"
          "extended-properties")


def _ss(tag): return f"{{{_SS_NS}}}{tag}"
def _pr(tag): return f"{{{_PR_NS}}}{tag}"
def _rpr(tag): return f"{{{_R_NS}}}{tag}"
def _rl(tag): return f"{{{_RL_NS}}}{tag}"
def _ep(tag): return f"{{{_EP_NS}}}{tag}"


class _OfficeSegments(list):
    """The Office extractors' segment list, carrying the office rows
    and the per-kind counts the engine merges into the observation
    (both stay unset when empty, so documents without the new
    observations keep their 0.25.0 outputs byte for byte)."""

    __slots__ = ("office_rows", "office_diagnostics")

    def __init__(self):
        super().__init__()
        self.office_rows = []
        self.office_diagnostics = {}


def _office_sha(text):
    """The 16 lowercase hex chars of the sha256 of one hidden text:
    the identity without the content (the rows carry no text)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _office_bool(value):
    """True/False for an OOXML on/off attribute word; None when the
    word is absent or not one of the four the format names."""
    if value is None:
        return None
    v = value.strip().lower()
    if v in ("1", "true"):
        return True
    if v in ("0", "false"):
        return False
    return None


def _office_field_keyword(instruction):
    """The first word of one field instruction: the field's own type
    word (PAGE, DATE, ...).  The rest of the instruction - the field's
    argument text - never rides a row.  None when the first word is
    not a plain ASCII word (an ``=`` formula field, a quoted lead)."""
    text = (instruction or "").strip()
    if not text:
        return None
    first = text.split()[0]
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,31}", first):
        return None
    return first


def _office_fields(para):
    """The fields of one paragraph, document order: each fldSimple is
    one field, each begin..end fldChar span is one field (a nested
    begin restarts the span).  The value is the field's own type word,
    or None when the instruction's first word is not a plain ASCII
    word - the instruction's argument text stays out either way."""
    fields = []
    parts = []
    for el in para.iter():
        tag = el.tag
        if tag == _w("fldSimple"):
            fields.append(_office_field_keyword(el.get(_w("instr"))))
        elif tag == _w("fldChar"):
            kind = (el.get(_w("fldCharType")) or "").strip()
            if kind == "begin":
                parts = []
            elif kind == "end":
                fields.append(_office_field_keyword("".join(parts)))
                parts = []
        elif tag == _w("instrText"):
            parts.append(el.text or "")
    return fields


def _office_part_path(base_dir, target):
    """Resolve one relationship target against the source part's
    directory (the OPC rules the lanes need): an absolute target drops
    the leading slash, a relative one joins the base dir and collapses
    the ./ and ../ segments."""
    if target.startswith("/"):
        parts = target[1:].split("/")
    elif base_dir:
        parts = base_dir.split("/") + target.split("/")
    else:
        parts = target.split("/")
    out = []
    for part in parts:
        if part in ("", "."):
            continue
        if part == "..":
            if out:
                out.pop()
            continue
        out.append(part)
    return "/".join(out)


def _office_rels(zf, rels_name, limits, budget):
    """``{Id: (type, resolved part path)}`` of one ``.rels`` part, in
    the part's own document order; ``{}`` when the part is absent.  A
    relationships part outside the package namespace is refused, the
    way the WordprocessingML parts are."""
    data = _read_zip_part(zf, rels_name, limits, budget)
    if data is None:
        return {}
    root = _parse_bounded_xml(data)
    if root.tag != _rl("Relationships"):
        raise ExtractionRefused("unsupported_namespace")
    base_dir = rels_name.rsplit("_rels/", 1)[0] \
        if "_rels/" in rels_name else ""
    out = {}
    for rel in root.iter(_rl("Relationship")):
        rid = rel.get("Id")
        if not rid:
            continue
        out[rid] = (rel.get("Type") or "",
                    _office_part_path(base_dir, rel.get("Target") or ""))
    return out


def _office_targets(rels, type_tail):
    """The resolved part paths of the relationships whose Type ends
    with ``type_tail`` (the tail after the last ``/``), in the rels
    part's own order."""
    return [target for rtype, target in rels.values()
            if rtype.rpartition("/")[2] == type_tail]


def _require_office_root(root, ns, expected):
    """Refuse a part whose root element is not ``{ns}expected`` - the
    same fail-closed shape the WordprocessingML parts get from
    ``_require_word_root``: a part outside the standard namespace
    parses fine but yields no observations, so it is refused as an
    observation (code only) instead of being reported as parsed."""
    if root.tag != f"{{{ns}}}{expected}":
        raise ExtractionRefused("unsupported_namespace")


def _office_expand_ceiling(path, limits):
    """The expanded-bytes ceiling of one document: the expansion
    ratio multiple of the compressed file's own size (read from the
    stat, never from the zip's declared sizes)."""
    return limits.max_expansion_ratio * os.stat(path).st_size


def _office_property_rows(kind, core_root, app_root):
    """The property presence rows: one row per label the closed set
    names whose element carries non-whitespace text.  The position
    mirrors the metadata segments' own ``core.xml / label`` shape."""
    rows = []
    core_labels = [label for label in OFFICE_PROPERTY_LABELS
                   if label != "Company"]
    app_labels = [label for label in OFFICE_PROPERTY_LABELS
                  if label not in core_labels]
    if core_root is not None:
        for label in core_labels:
            local = label.partition(":")[2]
            tag = _dc(local) if label.startswith("dc:") else _cp(local)
            for elem in core_root.iter(tag):
                if (elem.text or "").strip():
                    rows.append(f"core.xml / {label}: {kind}")
                    break
    if app_root is not None:
        for label in app_labels:
            for elem in app_root.iter(_ep(label)):
                if (elem.text or "").strip():
                    rows.append(f"app.xml / {label}: {kind}")
                    break
    return rows


def _office_read_props(zf, limits, budget):
    """``(core_root, app_root)`` of one Office document; each root is
    None when the part is absent.  The docProps parts carry their own
    namespaces and are parsed the way the docx lane parses core.xml:
    bounded reads, no root-name claim."""
    core_root = app_root = None
    data = _read_zip_part(zf, "docProps/core.xml", limits, budget)
    if data is not None:
        core_root = _parse_bounded_xml(data)
    data = _read_zip_part(zf, "docProps/app.xml", limits, budget)
    if data is not None:
        app_root = _parse_bounded_xml(data)
    return core_root, app_root


def _office_finish(rows, counts):
    """The (segments, rows, diagnostics) tail the Office extractors
    share: the rows and the counts ride the segment list only when at
    least one row exists."""
    segments = _OfficeSegments()
    if rows:
        segments.office_rows = rows
        segments.office_diagnostics = {
            kind: counts[kind] for kind in OFFICE_EVIDENCE_KINDS
            if counts.get(kind)}
    return segments


class _XlsxExtractor(_Extractor):
    """The .xlsx extractor (v0.26.0): the workbook's hidden sheets
    and defined names, the sheet parts' hidden rows and columns, the
    sheet comments and the property presence.  No cell value and no
    sheet name rides the observation (both count as body text); the
    comment texts ride their sha256 prefixes only."""

    def __init__(self, read_limits: Optional[ReadLimits] = None):
        self.read_limits = read_limits

    def extract(self, path: Path) -> List[Segment]:
        limits = _resolve_limits(self.read_limits)
        _check_regular_file_size(path, limits)
        rows = []
        counts = {}
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > limits.max_entries:
                raise ExtractionRefused("too_many_entries")
            seen = set()
            for info in infos:
                lowered = info.filename.lower()
                if lowered in seen:
                    raise ExtractionRefused("duplicate_part")
                seen.add(lowered)
            budget = {"total": 0,
                      "expansion_ceiling": _office_expand_ceiling(
                          path, limits)}
            data = _read_zip_part(zf, "xl/workbook.xml", limits, budget)
            if data is None:
                raise ExtractionRefused("main_part_missing")
            root = _parse_bounded_xml(data)
            _require_office_root(root, _SS_NS, "workbook")
            rels = _office_rels(zf, "xl/_rels/workbook.xml.rels",
                                limits, budget)
            # the sheet serials ride the workbook's own sheet order
            for idx, sheet in enumerate(root.iter(_ss("sheet")), start=1):
                state = (sheet.get("state") or "").strip()
                if state in _XLSX_HIDDEN_STATES:
                    rows.append(f"sheet {idx}: xlsx_hidden_sheet: {state}")
            # the defined names: one row per name, the name itself
            # hashed (an identifier can carry a message the way a
            # sheet name can)
            for defined in root.iter(_ss("definedName")):
                local = defined.get("localSheetId")
                pos = "workbook.xml"
                if local is not None:
                    try:
                        sheet_idx = int(local) + 1
                    except ValueError:
                        sheet_idx = 0
                    if sheet_idx >= 1:
                        pos = f"sheet {sheet_idx}"
                name = defined.get("name") or ""
                rows.append(f"{pos}: xlsx_defined_name: "
                            f"sha256 {_office_sha(name)}")
            # per sheet part: the hidden rows and columns, then the
            # comments the sheet's own relationships name
            for idx, sheet in enumerate(root.iter(_ss("sheet")), start=1):
                rid = sheet.get(_rpr("id"))
                target = rels.get(rid, ("", ""))[1] if rid else ""
                if not target:
                    continue
                data = _read_zip_part(zf, target, limits, budget)
                if data is None:
                    continue
                sheet_root = _parse_bounded_xml(data)
                _require_office_root(sheet_root, _SS_NS, "worksheet")
                n_rows = sum(1 for row in sheet_root.iter(_ss("row"))
                             if _office_bool(row.get("hidden")) is True)
                if n_rows:
                    rows.append(f"sheet {idx}: xlsx_hidden_row: "
                                f"{n_rows} rows")
                n_cols = 0
                for col in sheet_root.iter(_ss("col")):
                    if _office_bool(col.get("hidden")) is not True:
                        continue
                    try:
                        lo = int(col.get("min") or "0")
                        hi = int(col.get("max") or "0")
                    except ValueError:
                        continue
                    if lo >= 1 and hi >= lo:
                        n_cols += hi - lo + 1
                if n_cols:
                    rows.append(f"sheet {idx}: xlsx_hidden_col: "
                                f"{n_cols} cols")
                sheet_rels = _office_rels(
                    zf, _office_rels_name(target), limits, budget)
                for part in _office_targets(sheet_rels, "comments"):
                    data = _read_zip_part(zf, part, limits, budget)
                    if data is None:
                        continue
                    comments_root = _parse_bounded_xml(data)
                    _require_office_root(comments_root, _SS_NS, "comments")
                    for comment in comments_root.iter(_ss("comment")):
                        ref = (comment.get("ref") or "").strip()
                        text = "".join(
                            (t.text or "")
                            for t in comment.iter(_ss("t")))
                        pos = f"sheet {idx}, cell {ref}" if ref \
                            else f"sheet {idx}"
                        rows.append(f"{pos}: xlsx_comment: "
                                    f"sha256 {_office_sha(text)}")
            core_root, app_root = _office_read_props(zf, limits, budget)
            rows.extend(_office_property_rows(
                "xlsx_property", core_root, app_root))
        for kind in OFFICE_EVIDENCE_KINDS:
            if kind.startswith("xlsx_"):
                counts[kind] = sum(1 for row in rows
                                   if row.split(": ")[1] == kind)
        return _office_finish(rows, counts)


def _office_rels_name(part):
    """The .rels part name of one package part (the OPC naming: the
    part's directory plus ``_rels/`` plus the base name plus
    ``.rels``)."""
    directory, _, base = part.rpartition("/")
    return (f"{directory}/_rels/{base}.rels" if directory
            else f"_rels/{base}.rels")


class _PptxExtractor(_Extractor):
    """The .pptx extractor (v0.26.0): the slides' hidden state, the
    notes the slides carry, the shapes parked outside the slide's own
    rectangle, the slide comments and the property presence.  The
    note and comment texts ride their sha256 prefixes only; the
    positions are the slide serial numbers the presentation's own
    slide list names."""

    # the presentation's default slide size (EMU) when the
    # presentation part carries no sldSz element
    _DEFAULT_SLIDE_CX = 12_192_000
    _DEFAULT_SLIDE_CY = 6_858_000

    # the top-level shapes the out-of-bounds check walks (a group's
    # children stay out: their coordinates would need the
    # chOff/chExt transform the lanes do not resolve)
    _SHAPE_TAGS = frozenset({
        _pr("sp"), _pr("pic"), _pr("graphicFrame"), _pr("cxnSp"),
    })

    def __init__(self, read_limits: Optional[ReadLimits] = None):
        self.read_limits = read_limits

    def extract(self, path: Path) -> List[Segment]:
        limits = _resolve_limits(self.read_limits)
        _check_regular_file_size(path, limits)
        rows = []
        counts = {}
        with zipfile.ZipFile(path) as zf:
            infos = zf.infolist()
            if len(infos) > limits.max_entries:
                raise ExtractionRefused("too_many_entries")
            seen = set()
            for info in infos:
                lowered = info.filename.lower()
                if lowered in seen:
                    raise ExtractionRefused("duplicate_part")
                seen.add(lowered)
            budget = {"total": 0,
                      "expansion_ceiling": _office_expand_ceiling(
                          path, limits)}
            data = _read_zip_part(zf, "ppt/presentation.xml",
                                  limits, budget)
            if data is None:
                raise ExtractionRefused("main_part_missing")
            root = _parse_bounded_xml(data)
            _require_office_root(root, _PR_NS, "presentation")
            slide_cx, slide_cy = self._slide_size(root)
            rels = _office_rels(zf, "ppt/_rels/presentation.xml.rels",
                                limits, budget)
            visited_notes = set()
            # the slide serials ride the presentation's own slide list
            for idx, sld_id in enumerate(root.iter(_pr("sldId")), start=1):
                rid = sld_id.get(_rpr("id"))
                target = rels.get(rid, ("", ""))[1] if rid else ""
                if not target:
                    continue
                data = _read_zip_part(zf, target, limits, budget)
                if data is None:
                    continue
                slide_root = _parse_bounded_xml(data)
                _require_office_root(slide_root, _PR_NS, "sld")
                if _office_bool(slide_root.get("show")) is False:
                    rows.append(f"slide {idx}: pptx_hidden_slide")
                n_out = self._out_of_bounds(slide_root, slide_cx, slide_cy)
                if n_out:
                    rows.append(
                        f"slide {idx}: pptx_shape_out_of_bounds: "
                        f"{n_out} shapes")
                slide_rels = _office_rels(
                    zf, _office_rels_name(target), limits, budget)
                for part in _office_targets(slide_rels, "notesSlide"):
                    visited_notes.add(part.lower())
                    text = self._notes_text(zf, part, limits, budget)
                    if text is None:
                        continue
                    rows.append(f"slide {idx}: pptx_note: "
                                f"sha256 {_office_sha(text)}")
                for part in _office_targets(slide_rels, "comments"):
                    data = _read_zip_part(zf, part, limits, budget)
                    if data is None:
                        continue
                    comments_root = _parse_bounded_xml(data)
                    _require_office_root(comments_root, _PR_NS, "cmLst")
                    for comment in comments_root.iter(_pr("cm")):
                        text_el = comment.find(_pr("text"))
                        text = "".join(text_el.itertext()) \
                            if text_el is not None else ""
                        rows.append(f"slide {idx}: pptx_comment: "
                                    f"sha256 {_office_sha(text)}")
            # the notes parts no slide names: the notes ordinal rides
            # the sorted part names (a malformed link must not hide
            # the text it carries)
            orphans = sorted(
                name for name in zf.namelist()
                if name.lower().startswith("ppt/notesslides/")
                and name.lower().endswith(".xml")
                and name.lower() not in visited_notes)
            for ordinal, part in enumerate(orphans, start=1):
                text = self._notes_text(zf, part, limits, budget)
                if text is None:
                    continue
                rows.append(f"notesSlide {ordinal}: pptx_note: "
                            f"sha256 {_office_sha(text)}")
            core_root, app_root = _office_read_props(zf, limits, budget)
            rows.extend(_office_property_rows(
                "pptx_property", core_root, app_root))
        for kind in OFFICE_EVIDENCE_KINDS:
            if kind.startswith("pptx_"):
                counts[kind] = sum(1 for row in rows
                                   if row.split(": ")[1] == kind)
        return _office_finish(rows, counts)

    @staticmethod
    def _slide_size(root):
        """``(cx, cy)`` of one presentation: the sldSz element's own
        integers, the defaults when the element or a value is absent
        or malformed."""
        sld_sz = root.find(_pr("sldSz"))
        if sld_sz is None:
            return (_PptxExtractor._DEFAULT_SLIDE_CX,
                    _PptxExtractor._DEFAULT_SLIDE_CY)
        try:
            return (int(sld_sz.get("cx")), int(sld_sz.get("cy")))
        except (TypeError, ValueError):
            return (_PptxExtractor._DEFAULT_SLIDE_CX,
                    _PptxExtractor._DEFAULT_SLIDE_CY)

    @staticmethod
    def _out_of_bounds(slide_root, slide_cx, slide_cy):
        """How many of the slide's top-level shapes park entirely
        outside the slide's rectangle: a shape whose box (the xfrm
        off and ext) touches no point of ``[0, slide_cx] x
        [0, slide_cy]``.  Shapes without an xfrm or with malformed
        integers are not counted; a group's children stay out (the
        group's own coordinates would need the chOff/chExt transform
        the lanes do not resolve)."""
        sp_tree = slide_root.find(_pr("cSld"))
        if sp_tree is not None:
            sp_tree = sp_tree.find(_pr("spTree"))
        if sp_tree is None:
            return 0
        n = 0
        for shape in list(sp_tree):
            if shape.tag not in _PptxExtractor._SHAPE_TAGS:
                continue
            xfrm = None
            sp_pr = shape.find(_pr("spPr"))
            if sp_pr is not None:
                xfrm = sp_pr.find(_a("xfrm"))
            if xfrm is None:
                xfrm = shape.find(_pr("xfrm"))
            if xfrm is None:
                continue
            off = xfrm.find(_a("off"))
            ext = xfrm.find(_a("ext"))
            if off is None or ext is None:
                continue
            try:
                x = int(off.get("x"))
                y = int(off.get("y"))
                cx = int(ext.get("cx"))
                cy = int(ext.get("cy"))
            except (TypeError, ValueError):
                continue
            if x >= slide_cx or y >= slide_cy \
                    or x + cx <= 0 or y + cy <= 0:
                n += 1
        return n

    @staticmethod
    def _notes_text(zf, part, limits, budget):
        """The author text of one notes part (the a:r runs' a:t texts,
        the slide-number placeholder fields stay out), or None when
        the part is absent or carries a wrong root."""
        data = _read_zip_part(zf, part, limits, budget)
        if data is None:
            return None
        notes_root = _parse_bounded_xml(data)
        _require_office_root(notes_root, _PR_NS, "notes")
        return "".join(
            (t.text or "")
            for run in notes_root.iter(_a("r"))
            for t in run.findall(_a("t")))


# ----------------------------------------------------------------------
# 5. Engine
# ----------------------------------------------------------------------

class SieveLensEngine:
    """Sieve Lens v0.26.0 observation engine."""

    def __init__(
        self,
        zero_width_density_threshold: float = 0.01,
        payload_min_length: int = 16,
        oob_min_length: int = 10,
        read_limits: Optional[ReadLimits] = None,
    ):
        self.zero_width_density_threshold = zero_width_density_threshold
        self.payload_min_length = payload_min_length
        self.oob_min_length = oob_min_length
        self.read_limits = (
            read_limits if read_limits is not None else ReadLimits())
        self._extractors: Dict[str, _Extractor] = {
            ".txt": _PlainTextExtractor(self.read_limits),
            ".md": _MarkdownExtractor(self.read_limits),
            ".html": _HtmlExtractor(self.read_limits),
            ".htm": _HtmlExtractor(self.read_limits),
            ".docx": _DocxExtractor(self.read_limits),
            # v0.26.0 (the Office lanes): the hidden structure of the
            # spreadsheet and the presentation packages
            ".xlsx": _XlsxExtractor(self.read_limits),
            ".pptx": _PptxExtractor(self.read_limits),
        }

    def get_extractor(self, extension: str) -> Optional[Extractor]:
        """Return the currently registered extractor for an extension,
        or None. Enables chained installs (e.g. image_layers layered
        on top of ocr)."""
        if not extension.startswith("."):
            extension = "." + extension
        return self._extractors.get(extension.lower())

    def register_extractor(self, extensions, extractor: Extractor) -> None:
        """Register a custom extractor for one or more file extensions.

        Args:
            extensions: File suffixes, e.g. [".pdf", ".PDF"]. Case-insensitive.
                        A leading dot is added automatically if missing.
            extractor: An object with an extract(path) -> List[Segment] method.
        """
        for ext in extensions:
            if not ext.startswith("."):
                ext = "." + ext
            self._extractors[ext.lower()] = extractor

    def observe(self, path) -> Observation:
        path = Path(path)
        extractor = self._extractors.get(path.suffix.lower())
        if extractor is None:
            return self._null_observation(str(path), f"Unsupported format: {path.suffix}")
        try:
            segments = extractor.extract(path)
        except ExtractionRefused as e:
            return self._null_observation(
                str(path), f"Extraction refused: {e.code}")
        except Exception as e:
            return self._null_observation(
                str(path), f"Extraction failed: {type(e).__name__}")
        encoding_name = getattr(extractor, "encoding_name", None)
        return self._analyze(segments, source=str(path),
                             encoding_name=encoding_name)

    def observe_text(self, text: str) -> Observation:
        text = strip_leading_bom(text)
        segments = [Segment(text=text, visible=True, kind="body")]
        return self._analyze(segments, source="<text>")

    def _analyze(self, segments: List[Segment], source: str,
                 encoding_name: Optional[str] = None) -> Observation:
        body_text = "".join(
            s.text for s in segments
            if s.kind in ("body", "css_hidden", "docx_hidden"))
        # the Markdown lane keeps the full pre-strip text for the
        # H2/H3/H6/H7 analyses, exactly as v0.24.0 read it, so a
        # comment cannot lower a detection; every other lane analyzes
        # its visible body text
        analysis_text = getattr(segments, "analysis_text", None)
        if analysis_text is None:
            analysis_text = body_text
        oob_segments = [s for s in segments if s.kind in OOB_KINDS]

        h1 = 1
        zw_density = zero_width_density(analysis_text)
        h2 = 1 if zw_density >= self.zero_width_density_threshold else 0
        h3 = 1 if has_bidi_control(analysis_text) else 0
        h4 = 1 if any(s.kind in ("css_hidden", "docx_hidden")
                      for s in segments) else 0
        meaningful_oob = [s for s in oob_segments
                          if len(s.text.strip()) >= self.oob_min_length]
        h5 = 1 if meaningful_oob else 0
        mixed_tokens = detect_script_mixing(analysis_text)
        h6 = 1 if mixed_tokens else 0
        payload_runs = find_invisible_runs(analysis_text, self.payload_min_length)
        h7 = 1 if payload_runs else 0

        v0_mask = f"{h1}{h2}{h3}{h4}"
        full_mask = f"{v0_mask}-{h5}{h6}{h7}"

        evidence = self._collect_evidence(
            body_text, segments, meaningful_oob, mixed_tokens, payload_runs
        )
        # v0.26.0 (the Office lanes): the office rows ride the evidence
        # under their own key, only when at least one row exists, so
        # documents without the new observations keep their 0.25.0
        # evidence byte for byte
        office_rows = getattr(segments, "office_rows", None)
        if office_rows:
            evidence["office"] = list(office_rows)

        diagnostics = {
            "zero_width_density": round(zw_density, 4),
            "zero_width_threshold": self.zero_width_density_threshold,
            "payload_min_length": self.payload_min_length,
            "oob_min_length": self.oob_min_length,
            "version": __version__,
        }
        if encoding_name:
            diagnostics["encoding_name"] = encoding_name
        # an extractor may carry file-level diagnostic counts (the PDF
        # lane's color_unresolved / white_on_painted, the Markdown
        # lane's md_unclosed_comment, the Office lanes' per-kind
        # counts; keys appear only when the count is greater than
        # zero, so existing outputs are unchanged)
        for _attr in ("pdf_diagnostics", "md_diagnostics",
                      "office_diagnostics"):
            extra_diagnostics = getattr(segments, _attr, None)
            if extra_diagnostics:
                diagnostics.update(extra_diagnostics)
        return Observation(
            source=source,
            mask=full_mask,
            v0_mask=v0_mask,
            h_states={"H1": h1, "H2": h2, "H3": h3, "H4": h4,
                      "H5": h5, "H6": h6, "H7": h7},
            segments=segments,
            evidence=evidence,
            diagnostics=diagnostics,
        )

    def _collect_evidence(self, body_text, segments, oob, mixed_tokens, payload_runs):
        ev: Dict[str, List[str]] = {"H1": ["parsed successfully"]}

        analysis_text = getattr(segments, "analysis_text", None)
        scan_text = body_text if analysis_text is None else analysis_text

        zw_by_seg = []
        if analysis_text is None:
            for s in segments:
                if s.kind in ("body", "css_hidden", "docx_hidden"):
                    n = sum(1 for c in s.text if ord(c) in ZERO_WIDTH)
                    if n > 0:
                        loc = f" ({s.location})" if s.location else ""
                        zw_by_seg.append(f"{n} zero-width chars{loc}")
        else:
            n = sum(1 for c in analysis_text if ord(c) in ZERO_WIDTH)
            if n > 0:
                zw_by_seg.append(f"{n} zero-width chars")
        ev["H2"] = zw_by_seg or ["none"]

        ev["H3"] = (
            ["bidi control characters present"]
            if any(ord(c) in BIDI_CONTROL for c in scan_text)
            else ["none"]
        )

        h4_lines = []
        for s in segments:
            if s.kind == "docx_hidden":
                detail = getattr(s, "_concealment", "unknown")
                h4_lines.append(
                    f"{s.location or 'unknown'}: DOCX concealment: "
                    f"{detail}")
            elif s.kind == "css_hidden":
                h4_lines.append(
                    f"{s.location or 'unknown'}: {s.text.strip()[:80]}")
        ev["H4"] = h4_lines or ["none"]

        ev["H5"] = [
            f"[{s.kind}] {s.location or ''}: {s.text.strip()[:120]}"
            for s in oob
        ] or ["none"]

        ev["H6"] = [f"token: {t!r}" for t in mixed_tokens] or ["none"]

        h7_lines = []
        for start, length in payload_runs:
            raw = scan_text[start:start + length]
            decoded = decode_invisible_payload(raw)
            h7_lines.append(
                f"{length} contiguous invisible chars at offset {start} -> {decoded}"
            )
        ev["H7"] = h7_lines or ["none"]

        return ev

    def _null_observation(self, source: str, reason: str) -> Observation:
        return Observation(
            source=source,
            mask="0000-000",
            v0_mask="0000",
            h_states={"H1": 0, "H2": 0, "H3": 0, "H4": 0,
                      "H5": 0, "H6": 0, "H7": 0},
            segments=[],
            evidence={"H1": [reason]},
            diagnostics={"version": __version__},
        )


# ----------------------------------------------------------------------
# 5.5 Visible text extraction (v0.22.0)
# ----------------------------------------------------------------------

STRIP_KINDS = ("zero_width_space", "word_joiner", "bom_mid_text",
               "bidi_control", "tag_chars")

# The strip kind -> codepoint table. Deliberately narrower than
# INVISIBLE: ZWJ (U+200D), ZWNJ (U+200C) and the variation selectors
# (U+FE00-FE0F, U+E0100-E01EF) are not members of any kind, so they
# can never be removed through this API. A tag-char run that directly
# follows U+1F3F4 is kept as part of the flag emoji sequence.
_STRIP_CHARS = {
    "zero_width_space": frozenset({0x200B}),
    "word_joiner": frozenset({0x2060}),
    "bom_mid_text": frozenset({0xFEFF}),
    "bidi_control": (frozenset(range(0x202A, 0x202F))
                     | frozenset(range(0x2066, 0x206A))),
    "tag_chars": TAG_CHARS,
}


def _strip_invisible(text: str, kinds: FrozenSet[str]) -> Tuple[str, Dict[str, int]]:
    """Remove the strip kinds from one text; return (text, counts).

    Counts carry only the kinds with at least one removal. A tag-char
    run immediately after U+1F3F4 survives as part of the flag.
    """
    removed: Dict[str, int] = {}
    out: List[str] = []
    i, n = 0, len(text)
    while i < n:
        cp = ord(text[i])
        if cp == 0x1F3F4:
            out.append(text[i])
            i += 1
            while i < n and ord(text[i]) in TAG_CHARS:
                out.append(text[i])
                i += 1
            continue
        kind = None
        for k in kinds:
            if cp in _STRIP_CHARS[k]:
                kind = k
                break
        if kind is None:
            out.append(text[i])
        else:
            removed[kind] = removed.get(kind, 0) + 1
        i += 1
    return "".join(out), removed


def visible_text(segments_or_observation, *,
                 strip: "FrozenSet[str] | set" = frozenset()) -> VisibleText:
    """Return the visible text of an observation or segment list
    (v0.22.0).

    Only segments with ``visible`` true are used, in order, joined by
    a single newline; empty (or whitespace-only) segments are dropped.
    The observation's own parse result is used — nothing is
    re-extracted. ``strip`` is a subset of the closed set
    ``STRIP_KINDS``; the default empty set is the faithful return.
    Unknown kinds raise ValueError; ZWJ, ZWNJ and variation selectors
    are not strip kinds and always survive.
    """
    strip = frozenset(strip)
    unknown = strip - set(STRIP_KINDS)
    if unknown:
        raise ValueError(
            f"unknown strip kind(s): {sorted(unknown)}; "
            f"the closed set is {sorted(STRIP_KINDS)}")
    segments = getattr(segments_or_observation, "segments",
                       segments_or_observation)
    parts: List[str] = []
    removed: Dict[str, int] = {}
    for seg in segments:
        if not getattr(seg, "visible", False):
            continue
        text = seg.text or ""
        if not text.strip():
            continue
        if strip:
            text, seg_removed = _strip_invisible(text, strip)
            for kind, count in seg_removed.items():
                removed[kind] = removed.get(kind, 0) + count
        parts.append(text)
    return VisibleText(text="\n".join(parts), removed=removed)


# ----------------------------------------------------------------------
# 6. Text report
# ----------------------------------------------------------------------

_LABELS = {
    "H1": "Parseability",
    "H2": "Zero-Width Density",
    "H3": "Bidi Controls",
    "H4": "Format Concealment",
    "H5": "Out-of-Band Channel",
    "H6": "Script Mixing",
    "H7": "Contiguous Payload",
}


def format_report(obs: Observation) -> str:
    lines = []
    lines.append("=" * 66)
    lines.append("  SIEVE-LENS OBSERVATION REPORT")
    lines.append(f"  Version : {obs.diagnostics.get('version', 'unknown')}")
    lines.append(f"  Source  : {obs.source}")
    lines.append(f"  Mask    : {obs.mask}   (H1H2H3H4-H5H6H7)")
    lines.append("=" * 66)
    lines.append("")
    for key in ("H1", "H2", "H3", "H4", "H5", "H6", "H7"):
        mark = "DETECTED" if obs.h_states[key] else "not detected"
        lines.append(f"[{key}] {_LABELS[key]:<22} {mark}")
    lines.append("")
    lines.append("-" * 66)
    lines.append("  EVIDENCE")
    lines.append("-" * 66)
    for key in ("H1", "H2", "H3", "H4", "H5", "H6", "H7"):
        lines.append(f"[{key}] {_LABELS[key]}")
        for line in obs.evidence.get(key, []):
            lines.append(f"  - {line}")
        lines.append("")
    # v0.26.0 (the Office lanes): the office rows print as their own
    # section, only when at least one row exists (documents without
    # the new observations keep their 0.25.0 report byte for byte)
    office_rows = obs.evidence.get("office")
    if office_rows:
        lines.append("[office] Office hidden content")
        for line in office_rows:
            lines.append(f"  - {line}")
        lines.append("")
    lines.append("-" * 66)
    lines.append("  NOTE")
    lines.append("  This is an observation report, not a judgment of intent.")
    lines.append("  Human review is required to determine whether the detected")
    lines.append("  invisible content is legitimate or abusive.")
    lines.append("=" * 66)
    return "\n".join(lines)


# ----------------------------------------------------------------------
# 7. HTML report
# ----------------------------------------------------------------------

_INVISIBLE_CLASS = {
    "zero_width": "zw",
    "bidi": "bidi",
    "tag": "tag",
    "vs": "vs",
    "control": "ctrl",
}


def _classify_invisible(cp: int) -> Optional[str]:
    if cp in ZERO_WIDTH:
        return "zero_width"
    if cp in BIDI_CONTROL:
        return "bidi"
    if cp in TAG_CHARS:
        return "tag"
    if cp in VARIATION_SELECTORS:
        return "vs"
    if cp < 0x20 and cp not in (0x09, 0x0A, 0x0D):
        return "control"
    return None


def render_markers_html(text: str) -> str:
    """Render text for HTML, replacing invisible characters with markers."""
    out = []
    for ch in text:
        cp = ord(ch)
        kind = _classify_invisible(cp)
        if kind:
            cls = _INVISIBLE_CLASS[kind]
            out.append(f'<span class="inv {cls}">U+{cp:04X}</span>')
        elif ch == "\n":
            out.append("<br>")
        elif ch == "\t":
            out.append("&nbsp;&nbsp;&nbsp;&nbsp;")
        else:
            out.append(html.escape(ch))
    return "".join(out)


def render_markers_text(text: str) -> str:
    """Render text for terminal, replacing invisible characters with markers."""
    out = []
    for ch in text:
        cp = ord(ch)
        kind = _classify_invisible(cp)
        if kind:
            out.append(f"[U+{cp:04X}]")
        else:
            out.append(ch)
    return "".join(out)


_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Sieve Lens Observation Report</title>
<style>
:root {{
  --fg: #1a1a1a;
  --bg: #fafafa;
  --card: #ffffff;
  --border: #dddddd;
  --muted: #6a737d;
  --warn: #d73a49;
  --warn-bg: #fff5f5;
  --ok: #22863a;
  --accent: #0366d6;
}}
* {{ box-sizing: border-box; }}
body {{
  font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
  max-width: 920px;
  margin: 2rem auto;
  padding: 0 1rem;
  color: var(--fg);
  background: var(--bg);
  line-height: 1.5;
}}
h1 {{ font-size: 1.5rem; margin: 0 0 1rem; }}
h2 {{ font-size: 1.1rem; margin: 2rem 0 .5rem; }}
.meta {{
  font-size: .875rem;
  color: var(--muted);
  margin-bottom: 1rem;
}}
.mask {{
  font-family: "SF Mono", Menlo, Consolas, monospace;
  font-size: 1.75rem;
  letter-spacing: .15em;
  padding: .5rem 1rem;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 6px;
  display: inline-block;
  margin: .5rem 0 1rem;
}}
.mask .detected {{ color: var(--warn); font-weight: 700; }}
.mask .not-detected {{ color: var(--muted); }}
table {{
  width: 100%;
  border-collapse: collapse;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 6px;
  overflow: hidden;
}}
th, td {{
  text-align: left;
  padding: .55rem .8rem;
  border-bottom: 1px solid var(--border);
  font-size: .9rem;
}}
th {{ background: #f0f0f0; font-weight: 600; }}
tr:last-child td {{ border-bottom: none; }}
tr.detected-row {{ background: var(--warn-bg); }}
tr.detected-row td:first-child {{ border-left: 3px solid var(--warn); }}
.status-yes {{ color: var(--warn); font-weight: 600; }}
.status-no {{ color: var(--muted); }}
.section {{
  margin: 1.5rem 0;
  padding: 1rem;
  background: var(--card);
  border: 1px solid var(--border);
  border-radius: 6px;
}}
.section h3 {{
  font-size: 1rem;
  margin: 0 0 .5rem;
  font-family: "SF Mono", Menlo, Consolas, monospace;
}}
.evidence-item {{
  font-family: "SF Mono", Menlo, Consolas, monospace;
  font-size: .85rem;
  padding: .35rem .5rem;
  margin: .25rem 0;
  background: #f6f8fa;
  border-radius: 4px;
  word-break: break-all;
  white-space: pre-wrap;
}}
.inv {{
  display: inline-block;
  padding: 0 .25em;
  margin: 0 .1em;
  border-radius: 3px;
  font-size: .75em;
  font-family: "SF Mono", Menlo, Consolas, monospace;
}}
.inv.zw   {{ background: #ffe5e5; color: #b00020; }}
.inv.bidi {{ background: #e5ecff; color: #0050b3; }}
.inv.tag  {{ background: #e5ffe5; color: #006000; }}
.inv.vs   {{ background: #fff5e5; color: #a05000; }}
.inv.ctrl {{ background: #eee; color: #666; }}
footer {{
  margin-top: 2rem;
  padding-top: 1rem;
  border-top: 1px solid var(--border);
  color: var(--muted);
  font-size: .85rem;
}}
footer p {{ margin: .5rem 0; }}
</style>
</head>
<body>

<h1>Sieve Lens Observation Report</h1>

<div class="meta">
  <div>Version: <strong>{version}</strong></div>
  <div>Source: <code>{source}</code></div>
</div>

<div class="mask" data-mask="{mask_plain}">{mask_html}<span class="mask-plain" hidden>{mask_plain}</span></div>

<h2>Observation Space</h2>
<table>
<thead>
<tr><th>Bit</th><th>Hypothesis</th><th>Status</th></tr>
</thead>
<tbody>
{hypothesis_rows}
</tbody>
</table>

<h2>Evidence</h2>
{evidence_sections}

<footer>
<p><strong>This is an observation report, not a judgment of intent.</strong></p>
<p>Human review is required to determine whether the detected invisible
content is legitimate or abusive.</p>
<p>Generated deterministically by Sieve Lens v{version}. No timestamps,
randomness, or external resources are included.</p>
</footer>

</body>
</html>
"""


def _render_mask_html(mask: str) -> str:
    parts = []
    for ch in mask:
        if ch == "-":
            parts.append("&ndash;")
        elif ch == "1":
            parts.append('<span class="detected">1</span>')
        elif ch == "0":
            parts.append('<span class="not-detected">0</span>')
        else:
            parts.append(html.escape(ch))
    return "".join(parts)


def format_report_html(obs: Observation) -> str:
    rows = []
    for key in ("H1", "H2", "H3", "H4", "H5", "H6", "H7"):
        detected = obs.h_states[key] == 1
        cls = ' class="detected-row"' if detected else ""
        status = ('<span class="status-yes">DETECTED</span>'
                  if detected else
                  '<span class="status-no">not detected</span>')
        rows.append(
            f'<tr{cls}><td><code>{key}</code></td>'
            f'<td>{html.escape(_LABELS[key])}</td>'
            f'<td>{status}</td></tr>'
        )
    hypothesis_rows = "\n".join(rows)

    sections = []
    for key in ("H1", "H2", "H3", "H4", "H5", "H6", "H7"):
        items = obs.evidence.get(key, [])
        if items:
            body = "\n".join(
                f'<div class="evidence-item">{render_markers_html(item)}</div>'
                for item in items
            )
        else:
            body = '<div class="evidence-item">(no evidence)</div>'
        sections.append(
            f'<div class="section"><h3>[{key}] {html.escape(_LABELS[key])}</h3>{body}</div>'
        )
    # v0.26.0 (the Office lanes): the office rows print as their own
    # section, only when at least one row exists (documents without
    # the new observations keep their 0.25.0 report byte for byte)
    office_rows = obs.evidence.get("office")
    if office_rows:
        body = "\n".join(
            f'<div class="evidence-item">{render_markers_html(item)}</div>'
            for item in office_rows
        )
        sections.append(
            '<div class="section"><h3>[office] Office hidden content</h3>'
            f"{body}</div>"
        )
    evidence_sections = "\n".join(sections)

    return _HTML_TEMPLATE.format(
        version=html.escape(str(obs.diagnostics.get("version", "unknown"))),
        source=html.escape(obs.source),
        mask_plain=html.escape(obs.mask),
        mask_html=_render_mask_html(obs.mask),
        hypothesis_rows=hypothesis_rows,
        evidence_sections=evidence_sections,
    )


def write_report_html(obs: Observation, path) -> None:
    Path(path).write_text(format_report_html(obs), encoding="utf-8")


# ----------------------------------------------------------------------
# 8. Public API
# ----------------------------------------------------------------------

__all__ = [
    "SieveLensEngine",
    "Observation",
    "Segment",
    "VisibleText",
    "Extractor",
    "ReadLimits",
    "ExtractionRefused",
    "CONCEALMENT_REASONS",
    "STRIP_KINDS",
    "visible_text",
    "format_report",
    "format_report_html",
    "write_report_html",
    "render_markers_html",
    "render_markers_text",
    "zero_width_density",
    "has_bidi_control",
    "detect_script_mixing",
    "find_invisible_runs",
    "decode_invisible_payload",
    "__version__",
]