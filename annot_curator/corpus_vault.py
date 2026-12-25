"""Read-only corpus scanner, exact SHA-256 vault archiver, and anomaly quarantine."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import zipfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

MAX_SCAN_FILES = 400
MAX_DIR_DEPTH = 24
TEXT_READ_CAP_BYTES = 4 * 1024 * 1024  # 4 MiB guard for plain-text parsing
BINARY_INSPECT_CAP_BYTES = 32 * 1024 * 1024  # 32 MiB ceiling for PDF/DOCX binary inspection

CARRIER_BY_EXT: dict[str, str] = {
    ".pdf": "pdf",
    ".docx": "docx",
    ".md": "markdown",
    ".markdown": "markdown",
    ".txt": "text",
    ".rst": "text",
    ".json": "json",
    ".jsonl": "jsonl",
    ".bib": "bibtex",
    ".bibtex": "bibtex",
    ".csv": "csv",
    ".tsv": "tsv",
    ".html": "html",
    ".htm": "html",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".doc": "legacy_doc",
}

METADATA_FILENAMES = {
    "metadata.json",
    "metadata.csv",
    "metadata.yaml",
    "metadata.yml",
    "aliases.json",
    "metadata_aliases.json",
    "version_notes.json",
    "versions.json",
}

CONTROL_FILES = {"case.json", "task.md"}
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._\-\u4e00-\u9fff]+")


@dataclass
class CorpusFileRecord:
    doc_id: str
    source_rel: str
    filename: str
    ext: str
    carrier: str
    size_bytes: int
    mtime_ns: int
    mode_octal: str
    readable: bool
    sha256: str | None
    sha8: str
    read_truncated: bool = False
    bytes_inspected: int = 0
    health: str = "healthy"  # healthy | empty_zero_byte | corrupt_json | corrupt_docx | corrupt_pdf | encrypted_pdf | unreadable | unsupported_carrier
    quarantine_reason: str | None = None
    recovery_action: str | None = None
    vault_bucket: str = "active_authoritative"
    vault_copy_rel: str | None = None
    copy_sha256: str | None = None
    copy_sha_verified: bool = False
    is_metadata_sidecar: bool = False
    annotation_count: int = 0
    extracted_text_chars: int = 0
    work_id: str | None = None
    version_role: str = "standalone"  # authoritative | superseded | duplicate_alias | quarantine | metadata | standalone
    metadata_fields: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def compute_sha256_streaming(path: Path, chunk_size: int = 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            block = handle.read(chunk_size)
            if not block:
                break
            digest.update(block)
    return digest.hexdigest()


def _sanitize_copy_stem(rel_posix: str) -> str:
    flat = rel_posix.replace("/", "__").replace("\\", "__")
    cleaned = SAFE_NAME_RE.sub("_", flat).strip("._")
    if not cleaned:
        cleaned = "document"
    if len(cleaned) > 120:
        stem, dot, ext = cleaned.rpartition(".")
        if dot and len(ext) <= 12:
            cleaned = stem[: 120 - len(ext) - 1] + "." + ext
        else:
            cleaned = cleaned[:120]
    return cleaned


def _detect_initial_health(path: Path, carrier: str, size_bytes: int) -> tuple[str, str | None, str | None]:
    if size_bytes == 0:
        return (
            "empty_zero_byte",
            "文件字节数为 0，缺少可读正文或批注载荷。",
            "从原始文献管理器或上游备份重新导出非空文件后复跑入库流程，禁止基于文件名臆造内容。",
        )

    if carrier == "legacy_doc":
        return (
            "unsupported_carrier",
            "检测到旧版二进制 .doc 格式，离线纯标准库不支持直接解析其内部批注流。",
            "请先在可信办公环境中无损另存为 .docx 或带文本层 PDF 后重新提交，原文件已按字节保留隔离。",
        )

    if carrier == "json":
        try:
            raw = path.read_bytes()
            json.loads(raw.decode("utf-8-sig"))
        except Exception as exc:  # noqa: BLE001
            return (
                "corrupt_json",
                f"JSON 结构损坏或编码非法，无法解析（{type(exc).__name__}）。",
                "保留原始损坏字节副本，对照上游批注导出工具核查截断位置并重新导出合法 UTF-8 JSON。",
            )

    if carrier == "jsonl":
        try:
            lines = [ln for ln in path.read_text(encoding="utf-8-sig").splitlines() if ln.strip()]
            if not lines:
                return (
                    "empty_zero_byte",
                    "JSONL 文件仅含空白字符，无有效记录。",
                    "核对导出脚本并在上游重新生成非空 JSONL 批注导出。",
                )
            valid_any = False
            for ln in lines[:50]:
                try:
                    json.loads(ln)
                    valid_any = True
                    break
                except Exception:  # noqa: BLE001
                    continue
            if not valid_any:
                return (
                    "corrupt_json",
                    "JSONL 前 50 行均无法按合法 JSON 解析。",
                    "检查行分隔符与转义字符后从上游重新导出。",
                )
        except Exception as exc:  # noqa: BLE001
            return (
                "corrupt_json",
                f"JSONL 读取失败（{type(exc).__name__}）。",
                "检查文件编码与权限后重新导出。",
            )

    if carrier == "docx":
        try:
            with zipfile.ZipFile(path, "r") as zf:
                names = set(zf.namelist())
                if "word/document.xml" not in names:
                    return (
                        "corrupt_docx",
                        "OOXML 压缩包缺少核心成员 word/document.xml。",
                        "使用原文档编辑软件核验并重新导出完整 .docx，已保留原始字节副本。",
                    )
        except Exception as exc:  # noqa: BLE001
            return (
                "corrupt_docx",
                f"DOCX 非合法 ZIP/OOXML 归档（{type(exc).__name__}）。",
                "核实文件是否下载截断或被错误重命名，获取完整 .docx 后重试。",
            )

    if carrier == "pdf":
        try:
            head = path.read_bytes()[:4096]
            if b"%PDF-" not in head:
                return (
                    "corrupt_pdf",
                    "缺少标准 %PDF- 文件头标识，疑似损坏或截断文件。",
                    "保留原始损坏字节至隔离区，向资料提供方重新索取可打开的 PDF 原件。",
                )
            tail = path.read_bytes()[-4096:]
            if b"/Encrypt" in head or b"/Encrypt" in tail:
                return (
                    "encrypted_pdf",
                    "PDF 字典包含 /Encrypt 加密声明，离线环境无口令解密。",
                    "获取已授权解密版本后重新提取批注，切勿臆造正文或批注内容。",
                )
        except Exception as exc:  # noqa: BLE001
            return (
                "unreadable",
                f"读取 PDF 原始字节失败（{type(exc).__name__}）。",
                "检查文件权限与存储介质完整性后重试。",
            )

    return ("healthy", None, None)


class CorpusVaultScanner:
    """Deterministic read-only input scanner + collision-safe SHA-256 vault copier."""

    def __init__(self, input_dir: Path, output_dir: Path) -> None:
        self.input_dir = input_dir.resolve()
        self.output_dir = output_dir.resolve()
        self.vault_root = self.output_dir / "vault_archive"
        self.skipped_entries: list[dict[str, Any]] = []
        self.caps_triggered: list[str] = []
        self.operations: list[dict[str, Any]] = []
        self._op_seq = 0

    def _log_op(self, action: str, target: str, status: str, detail: str = "") -> None:
        self._op_seq += 1
        self.operations.append(
            {
                "seq": self._op_seq,
                "action": action,
                "target": target,
                "status": status,
                "detail": detail,
            }
        )

    def scan_all(self) -> list[CorpusFileRecord]:
        records: list[CorpusFileRecord] = []
        if not self.input_dir.is_dir():
            self._log_op("scan_root", str(self.input_dir), "missing", "输入目录不存在")
            return records

        discovered: list[tuple[str, Path]] = []
        for dirpath, dirnames, filenames in os.walk(self.input_dir, followlinks=False):
            dp = Path(dirpath)
            rel_dp = dp.relative_to(self.input_dir)
            depth = len(rel_dp.parts)
            if depth > MAX_DIR_DEPTH:
                self.caps_triggered.append(f"depth_cap:{rel_dp.as_posix()}")
                self.skipped_entries.append(
                    {"path": rel_dp.as_posix(), "reason": "depth_cap", "detail": f"目录深度超过 {MAX_DIR_DEPTH}"}
                )
                dirnames[:] = []
                continue

            # Deterministic sorted traversal, skipping symlinks & bytecode folders
            kept_dirs: list[str] = []
            for dname in sorted(dirnames):
                if dname in {"__pycache__", ".git"}:
                    continue
                dpath = dp / dname
                if dpath.is_symlink():
                    rel_s = dpath.relative_to(self.input_dir).as_posix()
                    self.skipped_entries.append(
                        {"path": rel_s, "reason": "symlink_dir", "detail": "遵循只读安全规则，不跟随符号链接目录"}
                    )
                    self._log_op("skip_symlink", rel_s, "skipped", "不跟随符号链接目录")
                    continue
                kept_dirs.append(dname)
            dirnames[:] = kept_dirs

            if not filenames and not kept_dirs and dp != self.input_dir:
                self.skipped_entries.append(
                    {"path": rel_dp.as_posix(), "reason": "empty_directory", "detail": "空子目录"}
                )

            for fname in sorted(filenames):
                fpath = dp / fname
                rel_posix = fpath.relative_to(self.input_dir).as_posix()
                if rel_posix in CONTROL_FILES:
                    continue
                if fpath.is_symlink():
                    self.skipped_entries.append(
                        {"path": rel_posix, "reason": "symlink_file", "detail": "不跟随符号链接文件"}
                    )
                    self._log_op("skip_symlink", rel_posix, "skipped", "不跟随符号链接文件")
                    continue
                discovered.append((rel_posix, fpath))

        discovered.sort(key=lambda pair: pair[0])
        if len(discovered) > MAX_SCAN_FILES:
            self.caps_triggered.append(f"file_cap_reached:{len(discovered)}>{MAX_SCAN_FILES}")
            for extra_rel, _ in discovered[MAX_SCAN_FILES:]:
                self.skipped_entries.append(
                    {"path": extra_rel, "reason": "file_cap_reached", "detail": f"超出单次盘点上限 {MAX_SCAN_FILES}"}
                )
            discovered = discovered[:MAX_SCAN_FILES]

        for idx, (rel_posix, fpath) in enumerate(discovered, start=1):
            doc_id = f"D{idx:03d}"
            ext = fpath.suffix.lower()
            carrier = CARRIER_BY_EXT.get(ext, "other")
            try:
                st = fpath.stat()
                size_bytes = int(st.st_size)
                mtime_ns = int(st.st_mtime_ns)
                mode_octal = oct(stat.S_IMODE(st.st_mode))
            except OSError as exc:
                rec = CorpusFileRecord(
                    doc_id=doc_id,
                    source_rel=rel_posix,
                    filename=fpath.name,
                    ext=ext,
                    carrier=carrier,
                    size_bytes=0,
                    mtime_ns=0,
                    mode_octal="0o000",
                    readable=False,
                    sha256=None,
                    sha8="00000000",
                    health="unreadable",
                    quarantine_reason=f"无法读取文件元数据（{type(exc).__name__}）。",
                    recovery_action="核对操作系统读权限与路径可用性后重新运行。",
                    vault_bucket="quarantine_unreadable",
                    version_role="quarantine",
                )
                records.append(rec)
                self.skipped_entries.append({"path": rel_posix, "reason": "unreadable", "detail": str(exc)})
                self._log_op("stat_file", rel_posix, "failed", str(exc))
                continue

            readable = os.access(fpath, os.R_OK)
            sha256_hex: str | None = None
            if readable:
                try:
                    sha256_hex = compute_sha256_streaming(fpath)
                except OSError as exc:
                    readable = False
                    self.skipped_entries.append({"path": rel_posix, "reason": "unreadable", "detail": str(exc)})

            if not readable or sha256_hex is None:
                rec = CorpusFileRecord(
                    doc_id=doc_id,
                    source_rel=rel_posix,
                    filename=fpath.name,
                    ext=ext,
                    carrier=carrier,
                    size_bytes=size_bytes,
                    mtime_ns=mtime_ns,
                    mode_octal=mode_octal,
                    readable=False,
                    sha256=None,
                    sha8="00000000",
                    health="unreadable",
                    quarantine_reason="文件权限不足或读取时发生 I/O 异常。",
                    recovery_action="授予只读权限或修复磁盘读取错误后重新执行盘点。",
                    vault_bucket="quarantine_unreadable",
                    version_role="quarantine",
                )
                records.append(rec)
                self._log_op("hash_file", rel_posix, "failed", "不可读")
                continue

            health, q_reason, q_recovery = _detect_initial_health(fpath, carrier, size_bytes)
            cap = BINARY_INSPECT_CAP_BYTES if carrier in {"pdf", "docx"} else TEXT_READ_CAP_BYTES
            read_truncated = size_bytes > cap
            bytes_inspected = min(size_bytes, cap)
            is_meta_sidecar = (
                fpath.name.lower() in METADATA_FILENAMES
                or fpath.name.lower().endswith(".meta.json")
                or carrier == "bibtex"
            )

            bucket = "active_authoritative"
            v_role = "standalone"
            if health != "healthy":
                bucket = "quarantine_unreadable"
                v_role = "quarantine"
            elif is_meta_sidecar or carrier in {"csv", "tsv", "yaml"}:
                bucket = "bibliography_meta"
                v_role = "metadata"

            rec = CorpusFileRecord(
                doc_id=doc_id,
                source_rel=rel_posix,
                filename=fpath.name,
                ext=ext,
                carrier=carrier,
                size_bytes=size_bytes,
                mtime_ns=mtime_ns,
                mode_octal=mode_octal,
                readable=True,
                sha256=sha256_hex,
                sha8=sha256_hex[:8],
                read_truncated=read_truncated,
                bytes_inspected=bytes_inspected,
                health=health,
                quarantine_reason=q_reason,
                recovery_action=q_recovery,
                vault_bucket=bucket,
                is_metadata_sidecar=is_meta_sidecar,
                version_role=v_role,
            )
            records.append(rec)
            self._log_op("index_file", rel_posix, health, f"sha8={rec.sha8} bytes={size_bytes} carrier={carrier}")

        return records

    def materialize_vault_copies(self, records: list[CorpusFileRecord]) -> dict[str, Any]:
        """Copy every readable input file byte-for-byte into output/vault_archive/<bucket>/ with SHA-256 parity check."""
        self.vault_root.mkdir(parents=True, exist_ok=True)
        used_targets: set[str] = set()
        verified_count = 0
        failed_count = 0

        for rec in records:
            if not rec.readable or rec.sha256 is None:
                continue
            src = self.input_dir / rec.source_rel
            bucket_dir = self.vault_root / rec.vault_bucket
            bucket_dir.mkdir(parents=True, exist_ok=True)

            base_name = _sanitize_copy_stem(rec.source_rel)
            candidate_rel = f"vault_archive/{rec.vault_bucket}/{base_name}"
            if candidate_rel in used_targets:
                stem, dot, ext = base_name.rpartition(".")
                if dot:
                    candidate_rel = f"vault_archive/{rec.vault_bucket}/{stem}_{rec.doc_id}.{ext}"
                else:
                    candidate_rel = f"vault_archive/{rec.vault_bucket}/{base_name}_{rec.doc_id}"
            used_targets.add(candidate_rel)

            dst = (self.output_dir / candidate_rel).resolve()
            if not str(dst).startswith(str(self.output_dir)):
                failed_count += 1
                self._log_op("vault_copy", rec.source_rel, "blocked", "检测到路径越界，已拦截复制")
                continue

            try:
                shutil.copyfile(src, dst)
                dst_sha = compute_sha256_streaming(dst)
                parity = dst_sha == rec.sha256
                rec.vault_copy_rel = candidate_rel
                rec.copy_sha256 = dst_sha
                rec.copy_sha_verified = parity
                if parity:
                    verified_count += 1
                    self._log_op("vault_copy", rec.source_rel, "verified", f"-> {candidate_rel} sha8={dst_sha[:8]}")
                else:
                    failed_count += 1
                    self._log_op("vault_copy", rec.source_rel, "mismatch", f"src={rec.sha8} dst={dst_sha[:8]}")
            except OSError as exc:
                failed_count += 1
                self._log_op("vault_copy", rec.source_rel, "error", str(exc))

        return {
            "total_records": len(records),
            "copies_verified": verified_count,
            "copy_failures": failed_count,
            "unique_targets": len(used_targets),
            "source_mutation": "none",
        }
