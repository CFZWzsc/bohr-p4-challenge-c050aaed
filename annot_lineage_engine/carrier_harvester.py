"""Multi-carrier read-only file inventory and annotation extractor."""
from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import stat
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from enum import Enum
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Iterator

from . import (
    BINARY_INSPECT_CAP_BYTES,
    MAX_DIR_DEPTH,
    MAX_SCAN_FILES,
    TEXT_READ_CAP_BYTES,
)

try:
    import fitz  # type: ignore
except ImportError:
    fitz = None

try:
    import pypdf  # type: ignore
except ImportError:
    pypdf = None

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None


class CarrierKind(str, Enum):
    MARKDOWN = "markdown"
    TEXT = "plain_text"
    JSON = "json"
    JSONL = "jsonl"
    YAML = "yaml"
    CSV = "tabular_csv"
    HTML = "html_clipping"
    BIBTEX = "bibtex"
    DOCX = "docx_ooxml"
    PDF = "pdf"
    UNSUPPORTED = "unsupported"


class EvidenceState(str, Enum):
    REPORTED = "reported"
    NOT_REPORTED = "not_reported"
    NOT_APPLICABLE = "not_applicable"


@dataclass(frozen=True, slots=True)
class MetaFact:
    field_name: str
    value: str
    provenance: str
    confidence: str
    source_rel: str
    locator: str


@dataclass(frozen=True, slots=True)
class InkAnchor:
    anchor_id: str
    source_rel: str
    carrier: str
    extractor: str
    page: int | None
    locator: str
    kind: str
    raw_kind: str
    color: str | None
    verbatim_quote: str | None
    margin_note: str | None
    tags: tuple[str, ...] = ()
    evidence_state: str = EvidenceState.REPORTED.value
    resolution_issue: str | None = None


@dataclass(frozen=True, slots=True)
class CorpusEntry:
    rel_path: str
    size_bytes: int
    mode_octal: str
    mtime_ns: int
    sha256: str | None
    carrier: str
    extractor: str
    readable: bool
    preserved_copy: str | None
    copy_verified: bool
    read_truncated: bool
    status: str
    diagnostic: str | None = None
    recovery_hint: str | None = None
    line_count: int = 0
    bytes_inspected: int = 0


@dataclass(slots=True)
class HarvestOutcome:
    entries: list[CorpusEntry] = field(default_factory=list)
    anchors: list[InkAnchor] = field(default_factory=list)
    meta_facts: list[MetaFact] = field(default_factory=list)
    raw_lines_by_file: dict[str, list[str]] = field(default_factory=dict)
    anomalies: list[dict[str, Any]] = field(default_factory=list)
    unresolved: list[dict[str, Any]] = field(default_factory=list)
    skipped: list[dict[str, Any]] = field(default_factory=list)
    supersedes_hints: list[dict[str, str]] = field(default_factory=list)
    alias_hints: list[dict[str, str]] = field(default_factory=list)
    operations: list[dict[str, Any]] = field(default_factory=list)
    uncertainties: list[dict[str, Any]] = field(default_factory=list)
    bibliography: list[dict[str, Any]] = field(default_factory=list)
    caps_triggered: list[str] = field(default_factory=list)
    control_hashes: dict[str, str] = field(default_factory=dict)


EXT_TO_CARRIER: dict[str, CarrierKind] = {
    ".md": CarrierKind.MARKDOWN,
    ".markdown": CarrierKind.MARKDOWN,
    ".txt": CarrierKind.TEXT,
    ".rst": CarrierKind.TEXT,
    ".json": CarrierKind.JSON,
    ".jsonl": CarrierKind.JSONL,
    ".yaml": CarrierKind.YAML,
    ".yml": CarrierKind.YAML,
    ".csv": CarrierKind.CSV,
    ".tsv": CarrierKind.CSV,
    ".html": CarrierKind.HTML,
    ".htm": CarrierKind.HTML,
    ".bib": CarrierKind.BIBTEX,
    ".bibtex": CarrierKind.BIBTEX,
    ".docx": CarrierKind.DOCX,
    ".pdf": CarrierKind.PDF,
}

HEADER_KEY_ALIAS: dict[str, str] = {
    "version": "version",
    "ver": "version",
    "revision": "version",
    "author": "authors",
    "authors": "authors",
    "creator": "authors",
    "year": "year",
    "date": "date",
    "title": "title",
    "doi": "doi",
    "access": "access",
    "permission": "access",
    "license": "access",
    "supersedes": "supersedes",
    "replaces": "supersedes",
    "superseded-by": "superseded_by",
    "superseded_by": "superseded_by",
    "replaced-by": "superseded_by",
    "alias": "alias",
    "work-id": "work_id",
    "work_id": "work_id",
    "journal": "journal",
    "source": "source",
    "tags": "tags",
}

KIND_NORMALIZATION: dict[str, str] = {
    "highlight": "highlight",
    "hl": "highlight",
    "underline": "underline",
    "strike": "strikeout",
    "strikeout": "strikeout",
    "strikethrough": "strikeout",
    "squiggly": "squiggly",
    "doubt": "doubt",
    "question": "question",
    "query": "question",
    "method": "method",
    "finding": "finding",
    "result": "finding",
    "conclusion": "finding",
    "note": "margin_note",
    "comment": "margin_note",
    "text": "margin_note",
    "freetext": "free_text",
    "ink": "handwritten_ink",
    "quote": "blockquote",
}

RE_INLINE_HIGHLIGHT = re.compile(r"==([^=\n](?:.*?[^=\n])?)==")
RE_INLINE_CN_NOTE = re.compile(
    r"[【\[]\s*(?:批注|注|评论|疑点|Note|Margin|Comment|Doubt)\s*[:：]\s*([^】\]\n]+)[】\]]",
    re.I,
)
RE_TAG_COLOR = re.compile(
    r"\[([A-Za-z\u4e00-\u9fff][A-Za-z0-9_\-\u4e00-\u9fff ]{0,32})\|"
    r"([A-Za-z0-9#_,.\-\u4e00-\u9fff ]{1,32})\]"
)
RE_QUOTED_SPAN = re.compile(r'["“]([^"”\n]{2,})["”]')
RE_HEADER_KV = re.compile(r"^\s*([A-Za-z][A-Za-z0-9_\- ]{1,24})\s*:\s*(.+?)\s*$")
RE_HTML_MARK = re.compile(r"<mark\b[^>]*>(.*?)</mark>", re.IGNORECASE | re.DOTALL)
RE_FILENAME_VER = re.compile(r"(?:^|[_\-\s])(v\d+(?:\.\d+)?|rev\d+|draft|final)(?:[_\-\s.]|$)", re.IGNORECASE)
RE_FILENAME_YEAR = re.compile(r"(?:^|[_\-\s])((?:19|20)\d{2})(?:[_\-\s.]|$)")
RE_HASHTAG = re.compile(r"(?<!\w)#([A-Za-z0-9_\-\u4e00-\u9fff]{2,32})")
RE_PDF_ANNOT_SUBTYPE = re.compile(
    rb"/Subtype\s*/(Highlight|Underline|StrikeOut|Squiggly|Text|FreeText|Ink)\b"
)
RE_PDF_CONTENTS = re.compile(rb"/Contents\s*\(([^)]{1,600})\)")
RE_PDF_RECT = re.compile(rb"/Rect\s*\[\s*([0-9.\-\s]+)\]")
RE_PDF_COLOR = re.compile(rb"/C\s*\[\s*([0-9.\s]+)\]")

WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
W_PREFIX = f"{{{WORD_NS}}}"


def digest_bytes(blob: bytes) -> str:
    return hashlib.sha256(blob).hexdigest()


def digest_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(65536):
            hasher.update(chunk)
    return hasher.hexdigest()


def normalize_kind(raw_kind: str | None) -> str:
    if not raw_kind:
        return "unknown"
    cleaned = re.sub(r"[\s\-]+", "_", raw_kind.strip().lower())
    return KIND_NORMALIZATION.get(cleaned, cleaned)


def format_rgb_color(color_val: Any) -> str | None:
    if color_val is None:
        return None
    if isinstance(color_val, str):
        txt = color_val.strip()
        return txt if txt else None
    if isinstance(color_val, (list, tuple)) and color_val:
        nums = [round(float(x), 3) for x in color_val if isinstance(x, (int, float))]
        if nums:
            return "rgb(" + ",".join(f"{n:g}" for n in nums[:4]) + ")"
    return str(color_val)


class _AnchorSequence:
    """Deterministic sequential ID allocator for extracted annotations."""

    def __init__(self) -> None:
        self._seq = 0

    def next_id(self) -> str:
        self._seq += 1
        return f"A{self._seq:04d}"


