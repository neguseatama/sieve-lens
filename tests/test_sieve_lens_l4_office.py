"""L4: the Office hidden-content lanes (sieve-lens v0.26.0).

Test ids L4-T01..T11 follow the implementation request (the Office
observation) with the design values applied as fixtures: the design
docx (two body paragraphs, one anchored comment, one tracked
insertion, the author present) reads 1-1-1, the design xlsx (three
sheets, one hidden, one hidden row, one memo) reads 1-1-1 and the
design pptx (three slides, one hidden, two presenter notes) reads
1-2.  Fixtures are generated inside the tests (no binary fixtures in
the repository); every office row carries the kind word, the
position and the state or count words only - the assertion set pins
that no sheet name, cell value, comment text, note text or field
argument rides any row or report.  The expansion ceiling trip
(``expansion_ratio_exceeded``) and the existing refusals are pinned,
the same input observes byte-identically twice, and the lanes the
release does not touch keep their 0.25.0 outputs (the L2 file's
pinned fixture values keep pinning the docx bytes).
"""

import hashlib
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.append(str(Path(__file__).resolve().parent.parent))

import sieve_lens  # noqa: E402
from sieve_lens import (  # noqa: E402
    OFFICE_EVIDENCE_KINDS,
    OFFICE_PROPERTY_LABELS,
    REFUSAL_CODES,
    ReadLimits,
    SieveLensEngine,
    format_report,
    format_report_html,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
_SS_NS = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
_PR_NS = "http://schemas.openxmlformats.org/presentationml/2006/main"
_A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_RL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
_CP_NS = ("http://schemas.openxmlformats.org/package/2006/"
          "metadata/core-properties")
_DC_NS = "http://purl.org/dc/elements/1.1/"
_EP_NS = ("http://schemas.openxmlformats.org/officeDocument/2006/"
          "extended-properties")


def _esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def _decl(inner, root):
    # the closing tag carries the bare element name - the opening
    # tag's attributes never ride it
    name = root.split()[0]
    return ('<?xml version="1.0" encoding="UTF-8"?>'
            f"<{root}>{inner}</{name}>")


# ------------------------------------------------------------------
# the docx fixtures
# ------------------------------------------------------------------

_W_DECL = f'xmlns:w="{_W_NS}"'


def _w_para(text, extra="", rpr=""):
    rpr_xml = f"<w:rPr>{rpr}</w:rPr>" if rpr else ""
    run = f"<w:r>{rpr_xml}<w:t>{_esc(text)}</w:t></w:r>"
    return f"<w:p>{run}{extra}</w:p>"


def _w_doc(body):
    return _decl(f"<w:body>{body}</w:body>",
                 f'w:document {_W_DECL}')


def _w_comments(*comments):
    rows = "".join(comments)
    return _decl(rows, f'w:comments {_W_DECL}')


def _w_comment(cid, text):
    return (f'<w:comment w:id="{cid}" w:author="コメンター" '
            'w:date="2026-01-01T00:00:00Z">'
            f"<w:p><w:r><w:t>{_esc(text)}</w:t></w:r></w:p></w:comment>")


def _core_props(creator="", modified="", company=""):
    core = ""
    if creator:
        core += f"<dc:creator>{_esc(creator)}</dc:creator>"
    if modified:
        core += f"<cp:lastModifiedBy>{_esc(modified)}</cp:lastModifiedBy>"
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<cp:coreProperties xmlns:cp="{_CP_NS}" xmlns:dc="{_DC_NS}">'
        f"{core}</cp:coreProperties>")
    parts = {"docProps/core.xml": core_xml}
    if company:
        parts["docProps/app.xml"] = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            f'<Properties xmlns="{_EP_NS}">'
            f"<Company>{_esc(company)}</Company></Properties>")
    return parts


# ------------------------------------------------------------------
# the xlsx fixtures
# ------------------------------------------------------------------

_SS_DECL = f'xmlns="{_SS_NS}"'


def _ss_sheet(hidden_rows=(), hidden_cols=()):
    cols = "".join(
        f'<col min="{lo}" max="{hi}" hidden="1"/>'
        for lo, hi in hidden_cols)
    rows = "".join(
        f'<row r="{r}" hidden="1"><c r="A{r}"><v>12345</v></c></row>'
        for r in hidden_rows)
    plain = '<row r="9"><c r="A9"><v>67890</v></c></row>'
    return _decl(
        f"<cols>{cols}</cols><sheetData>{rows}{plain}</sheetData>",
        f'worksheet {_SS_DECL}')


def _ss_comments(*comments):
    rows = "".join(comments)
    return _decl(f"<commentList>{rows}</commentList>",
                 f'comments {_SS_DECL}')


def _ss_comment(ref, text):
    return (f'<comment ref="{ref}"><text><r>'
            f"<t>{_esc(text)}</t></r></text></comment>")


