"""Clean-room read-only corpus inventory, SHA-256 copy preservation, metadata provenance, and multi-carrier extraction."""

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
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, NamedTuple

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

EXCLUDE_ROOT_FILES = frozenset({"case.json", "task.md"})
MAX_SCAN_DEPTH = 32
MAX_SCAN_FILES = 500
MAX_TEXT_READ_BYTES = 4 * 1024 * 1024
HASH_CHUNK_BYTES = 1024 * 1024

CARRIER_BY_EXT: dict[str, str] = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".doc": "legacy_doc",
    ".md": "markdown",
    ".markdown": "markdown",
    ".txt": "text",
    ".text": "text",
    ".html": "html",
    ".htm": "html",
    ".json": "json",
    ".jsonl": "jsonl",
    ".ndjson": "jsonl",
    ".csv": "csv",
    ".tsv": "tsv",
    ".bib": "bibtex",
    ".yaml": "yaml",
    ".yml": "yaml",
}

PDF_SUBTYPE_NORM: dict[str, str] = {
    "highlight": "highlight",
    "underline": "underline",
    "strikeout": "strikeout",
    "squiggly": "squiggly",
    "text": "margin_note",
    "freetext": "freetext",
    "ink": "handwritten_ink",
    "square": "square",
    "popup": "margin_note",
}

PROVENANCE_PRIORITY: dict[str, tuple[int, str]] = {
    "sidecar": (5, "high"),
    "metadata_table": (4, "high"),
    "case_json": (3, "high"),
    "content": (2, "medium"),
    "filename": (1, "low"),
    "null": (0, "0"),
}

MD_HIGHLIGHT_RE = re.compile(r"==([^=\n]{3,}?)==")
MD_MARK_RE = re.compile(r"<mark[^>]*>(.*?)</mark>", re.I | re.S)
MD_MARGIN_RE = re.compile(
    r"(?:【批注[:：]\s*([^】]+?)】|\[(?:NOTE|MARGIN|批注)[:：]\s*([^\]]+?)\]|<!--\s*(?:note|comment)[:：]\s*(.*?)-->)",
    re.I,
)
DOI_PATTERN = re.compile(r"\b(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)\b")
YEAR_PATTERN = re.compile(r"\b(19[5-9]\d|20[0-3]\d)\b")
BIB_ENTRY_RE = re.compile(r"@(\w+)\s*\{\s*([^,\s]+)\s*,(.*?)\n\}", re.S)
BIB_FIELD_RE = re.compile(r"(\w+)\s*=\s*(?:\{([^{}]*)\}|\"([^\"]*)\"|(\d+))")
W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

ADMIN_DIRECTIVE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "supersedes",
        re.compile(
            r"(?:this\s+file|current\s+file|本文件|此版本)?\s*(?:supersedes|replaces|取代|替代)\s+[`'\"]?([A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,8})[`'\"]?",
            re.I,
        ),
    ),
    (
        "superseded_by",
        re.compile(
            r"(?:superseded\s+by|replaced\s+by|deprecated\s+in\s+favor\s+of|被\s*[`'\"]?([A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,8})[`'\"]?\s*(?:取代|替代))\s*[`'\"]?([A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,8})?[`'\"]?",
            re.I,
        ),
    ),
    (
        "alias_of",
        re.compile(
            r"(?:alias\s+of|duplicate\s+of|same\s+as|别名|副本(?:为|自))\s*[:：]?\s*[`'\"]?([A-Za-z0-9_.\-/]+\.[A-Za-z0-9]{1,8})[`'\"]?",
            re.I,
        ),
    ),
)


class FileSnapshot(NamedTuple):
    doc_id: str
    rel_path: str
    size_bytes: int
    mtime_ns: int
    mode_octal: str
    readable: bool
    sha256: str | None
    sha8: str
    carrier: str
    depth: int
    read_truncated: bool
    bytes_read: int
    health: str
    extractor: str
    quarantine_reason: str
    recovery_step: str
    bucket: str = "active"
    copy_rel: str = ""
    copy_verified: bool = False
    annotation_count: int = 0
    work_id: str = ""
    version_role: str = "standalone"


class MarginItem(NamedTuple):
    annotation_id: str
    source_file: str
    source_sha8: str
    carrier: str
    extractor: str
    annot_type: str
    color: Any
    page: int | None
    locator: str | None
    quote: str | None
    note: str | None
    author: str | None
    work_id: str = ""
    version_continuity: str = "standalone"


class DirectiveEdge(NamedTuple):
    kind: str  # "supersedes" | "alias"
    src_ref: str
    dst_ref: str
    evidence_file: str
    basis: str
    note: str


class ExtractBundle(NamedTuple):
    files: list[FileSnapshot]
    annotations: list[MarginItem]
    directives: list[DirectiveEdge]
    unresolved: list[dict[str, Any]]
    skipped: list[dict[str, Any]]
    metadata_records: list[dict[str, Any]]
    doc_lines: dict[str, list[str]]
    bib_entries: list[dict[str, Any]]
    corpus_dois: list[str]
    scan_caps: list[str]


class _ClipHTMLParser(HTMLParser):
    """Pure-stdlib HTML extractor preserving mark/blockquote/aside/ins/del & meta tags."""

    TARGET_TAGS = frozenset({"mark", "blockquote", "aside", "ins", "del"})
    TAG_TO_TYPE = {
        "mark": "highlight",
        "blockquote": "quote",
        "aside": "margin_note",
        "ins": "underline",
        "del": "strikeout",
    }

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._stack: list[str] = []
        self._buf: list[str] = []
        self._in_title = False
        self.title = ""
        self.meta: dict[str, str] = {}
        self.blocks: list[tuple[str, str]] = []
        self.plain_lines: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low = tag.lower()
        if low == "title":
            self._in_title = True
        elif low == "meta":
            ad = {k.lower(): (v or "").strip() for k, v in attrs if k}
            nm = ad.get("name") or ad.get("property") or ""
            ct = ad.get("content") or ""
            if nm and ct:
                self.meta[nm.lower()] = ct
        elif low in self.TARGET_TAGS:
            self._stack.append(low)
            self._buf = []

    def handle_endtag(self, tag: str) -> None:
        low = tag.lower()
        if low == "title":
            self._in_title = False
        elif self._stack and self._stack[-1] == low:
            self._stack.pop()
            text = re.sub(r"\s+", " ", "".join(self._buf)).strip()
            self._buf = []
            if len(text) >= 3:
                self.blocks.append((self.TAG_TO_TYPE[low], text))

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self.title += data
        if self._stack:
            self._buf.append(data)
        cleaned = re.sub(r"\s+", " ", data).strip()
        if len(cleaned) >= 12:
            self.plain_lines.append(cleaned)


