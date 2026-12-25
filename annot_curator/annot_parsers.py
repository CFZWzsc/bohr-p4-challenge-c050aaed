"""Multi-carrier annotation & metadata extractors with Gate-C guarded optional readers."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import re
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import asdict, dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

from .corpus_vault import CorpusFileRecord, TEXT_READ_CAP_BYTES

# Gate-C: ALL optional non-stdlib imports guarded inside try ... except ImportError
try:
    import fitz  # type: ignore[import-not-found]
except ImportError:
    fitz = None  # type: ignore[assignment]

try:
    import pypdf  # type: ignore[import-not-found]
except ImportError:
    pypdf = None  # type: ignore[assignment]

try:
    import yaml  # type: ignore[import-not-found]
except ImportError:
    yaml = None  # type: ignore[assignment]

DOCX_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}

PDF_SUBTYPE_MAP: dict[str, str] = {
    "highlight": "highlight",
    "underline": "underline",
    "strikeout": "strikeout",
    "squiggly": "squiggly",
    "text": "margin_note",
    "freetext": "freetext",
    "ink": "handwritten_ink",
    "square": "region_box",
    "circle": "region_box",
    "stamp": "stamp",
}

MD_HIGHLIGHT_RE = re.compile(r"==([^=\n]{2,500})==|<mark>(.{2,500}?)</mark>", re.I)
MD_MARGIN_RE = re.compile(
    r"(?:【\s*(?:批注|注|评论|疑点)\s*[：:]\s*([^】\n]{1,500})】|"
    r"\[\s*(?:批注|NOTE|MARGIN|COMMENT|DOUBT)\s*[：:]\s*([^\]\n]{1,500})\])",
    re.I,
)
MD_QUOTE_RE = re.compile(r"^\s*>\s+(.{3,})$")
BIB_ENTRY_RE = re.compile(r"@(\w+)\s*\{\s*([^,\s]+)\s*,(.*?)\n\}", re.S)
BIB_FIELD_RE = re.compile(r"(\w+)\s*=\s*(?:\{([^{}]*)\}|\"([^\"]*)\"|(\d+))")
DOI_INLINE_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b")
YEAR_RE = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\b")
JSON_LIST_KEYS = ("annotations", "highlights", "notes", "items", "comments", "records", "marks", "data")


@dataclass
class AnnotationRecord:
    annotation_id: str
    source_file: str
    doc_id: str
    source_sha8: str
    carrier: str
    extractor: str
    annot_type: str  # highlight | underline | strikeout | squiggly | margin_note | freetext | handwritten_ink | quote | unknown
    page: int | None
    locator: str | None
    bbox: list[float] | None
    color_raw: Any
    color_label: str | None
    quote: str | None
    note: str | None
    author: str | None = None
    section_heading: str | None = None
    work_id: str | None = None
    version_continuity: str = "standalone"
    extra_tags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _rgb_to_label(color: Any) -> str | None:
    if isinstance(color, str) and color.strip():
        return color.strip()
    if isinstance(color, (list, tuple)) and len(color) >= 3:
        try:
            r, g, b = float(color[0]), float(color[1]), float(color[2])
            if max(r, g, b) > 1.0:
                r, g, b = r / 255.0, g / 255.0, b / 255.0
            if r > 0.75 and g > 0.70 and b < 0.45:
                return "yellow"
            if r > 0.75 and g < 0.40 and b < 0.40:
                return "red"
            if g > 0.65 and r < 0.45 and b < 0.55:
                return "green"
            if b > 0.65 and r < 0.45:
                return "blue"
            if r > 0.70 and g > 0.40 and b < 0.25:
                return "orange"
            return f"rgb({r:.2f},{g:.2f},{b:.2f})"
        except (TypeError, ValueError):
            return None
    return None


def _clean_text_fragment(value: Any) -> str | None:
    if value is None:
        return None
    text = str(value).strip()
    return text if text else None


class _WebClippingParser(HTMLParser):
    """Pure-stdlib HTML web clipping extractor preserving <mark>, <blockquote>, <aside> anchors."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: str = ""
        self.meta_tags: dict[str, str] = {}
        self.plain_chunks: list[str] = []
        self.captures: list[dict[str, Any]] = []
        self._stack: list[tuple[str, dict[str, str], list[str]]] = []
        self._in_title = False
        self._in_skip = False
        self._block_idx = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if t in {"script", "style"}:
            self._in_skip = True
            return
        if t == "title":
            self._in_title = True
            return
        if t == "meta":
            name = (attr_map.get("name") or attr_map.get("property") or "").strip().lower()
            content = attr_map.get("content", "").strip()
            if name and content:
                self.meta_tags[name] = content
            return
        if t in {"p", "div", "li", "h1", "h2", "h3", "blockquote", "aside"}:
            self._block_idx += 1
        if t in {"mark", "blockquote", "aside", "ins", "del"}:
            self._stack.append((t, attr_map, []))

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in {"script", "style"}:
            self._in_skip = False
            return
        if t == "title":
            self._in_title = False
            return
        if self._stack and self._stack[-1][0] == t:
            cap_tag, attrs, buf = self._stack.pop()
            text = re.sub(r"\s+", " ", "".join(buf)).strip()
            if text:
                self.captures.append(
                    {
                        "tag": cap_tag,
                        "text": text,
                        "block_idx": max(self._block_idx, 1),
                        "color": attrs.get("data-color") or attrs.get("class") or None,
                        "note": attrs.get("data-note") or attrs.get("title") or None,
                    }
                )

    def handle_data(self, data: str) -> None:
        if self._in_skip:
            return
        if self._in_title:
            self.title += data
            return
        stripped = data.strip()
        if stripped:
            self.plain_chunks.append(stripped)
        for _, _, buf in self._stack:
            buf.append(data)


