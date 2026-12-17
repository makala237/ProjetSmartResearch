import copy
from html.parser import HTMLParser
import io
import os
import re
import shutil
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape
import xml.etree.ElementTree as ET

from docx import Document
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_TAB_ALIGNMENT
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Cm, Pt, RGBColor
import httpx
from PIL import Image as PILImage

from app.core.config import WORKSPACE_DIR, get_settings
from app.data.fmsb_canvas import FMSB_SECTIONS
from app.data.i18n import get_chapter_titles, get_doc_labels, get_localized_canvas, get_project_canvas, normalize_lang
from app.schemas.protocol import FormattingRules, ProtocolProject, StepStatus
from app.services.annexes_generator import build_annexes_pack
from app.services.cover_builder import build_fmsb_cover_page
from app.services.crf_builder import get_crf_checkbox_png_bytes
from app.services.diagram_renderer import (
    compute_minimum_legible_figure_size_cm,
    render_diagram_png,
)
from app.services.humanizer import (
    apply_human_author_metadata_docx,
    sanitize_llm_french_typography,
    sanitize_llm_typography,
)
from app.services.list_builder import (
    build_unified_abbreviations_list,
    build_unified_tables_and_figures_lists,
    clean_caption_title,
    insert_word_automatic_caption_list,
)
from app.services.page_layout_engine import (
    FMSB_CHAPTER_TITLES,
    clean_heading_text,
    is_duplicate_heading,
)
from app.services.rich_formatter import latex_to_plain_math, markdown_to_clean_html, split_math_segments
from app.services.toc_builder import (
    configure_word_toc_styles,
    insert_word_automatic_toc,
)
from app.services.vancouver import (
    build_and_validate_vancouver_references,
    get_cited_references_in_order,
)

SOURCE_CANVAS_DOCX = WORKSPACE_DIR / "2025_Canevas_protocole.docx"
W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
FMSB_BORDEAUX = "6C2826"
FMSB_GANTT_FILL = "8B3A38"


def _resolve_accent_hex(fmt: FormattingRules) -> str:
    """Resolve user-configured accent/border color hex (6 uppercase hex digits)."""
    raw = (getattr(fmt, "border_color", None) or FMSB_BORDEAUX).strip().lstrip("#").upper()
    if re.fullmatch(r"[0-9A-F]{6}", raw):
        return raw
    return FMSB_BORDEAUX


def _resolve_accent_rgb(fmt: FormattingRules) -> RGBColor:
    """Convert resolved accent/border hex color to python-docx RGBColor."""
    hex_str = _resolve_accent_hex(fmt)
    return RGBColor(int(hex_str[0:2], 16), int(hex_str[2:4], 16), int(hex_str[4:6], 16))


class _SimpleHTMLRunsParser(HTMLParser):
    """Parse TipTap HTML subset (<p>, <h3>, <h4>, <strong>, <em>, <u>, <sup>, <sub>, <li>, <table>)."""

    def __init__(self) -> None:
        super().__init__()
        # Each item is ("para", (is_bullet, heading_level, is_center, runs))
        # or ("table", (headers, data_rows))
        self.items: List[Tuple[str, Any]] = []
        self._current_runs: List[Tuple[str, bool, bool, bool, bool, bool]] = []
        self._bold = False
        self._italic = False
        self._underline = False
        self._sup = False
        self._sub = False
        self._in_li = False
        self._heading_level = 0
        self._in_center = False
        # Table state
        self._in_table = False
        self._in_cell = False
        self._current_row_is_header = False
        self._current_row: List[str] = []
        self._cell_chunks: List[str] = []
        self._table_rows: List[Tuple[bool, List[str]]] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        attr_dict = dict(attrs)
        if t == "table":
            self._flush_para(
                is_bullet=self._in_li,
                heading_level=self._heading_level,
                is_center=self._in_center,
            )
            self._in_table = True
            self._table_rows = []
            return
        if self._in_table:
            if t == "tr":
                self._current_row = []
                self._current_row_is_header = False
            elif t in ("th", "td"):
                self._in_cell = True
                self._cell_chunks = []
                if t == "th":
                    self._current_row_is_header = True
            elif t == "br" and self._in_cell:
                self._cell_chunks.append(" ")
            return

        if t in ("strong", "b"):
            self._bold = True
        elif t in ("em", "i"):
            self._italic = True
        elif t == "u":
            self._underline = True
        elif t == "sup":
            self._sup = True
        elif t == "sub":
            self._sub = True
        elif t == "li":
            self._in_li = True
            self._flush_para()
        elif t in ("h1", "h2", "h3", "h4"):
            self._flush_para()
            self._heading_level = int(t[1])
        elif t in ("p", "div"):
            style_val = (attr_dict.get("style") or "").lower()
            if "flex-direction:column" in style_val:
                # Stacked HTML fraction: separate numerator and denominator cleanly with " / "
                return
            self._flush_para()
            self._in_center = "text-align:center" in style_val
        elif t == "br":
            self._current_runs.append(
                ("\n", self._bold or bool(self._heading_level), self._italic, self._underline, self._sup, self._sub)
            )

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._in_table:
            if t in ("th", "td") and self._in_cell:
                cell_txt = " ".join("".join(self._cell_chunks).split())
                self._current_row.append(cell_txt)
                self._cell_chunks = []
                self._in_cell = False
            elif t in ("p", "div") and self._in_cell:
                if self._cell_chunks and not self._cell_chunks[-1].endswith(" "):
                    self._cell_chunks.append(" ")
            elif t == "tr" and self._current_row:
                self._table_rows.append((self._current_row_is_header, self._current_row))
                self._current_row = []
            elif t == "table":
                self._flush_table()
                self._in_table = False
            return

        if t in ("strong", "b"):
            self._bold = False
        elif t in ("em", "i"):
            self._italic = False
        elif t == "u":
            self._underline = False
        elif t == "sup":
            self._sup = False
        elif t == "sub":
            self._sub = False
        elif t == "li":
            self._flush_para(is_bullet=True)
            self._in_li = False
        elif t in ("h1", "h2", "h3", "h4"):
            self._flush_para(heading_level=self._heading_level)
            self._heading_level = 0
        elif t in ("p", "div"):
            self._flush_para(is_bullet=self._in_li, is_center=self._in_center)
            self._in_center = False

    def handle_data(self, data: str) -> None:
        if not data:
            return
        if self._in_cell:
            self._cell_chunks.append(data)
            return
        self._current_runs.append(
            (data, self._bold or bool(self._heading_level), self._italic, self._underline, self._sup, self._sub)
        )

    def _flush_para(self, is_bullet: bool = False, heading_level: int = 0, is_center: bool = False) -> None:
        text_check = "".join(r[0] for r in self._current_runs).strip()
        if text_check:
            self.items.append(("para", (is_bullet, heading_level, is_center, self._current_runs)))
        self._current_runs = []

    def _flush_table(self) -> None:
        if self._in_cell:
            self._current_row.append(" ".join("".join(self._cell_chunks).split()))
            self._cell_chunks = []
            self._in_cell = False
        if self._current_row:
            self._table_rows.append((self._current_row_is_header, self._current_row))
            self._current_row = []
        if not self._table_rows:
            return
        max_cols = max(len(r) for _, r in self._table_rows)
        if max_cols == 0:
            self._table_rows = []
            return
        padded = [r + [""] * (max_cols - len(r)) for _, r in self._table_rows]
        headers = padded[0]
        data_rows = padded[1:]
        self.items.append(("table", (headers, data_rows)))
        self._table_rows = []

    def finalize(self) -> List[Tuple[str, Any]]:
        if self._in_table:
            self._flush_table()
            self._in_table = False
        self._flush_para(is_bullet=self._in_li, heading_level=self._heading_level, is_center=self._in_center)
        return self.items


def _strip_md_inline(text: str) -> str:
    """Remove simple inline Markdown emphasis wrappers inside table cells or labels."""
    clean = re.sub(r"\*\*([^*]+)\*\*", r"\1", text)
    clean = re.sub(r"__([^_]+)__", r"\1", clean)
    clean = re.sub(r"(?<!\*)\*([^*]+)\*(?!\*)", r"\1", clean)
    return clean.strip()


def _parse_pipe_row(line: str) -> List[str]:
    """Split a Markdown pipe-table row into trimmed cell strings."""
    stripped = line.strip()
    if stripped.startswith("|"):
        stripped = stripped[1:]
    if stripped.endswith("|"):
        stripped = stripped[:-1]
    return [_strip_md_inline(c) for c in stripped.split("|")]


def _repair_residual_markdown_in_html(html_text: str) -> str:
    """Repair saved TipTap HTML that accidentally wrapped raw Markdown lines in `<p>` tags.

    Converts `<p>### Heading</p>` -> `<h3>Heading</h3>`, `<p>- item</p>` -> `<ul><li>item</li></ul>`,
    and residual `**bold**` / `*italic*` outside HTML tags into `<strong>` / `<em>`.
    """
    if not html_text or not html_text.strip():
        return html_text

    has_residual = bool(
        re.search(r"\*\*[^*]+?\*\*", html_text)
        or re.search(r"(?:^|>|<br\s*/?>)\s*#{1,4}\s+", html_text, flags=re.IGNORECASE)
        or re.search(r"<p[^>]*>\s*[-*•]\s+", html_text, flags=re.IGNORECASE)
    )
    if not has_residual:
        return html_text

    out = html_text

    # 1. Split `<p>...<br/>...</p>` when any inner line begins with Markdown heading or bullet syntax
    def _split_p_br(m: re.Match) -> str:
        attrs, inner = m.group(1), m.group(2)
        parts = re.split(r"<br\s*/?>", inner, flags=re.IGNORECASE)
        if len(parts) > 1 and any(
            re.match(r"^\s*(?:#{1,4}\s+|[-*•]\s+)", pt.strip()) for pt in parts
        ):
            return "".join(
                f"<p{attrs}>{pt.strip()}</p>" for pt in parts if pt.strip()
            )
        return m.group(0)

    out = re.sub(r"<p([^>]*)>([\s\S]*?)</p>", _split_p_br, out, flags=re.IGNORECASE)

    # 2. Convert `<p>### Heading</p>` into `<hN>Heading</hN>`
    def _p_to_heading(m: re.Match) -> str:
        hashes, body = m.group(1), m.group(2).strip()
        lvl = min(4, max(2, len(hashes)))
        return f"<h{lvl}>{body}</h{lvl}>"

    out = re.sub(
        r"<p[^>]*>\s*(#{1,4})\s+([\s\S]*?)</p>",
        _p_to_heading,
        out,
        flags=re.IGNORECASE,
    )

    # 3. Convert consecutive `<p>- item</p>` blocks into `<ul><li>item</li></ul>`
    def _p_group_to_ul(m: re.Match) -> str:
        items = re.sub(
            r"<p[^>]*>\s*[-*•]\s+([\s\S]*?)</p>",
            lambda im: f"<li>{im.group(1).strip()}</li>",
            m.group(0),
            flags=re.IGNORECASE,
        )
        return f"<ul>{items}</ul>"

    out = re.sub(
        r"(?:<p[^>]*>\s*[-*•]\s+[\s\S]*?</p>\s*)+",
        _p_group_to_ul,
        out,
        flags=re.IGNORECASE,
    )

    # 4. Parse inline **bold** and *italic* strictly in text nodes (outside `<...>`)
    def _fmt_text_seg(m: re.Match) -> str:
        prefix, seg = m.group(1), m.group(2)
        seg = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", seg)
        seg = re.sub(r"\*\*([^*]+?)\*\*", r"<strong>\1</strong>", seg)
        seg = re.sub(r"(^|[^\w*])\*([^*\n]+?)\*(?=[^\w*]|$)", r"\1<em>\2</em>", seg)
        return prefix + seg

    out = re.sub(r"(>|^)([^<]+)(?=<|$)", _fmt_text_seg, out)
    return out


def _markdown_with_tables_to_html(markdown_text: str) -> str:
    """Convert Markdown text containing pipe tables into clean HTML with <table> tags."""
    if not markdown_text or not markdown_text.strip():
        return ""
    lines = markdown_text.splitlines()
    html_blocks: List[str] = []
    md_buf: List[str] = []
    i = 0

    def _flush_md() -> None:
        if md_buf:
            chunk = "\n".join(md_buf).strip()
            if chunk:
                html_blocks.append(markdown_to_clean_html(chunk))
            md_buf.clear()

    sep_re = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")
    while i < len(lines):
        ln = lines[i]
        if (
            ln.strip().startswith("|")
            and ln.strip().endswith("|")
            and i + 1 < len(lines)
            and sep_re.match(lines[i + 1])
        ):
            _flush_md()
            headers = _parse_pipe_row(ln)
            i += 2
            rows: List[List[str]] = []
            while i < len(lines) and lines[i].strip().startswith("|") and lines[i].strip().endswith("|"):
                rows.append(_parse_pipe_row(lines[i]))
                i += 1
            def _esc_cell(val: str) -> str:
                import html as _html
                escaped = _html.escape(val or "", quote=False)
                # Preserve inline bold/italic markdown inside cells
                escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
                escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
                return escaped

            th_html = "".join(f"<th>{_esc_cell(h)}</th>" for h in headers)
            tr_html = "".join(
                "<tr>" + "".join(f"<td>{_esc_cell(c)}</td>" for c in r) + "</tr>"
                for r in rows
            )
            html_blocks.append(f"<table><thead><tr>{th_html}</tr></thead><tbody>{tr_html}</tbody></table>")
            continue
        md_buf.append(ln)
        i += 1

    _flush_md()
    return "\n".join(html_blocks)


def _extract_abbreviations_from_markdown(md_str: str) -> Tuple[List[Tuple[str, str]], str]:
    """Extract '- **SIGLE** : Signification' lines and return (pairs, remaining_markdown)."""
    if not md_str or not md_str.strip():
        return [], ""
    pairs: List[Tuple[str, str]] = []
    remaining: List[str] = []
    abbr_re = re.compile(
        r"^(?:[-*•]\s+)?(?:\*\*|__)?([A-Za-z0-9À-ÖØ-öø-ÿ/+.-]{2,25}(?:\s+[A-Za-z0-9À-ÖØ-öø-ÿ/+.-]{1,10})?)(?:\*\*|__)?\s*[:–—-]\s+(.+)$"
    )
    for raw_line in md_str.splitlines():
        s = raw_line.strip()
        if not s:
            remaining.append("")
            continue
        if re.match(r"^#{1,6}\s+liste\s+des\s+abr[ée]viations", s, flags=re.IGNORECASE):
            continue
        m = abbr_re.match(s)
        if m:
            lhs = _strip_md_inline(m.group(1))
            rhs = _strip_md_inline(m.group(2))
            has_bullet_or_bold = s.startswith(("-", "*", "•", "**", "__"))
            has_upper_or_digit = any(ch.isupper() or ch.isdigit() for ch in lhs)
            if has_bullet_or_bold and has_upper_or_digit and len(lhs) <= 24:
                pairs.append((lhs, rhs))
                continue
        remaining.append(raw_line)
    return pairs, "\n".join(remaining).strip()


def _replace_text_in_element(element: ET.Element, mapping: Dict[str, str]) -> None:
    # 1. Fast pass on individual <w:t> nodes
    for t_node in element.iter(f"{{{W_NS}}}t"):
        if not t_node.text:
            continue
        new_text = t_node.text
        for old, new in mapping.items():
            if old in new_text:
                new_text = new_text.replace(old, new)
        t_node.text = new_text

    # 2. Paragraph-level pass for keys split across multiple <w:t> runs
    for p_node in element.iter(f"{{{W_NS}}}p"):
        if p_node.find(f".//{{{W_NS}}}txbxContent") is not None:
            continue
        t_nodes = [t for t in p_node.iter(f"{{{W_NS}}}t") if t.text is not None]
        if len(t_nodes) <= 1:
            continue
        combined = "".join(t.text or "" for t in t_nodes)
        updated = combined
        for old, new in mapping.items():
            if old in updated:
                updated = updated.replace(old, new)
        if updated != combined:
            t_nodes[0].text = updated
            for extra_t in t_nodes[1:]:
                extra_t.text = ""


def _force_cover_title_size(element: ET.Element, target_pt: int = 18) -> None:
    """Enforce exact font size (default 18 pt = 36 half-points) on the cover title box."""
    half_pts = str(max(12, target_pt) * 2)
    for p_node in element.iter(f"{{{W_NS}}}p"):
        combined = "".join(t.text or "" for t in p_node.iter(f"{{{W_NS}}}t"))
        if "{{TITLE}}" not in combined and "18 à 24" not in combined:
            continue
        pPr = p_node.find(f"{{{W_NS}}}pPr")
        if pPr is not None:
            rPr = pPr.find(f"{{{W_NS}}}rPr")
            if rPr is not None:
                for tag_name in ("sz", "szCs"):
                    el = rPr.find(f"{{{W_NS}}}{tag_name}")
                    if el is None:
                        el = OxmlElement(f"w:{tag_name}")
                        rPr.append(el)
                    el.set(f"{{{W_NS}}}val", half_pts)
        for r_node in p_node.iter(f"{{{W_NS}}}r"):
            rPr = r_node.find(f"{{{W_NS}}}rPr")
            if rPr is None:
                rPr = OxmlElement("w:rPr")
                r_node.insert(0, rPr)
            for tag_name in ("sz", "szCs"):
                el = rPr.find(f"{{{W_NS}}}{tag_name}")
                if el is None:
                    el = OxmlElement(f"w:{tag_name}")
                    rPr.append(el)
                el.set(f"{{{W_NS}}}val", half_pts)


def _apply_template_border_styles(doc: Document, fmt: FormattingRules) -> None:
    """Algorithmically apply border shape, corner radius, thickness, and color across cover & chapters."""
    color_hex = _resolve_accent_hex(fmt)

    border_pt = float(getattr(fmt, "box_border_width_pt", 2.5) or 2.5)
    border_pt = max(0.75, min(8.0, border_pt))
    raw_corner = getattr(fmt, "box_corner_radius_pct", None)
    corner_pct = int(18 if raw_corner is None else raw_corner)
    corner_pct = max(0, min(50, corner_pct))
    adj_fmla = f"val {corner_pct * 1000}"
    arc_vml = f"{int(round(corner_pct * 655.35))}f"
    ln_w_emu = str(int(round(border_pt * 12700)))
    page_border_sz = str(max(4, min(48, int(round(border_pt * 8)))))

    # Apply cover page border style (w:pgBorders on sectPr)
    for section in doc.sections:
        sectPr = section._sectPr
        pgBorders = sectPr.find(qn("w:pgBorders"))
        if pgBorders is not None:
            for side in ("top", "left", "bottom", "right"):
                el = pgBorders.find(qn(f"w:{side}"))
                if el is not None:
                    for theme_attr in ("w:themeColor", "w:themeShade", "w:themeTint"):
                        el.attrib.pop(qn(theme_attr), None)
                    if fmt.cover_border_style == "none":
                        el.set(qn("w:val"), "none")
                        el.set(qn("w:sz"), "0")
                    elif fmt.cover_border_style == "single":
                        el.set(qn("w:val"), "single")
                        el.set(qn("w:sz"), page_border_sz)
                        el.set(qn("w:color"), color_hex)
                    else:
                        el.set(qn("w:val"), "double")
                        el.set(qn("w:sz"), page_border_sz)
                        el.set(qn("w:color"), color_hex)

    # Apply DrawingML & VML chapter box styles (only <wps:wsp> shapes, never logo <pic:pic>)
    A_NS = "http://schemas.openxmlformats.org/drawingml/2006/main"
    V_NS = "urn:schemas-microsoft-com:vml"
    WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
    body = doc.element.body

    for wsp in body.iter(f"{{{WPS_NS}}}wsp"):
        spPr = wsp.find(f"{{{WPS_NS}}}spPr")
        if spPr is None:
            continue
        prstGeom = spPr.find(f"{{{A_NS}}}prstGeom")
        if prstGeom is not None:
            if corner_pct > 0:
                prstGeom.set("prst", "roundRect")
                avLst = prstGeom.find(f"{{{A_NS}}}avLst")
                if avLst is None:
                    avLst = OxmlElement("a:avLst")
                    prstGeom.append(avLst)
                for old_gd in list(avLst):
                    avLst.remove(old_gd)
                gd = OxmlElement("a:gd")
                gd.set("name", "adj")
                gd.set("fmla", adj_fmla)
                avLst.append(gd)
            else:
                prstGeom.set("prst", "rect")
        ln = spPr.find(f"{{{A_NS}}}ln")
        if ln is None:
            ln = OxmlElement("a:ln")
            spPr.append(ln)
        effective_ln = str(int(round(min(border_pt, 1.5) * 12700))) if fmt.chapter_box_style == "minimal" else ln_w_emu
        ln.set("w", effective_ln)
        if corner_pct > 0:
            ln.attrib.pop("cmpd", None)
            for m in list(ln.findall(f"{{{A_NS}}}miter")):
                ln.remove(m)
            if ln.find(f"{{{A_NS}}}round") is None:
                ln.append(parse_xml(f'<a:round xmlns:a="{A_NS}"/>'))
        for fill_tag in ("solidFill", "noFill", "gradFill"):
            for existing_fill in list(ln.findall(f"{{{A_NS}}}{fill_tag}")):
                ln.remove(existing_fill)
        solidFill = parse_xml(
            f'<a:solidFill xmlns:a="{A_NS}"><a:srgbClr val="{color_hex}"/></a:solidFill>'
        )
        ln.insert(0, solidFill)

        wsp_style = wsp.find(f"{{{WPS_NS}}}style")
        if wsp_style is not None:
            lnRef = wsp_style.find(f"{{{A_NS}}}lnRef")
            if lnRef is not None:
                for clr_child in list(lnRef):
                    lnRef.remove(clr_child)
                lnRef.append(parse_xml(f'<a:srgbClr xmlns:a="{A_NS}" val="{color_hex}"/>'))

    v_candidates = (
        list(body.iter(f"{{{V_NS}}}rect"))
        + list(body.iter(f"{{{V_NS}}}roundrect"))
        + [
            sh
            for sh in body.iter(f"{{{V_NS}}}shape")
            if ("strokecolor" in sh.attrib or sh.find(f"{{{V_NS}}}stroke") is not None)
        ]
    )
    for v_shape in v_candidates:
        is_box_rect = v_shape.tag in (f"{{{V_NS}}}rect", f"{{{V_NS}}}roundrect")
        if is_box_rect:
            if corner_pct > 0:
                v_shape.tag = f"{{{V_NS}}}roundrect"
                v_shape.set("arcsize", arc_vml)
            else:
                v_shape.tag = f"{{{V_NS}}}rect"
                if "arcsize" in v_shape.attrib:
                    del v_shape.attrib["arcsize"]
        effective_vml_pt = min(border_pt, 1.5) if fmt.chapter_box_style == "minimal" else border_pt
        v_shape.set("stroked", "t")
        v_shape.set("strokecolor", f"#{color_hex}")
        v_shape.set("strokeweight", f"{effective_vml_pt:.1f}pt")
        v_stroke = v_shape.find(f"{{{V_NS}}}stroke")
        if v_stroke is not None:
            v_stroke.set("color", f"#{color_hex}")
            if is_box_rect and corner_pct > 0:
                v_stroke.set("linestyle", "single")