def _ss_workbook(sheet_states, defined=()):
    """sheet_states: the state word per sheet (None = the attribute
    stays out); the r:id rides the sheet's own order."""
    sheets = ""
    for idx, state in enumerate(sheet_states, start=1):
        attr = f' state="{state}"' if state else ""
        sheets += (f'<sheet name="ひょう{idx}" sheetId="{idx}"{attr} '
                   f'r:id="rId{idx}"/>')
    names = "".join(
        _decl_name for _decl_name in defined)
    tail = f"<definedNames>{names}</definedNames>" if names else ""
    return _decl(f"<sheets>{sheets}</sheets>{tail}",
                 f'workbook {_SS_DECL} xmlns:r="{_R_NS}"')


def _ss_defined_name(name, referent, local=None):
    attr = f' localSheetId="{local}"' if local is not None else ""
    return (f'<definedName name="{_esc(name)}"{attr}>'
            f"{_esc(referent)}</definedName>")


def _rls(*rels):
    """One .rels part: rels = (id, type-tail, target)."""
    rows = "".join(
        f'<Relationship Id="{rid}" '
        f'Type="{_R_NS}/{tail}" Target="{target}"/>'
        for rid, tail, target in rels)
    return _decl(rows, f'Relationships xmlns="{_RL_NS}"')


# ------------------------------------------------------------------
# the pptx fixtures
# ------------------------------------------------------------------

_PR_DECL = f'xmlns:p="{_PR_NS}" xmlns:a="{_A_NS}"'


def _pr_slide(show=None, shapes=()):
    attr = f' show="{show}"' if show is not None else ""
    body = "".join(shapes)
    return _decl(
        f"<p:cSld><p:spTree><p:grpSpPr/>{body}</p:spTree></p:cSld>",
        f'p:sld {_PR_DECL}{attr}')


def _pr_shape(x, y, cx=1_000_000, cy=1_000_000, text="スライドの本文"):
    return (f"<p:sp><p:spPr><a:xfrm>"
            f'<a:off x="{x}" y="{y}"/><a:ext cx="{cx}" cy="{cy}"/>'
            f"</a:xfrm></p:spPr>"
            f"<p:txBody><a:p><a:r><a:t>{_esc(text)}</a:t></a:r></a:p>"
            f"</p:txBody></p:sp>")


def _pr_presentation(slide_count, cx=12_192_000, cy=6_858_000):
    ids = "".join(
        f'<p:sldId id="{256 + idx}" r:id="rId{idx}"/>'
        for idx in range(1, slide_count + 1))
    return _decl(
        f'<p:sldSz cx="{cx}" cy="{cy}"/>'
        f"<p:sldIdLst>{ids}</p:sldIdLst>",
        f'p:presentation {_PR_DECL} xmlns:r="{_R_NS}"')


def _pr_notes(text):
    return _decl(
        "<p:cSld><p:spTree><p:grpSpPr/><p:sp>"
        "<p:txBody><a:p><a:r>"
        f"<a:t>{_esc(text)}</a:t></a:r></a:p></p:txBody>"
        "</p:sp></p:spTree></p:cSld>",
        f"p:notes {_PR_DECL}")


def _pr_cm_list(*comments):
    rows = "".join(comments)
    return _decl(rows, f"p:cmLst {_PR_DECL}")


def _pr_comment(text):
    return ('<p:cm authorId="0" dt="2026-01-01T00:00:00Z" idx="1">'
            '<p:pos x="0" y="0"/>'
            f"<p:text>{_esc(text)}</p:text></p:cm>")


# ------------------------------------------------------------------

class L4Base(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)

    def tearDown(self):
        self._tmpdir.cleanup()

    def _make(self, name, parts):
        p = self.tmp / name
        with zipfile.ZipFile(p, "w") as zf:
            for part, data in parts.items():
                zf.writestr(part, data)
        return p

    def _observe(self, name, parts, limits=None):
        p = self._make(name, parts)
        engine = (SieveLensEngine(read_limits=limits) if limits
                  else SieveLensEngine())
        return engine.observe(p), p

    def _office_rows(self, obs):
        return list(obs.evidence.get("office", []))

    def _office_counts(self, obs):
        return {kind: obs.diagnostics[kind]
                for kind in OFFICE_EVIDENCE_KINDS
                if kind in obs.diagnostics}


# ----------------------------------------------------------------------
# L4-T01 - the public contract: the closed sets, the ceiling, the
# lanes' registration
# ----------------------------------------------------------------------

class TestL4T01PublicContract(L4Base):
    def test_kind_words_closed_set(self):
        self.assertEqual(
            OFFICE_EVIDENCE_KINDS,
            ("docx_comment", "docx_insertion", "docx_field",
             "docx_property",
             "xlsx_hidden_sheet", "xlsx_hidden_row", "xlsx_hidden_col",
             "xlsx_comment", "xlsx_defined_name", "xlsx_property",
             "pptx_note", "pptx_hidden_slide",
             "pptx_shape_out_of_bounds", "pptx_comment", "pptx_property"))

    def test_property_labels_closed_set(self):
        self.assertEqual(
            OFFICE_PROPERTY_LABELS,
            ("dc:creator", "cp:lastModifiedBy", "Company"))

    def test_expansion_ratio_joins_the_refusal_set(self):
        self.assertIn("expansion_ratio_exceeded", REFUSAL_CODES)
        self.assertEqual(len(REFUSAL_CODES), 14)

    def test_ceiling_default_is_pinned(self):
        self.assertEqual(ReadLimits().max_expansion_ratio, 100)
        with self.assertRaises(ValueError):
            ReadLimits(max_expansion_ratio=0)

    def test_office_lanes_registered(self):
        eng = SieveLensEngine()
        self.assertIsNotNone(eng.get_extractor(".xlsx"))
        self.assertIsNotNone(eng.get_extractor(".pptx"))
        self.assertIsNotNone(eng.get_extractor(".XLSX"))