def stream_sha256(path: Path) -> str | None:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(HASH_CHUNK_BYTES)
                if not chunk:
                    break
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _diagnose_file(path: Path, carrier: str, size_bytes: int, readable: bool) -> tuple[str, str, str]:
    """Return (health, quarantine_reason, recovery_step) using structural match/case."""
    if not readable:
        return (
            "unreadable",
            "文件权限受限或无法读取字节流。",
            "检查源文件系统只读权限，向资料提供方重新获取可读副本后重跑盘点。",
        )
    if size_bytes == 0:
        return (
            "zero_byte",
            "文件字节数为 0（空文件或下载中断产生的占位存根）。",
            "核对上游下载记录或原始扫描归档，重新导出非空原件后纳入资料库；当前严禁臆造正文。",
        )
    match carrier:
        case "legacy_doc":
            return (
                "unsupported_binary",
                "检测到旧版二进制 .doc 格式，离线无外部转码依赖时无法安全解析批注层。",
                "在源端使用办公软件另存为开放 OOXML (.docx) 格式后重新执行离线抽取。",
            )
        case "pdf":
            try:
                head = path.read_bytes()[:4096]
            except OSError:
                return ("unreadable", "无法读取 PDF 头部字节。", "修复读取权限后重试。")
            if b"%PDF-" not in head[:1024]:
                return (
                    "corrupt_pdf",
                    "缺少标准 %PDF- 文件头，疑似截断或扩展名误标。",
                    "重新下载原 PDF 或核查文件真实 MIME 类型，切勿强行编造页码与批注。",
                )
            raw_tail = path.read_bytes()[:262144]
            if b"/Encrypt" in raw_tail:
                return (
                    "encrypted_pdf",
                    "PDF 包含 /Encrypt 加密字典，离线只读模式下无解密口令。",
                    "向版权或资料管理者申请授权解密版本后重新抽取批注。",
                )
            return ("healthy", "", "")
        case "docx":
            try:
                with zipfile.ZipFile(path, "r") as zf:
                    names = set(zf.namelist())
                    if "word/document.xml" not in names:
                        return (
                            "corrupt_docx",
                            "ZIP 归档缺少核心部件 word/document.xml。",
                            "使用原 Word 文档重新保存为标准 .docx 包后重试。",
                        )
            except (zipfile.BadZipFile, OSError):
                return (
                    "corrupt_docx",
                    "文件不是有效的 OOXML ZIP 容器，疑似传输截断或损坏。",
                    "核对原始文档备份并重新导出完整 .docx 后再执行解析。",
                )
            return ("healthy", "", "")
        case "json" | "jsonl":
            try:
                raw_txt = path.read_text(encoding="utf-8-sig")
            except OSError:
                return ("unreadable", "JSON 文件读取失败。", "修复文件权限后重试。")
            stripped = raw_txt.strip()
            if not stripped:
                return ("zero_byte", "JSON 文件仅含空白字符。", "重新导出非空 JSON 批注文件。")
            try:
                json.loads(stripped)
                return ("healthy", "", "")
            except json.JSONDecodeError as exc:
                lines = [ln.strip() for ln in stripped.splitlines() if ln.strip()]
                if lines:
                    jsonl_ok = True
                    for ln in lines:
                        try:
                            obj = json.loads(ln)
                            if not isinstance(obj, dict):
                                jsonl_ok = False
                                break
                        except json.JSONDecodeError:
                            jsonl_ok = False
                            break
                    if jsonl_ok:
                        return ("healthy", "", "")
                return (
                    "corrupt_json",
                    f"JSON 语法解析失败（第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}），疑似导出截断。",
                    "保留当前损坏副本于隔离区，从原始阅读器或上游系统重新导出完整 UTF-8 JSON，严禁补写截断内容。",
                )
        case _:
            return ("healthy", "", "")