def _center_grand_chapter_box(p_obj, fmt: FormattingRules) -> None:
    """Isolate and vertically + horizontally center a grand framed chapter title on its A4 page."""
    WP_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
    V_NS = "urn:schemas-microsoft-com:vml"

    # Strip any legacy inline page breaks inside the banner paragraph so we never double-break
    for br in list(p_obj._element.iter(f"{{{W_NS}}}br")):
        if br.get(f"{{{W_NS}}}type") == "page":
            parent = br.getparent()
            if parent is not None:
                parent.remove(br)

    p_obj.alignment = WD_ALIGN_PARAGRAPH.CENTER
    p_obj.paragraph_format.space_before = Pt(0)
    p_obj.paragraph_format.space_after = Pt(0)
    p_obj.paragraph_format.keep_together = True

    margin_cm = float(getattr(fmt, "margin_cm", 2.5) or 2.5)
    usable_w_cm = max(10.0, 21.0 - 2.0 * margin_cm)
    usable_h_cm = max(12.0, 29.7 - 2.0 * margin_cm)
    usable_w_emu = int(round(usable_w_cm * 360000))
    usable_w_pt = usable_w_cm * 28.3464567
    usable_h_pt = usable_h_cm * 28.3464567

    for anchor in p_obj._element.iter(f"{{{WP_NS}}}anchor"):
        ext = anchor.find(f"{{{WP_NS}}}extent")
        if ext is not None:
            try:
                cx = int(ext.get("cx") or "0")
                if cx > usable_w_emu - 180000:
                    ext.set("cx", str(usable_w_emu - 180000))
            except ValueError:
                pass

        for axis, rel_val in (("positionH", "margin"), ("positionV", "margin")):
            pos_el = anchor.find(f"{{{WP_NS}}}{axis}")
            if pos_el is None:
                pos_el = OxmlElement(f"wp:{axis}")
                anchor.insert(0, pos_el)
            pos_el.set("relativeFrom", rel_val)
            for child in list(pos_el):
                pos_el.remove(child)
            align_el = OxmlElement("wp:align")
            align_el.text = "center"
            pos_el.append(align_el)

    # Also update VML fallback shapes so alternate renderers center both horizontally & vertically
    for v_el in list(p_obj._element.iter(f"{{{V_NS}}}rect")) + list(p_obj._element.iter(f"{{{V_NS}}}roundrect")):
        style = v_el.get("style") or ""
        w_m = re.search(r"width:([0-9.]+)pt", style)
        h_m = re.search(r"height:([0-9.]+)pt", style)
        box_w_pt = float(w_m.group(1)) if w_m else 400.0
        box_h_pt = float(h_m.group(1)) if h_m else 93.0
        left_pt = max(0.0, (usable_w_pt - box_w_pt) / 2.0)
        top_pt = max(0.0, (usable_h_pt - box_h_pt) / 2.0)
        style = re.sub(r"margin-left:[^;]+", f"margin-left:{left_pt:.1f}pt", style)
        style = re.sub(r"margin-top:[^;]+", f"margin-top:{top_pt:.1f}pt", style)
        style = re.sub(r"mso-position-horizontal:[^;]+", "mso-position-horizontal:center", style)
        style = re.sub(r"mso-position-horizontal-relative:[^;]+", "mso-position-horizontal-relative:margin", style)
        style = re.sub(r"mso-position-vertical:[^;]+", "mso-position-vertical:center", style)
        style = re.sub(r"mso-position-vertical-relative:[^;]+", "mso-position-vertical-relative:margin", style)
        v_el.set("style", style)


def _set_anchor_box_text(
    p_obj,
    new_text: str,
    font_family: str = "Times New Roman",
) -> None:
    """Replace visible text inside a chapter box (DrawingML + VML txbxContent) cleanly on centered lines."""
    clean_txt = re.sub(r"\s+", " ", (new_text or "")).strip()
    safe_font = escape(font_family or "Times New Roman")
    WPS_NS = "http://schemas.microsoft.com/office/word/2010/wordprocessingShape"
    V_NS = "urn:schemas-microsoft-com:vml"

    # Center text vertically inside both DrawingML (<wps:bodyPr>) and VML (<v:textbox>) frames
    for body_pr in p_obj._element.iter(f"{{{WPS_NS}}}bodyPr"):
        body_pr.set("anchor", "ctr")
        body_pr.set("anchorCtr", "0")
    for v_tb in p_obj._element.iter(f"{{{V_NS}}}textbox"):
        style_attr = v_tb.get("style") or ""
        if "v-text-anchor" in style_attr:
            style_attr = re.sub(r"v-text-anchor\s*:\s*[^;]+", "v-text-anchor:middle", style_attr)
        else:
            sep = ";" if (style_attr and not style_attr.rstrip().endswith(";")) else ""
            style_attr = f"{style_attr}{sep}mso-fit-shape-to-text:false;v-text-anchor:middle"
        v_tb.set("style", style_attr)

    m_chap = re.match(r"^((?:CHAPITRE|CHAPTER)\s+[IVX]+\s*:\s*)(.+)$", clean_txt, flags=re.IGNORECASE)
    if m_chap:
        line1 = m_chap.group(1)  # keep trailing space so concatenated box text preserves exact title
        line2 = m_chap.group(2).strip()
        sz1_half = "30"  # 15 pt
        sz2_half = "30" if len(line2) > 20 else "34"  # 15 pt or 17 pt so long titles stay single-line
        lines_spec = [(line1, sz1_half, "60"), (line2, sz2_half, "0")]
    else:
        sz_half = "28" if len(clean_txt) > 24 else "32"
        lines_spec = [(clean_txt, sz_half, "0")]

    txbxs = list(p_obj._element.iter(f"{{{W_NS}}}txbxContent"))
    if txbxs:
        for txbx in txbxs:
            for old_p in list(txbx.findall(f"{{{W_NS}}}p")):
                txbx.remove(old_p)
            for l_txt, sz_val, after_dxa in lines_spec:
                p_xml = parse_xml(
                    f'<w:p {nsdecls("w")}>'
                    f'  <w:pPr>'
                    f'    <w:spacing w:before="0" w:after="{after_dxa}" w:line="260" w:lineRule="auto"/>'
                    f'    <w:jc w:val="center"/>'
                    f'    <w:rPr>'
                    f'      <w:rFonts w:ascii="{safe_font}" w:eastAsia="{safe_font}" w:hAnsi="{safe_font}" w:cs="{safe_font}"/>'
                    f'      <w:b/><w:bCs/><w:color w:val="000000"/>'
                    f'      <w:sz w:val="{sz_val}"/><w:szCs w:val="{sz_val}"/>'
                    f'    </w:rPr>'
                    f'  </w:pPr>'
                    f'  <w:r>'
                    f'    <w:rPr>'
                    f'      <w:rFonts w:ascii="{safe_font}" w:eastAsia="{safe_font}" w:hAnsi="{safe_font}" w:cs="{safe_font}"/>'
                    f'      <w:b/><w:bCs/><w:color w:val="000000"/>'
                    f'      <w:sz w:val="{sz_val}"/><w:szCs w:val="{sz_val}"/>'
                    f'    </w:rPr>'
                    f'    <w:t xml:space="preserve">{escape(l_txt)}</w:t>'
                    f'  </w:r>'
                    f'</w:p>'
                )
                txbx.append(p_xml)
        return

    ts = list(p_obj._element.iter(f"{{{W_NS}}}t"))
    if ts:
        ts[0].text = clean_txt
        for extra in ts[1:]:
            extra.text = ""


_MASTER_TEMPLATE_LOCK = threading.Lock()
_MASTER_TEMPLATE_READY = False


def ensure_master_template(force: bool = False) -> Path:
    """Create a clean, parameterized FMSB master template from 2025_Canevas_protocole.docx.

    Thread-safe and atomic: builds once per process via a temporary file and os.replace()
    so concurrent DOCX/PDF exports never read a truncated template file.
    """
    global _MASTER_TEMPLATE_READY
    settings = get_settings()
    target_path = settings.templates_dir / "fmsb_master_template.docx"
    if _MASTER_TEMPLATE_READY and not force and target_path.exists() and target_path.stat().st_size > 0:
        return target_path

    with _MASTER_TEMPLATE_LOCK:
        if _MASTER_TEMPLATE_READY and not force and target_path.exists() and target_path.stat().st_size > 0:
            return target_path
        if not SOURCE_CANVAS_DOCX.exists():
            raise FileNotFoundError(f"Fichier source introuvable : {SOURCE_CANVAS_DOCX}")

        target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target_path.with_name(f".fmsb_master_template.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp.docx")
        try:
            shutil.copyfile(SOURCE_CANVAS_DOCX, tmp_path)
            doc = Document(str(tmp_path))

            if len(doc.tables) >= 1:
                t0 = doc.tables[0]
                for row in t0.rows:
                    for cell in row.cells:
                        for p in cell.paragraphs:
                            if "DEPARTEMENT DE SANTE PUBLIQUE" in p.text:
                                for run in p.runs:
                                    run.text = run.text.replace(
                                        "DEPARTEMENT DE SANTE PUBLIQUE",
                                        "DEPARTEMENT DE {{DEPARTMENT_FR}}",
                                    )
                            if "DEPARTEMENT OF PUBLIC HEALTH" in p.text:
                                for run in p.runs:
                                    run.text = run.text.replace(
                                        "DEPARTEMENT OF PUBLIC HEALTH",
                                        "DEPARTMENT OF {{DEPARTMENT_EN}}",
                                    )

            if len(doc.tables) >= 2:
                t1 = doc.tables[1]
                if len(t1.rows) >= 1 and len(t1.rows[0].cells) >= 3:
                    dir_cell = t1.rows[0].cells[0]
                    dir_cell.text = ""
                    p_lbl = dir_cell.paragraphs[0]
                    p_lbl.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    r_lbl = p_lbl.add_run("Directeur")
                    r_lbl.bold = True
                    p_val = dir_cell.add_paragraph("{{DIRECTOR}}")
                    p_val.alignment = WD_ALIGN_PARAGRAPH.CENTER

                    codir_cell = t1.rows[0].cells[2]
                    codir_cell.text = ""
                    p_clbl = codir_cell.paragraphs[0]
                    p_clbl.alignment = WD_ALIGN_PARAGRAPH.CENTER
                    r_clbl = p_clbl.add_run("Co-directeur(s)")
                    r_clbl.bold = True
                    p_cval = codir_cell.add_paragraph("{{CO_DIRECTORS}}")
                    p_cval.alignment = WD_ALIGN_PARAGRAPH.CENTER

            body = doc.element.body
            body_children = list(body)
            keep_markers = {
                "TABLE DE MATIERES",
                "ABREVIATIONS, ACRONYMES & SIGLES",
                "Chapitre I",
                "Chapitre II",
                "REFERENCES",
                "ANNEXES",
            }

            to_remove = []
            past_cover = False
            for elem in body_children:
                tag = elem.tag.split("}")[-1]
                if tag == "sectPr":
                    continue
                full_text = "".join(t.text for t in elem.iter(f"{{{W_NS}}}t") if t.text).strip()

                if "Année académique" in full_text:
                    _replace_text_in_element(elem, {"2025-2026": "{{ACADEMIC_YEAR}}"})
                    past_cover = True
                    continue

                if not past_cover:
                    _force_cover_title_size(elem, 18)
                    _replace_text_in_element(
                        elem,
                        {
                            "18 à 24 …": "{{TITLE}}",
                            "Protocole rédigé en vue de l’obtention du … par\xa0:": "Protocole rédigé en vue de l’obtention du {{DEGREE_LABEL}} par :",
                            "Protocole rédigé en vue de l’obtention du … par :": "Protocole rédigé en vue de l’obtention du {{DEGREE_LABEL}} par :",
                            "Noms & prénoms,": "{{AUTHOR_NAME}}",
                            "Mat\xa0N°": "Matricule : {{MATRICULE}}",
                            "Mat N°": "Matricule : {{MATRICULE}}",
                        },
                    )
                    continue

                if not any(m in full_text for m in keep_markers):
                    to_remove.append(elem)

            for elem in to_remove:
                body.remove(elem)

            # Normalize the 5 grand chapter boxes inside the master template itself
            for p in doc.paragraphs:
                txt = "".join(t.text for t in p._element.iter(f"{{{W_NS}}}t") if t.text).strip()
                if "METHODLOGIE" in txt or "METHODOLOGIE" in txt:
                    _set_anchor_box_text(p, FMSB_CHAPTER_TITLES["chapitre_3"])
                elif "REVUE DE LA LITT" in txt or "Chapitre II" in txt:
                    _set_anchor_box_text(p, FMSB_CHAPTER_TITLES["chapitre_2"])
                elif "Chapitre I" in txt or "Problematique" in txt:
                    _set_anchor_box_text(p, FMSB_CHAPTER_TITLES["chapitre_1"])
                elif "REFERENCES" in txt:
                    _set_anchor_box_text(p, FMSB_CHAPTER_TITLES["references"])
                elif "ANNEXES" in txt:
                    _set_anchor_box_text(p, FMSB_CHAPTER_TITLES["annexes"])

            _strip_header_page_numbers(doc)
            doc.save(str(tmp_path))
            os.replace(tmp_path, target_path)
            _MASTER_TEMPLATE_READY = True
            return target_path
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass


def _apply_run_font(
    run,
    fmt: FormattingRules,
    size_pt: Optional[int] = None,
    bold: bool = False,
    italic: bool = False,
    underline: bool = False,
    color_rgb: Optional[RGBColor] = None,
) -> None:
    run.font.name = fmt.font_family
    run.font.size = Pt(size_pt or fmt.body_font_size_pt)
    run.bold = bold
    run.italic = italic
    run.underline = underline
    if color_rgb is not None:
        run.font.color.rgb = color_rgb
    rPr = run._element.get_or_add_rPr()
    rFonts = rPr.find(qn("w:rFonts"))
    if rFonts is None:
        rFonts = OxmlElement("w:rFonts")
        rPr.insert(0, rFonts)
    rFonts.set(qn("w:ascii"), fmt.font_family)
    rFonts.set(qn("w:hAnsi"), fmt.font_family)
    rFonts.set(qn("w:cs"), fmt.font_family)


_INLINE_MD_RUN_RE = re.compile(r"(\*\*\*[^*]+\*\*\*|\*\*[^*]+\*\*|__[^_]+__|(?<!\*)\*[^*]+\*(?!\*))")


def _add_inline_md_runs(
    p_obj,
    raw_text: str,
    fmt: FormattingRules,
    size_pt: Optional[float] = None,
    base_bold: bool = False,
    base_italic: bool = False,
    color_rgb: Optional[RGBColor] = None,
) -> None:
    """Append runs to p_obj preserving inline ***bold+italic***, **bold**, __bold__, and *italic*."""
    sz = size_pt if size_pt is not None else fmt.body_font_size_pt
    for tok in _INLINE_MD_RUN_RE.split(raw_text or ""):
        if not tok:
            continue
        is_b = base_bold
        is_i = base_italic
        seg = tok
        if tok.startswith("***") and tok.endswith("***") and len(tok) > 6:
            is_b, is_i, seg = True, True, tok[3:-3]
        elif (tok.startswith("**") and tok.endswith("**") and len(tok) > 4) or (
            tok.startswith("__") and tok.endswith("__") and len(tok) > 4
        ):
            is_b, seg = True, tok[2:-2]
        elif tok.startswith("*") and tok.endswith("*") and len(tok) > 2:
            is_i, seg = True, tok[1:-1]
        r = p_obj.add_run(seg)
        _apply_run_font(r, fmt, size_pt=sz, bold=is_b, italic=is_i, color_rgb=color_rgb)


def _apply_paragraph_rules(p, fmt: FormattingRules, align_override: Optional[WD_ALIGN_PARAGRAPH] = None) -> None:
    align_map = {
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
    }
    p.alignment = align_override or align_map.get(fmt.text_align, WD_ALIGN_PARAGRAPH.JUSTIFY)
    p.paragraph_format.line_spacing = fmt.line_spacing
    p.paragraph_format.space_after = Pt(6)


def _insert_field(paragraph, instruction: str, cached_text: Optional[str] = None) -> None:
    run = paragraph.add_run()
    fldChar1 = parse_xml(r'<w:fldChar %s w:fldCharType="begin"/>' % nsdecls("w"))
    instrText = parse_xml(r'<w:instrText %s xml:space="preserve"> %s </w:instrText>' % (nsdecls("w"), instruction))
    fldChar2 = parse_xml(r'<w:fldChar %s w:fldCharType="separate"/>' % nsdecls("w"))
    fldChar3 = parse_xml(r'<w:fldChar %s w:fldCharType="end"/>' % nsdecls("w"))
    run._r.append(fldChar1)
    run._r.append(instrText)
    run._r.append(fldChar2)
    if cached_text:
        t_el = OxmlElement("w:t")
        t_el.text = cached_text
        run._r.append(t_el)
    run._r.append(fldChar3)


def _set_paragraph_outline(
    p_obj,
    level_zero_based: int,
    invisible_toc_label: Optional[str] = None,
) -> None:
    """Attach OOXML <w:outlineLvl> to include paragraph in Word automatic TOC."""
    pPr = p_obj._p.get_or_add_pPr()
    for existing in list(pPr.findall(qn("w:outlineLvl"))):
        pPr.remove(existing)
    ol = OxmlElement("w:outlineLvl")
    ol.set(qn("w:val"), str(max(0, min(8, int(level_zero_based)))))
    rpr = pPr.find(qn("w:rPr"))
    if rpr is not None:
        rpr.addprevious(ol)
    else:
        pPr.append(ol)

    if invisible_toc_label:
        # Remove any stale hidden 1pt white TOC label direct <w:r> runs before appending
        MC_AC = "{http://schemas.openxmlformats.org/markup-compatibility/2006}AlternateContent"
        for child_r in list(p_obj._p.findall(qn("w:r"))):
            if (
                child_r.find(qn("w:t")) is not None
                and child_r.find(qn("w:drawing")) is None
                and child_r.find(qn("w:pict")) is None
                and child_r.find(qn("w:br")) is None
                and child_r.find(MC_AC) is None
            ):
                rPr = child_r.find(qn("w:rPr"))
                sz_el = rPr.find(qn("w:sz")) if rPr is not None else None
                clr_el = rPr.find(qn("w:color")) if rPr is not None else None
                if (sz_el is not None and sz_el.get(qn("w:val")) == "2") or (
                    clr_el is not None and (clr_el.get(qn("w:val")) or "").upper() == "FFFFFF"
                ):
                    p_obj._p.remove(child_r)
        p_obj.add_run()
        r = p_obj.runs[-1]
        r.text = invisible_toc_label
        r.font.size = Pt(1)
        r.font.color.rgb = RGBColor(255, 255, 255)
    else:
        p_obj.alignment = WD_ALIGN_PARAGRAPH.LEFT
        p_obj.paragraph_format.keep_with_next = True


def _insert_caption_with_seq(
    doc: Document,
    anchor_p,
    seq_label: str,
    num_val: int,
    separator: str,
    title_text: str,
    fmt: FormattingRules,
    size_pt: int = 11,
    bold: bool = True,
    italic: bool = False,
    align: WD_ALIGN_PARAGRAPH = WD_ALIGN_PARAGRAPH.LEFT,
    keep_with_next_override: Optional[bool] = None,
):
    """Insert a numbered caption containing a Word SEQ field for List of Tables / Figures."""
    new_p = OxmlElement("w:p")
    anchor_p._p.addnext(new_p)
    p_obj = doc.paragraphs[0].__class__(new_p, anchor_p._parent)
    p_obj.alignment = align
    p_obj.paragraph_format.line_spacing = fmt.line_spacing
    p_obj.paragraph_format.space_before = Pt(4)
    p_obj.paragraph_format.space_after = Pt(4)
    p_obj.paragraph_format.keep_together = True
    p_obj.paragraph_format.keep_with_next = (
        keep_with_next_override if keep_with_next_override is not None else (seq_label == "Tableau")
    )

    r_prefix = p_obj.add_run(f"{seq_label} ")
    _apply_run_font(r_prefix, fmt, size_pt=size_pt, bold=bold, italic=italic)

    use_roman_tbl = (
        seq_label.lower() in ("tableau", "table")
        and (getattr(fmt, "table_numbering_style", "arabic") or "arabic").strip().lower() == "roman"
    )
    if use_roman_tbl:
        from app.services.page_layout_engine import int_to_roman as _int_to_roman_tbl

        roman_lbl = _int_to_roman_tbl(num_val).upper()
        _insert_field(p_obj, f"SEQ {seq_label} \\* ROMAN", cached_text=roman_lbl)
    else:
        _insert_field(p_obj, f"SEQ {seq_label} \\* ARABIC", cached_text=str(num_val))
    _apply_run_font(p_obj.runs[-1], fmt, size_pt=size_pt, bold=bold, italic=italic)

    clean_title = clean_caption_title(title_text or "", seq_label) or (title_text or "")

    r_title = p_obj.add_run(f"{separator}{clean_title}")
    _apply_run_font(r_title, fmt, size_pt=size_pt, bold=bold, italic=italic)
    return p_obj


def _set_cell_shading(cell, fill_hex: str) -> None:
    shading = parse_xml(f'<w:shd {nsdecls("w")} w:fill="{fill_hex}"/>')
    cell._tc.get_or_add_tcPr().append(shading)


def _set_table_borders(tbl) -> None:
    borders = parse_xml(
        f'<w:tblBorders {nsdecls("w")}>'
        '<w:top w:val="single" w:sz="4" w:space="0" w:color="999999"/>'
        '<w:left w:val="single" w:sz="4" w:space="0" w:color="999999"/>'
        '<w:bottom w:val="single" w:sz="4" w:space="0" w:color="999999"/>'
        '<w:right w:val="single" w:sz="4" w:space="0" w:color="999999"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="CCCCCC"/>'
        '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="CCCCCC"/>'
        "</w:tblBorders>"
    )
    tbl._tbl.tblPr.append(borders)