# ----------------------------------------------------------------------
# L4-T02 - the design docx: two body paragraphs, one anchored comment,
# one tracked insertion, the author present -> 1-1-1, and the comment
# body rides no office row
# ----------------------------------------------------------------------

class TestL4T02DesignDocx(L4Base):
    COMMENT_TEXT = "コメントの本文がここにはいっています。"
    INSERTION_TEXT = "しんきょうされたぶんしょう"

    @staticmethod
    def _parts():
        body = (
            _w_para("一つ目の本文です。")
            + _w_para("二つ目の本文です。",
                      extra='<w:commentRangeStart w:id="1"/>'
                            f"<w:ins w:id=\"7\" w:author=\"さくしゃ\" "
                            'w:date="2026-01-02T00:00:00Z">'
                            "<w:r><w:t>"
                            f"{_esc(TestL4T02DesignDocx.INSERTION_TEXT)}"
                            "</w:t></w:r></w:ins>"
                            '<w:commentRangeEnd w:id="1"/>'
                            '<w:r><w:rPr/><w:commentReference w:id="1"/>'
                            "</w:r>"))
        return {
            "word/document.xml": _w_doc(body),
            "word/comments.xml": _w_comments(_w_comment(1, TestL4T02DesignDocx.COMMENT_TEXT)),
            **_core_props(creator="さくしゃめい"),
        }

    def test_design_counts_read_1_1_1(self):
        obs, _ = self._observe("design.docx", self._parts())
        self.assertEqual(
            self._office_counts(obs),
            {"docx_comment": 1, "docx_insertion": 1, "docx_property": 1})
        self.assertEqual(
            self._office_rows(obs),
            ["paragraph 2: docx_comment: comment #1",
             "paragraph 2: docx_insertion: 1 insertions",
             "core.xml / dc:creator: docx_property"])

    def test_comment_body_rides_no_office_row(self):
        obs, _ = self._observe("design.docx", self._parts())
        for row in self._office_rows(obs):
            self.assertNotIn(self.COMMENT_TEXT, row)
            self.assertNotIn(self.INSERTION_TEXT, row)
        report = format_report(obs)
        self.assertIn("[office] Office hidden content", report)
        # the design rule covers the office rows; the 0.25.0
        # out-of-band lane (the comment segment) rides unchanged
        kinds = [s.kind for s in obs.segments]
        self.assertIn("comment", kinds)

    def test_mask_and_h_bits_unchanged_by_the_rows(self):
        # the anchor and the property rows are observation, not bits:
        # the same document with and without the body-side reference
        # (the comment content lane rides both) keeps one mask
        anchored = (
            _w_para("一つ目の本文です。")
            + _w_para("二つ目の本文です。",
                      extra='<w:commentRangeStart w:id="1"/>'
                            '<w:commentRangeEnd w:id="1"/>'
                            '<w:r><w:commentReference w:id="1"/></w:r>'))
        unanchored = (
            _w_para("一つ目の本文です。")
            + _w_para("二つ目の本文です。"))
        comment_part = _w_comments(
            _w_comment(1, TestL4T02DesignDocx.COMMENT_TEXT))
        obs_with, _ = self._observe("with.docx", {
            "word/document.xml": _w_doc(anchored),
            "word/comments.xml": comment_part,
            **_core_props(creator="さくしゃめい")})
        obs_without, _ = self._observe("without.docx", {
            "word/document.xml": _w_doc(unanchored),
            "word/comments.xml": comment_part,
            **_core_props(creator="さくしゃめい")})
        self.assertEqual(obs_with.mask, obs_without.mask)
        self.assertEqual(
            self._office_rows(obs_with),
            ["paragraph 2: docx_comment: comment #1",
             "core.xml / dc:creator: docx_property"])
        self.assertEqual(
            self._office_rows(obs_without),
            ["core.xml / dc:creator: docx_property"])


# ----------------------------------------------------------------------
# L4-T03 - the docx comment anchors: the ordinals ride the comments
# part's own order, an unanchored comment stays out, a dangling
# reference stays out
# ----------------------------------------------------------------------