def _dual_column_ordered_words(words: list[tuple[Any, ...]], page_width: float) -> tuple[list[tuple[Any, ...]], bool]:
    """Detect clean two-column layout around horizontal page midpoint and order words column-by-column."""
    if len(words) < 12 or page_width <= 0:
        return sorted(words, key=lambda w: (round(float(w[1]), 1), float(w[0]))), False

    mid = page_width * 0.5
    left_only = [w for w in words if float(w[2]) < mid * 0.97]
    right_only = [w for w in words if float(w[0]) > mid * 1.03]
    straddling = [w for w in words if float(w[0]) <= mid * 0.97 and float(w[2]) >= mid * 1.03]

    is_two_col = len(left_only) >= 5 and len(right_only) >= 5 and len(straddling) <= max(2, int(len(words) * 0.10))
    if not is_two_col:
        return sorted(words, key=lambda w: (round(float(w[1]), 1), float(w[0]))), False

    left_sorted = sorted(left_only, key=lambda w: (round(float(w[1]), 1), float(w[0])))
    right_sorted = sorted(right_only, key=lambda w: (round(float(w[1]), 1), float(w[0])))
    center_sorted = sorted(straddling, key=lambda w: (round(float(w[1]), 1), float(w[0])))
    return center_sorted + left_sorted + right_sorted, True


def _words_overlapping_rect(
    words: list[tuple[Any, ...]],
    rect: tuple[float, float, float, float],
    page_width: float,
    two_col: bool,
) -> str | None:
    rx0, ry0, rx1, ry1 = rect
    mid = page_width * 0.5 if page_width > 0 else 0.0
    annot_in_left = two_col and rx1 <= mid * 1.02
    annot_in_right = two_col and rx0 >= mid * 0.98

    matched: list[tuple[Any, ...]] = []
    for w in words:
        wx0, wy0, wx1, wy1 = float(w[0]), float(w[1]), float(w[2]), float(w[3])
        if annot_in_left and wx0 > mid * 1.02:
            continue
        if annot_in_right and wx1 < mid * 0.98:
            continue
        ov_x = min(rx1, wx1) - max(rx0, wx0)
        ov_y = min(ry1, wy1) - max(ry0, wy0)
        w_h = max(wy1 - wy0, 0.5)
        w_w = max(wx1 - wx0, 0.5)
        if ov_x > min(2.0, w_w * 0.25) and ov_y > min(2.0, w_h * 0.30):
            matched.append(w)

    if not matched:
        return None
    matched.sort(key=lambda w: (round(float(w[1]) / 4.0), float(w[0])))
    joined = " ".join(str(w[4]) for w in matched).strip()
    return joined or None