class _HtmlClipCollector(HTMLParser):
    """Pure-stdlib HTML clipping parser preserving tag locators and highlight spans."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title: str = ""
        self.meta_pairs: list[tuple[str, str, int]] = []
        self.spans: list[dict[str, Any]] = []
        self.text_lines: list[str] = []
        self._stack: list[tuple[str, dict[str, str], int, list[str]]] = []
        self._in_title = False
        self._title_buf: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        line_no = self.getpos()[0]
        if low == "title":
            self._in_title = True
            return
        if low == "meta":
            name = (attr_map.get("name") or attr_map.get("property") or "").strip().lower()
            content = attr_map.get("content", "").strip()
            if name and content:
                self.meta_pairs.append((name, content, line_no))
            return
        is_marked = low in {"mark", "blockquote", "ins", "del"} or (
            "highlight" in attr_map.get("class", "").lower()
            or "background" in attr_map.get("style", "").lower()
            or bool(attr_map.get("data-color"))
        )
        if is_marked:
            self._stack.append((low, attr_map, line_no, []))

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_buf.append(data)
        stripped = " ".join(data.split())
        if stripped:
            self.text_lines.append(stripped)
        for _, _, _, buf in self._stack:
            buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "title":
            self._in_title = False
            self.title = " ".join("".join(self._title_buf).split())
            return
        for idx in range(len(self._stack) - 1, -1, -1):
            if self._stack[idx][0] == low:
                t_name, attrs, line_no, buf = self._stack.pop(idx)
                text = " ".join("".join(buf).split())
                if text:
                    color = attrs.get("data-color") or self._extract_bg(attrs.get("style", ""))
                    kind = "blockquote" if t_name == "blockquote" else ("strikeout" if t_name == "del" else "highlight")
                    self.spans.append(
                        {
                            "tag": t_name,
                            "line": line_no,
                            "kind": kind,
                            "color": color,
                            "quote": text,
                            "note": attrs.get("title") or attrs.get("data-note") or None,
                        }
                    )
                break

    @staticmethod
    def _extract_bg(style: str) -> str | None:
        m = re.search(r"background(?:-color)?\s*:\s*([^;]+)", style, re.IGNORECASE)
        return m.group(1).strip() if m else None


class MarkdownTextParser:
    """Extracts Header Key:Value metadata, ==...== highlights, and [Type|Color] tags cleanly."""

    @classmethod
    def parse(
        cls,
        rel_path: str,
        raw_text: str,
        carrier: CarrierKind,
        ids: _AnchorSequence,
        outcome: HarvestOutcome,
    ) -> list[str]:
        lines = raw_text.splitlines()
        outcome.raw_lines_by_file[rel_path] = lines

        body_start = cls._harvest_headers(rel_path, lines, outcome)
        for line_no in range(1, len(lines) + 1):
            line = lines[line_no - 1]
            if line_no <= body_start and RE_HEADER_KV.match(line):
                continue
            cls._extract_line_annotations(rel_path, line_no, line, carrier, ids, outcome)
        return lines

    @classmethod
    def _harvest_headers(cls, rel_path: str, lines: list[str], outcome: HarvestOutcome) -> int:
        idx = 0
        in_yaml_fm = False
        if lines and lines[0].strip() == "---":
            in_yaml_fm = True
            idx = 1

        max_scan = min(len(lines), 45)
        last_header_line = 0
        while idx < max_scan:
            raw = lines[idx]
            stripped = raw.strip()
            line_no = idx + 1
            if in_yaml_fm:
                if stripped == "---":
                    last_header_line = line_no
                    break
            else:
                if not stripped:
                    if last_header_line > 0:
                        break
                    idx += 1
                    continue
                if stripped.startswith("#"):
                    if idx == 0:
                        heading = stripped.lstrip("#").strip()
                        if heading:
                            outcome.meta_facts.append(
                                MetaFact("title", heading, "markdown_h1", "high", rel_path, f"line:{line_no}")
                            )
                        idx += 1
                        continue
                    break

            m = RE_HEADER_KV.match(raw)
            if not m:
                if not in_yaml_fm and last_header_line > 0:
                    break
                idx += 1
                continue

            key_raw = m.group(1).strip().lower()
            val = m.group(2).strip().strip("\"'")
            canonical = HEADER_KEY_ALIAS.get(key_raw)
            if canonical and val:
                prov = "yaml_frontmatter" if in_yaml_fm else "header_kv"
                outcome.meta_facts.append(MetaFact(canonical, val, prov, "high", rel_path, f"line:{line_no}"))
                last_header_line = line_no
                if canonical == "supersedes":
                    outcome.supersedes_hints.append(
                        {
                            "older": val,
                            "newer": rel_path,
                            "relation": "supersedes_header",
                            "provenance": f"{rel_path}:line:{line_no}",
                            "note": f"Header Supersedes declaration in {rel_path}",
                        }
                    )
                elif canonical == "superseded_by":
                    outcome.supersedes_hints.append(
                        {
                            "older": rel_path,
                            "newer": val,
                            "relation": "superseded_by_header",
                            "provenance": f"{rel_path}:line:{line_no}",
                            "note": f"Header Superseded-By declaration in {rel_path}",
                        }
                    )
                elif canonical == "alias":
                    outcome.alias_hints.append(
                        {"file": rel_path, "alias": val, "provenance": f"{rel_path}:line:{line_no}"}
                    )
            idx += 1
        return last_header_line

    @classmethod
    def _extract_line_annotations(
        cls,
        rel_path: str,
        line_no: int,
        line: str,
        carrier: CarrierKind,
        ids: _AnchorSequence,
        outcome: HarvestOutcome,
    ) -> None:
        line_tags = tuple(dict.fromkeys(RE_HASHTAG.findall(line)))
        # 1. Extract every ==...== inline highlight verbatim without mutating the line
        cn_note_match = RE_INLINE_CN_NOTE.search(line)
        inline_cn_note = cn_note_match.group(1).strip() if cn_note_match else None
        for hm in RE_INLINE_HIGHLIGHT.finditer(line):
            quote = hm.group(1).strip()
            if quote:
                outcome.anchors.append(
                    InkAnchor(
                        anchor_id=ids.next_id(),
                        source_rel=rel_path,
                        carrier=carrier.value,
                        extractor="markdown_inline_highlight",
                        page=None,
                        locator=f"line:{line_no}",
                        kind="highlight",
                        raw_kind="inline_highlight",
                        color=None,
                        verbatim_quote=quote,
                        margin_note=inline_cn_note,
                        tags=line_tags,
                    )
                )

        # 2. Extract <mark>...</mark> spans if present in Markdown
        for mm in RE_HTML_MARK.finditer(line):
            quote = " ".join(mm.group(1).split())
            if quote:
                outcome.anchors.append(
                    InkAnchor(
                        anchor_id=ids.next_id(),
                        source_rel=rel_path,
                        carrier=carrier.value,
                        extractor="markdown_html_mark",
                        page=None,
                        locator=f"line:{line_no}",
                        kind="highlight",
                        raw_kind="html_mark",
                        color=None,
                        verbatim_quote=quote,
                        margin_note=None,
                        tags=line_tags,
                    )
                )

        # 3. Extract [Type|Color] structured margin tags independently of ==...==
        tag_matches = list(RE_TAG_COLOR.finditer(line))
        if tag_matches:
            for tm in tag_matches:
                raw_kind = tm.group(1).strip()
                raw_color = tm.group(2).strip()
                remainder = line[tm.end() :].strip()
                quote, note = cls._split_quote_and_note(remainder)
                outcome.anchors.append(
                    InkAnchor(
                        anchor_id=ids.next_id(),
                        source_rel=rel_path,
                        carrier=carrier.value,
                        extractor="markdown_tag_color",
                        page=None,
                        locator=f"line:{line_no}",
                        kind=normalize_kind(raw_kind),
                        raw_kind=raw_kind,
                        color=raw_color,
                        verbatim_quote=quote,
                        margin_note=note,
                        tags=tuple(dict.fromkeys((*line_tags, raw_kind.lower(), raw_color.lower()))),
                        evidence_state=EvidenceState.REPORTED.value if quote else EvidenceState.NOT_REPORTED.value,
                    )
                )
            return

        # 4. Standalone Markdown blockquote lines (> ...)
        stripped = line.lstrip()
        if stripped.startswith(">") and not RE_INLINE_HIGHLIGHT.search(line):
            bq_text = stripped.lstrip(">").strip()
            if len(bq_text) >= 8:
                outcome.anchors.append(
                    InkAnchor(
                        anchor_id=ids.next_id(),
                        source_rel=rel_path,
                        carrier=carrier.value,
                        extractor="markdown_blockquote",
                        page=None,
                        locator=f"line:{line_no}",
                        kind="blockquote",
                        raw_kind="blockquote",
                        color=None,
                        verbatim_quote=bq_text,
                        margin_note=None,
                        tags=line_tags,
                    )
                )

    @staticmethod
    def _split_quote_and_note(remainder: str) -> tuple[str | None, str | None]:
        qm = RE_QUOTED_SPAN.search(remainder)
        if qm:
            quote = qm.group(1).strip()
            tail = remainder[qm.end() :].strip()
            tail = re.sub(r"^(?:--|—|–|::|:|-)\s*", "", tail).strip()
            return quote, (tail or None)
        hm = RE_INLINE_HIGHLIGHT.search(remainder)
        if hm:
            quote = hm.group(1).strip()
            tail = remainder[hm.end() :].strip()
            tail = re.sub(r"^(?:--|—|–|::|:|-)\s*", "", tail).strip()
            return quote, (tail or None)
        parts = re.split(r"\s+(?:--|—|::)\s+", remainder, maxsplit=1)
        if len(parts) == 2:
            left = parts[0].strip().strip('"\'“”')
            right = parts[1].strip()
            return (left or None), (right or None)
        cleaned = remainder.strip().strip('"\'“”')
        return (cleaned or None), None


class DocxOoxmlParser:
    """Zero-dependency stdlib zipfile + XML parser for DOCX comments and text markup."""

    @classmethod
    def parse(
        cls,
        rel_path: str,
        file_path: Path,
        ids: _AnchorSequence,
        outcome: HarvestOutcome,
    ) -> tuple[str, str | None, str | None]:
        try:
            with zipfile.ZipFile(file_path, "r") as zf:
                names = set(zf.namelist())
                if "word/document.xml" not in names:
                    return (
                        "skipped",
                        "invalid_docx_missing_document_xml",
                        "Inspect archive integrity or re-export DOCX from source word processor.",
                    )
                cls._parse_core_props(rel_path, zf, names, outcome)
                comments_map = cls._parse_comments(zf, names)
                cls._parse_document_xml(rel_path, zf, comments_map, ids, outcome)
                return ("ok", None, None)
        except (zipfile.BadZipFile, ET.ParseError, OSError) as exc:
            return (
                "skipped",
                f"invalid_docx_archive:{type(exc).__name__}",
                "Retain raw bytes in preserved_copies and request clean DOCX export.",
            )

    @staticmethod
    def _parse_core_props(
        rel_path: str, zf: zipfile.ZipFile, names: set[str], outcome: HarvestOutcome
    ) -> None:
        if "docProps/core.xml" not in names:
            return
        try:
            root = ET.fromstring(zf.read("docProps/core.xml"))
        except ET.ParseError:
            return
        tag_map = {"title": "title", "creator": "authors", "created": "date", "modified": "date"}
        for elem in root.iter():
            local = elem.tag.rsplit("}", 1)[-1].lower()
            mapped = tag_map.get(local)
            if mapped and elem.text and elem.text.strip():
                outcome.meta_facts.append(
                    MetaFact(mapped, elem.text.strip(), "docx_core_xml", "high", rel_path, f"docProps/core.xml:{local}")
                )

    @staticmethod
    def _parse_comments(zf: zipfile.ZipFile, names: set[str]) -> dict[str, dict[str, str]]:
        if "word/comments.xml" not in names:
            return {}
        try:
            root = ET.fromstring(zf.read("word/comments.xml"))
        except ET.ParseError:
            return {}
        out: dict[str, dict[str, str]] = {}
        for cm in root.iter(f"{W_PREFIX}comment"):
            cid = cm.attrib.get(f"{W_PREFIX}id") or cm.attrib.get("id") or ""
            author = cm.attrib.get(f"{W_PREFIX}author") or cm.attrib.get("author") or ""
            date = cm.attrib.get(f"{W_PREFIX}date") or cm.attrib.get("date") or ""
            text = "".join(t.text or "" for t in cm.iter(f"{W_PREFIX}t")).strip()
            if cid:
                out[cid] = {"author": author, "date": date, "text": text}
        return out

    @staticmethod
    def _parse_document_xml(
        rel_path: str,
        zf: zipfile.ZipFile,
        comments_map: dict[str, dict[str, str]],
        ids: _AnchorSequence,
        outcome: HarvestOutcome,
    ) -> None:
        root = ET.fromstring(zf.read("word/document.xml"))
        active_comments: dict[str, list[str]] = {}
        comment_anchors: dict[str, tuple[str, int, int | None]] = {}
        extracted_lines: list[str] = []
        has_page_markers = False
        current_page = 1
        markup_found = 0

        for p_idx, para in enumerate(root.iter(f"{W_PREFIX}p"), start=1):
            para_buf: list[str] = []
            # Merge adjacent same-markup runs within the same paragraph for clean quotes
            pending_markup: tuple[str, str, str | None, int | None, list[str]] | None = None

            def _flush_markup() -> None:
                nonlocal pending_markup, markup_found
                if pending_markup is None:
                    return
                m_kind, m_raw, m_color, m_page, chunks = pending_markup
                pending_markup = None
                joined = "".join(chunks).strip()
                if not joined:
                    return
                markup_found += 1
                loc = f"page:{m_page};para:{p_idx}" if m_page else f"para:{p_idx}"
                ext_name = f"stdlib_ooxml_{m_kind}"
                outcome.anchors.append(
                    InkAnchor(
                        anchor_id=ids.next_id(),
                        source_rel=rel_path,
                        carrier=CarrierKind.DOCX.value,
                        extractor=ext_name,
                        page=m_page,
                        locator=loc,
                        kind=m_kind,
                        raw_kind=m_raw,
                        color=m_color,
                        verbatim_quote=joined,
                        margin_note=None,
                    )
                )

            for child in para.iter():
                tag = child.tag
                if tag == f"{W_PREFIX}lastRenderedPageBreak":
                    has_page_markers = True
                    current_page += 1
                elif tag == f"{W_PREFIX}br" and child.attrib.get(f"{W_PREFIX}type") == "page":
                    has_page_markers = True
                    current_page += 1
                elif tag == f"{W_PREFIX}commentRangeStart":
                    cid = child.attrib.get(f"{W_PREFIX}id") or ""
                    if cid:
                        active_comments[cid] = []
                elif tag == f"{W_PREFIX}commentRangeEnd":
                    cid = child.attrib.get(f"{W_PREFIX}id") or ""
                    if cid in active_comments:
                        span = "".join(active_comments.pop(cid)).strip()
                        comment_anchors[cid] = (span, p_idx, current_page if has_page_markers else None)
                elif tag == f"{W_PREFIX}r":
                    run_text = "".join(t.text or "" for t in child.findall(f"{W_PREFIX}t"))
                    if not run_text:
                        continue
                    para_buf.append(run_text)
                    for buf in active_comments.values():
                        buf.append(run_text)
                    rpr = child.find(f"{W_PREFIX}rPr")
                    run_sig: tuple[str, str, str | None] | None = None
                    if rpr is not None:
                        hl = rpr.find(f"{W_PREFIX}highlight")
                        st = rpr.find(f"{W_PREFIX}strike")
                        ul = rpr.find(f"{W_PREFIX}u")
                        if hl is not None:
                            run_sig = ("highlight", "w:highlight", hl.attrib.get(f"{W_PREFIX}val") or "unknown")
                        elif st is not None and st.attrib.get(f"{W_PREFIX}val") != "0":
                            run_sig = ("strikeout", "w:strike", None)
                        elif ul is not None and (ul.attrib.get(f"{W_PREFIX}val") or "single").lower() != "none":
                            run_sig = ("underline", "w:u", ul.attrib.get(f"{W_PREFIX}color") or None)
                    if run_sig is not None:
                        page_val = current_page if has_page_markers else None
                        if (
                            pending_markup is not None
                            and pending_markup[:4] == (run_sig[0], run_sig[1], run_sig[2], page_val)
                        ):
                            pending_markup[4].append(run_text)
                        else:
                            _flush_markup()
                            pending_markup = (run_sig[0], run_sig[1], run_sig[2], page_val, [run_text])
                    else:
                        _flush_markup()
            _flush_markup()
            para_line = "".join(para_buf).strip()
            if para_line:
                extracted_lines.append(para_line)

        outcome.raw_lines_by_file[rel_path] = extracted_lines
        if markup_found == 0 and not comments_map:
            outcome.uncertainties.append(
                {
                    "kind": "no_annotation_records_found",
                    "item": rel_path,
                    "detail": "DOCX contains neither word/comments.xml entries nor highlight/underline/strikeout runs.",
                    "resolution": "Preserved full paragraph text without fabricating annotations.",
                }
            )
        for cid, meta in comments_map.items():
            anchor_text, p_idx, page_val = comment_anchors.get(cid, ("", 0, None))
            loc = f"para:{p_idx};comment:{cid}" if p_idx else f"word/comments.xml:id={cid}"
            if page_val is not None:
                loc = f"page:{page_val};{loc}"
            quote = anchor_text or None
            note_txt = meta.get("text") or None
            tags = tuple(t for t in (meta.get("author", "").strip(),) if t)
            outcome.anchors.append(
                InkAnchor(
                    anchor_id=ids.next_id(),
                    source_rel=rel_path,
                    carrier=CarrierKind.DOCX.value,
                    extractor="stdlib_ooxml_comments",
                    page=page_val,
                    locator=loc,
                    kind="margin_note",
                    raw_kind="w:comment",
                    color=None,
                    verbatim_quote=quote,
                    margin_note=note_txt,
                    tags=tags,
                    evidence_state=EvidenceState.REPORTED.value if quote else EvidenceState.NOT_REPORTED.value,
                    resolution_issue=None if quote else "docx_comment_without_range_text",
                )
            )


class PdfCarrierParser:
    """Dual-column-aware PDF annotation extractor with guarded fitz/pypdf and stdlib fallback."""

    @classmethod
    def parse(
        cls,
        rel_path: str,
        file_path: Path,
        ids: _AnchorSequence,
        outcome: HarvestOutcome,
    ) -> tuple[str, str, str | None, str | None]:
        raw_head = file_path.read_bytes()[:16]
        if not raw_head.startswith(b"%PDF-"):
            return (
                "stdlib_pdf_header_check",
                "skipped",
                "corrupted_pdf_missing_header",
                "Retain raw bytes in preserved_copies and re-acquire valid PDF source.",
            )
        if fitz is not None:
            return cls._parse_with_fitz(rel_path, file_path, ids, outcome)
        if pypdf is not None:
            return cls._parse_with_pypdf(rel_path, file_path, ids, outcome)
        return cls._parse_stdlib_fallback(rel_path, file_path, ids, outcome)

    @classmethod
    def _sort_dual_column_blocks(cls, blocks: list[tuple[Any, ...]], page_width: float) -> list[str]:
        text_blocks = [b for b in blocks if len(b) >= 5 and isinstance(b[4], str) and b[4].strip()]
        if not text_blocks or page_width <= 0:
            return []
        left = [b for b in text_blocks if b[2] <= page_width * 0.53]
        right = [b for b in text_blocks if b[0] >= page_width * 0.47]
        spanning = [b for b in text_blocks if b not in left and b not in right]
        if len(left) >= 2 and len(right) >= 2:
            ordered = (
                sorted(spanning, key=lambda b: (round(b[1], 1), round(b[0], 1)))
                + sorted(left, key=lambda b: (round(b[1], 1), round(b[0], 1)))
                + sorted(right, key=lambda b: (round(b[1], 1), round(b[0], 1)))
            )
        else:
            ordered = sorted(text_blocks, key=lambda b: (round(b[1], 1), round(b[0], 1)))
        lines: list[str] = []
        for blk in ordered:
            for ln in blk[4].splitlines():
                cleaned = ln.strip()
                if cleaned:
                    lines.append(cleaned)
        return lines

    @classmethod
    def _parse_with_fitz(
        cls,
        rel_path: str,
        file_path: Path,
        ids: _AnchorSequence,
        outcome: HarvestOutcome,
    ) -> tuple[str, str, str | None, str | None]:
        try:
            doc = fitz.open(str(file_path))
        except Exception as exc:
            return (
                "pymupdf_fitz",
                "skipped",
                f"corrupted_pdf:{type(exc).__name__}",
                "Verify PDF bytes and replace with non-corrupt source.",
            )
        try:
            if doc.is_encrypted and not doc.authenticate(""):
                return (
                    "pymupdf_fitz",
                    "skipped",
                    "encrypted_pdf_requires_password",
                    "Provide authorized unlocked copy; original encrypted bytes remain preserved.",
                )
            meta = doc.metadata or {}
            for src_k, dst_k in (("title", "title"), ("author", "authors"), ("creationDate", "date")):
                val = (meta.get(src_k) or "").strip()
                if val:
                    outcome.meta_facts.append(MetaFact(dst_k, val, "pdf_metadata", "high", rel_path, f"pdf_meta:{src_k}"))

            all_lines: list[str] = []
            total_text_chars = 0
            total_annots = 0
            for page_idx in range(len(doc)):
                page = doc[page_idx]
                page_no = page_idx + 1
                blocks = page.get_text("blocks") or []
                page_lines = cls._sort_dual_column_blocks(blocks, float(page.rect.width))
                all_lines.extend(page_lines)
                page_text_len = sum(len(x) for x in page_lines)
                total_text_chars += page_text_len

                for annot in page.annots() or []:
                    total_annots += 1
                    tinfo = annot.type or (0, "Unknown")
                    raw_kind = str(tinfo[1] if len(tinfo) > 1 else tinfo[0])
                    norm_kind = normalize_kind(raw_kind)
                    rect = annot.rect
                    loc = f"page:{page_no};rect:{rect.x0:.1f},{rect.y0:.1f},{rect.x1:.1f},{rect.y1:.1f}"
                    colors = annot.colors or {}
                    color_str = format_rgb_color(colors.get("stroke") or colors.get("fill"))
                    info = annot.info or {}
                    note_txt = (info.get("content") or "").strip() or None
                    quote_txt: str | None = None
                    if norm_kind == "handwritten_ink":
                        issue = "handwritten_ink_no_ocr"
                    else:
                        if page_text_len > 0:
                            verts = annot.vertices or []
                            if verts and len(verts) >= 4:
                                chunks: list[str] = []
                                for q_i in range(0, len(verts) - 3, 4):
                                    q_rect = fitz.Quad(verts[q_i : q_i + 4]).rect
                                    piece = " ".join(page.get_textbox(q_rect).split())
                                    if piece:
                                        chunks.append(piece)
                                quote_txt = " ".join(chunks).strip() or None
                            if not quote_txt:
                                clipped = " ".join(page.get_textbox(rect).split()).strip()
                                quote_txt = clipped or None
                        issue = (
                            None
                            if quote_txt
                            else ("annotation_without_text_layer" if page_text_len == 0 else "annotation_empty_clip")
                        )
                    if issue:
                        detail_msg = (
                            "Handwritten Ink annotation detected; quote kept null without OCR guessing."
                            if issue == "handwritten_ink_no_ocr"
                            else "PDF annotation lacks extractable text layer under coordinates; quote kept null without OCR guessing."
                        )
                        outcome.unresolved.append(
                            {
                                "source_file": rel_path,
                                "page": page_no,
                                "locator": loc,
                                "kind": issue,
                                "detail": detail_msg,
                                "resolution": "Inspect page visually or supply OCR-layered PDF.",
                            }
                        )
                    outcome.anchors.append(
                        InkAnchor(
                            anchor_id=ids.next_id(),
                            source_rel=rel_path,
                            carrier=CarrierKind.PDF.value,
                            extractor="pymupdf_fitz",
                            page=page_no,
                            locator=loc,
                            kind=norm_kind,
                            raw_kind=raw_kind,
                            color=color_str,
                            verbatim_quote=quote_txt,
                            margin_note=note_txt,
                            evidence_state=EvidenceState.REPORTED.value if quote_txt else EvidenceState.NOT_REPORTED.value,
                            resolution_issue=issue,
                        )
                    )
            outcome.raw_lines_by_file[rel_path] = all_lines
            if total_text_chars == 0 and total_annots == 0:
                outcome.unresolved.append(
                    {
                        "source_file": rel_path,
                        "page": None,
                        "locator": "document",
                        "kind": "scanned_pdf_no_text_layer",
                        "detail": "PDF contains zero text layer and zero annotation dictionaries.",
                        "resolution": "Preserve file hash and require external OCR before text extraction.",
                    }
                )
            elif total_annots == 0:
                outcome.uncertainties.append(
                    {
                        "kind": "pdf_without_annotation_objects",
                        "item": rel_path,
                        "detail": "PDF contains readable text layer but zero /Annots dictionaries.",
                        "resolution": "Retained extracted text lines without fabricating annotations.",
                    }
                )
            return ("pymupdf_fitz", "ok", None, None)
        finally:
            doc.close()

    @classmethod
    def _parse_with_pypdf(
        cls,
        rel_path: str,
        file_path: Path,
        ids: _AnchorSequence,
        outcome: HarvestOutcome,
    ) -> tuple[str, str, str | None, str | None]:
        try:
            reader = pypdf.PdfReader(str(file_path))
        except Exception as exc:
            return ("pypdf", "skipped", f"corrupted_pdf:{type(exc).__name__}", "Replace corrupt PDF source.")
        if reader.is_encrypted:
            try:
                if not reader.decrypt(""):
                    return ("pypdf", "skipped", "encrypted_pdf_requires_password", "Provide unlocked PDF copy.")
            except Exception:
                return ("pypdf", "skipped", "encrypted_pdf_requires_password", "Provide unlocked PDF copy.")

        all_lines: list[str] = []
        for page_no, page in enumerate(reader.pages, start=1):
            txt = page.extract_text() or ""
            for ln in txt.splitlines():
                if ln.strip():
                    all_lines.append(ln.strip())
            annots = page.get("/Annots") or []
            for ref in annots:
                try:
                    obj = ref.get_object()
                except Exception:
                    continue
                raw_kind = str(obj.get("/Subtype", "/Unknown")).lstrip("/")
                rect = obj.get("/Rect")
                loc = f"page:{page_no}"
                if rect and len(rect) == 4:
                    coords = ",".join(f"{float(v):.1f}" for v in rect)
                    loc = f"page:{page_no};rect:{coords}"
                color_str = format_rgb_color(obj.get("/C"))
                note = str(obj.get("/Contents") or "").strip() or None
                outcome.anchors.append(
                    InkAnchor(
                        anchor_id=ids.next_id(),
                        source_rel=rel_path,
                        carrier=CarrierKind.PDF.value,
                        extractor="pypdf_annots",
                        page=page_no,
                        locator=loc,
                        kind=normalize_kind(raw_kind),
                        raw_kind=raw_kind,
                        color=color_str,
                        verbatim_quote=None,
                        margin_note=note,
                        evidence_state=EvidenceState.NOT_REPORTED.value,
                        resolution_issue="pypdf_coordinate_clip_unavailable",
                    )
                )
        outcome.raw_lines_by_file[rel_path] = all_lines
        return ("pypdf_annots", "ok", None, None)

    @classmethod
    def _parse_stdlib_fallback(
        cls,
        rel_path: str,
        file_path: Path,
        ids: _AnchorSequence,
        outcome: HarvestOutcome,
    ) -> tuple[str, str, str | None, str | None]:
        blob = file_path.read_bytes()[:BINARY_INSPECT_CAP_BYTES]
        if b"/Encrypt" in blob[:8192] or b"/Encrypt" in blob[-8192:] or b"/Encrypt" in blob:
            return ("stdlib_pdf_scanner", "skipped", "encrypted_pdf_detected", "Provide unlocked PDF copy.")

        # Collect raw PDF body plus bounded FlateDecode decompressed object streams
        scan_buffers: list[bytes] = [blob]
        stream_re = re.compile(rb"stream\r?\n(.*?)\r?\nendstream", re.S)
        inflated_total = 0
        for sm in stream_re.finditer(blob):
            if inflated_total >= 4 * 1024 * 1024:
                break
            chunk = sm.group(1)
            try:
                inflated = zlib.decompress(chunk)
            except zlib.error:
                continue
            if b"/Subtype" in inflated:
                scan_buffers.append(inflated[:512_000])
                inflated_total += min(len(inflated), 512_000)

        found_any = False
        seen_sig: set[tuple[str, str, str | None]] = set()
        for buf_idx, buf in enumerate(scan_buffers):
            for m in RE_PDF_ANNOT_SUBTYPE.finditer(buf):
                raw_kind = m.group(1).decode("ascii", errors="ignore")
                window = buf[max(0, m.start() - 200) : min(len(buf), m.end() + 450)]
                cm = RE_PDF_CONTENTS.search(window)
                rm = RE_PDF_RECT.search(window)
                colm = RE_PDF_COLOR.search(window)
                note = cm.group(1).decode("latin-1", errors="ignore").strip() if cm else None
                loc = f"stream:{buf_idx};offset:{m.start()}" if buf_idx else f"byte_offset:{m.start()}"
                if rm:
                    nums = rm.group(1).decode("ascii", errors="ignore").split()
                    if len(nums) == 4:
                        loc = f"rect:{','.join(nums)}"
                sig = (raw_kind, loc, note)
                if sig in seen_sig:
                    continue
                seen_sig.add(sig)
                found_any = True
                color_str = None
                if colm:
                    try:
                        color_str = format_rgb_color(
                            [float(v) for v in colm.group(1).decode("ascii", errors="ignore").split()]
                        )
                    except ValueError:
                        color_str = None
                outcome.anchors.append(
                    InkAnchor(
                        anchor_id=ids.next_id(),
                        source_rel=rel_path,
                        carrier=CarrierKind.PDF.value,
                        extractor="stdlib_pdf_flate_scanner",
                        page=None,
                        locator=loc,
                        kind=normalize_kind(raw_kind),
                        raw_kind=raw_kind,
                        color=color_str,
                        verbatim_quote=None,
                        margin_note=note,
                        evidence_state=EvidenceState.NOT_REPORTED.value,
                        resolution_issue="stdlib_pdf_no_quad_text_clip",
                    )
                )
        if not found_any:
            outcome.uncertainties.append(
                {
                    "kind": "pdf_without_annotation_objects",
                    "item": rel_path,
                    "detail": "No /Subtype annotation objects found in raw or FlateDecode streams via stdlib scanner.",
                    "resolution": "Install pymupdf or pypdf for full layout/quad inspection if annotations are encrypted or compressed in non-Flate streams.",
                }
            )
        return ("stdlib_pdf_flate_scanner", "ok", None, None)


class StructuredExportParser:
    """Parses JSON exports, CSV/TSV ledgers, HTML clippings, and BibTeX records."""

    @classmethod
    def parse_json(
        cls, rel_path: str, raw_text: str, ids: _AnchorSequence, outcome: HarvestOutcome
    ) -> tuple[str, str | None, str | None]:
        try:
            payload = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            return (
                "skipped",
                f"corrupted_json:line={exc.lineno},col={exc.colno}",
                "Inspect syntax error near reported line/column while retaining raw file copy.",
            )

        lines = raw_text.splitlines()
        outcome.raw_lines_by_file[rel_path] = lines

        records: list[Any] = []
        if isinstance(payload, list):
            records = list(payload)
        elif isinstance(payload, dict):
            cls._harvest_sidecar_aliases_and_meta(rel_path, payload, outcome)
            for key in ("annotations", "highlights", "items", "notes", "marks", "records", "comments", "data"):
                val = payload.get(key)
                if isinstance(val, list):
                    records.extend(val)

        cls._ingest_json_records(rel_path, records, "json_export_reader", CarrierKind.JSON, ids, outcome)
        return ("ok", None, None)

    @classmethod
    def parse_jsonl(
        cls, rel_path: str, raw_text: str, ids: _AnchorSequence, outcome: HarvestOutcome
    ) -> tuple[str, str | None, str | None]:
        lines = raw_text.splitlines()
        outcome.raw_lines_by_file[rel_path] = lines
        non_empty = [ln.strip() for ln in lines if ln.strip()]
        if not non_empty:
            return (
                "skipped",
                "empty_zero_byte_file",
                "JSONL export contains only whitespace; re-export non-empty records.",
            )
        parsed_rows: list[Any] = []
        bad_lines = 0
        for ln in non_empty:
            try:
                parsed_rows.append(json.loads(ln))
            except json.JSONDecodeError:
                bad_lines += 1
        if not parsed_rows:
            return (
                "skipped",
                f"corrupted_jsonl:bad_lines={bad_lines}",
                "Verify JSONL line syntax and re-export valid UTF-8 lines.",
            )
        if bad_lines:
            outcome.uncertainties.append(
                {
                    "kind": "partial_corrupt_jsonl",
                    "item": rel_path,
                    "detail": f"Skipped {bad_lines} malformed line(s) while retaining {len(parsed_rows)} valid JSONL record(s).",
                    "resolution": "Inspect malformed lines in preserved copy.",
                }
            )
        cls._ingest_json_records(rel_path, parsed_rows, "jsonl_export_reader", CarrierKind.JSONL, ids, outcome)
        return ("ok", None, None)

    @classmethod
    def parse_yaml(
        cls, rel_path: str, raw_text: str, ids: _AnchorSequence, outcome: HarvestOutcome
    ) -> tuple[str, str | None, str | None]:
        lines = raw_text.splitlines()
        outcome.raw_lines_by_file[rel_path] = lines
        if yaml is not None:
            try:
                loaded = yaml.safe_load(raw_text)
                if isinstance(loaded, dict):
                    cls._harvest_sidecar_aliases_and_meta(rel_path, loaded, outcome)
                    for key in ("annotations", "highlights", "items", "notes", "marks", "records", "comments"):
                        val = loaded.get(key)
                        if isinstance(val, list):
                            cls._ingest_json_records(rel_path, val, "yaml_sidecar_reader", CarrierKind.YAML, ids, outcome)
                    return ("ok", None, None)
            except Exception as exc:
                return (
                    "skipped",
                    f"corrupted_yaml:{type(exc).__name__}",
                    "Verify YAML indentation and syntax while preserving original bytes.",
                )
        # Stdlib line-based key:value fallback when PyYAML is unavailable
        MarkdownTextParser._harvest_headers(rel_path, lines, outcome)
        return ("ok", None, None)

    @classmethod
    def _ingest_json_records(
        cls,
        rel_path: str,
        records: list[Any],
        extractor_name: str,
        carrier: CarrierKind,
        ids: _AnchorSequence,
        outcome: HarvestOutcome,
    ) -> None:
        for idx, rec in enumerate(records, start=1):
            if isinstance(rec, str) and rec.strip():
                outcome.anchors.append(
                    InkAnchor(
                        anchor_id=ids.next_id(),
                        source_rel=rel_path,
                        carrier=carrier.value,
                        extractor=extractor_name,
                        page=None,
                        locator=f"json:item:{idx}",
                        kind="unknown",
                        raw_kind="unknown",
                        color=None,
                        verbatim_quote=rec.strip(),
                        margin_note=None,
                    )
                )
                continue
            if not isinstance(rec, dict):
                continue
            quote = cls._first_str(rec, ("verbatim_quote", "quote", "text", "excerpt", "passage", "content", "highlight"))
            note = cls._first_str(rec, ("note", "comment", "margin_note", "annotation", "memo", "rationale", "body"))
            if not quote and not note:
                continue
            raw_kind = cls._first_str(rec, ("type", "kind", "annotation_type", "category")) or "unknown"
            color = format_rgb_color(rec.get("color") or rec.get("colour") or rec.get("highlight_color"))
            page_raw = rec.get("page")
            if page_raw is None:
                page_raw = rec.get("page_number")
            if page_raw is None:
                page_raw = rec.get("pageno")
            page_num: int | None = None
            if isinstance(page_raw, int) and not isinstance(page_raw, bool) and page_raw > 0:
                page_num = page_raw
            elif isinstance(page_raw, str) and page_raw.strip().isdigit() and int(page_raw.strip()) > 0:
                page_num = int(page_raw.strip())
            src = cls._first_str(rec, ("source_file", "document", "file", "source")) or rel_path
            loc = cls._first_str(rec, ("locator", "position", "offset"))
            if not loc:
                bbox = rec.get("bbox") or rec.get("rect") or rec.get("rectangle")
                if isinstance(bbox, list) and len(bbox) == 4 and all(isinstance(v, (int, float)) for v in bbox):
                    rect_s = ",".join(f"{float(v):.1f}" for v in bbox)
                    loc = f"page:{page_num};rect:{rect_s}" if page_num else f"rect:{rect_s}"
                else:
                    loc = f"page:{page_num};item:{idx}" if page_num else f"json:item:{idx}"
            raw_tags = rec.get("tags")
            tags = tuple(str(t).strip() for t in raw_tags if str(t).strip()) if isinstance(raw_tags, list) else ()
            outcome.anchors.append(
                InkAnchor(
                    anchor_id=ids.next_id(),
                    source_rel=src,
                    carrier=carrier.value,
                    extractor=extractor_name,
                    page=page_num,
                    locator=f"{rel_path}#{loc}" if src != rel_path else loc,
                    kind=normalize_kind(raw_kind),
                    raw_kind=raw_kind,
                    color=color,
                    verbatim_quote=quote,
                    margin_note=note,
                    tags=tags,
                    evidence_state=EvidenceState.REPORTED.value if quote else EvidenceState.NOT_REPORTED.value,
                )
            )

    @classmethod
    def _harvest_sidecar_aliases_and_meta(
        cls, rel_path: str, payload: dict[str, Any], outcome: HarvestOutcome
    ) -> None:
        aliases = payload.get("aliases")
        if isinstance(aliases, dict):
            for alias_k, target_v in sorted(aliases.items()):
                if isinstance(target_v, str) and target_v.strip():
                    outcome.alias_hints.append(
                        {"file": target_v.strip(), "alias": str(alias_k).strip(), "provenance": rel_path}
                    )
        elif isinstance(aliases, list):
            for entry in aliases:
                if isinstance(entry, dict):
                    fval = cls._first_str(entry, ("canonical", "file", "target", "path"))
                    aval = cls._first_str(entry, ("alias", "old_name", "source"))
                    if fval and aval:
                        outcome.alias_hints.append({"file": fval, "alias": aval, "provenance": rel_path})

        for vkey in ("administrative_notes", "version_notes", "supersessions", "lineage", "relations"):
            vlist = payload.get(vkey)
            if isinstance(vlist, list):
                for item in vlist:
                    if isinstance(item, dict):
                        cls._collect_edge_dict(item, rel_path, outcome)
            elif isinstance(vlist, dict):
                for old_k, new_v in sorted(vlist.items()):
                    if isinstance(new_v, str) and new_v.strip():
                        outcome.supersedes_hints.append(
                            {
                                "older": str(old_k).strip(),
                                "newer": new_v.strip(),
                                "relation": "superseded_by",
                                "provenance": rel_path,
                                "note": "",
                            }
                        )

        meta_blk = payload.get("metadata")
        target_rel = rel_path[:-len(".meta.json")] if rel_path.lower().endswith(".meta.json") else rel_path
        if isinstance(meta_blk, dict):
            for mk, mv in sorted(meta_blk.items()):
                canonical = HEADER_KEY_ALIAS.get(str(mk).strip().lower())
                if canonical and mv is not None and str(mv).strip():
                    outcome.meta_facts.append(
                        MetaFact(canonical, str(mv).strip(), "sidecar", "high", target_rel, f"{rel_path}:metadata.{mk}")
                    )

    @classmethod
    def _collect_edge_dict(cls, item: dict[str, Any], provenance: str, outcome: HarvestOutcome) -> None:
        rel = str(item.get("relation") or item.get("type") or item.get("kind") or "").strip().lower()
        src = cls._first_str(item, ("source_doc", "source", "older_doc", "older", "old", "from"))
        dst = cls._first_str(item, ("target_doc", "target", "newer_doc", "newer", "new", "to"))
        note = cls._first_str(item, ("note", "reason", "detail")) or ""
        if not src or not dst:
            return
        if rel in {"alias", "alias_of", "same_as", "duplicate_of"}:
            outcome.alias_hints.append({"file": dst, "alias": src, "provenance": provenance})
            return
        if "superseded_by" in rel or "replaced_by" in rel or "revised_by" in rel or "older" in item or "older_doc" in item:
            older, newer = src, dst
        elif "supersedes" in rel or "replaces" in rel:
            older, newer = dst, src
        else:
            older, newer = src, dst
        outcome.supersedes_hints.append(
            {
                "older": older,
                "newer": newer,
                "relation": rel or "superseded_by",
                "provenance": provenance,
                "note": note,
            }
        )

    @classmethod
    def parse_csv(
        cls, rel_path: str, raw_text: str, delimiter: str, ids: _AnchorSequence, outcome: HarvestOutcome
    ) -> tuple[str, str | None, str | None]:
        lines = raw_text.splitlines()
        outcome.raw_lines_by_file[rel_path] = lines
        reader = csv.DictReader(io.StringIO(raw_text), delimiter=delimiter)
        if not reader.fieldnames:
            return ("ok", None, None)

        for row_idx, row in enumerate(reader, start=1):
            norm_row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items() if k is not None}
            quote = cls._first_str(norm_row, ("verbatim_quote", "quote", "text", "excerpt", "passage"))
            note = cls._first_str(norm_row, ("note", "comment", "margin_note", "rationale"))
            file_ref = cls._first_str(norm_row, ("source_file", "file", "path", "document")) or rel_path
            if norm_row.get("supersedes"):
                outcome.supersedes_hints.append(
                    {
                        "older": norm_row["supersedes"],
                        "newer": file_ref,
                        "relation": "csv_supersedes",
                        "provenance": f"{rel_path}:row:{row_idx}",
                        "note": note,
                    }
                )
            if norm_row.get("alias") and file_ref != rel_path:
                outcome.alias_hints.append(
                    {"file": file_ref, "alias": norm_row["alias"], "provenance": f"{rel_path}:row:{row_idx}"}
                )
            for mk in ("title", "authors", "author", "year", "doi", "version", "access"):
                if norm_row.get(mk):
                    mapped = HEADER_KEY_ALIAS.get(mk, mk)
                    outcome.meta_facts.append(
                        MetaFact(mapped, norm_row[mk], "csv_table", "high", file_ref, f"{rel_path}:row:{row_idx}")
                    )
            if quote or note:
                page_txt = norm_row.get("page", "")
                page_num = int(page_txt) if page_txt.isdigit() and int(page_txt) > 0 else None
                raw_kind = cls._first_str(norm_row, ("type", "kind", "category")) or "unknown"
                color = cls._first_str(norm_row, ("color", "highlight_color"))
                outcome.anchors.append(
                    InkAnchor(
                        anchor_id=ids.next_id(),
                        source_rel=file_ref,
                        carrier=CarrierKind.CSV.value,
                        extractor="csv_table_reader",
                        page=page_num,
                        locator=f"{rel_path}:row:{row_idx}",
                        kind=normalize_kind(raw_kind),
                        raw_kind=raw_kind,
                        color=color,
                        verbatim_quote=quote,
                        margin_note=note,
                        evidence_state=EvidenceState.REPORTED.value if quote else EvidenceState.NOT_REPORTED.value,
                    )
                )
        return ("ok", None, None)

    @classmethod
    def parse_html(cls, rel_path: str, raw_text: str, ids: _AnchorSequence, outcome: HarvestOutcome) -> None:
        collector = _HtmlClipCollector()
        collector.feed(raw_text)
        outcome.raw_lines_by_file[rel_path] = raw_text.splitlines()
        if collector.title:
            outcome.meta_facts.append(MetaFact("title", collector.title, "html_title", "high", rel_path, "html:title"))
        for mname, mval, mline in collector.meta_pairs:
            canonical = HEADER_KEY_ALIAS.get(mname)
            if canonical:
                outcome.meta_facts.append(
                    MetaFact(canonical, mval, "html_meta", "high", rel_path, f"line:{mline}")
                )
        for idx, sp in enumerate(collector.spans, start=1):
            outcome.anchors.append(
                InkAnchor(
                    anchor_id=ids.next_id(),
                    source_rel=rel_path,
                    carrier=CarrierKind.HTML.value,
                    extractor="html_clipping_parser",
                    page=None,
                    locator=f"line:{sp['line']};html:{sp['tag']}#{idx}",
                    kind=normalize_kind(sp["kind"]),
                    raw_kind=sp["tag"],
                    color=sp["color"],
                    verbatim_quote=sp["quote"],
                    margin_note=sp["note"],
                )
            )

    @classmethod
    def parse_bibtex(cls, rel_path: str, raw_text: str, ids: _AnchorSequence, outcome: HarvestOutcome) -> None:
        outcome.raw_lines_by_file[rel_path] = raw_text.splitlines()
        entry_pat = re.compile(r"@([A-Za-z]+)\s*\{\s*([^,\s]+)\s*,", re.MULTILINE)
        matches = list(entry_pat.finditer(raw_text))
        for idx, em in enumerate(matches):
            end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw_text)
            body = raw_text[em.end() : end_pos]
            cite_key = em.group(2).strip()
            base_line = raw_text[: em.start()].count("\n") + 1
            bib_rec: dict[str, Any] = {
                "key": cite_key,
                "source_file": rel_path,
                "locator": f"line:{base_line}",
            }
            for fm in re.finditer(r"([A-Za-z_][A-Za-z0-9_\-]*)\s*=\s*(?:\{([^{}]*)\}|\"([^\"]*)\"|(\d{4}))", body):
                k = fm.group(1).strip().lower()
                val = (fm.group(2) or fm.group(3) or fm.group(4) or "").strip()
                if not val:
                    continue
                if k in {"author", "title", "journal", "year", "volume", "pages", "doi"}:
                    bib_rec[k] = val
                canonical = HEADER_KEY_ALIAS.get(k)
                if canonical:
                    outcome.meta_facts.append(
                        MetaFact(canonical, val, "bibtex_entry", "high", rel_path, f"bib:{cite_key}:line:{base_line}")
                    )
                elif k in {"annote", "annotation", "note"}:
                    outcome.anchors.append(
                        InkAnchor(
                            anchor_id=ids.next_id(),
                            source_rel=rel_path,
                            carrier=CarrierKind.BIBTEX.value,
                            extractor="bibtex_parser",
                            page=None,
                            locator=f"bib:{cite_key}:line:{base_line}",
                            kind="margin_note",
                            raw_kind=f"bib:{k}",
                            color=None,
                            verbatim_quote=val,
                            margin_note=f"BibTeX entry {cite_key}",
                            tags=(cite_key,),
                        )
                    )
            outcome.bibliography.append(bib_rec)

    @staticmethod
    def _first_str(mapping: dict[str, Any], keys: tuple[str, ...]) -> str | None:
        for k in keys:
            v = mapping.get(k)
            if isinstance(v, str) and v.strip():
                return v.strip()
        return None


class VaultHarvester:
    """Read-only directory inventory, verified preservation copier, and multi-carrier parser."""

    CONTROL_NAMES = {"case.json", "task.md"}

    def __init__(
        self,
        input_dir: Path,
        output_dir: Path,
        control_case_rel: str | None = None,
    ) -> None:
        self.input_dir = input_dir
        self.output_dir = output_dir
        self.preserved_root = output_dir / "preserved_copies"
        self._op_seq = 0
        self.control_names: set[str] = set(self.CONTROL_NAMES)
        if control_case_rel:
            cleaned = control_case_rel.strip().replace("\\", "/").lstrip("./")
            if cleaned:
                self.control_names.add(cleaned)

    def _log(self, outcome: HarvestOutcome, phase: str, target: str, action: str, detail: str) -> None:
        self._op_seq += 1
        outcome.operations.append(
            {"seq": self._op_seq, "phase": phase, "target": target, "action": action, "detail": detail}
        )

    def _iter_sorted_paths(self, outcome: HarvestOutcome) -> Iterator[tuple[str, Path]]:
        if not self.input_dir.is_dir():
            return
        collected: list[tuple[str, Path]] = []
        for root_str, dir_names, file_names in os.walk(self.input_dir, followlinks=False):
            dir_names.sort()
            file_names.sort()
            root_path = Path(root_str)
            rel_dir = root_path.relative_to(self.input_dir)
            if len(rel_dir.parts) > MAX_DIR_DEPTH:
                cap_tag = f"depth_cap:{rel_dir.as_posix()}"
                outcome.caps_triggered.append(cap_tag)
                outcome.skipped.append(
                    {
                        "source_file": rel_dir.as_posix(),
                        "reason": "depth_cap",
                        "recovery": f"Directory depth exceeds limit ({MAX_DIR_DEPTH}); flatten nested paths to inspect.",
                    }
                )
                dir_names[:] = []
                continue
            # Prune hidden and symlinked directories without following them
            kept_dirs: list[str] = []
            for dname in dir_names:
                dp = root_path / dname
                if dname.startswith(".") or dname == "__pycache__":
                    continue
                if dp.is_symlink():
                    collected.append((dp.relative_to(self.input_dir).as_posix(), dp))
                    continue
                kept_dirs.append(dname)
            dir_names[:] = kept_dirs
            visible_files = [fn for fn in file_names if not fn.startswith(".")]
            if not visible_files and not kept_dirs and root_path != self.input_dir:
                outcome.skipped.append(
                    {
                        "source_file": rel_dir.as_posix(),
                        "reason": "empty_directory",
                        "recovery": "Empty subdirectory recorded for transparency; no files to ingest.",
                    }
                )
            for fname in visible_files:
                fp = root_path / fname
                collected.append((fp.relative_to(self.input_dir).as_posix(), fp))
        collected.sort(key=lambda pair: pair[0])
        if len(collected) > MAX_SCAN_FILES:
            outcome.caps_triggered.append(f"file_cap_reached:{len(collected)}>{MAX_SCAN_FILES}")
            for extra_rel, _ in collected[MAX_SCAN_FILES:]:
                outcome.skipped.append(
                    {
                        "source_file": extra_rel,
                        "reason": "file_cap_reached",
                        "recovery": f"Exceeded per-run file inventory ceiling ({MAX_SCAN_FILES}); split batch to inspect remainder.",
                    }
                )
            collected = collected[:MAX_SCAN_FILES]
        yield from collected

    def harvest(self, case_obj: dict[str, Any] | None = None) -> HarvestOutcome:
        outcome = HarvestOutcome()
        ids = _AnchorSequence()
        self.preserved_root.mkdir(parents=True, exist_ok=True)

        if not self.input_dir.is_dir():
            self._log(outcome, "inventory", str(self.input_dir), "missing_dir", "Input directory absent.")
            return outcome

        # Ingest explicit administrative notes / aliases from case.json
        if isinstance(case_obj, dict):
            StructuredExportParser._harvest_sidecar_aliases_and_meta("case.json", case_obj, outcome)

        for rel_path, full_path in self._iter_sorted_paths(outcome):
            if full_path.is_symlink():
                outcome.skipped.append(
                    {
                        "source_file": rel_path,
                        "reason": "symlink_not_followed",
                        "recovery": "Replace symbolic link with regular read-only file if indexing is desired.",
                    }
                )
                self._log(outcome, "inventory", rel_path, "skip_symlink", "Refused to follow symlink.")
                continue

            if rel_path in self.control_names:
                try:
                    outcome.control_hashes[rel_path] = digest_file(full_path)
                except OSError:
                    pass
                continue

            self._process_corpus_file(rel_path, full_path, ids, outcome)

        return outcome

    def _process_corpus_file(
        self, rel_path: str, full_path: Path, ids: _AnchorSequence, outcome: HarvestOutcome
    ) -> None:
        carrier = EXT_TO_CARRIER.get(full_path.suffix.lower(), CarrierKind.UNSUPPORTED)
        try:
            st = full_path.stat()
            size_bytes = int(st.st_size)
            mode_octal = format(stat.S_IMODE(st.st_mode), "04o")
            mtime_ns = int(st.st_mtime_ns)
        except OSError as exc:
            outcome.entries.append(
                CorpusEntry(
                    rel_path=rel_path,
                    size_bytes=0,
                    mode_octal="0000",
                    mtime_ns=0,
                    sha256=None,
                    carrier=carrier.value,
                    extractor="none",
                    readable=False,
                    preserved_copy=None,
                    copy_verified=False,
                    read_truncated=False,
                    status="skipped",
                    diagnostic=f"stat_error:{type(exc).__name__}",
                    recovery_hint="Grant read permission and re-run.",
                )
            )
            outcome.skipped.append({"source_file": rel_path, "reason": f"stat_error:{type(exc).__name__}"})
            return

        # Compute digest and write SHA-256 verified preservation copy
        try:
            src_sha = digest_file(full_path)
            copy_dest = self.preserved_root / Path(rel_path)
            copy_dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(full_path, copy_dest)
            copy_sha = digest_file(copy_dest)
            copy_ok = copy_sha == src_sha
            copy_rel = f"preserved_copies/{rel_path}"
        except OSError as exc:
            outcome.entries.append(
                CorpusEntry(
                    rel_path=rel_path,
                    size_bytes=size_bytes,
                    mode_octal=mode_octal,
                    mtime_ns=mtime_ns,
                    sha256=None,
                    carrier=carrier.value,
                    extractor="none",
                    readable=False,
                    preserved_copy=None,
                    copy_verified=False,
                    read_truncated=False,
                    status="skipped",
                    diagnostic=f"read_or_copy_error:{type(exc).__name__}",
                    recovery_hint="Check filesystem permissions on source and output mounts.",
                )
            )
            outcome.skipped.append({"source_file": rel_path, "reason": f"read_error:{type(exc).__name__}"})
            return

        # Extract medium-confidence filename hints (version token, year)
        self._harvest_filename_hints(rel_path, outcome)

        # Handle empty zero-byte files cleanly
        if size_bytes == 0:
            entry = CorpusEntry(
                rel_path=rel_path,
                size_bytes=0,
                mode_octal=mode_octal,
                mtime_ns=mtime_ns,
                sha256=src_sha,
                carrier=carrier.value,
                extractor="none",
                readable=True,
                preserved_copy=copy_rel,
                copy_verified=copy_ok,
                read_truncated=False,
                status="skipped",
                diagnostic="empty_zero_byte_file",
                recovery_hint="Retained empty file hash; re-export source document if content was lost.",
            )
            outcome.entries.append(entry)
            outcome.skipped.append(
                {"source_file": rel_path, "reason": "empty_zero_byte_file", "preserved_copy": copy_rel}
            )
            outcome.anomalies.append(
                {
                    "source_file": rel_path,
                    "kind": "empty_zero_byte_file",
                    "detail": "File size is 0 bytes.",
                    "recovery": entry.recovery_hint,
                }
            )
            self._log(outcome, "extract", rel_path, "empty_file", "Zero-byte file isolated without fabrication.")
            return

        # Dispatch to carrier parser with explicit size/truncation cap tracking
        extractor = carrier.value
        status = "ok"
        diag: str | None = None
        hint: str | None = None
        line_count = 0
        cap_limit = BINARY_INSPECT_CAP_BYTES if carrier in {CarrierKind.PDF, CarrierKind.DOCX} else TEXT_READ_CAP_BYTES
        read_truncated = size_bytes > cap_limit
        bytes_inspected = min(size_bytes, cap_limit)
        if read_truncated:
            outcome.caps_triggered.append(f"read_truncated:{rel_path}")
            outcome.uncertainties.append(
                {
                    "kind": "read_truncated",
                    "item": rel_path,
                    "detail": f"File size {size_bytes} B exceeds inspection cap ({cap_limit} B); inspected prefix {bytes_inspected} B only.",
                    "resolution": "read_truncated=true; excluded from duplicate/version fingerprinting while preserving full raw copy.",
                }
            )

        def _read_bounded_text(fp: Path) -> str:
            with fp.open("rb") as fh:
                blob = fh.read(cap_limit)
            return blob.decode("utf-8-sig", errors="replace")

        match carrier:
            case CarrierKind.MARKDOWN | CarrierKind.TEXT:
                raw_txt = _read_bounded_text(full_path)
                lines = MarkdownTextParser.parse(rel_path, raw_txt, carrier, ids, outcome)
                line_count = len(lines)
                extractor = "markdown_text_parser"
            case CarrierKind.JSON:
                raw_txt = _read_bounded_text(full_path)
                status, diag, hint = StructuredExportParser.parse_json(rel_path, raw_txt, ids, outcome)
                line_count = len(raw_txt.splitlines())
                extractor = "json_export_reader"
            case CarrierKind.JSONL:
                raw_txt = _read_bounded_text(full_path)
                status, diag, hint = StructuredExportParser.parse_jsonl(rel_path, raw_txt, ids, outcome)
                line_count = len(raw_txt.splitlines())
                extractor = "jsonl_export_reader"
            case CarrierKind.YAML:
                raw_txt = _read_bounded_text(full_path)
                status, diag, hint = StructuredExportParser.parse_yaml(rel_path, raw_txt, ids, outcome)
                line_count = len(raw_txt.splitlines())
                extractor = "yaml_sidecar_reader"
            case CarrierKind.CSV:
                raw_txt = _read_bounded_text(full_path)
                delim = "\t" if full_path.suffix.lower() == ".tsv" else ","
                status, diag, hint = StructuredExportParser.parse_csv(rel_path, raw_txt, delim, ids, outcome)
                line_count = len(raw_txt.splitlines())
                extractor = "csv_table_reader"
            case CarrierKind.HTML:
                raw_txt = _read_bounded_text(full_path)
                StructuredExportParser.parse_html(rel_path, raw_txt, ids, outcome)
                line_count = len(raw_txt.splitlines())
                extractor = "html_clipping_parser"
            case CarrierKind.BIBTEX:
                raw_txt = _read_bounded_text(full_path)
                StructuredExportParser.parse_bibtex(rel_path, raw_txt, ids, outcome)
                line_count = len(raw_txt.splitlines())
                extractor = "bibtex_parser"
            case CarrierKind.DOCX:
                status, diag, hint = DocxOoxmlParser.parse(rel_path, full_path, ids, outcome)
                line_count = len(outcome.raw_lines_by_file.get(rel_path, ()))
                extractor = "stdlib_ooxml_parser"
            case CarrierKind.PDF:
                extractor, status, diag, hint = PdfCarrierParser.parse(rel_path, full_path, ids, outcome)
                line_count = len(outcome.raw_lines_by_file.get(rel_path, ()))
            case _:
                status = "skipped"
                diag = f"unsupported_extension:{full_path.suffix.lower() or 'none'}"
                hint = "Binary or unsupported carrier preserved verbatim; no OCR or content invention performed."
                extractor = "preserve_only"

        entry = CorpusEntry(
            rel_path=rel_path,
            size_bytes=size_bytes,
            mode_octal=mode_octal,
            mtime_ns=mtime_ns,
            sha256=src_sha,
            carrier=carrier.value,
            extractor=extractor,
            readable=True,
            preserved_copy=copy_rel,
            copy_verified=copy_ok,
            read_truncated=read_truncated,
            status=status,
            diagnostic=diag,
            recovery_hint=hint,
            line_count=line_count,
            bytes_inspected=bytes_inspected,
        )
        outcome.entries.append(entry)
        if status != "ok":
            outcome.skipped.append(
                {"source_file": rel_path, "reason": diag or status, "preserved_copy": copy_rel, "recovery": hint}
            )
            outcome.anomalies.append(
                {"source_file": rel_path, "kind": diag or status, "detail": hint or status, "recovery": hint}
            )
        self._log(outcome, "extract", rel_path, status, f"carrier={carrier.value} sha256={src_sha[:12]} copy_ok={copy_ok}")

    @staticmethod
    def _harvest_filename_hints(rel_path: str, outcome: HarvestOutcome) -> None:
        stem = Path(rel_path).stem
        vm = RE_FILENAME_VER.search(stem)
        if vm:
            outcome.meta_facts.append(
                MetaFact("version_hint", vm.group(1).lower(), "filename_pattern", "medium", rel_path, "filename")
            )
        ym = RE_FILENAME_YEAR.search(stem)
        if ym:
            outcome.meta_facts.append(
                MetaFact("year", ym.group(1), "filename_pattern", "medium", rel_path, "filename")
            )