class TestL4T03DocxAnchors(L4Base):
    def test_anchor_ordinals_and_positions(self):
        body = (
            _w_para("一つ目の本文です。",
                    extra='<w:commentRangeStart w:id="2"/>'
                          '<w:commentRangeEnd w:id="2"/>'
                          '<w:r><w:commentReference w:id="2"/></w:r>')
            + _w_para("二つ目の本文です。",
                      extra='<w:commentRangeStart w:id="9"/>'
                            '<w:commentRangeEnd w:id="9"/>'
                            '<w:r><w:commentReference w:id="9"/></w:r>'))
        parts = {
            "word/document.xml": _w_doc(body),
            # the comments part's own order: id 2 first, id 9 second
            "word/comments.xml": _w_comments(
                _w_comment(2, "みっつめのコメントです。"),
                _w_comment(9, "よっつめのコメントです。")),
        }
        obs, _ = self._observe("anchors.docx", parts)
        self.assertEqual(
            self._office_rows(obs),
            ["paragraph 1: docx_comment: comment #1",
             "paragraph 2: docx_comment: comment #2"])
        self.assertEqual(self._office_counts(obs), {"docx_comment": 2})

    def test_unanchored_comment_stays_out(self):
        # the 0.25.0 fixtures' shape: a comment without any reference
        # in the body - the content lane rides, no anchor row
        parts = {
            "word/document.xml": _w_doc(_w_para("本文だけです。")),
            "word/comments.xml": _w_comments(
                _w_comment(1, "参照のないコメントです。")),
        }
        obs, _ = self._observe("unanchored.docx", parts)
        self.assertEqual(self._office_rows(obs), [])
        self.assertNotIn("office", obs.evidence)
        self.assertNotIn("docx_comment", obs.diagnostics)

    def test_dangling_reference_stays_out(self):
        body = _w_para("本文です。",
                       extra='<w:r><w:commentReference w:id="77"/></w:r>')
        parts = {
            "word/document.xml": _w_doc(body),
            "word/comments.xml": _w_comments(
                _w_comment(1, "ほかのコメントです。")),
        }
        obs, _ = self._observe("dangling.docx", parts)
        self.assertEqual(self._office_rows(obs), [])


# ----------------------------------------------------------------------
# L4-T04 - the tracked insertions
# ----------------------------------------------------------------------

class TestL4T04DocxInsertions(L4Base):
    def test_insertions_count_per_paragraph(self):
        body = (
            _w_para("一つ目の本文です。")
            + _w_para(
                "二つ目の本文です。",
                extra="<w:ins w:id=\"1\" w:author=\"a\" "
                      'w:date="2026-01-01T00:00:00Z">'
                      "<w:r><w:t>いち</w:t></w:r></w:ins>"
                      "<w:ins w:id=\"2\" w:author=\"a\" "
                      'w:date="2026-01-01T00:00:00Z">'
                      "<w:r><w:t>に</w:t></w:r></w:ins>"))
        obs, _ = self._observe("ins.docx", {
            "word/document.xml": _w_doc(body)})
        self.assertEqual(
            self._office_rows(obs),
            ["paragraph 2: docx_insertion: 2 insertions"])
        self.assertEqual(self._office_counts(obs), {"docx_insertion": 2})

    def test_paragraph_mark_insertion_counts(self):
        body = (
            "<w:p><w:pPr><w:rPr><w:ins w:id=\"3\" w:author=\"a\" "
            'w:date="2026-01-01T00:00:00Z"/></w:rPr></w:pPr>'
            "<w:r><w:t>段落印の挿入です。</w:t></w:r></w:p>")
        obs, _ = self._observe("pmark.docx", {
            "word/document.xml": _w_doc(body)})
        self.assertEqual(
            self._office_rows(obs),
            ["paragraph 1: docx_insertion: 1 insertions"])

    def test_tracked_deletion_stays_out_of_the_rows(self):
        # the deletion keeps the L2 tracked_deletion observation
        body = (
            _w_para("ほんぶんです。")
            + "<w:p><w:del w:id=\"8\" w:author=\"a\" "
              'w:date="2026-01-01T00:00:00Z">'
              "<w:r><w:delText>けされたぶん</w:delText></w:r></w:del></w:p>")
        obs, _ = self._observe("del.docx", {
            "word/document.xml": _w_doc(body)})
        self.assertEqual(
            [row for row in self._office_rows(obs)
             if "docx_insertion" in row], [])
        concealment = [line for line in obs.evidence.get("H4", [])
                       if "DOCX concealment" in line]
        self.assertEqual(
            concealment,
            ["paragraph 2: DOCX concealment: tracked_deletion"])


# ----------------------------------------------------------------------
# L4-T05 - the field codes: the field's own type word only
# ----------------------------------------------------------------------