def scan_readonly_tree(input_dir: Path) -> tuple[list[FileSnapshot], list[dict[str, Any]], list[str]]:
    """Deterministic explicit-stack DFS traversal honoring symlink, depth, and file caps."""
    snapshots: list[FileSnapshot] = []
    skipped: list[dict[str, Any]] = []
    caps: list[str] = []
    if not input_dir.is_dir():
        return snapshots, skipped, caps

    stack: list[tuple[Path, int]] = [(input_dir, 0)]
    doc_seq = 0
    while stack:
        cur_dir, depth = stack.pop()
        if depth > MAX_SCAN_DEPTH:
            caps.append(f"depth_cap:{cur_dir.relative_to(input_dir).as_posix()}")
            skipped.append(
                {
                    "path": cur_dir.relative_to(input_dir).as_posix(),
                    "reason": "depth_cap",
                    "detail": f"目录深度超过上限 {MAX_SCAN_DEPTH}",
                }
            )
            continue
        try:
            children = sorted(cur_dir.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            skipped.append(
                {
                    "path": cur_dir.relative_to(input_dir).as_posix() if cur_dir != input_dir else ".",
                    "reason": "unreadable_directory",
                    "detail": type(exc).__name__,
                }
            )
            continue

        if cur_dir != input_dir and not children:
            skipped.append(
                {
                    "path": cur_dir.relative_to(input_dir).as_posix(),
                    "reason": "empty_directory",
                    "detail": "空目录已登记跳过",
                }
            )
            continue

        subdirs: list[tuple[Path, int]] = []
        for child in children:
            rel = child.relative_to(input_dir).as_posix()
            if child.is_symlink():
                skipped.append({"path": rel, "reason": "symlink", "detail": "只读安全策略不跟随符号链接"})
                continue
            if child.is_dir():
                if child.name == "__pycache__":
                    continue
                subdirs.append((child, depth + 1))
                continue
            if not child.is_file():
                continue
            if depth == 0 and child.name in EXCLUDE_ROOT_FILES:
                continue
            if len(snapshots) >= MAX_SCAN_FILES:
                if "file_cap_reached" not in caps:
                    caps.append("file_cap_reached")
                skipped.append({"path": rel, "reason": "file_cap_reached", "detail": f"超出文件上限 {MAX_SCAN_FILES}"})
                continue

            doc_seq += 1
            try:
                st = child.stat()
                size_bytes = int(st.st_size)
                mtime_ns = int(st.st_mtime_ns)
                mode_octal = oct(stat.S_IMODE(st.st_mode))
            except OSError:
                size_bytes, mtime_ns, mode_octal = 0, 0, "0o000"

            sha = stream_sha256(child)
            readable = sha is not None
            ext = child.suffix.lower()
            carrier = CARRIER_BY_EXT.get(ext, "other")
            truncated = carrier != "pdf" and size_bytes > MAX_TEXT_READ_BYTES
            bytes_read = min(size_bytes, MAX_TEXT_READ_BYTES) if truncated else size_bytes
            health, q_reason, rec_step = _diagnose_file(child, carrier, size_bytes, readable)
            extractor = _default_extractor_label(carrier, health)
            snapshots.append(
                FileSnapshot(
                    doc_id=f"F{doc_seq:03d}",
                    rel_path=rel,
                    size_bytes=size_bytes,
                    mtime_ns=mtime_ns,
                    mode_octal=mode_octal,
                    readable=readable,
                    sha256=sha,
                    sha8=(sha[:8] if sha else "unreadable"),
                    carrier=carrier,
                    depth=depth + 1,
                    read_truncated=truncated,
                    bytes_read=bytes_read,
                    health=health,
                    extractor=extractor,
                    quarantine_reason=q_reason,
                    recovery_step=rec_step,
                )
            )
        for sd in reversed(subdirs):
            stack.append(sd)

    snapshots.sort(key=lambda s: s.rel_path)
    reindexed = [s._replace(doc_id=f"F{idx:03d}") for idx, s in enumerate(snapshots, start=1)]
    return reindexed, skipped, caps


def _default_extractor_label(carrier: str, health: str) -> str:
    if health != "healthy":
        return f"quarantine:{health}"
    match carrier:
        case "pdf":
            if fitz is not None:
                return "pdf:fitz_dualcol"
            if pypdf is not None:
                return "pdf:pypdf_fallback"
            return "pdf:stdlib_flatedecode"
        case "docx":
            return "docx:stdlib_ooxml"
        case "markdown" | "text":
            return "text:markdown_anchors"
        case "html":
            return "html:stdlib_parser"
        case "json" | "jsonl":
            return "json:structured_export"
        case "csv" | "tsv":
            return "csv:table_reader"
        case "bibtex":
            return "bibtex:regex_parser"
        case "yaml":
            return "yaml:pyyaml" if yaml is not None else "yaml:stdlib_kv"
        case _:
            return "unsupported_extension"


def _read_bounded_text(path: Path, cap: int = MAX_TEXT_READ_BYTES) -> str:
    try:
        with path.open("rb") as fh:
            raw = fh.read(cap)
        return raw.decode("utf-8-sig", errors="replace")
    except OSError:
        return ""


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    fm_block, body = parts[1], parts[2]
    meta: dict[str, str] = {}
    for line in fm_block.splitlines():
        if ":" in line:
            k, v = line.split(":", 1)
            ks, vs = k.strip().lower(), v.strip().strip("'\"")
            if ks and vs:
                meta[ks] = vs
    return meta, body


def _scan_prose_directives(rel_path: str, text: str) -> list[DirectiveEdge]:
    out: list[DirectiveEdge] = []
    for line in text.splitlines():
        ln = line.strip()
        if not ln:
            continue
        for kind, pat in ADMIN_DIRECTIVE_PATTERNS:
            m = pat.search(ln)
            if not m:
                continue
            target = next((g for g in m.groups() if g), "")
            if not target:
                continue
            match kind:
                case "supersedes":
                    out.append(DirectiveEdge("supersedes", target, rel_path, rel_path, "admin_prose_note", ln[:160]))
                case "superseded_by":
                    out.append(DirectiveEdge("supersedes", rel_path, target, rel_path, "admin_prose_note", ln[:160]))
                case "alias_of":
                    out.append(DirectiveEdge("alias", rel_path, target, rel_path, "admin_prose_alias", ln[:160]))
    return out


def _fitz_column_split(words: list[tuple[Any, ...]], page_width: float) -> tuple[bool, float]:
    if len(words) < 12 or page_width <= 0:
        return False, page_width / 2.0
    mid = page_width / 2.0
    left = sum(1 for w in words if float(w[2]) < mid + 4.0)
    right = sum(1 for w in words if float(w[0]) > mid - 4.0)
    cross = sum(1 for w in words if float(w[0]) < mid - 12.0 and float(w[2]) > mid + 12.0)
    is_dual = left >= 5 and right >= 5 and (cross / max(len(words), 1)) < 0.12
    return is_dual, mid


def _extract_pdf(
    path: Path, entry: FileSnapshot
) -> tuple[list[MarginItem], list[dict[str, Any]], list[str], dict[str, str]]:
    items: list[MarginItem] = []
    unresolved: list[dict[str, Any]] = []
    lines: list[str] = []
    meta_content: dict[str, str] = {}

    if fitz is not None:
        try:
            doc = fitz.open(str(path))
            if getattr(doc, "is_encrypted", False):
                unresolved.append(
                    {
                        "kind": "encrypted_pdf",
                        "source_file": entry.rel_path,
                        "locator": None,
                        "detail": "PDF 加密受限，无法读取批注或文本层。",
                    }
                )
                doc.close()
                return items, unresolved, lines, meta_content

            pmeta = doc.metadata or {}
            if pmeta.get("title"):
                meta_content["title"] = str(pmeta["title"]).strip()
            if pmeta.get("author"):
                meta_content["author"] = str(pmeta["author"]).strip()

            found_annots = 0
            for p_idx, page in enumerate(doc, start=1):
                page_txt = page.get_text("text") or ""
                for ln in page_txt.splitlines():
                    s = ln.strip()
                    if len(s) >= 12:
                        lines.append(s)
                words = page.get_text("words") or []
                is_dual, mid_x = _fitz_column_split(words, float(page.rect.width))
                annots = list(page.annots() or [])
                for annot in annots:
                    found_annots += 1
                    raw_sub = (annot.type[1] if annot.type and len(annot.type) > 1 else "unknown") or "unknown"
                    norm_type = PDF_SUBTYPE_NORM.get(raw_sub.lower(), raw_sub.lower() or "unknown")
                    rect = annot.rect
                    loc = f"page:{p_idx};rect:{rect.x0:.1f},{rect.y0:.1f},{rect.x1:.1f},{rect.y1:.1f}"
                    colors = annot.colors or {}
                    color_val = colors.get("stroke") or colors.get("fill") or None
                    info = annot.info or {}
                    note_txt = (info.get("content") or "").strip() or None
                    author_txt = (info.get("title") or "").strip() or None

                    quote_txt: str | None = None
                    if norm_type == "handwritten_ink":
                        unresolved.append(
                            {
                                "kind": "handwritten_ink_no_ocr",
                                "source_file": entry.rel_path,
                                "locator": loc,
                                "detail": f"第 {p_idx} 页检测到手写墨迹标注，按规程不猜测 OCR 文字，quote 置为 null。",
                            }
                        )
                    else:
                        annot_mid = (rect.x0 + rect.x1) / 2.0
                        matched: list[tuple[float, float, str]] = []
                        for w in words:
                            wx0, wy0, wx1, wy1, wtxt = float(w[0]), float(w[1]), float(w[2]), float(w[3]), str(w[4])
                            if is_dual:
                                if annot_mid < mid_x and wx0 > mid_x + 4.0:
                                    continue
                                if annot_mid >= mid_x and wx1 < mid_x - 4.0:
                                    continue
                            ov_x = min(rect.x1, wx1) - max(rect.x0, wx0)
                            ov_y = min(rect.y1, wy1) - max(rect.y0, wy0)
                            if ov_x > -2.0 and ov_y > -2.0:
                                matched.append((round(wy0 / 4.0), wx0, wtxt))
                        if matched:
                            matched.sort(key=lambda t: (t[0], t[1]))
                            quote_txt = " ".join(t[2] for t in matched).strip() or None
                        elif not note_txt:
                            unresolved.append(
                                {
                                    "kind": "annotation_without_text_layer",
                                    "source_file": entry.rel_path,
                                    "locator": loc,
                                    "detail": f"第 {p_idx} 页批注区域未重叠文本层词框，quote 保留 null。",
                                }
                            )
                        else:
                            unresolved.append(
                                {
                                    "kind": "annotation_without_text_layer",
                                    "source_file": entry.rel_path,
                                    "locator": loc,
                                    "detail": f"第 {p_idx} 页批注含评注文本但底层无文本词框，quote 保留 null。",
                                }
                            )

                    if quote_txt or note_txt or norm_type == "handwritten_ink":
                        items.append(
                            MarginItem(
                                annotation_id="",
                                source_file=entry.rel_path,
                                source_sha8=entry.sha8,
                                carrier="pdf",
                                extractor="pdf:fitz_dualcol",
                                annot_type=norm_type,
                                color=color_val,
                                page=p_idx,
                                locator=loc,
                                quote=quote_txt,
                                note=note_txt,
                                author=author_txt,
                            )
                        )
            doc.close()
            if found_annots == 0:
                unresolved.append(
                    {
                        "kind": "pdf_without_annotation_objects",
                        "source_file": entry.rel_path,
                        "locator": None,
                        "detail": "PDF 文档未包含原生注释字典对象，未伪造批注。",
                    }
                )
            return items, unresolved, lines, meta_content
        except Exception as exc:  # noqa: BLE001
            unresolved.append(
                {
                    "kind": "pdf_fitz_fallback",
                    "source_file": entry.rel_path,
                    "locator": None,
                    "detail": f"fitz 解析异常({type(exc).__name__})，已切换回退扫描。",
                }
            )

    if pypdf is not None:
        try:
            reader = pypdf.PdfReader(str(path))
            found = 0
            for p_idx, page in enumerate(reader.pages, start=1):
                txt = page.extract_text() or ""
                for ln in txt.splitlines():
                    if len(ln.strip()) >= 12:
                        lines.append(ln.strip())
                annots = page.get("/Annots") or []
                for ref in annots:
                    obj = ref.get_object() if hasattr(ref, "get_object") else ref
                    if not isinstance(obj, dict):
                        continue
                    raw_sub = str(obj.get("/Subtype") or "").lstrip("/")
                    norm_type = PDF_SUBTYPE_NORM.get(raw_sub.lower(), raw_sub.lower() or "unknown")
                    rect = obj.get("/Rect")
                    loc = (
                        f"page:{p_idx};rect:{','.join(f'{float(x):.1f}' for x in rect[:4])}"
                        if isinstance(rect, list) and len(rect) >= 4
                        else f"page:{p_idx}"
                    )
                    note_txt = str(obj.get("/Contents") or "").strip() or None
                    author_txt = str(obj.get("/T") or "").strip() or None
                    col = obj.get("/C")
                    color_val = [round(float(x), 3) for x in col] if isinstance(col, list) else None
                    found += 1
                    unresolved.append(
                        {
                            "kind": "annotation_without_text_layer",
                            "source_file": entry.rel_path,
                            "locator": loc,
                            "detail": "pypdf 回退模式不进行坐标重排猜测，quote 保留 null。",
                        }
                    )
                    items.append(
                        MarginItem(
                            annotation_id="",
                            source_file=entry.rel_path,
                            source_sha8=entry.sha8,
                            carrier="pdf",
                            extractor="pdf:pypdf_fallback",
                            annot_type=norm_type,
                            color=color_val,
                            page=p_idx,
                            locator=loc,
                            quote=None,
                            note=note_txt,
                            author=author_txt,
                        )
                    )
            if found == 0:
                unresolved.append(
                    {
                        "kind": "pdf_without_annotation_objects",
                        "source_file": entry.rel_path,
                        "locator": None,
                        "detail": "PDF 文档未检测到原生注释对象。",
                    }
                )
            return items, unresolved, lines, meta_content
        except Exception:  # noqa: BLE001
            pass

    # Pure stdlib FlateDecode PDF annotation dictionary fallback
    try:
        raw_bytes = path.read_bytes()
    except OSError:
        return items, unresolved, lines, meta_content
    blob_parts = [raw_bytes]
    for sm in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", raw_bytes, re.S):
        try:
            blob_parts.append(zlib.decompress(sm.group(1)))
        except zlib.error:
            pass
    merged = b"\n".join(blob_parts).decode("latin-1", errors="ignore")
    dict_pat = re.compile(
        r"<<[^{}]{0,1500}/Subtype\s*/(Highlight|Underline|StrikeOut|Squiggly|Text|FreeText|Ink|Square)[^{}]{0,1500}>>",
        re.S,
    )
    for m in dict_pat.finditer(merged):
        blk = m.group(0)
        norm_type = PDF_SUBTYPE_NORM.get(m.group(1).lower(), "unknown")
        rm = re.search(r"/Rect\s*\[\s*([^\]]+)\]", blk)
        loc = None
        if rm:
            nums = re.findall(r"[-+]?\d+(?:\.\d+)?", rm.group(1))
            if len(nums) >= 4:
                loc = f"rect:{','.join(nums[:4])}"
        cm = re.search(r"/Contents\s*\(([^)]{1,400})\)", blk)
        tm = re.search(r"/T\s*\(([^)]{1,120})\)", blk)
        col_m = re.search(r"/C\s*\[\s*([^\]]+)\]", blk)
        color_val = [round(float(x), 3) for x in re.findall(r"[-+]?\d+(?:\.\d+)?", col_m.group(1))[:4]] if col_m else None
        note_txt = cm.group(1).strip() if cm else None
        author_txt = tm.group(1).strip() if tm else None
        unresolved.append(
            {
                "kind": "annotation_without_text_layer",
                "source_file": entry.rel_path,
                "locator": loc,
                "detail": "纯标准库 PDF 字典扫描无法安全还原文本坐标层，quote 与缺失页码均保持 null。",
            }
        )
        items.append(
            MarginItem(
                annotation_id="",
                source_file=entry.rel_path,
                source_sha8=entry.sha8,
                carrier="pdf",
                extractor="pdf:stdlib_flatedecode",
                annot_type=norm_type,
                color=color_val,
                page=None,
                locator=loc,
                quote=None,
                note=note_txt,
                author=author_txt,
            )
        )
    if not items:
        unresolved.append(
            {
                "kind": "pdf_without_annotation_objects",
                "source_file": entry.rel_path,
                "locator": None,
                "detail": "未在 PDF 字节流中发现注释字典对象。",
            }
        )
    return items, unresolved, lines, meta_content


def _extract_docx(
    path: Path, entry: FileSnapshot
) -> tuple[list[MarginItem], list[dict[str, Any]], list[str], dict[str, str]]:
    items: list[MarginItem] = []
    unresolved: list[dict[str, Any]] = []
    lines: list[str] = []
    meta_content: dict[str, str] = {}

    with zipfile.ZipFile(path, "r") as zf:
        names = set(zf.namelist())
        if "docProps/core.xml" in names:
            try:
                core_root = ET.fromstring(zf.read("docProps/core.xml"))
                for elem in core_root.iter():
                    tag_local = elem.tag.split("}")[-1].lower()
                    if tag_local in ("title", "creator") and (elem.text or "").strip():
                        key = "author" if tag_local == "creator" else "title"
                        meta_content[key] = elem.text.strip()
            except ET.ParseError:
                pass

        comments_map: dict[str, tuple[str | None, str]] = {}
        if "word/comments.xml" in names:
            try:
                croot = ET.fromstring(zf.read("word/comments.xml"))
                for cm in croot.iter(f"{W_NS}comment"):
                    cid = cm.attrib.get(f"{W_NS}id", "")
                    author = cm.attrib.get(f"{W_NS}author")
                    txt = "".join(t.text or "" for t in cm.iter(f"{W_NS}t")).strip()
                    if cid and txt:
                        comments_map[cid] = (author, txt)
            except ET.ParseError:
                pass

        doc_root = ET.fromstring(zf.read("word/document.xml"))
        active_cids: list[str] = []
        cid_quotes: dict[str, list[str]] = {}
        cid_para: dict[str, int] = {}

        for p_idx, para in enumerate(doc_root.iter(f"{W_NS}p"), start=1):
            para_full: list[str] = []
            styled_runs: list[tuple[str, str | None, str]] = []
            for node in para.iter():
                if node.tag == f"{W_NS}commentRangeStart":
                    cid = node.attrib.get(f"{W_NS}id", "")
                    if cid and cid not in active_cids:
                        active_cids.append(cid)
                        cid_para.setdefault(cid, p_idx)
                elif node.tag == f"{W_NS}commentRangeEnd":
                    cid = node.attrib.get(f"{W_NS}id", "")
                    if cid in active_cids:
                        active_cids.remove(cid)
                elif node.tag == f"{W_NS}r":
                    rtxt = "".join(t.text or "" for t in node.findall(f"{W_NS}t"))
                    if not rtxt:
                        continue
                    para_full.append(rtxt)
                    for cid in active_cids:
                        cid_quotes.setdefault(cid, []).append(rtxt)
                    rpr = node.find(f"{W_NS}rPr")
                    if rpr is not None:
                        hl = rpr.find(f"{W_NS}highlight")
                        ul = rpr.find(f"{W_NS}u")
                        st = rpr.find(f"{W_NS}strike")
                        if hl is not None:
                            styled_runs.append(("highlight", hl.attrib.get(f"{W_NS}val"), rtxt))
                        elif ul is not None and ul.attrib.get(f"{W_NS}val", "single") != "none":
                            styled_runs.append(("underline", None, rtxt))
                        elif st is not None:
                            styled_runs.append(("strikeout", None, rtxt))

            joined_para = "".join(para_full).strip()
            if len(joined_para) >= 12:
                lines.append(joined_para)

            # Group contiguous styled runs in the same paragraph
            if styled_runs:
                cur_t, cur_c, cur_buf = styled_runs[0][0], styled_runs[0][1], [styled_runs[0][2]]
                for st_t, st_c, st_txt in styled_runs[1:]:
                    if st_t == cur_t and st_c == cur_c:
                        cur_buf.append(st_txt)
                    else:
                        q = "".join(cur_buf).strip()
                        if len(q) >= 3:
                            items.append(
                                MarginItem(
                                    "", entry.rel_path, entry.sha8, "docx", "docx:stdlib_ooxml",
                                    cur_t, cur_c, None, f"para:{p_idx}", q, None, None
                                )
                            )
                        cur_t, cur_c, cur_buf = st_t, st_c, [st_txt]
                q = "".join(cur_buf).strip()
                if len(q) >= 3:
                    items.append(
                        MarginItem(
                            "", entry.rel_path, entry.sha8, "docx", "docx:stdlib_ooxml",
                            cur_t, cur_c, None, f"para:{p_idx}", q, None, None
                        )
                    )

        for cid, (author, ctext) in comments_map.items():
            q = "".join(cid_quotes.get(cid, [])).strip() or None
            pnum = cid_para.get(cid)
            loc = f"comment_id:{cid};para:{pnum}" if pnum else f"comment_id:{cid}"
            items.append(
                MarginItem(
                    "", entry.rel_path, entry.sha8, "docx", "docx:stdlib_ooxml",
                    "margin_note", None, None, loc, q, ctext, author
                )
            )

    if not items:
        unresolved.append(
            {
                "kind": "no_annotation_records_found",
                "source_file": entry.rel_path,
                "locator": None,
                "detail": "DOCX 未检测到批注区间、高亮、下划线或删除线样式运行。",
            }
        )
    return items, unresolved, lines, meta_content


def _extract_markdown_or_text(
    path: Path, entry: FileSnapshot
) -> tuple[list[MarginItem], list[DirectiveEdge], list[str], dict[str, str]]:
    text = _read_bounded_text(path)
    fm, _ = _parse_frontmatter(text)
    directives = _scan_prose_directives(entry.rel_path, text)
    if fm.get("supersedes"):
        directives.append(
            DirectiveEdge("supersedes", fm["supersedes"], entry.rel_path, entry.rel_path, "yaml_frontmatter", "frontmatter supersedes")
        )
    if fm.get("superseded_by"):
        directives.append(
            DirectiveEdge("supersedes", entry.rel_path, fm["superseded_by"], entry.rel_path, "yaml_frontmatter", "frontmatter superseded_by")
        )
    if fm.get("alias_of") or fm.get("duplicate_of"):
        ref = fm.get("alias_of") or fm.get("duplicate_of") or ""
        directives.append(
            DirectiveEdge("alias", entry.rel_path, ref, entry.rel_path, "yaml_frontmatter", "frontmatter alias")
        )

    items: list[MarginItem] = []
    lines: list[str] = []
    in_fm = False
    for lno, raw_ln in enumerate(text.splitlines(), start=1):
        s = raw_ln.strip()
        if lno == 1 and s == "---":
            in_fm = True
            continue
        if in_fm:
            if s == "---":
                in_fm = False
            continue
        if len(s) >= 12:
            lines.append(s)
        if s.startswith(">"):
            q = s.lstrip(">").strip()
            if len(q) >= 3:
                items.append(
                    MarginItem(
                        "", entry.rel_path, entry.sha8, entry.carrier, "text:markdown_anchors",
                        "quote", None, None, f"line:{lno}", q, None, fm.get("author")
                    )
                )
        for hm in MD_HIGHLIGHT_RE.finditer(raw_ln):
            q = hm.group(1).strip()
            if len(q) >= 3:
                items.append(
                    MarginItem(
                        "", entry.rel_path, entry.sha8, entry.carrier, "text:markdown_anchors",
                        "highlight", None, None, f"line:{lno}", q, None, fm.get("author")
                    )
                )
        for mm in MD_MARK_RE.finditer(raw_ln):
            q = re.sub(r"\s+", " ", mm.group(1)).strip()
            if len(q) >= 3:
                items.append(
                    MarginItem(
                        "", entry.rel_path, entry.sha8, entry.carrier, "text:markdown_anchors",
                        "highlight", None, None, f"line:{lno}", q, None, fm.get("author")
                    )
                )
        for nm in MD_MARGIN_RE.finditer(raw_ln):
            ntxt = next((g.strip() for g in nm.groups() if g and g.strip()), "")
            if ntxt:
                items.append(
                    MarginItem(
                        "", entry.rel_path, entry.sha8, entry.carrier, "text:markdown_anchors",
                        "margin_note", None, None, f"line:{lno}", None, ntxt, fm.get("author")
                    )
                )

    meta_out = {k: v for k, v in fm.items() if k in ("title", "author", "year", "doi", "venue", "version_tag")}
    if "title" not in meta_out:
        for ln in text.splitlines()[:20]:
            if ln.startswith("# "):
                meta_out["title"] = ln[2:].strip()
                break
    return items, directives, lines, meta_out


def _extract_html(
    path: Path, entry: FileSnapshot
) -> tuple[list[MarginItem], list[DirectiveEdge], list[str], dict[str, str]]:
    text = _read_bounded_text(path)
    hp = _ClipHTMLParser()
    hp.feed(text)
    items = [
        MarginItem(
            "", entry.rel_path, entry.sha8, "html", "html:stdlib_parser",
            atype, None, None, f"html_block:{idx}", blk_txt if atype != "margin_note" else None,
            blk_txt if atype == "margin_note" else None, hp.meta.get("author")
        )
        for idx, (atype, blk_txt) in enumerate(hp.blocks, start=1)
    ]
    meta_out: dict[str, str] = {}
    if hp.title.strip():
        meta_out["title"] = hp.title.strip()
    for mk in ("author", "citation_author", "citation_doi", "doi", "date", "year"):
        if mk in hp.meta:
            norm_k = "author" if "author" in mk else ("doi" if "doi" in mk else "year")
            meta_out.setdefault(norm_k, hp.meta[mk])
    directives = _scan_prose_directives(entry.rel_path, "\n".join(hp.plain_lines))
    return items, directives, hp.plain_lines, meta_out


def _harvest_json_directives(obj: Any, ev_file: str) -> tuple[list[DirectiveEdge], dict[str, dict[str, str]]]:
    directives: list[DirectiveEdge] = []
    table_meta: dict[str, dict[str, str]] = {}
    if not isinstance(obj, dict):
        return directives, table_meta

    for key in ("aliases", "duplicates", "alias_map"):
        block = obj.get(key)
        if isinstance(block, dict):
            for k, v in block.items():
                if isinstance(v, str) and v.strip():
                    directives.append(DirectiveEdge("alias", str(k), v.strip(), ev_file, f"json:{key}", "declared alias"))
                elif isinstance(v, list):
                    for item in v:
                        if isinstance(item, str) and item.strip():
                            directives.append(DirectiveEdge("alias", item.strip(), str(k), ev_file, f"json:{key}", "declared alias"))
        elif isinstance(block, list):
            for row in block:
                if not isinstance(row, dict):
                    continue
                src = str(row.get("alias") or row.get("file") or row.get("source") or row.get("from") or "").strip()
                dst = str(row.get("alias_of") or row.get("canonical") or row.get("target") or row.get("duplicate_of") or row.get("same_as") or "").strip()
                if src and dst:
                    directives.append(DirectiveEdge("alias", src, dst, ev_file, f"json:{key}", str(row.get("note") or "declared alias")))

    for key in ("version_notes", "versions", "revisions", "lineage", "supersedes_map"):
        block = obj.get(key)
        if isinstance(block, list):
            for row in block:
                if not isinstance(row, dict):
                    continue
                older = str(row.get("older") or row.get("superseded") or row.get("replaces") or row.get("from") or "").strip()
                newer = str(row.get("newer") or row.get("superseded_by") or row.get("canonical") or row.get("to") or row.get("current") or "").strip()
                if not older and row.get("file") and row.get("superseded_by"):
                    older, newer = str(row["file"]).strip(), str(row["superseded_by"]).strip()
                if not newer and row.get("file") and row.get("supersedes"):
                    older, newer = str(row["supersedes"]).strip(), str(row["file"]).strip()
                if older and newer:
                    directives.append(
                        DirectiveEdge("supersedes", older, newer, ev_file, f"json:{key}", str(row.get("note") or row.get("reason") or "admin version note"))
                    )
        elif isinstance(block, dict):
            for k, v in block.items():
                if isinstance(v, str) and v.strip():
                    directives.append(DirectiveEdge("supersedes", str(k), v.strip(), ev_file, f"json:{key}", "admin version mapping"))

    # File-keyed metadata tables
    for key in ("files", "documents", "metadata_table", "items_metadata"):
        block = obj.get(key)
        if isinstance(block, list):
            for row in block:
                if isinstance(row, dict):
                    fn = str(row.get("file") or row.get("path") or row.get("source_rel") or row.get("filename") or "").strip()
                    if fn:
                        table_meta[fn] = {
                            mk: str(row[mk]).strip()
                            for mk in ("title", "author", "authors", "year", "doi", "venue", "version_tag")
                            if row.get(mk) not in (None, "")
                        }
    return directives, table_meta


def _extract_json(
    path: Path, entry: FileSnapshot
) -> tuple[list[MarginItem], list[DirectiveEdge], list[str], dict[str, str], dict[str, dict[str, str]]]:
    raw_txt = _read_bounded_text(path).strip()
    parsed: Any = None
    try:
        parsed = json.loads(raw_txt)
    except json.JSONDecodeError:
        rows = [json.loads(ln) for ln in raw_txt.splitlines() if ln.strip()]
        parsed = rows

    directives, table_meta = _harvest_json_directives(parsed, entry.rel_path)
    meta_out: dict[str, str] = {}
    if isinstance(parsed, dict) and isinstance(parsed.get("metadata"), dict):
        for mk in ("title", "author", "authors", "year", "doi", "venue", "version_tag"):
            val = parsed["metadata"].get(mk)
            if val not in (None, ""):
                norm_k = "author" if mk == "authors" else mk
                meta_out[norm_k] = str(val).strip()

    records_list: list[Any] = []
    if isinstance(parsed, list):
        records_list = parsed
    elif isinstance(parsed, dict):
        for k in ("annotations", "highlights", "notes", "items", "comments", "records", "data", "entries"):
            if isinstance(parsed.get(k), list):
                records_list = parsed[k]
                break

    items: list[MarginItem] = []
    lines: list[str] = []
    for rec in records_list:
        if isinstance(rec, str) and rec.strip():
            lines.append(rec.strip())
            items.append(
                MarginItem("", entry.rel_path, entry.sha8, entry.carrier, "json:structured_export", "unknown", None, None, None, rec.strip(), None, None)
            )
            continue
        if not isinstance(rec, dict):
            continue
        quote_v = next((str(rec[k]).strip() for k in ("text", "quote", "content", "highlight", "excerpt") if rec.get(k) not in (None, "")), None)
        note_v = next((str(rec[k]).strip() for k in ("note", "comment", "annotation", "memo") if rec.get(k) not in (None, "")), None)
        if not quote_v and not note_v:
            continue
        raw_page = next((rec[k] for k in ("page", "page_number", "pageno") if rec.get(k) is not None), None)
        page_v: int | None = None
        if isinstance(raw_page, int) and not isinstance(raw_page, bool):
            page_v = raw_page
        elif isinstance(raw_page, str) and raw_page.strip().isdigit():
            page_v = int(raw_page.strip())

        atype = next((str(rec[k]).strip().lower() for k in ("type", "category", "kind") if rec.get(k) not in (None, "")), "unknown")
        color_v = next((rec[k] for k in ("color", "colour") if rec.get(k) not in (None, "")), None)
        author_v = next((str(rec[k]).strip() for k in ("author", "creator", "user") if rec.get(k) not in (None, "")), None)
        loc_v = next((str(rec[k]).strip() for k in ("locator", "position", "offset") if rec.get(k) not in (None, "")), None)
        if not loc_v:
            rect_v = next((rec[k] for k in ("rect", "rectangle", "bbox") if isinstance(rec.get(k), list) and len(rec[k]) >= 4), None)
            if rect_v is not None:
                rect_s = ",".join(str(x) for x in rect_v[:4])
                loc_v = f"page:{page_v};rect:{rect_s}" if page_v is not None else f"rect:{rect_s}"
            elif page_v is not None:
                loc_v = f"page:{page_v}"

        if quote_v:
            lines.append(quote_v)
        if note_v:
            lines.append(note_v)
        items.append(
            MarginItem(
                "", entry.rel_path, entry.sha8, entry.carrier, "json:structured_export",
                atype or "unknown", color_v, page_v, loc_v, quote_v, note_v, author_v
            )
        )
    return items, directives, lines, meta_out, table_meta


def _extract_csv_tsv(
    path: Path, entry: FileSnapshot
) -> tuple[list[MarginItem], list[DirectiveEdge], list[str], dict[str, dict[str, str]]]:
    text = _read_bounded_text(path)
    delim = "\t" if entry.carrier == "tsv" else ","
    reader = csv.DictReader(io.StringIO(text), delimiter=delim)
    items: list[MarginItem] = []
    directives: list[DirectiveEdge] = []
    lines: list[str] = []
    table_meta: dict[str, dict[str, str]] = {}

    for rno, row in enumerate(reader, start=2):
        norm_row = {(k or "").strip().lower(): (v or "").strip() for k, v in row.items()}
        fn = norm_row.get("file") or norm_row.get("path") or norm_row.get("source_rel") or norm_row.get("filename") or ""
        if fn:
            table_meta[fn] = {
                mk: norm_row[mk]
                for mk in ("title", "author", "year", "doi", "venue", "version_tag")
                if norm_row.get(mk)
            }
            if norm_row.get("supersedes"):
                directives.append(DirectiveEdge("supersedes", norm_row["supersedes"], fn, entry.rel_path, "csv_table", f"row:{rno}"))
            if norm_row.get("superseded_by"):
                directives.append(DirectiveEdge("supersedes", fn, norm_row["superseded_by"], entry.rel_path, "csv_table", f"row:{rno}"))
            if norm_row.get("alias_of") or norm_row.get("duplicate_of"):
                ref = norm_row.get("alias_of") or norm_row.get("duplicate_of") or ""
                directives.append(DirectiveEdge("alias", fn, ref, entry.rel_path, "csv_table", f"row:{rno}"))
        q = norm_row.get("quote") or norm_row.get("text") or norm_row.get("highlight") or ""
        n = norm_row.get("note") or norm_row.get("comment") or ""
        if q or n:
            lines.append(" | ".join(x for x in (q, n) if x))
            p_raw = norm_row.get("page") or ""
            p_val = int(p_raw) if p_raw.isdigit() else None
            items.append(
                MarginItem(
                    "", entry.rel_path, entry.sha8, entry.carrier, "csv:table_reader",
                    norm_row.get("type") or "unknown", norm_row.get("color") or None,
                    p_val, f"row:{rno}", q or None, n or None, norm_row.get("author") or None
                )
            )
    return items, directives, lines, table_meta


def _extract_bibtex(path: Path, entry: FileSnapshot) -> tuple[list[dict[str, Any]], list[str], dict[str, str]]:
    text = _read_bounded_text(path)
    bibs: list[dict[str, Any]] = []
    lines: list[str] = []
    meta_out: dict[str, str] = {}
    for m in BIB_ENTRY_RE.finditer(text):
        etype, ckey, body = m.group(1).lower(), m.group(2).strip(), m.group(3)
        fields: dict[str, str] = {}
        for fm in BIB_FIELD_RE.finditer(body):
            fk = fm.group(1).lower()
            fv = next((g.strip() for g in fm.groups()[1:] if g is not None), "")
            if fv:
                fields[fk] = re.sub(r"\s+", " ", fv)
        bibs.append({"source_file": entry.rel_path, "entry_type": etype, "citekey": ckey, "locator": f"bib:{ckey}", "fields": fields})
        summary_ln = f"@{etype}{{{ckey}}}: {fields.get('title', '')} ({fields.get('author', '')}, {fields.get('year', '')})"
        lines.append(summary_ln.strip())
        if not meta_out:
            for mk in ("title", "author", "year", "doi", "journal"):
                if fields.get(mk):
                    meta_out["venue" if mk == "journal" else mk] = fields[mk]
    return bibs, lines, meta_out


def _extract_yaml(
    path: Path, entry: FileSnapshot
) -> tuple[list[DirectiveEdge], list[str], dict[str, str], dict[str, dict[str, str]]]:
    text = _read_bounded_text(path)
    lines = [ln.strip() for ln in text.splitlines() if len(ln.strip()) >= 8]
    parsed: Any = None
    if yaml is not None:
        try:
            parsed = yaml.safe_load(text)
        except Exception:  # noqa: BLE001
            parsed = None
    if parsed is None:
        kv: dict[str, str] = {}
        for ln in text.splitlines():
            if ":" in ln and not ln.strip().startswith("#"):
                k, v = ln.split(":", 1)
                kv[k.strip().lower()] = v.strip().strip("'\"")
        parsed = kv
    directives, table_meta = _harvest_json_directives(parsed, entry.rel_path)
    meta_out = {
        k: str(parsed[k]).strip()
        for k in ("title", "author", "year", "doi", "venue", "version_tag")
        if isinstance(parsed, dict) and parsed.get(k) not in (None, "")
    }
    return directives, lines, meta_out, table_meta


def _extract_filename_hints(rel_path: str) -> dict[str, str]:
    hints: dict[str, str] = {}
    stem = Path(rel_path).stem
    ym = YEAR_PATTERN.search(stem)
    if ym:
        hints["year"] = ym.group(1)
    dm = DOI_PATTERN.search(rel_path)
    if dm:
        hints["doi"] = dm.group(1)
    return hints


def extract_all_carriers(input_dir: Path, case_obj: dict[str, Any]) -> ExtractBundle:
    """Run read-only scan + match/case multi-carrier extraction + metadata provenance synthesis."""
    entries, skipped, scan_caps = scan_readonly_tree(input_dir)
    all_annotations: list[MarginItem] = []
    all_directives: list[DirectiveEdge] = []
    all_unresolved: list[dict[str, Any]] = []
    doc_lines: dict[str, list[str]] = {}
    bib_entries: list[dict[str, Any]] = []
    content_meta_by_file: dict[str, dict[str, str]] = {}
    table_meta_by_file: dict[str, dict[str, str]] = {}
    sidecar_meta_by_file: dict[str, dict[str, str]] = {}
    corpus_dois: set[str] = set()

    # Harvest case.json directives & metadata
    c_dirs, c_tmeta = _harvest_json_directives(case_obj, "case.json")
    all_directives.extend(c_dirs)
    table_meta_by_file.update(c_tmeta)

    updated_entries: list[FileSnapshot] = []
    for entry in entries:
        fpath = input_dir / entry.rel_path
        if entry.health != "healthy":
            if entry.health == "unsupported_binary":
                skipped.append({"path": entry.rel_path, "reason": "unsupported_extension", "detail": entry.quarantine_reason})
            updated_entries.append(entry)
            continue

        file_annots: list[MarginItem] = []
        file_lines: list[str] = []
        file_meta: dict[str, str] = {}

        match entry.carrier:
            case "pdf":
                file_annots, unr, file_lines, file_meta = _extract_pdf(fpath, entry)
                all_unresolved.extend(unr)
            case "docx":
                file_annots, unr, file_lines, file_meta = _extract_docx(fpath, entry)
                all_unresolved.extend(unr)
            case "markdown" | "text":
                file_annots, dirs, file_lines, file_meta = _extract_markdown_or_text(fpath, entry)
                all_directives.extend(dirs)
            case "html":
                file_annots, dirs, file_lines, file_meta = _extract_html(fpath, entry)
                all_directives.extend(dirs)
            case "json" | "jsonl":
                file_annots, dirs, file_lines, file_meta, tmeta = _extract_json(fpath, entry)
                all_directives.extend(dirs)
                if entry.rel_path.endswith(".meta.json"):
                    target_stem = entry.rel_path[: -len(".meta.json")]
                    sidecar_meta_by_file[target_stem] = file_meta
                table_meta_by_file.update(tmeta)
            case "csv" | "tsv":
                file_annots, dirs, file_lines, tmeta = _extract_csv_tsv(fpath, entry)
                all_directives.extend(dirs)
                table_meta_by_file.update(tmeta)
            case "bibtex":
                bibs, file_lines, file_meta = _extract_bibtex(fpath, entry)
                bib_entries.extend(bibs)
            case "yaml":
                dirs, file_lines, file_meta, tmeta = _extract_yaml(fpath, entry)
                all_directives.extend(dirs)
                table_meta_by_file.update(tmeta)
            case _:
                skipped.append({"path": entry.rel_path, "reason": "unsupported_extension", "detail": f"不支持的载体 {entry.carrier}"})

        for ln in file_lines:
            for dm in DOI_PATTERN.finditer(ln):
                corpus_dois.add(dm.group(1))
        if file_meta.get("doi"):
            corpus_dois.add(file_meta["doi"])

        doc_lines[entry.rel_path] = file_lines
        content_meta_by_file[entry.rel_path] = file_meta
        all_annotations.extend(file_annots)
        updated_entries.append(entry._replace(annotation_count=len(file_annots)))

    # Deterministic annotation ordering & ID assignment
    all_annotations.sort(key=lambda a: (a.source_file, a.page if a.page is not None else 10**9, a.locator or "", a.quote or "", a.note or ""))
    numbered_annotations = [a._replace(annotation_id=f"A{idx:04d}") for idx, a in enumerate(all_annotations, start=1)]

    # Build per-file metadata.json provenance records
    case_meta_root = case_obj.get("metadata") if isinstance(case_obj.get("metadata"), dict) else {}
    metadata_records: list[dict[str, Any]] = []
    tracked_fields = ("title", "author", "year", "doi", "venue", "version_tag")
    for entry in updated_entries:
        rel = entry.rel_path
        stem_no_ext = str(Path(rel).with_suffix("")).replace("\\", "/")
        fn_hints = _extract_filename_hints(rel)
        t_rec = table_meta_by_file.get(rel) or table_meta_by_file.get(Path(rel).name) or {}
        s_rec = sidecar_meta_by_file.get(rel) or sidecar_meta_by_file.get(stem_no_ext) or {}
        c_rec = content_meta_by_file.get(rel) or {}

        fields_out: dict[str, dict[str, Any]] = {}
        unknown_fields: list[str] = []
        for fld in tracked_fields:
            chosen_val: str | None = None
            chosen_src = "null"
            candidates = (
                ("sidecar", s_rec.get(fld)),
                ("metadata_table", t_rec.get(fld)),
                ("case_json", str(case_meta_root.get(fld)).strip() if case_meta_root.get(fld) not in (None, "") else None),
                ("content", c_rec.get(fld)),
                ("filename", fn_hints.get(fld)),
            )
            for src_name, val in candidates:
                if val not in (None, ""):
                    chosen_val = str(val).strip()
                    chosen_src = src_name
                    break
            _, conf = PROVENANCE_PRIORITY[chosen_src]
            fields_out[fld] = {"value": chosen_val, "source": chosen_src, "confidence": conf}
            if chosen_val is None:
                unknown_fields.append(fld)

        metadata_records.append(
            {
                "doc_id": entry.doc_id,
                "source_rel": rel,
                "carrier": entry.carrier,
                "fields": fields_out,
                "unknown_fields": unknown_fields,
            }
        )

    return ExtractBundle(
        files=updated_entries,
        annotations=numbered_annotations,
        directives=all_directives,
        unresolved=all_unresolved,
        skipped=skipped,
        metadata_records=metadata_records,
        doc_lines=doc_lines,
        bib_entries=bib_entries,
        corpus_dois=sorted(corpus_dois),
        scan_caps=scan_caps,
    )


def preserve_byte_copies(
    input_dir: Path,
    output_dir: Path,
    files: list[FileSnapshot],
    bucket_by_rel: dict[str, str],
) -> tuple[list[FileSnapshot], dict[str, Any], list[dict[str, Any]]]:
    """Copy every readable input byte-for-byte into preserved_copies/<bucket>/ and verify SHA-256."""
    vault_root = output_dir / "preserved_copies"
    updated: list[FileSnapshot] = []
    ops: list[dict[str, Any]] = []
    seq = 0
    verified_cnt = 0
    bucket_counts: dict[str, int] = {}

    for entry in files:
        bucket = bucket_by_rel.get(entry.rel_path, "quarantine" if entry.health != "healthy" else "active")
        bucket_counts[bucket] = bucket_counts.get(bucket, 0) + 1
        src = input_dir / entry.rel_path
        dst = vault_root / bucket / entry.rel_path
        copy_rel = f"preserved_copies/{bucket}/{entry.rel_path}"
        ok = False
        if entry.readable and src.is_file():
            try:
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
                dst_sha = stream_sha256(dst)
                ok = dst_sha is not None and dst_sha == entry.sha256
            except OSError:
                ok = False
        if ok:
            verified_cnt += 1
        seq += 1
        ops.append(
            {
                "seq": seq,
                "action": "preserve_copy",
                "source_rel": entry.rel_path,
                "target_rel": copy_rel if ok else None,
                "bucket": bucket,
                "src_sha8": entry.sha8,
                "copy_verified": ok,
                "health": entry.health,
            }
        )
        updated.append(entry._replace(bucket=bucket, copy_rel=copy_rel if ok else "", copy_verified=ok))

    summary = {
        "total_files": len(files),
        "copies_verified": verified_cnt,
        "bucket_counts": dict(sorted(bucket_counts.items())),
        "source_mutation": "none",
    }
    return updated, summary, ops