class CarrierDispatchParser:
    """Dispatches extraction by carrier while collecting full text pool, metadata, and unresolved items."""

    def __init__(self, input_dir: Path) -> None:
        self.input_dir = input_dir.resolve()
        self.annotations: list[AnnotationRecord] = []
        self.unresolved: list[dict[str, Any]] = []
        self.document_texts: dict[str, str] = {}
        self.document_lines: dict[str, list[str]] = {}
        self.bib_entries: list[dict[str, Any]] = []
        self.sidecar_directives: list[dict[str, Any]] = []
        self.uncertainties: list[dict[str, Any]] = []
        self._annot_seq = 0

    def _next_id(self) -> str:
        self._annot_seq += 1
        return f"A{self._annot_seq:04d}"

    def extract_all(self, records: list[CorpusFileRecord]) -> None:
        dispatch = {
            "pdf": self._parse_pdf,
            "docx": self._parse_docx,
            "markdown": self._parse_markdown_or_text,
            "text": self._parse_markdown_or_text,
            "html": self._parse_html,
            "json": self._parse_json,
            "jsonl": self._parse_jsonl,
            "bibtex": self._parse_bibtex,
            "csv": self._parse_tabular,
            "tsv": self._parse_tabular,
            "yaml": self._parse_yaml_or_text,
        }
        for rec in records:
            if not rec.readable or rec.health != "healthy":
                continue
            fpath = self.input_dir / rec.source_rel
            before = len(self.annotations)
            handler = dispatch.get(rec.carrier)
            if handler is not None:
                handler(rec, fpath)
            else:
                self._extract_filename_metadata(rec)
            rec.annotation_count = len(self.annotations) - before

    def _extract_filename_metadata(self, rec: CorpusFileRecord) -> None:
        if "year" not in rec.metadata_fields:
            m_yr = YEAR_RE.search(rec.filename)
            if m_yr:
                rec.metadata_fields["year"] = {"value": int(m_yr.group(1)), "source": "filename", "confidence": "low"}
                self.uncertainties.append(
                    {
                        "kind": "low_confidence_filename_metadata",
                        "item": rec.source_rel,
                        "detail": f"年份 {m_yr.group(1)} 仅来自文件名线索，未在正文或 sidecar 核实。",
                        "resolution": "标注 confidence=low，交人工复核确认。",
                    }
                )

    def _extract_header_metadata(self, rec: CorpusFileRecord, text: str) -> None:
        head = text[:8192]
        m_doi = DOI_INLINE_RE.search(head)
        if m_doi and "doi" not in rec.metadata_fields:
            rec.metadata_fields["doi"] = {"value": m_doi.group(0), "source": "content", "confidence": "medium"}
        for ln in head.splitlines()[:20]:
            s = ln.strip()
            if s.startswith("# ") and "title" not in rec.metadata_fields:
                rec.metadata_fields["title"] = {"value": s[2:].strip(), "source": "content", "confidence": "medium"}
                break
        if "year" not in rec.metadata_fields:
            m_yr = YEAR_RE.search(head[:1200])
            if m_yr:
                rec.metadata_fields["year"] = {"value": int(m_yr.group(1)), "source": "content", "confidence": "medium"}
        self._extract_filename_metadata(rec)

    def _parse_pdf(self, rec: CorpusFileRecord, fpath: Path) -> None:
        if fitz is not None:
            self._parse_pdf_pymupdf(rec, fpath)
            return
        if pypdf is not None:
            self._parse_pdf_pypdf(rec, fpath)
            return
        self._parse_pdf_stdlib_fallback(rec, fpath)

    def _parse_pdf_pymupdf(self, rec: CorpusFileRecord, fpath: Path) -> None:
        stderr_sink = io.StringIO()
        try:
            if hasattr(fitz, "TOOLS") and hasattr(fitz.TOOLS, "mupdf_display_errors"):
                fitz.TOOLS.mupdf_display_errors(False)
            with contextlib.redirect_stderr(stderr_sink):
                doc = fitz.open(str(fpath))
        except Exception as exc:  # noqa: BLE001
            rec.health = "corrupt_pdf"
            rec.vault_bucket = "quarantine_unreadable"
            rec.version_role = "quarantine"
            rec.quarantine_reason = f"PyMuPDF 无法打开 PDF（{type(exc).__name__}）。"
            rec.recovery_action = "保留原始字节副本，核验 PDF 交叉引用表并重新获取完整文件。"
            return

        try:
            if getattr(doc, "needs_pass", False):
                rec.health = "encrypted_pdf"
                rec.vault_bucket = "quarantine_unreadable"
                rec.version_role = "quarantine"
                rec.quarantine_reason = "PDF 受密码保护，需要口令解密。"
                rec.recovery_action = "获取授权无密码版本后重新抽取批注。"
                return

            full_pages: list[str] = []
            annot_hits = 0
            any_two_col = False
            for pno in range(len(doc)):
                page = doc[pno]
                page_num = pno + 1
                raw_words = page.get_text("words") or []
                ordered_words, is_two_col = _dual_column_ordered_words(raw_words, float(page.rect.width))
                if is_two_col:
                    any_two_col = True
                page_txt = " ".join(str(w[4]) for w in ordered_words) if ordered_words else (page.get_text("text") or "").strip()
                if page_txt:
                    full_pages.append(page_txt)

                annots = list(page.annots() or [])
                for annot in annots:
                    annot_hits += 1
                    info = annot.info or {}
                    subtype_raw = str(annot.type[1] if isinstance(annot.type, (list, tuple)) and len(annot.type) > 1 else "").strip()
                    mapped_type = PDF_SUBTYPE_MAP.get(subtype_raw.lower(), "unknown")
                    r = annot.rect
                    bbox = [round(float(r.x0), 2), round(float(r.y0), 2), round(float(r.x1), 2), round(float(r.y1), 2)]
                    locator = f"page:{page_num};rect:{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}"
                    colors = annot.colors or {}
                    raw_col = colors.get("stroke") or colors.get("fill") or None
                    col_label = _rgb_to_label(raw_col)
                    note_txt = _clean_text_fragment(info.get("content"))
                    author_txt = _clean_text_fragment(info.get("title"))

                    quote_txt: str | None = None
                    if mapped_type != "handwritten_ink":
                        quads = getattr(annot, "vertices", None) or []
                        if quads and len(quads) >= 4:
                            seg_texts: list[str] = []
                            for qi in range(0, len(quads) - 3, 4):
                                xs = [float(pt[0]) for pt in quads[qi : qi + 4]]
                                ys = [float(pt[1]) for pt in quads[qi : qi + 4]]
                                seg = _words_overlapping_rect(
                                    ordered_words, (min(xs), min(ys), max(xs), max(ys)), float(page.rect.width), is_two_col
                                )
                                if seg:
                                    seg_texts.append(seg)
                            quote_txt = " ".join(seg_texts).strip() or None
                        if quote_txt is None:
                            quote_txt = _words_overlapping_rect(
                                ordered_words, (bbox[0], bbox[1], bbox[2], bbox[3]), float(page.rect.width), is_two_col
                            )

                    if quote_txt is None:
                        kind_u = "handwritten_ink_no_ocr" if mapped_type == "handwritten_ink" else "annotation_without_text_layer"
                        self.unresolved.append(
                            {
                                "kind": kind_u,
                                "source_file": rec.source_rel,
                                "page": page_num,
                                "locator": locator,
                                "detail": "批注几何框内无重叠文本层或为手写墨迹，按规则保留 quote=null 不做 OCR 猜测。",
                            }
                        )

                    if quote_txt is None and note_txt is None:
                        # Still record geometric presence for handwritten/highlight marks without fabricating text
                        pass
                    self.annotations.append(
                        AnnotationRecord(
                            annotation_id=self._next_id(),
                            source_file=rec.source_rel,
                            doc_id=rec.doc_id,
                            source_sha8=rec.sha8,
                            carrier="pdf",
                            extractor="pymupdf_annots_dualcol" if is_two_col else "pymupdf_annots",
                            annot_type=mapped_type,
                            page=page_num,
                            locator=locator,
                            bbox=bbox,
                            color_raw=list(raw_col) if isinstance(raw_col, (list, tuple)) else raw_col,
                            color_label=col_label,
                            quote=quote_txt,
                            note=note_txt,
                            author=author_txt,
                        )
                    )

            joined_text = "\n".join(full_pages).strip()
            rec.extracted_text_chars = len(joined_text)
            self.document_texts[rec.source_rel] = joined_text
            self.document_lines[rec.source_rel] = joined_text.splitlines()
            if joined_text:
                self._extract_header_metadata(rec, joined_text)
            if any_two_col:
                rec.metadata_fields["layout"] = {"value": "two_column_detected", "source": "content", "confidence": "high"}

            if len(joined_text) < 20 and annot_hits == 0:
                rec.health = "scanned_no_text_layer"
                rec.vault_bucket = "quarantine_unreadable"
                rec.version_role = "quarantine"
                rec.quarantine_reason = "PDF 缺少可检索文本层且无原生批注对象，疑似纯扫描件。"
                rec.recovery_action = "保留原始扫描 PDF 副本，需先使用带词框坐标的离线 OCR 生成文本层后再抽取，禁止臆造内容。"
                self.unresolved.append(
                    {
                        "kind": "scanned_pdf_no_text_layer",
                        "source_file": rec.source_rel,
                        "page": None,
                        "locator": None,
                        "detail": "整份 PDF 无可提取文本层亦无注释字典。",
                    }
                )
            elif annot_hits == 0:
                self.unresolved.append(
                    {
                        "kind": "pdf_without_annotation_objects",
                        "source_file": rec.source_rel,
                        "page": None,
                        "locator": None,
                        "detail": "PDF 正文可读，但未包含 /Annots 原生批注对象，不虚构批注。",
                    }
                )
        finally:
            doc.close()

    def _parse_pdf_pypdf(self, rec: CorpusFileRecord, fpath: Path) -> None:
        stderr_sink = io.StringIO()
        try:
            with contextlib.redirect_stderr(stderr_sink):
                reader = pypdf.PdfReader(str(fpath))
        except Exception as exc:  # noqa: BLE001
            rec.health = "corrupt_pdf"
            rec.vault_bucket = "quarantine_unreadable"
            rec.version_role = "quarantine"
            rec.quarantine_reason = f"pypdf 无法解析 PDF（{type(exc).__name__}）。"
            rec.recovery_action = "保留损坏副本并重新获取有效 PDF。"
            return

        if getattr(reader, "is_encrypted", False):
            rec.health = "encrypted_pdf"
            rec.vault_bucket = "quarantine_unreadable"
            rec.version_role = "quarantine"
            rec.quarantine_reason = "PDF 已加密，无法离线解密。"
            rec.recovery_action = "获取未加密 PDF 原件后重跑。"
            return

        full_pages: list[str] = []
        annot_hits = 0
        for idx, page in enumerate(reader.pages, start=1):
            txt = (page.extract_text() or "").strip()
            if txt:
                full_pages.append(txt)
            annots = page.get("/Annots") or []
            for ref in annots:
                try:
                    obj = ref.get_object()
                except Exception:  # noqa: BLE001
                    continue
                annot_hits += 1
                sub = str(obj.get("/Subtype", "")).lstrip("/")
                mapped = PDF_SUBTYPE_MAP.get(sub.lower(), "unknown")
                rect_raw = obj.get("/Rect")
                bbox = [round(float(v), 2) for v in rect_raw[:4]] if rect_raw and len(rect_raw) >= 4 else None
                loc = f"page:{idx};rect:{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}" if bbox else f"page:{idx}"
                col_raw = obj.get("/C")
                col_list = [round(float(v), 3) for v in col_raw] if col_raw else None
                note_txt = _clean_text_fragment(obj.get("/Contents"))
                author_txt = _clean_text_fragment(obj.get("/T"))
                self.unresolved.append(
                    {
                        "kind": "pypdf_no_word_bbox",
                        "source_file": rec.source_rel,
                        "page": idx,
                        "locator": loc,
                        "detail": "当前回退至 pypdf 后端，缺少词级几何坐标，按证据规则保留 quote=null。",
                    }
                )
                self.annotations.append(
                    AnnotationRecord(
                        annotation_id=self._next_id(),
                        source_file=rec.source_rel,
                        doc_id=rec.doc_id,
                        source_sha8=rec.sha8,
                        carrier="pdf",
                        extractor="pypdf_annots",
                        annot_type=mapped,
                        page=idx,
                        locator=loc,
                        bbox=bbox,
                        color_raw=col_list,
                        color_label=_rgb_to_label(col_list),
                        quote=None,
                        note=note_txt,
                        author=author_txt,
                    )
                )

        joined = "\n".join(full_pages).strip()
        rec.extracted_text_chars = len(joined)
        self.document_texts[rec.source_rel] = joined
        self.document_lines[rec.source_rel] = joined.splitlines()
        if joined:
            self._extract_header_metadata(rec, joined)
        if len(joined) < 20 and annot_hits == 0:
            rec.health = "scanned_no_text_layer"
            rec.vault_bucket = "quarantine_unreadable"
            rec.version_role = "quarantine"
            rec.quarantine_reason = "PDF 无文本层且无注释对象。"
            rec.recovery_action = "保留原件并待授权 OCR 文本层补全。"

    def _parse_pdf_stdlib_fallback(self, rec: CorpusFileRecord, fpath: Path) -> None:
        raw = fpath.read_bytes()
        chunks: list[bytes] = [raw]
        for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw, re.S):
            try:
                chunks.append(zlib.decompress(m.group(1)))
            except Exception:  # noqa: BLE001
                continue
        blob = b"\n".join(chunks).decode("latin-1", errors="ignore")
        annot_pat = re.compile(
            r"<<[^>]*?/Subtype\s*/(Highlight|Underline|StrikeOut|Squiggly|Text|FreeText|Ink|Square)\b(.*?)>>",
            re.S | re.I,
        )
        hits = 0
        for m in annot_pat.finditer(blob):
            hits += 1
            sub = m.group(1).lower()
            body = m.group(2)
            rm = re.search(r"/Rect\s*\[\s*([-\d.\s]+)\]", body)
            bbox: list[float] | None = None
            if rm:
                nums = [float(x) for x in rm.group(1).split()[:4]]
                if len(nums) == 4:
                    bbox = [round(v, 2) for v in nums]
            cm = re.search(r"/Contents\s*\(([^)]{1,600})\)", body)
            note_txt = _clean_text_fragment(cm.group(1)) if cm else None
            self.annotations.append(
                AnnotationRecord(
                    annotation_id=self._next_id(),
                    source_file=rec.source_rel,
                    doc_id=rec.doc_id,
                    source_sha8=rec.sha8,
                    carrier="pdf",
                    extractor="stdlib_pdf_dict_scan",
                    annot_type=PDF_SUBTYPE_MAP.get(sub, "unknown"),
                    page=None,
                    locator=f"rect:{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}" if bbox else None,
                    bbox=bbox,
                    color_raw=None,
                    color_label=None,
                    quote=None,
                    note=note_txt,
                )
            )
            self.unresolved.append(
                {
                    "kind": "stdlib_pdf_page_unmapped",
                    "source_file": rec.source_rel,
                    "page": None,
                    "locator": f"rect:{bbox}" if bbox else None,
                    "detail": "纯标准库扫描未挂载页树对象，按规则保留 page=null 与 quote=null。",
                }
            )
        if hits == 0:
            self.unresolved.append(
                {
                    "kind": "pdf_without_annotation_objects",
                    "source_file": rec.source_rel,
                    "page": None,
                    "locator": None,
                    "detail": "纯标准库未检出 PDF 注释对象。",
                }
            )

    def _parse_docx(self, rec: CorpusFileRecord, fpath: Path) -> None:
        try:
            with zipfile.ZipFile(fpath, "r") as zf:
                doc_xml = zf.read("word/document.xml")
                comments_xml = zf.read("word/comments.xml") if "word/comments.xml" in zf.namelist() else None
        except Exception as exc:  # noqa: BLE001
            rec.health = "corrupt_docx"
            rec.vault_bucket = "quarantine_unreadable"
            rec.version_role = "quarantine"
            rec.quarantine_reason = f"读取 DOCX OOXML 成员失败（{type(exc).__name__}）。"
            rec.recovery_action = "重新获取完整 .docx 文件后复跑。"
            return

        comments_map: dict[str, dict[str, str | None]] = {}
        if comments_xml:
            try:
                croot = ET.fromstring(comments_xml)
                for cnode in croot.findall(".//w:comment", DOCX_NS):
                    cid = cnode.attrib.get(f"{{{DOCX_NS['w']}}}id") or ""
                    author = cnode.attrib.get(f"{{{DOCX_NS['w']}}}author")
                    ctext = "".join(t.text or "" for t in cnode.findall(".//w:t", DOCX_NS)).strip()
                    if cid:
                        comments_map[cid] = {"author": author, "text": ctext}
            except ET.ParseError:
                self.uncertainties.append(
                    {
                        "kind": "malformed_docx_comments_xml",
                        "item": rec.source_rel,
                        "detail": "word/comments.xml 解析异常，仅保留正文高亮与划线提取。",
                        "resolution": "需人工核验 Word 批注面板。",
                    }
                )

        try:
            droot = ET.fromstring(doc_xml)
        except ET.ParseError as exc:
            rec.health = "corrupt_docx"
            rec.vault_bucket = "quarantine_unreadable"
            rec.version_role = "quarantine"
            rec.quarantine_reason = f"word/document.xml XML 结构损坏（{exc}）。"
            rec.recovery_action = "使用 Word 修复并重新导出 .docx。"
            return

        paragraphs_text: list[str] = []
        active_comments: dict[str, tuple[int, list[str]]] = {}
        emitted_comment_ids: set[str] = set()
        w_prefix = f"{{{DOCX_NS['w']}}}"

        for p_idx, pnode in enumerate(droot.findall(".//w:body/w:p", DOCX_NS), start=1):
            p_chunks: list[str] = []
            hl_buf: list[tuple[str, str | None, str]] = []  # (type, color, text)

            for child in pnode.iter():
                tag = child.tag
                if tag == f"{w_prefix}commentRangeStart":
                    cid = child.attrib.get(f"{w_prefix}id", "")
                    if cid:
                        active_comments[cid] = (p_idx, [])
                elif tag == f"{w_prefix}commentRangeEnd":
                    cid = child.attrib.get(f"{w_prefix}id", "")
                    if cid in active_comments:
                        start_p, segs = active_comments.pop(cid)
                        anchor_quote = "".join(segs).strip() or None
                        cinfo = comments_map.get(cid, {})
                        note_txt = _clean_text_fragment(cinfo.get("text"))
                        if anchor_quote or note_txt:
                            emitted_comment_ids.add(cid)
                            self.annotations.append(
                                AnnotationRecord(
                                    annotation_id=self._next_id(),
                                    source_file=rec.source_rel,
                                    doc_id=rec.doc_id,
                                    source_sha8=rec.sha8,
                                    carrier="docx",
                                    extractor="stdlib_docx_ooxml",
                                    annot_type="margin_note",
                                    page=None,
                                    locator=f"comment_id:{cid};para:{start_p}",
                                    bbox=None,
                                    color_raw=None,
                                    color_label=None,
                                    quote=anchor_quote,
                                    note=note_txt,
                                    author=_clean_text_fragment(cinfo.get("author")),
                                )
                            )
                elif tag == f"{w_prefix}r":
                    run_txt = "".join(t.text or "" for t in child.findall(".//w:t", DOCX_NS))
                    if not run_txt:
                        continue
                    p_chunks.append(run_txt)
                    for _, segs in active_comments.values():
                        segs.append(run_txt)
                    rpr = child.find("w:rPr", DOCX_NS)
                    if rpr is not None:
                        hl = rpr.find("w:highlight", DOCX_NS)
                        ul = rpr.find("w:u", DOCX_NS)
                        st = rpr.find("w:strike", DOCX_NS)
                        if hl is not None:
                            col = hl.attrib.get(f"{w_prefix}val")
                            hl_buf.append(("highlight", col, run_txt))
                        elif st is not None and st.attrib.get(f"{w_prefix}val", "true").lower() != "false":
                            hl_buf.append(("strikeout", None, run_txt))
                        elif ul is not None and ul.attrib.get(f"{w_prefix}val", "single").lower() != "none":
                            hl_buf.append(("underline", None, run_txt))

            full_p = "".join(p_chunks).strip()
            if full_p:
                paragraphs_text.append(full_p)

            # Merge contiguous runs of same type+color within paragraph
            merged: list[tuple[str, str | None, str]] = []
            for a_type, a_col, a_txt in hl_buf:
                if merged and merged[-1][0] == a_type and merged[-1][1] == a_col:
                    merged[-1] = (a_type, a_col, merged[-1][2] + a_txt)
                else:
                    merged.append((a_type, a_col, a_txt))
            for a_type, a_col, a_txt in merged:
                q = a_txt.strip()
                if q:
                    self.annotations.append(
                        AnnotationRecord(
                            annotation_id=self._next_id(),
                            source_file=rec.source_rel,
                            doc_id=rec.doc_id,
                            source_sha8=rec.sha8,
                            carrier="docx",
                            extractor="stdlib_docx_ooxml",
                            annot_type=a_type,
                            page=None,
                            locator=f"para:{p_idx}",
                            bbox=None,
                            color_raw=a_col,
                            color_label=a_col,
                            quote=q,
                            note=None,
                        )
                    )

        # Emit any unanchored comments still left in comments.xml
        for cid, cinfo in sorted(comments_map.items()):
            if cid in emitted_comment_ids:
                continue
            note_txt = _clean_text_fragment(cinfo.get("text"))
            if note_txt:
                self.annotations.append(
                    AnnotationRecord(
                        annotation_id=self._next_id(),
                        source_file=rec.source_rel,
                        doc_id=rec.doc_id,
                        source_sha8=rec.sha8,
                        carrier="docx",
                        extractor="stdlib_docx_ooxml",
                        annot_type="margin_note",
                        page=None,
                        locator=f"comment_id:{cid}",
                        bbox=None,
                        color_raw=None,
                        color_label=None,
                        quote=None,
                        note=note_txt,
                        author=_clean_text_fragment(cinfo.get("author")),
                    )
                )

        joined = "\n".join(paragraphs_text)
        rec.extracted_text_chars = len(joined)
        self.document_texts[rec.source_rel] = joined
        self.document_lines[rec.source_rel] = paragraphs_text
        if joined:
            self._extract_header_metadata(rec, joined)

    def _parse_markdown_or_text(self, rec: CorpusFileRecord, fpath: Path) -> None:
        raw = fpath.read_bytes()[:TEXT_READ_CAP_BYTES]
        text = raw.decode("utf-8-sig", errors="replace")
        lines = text.splitlines()
        rec.extracted_text_chars = len(text)
        self.document_texts[rec.source_rel] = text
        self.document_lines[rec.source_rel] = lines
        self._extract_header_metadata(rec, text)

        cur_heading: str | None = None
        for lineno, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped:
                continue
            if stripped.startswith("#"):
                cur_heading = stripped.lstrip("#").strip()
                continue

            found_on_line = False
            margin_notes = [m.group(1) or m.group(2) for m in MD_MARGIN_RE.finditer(line)]
            joined_margin = "；".join(n.strip() for n in margin_notes if n and n.strip()) or None

            for hm in MD_HIGHLIGHT_RE.finditer(line):
                q = (hm.group(1) or hm.group(2) or "").strip()
                if q:
                    found_on_line = True
                    self.annotations.append(
                        AnnotationRecord(
                            annotation_id=self._next_id(),
                            source_file=rec.source_rel,
                            doc_id=rec.doc_id,
                            source_sha8=rec.sha8,
                            carrier=rec.carrier,
                            extractor="stdlib_markdown_inline",
                            annot_type="highlight",
                            page=None,
                            locator=f"line:{lineno}",
                            bbox=None,
                            color_raw="highlight_markup",
                            color_label="yellow",
                            quote=q,
                            note=joined_margin,
                            section_heading=cur_heading,
                        )
                    )

            qm = MD_QUOTE_RE.match(line)
            if qm and not found_on_line:
                q_body = MD_MARGIN_RE.sub("", qm.group(1)).strip()
                if len(q_body) >= 3:
                    found_on_line = True
                    self.annotations.append(
                        AnnotationRecord(
                            annotation_id=self._next_id(),
                            source_file=rec.source_rel,
                            doc_id=rec.doc_id,
                            source_sha8=rec.sha8,
                            carrier=rec.carrier,
                            extractor="stdlib_markdown_quote",
                            annot_type="quote",
                            page=None,
                            locator=f"line:{lineno}",
                            bbox=None,
                            color_raw=None,
                            color_label=None,
                            quote=q_body,
                            note=joined_margin,
                            section_heading=cur_heading,
                        )
                    )

            if joined_margin and not found_on_line:
                ctx_quote = MD_MARGIN_RE.sub("", stripped).lstrip("-*• ").strip() or None
                self.annotations.append(
                    AnnotationRecord(
                        annotation_id=self._next_id(),
                        source_file=rec.source_rel,
                        doc_id=rec.doc_id,
                        source_sha8=rec.sha8,
                        carrier=rec.carrier,
                        extractor="stdlib_markdown_margin",
                        annot_type="margin_note",
                        page=None,
                        locator=f"line:{lineno}",
                        bbox=None,
                        color_raw=None,
                        color_label=None,
                        quote=ctx_quote,
                        note=joined_margin,
                        section_heading=cur_heading,
                    )
                )

    def _parse_html(self, rec: CorpusFileRecord, fpath: Path) -> None:
        raw = fpath.read_bytes()[:TEXT_READ_CAP_BYTES].decode("utf-8-sig", errors="replace")
        parser = _WebClippingParser()
        parser.feed(raw)
        parser.close()

        plain = "\n".join(parser.plain_chunks)
        rec.extracted_text_chars = len(plain)
        self.document_texts[rec.source_rel] = plain
        self.document_lines[rec.source_rel] = parser.plain_chunks
        if parser.title.strip():
            rec.metadata_fields["title"] = {"value": parser.title.strip(), "source": "content", "confidence": "high"}
        for k, v in parser.meta_tags.items():
            if k in {"author", "citation_author", "citation_doi", "citation_date", "date"}:
                rec.metadata_fields[k] = {"value": v, "source": "content", "confidence": "high"}
        self._extract_header_metadata(rec, plain)

        tag_map = {
            "mark": "highlight",
            "blockquote": "quote",
            "aside": "margin_note",
            "ins": "underline",
            "del": "strikeout",
        }
        for cap in parser.captures:
            self.annotations.append(
                AnnotationRecord(
                    annotation_id=self._next_id(),
                    source_file=rec.source_rel,
                    doc_id=rec.doc_id,
                    source_sha8=rec.sha8,
                    carrier="html",
                    extractor="stdlib_html_clipping",
                    annot_type=tag_map.get(cap["tag"], "unknown"),
                    page=None,
                    locator=f"html_block:{cap['block_idx']}",
                    bbox=None,
                    color_raw=cap["color"],
                    color_label=_rgb_to_label(cap["color"]),
                    quote=cap["text"] if cap["tag"] != "aside" else None,
                    note=cap["note"] if cap["tag"] != "aside" else cap["text"],
                )
            )

    def _ingest_json_item(self, rec: CorpusFileRecord, item: Any, idx: int) -> None:
        if isinstance(item, str):
            q = item.strip()
            if q:
                self.annotations.append(
                    AnnotationRecord(
                        annotation_id=self._next_id(),
                        source_file=rec.source_rel,
                        doc_id=rec.doc_id,
                        source_sha8=rec.sha8,
                        carrier=rec.carrier,
                        extractor="stdlib_json_export",
                        annot_type="unknown",
                        page=None,
                        locator=f"entry:{idx}",
                        bbox=None,
                        color_raw=None,
                        color_label=None,
                        quote=q,
                        note=None,
                    )
                )
            return
        if not isinstance(item, dict):
            return

        quote = None
        for qk in ("quote", "text", "verbatim_quote", "content", "highlight", "excerpt"):
            quote = _clean_text_fragment(item.get(qk))
            if quote:
                break
        note = None
        for nk in ("note", "comment", "annotation", "memo", "remark"):
            note = _clean_text_fragment(item.get(nk))
            if note:
                break
        if not quote and not note:
            return

        page_val: int | None = None
        for pk in ("page", "page_number", "pageno"):
            raw_p = item.get(pk)
            if isinstance(raw_p, int) and raw_p > 0:
                page_val = raw_p
                break
            if isinstance(raw_p, str) and raw_p.isdigit() and int(raw_p) > 0:
                page_val = int(raw_p)
                break

        raw_type = None
        for tk in ("type", "annot_type", "kind", "subtype", "category"):
            raw_type = _clean_text_fragment(item.get(tk))
            if raw_type:
                break
        mapped_type = PDF_SUBTYPE_MAP.get((raw_type or "").lower(), (raw_type or "unknown").lower())

        raw_col = item.get("color") if "color" in item else item.get("colour")
        bbox_raw = item.get("bbox") or item.get("rect") or item.get("rectangle")
        bbox = [round(float(x), 2) for x in bbox_raw[:4]] if isinstance(bbox_raw, list) and len(bbox_raw) >= 4 else None

        locator = _clean_text_fragment(item.get("locator") or item.get("position") or item.get("offset"))
        if not locator:
            if page_val is not None and bbox is not None:
                locator = f"page:{page_val};rect:{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}"
            elif page_val is not None:
                locator = f"page:{page_val}"
            elif bbox is not None:
                locator = f"rect:{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}"
            else:
                locator = f"entry:{idx}"

        tags_raw = item.get("tags")
        extra_tags = [str(t).strip() for t in tags_raw if str(t).strip()] if isinstance(tags_raw, list) else []
        src_doc = _clean_text_fragment(item.get("source_file") or item.get("document"))
        if src_doc and src_doc != rec.source_rel:
            extra_tags.append(f"ref:{src_doc}")

        self.annotations.append(
            AnnotationRecord(
                annotation_id=self._next_id(),
                source_file=rec.source_rel,
                doc_id=rec.doc_id,
                source_sha8=rec.sha8,
                carrier=rec.carrier,
                extractor="stdlib_json_export",
                annot_type=mapped_type,
                page=page_val,
                locator=locator,
                bbox=bbox,
                color_raw=raw_col,
                color_label=_rgb_to_label(raw_col),
                quote=quote,
                note=note,
                author=_clean_text_fragment(item.get("author")),
                section_heading=_clean_text_fragment(item.get("section")),
                extra_tags=extra_tags,
            )
        )

    def _parse_json(self, rec: CorpusFileRecord, fpath: Path) -> None:
        raw_txt = fpath.read_bytes()[:TEXT_READ_CAP_BYTES].decode("utf-8-sig", errors="replace")
        rec.extracted_text_chars = len(raw_txt)
        self.document_texts[rec.source_rel] = raw_txt
        self.document_lines[rec.source_rel] = raw_txt.splitlines()
        try:
            payload = json.loads(raw_txt)
        except Exception:  # noqa: BLE001
            return

        if isinstance(payload, dict):
            # Capture administrative version notes / alias directives from metadata sidecars
            for dkey in ("aliases", "version_notes", "administrative_notes", "supersedes", "lineage"):
                val = payload.get(dkey)
                if isinstance(val, list):
                    for entry in val:
                        if isinstance(entry, dict):
                            self.sidecar_directives.append({"_origin": rec.source_rel, "kind": dkey, **entry})
                elif isinstance(val, dict):
                    for k, v in val.items():
                        self.sidecar_directives.append({"_origin": rec.source_rel, "kind": dkey, "source_doc": k, "target_doc": v})

            if isinstance(payload.get("metadata"), dict):
                for mk, mv in payload["metadata"].items():
                    rec.metadata_fields[mk] = {"value": mv, "source": "sidecar", "confidence": "high"}

            for lk in JSON_LIST_KEYS:
                if isinstance(payload.get(lk), list):
                    for idx, item in enumerate(payload[lk], start=1):
                        self._ingest_json_item(rec, item, idx)
                    break
        elif isinstance(payload, list):
            for idx, item in enumerate(payload, start=1):
                self._ingest_json_item(rec, item, idx)

    def _parse_jsonl(self, rec: CorpusFileRecord, fpath: Path) -> None:
        raw_txt = fpath.read_bytes()[:TEXT_READ_CAP_BYTES].decode("utf-8-sig", errors="replace")
        rec.extracted_text_chars = len(raw_txt)
        self.document_texts[rec.source_rel] = raw_txt
        lines = raw_txt.splitlines()
        self.document_lines[rec.source_rel] = lines
        for idx, ln in enumerate(lines, start=1):
            if not ln.strip():
                continue
            try:
                obj = json.loads(ln)
            except Exception:  # noqa: BLE001
                continue
            self._ingest_json_item(rec, obj, idx)

    def _parse_bibtex(self, rec: CorpusFileRecord, fpath: Path) -> None:
        raw_txt = fpath.read_bytes()[:TEXT_READ_CAP_BYTES].decode("utf-8-sig", errors="replace")
        rec.extracted_text_chars = len(raw_txt)
        self.document_texts[rec.source_rel] = raw_txt
        self.document_lines[rec.source_rel] = raw_txt.splitlines()

        for match in BIB_ENTRY_RE.finditer(raw_txt):
            entry_type = match.group(1).lower()
            citekey = match.group(2).strip()
            body = match.group(3)
            line_no = raw_txt[: match.start()].count("\n") + 1
            fields: dict[str, str] = {}
            for fm in BIB_FIELD_RE.finditer(body):
                fk = fm.group(1).lower()
                fv = (fm.group(2) or fm.group(3) or fm.group(4) or "").strip()
                if fv:
                    fields[fk] = re.sub(r"\s+", " ", fv)
            self.bib_entries.append(
                {
                    "source_file": rec.source_rel,
                    "locator": f"line:{line_no}",
                    "entry_type": entry_type,
                    "citekey": citekey,
                    "fields": fields,
                }
            )
            if "title" in fields and "title" not in rec.metadata_fields:
                rec.metadata_fields["title"] = {"value": fields["title"], "source": "metadata_table", "confidence": "high"}
            if "year" in fields and "year" not in rec.metadata_fields:
                rec.metadata_fields["year"] = {"value": fields["year"], "source": "metadata_table", "confidence": "high"}
            if "doi" in fields and "doi" not in rec.metadata_fields:
                rec.metadata_fields["doi"] = {"value": fields["doi"], "source": "metadata_table", "confidence": "high"}

    def _parse_tabular(self, rec: CorpusFileRecord, fpath: Path) -> None:
        raw_txt = fpath.read_bytes()[:TEXT_READ_CAP_BYTES].decode("utf-8-sig", errors="replace")
        rec.extracted_text_chars = len(raw_txt)
        self.document_texts[rec.source_rel] = raw_txt
        self.document_lines[rec.source_rel] = raw_txt.splitlines()
        delim = "\t" if rec.carrier == "tsv" else ","
        try:
            reader = csv.DictReader(io.StringIO(raw_txt), delimiter=delim)
            for idx, row in enumerate(reader, start=2):
                norm = {str(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
                if any(k in norm for k in ("quote", "text", "highlight", "note", "comment")):
                    self._ingest_json_item(rec, norm, idx)
        except Exception:  # noqa: BLE001
            return

    def _parse_yaml_or_text(self, rec: CorpusFileRecord, fpath: Path) -> None:
        raw_txt = fpath.read_bytes()[:TEXT_READ_CAP_BYTES].decode("utf-8-sig", errors="replace")
        rec.extracted_text_chars = len(raw_txt)
        self.document_texts[rec.source_rel] = raw_txt
        self.document_lines[rec.source_rel] = raw_txt.splitlines()
        if yaml is not None:
            try:
                loaded = yaml.safe_load(raw_txt)
                if isinstance(loaded, dict):
                    for k, v in loaded.items():
                        if isinstance(v, (str, int, float)):
                            rec.metadata_fields[str(k)] = {"value": v, "source": "sidecar", "confidence": "high"}
            except Exception:  # noqa: BLE001
                pass
        self._extract_header_metadata(rec, raw_txt)