class TestL4T05DocxFields(L4Base):
    def test_simple_field_reports_its_type_word(self):
        body = ('<w:p><w:fldSimple w:instr=" PAGE  \\* MERGEFORMAT ">'
                "<w:r><w:t>1</w:t></w:r></w:fldSimple></w:p>")
        obs, _ = self._observe("fld.docx", {
            "word/document.xml": _w_doc(body)})
        self.assertEqual(
            self._office_rows(obs), ["paragraph 1: docx_field: PAGE"])
        self.assertEqual(self._office_counts(obs), {"docx_field": 1})
        # the argument word stays out
        for row in self._office_rows(obs):
            self.assertNotIn("MERGEFORMAT", row)

    def test_complex_field_joins_its_instruction(self):
        body = (
            _w_para("ほんぶんです。")
            + "<w:p><w:r><w:fldChar w:fldCharType=\"begin\"/></w:r>"
              "<w:r><w:instrText> HYPER</w:instrText></w:r>"
              "<w:r><w:instrText>LINK \"https://example.invalid/\" "
              "</w:instrText></w:r>"
              "<w:r><w:fldChar w:fldCharType=\"separate\"/></w:r>"
              "<w:r><w:t>リンク</w:t></w:r>"
              "<w:r><w:fldChar w:fldCharType=\"end\"/></w:r></w:p>")
        obs, _ = self._observe("cplx.docx", {
            "word/document.xml": _w_doc(body)})
        self.assertEqual(
            self._office_rows(obs),
            ["paragraph 2: docx_field: HYPERLINK"])
        report = format_report(obs)
        self.assertNotIn("example.invalid", report)

    def test_unreportable_first_word_keeps_the_row(self):
        body = ('<w:p><w:fldSimple w:instr=" =SUM(ABOVE) ">'
                "<w:r><w:t>7</w:t></w:r></w:fldSimple></w:p>")
        obs, _ = self._observe("formula.docx", {
            "word/document.xml": _w_doc(body)})
        self.assertEqual(
            self._office_rows(obs), ["paragraph 1: docx_field"])
        self.assertNotIn("SUM(ABOVE)", format_report(obs))


# ----------------------------------------------------------------------
# L4-T06 - the property presence
# ----------------------------------------------------------------------

class TestL4T06DocxProperties(L4Base):
    def test_three_labels_reported_values_stay_out(self):
        parts = {
            "word/document.xml": _w_doc(_w_para("本文です。")),
            **_core_props(creator="さくしゃ", modified="しゅうせい",
                          company="かいしゃ"),
        }
        obs, _ = self._observe("props.docx", parts)
        self.assertEqual(
            self._office_rows(obs),
            ["core.xml / dc:creator: docx_property",
             "core.xml / cp:lastModifiedBy: docx_property",
             "app.xml / Company: docx_property"])
        self.assertEqual(self._office_counts(obs), {"docx_property": 3})
        report = format_report(obs)
        for value in ("さくしゃ", "しゅうせい", "かいしゃ"):
            self.assertNotIn(value, report)

    def test_empty_and_absent_labels_stay_out(self):
        parts = {
            "word/document.xml": _w_doc(_w_para("本文です。")),
            "docProps/core.xml": (
                '<?xml version="1.0" encoding="UTF-8"?>'
                f'<cp:coreProperties xmlns:cp="{_CP_NS}" '
                f'xmlns:dc="{_DC_NS}">'
                "<dc:creator>   </dc:creator>"
                "</cp:coreProperties>"),
        }
        obs, _ = self._observe("empty.docx", parts)
        self.assertEqual(self._office_rows(obs), [])
        self.assertNotIn("office", obs.evidence)


# ----------------------------------------------------------------------
# L4-T07 - the design xlsx: three sheets, one hidden, one hidden row,
# one memo -> 1-1-1; no sheet name, no cell value, no memo text
# ----------------------------------------------------------------------