def _estimate_word_table_height_pt(
    headers: List[str],
    rows: List[List[str]],
    fmt: FormattingRules,
) -> float:
    """Estimate rendered table height (in pt) on an A4 page to decide single-page keep-together vs multi-page flow."""
    n_cols = max(1, len(headers))
    margin_cm = float(getattr(fmt, "margin_cm", 2.5) or 2.5)
    usable_w_cm = max(10.0, 21.0 - 2.0 * margin_cm)
    usable_w_pt = usable_w_cm * 28.3465
    col_w_pt = usable_w_pt / n_cols
    cell_font_pt = max(9.0, float(fmt.body_font_size_pt or 12) - 2.0)
    chars_per_line = max(8.0, (col_w_pt - 12.0) / (cell_font_pt * 0.52))

    def _row_h(cells: List[str], f_pt: float) -> float:
        max_lines = 1
        for c in cells:
            txt = str(c or "").strip()
            if not txt:
                continue
            lines = sum(max(1, int((len(part) + chars_per_line - 1) // chars_per_line)) for part in txt.splitlines())
            if lines > max_lines:
                max_lines = lines
        return max_lines * (f_pt * 1.28) + 10.0

    # Caption (~22 pt) + header row + all data rows
    total_h = 22.0 + _row_h(headers, max(9.0, float(fmt.body_font_size_pt or 12) - 1.0))
    for r in rows:
        total_h += _row_h([str(c or "") for c in r], cell_font_pt)
    return total_h


def _compute_table_col_widths_dxa(
    headers: List[str],
    rows: List[List[str]],
    usable_w_dxa: int,
) -> List[int]:
    """Compute proportional fixed column widths (dxa) so numeric/short columns stay compact and text columns don't wrap."""
    n_cols = max(1, len(headers))
    if n_cols == 1:
        return [usable_w_dxa]

    col_weights: List[float] = []
    is_numeric_col: List[bool] = []
    for ci in range(n_cols):
        h_txt = re.sub(r"\s+", " ", str(headers[ci] or "")).strip()
        h_low = h_txt.lower()
        vals = [re.sub(r"[*_`\s]+", " ", str(r[ci] if ci < len(r) else "")).strip() for r in rows]
        non_empty = [v for v in vals if v]

        # Numeric / symbol / short-code heuristics
        num_hits = sum(
            1
            for v in non_empty
            if re.fullmatch(r"[\d\s.,+\-%/€$]+(?:\s*FCFA)?|[●■✓✔✗×]", v, flags=re.IGNORECASE)
        )
        mostly_symbol_or_short_num = bool(non_empty) and (
            num_hits >= max(1, int(0.65 * len(non_empty)))
        )
        is_month_gantt = bool(
            re.search(r"\b(?:jan|f[ée]v|mar|avr|mai|juin|juil|ao[ûu]t|sep|oct|nov|d[ée]c)\b", h_low)
            and all(len(v) <= 3 for v in non_empty)
        )
        is_qty_col = h_low in ("qté", "qte", "qty", "quantité", "quantity", "n°", "#", "oui", "non", "yes", "no")

        if is_month_gantt or is_qty_col or (mostly_symbol_or_short_num and max((len(v) for v in non_empty), default=0) <= 5):
            # Compact column
            is_numeric_col.append(True)
            col_weights.append(max(6.0, min(14.0, len(h_txt) * 0.75)))
        elif mostly_symbol_or_short_num or any(k in h_low for k in ("prix", "unit", "total", "fcfa", "montant", "cost", "price")):
            is_numeric_col.append(True)
            max_len = max([len(h_txt)] + [len(v) for v in non_empty], default=8)
            col_weights.append(max(10.0, min(20.0, max_len * 0.9)))
        else:
            is_numeric_col.append(False)
            lens = sorted(len(v) for v in non_empty) if non_empty else [len(h_txt)]
            p85 = lens[min(len(lens) - 1, int(0.85 * len(lens)))]
            eff_len = max(len(h_txt), p85)
            col_weights.append(max(14.0, min(72.0, eff_len * 0.85)))

    total_w = sum(col_weights) or float(n_cols)
    min_col_dxa = max(560, min(1150, usable_w_dxa // max(n_cols + 1, 2)))
    widths = [max(min_col_dxa, int(round(usable_w_dxa * (w / total_w)))) for w in col_weights]

    # Normalize exact sum to usable_w_dxa
    diff = usable_w_dxa - sum(widths)
    if diff != 0:
        # Adjust widest non-numeric (or widest overall) column
        candidates = [i for i, num in enumerate(is_numeric_col) if not num] or list(range(n_cols))
        target_i = max(candidates, key=lambda idx: widths[idx])
        widths[target_i] = max(min_col_dxa, widths[target_i] + diff)
    return widths


def _is_numeric_or_symbol_cell(val: str) -> Optional[WD_ALIGN_PARAGRAPH]:
    s = (val or "").strip()
    if not s:
        return None
    if s in ("●", "■", "✓", "✔", "✗", "×", "Oui", "Non", "Yes", "No", "—", "-"):
        return WD_ALIGN_PARAGRAPH.CENTER
    if re.fullmatch(r"[\d\s.,+\-%]+(?:\s*FCFA)?", s, flags=re.IGNORECASE):
        return WD_ALIGN_PARAGRAPH.RIGHT
    return None


def _insert_table_after(
    doc: Document,
    anchor_p,
    headers: List[str],
    rows: List[List[str]],
    fmt: FormattingRules,
    colored_cells: Optional[Dict[Tuple[int, int], str]] = None,
    compact: bool = False,
    keep_with_caption_below: bool = False,
):
    """Create a styled Word table and move it directly after anchor_p.

    Pagination rules:
    - If `compact=True` (e.g. Budget prévisionnel) or the table fits on a single A4 page,
      use tight spacing and lock all rows together via `keep_with_next` so the entire table
      stays intact on a single page.
    - If `keep_with_caption_below=True`, the last row also sets `keep_with_next=True` so
      the table caption placed underneath never separates from the table.
    - If the table is genuinely taller than a single full page, allow natural multi-page flow WITHOUT
      repeating a second table header/label on the continuation page.
    """
    safe_headers = headers if headers else ["Colonne 1"]
    tbl = doc.add_table(rows=1 + len(rows), cols=len(safe_headers))
    tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    tbl.autofit = False
    _set_table_borders(tbl)

    margin_cm = float(getattr(fmt, "margin_cm", 2.5) or 2.5)
    usable_w_cm = max(10.0, 21.0 - 2.0 * margin_cm)
    usable_w_dxa = int(round(usable_w_cm * 566.929))
    col_widths_dxa = _compute_table_col_widths_dxa(safe_headers, rows, usable_w_dxa)

    # Apply explicit fixed layout + tblW + tblGrid so Word and LibreOffice honor proportional widths
    tblPr = tbl._tbl.tblPr
    for tag in ("w:tblW", "w:tblLayout"):
        for old in list(tblPr.findall(qn(tag))):
            tblPr.remove(old)
    tblPr.append(parse_xml(f'<w:tblW {nsdecls("w")} w:w="{usable_w_dxa}" w:type="dxa"/>'))
    tblPr.append(parse_xml(f'<w:tblLayout {nsdecls("w")} w:type="fixed"/>'))

    tblGrid = tbl._tbl.find(qn("w:tblGrid"))
    if tblGrid is None:
        tblGrid = OxmlElement("w:tblGrid")
        tblPr.addnext(tblGrid)
    else:
        for old_gc in list(tblGrid.findall(qn("w:gridCol"))):
            tblGrid.remove(old_gc)
    for w_dxa in col_widths_dxa:
        gc = OxmlElement("w:gridCol")
        gc.set(qn("w:w"), str(w_dxa))
        tblGrid.append(gc)

    def _set_cell_w_dxa(cell, w_dxa: int) -> None:
        tcPr = cell._tc.get_or_add_tcPr()
        for old_w in list(tcPr.findall(qn("w:tcW"))):
            tcPr.remove(old_w)
        tcPr.append(parse_xml(f'<w:tcW {nsdecls("w")} w:w="{w_dxa}" w:type="dxa"/>'))

    # Keep preceding heading/caption glued to table start
    anchor_txt = "".join(t.text for t in anchor_p._p.iter(qn("w:t")) if t.text).strip()
    if anchor_txt and (
        re.match(r"^(?:Tableau|Table)\s+\d+", anchor_txt, flags=re.IGNORECASE)
        or anchor_p.paragraph_format.keep_with_next
    ):
        anchor_p.paragraph_format.keep_together = True
        anchor_p.paragraph_format.keep_with_next = True

    usable_h_cm = max(16.0, 29.7 - 2.0 * margin_cm)
    usable_h_pt = usable_h_cm * 28.3465 - 36.0
    est_h_pt = _estimate_word_table_height_pt(safe_headers, rows, fmt)
    use_compact = compact or (10 <= len(rows) <= 22 and est_h_pt > usable_h_pt * 0.78)
    keep_all_rows = use_compact or (est_h_pt <= (usable_h_pt * 0.86))

    hdr_size_pt = 9.5 if use_compact else max(9, fmt.body_font_size_pt - 1)
    cell_size_pt = 9 if use_compact else max(9, fmt.body_font_size_pt - 2)

    hdr_trPr = tbl.rows[0]._tr.get_or_add_trPr()
    hdr_trPr.append(parse_xml(f'<w:cantSplit {nsdecls("w")}/>'))
    hdr_trPr.append(parse_xml(f'<w:tblHeader {nsdecls("w")}/>'))
    for ci, h_txt in enumerate(safe_headers):
        cell = tbl.rows[0].cells[ci]
        _set_cell_w_dxa(cell, col_widths_dxa[ci])
        # Classic Microsoft Word academic table header: no colored background fill, bold black text, crisp bottom rule
        tcPr = cell._tc.get_or_add_tcPr()
        tcPr.append(
            parse_xml(
                f'<w:tcBorders {nsdecls("w")}>'
                '<w:bottom w:val="single" w:sz="10" w:space="0" w:color="000000"/>'
                '</w:tcBorders>'
            )
        )
        if use_compact:
            _set_cell_margins(cell, top=24, bottom=24, left=65, right=65)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0 if use_compact else 2)
        p.paragraph_format.line_spacing = 1.0 if use_compact else 1.15
        p.paragraph_format.keep_with_next = True
        run = p.add_run(h_txt)
        _apply_run_font(run, fmt, size_pt=hdr_size_pt, bold=True, color_rgb=RGBColor(0, 0, 0))

    # Data rows
    for ri, row_vals in enumerate(rows):
        row_obj = tbl.rows[ri + 1]
        row_trPr = row_obj._tr.get_or_add_trPr()
        row_trPr.append(parse_xml(f'<w:cantSplit {nsdecls("w")}/>'))
        is_last_row = ri == len(rows) - 1
        for ci in range(len(safe_headers)):
            val = row_vals[ci] if ci < len(row_vals) else ""
            cell = row_obj.cells[ci]
            _set_cell_w_dxa(cell, col_widths_dxa[ci])
            if colored_cells and (ri, ci) in colored_cells:
                _set_cell_shading(cell, colored_cells[(ri, ci)])
            if use_compact:
                _set_cell_margins(cell, top=22, bottom=22, left=65, right=65)
            p = cell.paragraphs[0]
            cell_str = str(val or "")
            auto_align = _is_numeric_or_symbol_cell(cell_str)
            p.alignment = auto_align if auto_align is not None else WD_ALIGN_PARAGRAPH.LEFT
            p.paragraph_format.space_before = Pt(0)
            p.paragraph_format.space_after = Pt(0 if use_compact else 2)
            p.paragraph_format.line_spacing = 1.0 if use_compact else 1.15
            if (keep_all_rows and not is_last_row) or (keep_with_caption_below and is_last_row):
                p.paragraph_format.keep_with_next = True
            base_bold = bool(use_compact and is_last_row and ci in (0, len(safe_headers) - 1))
            # Render inline Markdown **bold**, *italic*, and $math$ cleanly inside table cells
            if "**" in cell_str or "*" in cell_str or "$" in cell_str:
                for tok in re.split(r"(\*\*[^*]+\*\*|\*[^*]+\*)", cell_str):
                    if not tok:
                        continue
                    tok_bold = base_bold
                    tok_italic = False
                    tok_txt = tok
                    if tok.startswith("**") and tok.endswith("**") and len(tok) > 4:
                        tok_bold = True
                        tok_txt = tok[2:-2]
                    elif tok.startswith("*") and tok.endswith("*") and len(tok) > 2:
                        tok_italic = True
                        tok_txt = tok[1:-1]
                    if "$" in tok_txt:
                        for seg_kind, seg_val in split_math_segments(tok_txt):
                            out_val = latex_to_plain_math(seg_val) if seg_kind != "text" else seg_val
                            r = p.add_run(out_val)
                            _apply_run_font(r, fmt, size_pt=cell_size_pt, bold=tok_bold, italic=(tok_italic or seg_kind != "text"))
                    else:
                        r = p.add_run(tok_txt)
                        _apply_run_font(r, fmt, size_pt=cell_size_pt, bold=tok_bold, italic=tok_italic)
            else:
                run = p.add_run(cell_str)
                _apply_run_font(run, fmt, size_pt=cell_size_pt, bold=base_bold)

    # Move table XML right after anchor_p
    anchor_p._p.addnext(tbl._tbl)
    # Create a compact trailing spacer paragraph (or direct anchor for caption below)
    spacer = OxmlElement("w:p")
    tbl._tbl.addnext(spacer)
    spacer_p = doc.paragraphs[0].__class__(spacer, anchor_p._parent)
    spacer_p.paragraph_format.space_before = Pt(0)
    spacer_p.paragraph_format.space_after = Pt(2 if keep_with_caption_below else 4)
    spacer_p.paragraph_format.line_spacing = 1.0
    if keep_with_caption_below:
        spacer_p.paragraph_format.keep_with_next = True
    return spacer_p


def _set_cell_margins(cell, top: int = 60, bottom: int = 60, left: int = 100, right: int = 100) -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    for old in list(tcPr.findall(qn("w:tcMar"))):
        tcPr.remove(old)
    tcMar = parse_xml(
        f'<w:tcMar {nsdecls("w")}>'
        f'<w:top w:w="{top}" w:type="dxa"/>'
        f'<w:left w:w="{left}" w:type="dxa"/>'
        f'<w:bottom w:w="{bottom}" w:type="dxa"/>'
        f'<w:right w:w="{right}" w:type="dxa"/>'
        "</w:tcMar>"
    )
    tcPr.append(tcMar)


def _set_cell_borders(cell, color: str = "475569", sz: str = "6") -> None:
    tcPr = cell._tc.get_or_add_tcPr()
    for old in list(tcPr.findall(qn("w:tcBorders"))):
        tcPr.remove(old)
    tcBorders = parse_xml(
        f'<w:tcBorders {nsdecls("w")}>'
        f'<w:top w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'<w:left w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'<w:bottom w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        f'<w:right w:val="single" w:sz="{sz}" w:space="0" w:color="{color}"/>'
        "</w:tcBorders>"
    )
    tcPr.append(tcBorders)


def _set_table_borderless(tbl) -> None:
    tblPr = tbl._tbl.tblPr
    for old in list(tblPr.findall(qn("w:tblBorders"))):
        tblPr.remove(old)
    tblPr.append(
        parse_xml(
            f'<w:tblBorders {nsdecls("w")}>'
            '<w:top w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:bottom w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
            "</w:tblBorders>"
        )
    )


def _ensure_tc_ends_with_p(cell) -> None:
    """OOXML requires every <w:tc> to end with a <w:p> element after nested <w:tbl>."""
    if len(cell._tc) == 0 or not cell._tc[-1].tag.endswith("}p"):
        trailing_p = parse_xml(
            f'<w:p {nsdecls("w")}>'
            '<w:pPr><w:spacing w:before="0" w:after="0" w:line="40" w:lineRule="exact"/></w:pPr>'
            "</w:p>"
        )
        cell._tc.append(trailing_p)


def _append_inline_checkbox(
    p,
    label_text: str,
    cb_png_bytes: bytes,
    fmt: FormattingRules,
    size_pt: float = 9.5,
) -> None:
    r_img = p.add_run()
    r_img.add_picture(io.BytesIO(cb_png_bytes), width=Cm(0.36), height=Cm(0.36))
    r_lbl = p.add_run(f" {label_text}    ")
    _apply_run_font(r_lbl, fmt, size_pt=size_pt, bold=False, color_rgb=RGBColor(30, 41, 59))


def _append_fill_box_in_cell(
    doc: Document,
    cell,
    fmt: FormattingRules,
    width_cm: float = 4.4,
    height_cm: float = 0.56,
    unit_label: str = "",
    prefix_label: str = "",
) -> None:
    if prefix_label:
        p_pre = cell.add_paragraph() if (len(cell.paragraphs) > 1 or cell.paragraphs[0].text or len(cell.paragraphs[0].runs) > 0) else cell.paragraphs[0]
        p_pre.paragraph_format.space_before = Pt(3)
        p_pre.paragraph_format.space_after = Pt(2)
        rp = p_pre.add_run(f"▸ {prefix_label} :")
        _apply_run_font(rp, fmt, size_pt=8.5, italic=True, color_rgb=RGBColor(71, 85, 105))

    cols = 2 if unit_label else 1
    sub_tbl = doc.add_table(rows=1, cols=cols)
    sub_tbl.alignment = WD_TABLE_ALIGNMENT.LEFT
    sub_tbl.autofit = False
    _set_table_borderless(sub_tbl)
    row = sub_tbl.rows[0]
    row.height = Cm(height_cm)
    trPr = row._tr.get_or_add_trPr()
    trPr.append(parse_xml(f'<w:cantSplit {nsdecls("w")}/>'))

    box_cell = row.cells[0]
    box_cell.width = Cm(width_cm)
    _set_cell_shading(box_cell, "F8FAFC")
    _set_cell_borders(box_cell, color="475569", sz="8")
    _set_cell_margins(box_cell, top=40, bottom=40, left=80, right=80)
    bp = box_cell.paragraphs[0]
    bp.paragraph_format.space_before = Pt(0)
    bp.paragraph_format.space_after = Pt(0)
    br = bp.add_run(" ")
    _apply_run_font(br, fmt, size_pt=9.5, color_rgb=RGBColor(100, 116, 139))

    if unit_label:
        u_cell = row.cells[1]
        u_cell.width = Cm(3.2)
        _set_cell_margins(u_cell, top=40, bottom=40, left=100, right=40)
        up = u_cell.paragraphs[0]
        up.paragraph_format.space_before = Pt(0)
        up.paragraph_format.space_after = Pt(0)
        ur = up.add_run(unit_label)
        _apply_run_font(ur, fmt, size_pt=9.5, bold=True, italic=True, color_rgb=RGBColor(71, 85, 105))

    # Remove empty initial placeholder paragraph if completely unused before inserting sub_tbl
    cell._tc.append(sub_tbl._tbl)
    _ensure_tc_ends_with_p(cell)


def _append_segmented_boxes_in_cell(
    doc: Document,
    cell,
    segments: List[str],
    fmt: FormattingRules,
    box_w_cm: float = 0.44,
    height_cm: float = 0.50,
) -> None:
    sub_tbl = doc.add_table(rows=1, cols=len(segments))
    sub_tbl.alignment = WD_TABLE_ALIGNMENT.LEFT
    sub_tbl.autofit = False
    _set_table_borderless(sub_tbl)
    row = sub_tbl.rows[0]
    row.height = Cm(height_cm)
    trPr = row._tr.get_or_add_trPr()
    trPr.append(parse_xml(f'<w:cantSplit {nsdecls("w")}/>'))

    for idx, seg in enumerate(segments):
        sc = row.cells[idx]
        p = sc.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p.paragraph_format.space_before = Pt(0)
        p.paragraph_format.space_after = Pt(0)
        if seg in ("/", "-"):
            sc.width = Cm(0.28)
            _set_cell_margins(sc, top=20, bottom=20, left=10, right=10)
            r = p.add_run(seg)
            _apply_run_font(r, fmt, size_pt=9.5, bold=True, color_rgb=RGBColor(71, 85, 105))
        else:
            sc.width = Cm(box_w_cm)
            _set_cell_shading(sc, "F8FAFC")
            _set_cell_borders(sc, color="475569", sz="8")
            _set_cell_margins(sc, top=30, bottom=30, left=20, right=20)
            is_fixed = seg.isdigit()
            r = p.add_run(seg if seg.strip() else " ")
            _apply_run_font(
                r,
                fmt,
                size_pt=8.5,
                bold=is_fixed,
                color_rgb=RGBColor(30, 41, 59) if is_fixed else RGBColor(148, 163, 184),
            )

    cell._tc.append(sub_tbl._tbl)
    _ensure_tc_ends_with_p(cell)


def _render_crf_form_in_docx(
    doc: Document,
    anchor_p,
    ann: Dict[str, Any],
    fmt: FormattingRules,
    lang: str = "fr",
):
    """
    Render Annexe 1 (Data Collection Form / CRF) as a graphical clinical form
    with drawn square checkboxes (for dichotomous / choice fields) and drawn
    bordered rectangular fill-in / segmented boxes (for numbers, dates & text).
    """
    is_en = normalize_lang(lang) == "en"
    cb_png = get_crf_checkbox_png_bytes(checked=False)
    accent_hex = _resolve_accent_hex(fmt)
    accent_rgb = _resolve_accent_rgb(fmt)
    cursor = anchor_p

    # 1. Official FMSB CRF Header Box
    hdr_tbl = doc.add_table(rows=4, cols=2)
    hdr_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    hdr_tbl.autofit = False
    hdr_tbl._tbl.tblPr.append(
        parse_xml(
            f'<w:tblBorders {nsdecls("w")}>'
            f'<w:top w:val="single" w:sz="12" w:space="0" w:color="{accent_hex}"/>'
            f'<w:left w:val="single" w:sz="12" w:space="0" w:color="{accent_hex}"/>'
            f'<w:bottom w:val="single" w:sz="12" w:space="0" w:color="{accent_hex}"/>'
            f'<w:right w:val="single" w:sz="12" w:space="0" w:color="{accent_hex}"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
            "</w:tblBorders>"
        )
    )
    for r in hdr_tbl.rows:
        r._tr.get_or_add_trPr().append(parse_xml(f'<w:cantSplit {nsdecls("w")}/>'))

    # Banner row
    banner_cell = hdr_tbl.rows[0].cells[0].merge(hdr_tbl.rows[0].cells[1])
    banner_cell.width = Cm(16.0)
    _set_cell_shading(banner_cell, "F8FAFC" if accent_hex != FMSB_BORDEAUX else "FDF8F8")
    _set_cell_margins(banner_cell, top=90, bottom=90, left=120, right=120)
    bp = banner_cell.paragraphs[0]
    bp.alignment = WD_ALIGN_PARAGRAPH.CENTER
    bp.paragraph_format.space_before = Pt(0)
    bp.paragraph_format.space_after = Pt(2)
    r_btitle = bp.add_run(
        "DATA COLLECTION FORM (CRF) — ANONYMOUS & CONFIDENTIAL\n"
        if is_en
        else "FICHE DE COLLECTE DES DONNÉES — ANONYME ET CONFIDENTIELLE\n"
    )
    _apply_run_font(r_btitle, fmt, size_pt=10.5, bold=True, color_rgb=accent_rgb)
    study_title = str(ann.get("study_title") or "").strip()
    if study_title:
        r_st = bp.add_run(f"{'Study' if is_en else 'Étude'} : {study_title}\n")
        _apply_run_font(r_st, fmt, size_pt=9.0, bold=False, color_rgb=RGBColor(30, 41, 59))
    r_inst = bp.add_run(
        "Instructions: Check the corresponding box (☐) or write the value legibly inside the designated field."
        if is_en
        else "Consigne : Cocher la case dessinée correspondante (☐) ou inscrire lisiblement la valeur dans le cadre prévu."
    )
    _apply_run_font(r_inst, fmt, size_pt=8.5, italic=True, color_rgb=RGBColor(100, 116, 139))

    # Row 1: Code participant | Date de collecte
    c_code = hdr_tbl.rows[1].cells[0]
    c_code.width = Cm(8.0)
    _set_cell_margins(c_code, top=70, bottom=70, left=100, right=100)
    p_code = c_code.paragraphs[0]
    p_code.paragraph_format.space_before = Pt(0)
    p_code.paragraph_format.space_after = Pt(3)
    rc = p_code.add_run("Participant ID:" if is_en else "Code participant :")
    _apply_run_font(rc, fmt, size_pt=9.5, bold=True, color_rgb=accent_rgb)
    _append_segmented_boxes_in_cell(doc, c_code, [" ", " ", " ", "-", " ", " ", " "], fmt, box_w_cm=0.45)

    c_date = hdr_tbl.rows[1].cells[1]
    c_date.width = Cm(8.0)
    _set_cell_margins(c_date, top=70, bottom=70, left=100, right=100)
    p_date = c_date.paragraphs[0]
    p_date.paragraph_format.space_before = Pt(0)
    p_date.paragraph_format.space_after = Pt(3)
    rd = p_date.add_run("Collection Date:" if is_en else "Date de collecte :")
    _apply_run_font(rd, fmt, size_pt=9.5, bold=True, color_rgb=accent_rgb)
    date_segs = ["D", "D", "/", "M", "M", "/", "2", "0", "Y", "Y"] if is_en else ["J", "J", "/", "M", "M", "/", "2", "0", "A", "A"]
    _append_segmented_boxes_in_cell(doc, c_date, date_segs, fmt, box_w_cm=0.42)

    # Row 2: Standard blank Collection Site / Institution | Department / Unit (never auto-guess Yes/No sites)
    c_hosp = hdr_tbl.rows[2].cells[0]
    c_hosp.width = Cm(9.5)
    _set_cell_margins(c_hosp, top=70, bottom=70, left=100, right=100)
    p_hosp = c_hosp.paragraphs[0]
    p_hosp.paragraph_format.space_before = Pt(0)
    p_hosp.paragraph_format.space_after = Pt(2)
    rh = p_hosp.add_run("Collection Site / Institution: " if is_en else "Site de collecte / Établissement : ")
    _apply_run_font(rh, fmt, size_pt=9.5, bold=True, color_rgb=accent_rgb)
    rh_blank = p_hosp.add_run("___________________________")
    _apply_run_font(rh_blank, fmt, size_pt=9.5, color_rgb=RGBColor(71, 85, 105))

    c_unit = hdr_tbl.rows[2].cells[1]
    c_unit.width = Cm(6.5)
    _set_cell_margins(c_unit, top=70, bottom=70, left=100, right=100)
    p_unit = c_unit.paragraphs[0]
    p_unit.paragraph_format.space_before = Pt(0)
    p_unit.paragraph_format.space_after = Pt(2)
    ru = p_unit.add_run("Department / Unit: " if is_en else "Service / Unité : ")
    _apply_run_font(ru, fmt, size_pt=9.5, bold=True, color_rgb=accent_rgb)
    ru_blank = p_unit.add_run("____________________")
    _apply_run_font(ru_blank, fmt, size_pt=9.5, color_rgb=RGBColor(71, 85, 105))

    # Row 3: Investigator
    c_inv = hdr_tbl.rows[3].cells[0].merge(hdr_tbl.rows[3].cells[1])
    c_inv.width = Cm(16.0)
    _set_cell_margins(c_inv, top=60, bottom=60, left=100, right=100)
    p_inv = c_inv.paragraphs[0]
    p_inv.paragraph_format.space_before = Pt(0)
    p_inv.paragraph_format.space_after = Pt(0)
    ri1 = p_inv.add_run("Investigator Name: " if is_en else "Nom de l'enquêteur : ")
    _apply_run_font(ri1, fmt, size_pt=9.5, bold=True, color_rgb=accent_rgb)
    ri2 = p_inv.add_run(str(ann.get("author_label") or ""))
    _apply_run_font(ri2, fmt, size_pt=9.5, color_rgb=RGBColor(30, 41, 59))

    cursor._p.addnext(hdr_tbl._tbl)
    spacer = OxmlElement("w:p")
    hdr_tbl._tbl.addnext(spacer)
    cursor = doc.paragraphs[0].__class__(spacer, cursor._parent)
    cursor.paragraph_format.space_before = Pt(0)
    cursor.paragraph_format.space_after = Pt(4)

    # 2. Group CRF fields by section in order
    grouped_sections: List[Tuple[str, List[Dict[str, Any]]]] = []
    sec_map: Dict[str, List[Dict[str, Any]]] = {}
    for f in ann.get("crf_fields") or []:
        st = str(f.get("section_title") or ("SECTION A: COLLECTED VARIABLES" if is_en else "SECTION A : VARIABLES COLLECTÉES"))
        if st not in sec_map:
            sec_map[st] = []
            grouped_sections.append((st, sec_map[st]))
        sec_map[st].append(f)

    # 3. Render one clean 2-column form table per section
    for sec_title, items in grouped_sections:
        tbl = doc.add_table(rows=1 + len(items), cols=2)
        tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        tbl.autofit = False
        _set_table_borders(tbl)

        # Header row (section bar)
        hdr_row = tbl.rows[0]
        hdr_trPr = hdr_row._tr.get_or_add_trPr()
        hdr_trPr.append(parse_xml(f'<w:tblHeader {nsdecls("w")}/>'))
        hdr_trPr.append(parse_xml(f'<w:cantSplit {nsdecls("w")}/>'))
        sec_cell = hdr_row.cells[0].merge(hdr_row.cells[1])
        sec_cell.width = Cm(16.0)
        _set_cell_shading(sec_cell, accent_hex)
        _set_cell_margins(sec_cell, top=75, bottom=75, left=110, right=110)
        sp = sec_cell.paragraphs[0]
        sp.paragraph_format.space_before = Pt(0)
        sp.paragraph_format.space_after = Pt(0)
        sp.paragraph_format.keep_with_next = True
        sr = sp.add_run(sec_title)
        _apply_run_font(sr, fmt, size_pt=10.0, bold=True, color_rgb=RGBColor(255, 255, 255))

        for r_idx, field in enumerate(items):
            row = tbl.rows[r_idx + 1]
            row._tr.get_or_add_trPr().append(parse_xml(f'<w:cantSplit {nsdecls("w")}/>'))
            bg_hex = "FFFFFF" if r_idx % 2 == 0 else "F8FAFC"

            # Left cell: Code + Question label
            q_cell = row.cells[0]
            q_cell.width = Cm(7.0)
            _set_cell_shading(q_cell, bg_hex)
            _set_cell_margins(q_cell, top=70, bottom=70, left=100, right=100)
            qp = q_cell.paragraphs[0]
            qp.paragraph_format.space_before = Pt(0)
            qp.paragraph_format.space_after = Pt(0)
            code = str(field.get("code") or "").strip()
            if code:
                rc = qp.add_run(f"{code}. ")
                _apply_run_font(rc, fmt, size_pt=9.5, bold=True, color_rgb=accent_rgb)
            ql = qp.add_run(str(field.get("label") or ""))
            _apply_run_font(ql, fmt, size_pt=9.5, bold=False, color_rgb=RGBColor(15, 23, 42))

            # Right cell: Drawn graphical form widgets
            a_cell = row.cells[1]
            a_cell.width = Cm(9.0)
            _set_cell_shading(a_cell, bg_hex)
            _set_cell_margins(a_cell, top=70, bottom=70, left=100, right=100)

            ftype = str(field.get("field_type") or "text")
            opts = [str(o) for o in (field.get("options") or []) if str(o).strip()]
            unit = str(field.get("unit") or "").strip()
            sub_lbl = str(field.get("sub_field_label") or "").strip()

            ap = a_cell.paragraphs[0]
            ap.paragraph_format.space_before = Pt(0)
            ap.paragraph_format.space_after = Pt(2)

            if ftype == "dichotomous":
                for opt in opts or (["Yes", "No"] if is_en else ["Oui", "Non"]):
                    _append_inline_checkbox(ap, opt, cb_png, fmt, size_pt=9.5)
                if sub_lbl:
                    _append_fill_box_in_cell(doc, a_cell, fmt, width_cm=5.2, height_cm=0.50, prefix_label=sub_lbl)
            elif ftype in ("single_choice", "multi_choice"):
                for opt in opts or ["Option 1", "Option 2"]:
                    if len(opts) >= 3 and sum(len(x) for x in opts) > 55:
                        p_opt = ap if (not ap.text and len(ap.runs) == 0) else a_cell.add_paragraph()
                        p_opt.paragraph_format.space_before = Pt(0)
                        p_opt.paragraph_format.space_after = Pt(2)
                        _append_inline_checkbox(p_opt, opt, cb_png, fmt, size_pt=9.0)
                    else:
                        _append_inline_checkbox(ap, opt, cb_png, fmt, size_pt=9.0)
                if sub_lbl:
                    _append_fill_box_in_cell(doc, a_cell, fmt, width_cm=5.2, height_cm=0.50, prefix_label=sub_lbl)
            elif ftype == "date":
                ap.paragraph_format.space_after = Pt(2)
                r_dt = ap.add_run("Date (DD / MM / YYYY):" if is_en else "Date (JJ / MM / AAAA) :")
                _apply_run_font(r_dt, fmt, size_pt=8.0, italic=True, color_rgb=RGBColor(100, 116, 139))
                _append_segmented_boxes_in_cell(
                    doc, a_cell, date_segs, fmt, box_w_cm=0.42
                )
            elif ftype == "number":
                ap.paragraph_format.space_after = Pt(0)
                r_lbl = ap.add_run("Value:" if is_en else "Valeur à inscrire :")
                _apply_run_font(r_lbl, fmt, size_pt=8.0, italic=True, color_rgb=RGBColor(100, 116, 139))
                _append_fill_box_in_cell(doc, a_cell, fmt, width_cm=4.2, height_cm=0.54, unit_label=unit)
                if sub_lbl:
                    _append_fill_box_in_cell(doc, a_cell, fmt, width_cm=4.6, height_cm=0.48, prefix_label=sub_lbl)
            else:
                r_lbl = ap.add_run("Response:" if is_en else "Réponse :")
                _apply_run_font(r_lbl, fmt, size_pt=8.0, italic=True, color_rgb=RGBColor(100, 116, 139))
                _append_fill_box_in_cell(doc, a_cell, fmt, width_cm=7.6, height_cm=0.58, unit_label=unit)
                if sub_lbl:
                    _append_fill_box_in_cell(doc, a_cell, fmt, width_cm=6.0, height_cm=0.48, prefix_label=sub_lbl)

        cursor._p.addnext(tbl._tbl)
        sp_el = OxmlElement("w:p")
        tbl._tbl.addnext(sp_el)
        cursor = doc.paragraphs[0].__class__(sp_el, cursor._parent)
        cursor.paragraph_format.space_before = Pt(0)
        cursor.paragraph_format.space_after = Pt(4)

    # 4. Investigator verification & signature footer box
    sig_tbl = doc.add_table(rows=1, cols=2)
    sig_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    sig_tbl.autofit = False
    _set_table_borders_clean(sig_tbl, border_color="94A3B8")
    _set_cell_shading(sig_tbl.rows[0].cells[0], "F8FAFC")
    _set_cell_shading(sig_tbl.rows[0].cells[1], "F8FAFC")
    sig_tbl.rows[0].cells[0].width = Cm(8.5)
    sig_tbl.rows[0].cells[1].width = Cm(7.5)
    _set_cell_margins(sig_tbl.rows[0].cells[0], top=80, bottom=80, left=100, right=100)
    _set_cell_margins(sig_tbl.rows[0].cells[1], top=80, bottom=80, left=100, right=100)

    ps0 = sig_tbl.rows[0].cells[0].paragraphs[0]
    ps0.paragraph_format.space_before = Pt(0)
    ps0.paragraph_format.space_after = Pt(2)
    rs0 = ps0.add_run(
        "Investigator Verification\n" if is_en else "Validation de l'enquêteur\n"
    )
    _apply_run_font(rs0, fmt, size_pt=9.0, bold=True, color_rgb=accent_rgb)
    rs0b = ps0.add_run(
        "Date: ____ / ____ / 20____" if is_en else "Date : ____ / ____ / 20____"
    )
    _apply_run_font(rs0b, fmt, size_pt=9.0, color_rgb=RGBColor(51, 65, 85))

    ps1 = sig_tbl.rows[0].cells[1].paragraphs[0]
    ps1.paragraph_format.space_before = Pt(0)
    ps1.paragraph_format.space_after = Pt(2)
    rs1 = ps1.add_run(
        "Investigator Signature:\n\n____________________________"
        if is_en
        else "Signature de l'enquêteur :\n\n____________________________"
    )
    _apply_run_font(rs1, fmt, size_pt=9.0, bold=True, color_rgb=RGBColor(51, 65, 85))

    cursor._p.addnext(sig_tbl._tbl)
    end_sp = OxmlElement("w:p")
    sig_tbl._tbl.addnext(end_sp)
    cursor = doc.paragraphs[0].__class__(end_sp, cursor._parent)
    cursor.paragraph_format.space_before = Pt(0)
    cursor.paragraph_format.space_after = Pt(4)

    return cursor


def _hex_to_rgb(hex_color: str) -> RGBColor:
    """Safely convert a 6-digit hex color string into python-docx RGBColor."""
    clean = re.sub(r"[^0-9A-Fa-f]", "", (hex_color or "").strip())
    if len(clean) != 6:
        clean = "6C2826"
    return RGBColor.from_string(clean.upper())


def _set_table_borders_clean(tbl, border_color: str = "CBD5E1") -> None:
    """Apply clean single-line borders with a subtle inner grid to a Word form table."""
    clean_hex = re.sub(r"[^0-9A-Fa-f]", "", (border_color or "CBD5E1").strip())
    if len(clean_hex) != 6:
        clean_hex = "CBD5E1"
    tbl_pr = tbl._tbl.tblPr
    existing = tbl_pr.find(qn("w:tblBorders"))
    if existing is not None:
        tbl_pr.remove(existing)
    tbl_pr.append(
        parse_xml(
            f'<w:tblBorders {nsdecls("w")}>'
            f'<w:top w:val="single" w:sz="8" w:space="0" w:color="{clean_hex}"/>'
            f'<w:left w:val="single" w:sz="8" w:space="0" w:color="{clean_hex}"/>'
            f'<w:bottom w:val="single" w:sz="8" w:space="0" w:color="{clean_hex}"/>'
            f'<w:right w:val="single" w:sz="8" w:space="0" w:color="{clean_hex}"/>'
            '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
            '<w:insideV w:val="single" w:sz="4" w:space="0" w:color="CBD5E1"/>'
            "</w:tblBorders>"
        )
    )


def _set_table_borders_none(tbl) -> None:
    """Remove all visible borders from a Word layout table (for administrative letters)."""
    tbl_pr = tbl._tbl.tblPr
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is not None:
        tbl_pr.remove(borders)
    borders = OxmlElement("w:tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        el = OxmlElement(f"w:{side}")
        el.set(qn("w:val"), "none")
        el.set(qn("w:sz"), "0")
        el.set(qn("w:space"), "0")
        el.set(qn("w:color"), "auto")
        borders.append(el)
    tbl_pr.append(borders)


def _render_administrative_letter_in_docx(
    doc: Document,
    cursor,
    ann: Dict[str, Any],
    fmt: FormattingRules,
    lang: str = "fr",
):
    """Render any request annex (autorisation, clairance éthique, etc.) using official Francophone administrative letter layout."""
    is_en = normalize_lang(lang) == "en"
    ctx = ann.get("admin_ctx") if isinstance(ann.get("admin_ctx"), dict) else {}
    accent_hex = (fmt.border_color or "#6C2826").lstrip("#")
    accent_rgb = _hex_to_rgb(accent_hex)

    raw_lines: List[str] = []
    for p_txt in ann.get("paragraphs") or []:
        for ln in str(p_txt or "").splitlines():
            s = re.sub(r"\*\*|__|(?<!\*)\*(?!\*)", "", ln).strip()
            if s and s not in ("---", "***", "___"):
                raw_lines.append(s)

    # Extract structured letter components dynamically from text (with clean fallback to admin_ctx)
    date_line = ""
    recipient_lines: List[str] = []
    subject_line = ""
    attachments_line = ""
    salutation_line = ""
    body_paragraphs: List[str] = []
    in_recipient = False
    in_body = False
    in_signature = False

    for ln in raw_lines:
        low = ln.lower()
        if re.match(r"^(?:annexe|appendix)\s+\d+", low):
            continue
        if not in_body and (
            re.match(r"^(?:fait\s+[àa]\s+|yaound[ée]|douala|garoua|buea|bu[ée]a|bamenda|dschang|maroua|ngaound[ée]r[ée]|\[ville\]|\[city\]).*,\s*le\s+", low)
            or re.match(r"^(?:date\s*:|le\s+_{2,})", low)
        ):
            date_line = ln
            in_recipient = False
            continue
        if not in_body and re.match(r"^(?:objet\s*:|subject\s*:)", low):
            subject_line = ln
            in_recipient = False
            continue
        if not in_body and re.match(r"^(?:p\.?\s*j\.?\s*:|pi[èe]ces?\s+jointes?\s*:|attachments?\s*:|enclosures?\s*:)", low):
            attachments_line = ln
            in_recipient = False
            continue
        if not in_body and re.match(
            r"^(?:[àa]\s*$|à\s+(?:monsieur|madame|m\.|mme|pr|dr)|to\s*:|monsieur\s+le\s+|madame\s+la\s+|the\s+(?:dean|director|chair))",
            low,
        ):
            # Distinguish recipient line vs salutation ending with comma
            if ln.endswith(",") and not low.startswith(("à ", "a ", "to:")):
                salutation_line = ln
                in_body = True
                in_recipient = False
            else:
                recipient_lines.append(ln)
                in_recipient = True
            continue
        if in_recipient and not in_body and len(ln) <= 90 and not ln.endswith("."):
            recipient_lines.append(ln)
            continue
        if not in_body and ln.endswith(",") and len(ln) <= 70 and re.match(
            r"^(?:monsieur|madame|madame,\s*monsieur|dear\s+|ch[èe]r)", low
        ):
            salutation_line = ln
            in_body = True
            in_recipient = False
            continue
        if in_body and re.match(
            r"^(?:signature|l['’]investigateur|le\s+candidat|l['’][ée]tudiant|visa\s+du|sincerely|respectfully|the\s+principal\s+investigator)",
            low,
        ):
            in_signature = True
            continue
        if in_signature:
            continue
        # Skip duplicate sender metadata lines at top if before body (rendered cleanly in top-left block)
        if not in_body and not subject_line and len(ln) <= 75 and any(
            k in low for k in ("matricule", "tél", "tel:", "email", "e-mail", "faculté", "université", "étudiant", "student", "faculty", "university")
        ):
            continue
        in_body = True
        body_paragraphs.append(ln)

    # Defaults from project cover metadata if omitted in text
    author_name = str(ctx.get("author_name") or ("[Full Name]" if is_en else "[Nom et Prénom]"))
    faculty_name = str(ctx.get("faculty_name") or "")
    university_name = str(ctx.get("university_name") or "")
    matricule = str(ctx.get("matricule") or "")
    phone = str(ctx.get("student_phone") or "")
    email = str(ctx.get("student_email") or "")
    student_level = str(ctx.get("student_level") or ("Medical Student" if is_en else "Étudiant(e) en Médecine"))
    city = str(ctx.get("city") or ("Yaoundé" if not is_en else "[City]"))
    director = str(ctx.get("director") or "")

    if not date_line:
        date_line = f"{city}, ____ / ____ / 20____" if is_en else f"{city}, le ____ / ____ / 20____"
    if not recipient_lines:
        sid = str(ann.get("section_id") or "")
        if "clairance" in sid or "ethic" in str(ann.get("title") or "").lower():
            recipient_lines = [
                "To:" if is_en else "À",
                "The Chairperson," if is_en else "Monsieur le Président du",
                str(ctx.get("ethics_committee") or ("Institutional Research Ethics Committee" if is_en else "Comité Institutionnel d'Éthique et de la Recherche")),
                city,
            ]
        else:
            recipient_lines = [
                "To:" if is_en else "À",
                str(ctx.get("faculty_head_recipient") or ("The Director / Medical Superintendent" if is_en else "Monsieur le Directeur de l'Établissement d'accueil")),
                city,
            ]
    if not subject_line:
        clean_t = re.sub(r"^(?:ANNEXE|APPENDIX)\s+\d+\s*[:\-–.]\s*", "", str(ann.get("title") or ""), flags=re.IGNORECASE).strip()
        clean_t = re.sub(r"^(?:MOD[ÈE]LE\s+DE\s+|TEMPLATE\s+(?:FOR\s+)?)", "", clean_t, flags=re.IGNORECASE).strip()
        subject_line = f"{'Subject:' if is_en else 'Objet :'} {clean_t or ('Research Authorization Request' if is_en else 'Demande d’autorisation de recherche')}"
    else:
        subject_line = re.sub(r"(?i)(Objet\s*:\s*)(?:MOD[ÈE]LE\s+DE\s+)", r"\1", subject_line)

    # 1. Top 2-column borderless table: Expéditeur (top-left) | Lieu & Date (top-right)
    top_tbl = doc.add_table(rows=1, cols=2)
    top_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    top_tbl.autofit = False
    _set_table_borders_none(top_tbl)
    c_left, c_right = top_tbl.rows[0].cells[0], top_tbl.rows[0].cells[1]
    c_left.width = Cm(9.5)
    c_right.width = Cm(6.5)
    _set_cell_margins(c_left, top=40, bottom=40, left=20, right=60)
    _set_cell_margins(c_right, top=40, bottom=40, left=60, right=20)

    p_exp = c_left.paragraphs[0]
    p_exp.alignment = WD_ALIGN_PARAGRAPH.LEFT
    p_exp.paragraph_format.space_before = Pt(0)
    p_exp.paragraph_format.space_after = Pt(2)
    p_exp.paragraph_format.line_spacing = 1.15
    r_name = p_exp.add_run(f"{author_name}\n")
    _apply_run_font(r_name, fmt, size_pt=11, bold=True)
    sender_details = [student_level]
    if faculty_name:
        sender_details.append(faculty_name)
    if university_name:
        sender_details.append(university_name)
    if matricule:
        sender_details.append(f"{'Reg. No.:' if is_en else 'Matricule :'} {matricule}")
    contact_bits = [b for b in (f"Tél : {phone}" if phone else "", f"Email : {email}" if email else "") if b]
    if contact_bits:
        sender_details.append(" | ".join(contact_bits))
    r_det = p_exp.add_run("\n".join(sender_details))
    _apply_run_font(r_det, fmt, size_pt=10, color_rgb=RGBColor(30, 41, 59))

    p_dt = c_right.paragraphs[0]
    p_dt.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    p_dt.paragraph_format.space_before = Pt(0)
    p_dt.paragraph_format.space_after = Pt(0)
    r_dt = p_dt.add_run(date_line)
    _apply_run_font(r_dt, fmt, size_pt=11, italic=False)

    cursor._p.addnext(top_tbl._tbl)

    # 2. Right-offset Destinataire block (2-column borderless table: empty left 7.5cm | recipient right 8.5cm)
    dest_tbl = doc.add_table(rows=1, cols=2)
    dest_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    dest_tbl.autofit = False
    _set_table_borders_none(dest_tbl)
    d_empty, d_box = dest_tbl.rows[0].cells[0], dest_tbl.rows[0].cells[1]
    d_empty.width = Cm(7.5)
    d_box.width = Cm(8.5)
    _set_cell_margins(d_box, top=80, bottom=80, left=60, right=20)
    p_dest = d_box.paragraphs[0]
    p_dest.alignment = WD_ALIGN_PARAGRAPH.LEFT
    p_dest.paragraph_format.space_before = Pt(6)
    p_dest.paragraph_format.space_after = Pt(6)
    p_dest.paragraph_format.line_spacing = 1.15
    for idx_r, r_ln in enumerate(recipient_lines):
        run_r = p_dest.add_run(r_ln + ("\n" if idx_r < len(recipient_lines) - 1 else ""))
        _apply_run_font(run_r, fmt, size_pt=11, bold=(idx_r <= 1))

    top_tbl._tbl.addnext(dest_tbl._tbl)
    last_el = dest_tbl._tbl

    def _add_letter_p(text_val: str, bold: bool = False, italic: bool = False, align=WD_ALIGN_PARAGRAPH.LEFT, first_indent_cm: float = 0.0, space_before: float = 4.0, space_after: float = 6.0):
        nonlocal last_el
        np = OxmlElement("w:p")
        last_el.addnext(np)
        po = doc.paragraphs[0].__class__(np, cursor._parent)
        _apply_paragraph_rules(po, fmt, align_override=align)
        po.paragraph_format.space_before = Pt(space_before)
        po.paragraph_format.space_after = Pt(space_after)
        if first_indent_cm > 0:
            po.paragraph_format.first_line_indent = Cm(first_indent_cm)
        _add_inline_md_runs(po, text_val, fmt, size_pt=11, base_bold=bold, base_italic=italic)
        last_el = np
        return po

    # 3. Bold Objet & P.J.
    _add_letter_p(subject_line, bold=True, space_before=8.0, space_after=4.0)
    if attachments_line:
        _add_letter_p(attachments_line, italic=True, space_before=0.0, space_after=8.0)

    # 4. Formal Salutation
    if salutation_line:
        _add_letter_p(salutation_line, bold=False, first_indent_cm=0.75, space_before=6.0, space_after=6.0)

    # 5. Justified Body Paragraphs
    for bp_txt in body_paragraphs:
        _add_letter_p(
            bp_txt,
            align=WD_ALIGN_PARAGRAPH.JUSTIFY if fmt.text_align == "justify" else WD_ALIGN_PARAGRAPH.LEFT,
            first_indent_cm=0.75,
            space_before=2.0,
            space_after=6.0,
        )

    # 6. Bottom 2-column Signature Table (left: Visa du Directeur | right: L'Investigateur / Signature)
    sig_tbl = doc.add_table(rows=1, cols=2)
    sig_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
    sig_tbl.autofit = False
    _set_table_borders_none(sig_tbl)
    s_left, s_right = sig_tbl.rows[0].cells[0], sig_tbl.rows[0].cells[1]
    s_left.width = Cm(8.0)
    s_right.width = Cm(8.0)
    _set_cell_margins(s_left, top=140, bottom=40, left=20, right=40)
    _set_cell_margins(s_right, top=140, bottom=40, left=40, right=20)

    psl = s_left.paragraphs[0]
    psl.alignment = WD_ALIGN_PARAGRAPH.LEFT
    psl.paragraph_format.space_before = Pt(8)
    if director:
        rl1 = psl.add_run(("Supervisor's Endorsement\n\n\n" if is_en else "Visa du Directeur de Thèse / Mémoire\n\n\n"))
        _apply_run_font(rl1, fmt, size_pt=10.5, bold=True, color_rgb=accent_rgb)
        rl2 = psl.add_run(director)
        _apply_run_font(rl2, fmt, size_pt=10.5)

    psr = s_right.paragraphs[0]
    psr.alignment = WD_ALIGN_PARAGRAPH.CENTER
    psr.paragraph_format.space_before = Pt(8)
    rr1 = psr.add_run(("The Principal Investigator / Applicant\n\n\n" if is_en else "L'Investigateur principal / Le Candidat\n\n\n"))
    _apply_run_font(rr1, fmt, size_pt=10.5, bold=True, color_rgb=accent_rgb)
    rr2 = psr.add_run(f"{author_name}")
    _apply_run_font(rr2, fmt, size_pt=11, bold=True)

    last_el.addnext(sig_tbl._tbl)
    end_p = OxmlElement("w:p")
    sig_tbl._tbl.addnext(end_p)
    return doc.paragraphs[0].__class__(end_p, cursor._parent)


def _render_structured_form_in_docx(
    doc: Document,
    cursor,
    ann: Dict[str, Any],
    fmt: FormattingRules,
    lang: str = "fr",
):
    """Render any form annex (consentement éclairé, notice, confidentialité, engagement) with WHO/CIER-FMSB layout."""
    is_en = normalize_lang(lang) == "en"
    ctx = ann.get("admin_ctx") if isinstance(ann.get("admin_ctx"), dict) else {}
    accent_hex = (fmt.border_color or "#6C2826").lstrip("#")
    accent_rgb = _hex_to_rgb(accent_hex)
    cb_png = get_crf_checkbox_png_bytes(checked=False)

    sid = str(ann.get("section_id") or "").lower()
    raw_title = re.sub(r"^(?:ANNEXE|APPENDIX)\s+\d+\s*[:\-–.]\s*", "", str(ann.get("title") or ""), flags=re.IGNORECASE).strip()
    is_consent = sid == "annexe_consentement" or "consent" in raw_title.lower()
    is_notice = (
        (sid == "annexe_notice_information" and not is_consent)
        or ("notice" in raw_title.lower() and not is_consent)
        or ("information sheet" in raw_title.lower() and not is_consent)
    )

    # 1. Official Framed Study Identification Box (without repeating the Annex heading already shown above)
    inst_line = " — ".join(x for x in (ctx.get("university_name"), ctx.get("faculty_name")) if x)
    if inst_line:
        hdr_tbl = doc.add_table(rows=2, cols=1)
        hdr_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        hdr_tbl.autofit = False
        _set_table_borders_clean(hdr_tbl, border_color=accent_hex)
        c0 = hdr_tbl.rows[0].cells[0]
        c0.width = Cm(16.0)
        _set_cell_shading(c0, "FDF8F8")
        _set_cell_margins(c0, top=60, bottom=60, left=120, right=120)
        p0 = c0.paragraphs[0]
        p0.alignment = WD_ALIGN_PARAGRAPH.CENTER
        p0.paragraph_format.space_before = Pt(0)
        p0.paragraph_format.space_after = Pt(0)
        r_inst = p0.add_run(inst_line.upper())
        _apply_run_font(r_inst, fmt, size_pt=9.5, bold=True, color_rgb=accent_rgb)
        c1 = hdr_tbl.rows[1].cells[0]
    else:
        hdr_tbl = doc.add_table(rows=1, cols=1)
        hdr_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        hdr_tbl.autofit = False
        _set_table_borders_clean(hdr_tbl, border_color=accent_hex)
        c1 = hdr_tbl.rows[0].cells[0]
    c1.width = Cm(16.0)
    _set_cell_margins(c1, top=60, bottom=60, left=120, right=120)
    p1 = c1.paragraphs[0]
    p1.alignment = WD_ALIGN_PARAGRAPH.LEFT
    p1.paragraph_format.space_before = Pt(0)
    p1.paragraph_format.space_after = Pt(0)
    p1.paragraph_format.line_spacing = 1.15
    study_title = str(ctx.get("study_title") or "")
    author_name = str(ctx.get("author_name") or "")
    ethics_comm = str(ctx.get("ethics_committee") or "")
    if study_title:
        r_sl = p1.add_run(("Study Title: " if is_en else "Titre de l'étude : "))
        _apply_run_font(r_sl, fmt, size_pt=9.5, bold=True, color_rgb=accent_rgb)
        r_sv = p1.add_run(f"{study_title}\n")
        _apply_run_font(r_sv, fmt, size_pt=9.5)
    if author_name:
        r_al = p1.add_run(("Principal Investigator: " if is_en else "Investigateur principal : "))
        _apply_run_font(r_al, fmt, size_pt=9.5, bold=True, color_rgb=accent_rgb)
        r_av = p1.add_run(f"{author_name}" + (f"  |  {ethics_comm}" if ethics_comm else ""))
        _apply_run_font(r_av, fmt, size_pt=9.5)

    cursor._p.addnext(hdr_tbl._tbl)
    last_el = hdr_tbl._tbl

    # 2. Separate body lines vs checklist/attestation items (rendered in a crisp Yes/No checkbox table)
    checklist_items: List[str] = []
    body_blocks: List[Tuple[str, str]] = []  # ("heading" | "para", text)
    skip_sig_tail = False

    for p_txt in ann.get("paragraphs") or []:
        for ln in str(p_txt or "").splitlines():
            raw_ln = ln.strip()
            clean = re.sub(r"\*\*|__|(?<!\*)\*(?!\*)", "", raw_ln).strip()
            if not clean or clean in ("---", "***", "___"):
                continue
            low = clean.lower()
            if re.match(r"^(?:annexe|appendix)\s+\d+", low):
                continue
            if re.match(r"^(?:signature|fait\s+[àa]\s+|date\s*:\s*_{2,}|nom\s+et\s+pr[ée]nom\s+du\s+participant|t[ée]moin\s+impartial)", low) and not is_notice:
                skip_sig_tail = True
                continue
            if skip_sig_tail and ("___" in clean or "..." in clean or len(clean) < 55):
                continue
            skip_sig_tail = False

            if re.match(r"^(?:[-*•]\s*)?(?:☐|☑|\[\s*\])\s+", clean):
                stmt = re.sub(r"^(?:[-*•]\s*)?(?:☐|☑|\[\s*\])\s+", "", clean).strip()
                if stmt:
                    checklist_items.append(stmt)
                continue
            if clean.startswith("#") or (
                len(clean) <= 85
                and not clean.endswith((".", ";"))
                and re.match(r"^(?:\d+[.)]\s+|[A-Z][.)]\s+|SECTION\s+|PARTIE\s+|D[ÉE]CLARATION)", clean, re.IGNORECASE)
            ):
                body_blocks.append(("heading", clean.lstrip("# ").strip()))
            else:
                body_blocks.append(("para", raw_ln))

    for kind_b, txt_b in body_blocks:
        np = OxmlElement("w:p")
        last_el.addnext(np)
        po = doc.paragraphs[0].__class__(np, cursor._parent)
        is_h = kind_b == "heading"
        _apply_paragraph_rules(
            po,
            fmt,
            align_override=WD_ALIGN_PARAGRAPH.LEFT if is_h else (WD_ALIGN_PARAGRAPH.JUSTIFY if fmt.text_align == "justify" else WD_ALIGN_PARAGRAPH.LEFT),
        )
        po.paragraph_format.space_before = Pt(7 if is_h else 2)
        po.paragraph_format.space_after = Pt(3 if is_h else 5)
        if is_h:
            r_b = po.add_run(txt_b)
            _apply_run_font(r_b, fmt, size_pt=fmt.body_font_size_pt, bold=True, color_rgb=accent_rgb)
        else:
            _add_inline_md_runs(po, txt_b, fmt, size_pt=fmt.body_font_size_pt)
        last_el = np

    # 3. Render Attestation Checkbox Table (Oui / Non) if checklist items exist (or default WHO consent checklist)
    if not checklist_items and is_consent:
        checklist_items = (
            [
                "I have read (or had read to me) the Information Sheet and understood the objectives and procedures of the study.",
                "I had the opportunity to ask questions and received clear and satisfactory answers.",
                "I understand that my participation is completely voluntary and that I may withdraw at any time without affecting my medical care.",
                "I freely agree to participate in this research study.",
            ]
            if is_en
            else [
                "J'ai lu (ou on m'a lu) la notice d'information et j'ai compris les objectifs et le déroulement de l'étude.",
                "J'ai eu l'occasion de poser toutes mes questions et j'ai reçu des réponses claires et satisfaisantes.",
                "Je comprends que ma participation est entièrement libre et que je peux me retirer à tout moment sans conséquence sur mes soins.",
                "J'accepte librement et volontairement de participer à cette étude.",
            ]
        )

    if checklist_items:
        chk_tbl = doc.add_table(rows=1 + len(checklist_items), cols=3)
        chk_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        chk_tbl.autofit = False
        _set_table_borders_clean(chk_tbl, border_color="CBD5E1")
        col_ws = [Cm(12.2), Cm(1.9), Cm(1.9)]
        hdr_lbls = (
            ["Attestation / Statement", "Yes", "No"]
            if is_en
            else ["Déclaration / Critère d'accord", "Oui", "Non"]
        )
        for ci, h_txt in enumerate(hdr_lbls):
            cell = chk_tbl.rows[0].cells[ci]
            cell.width = col_ws[ci]
            tcPr = cell._tc.get_or_add_tcPr()
            tcPr.append(
                parse_xml(
                    f'<w:tcBorders {nsdecls("w")}>'
                    '<w:bottom w:val="single" w:sz="10" w:space="0" w:color="000000"/>'
                    '</w:tcBorders>'
                )
            )
            _set_cell_margins(cell, top=60, bottom=60, left=80, right=80)
            ph = cell.paragraphs[0]
            ph.alignment = WD_ALIGN_PARAGRAPH.LEFT if ci == 0 else WD_ALIGN_PARAGRAPH.CENTER
            ph.paragraph_format.space_before = Pt(0)
            ph.paragraph_format.space_after = Pt(0)
            rh = ph.add_run(h_txt)
            _apply_run_font(rh, fmt, size_pt=9.5, bold=True, color_rgb=RGBColor(0, 0, 0))

        for r_idx, stmt in enumerate(checklist_items, start=1):
            row_cells = chk_tbl.rows[r_idx].cells
            if r_idx % 2 == 0:
                for rc in row_cells:
                    _set_cell_shading(rc, "F8FAFC")
            for ci, rc in enumerate(row_cells):
                rc.width = col_ws[ci]
                _set_cell_margins(rc, top=55, bottom=55, left=80, right=80)
            p_st = row_cells[0].paragraphs[0]
            p_st.paragraph_format.space_before = Pt(0)
            p_st.paragraph_format.space_after = Pt(0)
            rst = p_st.add_run(f"{r_idx}. {stmt}")
            _apply_run_font(rst, fmt, size_pt=9.5)
            for ci in (1, 2):
                p_cb = row_cells[ci].paragraphs[0]
                p_cb.alignment = WD_ALIGN_PARAGRAPH.CENTER
                p_cb.paragraph_format.space_before = Pt(0)
                p_cb.paragraph_format.space_after = Pt(0)
                _append_inline_checkbox(p_cb, "", cb_png, fmt, size_pt=9.5)

        for tr in chk_tbl._tbl.findall(qn("w:tr")):
            trPr = tr.find(qn("w:trPr"))
            if trPr is None:
                trPr = OxmlElement("w:trPr")
                tr.insert(0, trPr)
            if trPr.find(qn("w:cantSplit")) is None:
                trPr.append(OxmlElement("w:cantSplit"))
        last_el.addnext(chk_tbl._tbl)
        last_el = chk_tbl._tbl

    # 4. Official Framed Signature Block Table (for all forms except pure info notice)
    if not is_notice:
        sp_sig = OxmlElement("w:p")
        last_el.addnext(sp_sig)
        last_el = sp_sig

        n_rows = 2 if is_consent else 1
        sig_tbl = doc.add_table(rows=n_rows, cols=2)
        sig_tbl.alignment = WD_TABLE_ALIGNMENT.CENTER
        sig_tbl.autofit = False
        _set_table_borders_clean(sig_tbl, border_color=accent_hex)

        c_l, c_r = sig_tbl.rows[0].cells[0], sig_tbl.rows[0].cells[1]
        c_l.width = Cm(8.0)
        c_r.width = Cm(8.0)
        _set_cell_margins(c_l, top=80, bottom=80, left=100, right=100)
        _set_cell_margins(c_r, top=80, bottom=80, left=100, right=100)

        pl = c_l.paragraphs[0]
        pl.paragraph_format.space_before = Pt(0)
        pl.paragraph_format.space_after = Pt(2)
        pl.paragraph_format.line_spacing = 1.25
        if is_consent:
            r_lt = pl.add_run("Participant / Legal Representative\n" if is_en else "Participant / Représentant légal\n")
            _apply_run_font(r_lt, fmt, size_pt=10.0, bold=True, color_rgb=accent_rgb)
            r_lb = pl.add_run(
                "Full Name: _______________________\nDate: ____ / ____ / 20____\nSignature / Thumbprint:\n\n_______________________________"
                if is_en
                else "Nom & Prénom : ___________________\nDate : ____ / ____ / 20____\nSignature / Empreinte digitale :\n\n_______________________________"
            )
            _apply_run_font(r_lb, fmt, size_pt=9.5)
        else:
            r_lt = pl.add_run("Principal Investigator\n" if is_en else "Investigateur principal\n")
            _apply_run_font(r_lt, fmt, size_pt=10.0, bold=True, color_rgb=accent_rgb)
            r_lb = pl.add_run(
                f"Name: {author_name or '_______________________'}\nDate: ____ / ____ / 20____\nSignature:\n\n_______________________________"
                if is_en
                else f"Nom : {author_name or '_______________________'}\nDate : ____ / ____ / 20____\nSignature :\n\n_______________________________"
            )
            _apply_run_font(r_lb, fmt, size_pt=9.5)

        pr = c_r.paragraphs[0]
        pr.paragraph_format.space_before = Pt(0)
        pr.paragraph_format.space_after = Pt(2)
        pr.paragraph_format.line_spacing = 1.25
        if is_consent:
            r_rt = pr.add_run("Principal Investigator\n" if is_en else "Investigateur principal\n")
            _apply_run_font(r_rt, fmt, size_pt=10.0, bold=True, color_rgb=accent_rgb)
            r_rb = pr.add_run(
                f"Name: {author_name or '_______________________'}\nDate: ____ / ____ / 20____\nSignature:\n\n_______________________________"
                if is_en
                else f"Nom : {author_name or '_______________________'}\nDate : ____ / ____ / 20____\nSignature :\n\n_______________________________"
            )
            _apply_run_font(r_rb, fmt, size_pt=9.5)
        else:
            director_name = str(ctx.get("director") or "")
            r_rt = pr.add_run("Thesis Supervisor / Endorsement\n" if is_en else "Directeur de Thèse / Visa\n")
            _apply_run_font(r_rt, fmt, size_pt=10.0, bold=True, color_rgb=accent_rgb)
            r_rb = pr.add_run(
                f"Name: {director_name or '_______________________'}\nDate: ____ / ____ / 20____\nSignature:\n\n_______________________________"
                if is_en
                else f"Nom : {director_name or '_______________________'}\nDate : ____ / ____ / 20____\nSignature :\n\n_______________________________"
            )
            _apply_run_font(r_rb, fmt, size_pt=9.5)

        if is_consent:
            w_cell = sig_tbl.rows[1].cells[0].merge(sig_tbl.rows[1].cells[1])
            w_cell.width = Cm(16.0)
            _set_cell_shading(w_cell, "F8FAFC")
            _set_cell_margins(w_cell, top=70, bottom=70, left=100, right=100)
            pw = w_cell.paragraphs[0]
            pw.paragraph_format.space_before = Pt(0)
            pw.paragraph_format.space_after = Pt(0)
            pw.paragraph_format.line_spacing = 1.2
            r_wt = pw.add_run(
                "Impartial Witness (if participant is unable to read or sign):   "
                if is_en
                else "Témoin impartial (si le participant ne peut lire ou signer) :   "
            )
            _apply_run_font(r_wt, fmt, size_pt=9.0, bold=True, color_rgb=accent_rgb)
            r_wb = pw.add_run(
                "Name: _______________________   |   Date: ____/____/20____   |   Signature: ______________________"
                if is_en
                else "Nom : _______________________   |   Date : ____/____/20____   |   Signature : ______________________"
            )
            _apply_run_font(r_wb, fmt, size_pt=9.0)

        # Keep the entire signature block (Row 0 + Row 1 Témoin impartial) together on one page
        for r_idx_s, row_s in enumerate(sig_tbl.rows):
            trPr = row_s._tr.find(qn("w:trPr"))
            if trPr is None:
                trPr = OxmlElement("w:trPr")
                row_s._tr.insert(0, trPr)
            if trPr.find(qn("w:cantSplit")) is None:
                trPr.append(OxmlElement("w:cantSplit"))
            for cell_s in row_s.cells:
                for p_s in cell_s.paragraphs:
                    p_s.paragraph_format.keep_together = True
                    if r_idx_s < len(sig_tbl.rows) - 1:
                        p_s.paragraph_format.keep_with_next = True

        last_el.addnext(sig_tbl._tbl)
        last_el = sig_tbl._tbl

    end_p = OxmlElement("w:p")
    last_el.addnext(end_p)
    return doc.paragraphs[0].__class__(end_p, cursor._parent)


_SECTPR_ORDER = [
    "headerReference",
    "footerReference",
    "footnotePr",
    "endnotePr",
    "type",
    "pgSz",
    "pgMar",
    "paperSrc",
    "pgBorders",
    "lnNumType",
    "pgNumType",
    "cols",
    "formProt",
    "vAlign",
    "noEndnote",
    "titlePg",
    "textDirection",
    "bidi",
    "rtlGutter",
    "docGrid",
    "printerSettings",
]


def _set_sect_child(sect_pr, local_name: str, new_el) -> None:
    """Replace or insert an OOXML child element inside <w:sectPr> in schema order."""
    tag_full = qn(f"w:{local_name}")
    for existing in list(sect_pr.findall(tag_full)):
        sect_pr.remove(existing)
    if new_el is None:
        return
    target_rank = _SECTPR_ORDER.index(local_name) if local_name in _SECTPR_ORDER else len(_SECTPR_ORDER)
    insert_idx = len(sect_pr)
    for idx, child in enumerate(list(sect_pr)):
        child_local = child.tag.split("}")[-1]
        if child_local in _SECTPR_ORDER and _SECTPR_ORDER.index(child_local) > target_rank:
            insert_idx = idx
            break
    sect_pr.insert(insert_idx, new_el)


def _strip_header_page_numbers(doc: Document) -> None:
    """Remove all page numbers and residual header content so only bottom footer numbering stays."""
    for sec in doc.sections:
        for hdr in (sec.header, sec.first_page_header, sec.even_page_header):
            try:
                hdr.is_linked_to_previous = False
            except Exception:
                pass
            hdr_el = hdr._element
            for child in list(hdr_el):
                hdr_el.remove(child)
            hdr_el.append(OxmlElement("w:p"))
        sect_pr = sec._sectPr
        for href in list(sect_pr.findall(qn("w:headerReference"))):
            sect_pr.remove(href)
    # Belt-and-suspenders: strip any headerReference inside body sectPr elements
    for sect_pr in doc.element.body.iter(qn("w:sectPr")):
        for href in list(sect_pr.findall(qn("w:headerReference"))):
            sect_pr.remove(href)


def _compact_running_title(raw_title: str, max_len: int = 115) -> str:
    """Normalize and cleanly truncate protocol title for page running headers."""
    clean = re.sub(r"\s+", " ", (raw_title or "")).strip()
    if not clean:
        return "Protocole de recherche"
    if len(clean) <= max_len:
        return clean
    cut = clean[: max_len - 1]
    if " " in cut and cut.rfind(" ") >= max_len // 2:
        cut = cut[: cut.rfind(" ")]
    return cut.rstrip(" ,;:-") + "…"


def _set_paragraph_rule(
    p,
    edge: str = "bottom",
    color_hex: str = "CBD5E1",
    width_pt: float = 0.5,
) -> None:
    """Attach a configurable top/bottom rule to a header or footer paragraph."""
    clean_color = (color_hex or "CBD5E1").strip().lstrip("#").upper()
    if not re.fullmatch(r"[0-9A-F]{6}", clean_color):
        clean_color = "CBD5E1"
    # Word OOXML w:sz is measured in eighths of a point (1 pt = 8)
    sz_eighths = max(2, min(48, int(round(float(width_pt or 0.5) * 8))))
    pPr = p._p.get_or_add_pPr()
    for existing in list(pPr.findall(qn("w:pBdr"))):
        pPr.remove(existing)
    pPr.append(
        parse_xml(
            f'<w:pBdr {nsdecls("w")}>'
            f'  <w:{edge} w:val="single" w:sz="{sz_eighths}" w:space="4" w:color="{clean_color}"/>'
            f"</w:pBdr>"
        )
    )


def _clear_header_footer_part(part) -> None:
    try:
        part.is_linked_to_previous = False
    except Exception:
        pass
    part_el = part._element
    for child in list(part_el):
        part_el.remove(child)
    part_el.append(OxmlElement("w:p"))


def _configure_fmsb_pagination(
    doc: Document,
    intro_anchor_p,
    fmt: FormattingRules,
    project: Optional[ProtocolProject] = None,
) -> None:
    """Configure cover-free Page 1 + Page 2+ running header (protocol title) & footer (candidate + PAGE)."""
    if not doc.sections:
        return
    _strip_header_page_numbers(doc)
    base_sec = doc.sections[0]
    base_sec.different_first_page_header_footer = True
    base_sec.header_distance = Cm(1.25)
    base_sec.footer_distance = Cm(1.25)

    # Keep Page 1 (Cover page) strictly empty for both header and footer
    _clear_header_footer_part(base_sec.first_page_header)
    _clear_header_footer_part(base_sec.first_page_footer)

    raw_title = (
        (project.cover.title or project.name)
        if project is not None
        else ""
    ) or "Protocole de recherche"
    show_full_hdr = bool(getattr(fmt, "header_show_full_title", True))
    running_title = raw_title if show_full_hdr else _compact_running_title(raw_title, max_len=115)
    candidate_name = (
        (project.cover.author_name or "").strip()
        if project is not None
        else ""
    )

    hf_color = (
        getattr(fmt, "header_footer_rule_color", None) or "#CBD5E1"
    ).strip().lstrip("#").upper()
    hf_width_pt = float(getattr(fmt, "header_footer_rule_width_pt", None) or 0.5)
    h_size_pt = max(7, min(14, int(getattr(fmt, "header_font_size_pt", 9) or 9)))
    h_bold = str(getattr(fmt, "header_font_weight", "normal") or "normal").strip().lower() == "bold"
    h_italic = bool(getattr(fmt, "header_italic", True))
    h_align_str = str(getattr(fmt, "header_align", "right") or "right").strip().lower()
    h_align_map = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
        "justify": WD_ALIGN_PARAGRAPH.JUSTIFY,
    }
    h_align = h_align_map.get(h_align_str, WD_ALIGN_PARAGRAPH.RIGHT)

    # Running Header from Page 2+: Full Protocol Theme with configurable typography & alignment
    header = base_sec.header
    header.is_linked_to_previous = False
    hp = header.paragraphs[0] if header.paragraphs else header.add_paragraph()
    for extra_p in list(header.paragraphs[1:]):
        extra_p._element.getparent().remove(extra_p._element)
    hp.text = ""
    hp.alignment = h_align
    hp.paragraph_format.space_before = Pt(0)
    hp.paragraph_format.space_after = Pt(2)
    h_run = hp.add_run(running_title)
    _apply_run_font(
        h_run,
        fmt,
        size_pt=h_size_pt,
        bold=h_bold,
        italic=h_italic,
        color_rgb=RGBColor(71, 85, 105),
    )
    _set_paragraph_rule(hp, edge="bottom", color_hex=hf_color, width_pt=hf_width_pt)

    # Running Footer from Page 2+: Candidate Name on left + right-aligned PAGE field with configurable top rule
    footer = base_sec.footer
    footer.is_linked_to_previous = False
    fp = footer.paragraphs[0] if footer.paragraphs else footer.add_paragraph()
    for extra_p in list(footer.paragraphs[1:]):
        extra_p._element.getparent().remove(extra_p._element)
    fp.text = ""
    fp.paragraph_format.space_before = Pt(2)
    fp.paragraph_format.space_after = Pt(0)
    usable_w_cm = max(13.0, 21.0 - 2.0 * float(fmt.margin_cm or 2.5))
    fp.paragraph_format.tab_stops.clear_all()
    fp.paragraph_format.tab_stops.add_tab_stop(Cm(usable_w_cm), WD_TAB_ALIGNMENT.RIGHT)

    if candidate_name:
        fp.alignment = WD_ALIGN_PARAGRAPH.LEFT
        c_run = fp.add_run(f"{candidate_name}\t")
        _apply_run_font(
            c_run,
            fmt,
            size_pt=9,
            bold=False,
            italic=True,
            color_rgb=RGBColor(71, 85, 105),
        )
    else:
        fp.alignment = WD_ALIGN_PARAGRAPH.RIGHT

    _insert_field(fp, "PAGE")
    for idx_r, run in enumerate(fp.runs):
        if candidate_name and idx_r == 0:
            continue
        _apply_run_font(
            run,
            fmt,
            size_pt=10,
            bold=True,
            italic=False,
            color_rgb=RGBColor(30, 41, 59),
        )
    _set_paragraph_rule(fp, edge="top", color_hex=hf_color, width_pt=hf_width_pt)

    sect2_pr = base_sec._sectPr
    if intro_anchor_p is not None:
        intro_anchor_p.paragraph_format.page_break_before = False
        break_p = OxmlElement("w:p")
        intro_anchor_p._p.addprevious(break_p)
        pPr = OxmlElement("w:pPr")
        spacing = parse_xml(f'<w:spacing {nsdecls("w")} w:before="0" w:after="0"/>')
        pPr.append(spacing)

        sect1_pr = copy.deepcopy(sect2_pr)
        _set_sect_child(sect1_pr, "type", parse_xml(f'<w:type {nsdecls("w")} w:val="nextPage"/>'))
        _set_sect_child(
            sect1_pr,
            "pgNumType",
            parse_xml(f'<w:pgNumType {nsdecls("w")} w:fmt="lowerRoman" w:start="1"/>'),
        )
        pPr.append(sect1_pr)
        break_p.append(pPr)

        # Body section: remove cover border & titlePg so Introduction starts as Arabic page 1 with running header/footer
        _set_sect_child(sect2_pr, "pgBorders", None)
        _set_sect_child(sect2_pr, "titlePg", None)
        _set_sect_child(sect2_pr, "type", parse_xml(f'<w:type {nsdecls("w")} w:val="nextPage"/>'))
        _set_sect_child(
            sect2_pr,
            "pgNumType",
            parse_xml(f'<w:pgNumType {nsdecls("w")} w:fmt="decimal" w:start="1"/>'),
        )
    else:
        _set_sect_child(
            sect2_pr,
            "pgNumType",
            parse_xml(f'<w:pgNumType {nsdecls("w")} w:fmt="decimal" w:start="1"/>'),
        )


def compile_protocol_docx(project: ProtocolProject, output_path: Path) -> Path:
    """Deterministically compile a complete FMSB ProtocolProject into .docx."""
    from app.services.media_transport import (
        materialize_image_asset,
        synchronize_module1_to_module2_tables,
        transport_and_repair_project_images,
    )

    # Transport & materialize all downloaded/captured figures and unify Module 1 <-> Module 2 tables
    transport_and_repair_project_images(project)
    synchronize_module1_to_module2_tables(project)

    # Unify & deduplicate Abbreviations, Vancouver References, Tables List, and Figures List before Word compilation
    _abbr_sec_obj = project.sections.get("abbreviations")
    if (
        _abbr_sec_obj is not None
        and str(getattr(_abbr_sec_obj.status, "value", _abbr_sec_obj.status)) == "validated"
        and project.abbreviations
    ):
        unified_abbrs = sorted(project.abbreviations, key=lambda a: (a.acronym or "").lower())
    else:
        _, _, unified_abbrs = build_unified_abbreviations_list(project, mark_validated=False)
    build_and_validate_vancouver_references(project, use_gemini_decision=False, mark_validated=False)
    table_entries, figure_entries, pagination_plan = build_unified_tables_and_figures_lists(
        project, mark_validated=False, use_gemini_decision=True
    )

    master_path = ensure_master_template()
    doc = Document(str(master_path))
    fmt = project.formatting
    lang = normalize_lang(getattr(project, "language", "fr"))
    chap_titles = get_chapter_titles(lang)
    labels = get_doc_labels(lang)
    localized_canvas = get_project_canvas(project)

    for section in doc.sections:
        section.page_width = Cm(21.0)
        section.page_height = Cm(29.7)
        section.top_margin = Cm(fmt.margin_cm)
        section.bottom_margin = Cm(fmt.margin_cm)
        section.left_margin = Cm(fmt.margin_cm)
        section.right_margin = Cm(fmt.margin_cm)

    cover = project.cover
    default_placeholder = "To be specified" if lang == "en" else "À renseigner"
    replacements = {
        "{{TITLE}}": cover.title or project.name,
        "{{DEGREE_LABEL}}": cover.degree_label or ("Doctor of Medicine" if lang == "en" else "Doctorat en Médecine"),
        "{{DEPARTMENT_FR}}": cover.department_fr or "SANTE PUBLIQUE",
        "{{DEPARTMENT_EN}}": cover.department_en or "PUBLIC HEALTH",
        "{{AUTHOR_NAME}}": cover.author_name or ("Full Name" if lang == "en" else "Noms & Prénoms"),
        "{{MATRICULE}}": cover.matricule or "—",
        "{{DIRECTOR}}": cover.director or default_placeholder,
        "{{CO_DIRECTORS}}": "\n".join(cover.co_directors) if cover.co_directors else default_placeholder,
        "{{ACADEMIC_YEAR}}": cover.academic_year or "2025-2026",
    }

    _force_cover_title_size(doc.element.body, fmt.cover_title_max_pt or 18)
    for tbl in doc.tables:
        for row in tbl.rows:
            for cell in row.cells:
                _force_cover_title_size(cell._tc, fmt.cover_title_max_pt or 18)
                _replace_text_in_element(cell._tc, replacements)
    _replace_text_in_element(
        doc.element.body,
        {
            **replacements,
            "Chapitre II\xa0: METHODLOGIE": "Chapitre III : METHODOLOGIE",
            "Chapitre II : METHODLOGIE": "Chapitre III : METHODOLOGIE",
            "METHODLOGIE": "METHODOLOGIE",
        },
    )
    _apply_template_border_styles(doc, fmt)
    configure_word_toc_styles(doc, fmt)

    chapter_map = [
        ("TABLE DE MATIERES", "toc"),
        ("ABREVIATIONS, ACRONYMES & SIGLES", "abbreviations"),
        ("CHAPITRE V", "annexes"),
        ("CHAPTER V", "annexes"),
        ("ANNEXES", "annexes"),
        ("CHAPITRE IV", "references"),
        ("CHAPTER IV", "references"),
        ("RÉFÉRENCES", "references"),
        ("REFERENCES", "references"),
        ("CHAPITRE III", "chapitre_3"),
        ("CHAPTER III", "chapitre_3"),
        ("MÉTHODOLOGIE", "chapitre_3"),
        ("METHODOLOGIE", "chapitre_3"),
        ("METHODLOGIE", "chapitre_3"),
        ("CHAPITRE II", "chapitre_2"),
        ("CHAPTER II", "chapitre_2"),
        ("REVUE DE LA LITT", "chapitre_2"),
        ("Chapitre II", "chapitre_2"),
        ("CHAPITRE I", "chapitre_1"),
        ("CHAPTER I", "chapitre_1"),
        ("Chapitre I", "chapitre_1"),
        ("INTRODUCTION", "introduction"),
    ]

    anchors = {}
    for p in doc.paragraphs:
        full_text = "".join(t.text for t in p._element.iter(f"{{{W_NS}}}t") if t.text)
        full_up = full_text.upper()
        for marker, key in chapter_map:
            if key == "introduction" and ("CHAPITRE" in full_up or "CHAPTER" in full_up):
                continue
            if marker in full_text and key not in anchors:
                anchors[key] = p
                break

    # Fix split-run "Chapitre II" -> "Chapitre III" inside chapitre_3 banner if Word split runs
    if "chapitre_3" in anchors:
        for t in anchors["chapitre_3"]._element.iter(f"{{{W_NS}}}t"):
            if t.text and "II" in t.text and "III" not in t.text:
                t.text = t.text.replace("II", "III")

    # Synchronize all grand chapter box titles with custom_canvas (or FMSB-CAMES defaults)
    custom_ch_titles: Dict[str, str] = {}
    for _sp in localized_canvas:
        if _sp.chapter_id and _sp.chapter_id not in custom_ch_titles and (_sp.chapter_title or "").strip():
            custom_ch_titles[_sp.chapter_id] = _sp.chapter_title.strip().upper()

    banner_texts = {
        "toc": labels["anchor_toc"],
        "abbreviations": labels["anchor_abbreviations"],
        "chapitre_1": custom_ch_titles.get("chapitre_1") or chap_titles["chapitre_1"],
        "chapitre_2": custom_ch_titles.get("chapitre_2") or chap_titles["chapitre_2"],
        "chapitre_3": custom_ch_titles.get("chapitre_3") or chap_titles["chapitre_3"],
        "references": custom_ch_titles.get("references") or chap_titles["references"],
        "annexes": custom_ch_titles.get("annexes") or chap_titles["annexes"],
    }
    banner_font = fmt.font_family or "Times New Roman"
    for b_key, b_txt in banner_texts.items():
        if b_key in anchors:
            _set_anchor_box_text(anchors[b_key], b_txt, font_family=banner_font)

    # Ensure standalone "introduction" anchor exists before chapitre_1 when custom_canvas has chapter_id == "introduction"
    active_chapter_ids = {spec.chapter_id for spec in localized_canvas}
    if "introduction" in anchors and "introduction" not in active_chapter_ids:
        intro_p = anchors.pop("introduction")
        if intro_p._p.getparent() is not None:
            intro_p._p.getparent().remove(intro_p._p)
    elif "introduction" in active_chapter_ids and "introduction" not in anchors and "chapitre_1" in anchors:
        from copy import deepcopy

        tpl_intro = anchors.get("chapitre_1")
        cloned_intro = deepcopy(tpl_intro._p)
        tpl_intro._p.addprevious(cloned_intro)
        intro_p = doc.paragraphs[0].__class__(cloned_intro, tpl_intro._parent)
        _set_anchor_box_text(intro_p, custom_ch_titles.get("introduction") or "INTRODUCTION", font_family=banner_font)
        anchors["introduction"] = intro_p

    # Force clean page breaks before front-matter and major chapter boxes, and center grand titles on their own page
    for pb_key in ("toc", "abbreviations", "introduction", "chapitre_1", "chapitre_2", "chapitre_3", "references", "annexes"):
        if pb_key in anchors:
            anchors[pb_key].paragraph_format.page_break_before = True
    for ch_key in ("introduction", "chapitre_1", "chapitre_2", "chapitre_3", "references", "annexes"):
        if ch_key in anchors:
            _center_grand_chapter_box(anchors[ch_key], fmt)

    build_fmsb_cover_page(doc, project, fmt, anchors.get("toc"))

    def insert_page_break_after(anchor_p):
        new_p = OxmlElement("w:p")
        anchor_p._p.addnext(new_p)
        p_obj = doc.paragraphs[0].__class__(new_p, anchor_p._parent)
        run = p_obj.add_run()
        br = OxmlElement("w:br")
        br.set(qn("w:type"), "page")
        run._r.append(br)
        return p_obj

    def insert_after(
        anchor_p,
        text: str = "",
        bold: bool = False,
        italic: bool = False,
        size_pt: Optional[int] = None,
        align_override: Optional[WD_ALIGN_PARAGRAPH] = None,
    ):
        lines = [ln for ln in text.split("\n")] if text and "\n" in text else [text]
        cursor_p = anchor_p
        for line in lines:
            clean_line = line.strip("\r")
            if len(lines) > 1 and not clean_line.strip():
                continue
            new_p = OxmlElement("w:p")
            cursor_p._p.addnext(new_p)
            p_obj = doc.paragraphs[0].__class__(new_p, cursor_p._parent)
            _apply_paragraph_rules(p_obj, fmt, align_override=align_override)
            if clean_line:
                run = p_obj.add_run(clean_line)
                _apply_run_font(run, fmt, size_pt=size_pt, bold=bold, italic=italic)
            cursor_p = p_obj
        return cursor_p

    _IMPLICIT_SUBTITLE_RE = re.compile(
        r"^(?:"
        r"(?:[IVXLCDM]{1,4}\.\d+(?:\.\d+)*\.?)"   # e.g. I.1.1. / III.3.2.
        r"|(?:\d+(?:\.\d+){1,3}\.?)"              # e.g. 1.1. / 2.3.1
        r"|(?:\d{1,2}\s*[.)])"                    # e.g. 1. / 2)
        r"|(?:[A-Z]\s*[.)])"                      # e.g. A. / B)
        r"|(?:[a-z]\s*\))"                        # e.g. a) / b)
        r")\s+\S"
    )

    def _is_implicit_subtitle_line(text: str) -> bool:
        """Detect standalone numbered/hierarchical sub-headings saved as plain <p> paragraphs."""
        s = re.sub(r"\s+", " ", (text or "")).strip()
        if not s or len(s) < 4 or len(s) > 110:
            return False
        # Exclude full prose sentences ending with a period, question mark, or semicolon
        if s.endswith((".", "?", "!", ";")):
            return False
        if _IMPLICIT_SUBTITLE_RE.match(s):
            return True
        # Short standalone header line ending with ':' (e.g. 'Critères d’inclusion :')
        if s.endswith(":") and len(s) <= 75 and len(s.split()) <= 10:
            return True
        return False

    def insert_rich_content(
        anchor_p,
        html_str: str,
        markdown_str: str,
        emit_placeholder: bool = True,
        skip_duplicate_headings: Optional[List[str]] = None,
    ):
        cursor = anchor_p
        inserted_paras = []
        raw_html = html_str.strip() if html_str and html_str.strip() else ""
        raw_md = markdown_str.strip() if markdown_str and markdown_str.strip() else ""
        if raw_html:
            raw_html, _ = sanitize_llm_typography(raw_html, lang=lang)
        if raw_md:
            raw_md, _ = sanitize_llm_typography(raw_md, lang=lang)
        has_md_pipe_table = bool(re.search(r"(?m)^\s*\|[\s:\-|]+\|\s*$", raw_md))

        if has_md_pipe_table and "<table" not in raw_html.lower():
            effective_html = _markdown_with_tables_to_html(raw_md)
        elif raw_html:
            effective_html = _repair_residual_markdown_in_html(raw_html)
        elif raw_md:
            effective_html = _markdown_with_tables_to_html(raw_md)
        else:
            effective_html = ""

        if effective_html:
            parser = _SimpleHTMLRunsParser()
            parser.feed(effective_html)
            parsed_items = parser.finalize()
            for kind, payload in parsed_items:
                if kind == "table":
                    headers, data_rows = payload
                    cursor = _insert_table_after(doc, cursor, headers, data_rows, fmt)
                    continue

                is_bullet, heading_level, is_center, runs = payload
                plain_para_txt = "".join(r[0] for r in runs).strip()
                non_empty_runs = [r for r in runs if r[0].strip()]
                is_short_all_bold = (
                    not is_bullet
                    and bool(non_empty_runs)
                    and all(r[1] for r in non_empty_runs)
                    and 3 <= len(plain_para_txt) <= 130
                    and not plain_para_txt.endswith((".", "?", "!", ";"))
                )
                is_heading = (
                    heading_level > 0
                    or (not is_bullet and _is_implicit_subtitle_line(plain_para_txt))
                    or is_short_all_bold
                )
                if is_heading and skip_duplicate_headings:
                    if is_duplicate_heading(plain_para_txt, skip_duplicate_headings):
                        continue

                split_groups: List[List[Tuple[str, bool, bool, bool, bool, bool]]] = [[]]
                for txt, b, it, u, sup, sub in runs:
                    parts = txt.split("\n")
                    for idx_part, part in enumerate(parts):
                        if part:
                            split_groups[-1].append((part, b, it, u, sup, sub))
                        if idx_part < len(parts) - 1:
                            split_groups.append([])
                for grp in split_groups:
                    if not any(r[0].strip() for r in grp):
                        continue
                    new_p = OxmlElement("w:p")
                    cursor._p.addnext(new_p)
                    p_obj = doc.paragraphs[0].__class__(new_p, cursor._parent)
                    align_ov = (
                        WD_ALIGN_PARAGRAPH.CENTER
                        if is_center
                        else (WD_ALIGN_PARAGRAPH.LEFT if is_heading else None)
                    )
                    _apply_paragraph_rules(p_obj, fmt, align_override=align_ov)
                    is_table_caption_p = bool(
                        re.match(r"^(?:Tableau|Table)\s+[IVX\d]+\s*[:.\-–]", plain_para_txt, re.IGNORECASE)
                    )
                    if is_heading or is_table_caption_p:
                        # Rule: every heading/subheading and inline table caption MUST stay on the same
                        # page as the start of its accompanying text or table.
                        p_obj.paragraph_format.keep_with_next = True
                        p_obj.paragraph_format.keep_together = True
                    if is_heading and int(getattr(fmt, "toc_depth", 2) or 2) >= 3:
                        is_toc_subh = heading_level > 0 or (
                            not is_bullet
                            and bool(_IMPLICIT_SUBTITLE_RE.match(plain_para_txt))
                            and not plain_para_txt.endswith((".", "?", "!", ";", ":"))
                        )
                        if is_toc_subh:
                            _set_paragraph_outline(p_obj, level_zero_based=2)
                    if is_bullet:
                        r_bul = p_obj.add_run("• ")
                        _apply_run_font(r_bul, fmt)
                    sz_override = (
                        fmt.body_font_size_pt + 1
                        if heading_level in (1, 2)
                        else (fmt.body_font_size_pt if is_heading else None)
                    )
                    for txt, b, it, u, sup, sub in grp:
                        # Fallback clean any residual $...$ math expressions
                        if "$" in txt:
                            for seg_kind, seg_val in split_math_segments(txt):
                                out_val = latex_to_plain_math(seg_val) if seg_kind != "text" else seg_val
                                r = p_obj.add_run(out_val)
                                _apply_run_font(
                                    r,
                                    fmt,
                                    size_pt=sz_override,
                                    bold=b or is_heading,
                                    italic=(it or seg_kind != "text"),
                                    underline=u,
                                )
                                r.font.superscript = sup
                                r.font.subscript = sub
                        else:
                            r = p_obj.add_run(txt)
                            _apply_run_font(
                                r,
                                fmt,
                                size_pt=sz_override,
                                bold=b or is_heading,
                                italic=it,
                                underline=u,
                            )
                            r.font.superscript = sup
                            r.font.subscript = sub
                    cursor = p_obj
                    inserted_paras.append(p_obj)
            return cursor, inserted_paras

        if emit_placeholder:
            placeholder_msg = (
                "[Section pending drafting / validation]"
                if lang == "en"
                else "[Section en attente de rédaction / validation]"
            )
            cursor = insert_after(cursor, placeholder_msg, italic=True)
            inserted_paras.append(cursor)
        return cursor, inserted_paras

    # Track table & figure numbering sequentially
    table_counter = 1
    figure_counter = 1
    table_sep = ": " if lang == "en" else " : "

    def _normalize_anchor_probe(txt: str) -> str:
        s = re.sub(r"[#*_`•]+", " ", txt or "")
        return re.sub(r"\s+", " ", s).strip().lower()

    def _match_paragraph_by_anchor_hint(paras: List[Any], hint: str):
        norm_hint = _normalize_anchor_probe(hint)
        if not norm_hint or not paras:
            return None
        for sp in paras:
            norm_sp = _normalize_anchor_probe(getattr(sp, "text", "") or "")
            if not norm_sp:
                continue
            if norm_hint in norm_sp or norm_sp in norm_hint:
                return sp
        if len(norm_hint) >= 20:
            prefix = norm_hint[:35]
            for sp in paras:
                norm_sp = _normalize_anchor_probe(getattr(sp, "text", "") or "")
                if prefix in norm_sp:
                    return sp
        return None

    def _advance_cursor_if_needed(cur_p, inserted_tail_p, force: bool = False):
        if inserted_tail_p is None:
            return cur_p
        if force or cur_p is None:
            return inserted_tail_p
        body_el = doc.element.body
        if inserted_tail_p._p is cur_p._p:
            return inserted_tail_p
        if inserted_tail_p._p.getparent() is body_el and cur_p._p.getparent() is body_el:
            if body_el.index(inserted_tail_p._p) > body_el.index(cur_p._p):
                return inserted_tail_p
        return cur_p

    def render_custom_tables(sec_state, base_cursor, section_paras=None, anchor_tails=None):
        """Render any CustomTable items attached to a section and return updated cursor."""
        nonlocal table_counter
        cursor_out = base_cursor
        if not sec_state or not getattr(sec_state, "custom_tables", None):
            return cursor_out
        paras = section_paras or []
        tails = anchor_tails if anchor_tails is not None else {}
        for ct in sec_state.custom_tables:
            if not ct.headers and not ct.rows:
                continue
            target_c = cursor_out
            advance_main = True
            matched_sp = _match_paragraph_by_anchor_hint(paras, getattr(ct, "anchor_hint", ""))
            if matched_sp is not None:
                target_c = tails.get(id(matched_sp._p), matched_sp)
                advance_main = False
            c_cap = _insert_caption_with_seq(
                doc,
                target_c,
                seq_label=labels["table_seq"],
                num_val=table_counter,
                separator=table_sep,
                title_text=ct.title,
                fmt=fmt,
                size_pt=10,
                bold=True,
                align=WD_ALIGN_PARAGRAPH.CENTER,
                keep_with_next_override=True,
            )
            tbl_headers = list(ct.headers or [])
            tbl_rows = list(ct.rows or [])
            if not tbl_headers and tbl_rows:
                tbl_headers = list(tbl_rows[0])
                tbl_rows = tbl_rows[1:]
            t_low = (ct.title or "").lower()
            is_compact_ct = any(k in t_low for k in ("budget", "chronogramme", "timeline", "gantt")) or (
                len(tbl_headers) >= 6 and len(tbl_rows) <= 15
            )
            c_after = _insert_table_after(
                doc,
                c_cap,
                tbl_headers,
                tbl_rows,
                fmt,
                compact=is_compact_ct,
                keep_with_caption_below=False,
            )
            table_counter += 1
            if matched_sp is not None:
                tails[id(matched_sp._p)] = c_after
            cursor_out = _advance_cursor_if_needed(cursor_out, c_after, force=advance_main)
        return cursor_out

    def render_custom_diagrams(sec_state, base_cursor, section_paras=None, anchor_tails=None):
        """Render any CustomDiagram items attached to a section (>= 12pt legibility) and return cursor."""
        nonlocal figure_counter
        cursor_out = base_cursor
        if not sec_state or not getattr(sec_state, "custom_diagrams", None):
            return cursor_out
        paras = section_paras or []
        tails = anchor_tails if anchor_tails is not None else {}
        diag_dir = get_settings().storage_dir / "tmp_diagrams" / project.project_id
        fig_seq = labels["figure_seq"]
        for dg in sec_state.custom_diagrams:
            if not dg.nodes:
                continue
            target_c = cursor_out
            advance_main = True
            matched_sp = _match_paragraph_by_anchor_hint(paras, getattr(dg, "anchor_hint", ""))
            if matched_sp is not None:
                target_c = tails.get(id(matched_sp._p), matched_sp)
                advance_main = False
            c_dg = target_c
            png_path = diag_dir / f"{dg.diagram_id}.png"
            clean_dg_title = clean_caption_title(dg.title, fig_seq) or dg.title
            try:
                render_diagram_png(dg, png_path)
                fig_sz = compute_minimum_legible_figure_size_cm(
                    diagram=dg,
                    image_path=png_path,
                    rules=fmt,
                    min_font_pt=12.0,
                )
                target_w_cm = float(fig_sz["width_cm"])
                try:
                    from PIL import Image as _PILImage

                    with _PILImage.open(png_path) as _dim:
                        dw, dh = _dim.size
                    d_aspect = dh / max(dw, 1)
                    margin_cm = max(1.5, float(fmt.margin_cm or 2.5))
                    # Reserve >= 4.0 cm so diagram + multi-line caption always stay locked on the same page
                    max_diag_h_cm = min(17.5, max(12.0, 29.7 - 2.0 * margin_cm - 4.0))
                    if target_w_cm * d_aspect > max_diag_h_cm:
                        target_w_cm = round(max(6.5, max_diag_h_cm / d_aspect), 2)
                except Exception:
                    pass
                p_dg = insert_after(c_dg, "", align_override=WD_ALIGN_PARAGRAPH.CENTER)
                p_dg.paragraph_format.space_before = Pt(6)
                p_dg.paragraph_format.space_after = Pt(3)
                p_dg.paragraph_format.keep_with_next = True
                p_dg.paragraph_format.keep_together = True
                run_dg = p_dg.add_run()
                run_dg.add_picture(str(png_path), width=Cm(target_w_cm))
                c_dg = p_dg
            except Exception:
                diag_fallback = (
                    f"[Diagram {fig_seq} {figure_counter}: {clean_dg_title}]"
                    if lang == "en"
                    else f"[Schéma Figure {figure_counter} : {clean_dg_title}]"
                )
                c_dg = insert_after(
                    c_dg,
                    diag_fallback,
                    italic=True,
                    size_pt=10,
                    align_override=WD_ALIGN_PARAGRAPH.CENTER,
                )
                c_dg.paragraph_format.keep_with_next = True
            c_dg = _insert_caption_with_seq(
                doc,
                c_dg,
                seq_label=fig_seq,
                num_val=figure_counter,
                separator=". ",
                title_text=clean_dg_title,
                fmt=fmt,
                size_pt=9,
                bold=True,
                italic=False,
                align=WD_ALIGN_PARAGRAPH.CENTER,
                keep_with_next_override=bool(dg.caption and dg.caption.strip()),
            )
            if dg.caption and dg.caption.strip():
                c_dg = insert_after(
                    c_dg,
                    dg.caption.strip(),
                    italic=True,
                    size_pt=8,
                    align_override=WD_ALIGN_PARAGRAPH.CENTER,
                )
            if matched_sp is not None:
                tails[id(matched_sp._p)] = c_dg
            cursor_out = _advance_cursor_if_needed(cursor_out, c_dg, force=advance_main)
            figure_counter += 1
        return cursor_out

    # Front matter: TOC -> Abbreviations -> List of Tables -> List of Figures (FMSB order)
    if "toc" in anchors:
        cursor = anchors["toc"]
        toc_sec = project.sections.get("toc")
        if fmt.auto_toc:
            cursor, _ = insert_word_automatic_toc(
                doc, cursor, project, fmt, pagination_plan=pagination_plan
            )
        elif toc_sec and (toc_sec.content_html.strip() or toc_sec.content_markdown.strip()):
            clean_toc_md = re.sub(
                r"(?im)^#{1,6}\s+(?:table\s+des\s+mati[èe]res|table\s+of\s+contents)[^\n]*\n*",
                "",
                toc_sec.content_markdown or "",
            ).strip()
            clean_toc_html = re.sub(
                r"(?is)<h[1-4][^>]*>\s*(?:<strong>)?\s*(?:table\s+des\s+mati[èe]res|table\s+of\s+contents).*?</h[1-4]>",
                "",
                toc_sec.content_html or "",
            ).strip()
            if clean_toc_html or clean_toc_md:
                cursor, _ = insert_rich_content(
                    cursor,
                    clean_toc_html,
                    clean_toc_md,
                    emit_placeholder=False,
                )

    # Abbreviations table (SINGLE unified deduplicated 2-column A-Z table, NO SEQ Tableau caption, NO page numbers),
    # then paginated List of Tables & List of Figures (each starting on a new page)
    if "abbreviations" in anchors:
        cursor = anchors["abbreviations"]
        if fmt.auto_abbreviations_table:
            _set_paragraph_outline(cursor, 0)

        if unified_abbrs and fmt.auto_abbreviations_table:
            rows = [[a.acronym, a.full_form] for a in unified_abbrs]
            cursor = _insert_table_after(
                doc,
                cursor,
                labels["abbr_headers"].split("|"),
                rows,
                fmt,
            )
        else:
            cursor = insert_after(
                cursor,
                labels["no_abbreviations"],
                italic=True,
                align_override=WD_ALIGN_PARAGRAPH.LEFT,
            )

        if fmt.auto_list_of_tables:
            # Reuse the empty trailing spacer paragraph after the abbreviations table so an
            # end-of-page table never pushes an empty paragraph onto a blank page before page_break_before.
            if not (cursor.text or "").strip() and not cursor._p.findall(f".//{qn('w:drawing')}"):
                cursor.text = ""
                cursor.alignment = WD_ALIGN_PARAGRAPH.LEFT
                cursor.paragraph_format.space_before = Pt(6)
                cursor.paragraph_format.space_after = Pt(4)
                cursor.paragraph_format.line_spacing = fmt.line_spacing
                r_lot = cursor.add_run(labels["list_of_tables_title"])
                _apply_run_font(r_lot, fmt, size_pt=14, bold=True)
            else:
                cursor = insert_after(
                    cursor,
                    labels["list_of_tables_title"],
                    bold=True,
                    size_pt=14,
                    align_override=WD_ALIGN_PARAGRAPH.LEFT,
                )
            cursor.paragraph_format.page_break_before = True
            _set_paragraph_outline(cursor, 0)
            cursor = insert_word_automatic_caption_list(
                doc, cursor, labels["table_seq"], table_entries, fmt, lang=lang
            )

        if fmt.auto_list_of_figures:
            cursor = insert_after(
                cursor,
                labels["list_of_figures_title"],
                bold=True,
                size_pt=14,
                align_override=WD_ALIGN_PARAGRAPH.LEFT,
            )
            cursor.paragraph_format.page_break_before = True
            _set_paragraph_outline(cursor, 0)
            cursor = insert_word_automatic_caption_list(
                doc, cursor, labels["figure_seq"], figure_entries, fmt, lang=lang
            )

    # Chapters
    sections_by_chapter: Dict[str, List] = {}
    for spec in localized_canvas:
        if spec.chapter_id in ("preliminaires", "references", "annexes"):
            continue
        sections_by_chapter.setdefault(spec.chapter_id, []).append(spec)

    approved_images_by_section: Dict[str, List] = {}
    for img in project.images:
        if img.approved:
            approved_images_by_section.setdefault(img.target_section_id, []).append(img)

    is_fmsp_douala = (getattr(fmt, "document_style", "fmsb_yaounde") or "fmsb_yaounde").strip().lower() == "fmsp_douala"

    def _convert_anchor_to_inline_chapter_heading(anchor_p_obj, heading_text: str) -> None:
        """Replace a template grand-chapter framed box with a clean inline bold uppercase heading (FMSP Douala style)."""
        p_el = anchor_p_obj._p
        for child in list(p_el):
            if child.tag != qn("w:pPr"):
                p_el.remove(child)
        anchor_p_obj.alignment = WD_ALIGN_PARAGRAPH.LEFT
        anchor_p_obj.paragraph_format.page_break_before = True
        anchor_p_obj.paragraph_format.space_before = Pt(0)
        anchor_p_obj.paragraph_format.space_after = Pt(10)
        anchor_p_obj.paragraph_format.keep_with_next = True
        anchor_p_obj.paragraph_format.keep_together = True
        run_h = anchor_p_obj.add_run(heading_text.upper())
        _apply_run_font(run_h, fmt, size_pt=fmt.body_font_size_pt + 2, bold=True)
        _set_paragraph_outline(anchor_p_obj, 0)

    # Track cursor across chapters so custom chapter_ids not in master template anchors still render cleanly!
    last_chapter_cursor = anchors.get("chapitre_3") or anchors.get("chapitre_2") or anchors.get("chapitre_1") or anchors.get("abbreviations")
    for chapter_id, specs in sections_by_chapter.items():
        custom_ch_title = (specs[0].chapter_title or "").strip() if specs else ""
        ch_toc_label = custom_ch_title or chap_titles.get(chapter_id, chapter_id.upper())
        if chapter_id in anchors:
            # Keep master template chapter banner text synchronized with custom_canvas chapter_title
            anchor_p = anchors[chapter_id]
            if is_fmsp_douala:
                _convert_anchor_to_inline_chapter_heading(anchor_p, ch_toc_label)
                cursor = anchor_p
            else:
                has_txbx = bool(anchor_p._p.xpath(".//*[local-name()='txbxContent']"))
                if has_txbx:
                    if custom_ch_title:
                        _set_anchor_box_text(anchor_p, ch_toc_label.upper(), font_family=banner_font)
                    _set_paragraph_outline(anchor_p, 0, invisible_toc_label=ch_toc_label)
                else:
                    _set_paragraph_outline(anchor_p, 0)
                # Keep the framed grand chapter title alone on its own full page
                cursor = insert_page_break_after(anchor_p)
        else:
            if last_chapter_cursor is None:
                continue
            if is_fmsp_douala:
                ch_p = insert_after(
                    last_chapter_cursor,
                    ch_toc_label.upper(),
                    bold=True,
                    size_pt=fmt.body_font_size_pt + 2,
                    align_override=WD_ALIGN_PARAGRAPH.LEFT,
                )
                ch_p.paragraph_format.page_break_before = True
                ch_p.paragraph_format.space_after = Pt(10)
                ch_p.paragraph_format.keep_with_next = True
                _set_paragraph_outline(ch_p, 0)
                cursor = ch_p
            else:
                template_ch = anchors.get("chapitre_3") or anchors.get("chapitre_2") or anchors.get("chapitre_1")
                if template_ch is not None:
                    from copy import deepcopy

                    cloned_el = deepcopy(template_ch._p)
                    last_chapter_cursor._p.addnext(cloned_el)
                    ch_p = doc.paragraphs[0].__class__(cloned_el, last_chapter_cursor._parent)
                    ch_p.paragraph_format.page_break_before = True
                    _set_anchor_box_text(ch_p, ch_toc_label.upper(), font_family=banner_font)
                    _center_grand_chapter_box(ch_p, fmt)
                else:
                    ch_p = insert_after(
                        last_chapter_cursor,
                        ch_toc_label.upper(),
                        bold=True,
                        size_pt=16,
                        align_override=WD_ALIGN_PARAGRAPH.CENTER,
                    )
                    ch_p.paragraph_format.page_break_before = True
                _set_paragraph_outline(ch_p, 0, invisible_toc_label=ch_toc_label)
                cursor = insert_page_break_after(ch_p)
        for spec in specs:
            sec_state = project.sections.get(spec.id)
            skip_sec_h2 = bool(
                clean_heading_text(spec.title).strip().lower()
                and clean_heading_text(spec.title).strip().lower() == clean_heading_text(ch_toc_label).strip().lower()
            )
            if not skip_sec_h2:
                cursor = insert_after(
                    cursor,
                    spec.title,
                    bold=True,
                    size_pt=fmt.body_font_size_pt + 1,
                    align_override=WD_ALIGN_PARAGRAPH.LEFT,
                )
                _set_paragraph_outline(cursor, 1)
            _sec_html = sec_state.content_html if sec_state else ""
            _sec_md = sec_state.content_markdown if sec_state else ""
            _auth_budget_items: List = []
            _auth_budget_total = 0.0
            if spec.id == "chap3_budget":
                from app.services.budget_engine import (
                    resolve_authoritative_budget,
                    strip_markdown_budget_tables,
                )

                _auth_budget_items, _auth_budget_total = resolve_authoritative_budget(project)
                if _auth_budget_items:
                    _stripped_md = strip_markdown_budget_tables(_sec_md)
                    if _stripped_md != _sec_md:
                        _sec_md = _stripped_md
                        _sec_html = ""

            cursor, section_paras = insert_rich_content(
                cursor,
                _sec_html,
                _sec_md,
                skip_duplicate_headings=[spec.title, spec.chapter_title, ch_toc_label],
            )

            sec_anchor_tails: Dict[int, Any] = {}

            def _resolve_hint(hint: str, fallback_cursor):
                matched_sp = _match_paragraph_by_anchor_hint(section_paras, hint)
                if matched_sp is not None:
                    return sec_anchor_tails.get(id(matched_sp._p), matched_sp), False, matched_sp
                return fallback_cursor, True, None

            # Render custom section tables (manual or AI-suggested)
            cursor = render_custom_tables(sec_state, cursor, section_paras, anchor_tails=sec_anchor_tails)

            # Render structured tables belonging to this section ONLY when no custom table replaces it
            # and the user has not deleted/suppressed the section's structured table in Module 1.
            _has_custom_tbl = bool(
                sec_state
                and any(t.headers or t.rows for t in (getattr(sec_state, "custom_tables", None) or []))
            )
            _suppressed_structured = bool(
                sec_state and getattr(sec_state, "suppress_structured_table", False)
            )

            if spec.id == "chap1_variables" and project.variables and not _has_custom_tbl and not _suppressed_structured:
                var_rows = [
                    [v.name, v.role, v.definition or "—", v.measurement_scale or "—", v.collection_tool or "—"]
                    for v in project.variables
                ]
                var_headers = (
                    ["Variable", "Role", "Definition", "Scale", "Tool"]
                    if lang == "en"
                    else ["Variable", "Rôle", "Définition", "Échelle", "Outil"]
                )
                cursor = _insert_caption_with_seq(
                    doc,
                    cursor,
                    seq_label=labels["table_seq"],
                    num_val=table_counter,
                    separator=table_sep,
                    title_text=(
                        "Operational list of study variables"
                        if lang == "en"
                        else "Liste opérationnelle des variables d'étude"
                    ),
                    fmt=fmt,
                    size_pt=10,
                    bold=True,
                    align=WD_ALIGN_PARAGRAPH.CENTER,
                    keep_with_next_override=True,
                )
                cursor = _insert_table_after(
                    doc,
                    cursor,
                    var_headers,
                    var_rows,
                    fmt,
                    keep_with_caption_below=False,
                )
                table_counter += 1

            if spec.id == "chap2_etat_connaissances" and project.literature_synthesis and not _has_custom_tbl and not _suppressed_structured:
                syn_rows = [
                    [s.authors_country_year, s.study_design, s.population, s.main_results, s.limits or "—"]
                    for s in project.literature_synthesis
                ]
                syn_headers = (
                    ["Author(s), Country (Year)", "Design", "Population", "Main results", "Limitations"]
                    if lang == "en"
                    else ["Auteur(s), Pays (Année)", "Devis", "Population", "Résultats principaux", "Limites"]
                )
                cursor = _insert_caption_with_seq(
                    doc,
                    cursor,
                    seq_label=labels["table_seq"],
                    num_val=table_counter,
                    separator=table_sep,
                    title_text=(
                        "Summary of previous studies"
                        if lang == "en"
                        else "Synthèse des études antérieures"
                    ),
                    fmt=fmt,
                    size_pt=10,
                    bold=True,
                    align=WD_ALIGN_PARAGRAPH.CENTER,
                    keep_with_next_override=True,
                )
                cursor = _insert_table_after(
                    doc,
                    cursor,
                    syn_headers,
                    syn_rows,
                    fmt,
                    keep_with_caption_below=False,
                )
                table_counter += 1

            if spec.id == "chap3_chronogramme" and project.timeline_grid.rows and not _has_custom_tbl and not _suppressed_structured:
                periods = project.timeline_grid.periods
                headers = [labels["chrono_header_activity"] if lang == "en" else "Activité"] + periods
                gantt_rows: List[List[str]] = []
                colored: Dict[Tuple[int, int], str] = {}
                accent_hex = _resolve_accent_hex(fmt)
                gantt_fill = FMSB_GANTT_FILL if accent_hex == FMSB_BORDEAUX else accent_hex
                for ri, row in enumerate(project.timeline_grid.rows):
                    vals = [row.activity]
                    active_set = set(row.active_periods)
                    for pi, per in enumerate(periods, start=1):
                        if per in active_set:
                            vals.append("■")
                            colored[(ri, pi)] = gantt_fill
                        else:
                            vals.append("")
                    gantt_rows.append(vals)
                cursor = _insert_caption_with_seq(
                    doc,
                    cursor,
                    seq_label=labels["table_seq"],
                    num_val=table_counter,
                    separator=table_sep,
                    title_text="Activity timeline" if lang == "en" else "Chronogramme des activités",
                    fmt=fmt,
                    size_pt=10,
                    bold=True,
                    align=WD_ALIGN_PARAGRAPH.CENTER,
                    keep_with_next_override=True,
                )
                cursor = _insert_table_after(
                    doc,
                    cursor,
                    headers,
                    gantt_rows,
                    fmt,
                    colored_cells=colored,
                    compact=True,
                    keep_with_caption_below=False,
                )
                table_counter += 1

            if spec.id == "chap3_budget" and _auth_budget_items and not _suppressed_structured:
                budget_rows: List[List[str]] = []
                for b in _auth_budget_items:
                    line_total = b.total_fcfa if b.total_fcfa > 0 else b.quantity * b.unit_cost_fcfa
                    budget_rows.append(
                        [
                            b.designation,
                            f"{int(round(b.unit_cost_fcfa)):,}".replace(",", " "),
                            f"{b.quantity:g}",
                            f"{int(round(line_total)):,}".replace(",", " "),
                        ]
                    )
                budget_rows.append([labels["budget_total_label"], "", "", f"{int(round(_auth_budget_total)):,} FCFA".replace(",", " ")])
                budget_headers = (
                    ["Item", "Unit price (FCFA)", "Quantity", "Total price (FCFA)"]
                    if lang == "en"
                    else ["Désignation", "Prix unitaire (FCFA)", "Quantité", "Prix total (FCFA)"]
                )
                cursor = _insert_caption_with_seq(
                    doc,
                    cursor,
                    seq_label=labels["table_seq"],
                    num_val=table_counter,
                    separator=table_sep,
                    title_text="Estimated study budget" if lang == "en" else "Budget prévisionnel de l'étude",
                    fmt=fmt,
                    size_pt=10,
                    bold=True,
                    align=WD_ALIGN_PARAGRAPH.CENTER,
                    keep_with_next_override=True,
                )
                cursor = _insert_table_after(
                    doc,
                    cursor,
                    budget_headers,
                    budget_rows,
                    fmt,
                    colored_cells=None,
                    compact=True,
                    keep_with_caption_below=False,
                )
                table_counter += 1

            # Render centered approved figures (>= 12pt minimum legibility) + 9pt centered caption locked together
            for img in approved_images_by_section.get(spec.id, []):
                if not getattr(img, "local_path", None) or not Path(img.local_path).exists():
                    materialize_image_asset(project, img)
                target_c, advance_main, matched_img_sp = _resolve_hint(getattr(img, "anchor_hint", ""), cursor)
                c_img = target_c
                img_inserted = False
                if getattr(img, "local_path", None) and Path(img.local_path).exists():
                    try:
                        img_sz = compute_minimum_legible_figure_size_cm(
                            diagram=None,
                            image_path=Path(img.local_path),
                            rules=fmt,
                            min_font_pt=12.0,
                        )
                        target_w_cm = min(
                            float(img_sz["usable_width_cm"]),
                            max(6.5, float(img.width_cm or img_sz["width_cm"] or 10.5)),
                        )
                        # Clamp height to <= 8.5 cm so images stay compact and flow cleanly among text
                        from PIL import Image as _PILImage

                        with _PILImage.open(img.local_path) as _im:
                            pw, ph = _im.size
                        aspect = ph / max(pw, 1)
                        if target_w_cm * aspect > 8.5:
                            target_w_cm = round(max(6.0, 8.5 / aspect), 2)

                        p_img = insert_after(c_img, "", align_override=WD_ALIGN_PARAGRAPH.CENTER)
                        p_img.paragraph_format.space_before = Pt(8)
                        p_img.paragraph_format.space_after = Pt(3)
                        p_img.paragraph_format.keep_with_next = True
                        p_img.paragraph_format.keep_together = True
                        run_img = p_img.add_run()
                        try:
                            run_img.add_picture(str(img.local_path), width=Cm(target_w_cm))
                        except Exception:
                            # Fallback for JPEGs without JFIF/EXIF headers or WebP files rejected by python-docx
                            _png_buf = io.BytesIO()
                            with _PILImage.open(img.local_path) as _conv:
                                _conv.convert("RGB").save(_png_buf, format="PNG")
                            _png_buf.seek(0)
                            run_img.add_picture(_png_buf, width=Cm(target_w_cm))
                        c_img = p_img
                        img_inserted = True
                    except Exception:
                        img_inserted = False
                if not img_inserted and img.source_url and img.source_url.lower().endswith((".png", ".jpg", ".jpeg")):
                    try:
                        with httpx.Client(timeout=6.0) as client:
                            r = client.get(img.source_url)
                            if r.status_code == 200 and len(r.content) > 500:
                                usable_w = max(8.0, 21.0 - 2.0 * float(fmt.margin_cm or 2.5))
                                p_img = insert_after(c_img, "", align_override=WD_ALIGN_PARAGRAPH.CENTER)
                                p_img.paragraph_format.keep_with_next = True
                                p_img.paragraph_format.keep_together = True
                                run_img = p_img.add_run()
                                run_img.add_picture(io.BytesIO(r.content), width=Cm(min(usable_w, max(12.0, img.width_cm))))
                                c_img = p_img
                                img_inserted = True
                    except Exception:
                        img_inserted = False

                if not img_inserted:
                    img_placeholder = (
                        f"[{labels['figure_seq']} {figure_counter} placeholder: {img.title} — Source: {img.source_url or 'Local'}]"
                        if lang == "en"
                        else f"[Emplacement Figure {figure_counter} : {img.title} — Source : {img.source_url or 'Locale'}]"
                    )
                    c_img = insert_after(
                        c_img,
                        img_placeholder,
                        italic=True,
                        size_pt=10,
                        align_override=WD_ALIGN_PARAGRAPH.CENTER,
                    )
                    c_img.paragraph_format.keep_with_next = True

                clean_img_title = clean_caption_title(img.title, labels["figure_seq"]) or img.title
                raw_caption = (img.caption or "").strip()
                show_extra_caption = False
                if raw_caption:
                    norm_t = re.sub(r"[^a-z0-9à-ÿ]+", " ", clean_img_title.lower()).strip()
                    clean_cap = clean_caption_title(raw_caption, labels["figure_seq"]) or raw_caption
                    norm_c = re.sub(r"[^a-z0-9à-ÿ]+", " ", clean_cap.lower()).strip()
                    t_words = set(norm_t.split())
                    c_words = set(norm_c.split())
                    overlap = (len(t_words & c_words) / max(len(t_words | c_words), 1)) if (t_words or c_words) else 1.0
                    is_dup = (
                        not norm_c
                        or norm_c == norm_t
                        or norm_c.startswith(norm_t)
                        or norm_t.startswith(norm_c)
                        or overlap >= 0.70
                    )
                    if not is_dup:
                        show_extra_caption = True
                c_img = _insert_caption_with_seq(
                    doc,
                    c_img,
                    seq_label=labels["figure_seq"],
                    num_val=figure_counter,
                    separator=". ",
                    title_text=clean_img_title,
                    fmt=fmt,
                    size_pt=9,
                    bold=True,
                    italic=False,
                    align=WD_ALIGN_PARAGRAPH.CENTER,
                    keep_with_next_override=show_extra_caption,
                )
                if show_extra_caption:
                    c_img = insert_after(
                        c_img,
                        raw_caption,
                        italic=True,
                        size_pt=8,
                        align_override=WD_ALIGN_PARAGRAPH.CENTER,
                    )
                if matched_img_sp is not None:
                    sec_anchor_tails[id(matched_img_sp._p)] = c_img
                cursor = _advance_cursor_if_needed(cursor, c_img, force=advance_main)
                figure_counter += 1

            # Render structured vector diagrams (high-DPI PNG sized for >= 12pt minimum character legibility)
            cursor = render_custom_diagrams(sec_state, cursor, section_paras, anchor_tails=sec_anchor_tails)
        last_chapter_cursor = cursor

    # Vancouver References (grand title alone on its page for FMSB; inline heading for FMSP Douala)
    if "references" in anchors:
        ref_ch_label = custom_ch_titles.get("references") or chap_titles["references"]
        if is_fmsp_douala:
            _convert_anchor_to_inline_chapter_heading(anchors["references"], ref_ch_label)
            cursor = anchors["references"]
        else:
            _set_paragraph_outline(
                anchors["references"],
                0,
                invisible_toc_label=ref_ch_label,
            )
            cursor = insert_page_break_after(anchors["references"])
        has_iv_prefix = bool(re.search(r"\b(?:chapitre|chapter)\s+iv\b", ref_ch_label, re.IGNORECASE))
        ref_heading = (
            ("IV. Bibliography (Vancouver Style)" if has_iv_prefix else "Bibliography (Vancouver Style)")
            if lang == "en"
            else ("IV. Références bibliographiques (Système Vancouver)" if has_iv_prefix else "Références bibliographiques (Système Vancouver)")
        )
        cursor = insert_after(
            cursor,
            ref_heading,
            bold=True,
            size_pt=fmt.body_font_size_pt + 1,
            align_override=WD_ALIGN_PARAGRAPH.LEFT,
        )
        if has_iv_prefix:
            _set_paragraph_outline(cursor, 1)
        ref_sec = project.sections.get("references")
        ref_paras = []
        cited_refs = get_cited_references_in_order(project)
        if cited_refs:
            for idx, ref in enumerate(cited_refs, start=1):
                line = (
                    ref.vancouver_citation
                    or f"{', '.join(ref.authors)}. {ref.title}. {ref.journal}. {ref.year or ''}."
                )
                line = re.sub(r"^\s*(?:\[\d+\]|\d+\s*[.)\]])\s*", "", line).strip()
                p_ref = insert_after(
                    cursor,
                    f"{idx}. {line}",
                    align_override=WD_ALIGN_PARAGRAPH.JUSTIFY
                    if fmt.text_align == "justify"
                    else WD_ALIGN_PARAGRAPH.LEFT,
                )
                p_ref.paragraph_format.left_indent = Cm(0.85)
                p_ref.paragraph_format.first_line_indent = Cm(-0.85)
                p_ref.paragraph_format.space_before = Pt(0)
                p_ref.paragraph_format.space_after = Pt(4)
                p_ref.paragraph_format.keep_together = True
                cursor = p_ref
                ref_paras.append(cursor)
        elif ref_sec and (ref_sec.content_html.strip() or ref_sec.content_markdown.strip()):
            cursor, ref_paras = insert_rich_content(
                cursor,
                ref_sec.content_html,
                ref_sec.content_markdown,
                skip_duplicate_headings=[
                    "IV. Références bibliographiques (Système Vancouver)",
                    "IV. Bibliography (Vancouver Style)",
                    "Bibliographie (Système Vancouver)",
                    "Bibliography (Vancouver Style)",
                    "REFERENCES",
                    "Références",
                    "References",
                ],
            )
        elif not (ref_sec and getattr(ref_sec, "custom_tables", None)):
            empty_ref_msg = (
                "No bibliographic references recorded."
                if lang == "en"
                else "Aucune référence bibliographique enregistrée."
            )
            insert_after(cursor, empty_ref_msg, italic=True, align_override=WD_ALIGN_PARAGRAPH.LEFT)
        cursor = render_custom_tables(ref_sec, cursor, ref_paras)

    # FMSB Annexes Pack (grand title alone on its page for FMSB; inline heading for FMSP Douala)
    if "annexes" in anchors:
        ann_ch_label = custom_ch_titles.get("annexes") or chap_titles["annexes"]
        if is_fmsp_douala:
            _convert_anchor_to_inline_chapter_heading(anchors["annexes"], ann_ch_label)
            cursor = anchors["annexes"]
        else:
            _set_paragraph_outline(
                anchors["annexes"],
                0,
                invisible_toc_label=ann_ch_label,
            )
            cursor = insert_page_break_after(anchors["annexes"])
        ann_sec = project.sections.get("annexes")
        annexes = build_annexes_pack(project)
        left_prefixes = (
            "à monsieur",
            "to the",
            "objet :",
            "objet:",
            "subject:",
            "subject :",
            "pièces jointes",
            "pièce jointe",
            "attachments:",
            "attachments :",
            "fait à",
            "done at",
            "signature",
            "nom :",
            "noms :",
            "name:",
            "names:",
            "téléphone",
            "tél.",
            "phone",
            "email",
            "e-mail",
            "investigateur",
            "investigator",
            "directeur",
            "supervisor",
            "1.",
            "2.",
            "3.",
            "4.",
            "5.",
            "6.",
            "7.",
            "8.",
            "9.",
            "•",
            "- ",
            "☐",
            "☑",
        )
        inline_md_re = re.compile(r"(\*\*[^*\n]+\*\*|__[^_\n]+__|(?<!\*)\*[^*\n]+?\*(?!\*))")
        pipe_sep_re = re.compile(r"^\s*\|[\s:\-|]+\|\s*$")

        def _render_annex_rich_line(anchor_c, raw_line: str):
            norm_line = re.sub(r"^\s*(?:[-*•]\s*)?\[\s*\]\s*", "☐ ", raw_line.strip())
            norm_line = re.sub(r"^\s*(?:[-*•]\s*)?\[[xX]\]\s*", "☑ ", norm_line)
            if not norm_line.startswith(("☐", "☑")) and re.match(r"^[-*]\s+", norm_line):
                norm_line = "• " + re.sub(r"^[-*]\s+", "", norm_line)

            plain_for_align = re.sub(r"\*\*|__|(?<!\*)\*(?!\*)", "", norm_line).strip()
            lower_s = plain_for_align.lower()
            is_short_or_form = (
                fmt.text_align != "justify"
                or len(plain_for_align) < 75
                or "..." in plain_for_align
                or "___" in plain_for_align
                or plain_for_align.startswith(("☐", "☑", "•"))
                or lower_s.startswith(left_prefixes)
            )
            align = WD_ALIGN_PARAGRAPH.LEFT if is_short_or_form else WD_ALIGN_PARAGRAPH.JUSTIFY

            new_p = OxmlElement("w:p")
            anchor_c._p.addnext(new_p)
            p_obj = doc.paragraphs[0].__class__(new_p, anchor_c._parent)
            _apply_paragraph_rules(p_obj, fmt, align_override=align)
            p_obj.paragraph_format.space_after = Pt(4)

            tokens = inline_md_re.split(norm_line)
            for tok in tokens:
                if not tok:
                    continue
                is_b = False
                is_it = False
                seg = tok
                if (tok.startswith("**") and tok.endswith("**") and len(tok) > 4) or (
                    tok.startswith("__") and tok.endswith("__") and len(tok) > 4
                ):
                    is_b = True
                    seg = tok[2:-2]
                elif tok.startswith("*") and tok.endswith("*") and len(tok) > 2:
                    is_it = True
                    seg = tok[1:-1]
                else:
                    seg = seg.replace("**", "").replace("__", "")
                if "$" in seg:
                    for seg_kind, seg_val in split_math_segments(seg):
                        out_val = latex_to_plain_math(seg_val) if seg_kind != "text" else seg_val
                        r = p_obj.add_run(out_val)
                        _apply_run_font(r, fmt, bold=is_b, italic=(is_it or seg_kind != "text"))
                else:
                    r = p_obj.add_run(seg)
                    _apply_run_font(r, fmt, bold=is_b, italic=is_it)
            return p_obj

        for idx_ann, ann in enumerate(annexes):
            cursor = insert_after(cursor, ann["title"], bold=True, size_pt=13, align_override=WD_ALIGN_PARAGRAPH.LEFT)
            if idx_ann > 0:
                cursor.paragraph_format.page_break_before = True
            cursor.paragraph_format.keep_with_next = True
            cursor.paragraph_format.keep_together = True
            _set_paragraph_outline(cursor, 1)
            if ann.get("kind") == "data_collection":
                cursor = _render_crf_form_in_docx(doc, cursor, ann, fmt, lang=lang)
            elif ann.get("kind") == "request_letter":
                cursor = _render_administrative_letter_in_docx(doc, cursor, ann, fmt, lang=lang)
            elif ann.get("kind") == "ethics_form":
                cursor = _render_structured_form_in_docx(doc, cursor, ann, fmt, lang=lang)
            else:
                flat_lines: List[str] = []
                for p_txt in ann["paragraphs"]:
                    for sub_ln in str(p_txt or "").splitlines():
                        st_ln = sub_ln.strip()
                        if st_ln:
                            flat_lines.append(st_ln)
                li = 0
                ann_title_low = str(ann.get("title") or "").strip().lower()
                while li < len(flat_lines):
                    cur_ln = flat_lines[li]
                    if cur_ln in ("---", "***", "___"):
                        li += 1
                        continue
                    if (
                        cur_ln.startswith("|")
                        and cur_ln.endswith("|")
                        and li + 1 < len(flat_lines)
                        and pipe_sep_re.match(flat_lines[li + 1])
                    ):
                        headers = _parse_pipe_row(cur_ln)
                        li += 2
                        tbl_rows: List[List[str]] = []
                        while li < len(flat_lines) and flat_lines[li].startswith("|") and flat_lines[li].endswith("|"):
                            tbl_rows.append(_parse_pipe_row(flat_lines[li]))
                            li += 1
                        cursor = _insert_table_after(doc, cursor, headers, tbl_rows, fmt)
                        continue
                    m_hd = re.match(r"^(#{1,6})\s+(.+)$", cur_ln)
                    if m_hd:
                        h_txt = _strip_md_inline(m_hd.group(2))
                        if h_txt and h_txt.lower() != ann_title_low:
                            cursor = insert_after(
                                cursor,
                                h_txt,
                                bold=True,
                                size_pt=fmt.body_font_size_pt,
                                align_override=WD_ALIGN_PARAGRAPH.LEFT,
                            )
                            cursor.paragraph_format.keep_with_next = True
                        li += 1
                        continue
                    cursor = _render_annex_rich_line(cursor, cur_ln)
                    li += 1
        cursor = render_custom_tables(ann_sec, cursor)
        cursor = render_custom_diagrams(ann_sec, cursor)

    _configure_fmsb_pagination(
        doc,
        anchors.get("chapitre_1") or anchors.get("introduction"),
        fmt,
        project=project,
    )
    _enforce_no_orphan_headings(doc)
    apply_human_author_metadata_docx(doc, project)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(output_path))
    return output_path


def _enforce_no_orphan_headings(doc: Document) -> int:
    """Guarantee that every heading/subheading (excluding full-page boxed chapter dividers)
    stays on the same page as the start of its accompanying text via keep_with_next + keep_together.
    Also removes empty spacer paragraphs trapped directly between a heading and its text.
    """
    heading_pat = re.compile(
        r"^(?:"
        r"[IVXLCDM]{1,4}\.\d+(?:\.\d+)*\.?\s+\S"
        r"|\d+(?:\.\d+){1,3}\.?\s+\S"
        r"|[a-z]\)\s+\S"
        r"|[A-Z]\.\s+\S"
        r"|ANNEXE\s+\d"
        r"|ANNEX\s+\d"
        r"|Objectif\s+(?:général|spécifique)"
        r"|(?:General|Specific)\s+objective"
        r"|IV\.\s+(?:Références|References)"
        r")",
        re.IGNORECASE,
    )
    caption_pat = re.compile(r"^(?:Figure|Tableau|Table)\s+\d", re.IGNORECASE)

    def _is_boxed_or_pagebreak(el) -> bool:
        if el is None:
            return False
        if el.xpath(".//*[local-name()='txbxContent']"):
            return True
        if el.xpath(".//*[local-name()='br' and @*[local-name()='type']='page']"):
            return True
        return False

    body_started = False
    enforced = 0
    for p in list(doc.paragraphs):
        txt = (p.text or "").strip()
        if not body_started:
            if re.match(r"^(?:CHAPITRE\s+I\b|CHAPTER\s+I\b|I\.1\.|INTRODUCTION\b)", txt, re.IGNORECASE):
                body_started = True
            else:
                continue
        if not txt or len(txt) > 180 or caption_pat.match(txt):
            continue
        # Exclude full-page boxed chapter dividers (grand_title_frame) and paragraphs followed by explicit page break
        if _is_boxed_or_pagebreak(p._p):
            continue
        nxt = p._p.getnext()
        if nxt is not None and nxt.xpath(".//*[local-name()='br' and @*[local-name()='type']='page']"):
            continue
        # Exclude TOC / Table of Figures entries
        style_name = (p.style.name or "").lower() if p.style else ""
        if "toc" in style_name or "table of figures" in style_name:
            continue
        # Exclude bullet items and signature/date lines
        if txt.startswith(("•", "–", "-", "Fait à", "Yaoundé, le")):
            continue

        has_outline = bool(p._p.xpath(".//*[local-name()='outlineLvl']"))
        non_empty_runs = [r for r in p.runs if (r.text or "").strip()]
        is_all_bold = bool(non_empty_runs) and all(bool(r.bold) for r in non_empty_runs)
        is_heading = (
            has_outline
            or bool(heading_pat.match(txt))
            or (is_all_bold and len(txt) <= 130 and not txt.endswith((".", "?", "!", ";")))
        )
        if not is_heading:
            continue

        p.paragraph_format.keep_with_next = True
        p.paragraph_format.keep_together = True
        enforced += 1

        # Remove an empty non-pagebreak spacer paragraph directly following a heading so keep_with_next
        # binds the heading straight to the first body paragraph / table.
        nxt = p._p.getnext()
        if (
            nxt is not None
            and nxt.tag.endswith("}p")
            and not "".join(nxt.xpath(".//*[local-name()='t']/text()")).strip()
            and not nxt.xpath(".//*[local-name()='blip']")
            and not nxt.xpath(".//*[local-name()='sectPr']")
            and not _is_boxed_or_pagebreak(nxt)
        ):
            parent = nxt.getparent()
            if parent is not None:
                parent.remove(nxt)
    return enforced