class TestL4T07DesignXlsx(L4Base):
    MEMO_TEXT = "メモの本文がここにはいっています。"

    @staticmethod
    def _parts():
        workbook = _ss_workbook(
            [None, "hidden", None],
            defined=())
        return {
            "xl/workbook.xml": workbook,
            "xl/_rels/workbook.xml.rels": _rls(
                ("rId1", "worksheet", "worksheets/sheet1.xml"),
                ("rId2", "worksheet", "worksheets/sheet2.xml"),
                ("rId3", "worksheet", "worksheets/sheet3.xml")),
            "xl/worksheets/sheet1.xml": _ss_sheet(hidden_rows=(4,)),
            "xl/worksheets/sheet2.xml": _ss_sheet(),
            "xl/worksheets/sheet3.xml": _ss_sheet(),
            "xl/worksheets/_rels/sheet3.xml.rels": _rls(
                ("rId1", "comments", "../comments1.xml")),
            "xl/comments1.xml": _ss_comments(
                _ss_comment("A1", TestL4T07DesignXlsx.MEMO_TEXT)),
            **_core_props(creator="さくしゃめい"),
        }

    def test_design_counts_read_1_1_1(self):
        obs, _ = self._observe("design.xlsx", self._parts())
        self.assertEqual(
            self._office_counts(obs),
            {"xlsx_hidden_sheet": 1, "xlsx_hidden_row": 1,
             "xlsx_comment": 1, "xlsx_property": 1})
        expected_sha = hashlib.sha256(
            self.MEMO_TEXT.encode("utf-8")).hexdigest()[:16]
        self.assertEqual(
            self._office_rows(obs),
            ["sheet 2: xlsx_hidden_sheet: hidden",
             "sheet 1: xlsx_hidden_row: 1 rows",
             "sheet 3, cell A1: xlsx_comment: "
             f"sha256 {expected_sha}",
             "core.xml / dc:creator: xlsx_property"])

    def test_names_values_and_texts_stay_out(self):
        obs, _ = self._observe("design.xlsx", self._parts())
        report = format_report(obs)
        for secret in ("ひょう", "12345", self.MEMO_TEXT, "さくしゃめい"):
            self.assertNotIn(secret, report)
        html = format_report_html(obs)
        self.assertNotIn(self.MEMO_TEXT, html)
        self.assertIn("[office] Office hidden content", html)

    def test_very_hidden_and_column_spans(self):
        workbook = _ss_workbook([None, None, "veryHidden"])
        parts = {
            "xl/workbook.xml": workbook,
            "xl/_rels/workbook.xml.rels": _rls(
                ("rId1", "worksheet", "worksheets/sheet1.xml"),
                ("rId2", "worksheet", "worksheets/sheet2.xml"),
                ("rId3", "worksheet", "worksheets/sheet3.xml")),
            "xl/worksheets/sheet1.xml": _ss_sheet(
                hidden_cols=((3, 3), (5, 6))),
            "xl/worksheets/sheet2.xml": _ss_sheet(),
            "xl/worksheets/sheet3.xml": _ss_sheet(),
        }
        obs, _ = self._observe("states.xlsx", parts)
        self.assertEqual(
            self._office_rows(obs),
            ["sheet 3: xlsx_hidden_sheet: veryHidden",
             "sheet 1: xlsx_hidden_col: 3 cols"])

    def test_defined_names_hash_their_words(self):
        name_a = "はんいのなまえ"
        name_b = "second_range"
        workbook = _ss_workbook(
            [None, None],
            defined=(_ss_defined_name(name_a, "'ひょう1'!$A$1"),
                     _ss_defined_name(name_b, "'ひょう2'!$A$1", local=1)))
        parts = {
            "xl/workbook.xml": workbook,
            "xl/_rels/workbook.xml.rels": _rls(
                ("rId1", "worksheet", "worksheets/sheet1.xml"),
                ("rId2", "worksheet", "worksheets/sheet2.xml")),
            "xl/worksheets/sheet1.xml": _ss_sheet(),
            "xl/worksheets/sheet2.xml": _ss_sheet(),
        }
        obs, _ = self._observe("names.xlsx", parts)
        sha_a = hashlib.sha256(name_a.encode("utf-8")).hexdigest()[:16]
        sha_b = hashlib.sha256(name_b.encode("utf-8")).hexdigest()[:16]
        self.assertEqual(
            self._office_rows(obs),
            ["workbook.xml: xlsx_defined_name: "
             f"sha256 {sha_a}",
             "sheet 2: xlsx_defined_name: "
             f"sha256 {sha_b}"])
        report = format_report(obs)
        self.assertNotIn(name_a, report)
        self.assertNotIn(name_b, report)
        self.assertNotIn("ひょう", report)


# ----------------------------------------------------------------------
# L4-T08 - the xlsx refusals: the closed codes, the ceiling, the
# existing failure paths
# ----------------------------------------------------------------------

class TestL4T08XlsxRefusals(L4Base):
    def test_main_part_missing(self):
        obs, _ = self._observe("empty.xlsx", {"docProps/core.xml": "<x/>"})
        self.assertEqual(
            obs.evidence["H1"], ["Extraction refused: main_part_missing"])
        self.assertEqual(obs.mask, "0000-000")

    def test_wrong_namespace_refused(self):
        strict = "http://purl.oclc.org/ooxml/spreadsheetml/main"
        obs, _ = self._observe("strict.xlsx", {
            "xl/workbook.xml": _decl(
                "<w:workbook/>", f'w:workbook xmlns:w="{strict}"')})
        self.assertEqual(
            obs.evidence["H1"],
            ["Extraction refused: unsupported_namespace"])

    def test_wrong_root_refused(self):
        obs, _ = self._observe("wrongroot.xlsx", {
            "xl/workbook.xml": _decl("<workbook/>",
                                     f'x:stuff xmlns:x="{_SS_NS}"')})
        self.assertEqual(
            obs.evidence["H1"],
            ["Extraction refused: unsupported_namespace"])

    def test_duplicate_part_refused(self):
        parts = {
            "xl/workbook.xml": _ss_workbook([None]),
            "XL/WORKBOOK.XML": _ss_workbook([None]),
        }
        obs, _ = self._observe("dup.xlsx", parts)
        self.assertEqual(
            obs.evidence["H1"], ["Extraction refused: duplicate_part"])

    def test_too_many_entries_refused(self):
        parts = {"xl/workbook.xml": _ss_workbook([None])}
        for idx in range(3):
            parts[f"xl/worksheets/sheet{idx}.xml"] = _ss_sheet()
        obs, _ = self._observe(
            "many.xlsx", parts, limits=ReadLimits(max_entries=2))
        self.assertEqual(
            obs.evidence["H1"], ["Extraction refused: too_many_entries"])

    def test_expansion_ratio_refuses_without_finishing_the_read(self):
        # the sheet's payload compresses to a few bytes and expands to
        # far beyond the ceiling (2 MB against a few-KB file)
        big = "A" * (2 * 1024 * 1024)
        parts = {
            "xl/workbook.xml": _ss_workbook([None]),
            "xl/_rels/workbook.xml.rels": _rls(
                ("rId1", "worksheet", "worksheets/sheet1.xml")),
            "xl/worksheets/sheet1.xml": _decl(
                f"<sheetData><row r=\"1\"><c r=\"A1\"><v>{big}</v></c>"
                "</row></sheetData>",
                f"worksheet {_SS_DECL}"),
        }
        p = self.tmp / "bomb.xlsx"
        with zipfile.ZipFile(p, "w", zipfile.ZIP_DEFLATED) as zf:
            for part, data in parts.items():
                zf.writestr(part, data)
        obs = SieveLensEngine().observe(p)
        self.assertEqual(
            obs.evidence["H1"],
            ["Extraction refused: expansion_ratio_exceeded"])
        # the whole file stays inside the older bounds (the ratio is
        # the bound that trips)
        self.assertLess(p.stat().st_size, ReadLimits().max_file_bytes)

    def test_broken_zip_rides_the_existing_path(self):
        p = self.tmp / "broken.xlsx"
        p.write_bytes(b"this is not a zip file")
        obs = SieveLensEngine().observe(p)
        self.assertEqual(
            obs.evidence["H1"], ["Extraction failed: BadZipFile"])
        self.assertEqual(obs.mask, "0000-000")

    def test_sheet_rel_missing_part_skipped_silently(self):
        # a sheet rels naming an absent comments part observes nothing
        workbook = _ss_workbook([None])
        parts = {
            "xl/workbook.xml": workbook,
            "xl/_rels/workbook.xml.rels": _rls(
                ("rId1", "worksheet", "worksheets/sheet1.xml")),
            "xl/worksheets/sheet1.xml": _ss_sheet(),
            "xl/worksheets/_rels/sheet1.xml.rels": _rls(
                ("rId1", "comments", "../comments1.xml")),
        }
        obs, _ = self._observe("missing-comments.xlsx", parts)
        self.assertEqual(self._office_rows(obs), [])
        self.assertEqual(obs.mask, "1000-000")


# ----------------------------------------------------------------------
# L4-T09 - the design pptx: three slides, one hidden, two presenter
# notes -> 1-2; the shapes outside the slide; the slide comments
# ----------------------------------------------------------------------

class TestL4T09DesignPptx(L4Base):
    NOTE_ONE = "ノート一の本文がここにはいっています。"
    NOTE_TWO = "ノート二の本文がここにはいっています。"
    COMMENT_TEXT = "スライドのコメントです。"

    @staticmethod
    def _parts(shapes_one=()):
        return {
            "ppt/presentation.xml": _pr_presentation(3),
            "ppt/_rels/presentation.xml.rels": _rls(
                ("rId1", "slide", "slides/slide1.xml"),
                ("rId2", "slide", "slides/slide2.xml"),
                ("rId3", "slide", "slides/slide3.xml")),
            "ppt/slides/slide1.xml": _pr_slide(shapes=shapes_one),
            "ppt/slides/_rels/slide1.xml.rels": _rls(
                ("rId1", "notesSlide", "../notesSlides/notesSlide1.xml"),
                ("rId2", "comments", "../comments/comment1.xml")),
            "ppt/slides/slide2.xml": _pr_slide(show="0"),
            "ppt/slides/_rels/slide2.xml.rels": _rls(
                ("rId1", "notesSlide", "../notesSlides/notesSlide2.xml")),
            "ppt/slides/slide3.xml": _pr_slide(),
            "ppt/notesSlides/notesSlide1.xml": _pr_notes(TestL4T09DesignPptx.NOTE_ONE),
            "ppt/notesSlides/notesSlide2.xml": _pr_notes(TestL4T09DesignPptx.NOTE_TWO),
            "ppt/comments/comment1.xml": _pr_cm_list(
                _pr_comment(TestL4T09DesignPptx.COMMENT_TEXT)),
            **_core_props(creator="さくしゃめい"),
        }

    def test_design_counts_read_1_2(self):
        obs, _ = self._observe("design.pptx", self._parts())
        self.assertEqual(
            self._office_counts(obs),
            {"pptx_note": 2, "pptx_hidden_slide": 1,
             "pptx_comment": 1, "pptx_property": 1})
        sha_one = hashlib.sha256(
            self.NOTE_ONE.encode("utf-8")).hexdigest()[:16]
        sha_two = hashlib.sha256(
            self.NOTE_TWO.encode("utf-8")).hexdigest()[:16]
        sha_comment = hashlib.sha256(
            self.COMMENT_TEXT.encode("utf-8")).hexdigest()[:16]
        self.assertEqual(
            self._office_rows(obs),
            ["slide 1: pptx_note: " f"sha256 {sha_one}",
             "slide 1: pptx_comment: " f"sha256 {sha_comment}",
             "slide 2: pptx_hidden_slide",
             "slide 2: pptx_note: " f"sha256 {sha_two}",
             "core.xml / dc:creator: pptx_property"])

    def test_note_and_comment_texts_stay_out(self):
        obs, _ = self._observe("design.pptx", self._parts())
        report = format_report(obs)
        for secret in (self.NOTE_ONE, self.NOTE_TWO, self.COMMENT_TEXT,
                       "スライドの本文", "さくしゃめい"):
            self.assertNotIn(secret, report)
        self.assertEqual(obs.segments, [])

    def test_shape_bounds(self):
        shapes = (
            _pr_shape(12_192_000, 0),          # fully right of the slide
            _pr_shape(0, -9_000_000),          # fully above the slide
            _pr_shape(11_500_000, 0),          # bleeds right: inside
            _pr_shape(0, 0),                   # inside
        )
        obs, _ = self._observe("bounds.pptx", self._parts(shapes_one=shapes))
        self.assertEqual(
            [row for row in self._office_rows(obs)
             if "pptx_shape_out_of_bounds" in row],
            ["slide 1: pptx_shape_out_of_bounds: 2 shapes"])

    def test_orphan_notes_part_reports_by_its_ordinal(self):
        parts = self._parts()
        parts["ppt/notesSlides/notesSlide9.xml"] = _pr_notes(
            "みならいのノートです。")
        obs, _ = self._observe("orphan.pptx", parts)
        sha = hashlib.sha256(
            "みならいのノートです。".encode("utf-8")).hexdigest()[:16]
        self.assertIn(
            f"notesSlide 1: pptx_note: sha256 {sha}",
            self._office_rows(obs))

    def test_missing_presentation_refused(self):
        obs, _ = self._observe("empty.pptx", {"docProps/core.xml": "<x/>"})
        self.assertEqual(
            obs.evidence["H1"], ["Extraction refused: main_part_missing"])


# ----------------------------------------------------------------------
# L4-T10 - the determinism: the same input observes byte-identically
# twice (the report and the html)
# ----------------------------------------------------------------------

class TestL4T10Determinism(L4Base):
    def test_office_outputs_are_deterministic(self):
        xlsx_parts = TestL4T07DesignXlsx._parts()
        first, _ = self._observe("d.xlsx", xlsx_parts)
        second, _ = self._observe("d.xlsx", xlsx_parts)
        self.assertEqual(format_report(first), format_report(second))
        self.assertEqual(format_report_html(first),
                         format_report_html(second))
        self.assertEqual(first.evidence, second.evidence)
        self.assertEqual(first.diagnostics, second.diagnostics)
        pptx_parts = TestL4T09DesignPptx._parts()
        first, _ = self._observe("d.pptx", pptx_parts)
        second, _ = self._observe("d.pptx", pptx_parts)
        self.assertEqual(format_report(first), format_report(second))
        self.assertEqual(first.evidence, second.evidence)


# ----------------------------------------------------------------------
# L4-T11 - the lanes the release does not touch keep their outputs:
# no office key on them, and a docx without the new items keeps the
# 0.25.0 evidence (the L2 file's pinned fixture values keep pinning
# the bytes)
# ----------------------------------------------------------------------

class TestL4T11ExistingOutputsRide(L4Base):
    def test_text_markdown_html_carry_no_office_key(self):
        txt = self.tmp / "t.txt"
        txt.write_text("ただのテキストです。", encoding="utf-8")
        obs = SieveLensEngine().observe(txt)
        self.assertNotIn("office", obs.evidence)
        md = self.tmp / "t.md"
        md.write_text("# 見出し\n\n%% コメント %%\n", encoding="utf-8")
        obs = SieveLensEngine().observe(md)
        self.assertNotIn("office", obs.evidence)
        html_file = self.tmp / "t.html"
        html_file.write_text("<p>本文</p><!-- コメント -->",
                             encoding="utf-8")
        obs = SieveLensEngine().observe(html_file)
        self.assertNotIn("office", obs.evidence)

    def test_docx_without_new_items_keeps_the_0250_shape(self):
        parts = {
            "word/document.xml": _w_doc(_w_para("Hello visible world")),
        }
        obs, _ = self._observe("clean.docx", parts)
        self.assertNotIn("office", obs.evidence)
        self.assertEqual(obs.diagnostics.get("docx_comment"), None)
        self.assertEqual(
            [s.kind for s in obs.segments], ["body"])

    def test_pdf_lane_untouched(self):
        # the PDF lane rides its extension; the office key never
        # appears on a refused pdf observation either
        pdf = self.tmp / "t.pdf"
        pdf.write_bytes(b"%PDF-1.4 not really")
        obs = SieveLensEngine().observe(pdf)
        self.assertNotIn("office", obs.evidence)
        self.assertNotIn("office", format_report(obs))


if __name__ == "__main__":
    unittest.main()
