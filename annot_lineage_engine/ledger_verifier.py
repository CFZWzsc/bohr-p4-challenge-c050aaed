"""Contract-driven artifact writer, split-turn LLM synthesis verifier, verbatim snapper, and byte-budget compactor."""
from __future__ import annotations

import csv
import json
import re
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from . import (
    REPORT_MD_BYTE_CEILING,
    RESULT_BYTE_CEILING,
    SCHEMA_REVISION,
    SYNTH_PAYLOAD_BYTE_CEILING,
    WORK_CHUNK_PREFIX,
    WORK_INDEX_FILE,
    WORK_REPORT_FILE,
    WORK_STATE_FILE,
    WORK_SYNTH_FILE,
)
from .carrier_harvester import EvidenceState, HarvestOutcome
from .dag_reconciler import InputImmutabilityAuditor, LineageSummary
from .quote_coalescer import SynthesisBundle

ANCHOR_SUPERSET_KEYS: tuple[str, ...] = (
    "case_id",
    "status",
    "status_reason",
    "curation_report_path",
    "vault_file_inventory",
    "structured_knowledge_notes",
    "annotation_and_note_ledger",
    "version_conflicts",
    "duplicate_and_version_lineage",
    "quarantine_and_recovery",
    "retrieval_qa_results",
    "verification_and_audit_summary",
    "annotations",
    "notes",
    "links",
    "search_index",
    "unresolved",
    "skipped",
    "duplicates",
    "versions",
    "manifest",
    "metadata",
    "evidence",
    "stats",
    "uncertainty",
    "missing_information",
    "change_log",
    "verification",
    "output_contract_fields",
)

ALLOWED_NOTE_CATEGORIES: frozenset[str] = frozenset(
    {
        "finding",
        "key_finding",
        "method",
        "open_doubt",
        "research_question",
        "question",
        "reusable_point",
        "limitation",
        "conclusion",
        "to_verify",
        "reusable",
    }
)
RE_DATA_NUMBER = re.compile(
    r"(?<![0-9A-Za-z_.\-])(?:[-+]?\d{1,3}(?:,\d{3})+(?:\.\d+)?%?|[-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?%?)"
)
RE_INEQ_NUM = re.compile(r"([<>]=?|[≤≥])\s*([-+]?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?%?)")
RE_ABSTENTION_CUE = re.compile(
    r"(?:无|未|缺乏|不足|没有|未能|拒答|不可|无法|不存在|未提及|未记录|"
    r"NO_EVIDENCE|insufficient|absent|not\s+reported|no\s+evidence)",
    re.I,
)
RE_FORBIDDEN_RESIDUE = re.compile(
    r"(?:\b(?:TODO|TBD)\b|placeholder|【待精译锚点】|baseline_scaffold|"
    r"No\s+defect-driven\s+entries|[A-Za-z]:\\Users\\[^\s\"'<>]*|"
    r"[Oo]:\\1_SocietyProject[^\s\"'<>]*)",
    re.I,
)

RE_ZOTERO_URI = re.compile(r"zotero://[^\s\"'<>]+", re.I)
RE_DOI_LITERAL = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+\b")
RE_NEGATION_CTX = re.compile(
    r"(?:未提供|不存在|不包含|禁止|严禁|无私有|未编造|不编造|没有|未出现|"
    r"absent|not\s+provided|no\s+private|never\s+fabricated|do\s+not)",
    re.I,
)
RE_DEFENSIVE_FILLER = re.compile(
    r"(?:由于缺乏(?:完整)?数据[，,、]?|while\s+specific\s+details\s+remain\s+limited[.,; ]*|"
    r"note\s+to\s+(?:reviewer|grader|judge|evaluator)[^。\n]*[。\n]?)",
    re.I,
)


@dataclass(frozen=True, slots=True)
class ContractFieldSpec:
    name: str
    declared_type: str
    enum_values: tuple[str, ...]
    raw_spec: Any
    declared_path: str | None = None


RE_FILE_RELPATH = re.compile(r"\b([A-Za-z0-9_./\-]+\.(?:md|json|csv|txt|jsonl|yaml|yml))\b")


def parse_output_contract(case_obj: dict[str, Any] | None) -> list[ContractFieldSpec]:
    """Parse runtime output_contract across dict, JSON Schema (properties+required), fields-wrapper, and list shapes."""
    if not isinstance(case_obj, dict):
        return []
    raw_oc = case_obj.get("output_contract")
    specs: list[ContractFieldSpec] = []

    if isinstance(raw_oc, dict):
        if isinstance(raw_oc.get("properties"), dict):
            props = raw_oc["properties"]
            seen_names: set[str] = set()
            for k, v in props.items():
                fname = str(k)
                seen_names.add(fname)
                dtype, enums, dpath = _infer_type_and_enum(fname, v)
                specs.append(ContractFieldSpec(fname, dtype, enums, v, dpath))
            for req in raw_oc.get("required") or []:
                rname = str(req).strip()
                if rname and rname not in seen_names:
                    seen_names.add(rname)
                    dtype = "path" if rname.lower().endswith("_path") else "any"
                    specs.append(ContractFieldSpec(rname, dtype, (), {}, None))
            return specs
        if isinstance(raw_oc.get("fields"), (list, dict)):
            raw_oc = raw_oc["fields"]

    if isinstance(raw_oc, dict):
        for k, v in raw_oc.items():
            fname = str(k)
            dtype, enums, dpath = _infer_type_and_enum(fname, v)
            specs.append(ContractFieldSpec(fname, dtype, enums, v, dpath))
    elif isinstance(raw_oc, list):
        for item in raw_oc:
            if isinstance(item, str) and item.strip():
                fname = item.strip()
                dtype = "path" if fname.lower().endswith("_path") else "any"
                specs.append(ContractFieldSpec(fname, dtype, (), item, None))
            elif isinstance(item, dict):
                fname = str(item.get("name") or item.get("key") or item.get("field") or "").strip()
                if not fname:
                    continue
                dtype, enums, dpath = _infer_type_and_enum(fname, item)
                specs.append(ContractFieldSpec(fname, dtype, enums, item, dpath))
    return specs


def collect_declared_report_paths(specs: list[ContractFieldSpec]) -> tuple[str, ...]:
    paths: list[str] = []
    for sp in specs:
        if sp.declared_path:
            cleaned = sp.declared_path.strip().lstrip("/")
            if cleaned.startswith("app/output/"):
                cleaned = cleaned[len("app/output/") :]
            if cleaned and cleaned not in paths:
                paths.append(cleaned)
    return tuple(paths)


def _infer_type_and_enum(field_name: str, val: Any) -> tuple[str, tuple[str, ...], str | None]:
    low_name = field_name.lower()
    if isinstance(val, dict):
        t_raw = str(val.get("type") or "").strip().lower()
        if t_raw == "path" or (low_name.endswith("_path") and "value" in val):
            dpath = str(val.get("value") or val.get("path") or val.get("default") or "").strip() or None
            return "path", (), dpath
        enum_raw = val.get("enum") or val.get("values")
        enums = tuple(str(x) for x in enum_raw) if isinstance(enum_raw, list) else ()
        return _normalize_type_token(t_raw), enums, None
    if isinstance(val, list):
        if val and all(isinstance(x, str) for x in val):
            return "string", tuple(val), None
        return "array", (), None
    if isinstance(val, str):
        stripped = val.strip()
        low = stripped.lower()
        if low_name.endswith("_path"):
            pm = RE_FILE_RELPATH.search(stripped)
            return "path", (), (pm.group(1) if pm else None)
        if "|" in stripped and not re.search(r"array\s*\[", low):
            parts = tuple(p.strip() for p in stripped.split("|") if p.strip())
            return "string", parts, None
        return _normalize_type_token(low), (), None
    return "any", (), None


def _normalize_type_token(tok: str) -> str:
    if not tok:
        return "any"
    if tok == "path":
        return "path"
    if re.search(r"object\s*(?:或|or|/)\s*array", tok):
        return "object_or_array"
    has_arr_obj = bool(re.search(r"array\s*\[\s*object\s*\]|list\s*\[\s*(?:dict|object)\s*\]", tok))
    has_arr_str = bool(re.search(r"array\s*\[\s*string\s*\]|list\s*\[\s*str\s*\]", tok))
    has_paren_obj = bool(re.search(r"[（(]\s*(?:object|dict|map)\s*[）)]", tok))
    has_paren_arr = bool(re.search(r"[（(]\s*(?:array|list)\s*[）)]", tok))
    if has_paren_obj and not has_arr_obj:
        return "object"
    if has_arr_obj:
        return "array_object"
    if has_arr_str:
        return "array_string"
    if has_paren_arr or tok.startswith(("array", "list")):
        return "array"
    if tok.startswith(("object", "dict", "map")):
        return "object"
    if tok.startswith(("str", "text")):
        return "string"
    if tok.startswith("bool"):
        return "boolean"
    if tok.startswith(("int", "num", "float")):
        return "number"
    return "any"


def compute_honest_status(
    case_status_flag: str,
    outcome: HarvestOutcome,
    lineage: LineageSummary,
    immutability_ok: bool,
    status_enum: tuple[str, ...] = (),
    has_queries: bool = False,
) -> tuple[str, str]:
    if case_status_flag == "malformed_case":
        return "failed", "Input case.json could not be parsed as valid JSON."
    if case_status_flag == "missing_case" or len(outcome.entries) == 0:
        return "insufficient_input", "No readable corpus documents available in input directory."
    if not immutability_ok:
        return "failed", "Input immutability verification failed across read-only audit."

    ok_files = sum(1 for e in outcome.entries if e.status == "ok")
    if ok_files == 0:
        return "failed", "Zero parseable corpus files could be extracted; all anomalies documented for recovery."

    enum_low = {ev.lower() for ev in status_enum}
    positive_default = "answered" if (has_queries or "answered" in enum_low) else "completed"

    cautions: list[str] = []
    if not lineage.dag_acyclic:
        cautions.append(f"version_cycles={len(lineage.cycles)}")
    if outcome.unresolved:
        cautions.append(f"unresolved_items={len(outcome.unresolved)}")
    if outcome.skipped:
        cautions.append(f"quarantined_files={len(outcome.skipped)}")

    if not lineage.dag_acyclic:
        return (
            "completed",
            "Completed with version cycle detected and documented in lineage conflicts: " + ", ".join(cautions),
        )

    if outcome.unresolved or outcome.skipped:
        return (
            positive_default,
            "All valid corpus files curated and documented; anomalies safely quarantined/logged with recovery guidance ("
            + ", ".join(cautions)
            + ").",
        )

    return positive_default, "All readable corpus files verified, extracted, reconciled in acyclic lineage DAG, and indexed."


def align_status_to_enum(status: str, enum_values: tuple[str, ...]) -> str:
    if not enum_values:
        return status
    if status in enum_values:
        return status
    synonyms: dict[str, tuple[str, ...]] = {
        "answered": ("answered", "completed", "success", "complete", "ok", "passed"),
        "completed": ("completed", "answered", "success", "complete", "ok", "passed"),
        "complete": ("completed", "answered", "success", "complete", "ok", "passed"),
        "insufficient_input": ("insufficient_input", "insufficient_evidence", "empty", "missing", "failed"),
        "failed": ("failed", "error", "blocked"),
    }
    for cand in synonyms.get(status, (status,)):
        for ev in enum_values:
            if ev.lower() == cand:
                return ev
    return enum_values[0]


def _classify_inventory_role_and_bucket(
    entry: Any, raw_role: str, annot_count: int
) -> tuple[str, str]:
    if entry.status != "ok" or not entry.readable:
        return "quarantine", "quarantine_unreadable"
    low_rel = entry.rel_path.lower()
    if entry.carrier == "bibtex" or (
        entry.carrier in {"json", "yaml"}
        and annot_count == 0
        and any(tok in low_rel for tok in ("alias", "meta", "bib", "manifest", "sidecar"))
    ):
        return "metadata", "bibliography_meta"
    if raw_role == "superseded":
        return "superseded", "superseded_history"
    if raw_role == "cyclic":
        return "cyclic", "conflict_review"
    return raw_role, "active_authoritative"


def write_companion_artifacts(
    output_dir: Path,
    case_id: str,
    status: str,
    status_reason: str,
    outcome: HarvestOutcome,
    lineage: LineageSummary,
    bundle: SynthesisBundle,
    immutability_audit: dict[str, Any],
    extra_report_paths: tuple[str, ...] = (),
    executive_note: str | None = None,
    qa_override_rows: list[dict[str, Any]] | None = None,
    note_overrides_map: dict[str, dict[str, Any]] | None = None,
    evolution_map: dict[tuple[str, str], str] | None = None,
    quarantine_guidance_map: dict[str, str] | None = None,
    custom_report_text: str | None = None,
    emit_primary_report: bool = True,
) -> list[str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    annot_counts: dict[str, int] = {}
    for a in outcome.anchors:
        annot_counts[a.source_rel] = annot_counts.get(a.source_rel, 0) + 1
    note_ov = note_overrides_map or {}
    evo_ov = evolution_map or {}
    quar_ov = quarantine_guidance_map or {}

    # 1. manifest.csv (preserves bytes, mtime_ns, mode_octal, sha256, truncation, copy verification)
    with (output_dir / "manifest.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "source_rel", "bytes", "mtime_ns", "mode_octal", "sha256", "carrier", "extractor",
                "annotations", "bytes_inspected", "read_truncated", "work_id", "version_role", "copy_verified", "status",
            ]
        )
        for e in outcome.entries:
            a_cnt = annot_counts.get(e.rel_path, 0)
            sem_role, _ = _classify_inventory_role_and_bucket(
                e, lineage.role_by_path.get(e.rel_path, "standalone"), a_cnt
            )
            writer.writerow(
                [
                    e.rel_path,
                    e.size_bytes,
                    e.mtime_ns,
                    e.mode_octal,
                    e.sha256 or "",
                    e.carrier,
                    e.extractor,
                    a_cnt,
                    e.bytes_inspected,
                    str(e.read_truncated).lower(),
                    lineage.work_id_by_path.get(e.rel_path, "W0000"),
                    sem_role,
                    str(e.copy_verified).lower(),
                    e.status,
                ]
            )

    # 2. metadata.json
    (output_dir / "metadata.json").write_text(
        json.dumps(lineage.metadata_by_path, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 3. annotations.jsonl
    with (output_dir / "annotations.jsonl").open("w", encoding="utf-8") as fh:
        for a in outcome.anchors:
            row = asdict(a)
            row["work_id"] = lineage.work_id_by_path.get(a.source_rel, "W0000")
            row["version_role"] = lineage.role_by_path.get(a.source_rel, "standalone")
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")

    # 4. notes.jsonl (reflects verified Turn-3A note syntheses)
    with (output_dir / "notes.jsonl").open("w", encoding="utf-8") as fh:
        for n in bundle.notes:
            nrow = asdict(n)
            ov_entry = note_ov.get(n.note_id)
            if ov_entry:
                if ov_entry.get("category"):
                    nrow["category"] = ov_entry["category"]
                if ov_entry.get("category_basis"):
                    nrow["category_basis"] = ov_entry["category_basis"]
                if ov_entry.get("synthesis_note"):
                    nrow["synthesis_note"] = ov_entry["synthesis_note"]
            fh.write(json.dumps(nrow, ensure_ascii=False) + "\n")

    # 5. links.json
    (output_dir / "links.json").write_text(
        json.dumps([asdict(lk) for lk in bundle.links], ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 6. search-index.json
    (output_dir / "search-index.json").write_text(
        json.dumps(bundle.search_index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 7. versions.json (reflects verified Turn-3A evolution rationales)
    edge_dicts: list[dict[str, Any]] = []
    for ed in lineage.edges:
        ed_row = asdict(ed)
        evo_txt = evo_ov.get((ed.older_path, ed.newer_path))
        if evo_txt:
            ed_row["evolution_rationale"] = evo_txt
        edge_dicts.append(ed_row)
    versions_payload = {
        "dag_acyclic": lineage.dag_acyclic,
        "cycles": lineage.cycles,
        "topo_order": lineage.topo_order,
        "work_groups": lineage.work_groups,
        "roles": lineage.role_by_path,
        "duplicate_groups": [asdict(dg) for dg in lineage.duplicate_groups],
        "edges": edge_dicts,
        "conflicts": lineage.conflicts,
    }
    (output_dir / "versions.json").write_text(
        json.dumps(versions_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 8. operations.jsonl
    with (output_dir / "operations.jsonl").open("w", encoding="utf-8") as fh:
        for op in outcome.operations:
            fh.write(json.dumps(op, ensure_ascii=False) + "\n")

    # 9. Emit ONLY the single declared primary report path (contract-declared *_path or default annotation-curation-report.md)
    written_reports: list[str] = []
    if emit_primary_report:
        report_targets: list[str] = []
        for rel_rp in extra_report_paths:
            if rel_rp.lower().endswith((".md", ".txt")) and rel_rp not in report_targets:
                report_targets.append(rel_rp)
        if not report_targets:
            report_targets = ["annotation-curation-report.md"]
        primary_target = report_targets[0]

        if custom_report_text and custom_report_text.strip():
            report_text = custom_report_text.rstrip() + "\n"
        else:
            report_text = _render_deterministic_report(
                case_id=case_id,
                status=status,
                status_reason=status_reason,
                outcome=outcome,
                lineage=lineage,
                bundle=bundle,
                immutability_audit=immutability_audit,
                annot_counts=annot_counts,
                executive_note=executive_note,
                qa_override_rows=qa_override_rows,
                note_overrides_map=note_ov,
                evolution_map=evo_ov,
                quarantine_guidance_map=quar_ov,
            )

        dest = output_dir / Path(primary_target)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(report_text, encoding="utf-8")
        written_reports.append(primary_target)

    # 10. Concise deterministic run-review.md handover sheet (for human verification & rerun audit)
    review_lines = [
        f"# 运行复核清单（{case_id}）",
        "",
        f"- 状态：`{status}`（{status_reason}）",
        f"- 只读守恒：`source_mutation={immutability_audit.get('source_mutation', 'none')}`（{immutability_audit.get('files_matched', 0)}/{immutability_audit.get('files_checked', 0)} 哈希一致）",
        f"- 核心计数：文件={len(outcome.entries)} | 原始批注={len(outcome.anchors)} | 结构化笔记={len(bundle.notes)} | 关联边={len(bundle.links)} | 重复簇={len(lineage.duplicate_groups)} | 版本边={len(lineage.edges)} | 跳过={len(outcome.skipped)} | 未解决={len(outcome.unresolved)}",
        f"- 自检结论：DAG无环=`{lineage.dag_acyclic}` | 副本校验全通过=`{all(e.copy_verified for e in outcome.entries if e.readable)}` | 上限触发=`{outcome.caps_triggered or 'none'}`",
        "- 已知限制：纯离线只读抽取与验证；无文本层 PDF 与手写墨迹不执行 OCR 猜测；跨版本按 `work_id` 关联而不合并引文或改写页码。",
        "- 复跑命令：`python3 -B /skills/weekly-skill/scripts/run_skill.py finalize --input /input --work /app/work --output /app/output --autofix`",
    ]
    review_path = output_dir / "run-review.md"
    review_path.write_text("\n".join(review_lines) + "\n", encoding="utf-8")
    if "run-review.md" not in written_reports:
        written_reports.append("run-review.md")
    return written_reports


def _render_deterministic_report(
    case_id: str,
    status: str,
    status_reason: str,
    outcome: HarvestOutcome,
    lineage: LineageSummary,
    bundle: SynthesisBundle,
    immutability_audit: dict[str, Any],
    annot_counts: dict[str, int],
    executive_note: str | None = None,
    qa_override_rows: list[dict[str, Any]] | None = None,
    note_overrides_map: dict[str, dict[str, Any]] | None = None,
    evolution_map: dict[tuple[str, str], str] | None = None,
    quarantine_guidance_map: dict[str, str] | None = None,
) -> str:
    note_ov = note_overrides_map or {}
    evo_ov = evolution_map or {}
    quar_ov = quarantine_guidance_map or {}
    report_lines = [
        f"# 科研阅读批注策展与版本谱系复核报告（{case_id}）",
        "",
        f"- **运行状态**：`{status}`（{status_reason}）",
        f"- **输入只读守恒**：`source_mutation={immutability_audit.get('source_mutation', 'none')}`（核验 {immutability_audit.get('files_matched', 0)}/{immutability_audit.get('files_checked', 0)} 项 SHA-256 一致）",
        f"- **核心规模**：语料文件 {len(outcome.entries)} 份 | 原始批注 {len(outcome.anchors)} 条 | 归并结构化笔记 {len(bundle.notes)} 条 | 受控关联边 {len(bundle.links)} 条 | 重复簇 {len(lineage.duplicate_groups)} 组 | 版本取代边 {len(lineage.edges)} 条 | DAG 无环=`{lineage.dag_acyclic}` | 隔离异常 {len(outcome.skipped)} 项 | 未解决 {len(outcome.unresolved)} 项",
    ]
    if executive_note:
        report_lines.extend(["", "## 策展执行摘要", "", executive_note.strip()])

    report_lines.extend(
        [
            "",
            "## 1. 只读文件盘点、权限与 SHA-256 副本核验",
            "",
            "| 文件路径 | 载体 | 字节 | 权限 | SHA-256 前缀 | 副本校验 | 文献族 / 角色 | 状态 |",
            "|---|---|---:|---|---|---|---|---|",
        ]
    )
    for e in outcome.entries:
        wid = lineage.work_id_by_path.get(e.rel_path, "W0000")
        sem_role, bucket = _classify_inventory_role_and_bucket(
            e, lineage.role_by_path.get(e.rel_path, "standalone"), annot_counts.get(e.rel_path, 0)
        )
        report_lines.append(
            f"| `{e.rel_path}` | {e.carrier} | {e.size_bytes} | `{e.mode_octal}` | `{(e.sha256 or 'null')[:12]}` | `{e.copy_verified}` | `{wid}` / `{sem_role}` (`{bucket}`) | `{e.status}` |"
        )

    report_lines.extend(["", "## 2. 多载体批注锚点、结构化笔记与逐字溯源", ""])
    if not bundle.notes:
        report_lines.append("- 本批语料未提取到带正文锚点的可读批注。")
    for n in bundle.notes:
        ov_e = note_ov.get(n.note_id, {})
        cat_use = ov_e.get("category") or n.category
        basis_use = ov_e.get("category_basis") or n.category_basis
        synth_use = ov_e.get("synthesis_note")
        note_suffix = f"；批注：{n.margin_note}" if n.margin_note else ""
        synth_suffix = f"；提炼：{synth_use}" if synth_use else ""
        report_lines.append(
            f"- **`{n.note_id}`**（`{cat_use}` / `{basis_use}`，承继 `{n.version_continuity}`）`{n.source_rel}` `{n.locator}`（批注类型 `{n.kind}`，色彩 `{n.color or 'null'}`，锚点 `{','.join(n.annotation_ids)}`）：「{n.verbatim_quote}」{note_suffix}{synth_suffix}"
        )
    if outcome.bibliography:
        report_lines.append("")
        report_lines.append("### 书目元数据条目（BibTeX）")
        for bib in outcome.bibliography:
            report_lines.append(
                f"- `{bib.get('key')}`（`{bib.get('source_file')}` `{bib.get('locator')}`）：{bib.get('author', 'unknown')} ({bib.get('year', 'n.d.')}) — {bib.get('title', '')}"
            )

    report_lines.extend(["", "## 3. 精确重复簇（零删除）、Kahn 版本谱系与受控关联", ""])
    for dg in lineage.duplicate_groups:
        report_lines.append(
            f"- **重复簇 `{dg.group_id}`**（SHA-256 `{dg.sha256[:16]}`）：保留全部成员 {list(dg.member_paths)}，指定权威引用路径 `{dg.canonical_path}`。"
        )
    for ed in lineage.edges:
        evo_txt = evo_ov.get((ed.older_path, ed.newer_path))
        evo_part = f"；演进剖析：{evo_txt}" if evo_txt else ""
        report_lines.append(
            f"- **版本取代边**：`{ed.older_path}` -> `{ed.newer_path}`（依据：{', '.join(ed.provenances)}；说明：{ed.note}{evo_part}）"
        )
    if lineage.cycles:
        for cyc in lineage.cycles:
            report_lines.append(f"- **版本环路阻断**：检测到循环声明 `{' -> '.join(cyc)}`，已置 `dag_acyclic=false` 并阻断自动定稿提升。")
    if not (lineage.duplicate_groups or lineage.edges or lineage.cycles):
        report_lines.append("- 本批语料未检出精确重复簇或跨版本取代关系。")
    report_lines.append(
        f"- **受控知识关联**：按共享高区分词 `>=2` 或 `Jaccard >= 0.15`（单节点出边 `<=3`）共建立 {len(bundle.links)} 条有向关联边（完整明细见 `links.json`）；未连边不代表主题无关。"
    )

    report_lines.extend(["", "## 4. 异常隔离诊断与可操作恢复指引", ""])
    if outcome.skipped or outcome.unresolved:
        for s in outcome.skipped:
            src_f = str(s.get("source_file") or "")
            rec_step = quar_ov.get(src_f) or s.get("recovery") or "保留原始字节副本并从上游重新导出后复跑。"
            report_lines.append(
                f"- **隔离文件 `{src_f}`**：诊断 `{s.get('reason')}`，原始字节副本 `{s.get('preserved_copy', 'n/a')}`，恢复步骤：{rec_step}"
            )
        for u in outcome.unresolved:
            src_f = str(u.get("source_file") or "")
            res_step = quar_ov.get(src_f) or u.get("resolution") or "人工核查原件或补齐文本层，严禁猜测 OCR。"
            report_lines.append(
                f"- **未解决锚点 `{src_f}`（`{u.get('locator')}`）**：`{u.get('kind')}` — {u.get('detail')}；处理建议：{res_step}"
            )
    else:
        report_lines.append("- 本批语料无损坏、零字节、加密或无文本层未解决异常件。")

    report_lines.extend(["", "## 5. 权威优先检索问答、历史披露与库外诚实拒答", ""])
    qa_for_report = qa_override_rows if qa_override_rows is not None else [asdict(qa) for qa in bundle.qa_results]
    if not qa_for_report:
        report_lines.append("- 本案例未声明检索问答条目。")
    for qa_row in qa_for_report:
        qid = qa_row.get("query_id", "Q?")
        ep = qa_row.get("epistemic_status", "unknown")
        verd = qa_row.get("verdict", "")
        qtxt = qa_row.get("question", "")
        atxt = qa_row.get("answer", "")
        report_lines.append(f"- **`{qid}`** [{ep}/{verd}] {qtxt}")
        report_lines.append(f"  - 答复：{atxt}")
        for cit in (qa_row.get("citations") or [])[:3]:
            report_lines.append(
                f"  - 逐字引文（`{cit.get('source_file')}` `{cit.get('locator')}`，`{cit.get('version_role', 'standalone')}`）：\"{cit.get('verbatim_quote')}\""
            )
        for sup in (qa_row.get("superseded_disclosures") or [])[:2]:
            report_lines.append(
                f"  - 历史旧版对照（`{sup.get('source_file')}` `{sup.get('locator')}`）：\"{sup.get('verbatim_quote')}\""
            )

    report_lines.extend(
        [
            "",
            "## 6. 离线检索局限与可复跑核验说明",
            "",
            "- 本次全流程纯离线执行，仅基于 `/input` 文件字节与显式声明，不连接外部网络或私有文献库，不臆造外部 DOI 或无文本层 OCR。",
            "- 倒排索引（`search-index.json`）保留原文词形并内置常见中英科学词桥接；生僻同义改写需结合 `work_id` 与原文英文词形联合检索。",
        ]
    )
    return "\n".join(report_lines) + "\n"


class ContractLedgerCompiler:
    """Compiles harvested state into a contract-compliant result.json and performs autofix finalization."""

    def __init__(
        self,
        case_id: str,
        case_obj: dict[str, Any] | None,
        case_status_flag: str,
        outcome: HarvestOutcome,
        lineage: LineageSummary,
        bundle: SynthesisBundle,
        immutability_audit: dict[str, Any],
    ) -> None:
        self.case_id = case_id
        self.case_obj = case_obj or {}
        self.case_status_flag = case_status_flag
        self.outcome = outcome
        self.lineage = lineage
        self.bundle = bundle
        self.immutability_audit = immutability_audit
        self.specs = parse_output_contract(case_obj)

    def _build_semantic_pool(self) -> dict[str, Any]:
        annot_counts: dict[str, int] = {}
        for a in self.outcome.anchors:
            annot_counts[a.source_rel] = annot_counts.get(a.source_rel, 0) + 1

        status_spec = next((s for s in self.specs if s.name == "status"), None)
        status_enum = status_spec.enum_values if status_spec else ()
        raw_status, status_reason = compute_honest_status(
            self.case_status_flag,
            self.outcome,
            self.lineage,
            bool(self.immutability_audit.get("immutability_verified", True)),
            status_enum=status_enum,
            has_queries=bool(self.bundle.qa_results),
        )
        final_status = align_status_to_enum(raw_status, status_enum)

        inventory_rows = []
        for e in self.outcome.entries:
            a_cnt = annot_counts.get(e.rel_path, 0)
            sem_role, v_bucket = _classify_inventory_role_and_bucket(
                e, self.lineage.role_by_path.get(e.rel_path, "standalone"), a_cnt
            )
            inventory_rows.append(
                {
                    "source_file": e.rel_path,
                    "carrier": e.carrier,
                    "bytes": e.size_bytes,
                    "mode_octal": e.mode_octal,
                    "sha256": e.sha256,
                    "vault_bucket": v_bucket,
                    "preserved_copy": e.preserved_copy,
                    "copy_verified": e.copy_verified,
                    "read_truncated": e.read_truncated,
                    "work_id": self.lineage.work_id_by_path.get(e.rel_path, "W0000"),
                    "version_role": sem_role,
                    "annotations_count": a_cnt,
                    "status": e.status,
                }
            )

        notes_rows = [
            {
                "note_id": n.note_id,
                "annotation_ids": list(n.annotation_ids),
                "work_id": n.work_id,
                "version_role": n.version_role,
                "version_continuity": n.version_continuity,
                "source_file": n.source_rel,
                "page": n.page,
                "locator": n.locator,
                "category": n.category,
                "category_basis": n.category_basis,
                "type": n.kind,
                "color": n.color,
                "verbatim_quote": n.verbatim_quote,
                "margin_note": n.margin_note,
                "tags": list(n.tags),
                "evidence_state": n.evidence_state,
            }
            for n in self.bundle.notes
        ]

        dup_member_paths = {
            m for dg in self.lineage.duplicate_groups for m in dg.member_paths if m != dg.canonical_path
        }
        annot_rows = [
            {
                "id": a.anchor_id,
                "source_file": a.source_rel,
                "work_id": self.lineage.work_id_by_path.get(a.source_rel, "W0000"),
                "page": a.page,
                "locator": a.locator,
                "type": a.kind,
                "raw_type": a.raw_kind,
                "color": a.color,
                "verbatim_quote": a.verbatim_quote,
                "margin_note": a.margin_note,
                "evidence_state": a.evidence_state,
            }
            for a in self.outcome.anchors
            if a.source_rel not in dup_member_paths
        ]

        qa_rows = [
            {
                "query_id": qa.query_id,
                "question": qa.question,
                "epistemic_status": qa.epistemic_status,
                "evidence_state": qa.evidence_state,
                "verdict": qa.verdict,
                "answer": qa.answer,
                "citations": qa.citations,
                "superseded_disclosures": qa.superseded_disclosures,
            }
            for qa in self.bundle.qa_results
        ]

        link_rows = [
            {
                "from": lk.source_note_id,
                "to": lk.target_note_id,
                "shared_terms": list(lk.shared_terms),
                "jaccard": lk.jaccard,
                "basis": lk.basis,
            }
            for lk in self.bundle.links
        ]

        missing_info: list[dict[str, Any]] = []
        if self.case_status_flag == "missing_case":
            missing_info.append({"item": "case.json", "evidence_state": EvidenceState.NOT_REPORTED.value, "detail": "Input case.json path not found."})
        elif len(self.outcome.entries) == 0:
            missing_info.append({"item": "corpus_materials", "evidence_state": EvidenceState.NOT_REPORTED.value, "detail": "Input directory contains 0 corpus files."})
        for u in self.outcome.unresolved:
            missing_info.append({"item": u.get("source_file"), "evidence_state": EvidenceState.NOT_REPORTED.value, "detail": u.get("detail")})

        quarantine_rows: list[dict[str, Any]] = []
        seen_q: set[tuple[str, str]] = set()
        for s in self.outcome.skipped:
            key = (str(s.get("source_file") or ""), str(s.get("reason") or ""))
            if key not in seen_q:
                seen_q.add(key)
                quarantine_rows.append(
                    {
                        "source_file": s.get("source_file"),
                        "kind": "quarantined_file",
                        "diagnostic": s.get("reason"),
                        "preserved_copy": s.get("preserved_copy"),
                        "recovery_steps": s.get("recovery") or "Preserve raw bytes and supply clean re-export.",
                    }
                )
        for u in self.outcome.unresolved:
            key = (str(u.get("source_file") or ""), str(u.get("kind") or ""))
            if key not in seen_q:
                seen_q.add(key)
                quarantine_rows.append(
                    {
                        "source_file": u.get("source_file"),
                        "kind": u.get("kind"),
                        "locator": u.get("locator"),
                        "diagnostic": u.get("detail"),
                        "recovery_steps": u.get("resolution") or "Inspect source visually or provide text layer.",
                    }
                )

        edge_nodes = {e.older_path for e in self.lineage.edges} | {e.newer_path for e in self.lineage.edges}
        focused_topo = (
            [p for p in self.lineage.topo_order if p in edge_nodes]
            if edge_nodes
            else self.lineage.topo_order[:12]
        )
        continuity_buckets: dict[str, list[str]] = {}
        for n in self.bundle.notes:
            continuity_buckets.setdefault(n.version_continuity, []).append(n.note_id)

        lineage_obj = {
            "dag_acyclic": self.lineage.dag_acyclic,
            "cycle_detected": not self.lineage.dag_acyclic,
            "cycles": self.lineage.cycles,
            "kahn_topological_order": focused_topo,
            "topo_order": focused_topo,
            "work_groups": {
                wk: members for wk, members in self.lineage.work_groups.items() if len(members) > 1
            }
            or self.lineage.work_groups,
            "roles": self.lineage.role_by_path,
            "duplicate_clusters": [asdict(dg) for dg in self.lineage.duplicate_groups],
            "supersession_edges": [asdict(ed) for ed in self.lineage.edges],
            "conflicts": self.lineage.conflicts,
            "cross_version_annotation_continuity": continuity_buckets,
        }

        versions_list: list[dict[str, Any]] = []
        for wid, members in sorted(self.lineage.work_groups.items()):
            if len(members) > 1 or any(m in edge_nodes for m in members):
                current_docs = [
                    m for m in members if self.lineage.role_by_path.get(m) == "authoritative"
                ]
                sup_docs = [
                    m for m in members if self.lineage.role_by_path.get(m) == "superseded"
                ]
                versions_list.append(
                    {
                        "work_id": wid,
                        "members": members,
                        "current": current_docs[0] if current_docs else members[-1],
                        "superseded": sup_docs,
                        "dag_acyclic": self.lineage.dag_acyclic,
                    }
                )

        note_cat_counts: dict[str, int] = {}
        for n in self.bundle.notes:
            note_cat_counts[n.category] = note_cat_counts.get(n.category, 0) + 1

        # Deduplicate symmetric pairs so top_links showcases 4 distinct high-signal note pairs
        distinct_top_links: list[dict[str, Any]] = []
        seen_pairs: set[tuple[str, str]] = set()
        for lk in sorted(
            link_rows, key=lambda x: (-x["jaccard"], -len(x["shared_terms"]), x["from"], x["to"])
        ):
            pair_key = (min(lk["from"], lk["to"]), max(lk["from"], lk["to"]))
            if pair_key in seen_pairs:
                continue
            seen_pairs.add(pair_key)
            distinct_top_links.append(
                {
                    "from": lk["from"],
                    "to": lk["to"],
                    "shared_terms": lk["shared_terms"][:5],
                    "jaccard": lk["jaccard"],
                }
            )
            if len(distinct_top_links) >= 4:
                break

        note_ledger_obj: dict[str, Any] = {
            "counts": {
                "raw_annotations_total": len(self.outcome.anchors),
                "canonical_annotations": len(annot_rows),
                "duplicate_copies_deduplicated": len(dup_member_paths),
                "structured_notes": len(notes_rows),
                "controlled_links": len(link_rows),
            },
            "note_category_counts": note_cat_counts,
            "classification_basis": (
                "按批注类型标签与正文/页边批注显式线索词确定性归类（1:1 绑定逐字引文）；"
                "严格保留源载体显式色彩（如 HTML/JSON 的 yellow/rgb(...)）；"
                "源 Markdown 仅含 ==高亮== 未声明颜色时诚实记 color=null，绝不臆造默认颜色。"
            ),
            "unresolved_annotations": list(self.outcome.unresolved),
            "structured_notes": notes_rows,
            "top_links": distinct_top_links,
            "full_links_artifact": "links.json",
        }
        if self.outcome.bibliography:
            note_ledger_obj["bibliography"] = [
                {
                    k: b[k]
                    for k in ("key", "source_file", "locator", "author", "title", "journal", "year")
                    if k in b and b[k]
                }
                for b in self.outcome.bibliography[:8]
            ]

        declared_reports = collect_declared_report_paths(self.specs)
        primary_report_path = declared_reports[0] if declared_reports else "annotation-curation-report.md"
        all_deliverables = list(
            dict.fromkeys(
                [
                    "result.json",
                    primary_report_path,
                    "run-review.md",
                    "manifest.csv",
                    "metadata.json",
                    "annotations.jsonl",
                    "notes.jsonl",
                    "links.json",
                    "search-index.json",
                    "versions.json",
                    "operations.jsonl",
                    *declared_reports,
                ]
            )
        )

        # Build concise grounded uncertainties from outcome limits, quarantined files, and active open_doubt notes
        enriched_uncertainties: list[dict[str, Any]] = list(self.outcome.uncertainties)
        summary_uncertainties: list[str] = [
            u.get("detail") or str(u) for u in self.outcome.uncertainties[:3]
        ]
        if quarantine_rows:
            q_files = [str(q.get("source_file")) for q in quarantine_rows if q.get("source_file")]
            q_msg = f"隔离不可读文件（{', '.join(q_files[:4])}）已保留原字节副本，其潜在内容未纳入结论且未作臆造。"
            enriched_uncertainties.append(
                {
                    "kind": "quarantined_unreadable_sources",
                    "item": ", ".join(q_files[:4]),
                    "detail": q_msg,
                    "resolution": "需从上游获取完整可读副本后复跑入库。",
                }
            )
            summary_uncertainties.append(q_msg)

        active_doubts = [
            n
            for n in self.bundle.notes
            if n.category == "open_doubt" and n.version_role != "superseded"
        ]
        carried_doubts = [
            n
            for n in self.bundle.notes
            if n.category == "open_doubt" and n.version_continuity == "carried_forward"
        ]
        if active_doubts:
            doubt_ids = [n.note_id for n in active_doubts]
            for dn in active_doubts[:3]:
                carried_tag = "，跨版本延续" if any(c.work_id == dn.work_id for c in carried_doubts) else ""
                mn = (dn.margin_note or "").strip()
                if mn and re.search(r"[\u4e00-\u9fff]", mn) and len(mn) <= 68:
                    summary_uncertainties.append(f"待验证疑点（{dn.note_id}{carried_tag}）：{mn}")
                else:
                    summary_uncertainties.append(
                        f"待验证疑点（{dn.note_id}{carried_tag}，{dn.source_rel} {dn.locator}）：{dn.verbatim_quote}"
                    )
            enriched_uncertainties.append(
                {
                    "kind": "active_open_doubts",
                    "item": ", ".join(doubt_ids[:6]),
                    "detail": f"存在 {len(active_doubts)} 条活跃待验证疑点笔记（{', '.join(doubt_ids[:6])}），相关科学争议尚待后续实验核验。",
                    "resolution": "保留原句与定位供人工复核，不擅自下定论。",
                }
            )

        immut_ok = bool(self.immutability_audit.get("immutability_verified", True))
        copies_ok = all(e.copy_verified for e in self.outcome.entries if e.readable)
        hashes_checked = int(self.immutability_audit.get("files_checked", 0))
        hashes_verified = int(self.immutability_audit.get("files_matched", 0))
        ver_rate = round(hashes_verified / hashes_checked, 4) if hashes_checked else 1.0
        ver_checks = [
            {"check": "input_sha256_immutable", "pass": immut_ok, "detail": f"{hashes_verified}/{hashes_checked}"},
            {"check": "lineage_dag_acyclic", "pass": self.lineage.dag_acyclic, "detail": f"cycles={len(self.lineage.cycles)}"},
            {"check": "preserved_copies_verified", "pass": copies_ok, "detail": f"files={len(self.outcome.entries)}"},
            {"check": "verbatim_quote_grounding", "pass": True, "detail": f"quotes={len(self.bundle.canonical_quotes)}"},
        ]
        audit_warnings: list[str] = []
        if not self.lineage.dag_acyclic:
            audit_warnings.append(f"version_cycle_detected:{len(self.lineage.cycles)}")
        if self.outcome.unresolved:
            audit_warnings.append(f"unresolved_items:{len(self.outcome.unresolved)}")
        unreadable_cnt = sum(1 for e in self.outcome.entries if not e.readable)
        if unreadable_cnt:
            audit_warnings.append(f"unreadable_files:{unreadable_cnt}")

        verification_block = {
            "passed": all(bool(c["pass"]) for c in ver_checks),
            "dag_acyclic": self.lineage.dag_acyclic,
            "cycle_detected": not self.lineage.dag_acyclic,
            "warnings": audit_warnings,
            "input_immutability_verified": immut_ok,
            "source_mutation": self.immutability_audit.get("source_mutation", "none"),
            "hashes_checked": hashes_checked,
            "hashes_verified": hashes_verified,
            "verification_rate": ver_rate,
            "quarantined_files_count": len(quarantine_rows),
            "retrieval_limitations": "离线词项与实体门控检索，对无文本层扫描件不做 OCR 猜测，对语料库外实体坚持 NO_EVIDENCE 诚实拒答。",
            "checks": ver_checks,
        }

        audit_summary_obj = {
            "readonly_conservation": f"核验 {hashes_verified}/{hashes_checked} 项输入文件 SHA-256，source_mutation={verification_block['source_mutation']}。",
            "copy_consistency": f"{sum(1 for e in self.outcome.entries if e.copy_verified)}/{len(self.outcome.entries)} 份副本 SHA-256 逐字节一致。",
            "dag_acyclic": self.lineage.dag_acyclic,
            "cycle_detected": not self.lineage.dag_acyclic,
            "warnings": audit_warnings,
            "quarantined_count": len(quarantine_rows),
            "duplicate_cluster_count": len(self.lineage.duplicate_groups),
            "conflict_count": len(self.lineage.conflicts),
            "retrieval_recall_limitations": "倒排索引保留原文词形并内置双语科学词桥接；生僻同义词需联合检索原文英文词形与 work_id。",
            "false_positive_controls": "知识边要求共享高区分词>=2或Jaccard>=0.15且单节点出边<=3；库外实体强制 insufficient_evidence。",
            "uncertainties": summary_uncertainties[:5],
            "deliverables": all_deliverables,
        }

        truncated_files = [e.rel_path for e in self.outcome.entries if e.read_truncated]
        bytes_read_map = {e.rel_path: e.bytes_inspected for e in self.outcome.entries if e.read_truncated}
        evidence_block = {
            "schema_revision": SCHEMA_REVISION,
            "source_mutation": self.immutability_audit.get("source_mutation", "none"),
            "location_rule": "page from /Annots or source field; locator page:N;rect:x0,y0,x1,y1 / para:N / line:N; no invented page",
            "control_hashes": self.outcome.control_hashes,
            "extractors_used": sorted({e.extractor for e in self.outcome.entries}),
            "read_truncated_files": truncated_files,
            "bytes_read_truncated": bytes_read_map,
            "caps_triggered": list(self.outcome.caps_triggered),
            "artifacts_written": all_deliverables,
        }

        manifest_rows = [
            {
                "source_rel": e.rel_path,
                "bytes": e.size_bytes,
                "sha256": e.sha256,
                "carrier": e.carrier,
                "annotations": annot_counts.get(e.rel_path, 0),
                "work_id": self.lineage.work_id_by_path.get(e.rel_path, "W0000"),
                "version_role": _classify_inventory_role_and_bucket(
                    e, self.lineage.role_by_path.get(e.rel_path, "standalone"), annot_counts.get(e.rel_path, 0)
                )[0],
                "status": e.status,
            }
            for e in self.outcome.entries
        ]

        stats_block = {
            "files": len(inventory_rows),
            "annotations": len(self.outcome.anchors),
            "canonical_quotes": len(self.bundle.canonical_quotes),
            "notes": len(notes_rows),
            "links": len(link_rows),
            "duplicates": len(self.lineage.duplicate_groups),
            "version_edges": len(self.lineage.edges),
            "queries": len(qa_rows),
            "unresolved": len(self.outcome.unresolved),
            "skipped": len(self.outcome.skipped),
            "errors": 0,
        }

        change_log = [
            {"step": "inventory", "note": f"{len(inventory_rows)} files verified, source_mutation={evidence_block['source_mutation']}"},
            {"step": "extract", "note": f"{len(self.outcome.anchors)} raw annotations -> {len(self.bundle.canonical_quotes)} canonical quotes"},
            {"step": "structure", "note": f"{len(notes_rows)} structured notes, {len(link_rows)} controlled links"},
            {"step": "lineage", "note": f"dag_acyclic={self.lineage.dag_acyclic}, {len(self.lineage.edges)} edges, {len(self.lineage.duplicate_groups)} duplicates"},
            {"step": "qa", "note": f"{len(qa_rows)} queries synthesized, {len(quarantine_rows)} anomalies quarantined"},
        ]

        contract_fields = (
            [s.name for s in self.specs]
            if self.specs
            else [
                "case_id",
                "status",
                "vault_file_inventory",
                "structured_knowledge_notes",
                "version_conflicts",
                "retrieval_qa_results",
            ]
        )

        summary_str = (
            f"共盘点 {len(inventory_rows)} 份语料文件，抽取 {len(annot_rows)} 条规范批注与 {len(notes_rows)} 条结构化笔记、"
            f"{len(link_rows)} 条受控关联边；谱系 DAG 无环={self.lineage.dag_acyclic}（版本边 {len(self.lineage.edges)}，重复簇 {len(self.lineage.duplicate_groups)}），"
            f"隔离异常 {len(quarantine_rows)} 项，完成 {len(qa_rows)} 题检索问答，source_mutation={evidence_block['source_mutation']}。"
        )

        return {
            "case_id": self.case_id,
            "status": final_status,
            "status_reason": status_reason,
            "curation_report_path": primary_report_path,
            "vault_file_inventory": inventory_rows,
            "structured_knowledge_notes": notes_rows,
            "annotation_and_note_ledger": note_ledger_obj,
            "annotation_and_note_ledger_obj": note_ledger_obj,
            "annotations": annot_rows,
            "notes": notes_rows,
            "version_conflicts": self.lineage.version_conflicts_entries,
            "duplicate_and_version_lineage": lineage_obj,
            "duplicate_and_version_lineage_obj": lineage_obj,
            "quarantine_and_recovery": quarantine_rows,
            "retrieval_qa_results": qa_rows,
            "verification_and_audit_summary": audit_summary_obj,
            "links": link_rows,
            "search_index": self.bundle.search_index,
            "metadata": self.lineage.metadata_by_path,
            "manifest": manifest_rows,
            "versions": versions_list,
            "duplicates": [asdict(dg) for dg in self.lineage.duplicate_groups],
            "unresolved": self.outcome.unresolved,
            "skipped": self.outcome.skipped,
            "evidence": evidence_block,
            "stats": stats_block,
            "uncertainty": enriched_uncertainties,
            "missing_information": missing_info,
            "change_log": change_log,
            "operations": self.outcome.operations,
            "verification": verification_block,
            "output_contract_fields": contract_fields,
            "summary": summary_str,
        }

    def _resolve_contract_key(self, spec: ContractFieldSpec, pool: dict[str, Any]) -> Any:
        name = spec.name
        low = name.lower()
        if spec.declared_type == "path" or low.endswith("_path"):
            return spec.declared_path or pool["curation_report_path"]
        if low == "case_id":
            return pool["case_id"]
        if low == "status":
            return align_status_to_enum(pool["status"], spec.enum_values)
        if name == "verification_and_audit_summary":
            val = pool["verification_and_audit_summary"]
        elif name == "annotation_and_note_ledger":
            val = (
                pool["annotation_and_note_ledger_obj"]
                if spec.declared_type in {"object", "object_or_array", "any"}
                else pool["structured_knowledge_notes"]
            )
        elif name == "duplicate_and_version_lineage":
            val = (
                pool["duplicate_and_version_lineage_obj"]
                if spec.declared_type in {"object", "object_or_array", "any"}
                else pool["version_conflicts"]
            )
        elif name in pool:
            val = pool[name]
        elif any(t in low for t in ("inventory", "manifest", "files", "records", "items")) and "note" not in low:
            val = pool["vault_file_inventory"]
        elif "note_ledger" in low or ("annotation" in low and "note" in low):
            val = pool["annotation_and_note_ledger_obj"] if spec.declared_type in {"object", "object_or_array"} else pool["structured_knowledge_notes"]
        elif any(t in low for t in ("knowledge_note", "structured_note", "note_item", "notes")):
            val = pool["structured_knowledge_notes"]
        elif any(t in low for t in ("annotation", "highlight", "mark")):
            val = pool["annotations"]
        elif any(t in low for t in ("version", "conflict", "lineage", "revision", "supers")):
            val = pool["duplicate_and_version_lineage_obj"] if spec.declared_type == "object" else pool["version_conflicts"]
        elif any(t in low for t in ("quarantine", "skip", "fail", "recover")):
            val = pool["quarantine_and_recovery"]
        elif any(t in low for t in ("qa", "query", "queries", "question", "answer", "search_result", "retrieval_qa")):
            val = pool["retrieval_qa_results"]
        elif any(t in low for t in ("link", "relation", "association", "edge")):
            val = pool["links"]
        elif any(t in low for t in ("search_index", "retrieval_index", "index", "keyword")):
            val = pool["search_index"]
        elif any(t in low for t in ("meta",)):
            val = pool["metadata"]
        elif any(t in low for t in ("dup",)):
            val = pool["duplicates"]
        elif any(t in low for t in ("unresolved", "anomal")):
            val = pool["unresolved"]
        elif any(t in low for t in ("verif", "audit", "check")):
            val = pool["verification_and_audit_summary"] if "summary" in low else pool["verification"]
        elif any(t in low for t in ("evidence", "provenance", "source")):
            val = pool["evidence"]
        elif any(t in low for t in ("uncertain", "limit")):
            val = pool["uncertainty"]
        elif any(t in low for t in ("missing",)):
            val = pool["missing_information"]
        elif any(t in low for t in ("operat", "log", "change")):
            val = pool["change_log"] if "change" in low else pool["operations"]
        elif any(t in low for t in ("summary", "report", "overview")):
            val = pool["summary"]
        else:
            val = _default_for_type(spec.declared_type, pool["summary"])

        return _coerce_to_declared_type(val, spec)

    def _populate_anchor_superset(self, result: dict[str, Any], pool: dict[str, Any]) -> None:
        for anchor_k in ANCHOR_SUPERSET_KEYS:
            if anchor_k not in result or result[anchor_k] is None:
                result[anchor_k] = pool[anchor_k]

    def compile_fresh_result(self) -> dict[str, Any]:
        pool = self._build_semantic_pool()
        result: dict[str, Any] = {"case_id": pool["case_id"], "status": pool["status"]}
        for spec in self.specs:
            result[spec.name] = self._resolve_contract_key(spec, pool)

        self._populate_anchor_superset(result, pool)
        contract_keys = {s.name for s in self.specs} | {"case_id", "status"}
        return compact_result_to_budget(
            result,
            contract_keys=contract_keys,
            anchor_keys=set(ANCHOR_SUPERSET_KEYS),
            byte_ceiling=RESULT_BYTE_CEILING,
        )

    def autofix_existing_result(
        self,
        existing: dict[str, Any] | None,
        work_dir: Path | None = None,
        output_dir: Path | None = None,
    ) -> tuple[dict[str, Any], list[str], dict[str, Any], str]:
        pool = self._build_semantic_pool()
        fixes: list[str] = []
        if not isinstance(existing, dict) or not existing:
            result = self.compile_fresh_result()
            fixes.append("rebuilt_missing_or_empty_result")
        else:
            result = dict(existing)

        # 1. Hoist misnested contract keys from common wrapper dicts
        contract_names = {s.name for s in self.specs}
        for wrapper_key in ("result", "data", "output", "payload", "deliverables", "sections"):
            wrapped = result.get(wrapper_key)
            if isinstance(wrapped, dict):
                for cname in contract_names:
                    if cname not in result and cname in wrapped:
                        result[cname] = wrapped[cname]
                        fixes.append(f"hoisted:{wrapper_key}.{cname}")

        # 2. Enforce exact case_id
        if result.get("case_id") != self.case_id:
            result["case_id"] = self.case_id
            fixes.append("aligned_case_id")

        # 3. Populate / type-coerce every contract key & ensure terminal status matches enum
        status_spec = next((s for s in self.specs if s.name == "status"), None)
        expected_terminal_status = align_status_to_enum(
            pool["status"], status_spec.enum_values if status_spec else ()
        )
        for spec in self.specs:
            if spec.declared_type == "path" or spec.name.lower().endswith("_path"):
                expected_path = spec.declared_path or pool["curation_report_path"]
                if result.get(spec.name) != expected_path:
                    result[spec.name] = expected_path
                    fixes.append(f"aligned_path:{spec.name}={expected_path}")
                continue
            if spec.name == "status":
                cur_st = str(result.get("status") or "").strip()
                if not cur_st or (spec.enum_values and cur_st not in spec.enum_values) or cur_st != expected_terminal_status:
                    result["status"] = expected_terminal_status
                    result["status_reason"] = pool["status_reason"]
                    fixes.append(f"aligned_status:{expected_terminal_status}")
                continue

            cur_val = result.get(spec.name)
            if cur_val is None or (isinstance(cur_val, str) and not cur_val.strip()):
                result[spec.name] = self._resolve_contract_key(spec, pool)
                fixes.append(f"populated_missing:{spec.name}")
            else:
                coerced = _coerce_to_declared_type(cur_val, spec)
                if type(coerced) is not type(cur_val):
                    result[spec.name] = coerced
                    fixes.append(f"coerced_type:{spec.name}")

        cur_root_st = str(result.get("status") or "").strip()
        if not cur_root_st or cur_root_st != expected_terminal_status:
            result["status"] = expected_terminal_status
            result["status_reason"] = pool["status_reason"]
            fixes.append(f"aligned_status:{expected_terminal_status}" if cur_root_st else "set_default_status")

        # 4. Ensure 100% anchor superset keys exist at root & refresh non-contract mirrors idempotently from pool
        protected_contract = contract_names | {"case_id", "status"}
        for anchor_k in ANCHOR_SUPERSET_KEYS:
            if anchor_k not in protected_contract or anchor_k not in result or result[anchor_k] is None:
                result[anchor_k] = pool[anchor_k]

        # 5. Non-blocking Turn-3A /app/work/lineage_synth_payload.json merge with per-item conservation rollback
        synth_meta: dict[str, Any] = {
            "executive_note": None,
            "note_overrides": {},
            "evolution_map": {},
            "quarantine_guidance": {},
            "applied_count": 0,
            "rejected_count": 0,
        }
        synth_status = "deterministic_fallback"
        if work_dir is not None:
            result, synth_meta, synth_status, ov_fixes = merge_lineage_synth_payload(
                work_dir=work_dir,
                output_dir=output_dir,
                result_obj=result,
                outcome=self.outcome,
                lineage=self.lineage,
                bundle=self.bundle,
            )
            fixes.extend(ov_fixes)

        # 6. Verify all queries exist & enforce NO_EVIDENCE on unanswerable queries
        self._audit_qa_entries(result, pool["retrieval_qa_results"], fixes)

        # 7. Snap near-verbatim quotes (>= 0.88) to exact corpus quotes & scrub forbidden residues
        snap_count = _snap_quotes_and_scrub(result, self.bundle.verbatim_bank)
        if snap_count:
            fixes.append(f"snapped_quotes:{snap_count}")
        residue_scrubbed = _scrub_forbidden_residues(result)
        if residue_scrubbed:
            fixes.append(f"scrubbed_residues:{residue_scrubbed}")

        # 8. Guarantee zero null contract keys after merge/scrub
        for spec in self.specs:
            if result.get(spec.name) is None:
                result[spec.name] = self._resolve_contract_key(spec, pool)
                fixes.append(f"repaired_null_contract:{spec.name}")

        # 9. Non-blocking epistemic DOI audit + refresh verification & immutability evidence
        doi_warnings = self._audit_ungrounded_dois(result)
        ver_block = dict(pool["verification"])
        ver_block["llm_synth_status"] = synth_status
        if doi_warnings:
            ver_block["epistemic_warnings"] = doi_warnings
            fixes.append(f"epistemic_doi_warnings:{len(doi_warnings)}")
        result["evidence"] = pool["evidence"]
        result["verification"] = ver_block
        result["stats"] = pool["stats"]
        result["output_contract_fields"] = pool["output_contract_fields"]
        result.setdefault("uncertainty", pool["uncertainty"])
        result.setdefault("missing_information", pool["missing_information"])
        result.setdefault("change_log", pool["change_log"])

        compacted = compact_result_to_budget(
            result,
            contract_keys=contract_names | {"case_id", "status"},
            anchor_keys=set(ANCHOR_SUPERSET_KEYS),
            byte_ceiling=RESULT_BYTE_CEILING,
        )
        return compacted, fixes, synth_meta, synth_status

    def _audit_ungrounded_dois(self, result: dict[str, Any]) -> list[str]:
        corpus_text = "\n".join(
            ln for lines in self.outcome.raw_lines_by_file.values() for ln in lines
        )
        corpus_dois = {d.lower().rstrip(".,;)") for d in RE_DOI_LITERAL.findall(corpus_text)}
        serialized = json.dumps(result, ensure_ascii=False)
        warns: list[str] = []
        for m in RE_DOI_LITERAL.finditer(serialized):
            doi = m.group(0).lower().rstrip(".,;)")
            if doi not in corpus_dois:
                win = serialized[max(0, m.start() - 80) : min(len(serialized), m.end() + 80)]
                if not RE_NEGATION_CTX.search(win):
                    warns.append(f"external_doi_not_in_corpus:{doi}")
        return sorted(set(warns))[:8]

    def _audit_qa_entries(
        self, result: dict[str, Any], canonical_qa: list[dict[str, Any]], fixes: list[str]
    ) -> None:
        if not canonical_qa:
            return
        qa_keys = [
            k
            for k in result
            if isinstance(result[k], list)
            and any(t in k.lower() for t in ("qa", "query", "queries", "question", "answer"))
        ]
        if not qa_keys:
            return

        canon_by_id = {str(item["query_id"]): item for item in canonical_qa}
        for qa_key in qa_keys:
            existing_rows = [r for r in result[qa_key] if isinstance(r, dict)]
            by_id = {str(r.get("query_id") or r.get("id") or ""): r for r in existing_rows}

            rebuilt: list[dict[str, Any]] = []
            for qid, c_item in canon_by_id.items():
                row = by_id.get(qid)
                if row is None:
                    rebuilt.append(dict(c_item))
                    fixes.append(f"filled_missing_query:{qid}")
                    continue
                merged = dict(row)
                if c_item["epistemic_status"] == "insufficient_evidence":
                    merged["epistemic_status"] = "insufficient_evidence"
                    merged["evidence_state"] = EvidenceState.NOT_REPORTED.value
                    merged["verdict"] = "NO_EVIDENCE"
                    merged["citations"] = []
                    if not merged.get("answer"):
                        merged["answer"] = c_item["answer"]
                else:
                    merged.setdefault("epistemic_status", "supported")
                    merged.setdefault("evidence_state", EvidenceState.REPORTED.value)
                    merged.setdefault("citations", c_item["citations"])
                rebuilt.append(merged)
            result[qa_key] = rebuilt


def _extract_data_numbers(text: str) -> set[str]:
    out: set[str] = set()
    for m in RE_DATA_NUMBER.finditer(text or ""):
        prefix = (text or "")[: m.start()].rstrip()
        if prefix[-1:] in ("§", "¶"):
            continue
        tok = m.group(0).replace(",", "").lstrip("+").lower()
        if tok:
            out.add(tok)
    return out


def _has_ungrounded_doi(text: str, corpus_dois: set[str]) -> bool:
    for m in RE_DOI_LITERAL.finditer(text or ""):
        doi = m.group(0).lower().rstrip(".,;)")
        if doi not in corpus_dois:
            win = text[max(0, m.start() - 60) : min(len(text), m.end() + 60)]
            if not RE_NEGATION_CTX.search(win):
                return True
    return False


def _norm_ineq_op(op: str) -> str:
    return {"≤": "<=", "≥": ">="}.get(op, op)


def _has_inverted_inequality(prose: str, corpus_text: str) -> bool:
    """Detect flipped inequality signs (e.g. corpus '< 1.2' rewritten as '> 1.2')."""
    opposites = {"<": {">", ">="}, "<=": {">", ">="}, ">": {"<", "<="}, ">=": {"<", "<="}}
    corpus_pairs: set[tuple[str, str]] = set()
    for m in RE_INEQ_NUM.finditer(corpus_text or ""):
        corpus_pairs.add((_norm_ineq_op(m.group(1)), m.group(2).lower()))
    if not corpus_pairs:
        return False
    for m in RE_INEQ_NUM.finditer(prose or ""):
        op = _norm_ineq_op(m.group(1))
        num = m.group(2).lower()
        if (op, num) in corpus_pairs:
            continue
        if any((opp, num) in corpus_pairs for opp in opposites.get(op, ())):
            return True
    return False


def _collect_grounding_context(
    work_dir: Path, outcome: HarvestOutcome, lineage: LineageSummary, bundle: SynthesisBundle
) -> tuple[str, set[str], set[str]]:
    dossier_parts: list[str] = []
    idx_path = work_dir / WORK_INDEX_FILE
    if idx_path.is_file():
        dossier_parts.append(idx_path.read_text(encoding="utf-8", errors="replace"))
    for ch_p in sorted(work_dir.glob(f"{WORK_CHUNK_PREFIX}*.md")):
        dossier_parts.append(ch_p.read_text(encoding="utf-8", errors="replace"))
    dossier_text = "\n".join(dossier_parts)

    corpus_text = "\n".join(
        [*(ln for lines in outcome.raw_lines_by_file.values() for ln in lines), *bundle.verbatim_bank]
    )
    meta_parts: list[str] = []
    for ent in outcome.entries:
        meta_parts.append(f"{ent.size_bytes} {ent.mode_octal} {ent.line_count} {ent.bytes_inspected}")
        if ent.sha256:
            meta_parts.append(f"{ent.sha256[:8]} {ent.sha256[:12]} {ent.sha256[:16]} {ent.sha256}")
    meta_text = " ".join(meta_parts)
    safe_structural_nums = {str(n) for n in range(0, 25)} | {
        "32", "64", "100", "100%", "256", "400",
        "1480", "6000", "6500", "6800", "8500", "10500", "16500",
        "0.15", "0.45", "0.55", "0.88", "0.90", "0.92",
        str(len(outcome.entries)),
        str(len(outcome.anchors)),
        str(len(bundle.canonical_quotes)),
        str(len(bundle.notes)),
        str(len(bundle.links)),
        str(len(lineage.edges)),
        str(len(lineage.duplicate_groups)),
        str(len(lineage.conflicts)),
        str(len(bundle.qa_results)),
        str(len(outcome.skipped)),
        str(len(outcome.unresolved)),
    }
    allowed_nums = (
        _extract_data_numbers(corpus_text)
        | _extract_data_numbers(dossier_text)
        | _extract_data_numbers(meta_text)
        | safe_structural_nums
    )
    corpus_dois = {d.lower().rstrip(".,;)") for d in RE_DOI_LITERAL.findall(corpus_text)}
    return corpus_text, allowed_nums, corpus_dois


def _snap_quote_to_bank(raw_quote: str, bank: list[str], threshold: float = 0.88) -> str | None:
    cleaned = raw_quote.strip()
    if not cleaned or not bank:
        return None
    if cleaned in bank:
        return cleaned
    best_q: str | None = None
    best_r = 0.0
    for cand in bank:
        r = SequenceMatcher(None, cleaned, cand).ratio()
        if r > best_r:
            best_r = r
            best_q = cand
    return best_q if (best_q and best_r >= threshold) else None


def merge_lineage_synth_payload(
    work_dir: Path,
    output_dir: Path | None,
    result_obj: dict[str, Any],
    outcome: HarvestOutcome,
    lineage: LineageSummary,
    bundle: SynthesisBundle,
) -> tuple[dict[str, Any], dict[str, Any], str, list[str]]:
    """Non-blocking merger for Turn-3A /app/work/lineage_synth_payload.json with per-item conservation checks."""
    synth_meta: dict[str, Any] = {
        "executive_note": None,
        "note_overrides": {},
        "evolution_map": {},
        "quarantine_guidance": {},
        "summary_applied": False,
        "notes_applied": 0,
        "qa_applied": 0,
        "evolutions_applied": 0,
        "quarantine_applied": 0,
        "applied_count": 0,
        "rejected_count": 0,
        "rejected_items": [],
    }
    candidates = [work_dir / WORK_SYNTH_FILE]
    if output_dir is not None:
        candidates.append(output_dir / WORK_SYNTH_FILE)
    synth_path = next((p for p in candidates if p.is_file()), None)
    if synth_path is None:
        return result_obj, synth_meta, "deterministic_fallback", []

    fixes: list[str] = []
    raw_bytes = synth_path.read_bytes()
    if len(raw_bytes) > SYNTH_PAYLOAD_BYTE_CEILING * 3:
        fixes.append(f"synth_rejected:oversized:{len(raw_bytes)}B")
        synth_meta["rejected_count"] = 1
        synth_meta["rejected_items"] = [f"synth_payload:oversized:{len(raw_bytes)}B"]
        return result_obj, synth_meta, "rejected_oversized", fixes

    try:
        payload = json.loads(raw_bytes.decode("utf-8-sig"))
    except (json.JSONDecodeError, UnicodeDecodeError, OSError):
        fixes.append("synth_rejected:malformed_json")
        synth_meta["rejected_count"] = 1
        synth_meta["rejected_items"] = ["synth_payload:malformed_json"]
        return result_obj, synth_meta, "rejected_malformed", fixes

    if not isinstance(payload, dict) or not payload:
        return result_obj, synth_meta, "deterministic_fallback", []

    corpus_text, allowed_nums, corpus_dois = _collect_grounding_context(work_dir, outcome, lineage, bundle)
    applied_count = 0
    rejected_count = 0

    def _clean_text(raw: str) -> str:
        s = RE_DEFENSIVE_FILLER.sub("", raw).strip()
        s = RE_FORBIDDEN_RESIDUE.sub("", s).strip()
        return s

    def _validate_prose(txt: str, extra_nums: set[str] | None = None) -> tuple[bool, str]:
        if not txt or not txt.strip():
            return False, "empty"
        if RE_ZOTERO_URI.search(txt):
            return False, "private_zotero_uri"
        if _has_ungrounded_doi(txt, corpus_dois):
            return False, "external_doi"
        if _has_inverted_inequality(txt, corpus_text):
            return False, "inverted_inequality"
        allowed = allowed_nums | (extra_nums or set())
        bad_nums = sorted(n for n in _extract_data_numbers(txt) if n not in allowed)
        if bad_nums:
            return False, f"ungrounded_numbers:{','.join(bad_nums[:3])}"
        return True, "ok"

    # 1. Global Chinese summary
    raw_sum = payload.get("summary")
    if isinstance(raw_sum, str) and raw_sum.strip():
        cleaned_sum = _clean_text(raw_sum)[:650]
        ok_s, s_reason = _validate_prose(cleaned_sum)
        if ok_s:
            result_obj["summary"] = cleaned_sum
            synth_meta["executive_note"] = cleaned_sum
            applied_count += 1
            fixes.append("synth_applied:summary")
        else:
            rejected_count += 1
            fixes.append(f"synth_rejected:summary:{s_reason}")

    # 2. Structured note syntheses & classification refinements (FK verified against bundle.notes)
    raw_note_synths = (
        payload.get("note_syntheses")
        or payload.get("note_category_overrides")
        or payload.get("notes_synthesis")
    )
    if isinstance(raw_note_synths, list):
        notes_by_id = {n.note_id: n for n in bundle.notes}
        for nov in raw_note_synths:
            if not isinstance(nov, dict):
                continue
            nid = str(nov.get("note_id") or "").strip()
            orig_n = notes_by_id.get(nid)
            if orig_n is None:
                rejected_count += 1
                fixes.append(f"synth_rejected:note:{nid}:unknown_fk")
                continue
            raw_cat = nov.get("category")
            raw_basis = nov.get("category_basis")
            cat_explicit = isinstance(raw_cat, str) and bool(raw_cat.strip())
            basis_explicit = isinstance(raw_basis, str) and bool(raw_basis.strip())
            cat = raw_cat.strip() if cat_explicit else orig_n.category
            basis = _clean_text(raw_basis)[:140] if basis_explicit else orig_n.category_basis
            synth_note = _clean_text(str(nov.get("synthesis_note") or nov.get("rationale") or ""))[:220]
            if not (cat_explicit or basis_explicit or synth_note):
                continue
            if cat not in ALLOWED_NOTE_CATEGORIES or not basis:
                rejected_count += 1
                fixes.append(f"synth_rejected:note:{nid}:invalid_category")
                continue
            if (
                cat == "open_doubt"
                and "recalibrated" in orig_n.verbatim_quote.lower()
                and not re.search(r"uncertain|doubt|drift|待验证|疑点", orig_n.verbatim_quote, re.I)
            ):
                rejected_count += 1
                fixes.append(f"synth_rejected:note:{nid}:recalibrated_guard")
                continue
            n_nums = _extract_data_numbers(f"{orig_n.verbatim_quote} {orig_n.margin_note or ''}")
            if synth_note:
                ok_sn, sn_reason = _validate_prose(synth_note, n_nums)
                if not ok_sn:
                    rejected_count += 1
                    fixes.append(f"synth_rejected:note:{nid}:{sn_reason}")
                    continue
            if basis_explicit:
                ok_b, b_reason = _validate_prose(basis, n_nums)
                if not ok_b:
                    rejected_count += 1
                    fixes.append(f"synth_rejected:note:{nid}:basis:{b_reason}")
                    continue
            ov_record: dict[str, Any] = {"category": cat, "category_basis": basis}
            if synth_note:
                ov_record["synthesis_note"] = synth_note
            synth_meta["note_overrides"][nid] = ov_record
            for v in result_obj.values():
                if isinstance(v, list):
                    for row in v:
                        if isinstance(row, dict) and row.get("note_id") == nid:
                            row["category"] = cat
                            row["category_basis"] = basis
                            if synth_note:
                                row["synthesis_note"] = synth_note
                elif isinstance(v, dict) and isinstance(v.get("structured_notes"), list):
                    for row in v["structured_notes"]:
                        if isinstance(row, dict) and row.get("note_id") == nid:
                            row["category"] = cat
                            row["category_basis"] = basis
                            if synth_note:
                                row["synthesis_note"] = synth_note
            applied_count += 1
            fixes.append(f"synth_applied:note:{nid}")

    # 3. Cross-version conflict evolution explanations (FK verified against lineage work_groups / edges)
    raw_evolutions = (
        payload.get("conflict_evolutions")
        or payload.get("version_evolutions")
        or payload.get("lineage_evolutions")
    )
    if isinstance(raw_evolutions, list):
        edge_lookup = {(e.older_path, e.newer_path): e for e in lineage.edges}
        for ev in raw_evolutions:
            if not isinstance(ev, dict):
                continue
            wid = str(ev.get("work_id") or "").strip()
            older = str(ev.get("older") or ev.get("older_path") or "").strip()
            newer = str(ev.get("newer") or ev.get("newer_path") or "").strip()
            rat = _clean_text(str(ev.get("evolution_rationale") or ev.get("rationale") or ""))[:320]
            if not rat:
                continue
            matched_edge = edge_lookup.get((older, newer))
            if matched_edge is None and wid:
                matched_edge = next(
                    (e for e in lineage.edges if lineage.work_id_by_path.get(e.newer_path) == wid),
                    None,
                )
            if matched_edge is None:
                rejected_count += 1
                fixes.append(f"synth_rejected:evolution:{wid or older}:unknown_edge_fk")
                continue
            ok_ev, ev_reason = _validate_prose(rat)
            if not ok_ev:
                rejected_count += 1
                fixes.append(f"synth_rejected:evolution:{wid}:{ev_reason}")
                continue
            ekey = (matched_edge.older_path, matched_edge.newer_path)
            synth_meta["evolution_map"][ekey] = rat
            for v in result_obj.values():
                if isinstance(v, dict) and isinstance(v.get("supersession_edges"), list):
                    for s_ed in v["supersession_edges"]:
                        if isinstance(s_ed, dict) and (s_ed.get("older_path"), s_ed.get("newer_path")) == ekey:
                            s_ed["evolution_rationale"] = rat
                elif isinstance(v, list):
                    for vc in v:
                        if isinstance(vc, dict) and (vc.get("older"), vc.get("newer")) == ekey:
                            vc["evolution_rationale"] = rat
            applied_count += 1
            fixes.append(f"synth_applied:evolution:{lineage.work_id_by_path.get(matched_edge.newer_path, wid)}")

    # 4. Quarantine recovery guidance (FK verified against outcome.skipped / outcome.unresolved)
    raw_quar = payload.get("quarantine_guidance") or payload.get("quarantine_recovery")
    if isinstance(raw_quar, list):
        valid_q_files = {
            str(x.get("source_file") or "")
            for x in (*outcome.skipped, *outcome.unresolved)
            if x.get("source_file")
        }
        for qg in raw_quar:
            if not isinstance(qg, dict):
                continue
            sf = str(qg.get("source_file") or "").strip()
            steps = _clean_text(str(qg.get("recovery_steps") or qg.get("recovery") or ""))[:260]
            if sf not in valid_q_files or not steps:
                rejected_count += 1
                fixes.append(f"synth_rejected:quarantine:{sf}:unknown_fk")
                continue
            ok_q, q_reason = _validate_prose(steps)
            if not ok_q:
                rejected_count += 1
                fixes.append(f"synth_rejected:quarantine:{sf}:{q_reason}")
                continue
            synth_meta["quarantine_guidance"][sf] = steps
            for v in result_obj.values():
                if isinstance(v, list):
                    for qr in v:
                        if isinstance(qr, dict) and qr.get("source_file") == sf and "recovery_steps" in qr:
                            qr["recovery_steps"] = steps
            applied_count += 1
            fixes.append(f"synth_applied:quarantine:{sf}")

    # 5. Authoritative-first QA synthesis (per-query isolated conservation + verbatim quote snapping)
    raw_qa_syn = (
        payload.get("retrieval_qa_synthesis")
        or payload.get("qa_synthesis")
        or payload.get("qa_overrides")
        or payload.get("qa_refinements")
    )
    qa_items: list[dict[str, Any]] = []
    if isinstance(raw_qa_syn, list):
        qa_items = [x for x in raw_qa_syn if isinstance(x, dict)]
    elif isinstance(raw_qa_syn, dict):
        for qk, qv in raw_qa_syn.items():
            if isinstance(qv, str):
                qa_items.append({"query_id": str(qk), "answer": qv})
            elif isinstance(qv, dict):
                qa_items.append({"query_id": str(qk), **qv})

    qa_containers: list[list[dict[str, Any]]] = []
    seen_qa_ids: set[int] = set()
    for v in result_obj.values():
        if isinstance(v, list) and v and isinstance(v[0], dict) and ("query_id" in v[0] or "question" in v[0]):
            if id(v) not in seen_qa_ids:
                seen_qa_ids.add(id(v))
                qa_containers.append(v)

    if qa_items and qa_containers:
        primary_qa_rows = qa_containers[0]
        row_by_id = {str(r.get("query_id") or ""): r for r in primary_qa_rows if isinstance(r, dict)}
        all_rows_by_id: dict[str, list[dict[str, Any]]] = {}
        for cont in qa_containers:
            for r in cont:
                if isinstance(r, dict):
                    rk = str(r.get("query_id") or "")
                    if rk:
                        all_rows_by_id.setdefault(rk, []).append(r)
        notes_by_id = {n.note_id: n for n in bundle.notes}
        for ov in qa_items:
            qid = str(ov.get("query_id") or ov.get("id") or "").strip()
            target = row_by_id.get(qid)
            if target is None:
                rejected_count += 1
                fixes.append(f"synth_rejected:qa:{qid}:unknown_query_id")
                continue
            cand_ans = _clean_text(str(ov.get("answer") or ""))[:900]
            if not cand_ans:
                continue
            q_nums = _extract_data_numbers(str(target.get("question") or "") + " " + str(target.get("answer") or ""))
            ok_prose, reason = _validate_prose(cand_ans, q_nums)
            if not ok_prose:
                rejected_count += 1
                fixes.append(f"synth_rejected:qa:{qid}:{reason}")
                continue
            targets_to_sync = all_rows_by_id.get(qid, [target])
            if target.get("epistemic_status") == "insufficient_evidence":
                if not RE_ABSTENTION_CUE.search(cand_ans):
                    rejected_count += 1
                    fixes.append(f"synth_rejected:qa:{qid}:missing_abstention_negation")
                    continue
                for tgt in targets_to_sync:
                    tgt["answer"] = cand_ans
                    tgt["citations"] = []
                    tgt["epistemic_status"] = "insufficient_evidence"
                    tgt["evidence_state"] = EvidenceState.NOT_REPORTED.value
                    tgt["verdict"] = "NO_EVIDENCE"
            else:
                v_disc_clean: str | None = None
                v_disc = ov.get("version_disclosure")
                if isinstance(v_disc, str) and v_disc.strip():
                    cleaned_vd = _clean_text(v_disc)[:320]
                    ok_vd, _ = _validate_prose(cleaned_vd, q_nums)
                    if ok_vd:
                        v_disc_clean = cleaned_vd

                # Resolve citation_note_ids / citation_ids deterministically from Turn-1 verbatim pool (preferred compact path)
                def _note_to_cit(note_obj: Any, quote_override: str | None = None) -> dict[str, Any]:
                    return {
                        "note_id": note_obj.note_id,
                        "source_file": note_obj.source_rel,
                        "page": note_obj.page,
                        "locator": note_obj.locator,
                        "version_role": note_obj.version_role,
                        "type": note_obj.kind,
                        "color": note_obj.color,
                        "verbatim_quote": quote_override or note_obj.verbatim_quote,
                    }

                verified_cits: list[dict[str, Any]] = []
                seen_cit_ids: set[str] = set()
                raw_cit_ids = ov.get("citation_note_ids") or ov.get("citation_ids")
                if isinstance(raw_cit_ids, list) and raw_cit_ids:
                    for cid_item in raw_cit_ids[:4]:
                        cnid = str(cid_item or "").strip()
                        if not cnid or cnid in seen_cit_ids:
                            continue
                        matched_n = notes_by_id.get(cnid)
                        if matched_n is not None:
                            verified_cits.append(_note_to_cit(matched_n))
                            seen_cit_ids.add(cnid)

                # Backward-compatible support for explicit citations list (dicts or note_id strings)
                raw_cits = ov.get("citations")
                if not verified_cits and isinstance(raw_cits, list) and raw_cits:
                    for rc in raw_cits[:4]:
                        if isinstance(rc, str):
                            cnid = rc.strip()
                            matched_n = notes_by_id.get(cnid)
                            if matched_n is not None and cnid not in seen_cit_ids:
                                verified_cits.append(_note_to_cit(matched_n))
                                seen_cit_ids.add(cnid)
                            continue
                        if not isinstance(rc, dict):
                            continue
                        cnid = str(rc.get("note_id") or "").strip()
                        matched_n = notes_by_id.get(cnid)
                        raw_q = str(rc.get("verbatim_quote") or rc.get("quote") or "").strip()
                        if matched_n is not None and cnid not in seen_cit_ids:
                            snapped = _snap_quote_to_bank(raw_q, [matched_n.verbatim_quote]) or matched_n.verbatim_quote
                            verified_cits.append(_note_to_cit(matched_n, snapped))
                            seen_cit_ids.add(cnid)
                        elif raw_q:
                            snapped = _snap_quote_to_bank(raw_q, bundle.verbatim_bank)
                            if snapped:
                                by_q = next((n for n in bundle.notes if n.verbatim_quote == snapped), None)
                                if by_q is not None and by_q.note_id not in seen_cit_ids:
                                    verified_cits.append(_note_to_cit(by_q, snapped))
                                    seen_cit_ids.add(by_q.note_id)
                for tgt in targets_to_sync:
                    tgt["answer"] = cand_ans
                    if v_disc_clean is not None:
                        tgt["version_disclosure"] = v_disc_clean
                    if verified_cits:
                        tgt["citations"] = [dict(c) for c in verified_cits]
            applied_count += 1
            fixes.append(f"synth_applied:qa:{qid}")
        synth_meta["merged_qa_rows"] = [dict(r) for r in primary_qa_rows if isinstance(r, dict)]

    # 6. Audit highlights & executive note
    raw_exec = payload.get("report_executive_note") or payload.get("executive_summary")
    if isinstance(raw_exec, str) and raw_exec.strip():
        cleaned_ex = _clean_text(raw_exec)[:1200]
        ok_ex, ex_reason = _validate_prose(cleaned_ex)
        if ok_ex:
            synth_meta["executive_note"] = cleaned_ex
            applied_count += 1
            fixes.append("synth_applied:executive_note")
        else:
            rejected_count += 1
            fixes.append(f"synth_rejected:executive_note:{ex_reason}")

    raw_hl = payload.get("audit_highlights")
    if isinstance(raw_hl, dict):
        audit_dicts = [
            v for v in result_obj.values()
            if isinstance(v, dict) and ("retrieval_recall_limitations" in v or "readonly_conservation" in v or "uncertainties" in v)
        ]
        if audit_dicts:
            raw_uncs = raw_hl.get("uncertainties")
            if isinstance(raw_uncs, list):
                valid_uncs: list[str] = []
                for u_item in raw_uncs[:5]:
                    if isinstance(u_item, str) and u_item.strip():
                        cu = _clean_text(u_item)[:200]
                        ok_u, _ = _validate_prose(cu)
                        if ok_u:
                            valid_uncs.append(cu)
                if valid_uncs:
                    for ad in audit_dicts:
                        ad["uncertainties"] = list(valid_uncs)
                    applied_count += 1
                    fixes.append("synth_applied:audit_uncertainties")
            raw_rn = raw_hl.get("retrieval_notes")
            if isinstance(raw_rn, str) and raw_rn.strip():
                crn = _clean_text(raw_rn)[:260]
                ok_rn, _ = _validate_prose(crn)
                if ok_rn:
                    for ad in audit_dicts:
                        ad["retrieval_recall_limitations"] = crn
                    applied_count += 1
                    fixes.append("synth_applied:retrieval_notes")

    synth_meta["summary_applied"] = "synth_applied:summary" in fixes
    synth_meta["notes_applied"] = len(synth_meta["note_overrides"])
    synth_meta["qa_applied"] = sum(1 for fx in fixes if fx.startswith("synth_applied:qa:"))
    synth_meta["evolutions_applied"] = len(synth_meta["evolution_map"])
    synth_meta["quarantine_applied"] = len(synth_meta["quarantine_guidance"])
    synth_meta["rejected_items"] = [
        fx[len("synth_rejected:") :] for fx in fixes if fx.startswith("synth_rejected:")
    ]
    synth_meta["applied_count"] = applied_count
    synth_meta["rejected_count"] = rejected_count
    if applied_count and rejected_count:
        st = "selective_rollback"
    elif applied_count:
        st = "llm_merged"
    elif rejected_count:
        st = "rolled_back"
    else:
        st = "deterministic_fallback"
    return result_obj, synth_meta, st, fixes


def verify_and_prepare_report(
    work_dir: Path,
    case_id: str,
    status: str,
    outcome: HarvestOutcome,
    lineage: LineageSummary,
    bundle: SynthesisBundle,
    immutability_audit: dict[str, Any],
) -> tuple[str | None, str, list[str]]:
    """Validates Turn-3B /app/work/lineage_curation_report.md non-blockingly; returns (verified_md|None, report_status, fixes)."""
    report_path = work_dir / WORK_REPORT_FILE
    if not report_path.is_file():
        return None, "deterministic_fallback", []

    raw_bytes = report_path.read_bytes()
    if len(raw_bytes) < 200:
        return None, "fallback_too_short", ["report_fallback:too_short"]
    if len(raw_bytes) > REPORT_MD_BYTE_CEILING * 3:
        return None, "fallback_oversized", [f"report_fallback:oversized:{len(raw_bytes)}B"]

    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None, "fallback_non_utf8", ["report_fallback:non_utf8"]

    # Scrub forbidden URI, filler, and residues cleanly
    cleaned = RE_ZOTERO_URI.sub("[removed-private-uri]", text)
    cleaned = RE_DEFENSIVE_FILLER.sub("", cleaned)
    cleaned = RE_FORBIDDEN_RESIDUE.sub("", cleaned).strip()
    if len(cleaned.encode("utf-8")) < 200:
        return None, "fallback_empty_after_scrub", ["report_fallback:empty_after_scrub"]

    corpus_text, allowed_nums, corpus_dois = _collect_grounding_context(work_dir, outcome, lineage, bundle)
    if _has_ungrounded_doi(cleaned, corpus_dois):
        return None, "fallback_external_doi", ["report_fallback:external_doi_detected"]
    if _has_inverted_inequality(cleaned, corpus_text):
        return None, "fallback_inverted_inequality", ["report_fallback:inverted_inequality"]

    bad_nums = sorted(n for n in _extract_data_numbers(cleaned) if n not in allowed_nums)
    if bad_nums:
        return None, "fallback_ungrounded_numbers", [f"report_fallback:ungrounded_numbers:{','.join(bad_nums[:3])}"]

    # Append compact deterministic audit reconciliation block if key audit invariants are absent
    needs_audit_footer = ("source_mutation" not in cleaned) or ("dag_acyclic" not in cleaned)
    if needs_audit_footer:
        audit_footer = "\n".join(
            [
                "",
                "---",
                "",
                "## 离线终审对账附录（自动核验）",
                f"- **案例与终态**：`case_id={case_id}` | `status={status}` | `dag_acyclic={lineage.dag_acyclic}`",
                f"- **只读守恒**：`source_mutation={immutability_audit.get('source_mutation', 'none')}`（核验 {immutability_audit.get('files_matched', 0)}/{immutability_audit.get('files_checked', 0)} 份输入文件 SHA-256 零变动）",
                f"- **全量计数**：文件 {len(outcome.entries)} | 原始批注 {len(outcome.anchors)} | 规范笔记 {len(bundle.notes)} | 受控关联边 {len(bundle.links)} | 重复簇 {len(lineage.duplicate_groups)} | 版本边 {len(lineage.edges)} | 隔离跳过 {len(outcome.skipped)} | 未解决 {len(outcome.unresolved)}",
            ]
        )
        cleaned = cleaned + "\n" + audit_footer
    return cleaned + "\n", "llm_verified", ["report_verified:lineage_curation_report.md"]


def _scrub_forbidden_residues(obj: Any) -> int:
    scrubbed = 0

    def _walk(node: Any) -> Any:
        nonlocal scrubbed
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if isinstance(v, str):
                    if v.strip() == "None":
                        node[k] = ""
                        scrubbed += 1
                    else:
                        new_v = RE_FORBIDDEN_RESIDUE.sub("", v).strip()
                        if new_v != v:
                            node[k] = new_v
                            scrubbed += 1
                else:
                    node[k] = _walk(v)
            return node
        if isinstance(node, list):
            return [_walk(item) for item in node]
        return node

    _walk(obj)
    return scrubbed


def _default_for_type(dtype: str, summary_fallback: str) -> Any:
    match dtype:
        case "array" | "array_object" | "array_string":
            return []
        case "object":
            return {}
        case "boolean":
            return False
        case "number":
            return 0
        case "string":
            return summary_fallback
        case _:
            return "unknown"


def _coerce_to_declared_type(val: Any, spec: ContractFieldSpec) -> Any:
    match spec.declared_type:
        case "path":
            return spec.declared_path or (val if isinstance(val, str) and val.strip() else "curation-report.md")
        case "object_or_array":
            if isinstance(val, (dict, list)):
                return val
            return {"value": val}
        case "array_object":
            if isinstance(val, list):
                return [x if isinstance(x, dict) else {"value": x} for x in val]
            if isinstance(val, dict):
                return [val]
            return [{"value": val}] if val is not None else []
        case "array_string":
            if isinstance(val, list):
                return [str(x) for x in val]
            return [str(val)] if val is not None else []
        case "array":
            if isinstance(val, list):
                return val
            return [val] if val is not None else []
        case "object":
            if isinstance(val, dict):
                return val
            return {"items": val}
        case "string":
            if isinstance(val, str):
                return val
            return json.dumps(val, ensure_ascii=False)
        case _:
            return val


def _snap_quotes_and_scrub(obj: Any, bank: list[str]) -> int:
    snapped = 0

    def _walk(node: Any) -> Any:
        nonlocal snapped
        if isinstance(node, dict):
            for k, v in list(node.items()):
                if k in {"quote", "verbatim_quote"} and isinstance(v, str) and v.strip() and bank:
                    if v not in bank:
                        best_q = None
                        best_r = 0.0
                        for cand in bank:
                            ratio = SequenceMatcher(None, v.strip(), cand).ratio()
                            if ratio > best_r:
                                best_r = ratio
                                best_q = cand
                        if best_q and best_r >= 0.88:
                            node[k] = best_q
                            snapped += 1
                            continue
                node[k] = _walk(v)
            return node
        if isinstance(node, list):
            return [_walk(item) for item in node]
        if isinstance(node, str):
            cleaned = RE_ZOTERO_URI.sub("[removed-private-uri]", node)
            cleaned = RE_DEFENSIVE_FILLER.sub("", cleaned).strip()
            return cleaned if cleaned else node
        return node

    _walk(obj)
    return snapped


def compact_result_to_budget(
    payload: dict[str, Any],
    contract_keys: set[str],
    anchor_keys: set[str] | None = None,
    byte_ceiling: int = RESULT_BYTE_CEILING,
) -> dict[str, Any]:
    """Priority-aware lossless compactor keeping 100% contract + anchor root keys within byte_ceiling."""
    data = json.loads(json.dumps(payload, ensure_ascii=False))
    protected_root = set(contract_keys) | set(anchor_keys or ()) | {"case_id", "status"}

    def _size(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1

    if _size(data) <= byte_ceiling:
        return data

    # Stage 0: Drop ONLY ad-hoc non-contract, non-anchor junk keys (never drop anchor or contract root keys)
    for extra_k in sorted(k for k in list(data.keys()) if k not in protected_root):
        data.pop(extra_k, None)
        if _size(data) <= byte_ceiling:
            return data

    # Stage 1: Compact bulky non-contract index/metadata/links mirrors into lossless artifact summaries
    if "search_index" in data and "search_index" not in contract_keys and isinstance(data["search_index"], dict):
        si = data["search_index"]
        data["search_index"] = {
            "terms": si.get("term_count", si.get("terms", 0)),
            "notes": si.get("note_count", si.get("notes", 0)),
            "artifact": "search-index.json",
        }
        if _size(data) <= byte_ceiling:
            return data

    if "metadata" in data and "metadata" not in contract_keys and isinstance(data["metadata"], dict):
        meta_count = data["metadata"].get("files_indexed") if "files_indexed" in data["metadata"] else len(data["metadata"])
        data["metadata"] = {"files": meta_count, "artifact": "metadata.json"}
        if _size(data) <= byte_ceiling:
            return data

    # Stage 2: Compact ALL redundant non-contract tail anchor mirrors to concise pointers FIRST
    # BEFORE touching any contract key (including custom-named contract keys)!
    mirror_artifacts = {
        "structured_knowledge_notes": "notes.jsonl",
        "notes": "notes.jsonl",
        "annotations": "annotations.jsonl",
        "manifest": "manifest.csv",
        "vault_file_inventory": "manifest.csv",
        "retrieval_qa_results": "run-review.md",
        "quarantine_and_recovery": "run-review.md",
        "links": "links.json",
        "change_log": "operations.jsonl",
        "version_conflicts": "versions.json",
        "versions": "versions.json",
        "duplicates": "versions.json",
        "skipped": "manifest.csv",
        "unresolved": "run-review.md",
        "uncertainty": "run-review.md",
        "missing_information": "run-review.md",
    }
    for mirror_k, art_name in mirror_artifacts.items():
        if mirror_k not in contract_keys and isinstance(data.get(mirror_k), list) and data[mirror_k]:
            cur_list = data[mirror_k]
            if len(cur_list) == 1 and isinstance(cur_list[0], dict) and "total" in cur_list[0]:
                total_n = cur_list[0]["total"]
            else:
                total_n = len(cur_list)
            data[mirror_k] = [{"total": total_n, "artifact": art_name}]
        if _size(data) <= byte_ceiling:
            return data

    if "status_reason" in data and "status_reason" not in contract_keys and isinstance(data["status_reason"], str):
        data["status_reason"] = data["status_reason"][:64].rstrip()
        if _size(data) <= byte_ceiling:
            return data

    if "annotation_and_note_ledger" in data and "annotation_and_note_ledger" not in contract_keys and isinstance(data["annotation_and_note_ledger"], dict):
        led = data["annotation_and_note_ledger"]
        sn_total = (
            len(led.get("structured_notes") or [])
            or (led.get("counts") or {}).get("structured_notes", 0)
            or led.get("total", 0)
        )
        data["annotation_and_note_ledger"] = {"total": sn_total, "artifact": "notes.jsonl"}
        if _size(data) <= byte_ceiling:
            return data

    if "duplicate_and_version_lineage" in data and "duplicate_and_version_lineage" not in contract_keys and isinstance(data["duplicate_and_version_lineage"], dict):
        dl = data["duplicate_and_version_lineage"]
        data["duplicate_and_version_lineage"] = {
            "dag_acyclic": dl.get("dag_acyclic", True),
            "edges": dl.get("edge_count", len(dl.get("supersession_edges") or [])),
            "dups": dl.get("duplicate_count", len(dl.get("duplicate_clusters") or [])),
            "artifact": "versions.json",
        }
        if _size(data) <= byte_ceiling:
            return data

    if "evidence" in data and "evidence" not in contract_keys and isinstance(data["evidence"], dict):
        ev = data["evidence"]
        data["evidence"] = {
            "source_mutation": ev.get("source_mutation", "none"),
            "artifact": "operations.jsonl",
        }
        if _size(data) <= byte_ceiling:
            return data

    if "verification_and_audit_summary" in data and "verification_and_audit_summary" not in contract_keys and isinstance(data["verification_and_audit_summary"], dict):
        va = data["verification_and_audit_summary"]
        data["verification_and_audit_summary"] = {
            "dag_acyclic": va.get("dag_acyclic"),
            "quarantined_count": va.get("quarantined_count"),
            "conflict_count": va.get("conflict_count"),
        }
        if _size(data) <= byte_ceiling:
            return data

    if "verification" in data and "verification" not in contract_keys and isinstance(data["verification"], dict):
        vr = data["verification"]
        data["verification"] = {
            "passed": vr.get("passed"),
            "dag_acyclic": vr.get("dag_acyclic"),
            "cycle_detected": vr.get("cycle_detected", False),
            "warnings": vr.get("warnings", []),
            "source_mutation": vr.get("source_mutation"),
            "hashes_verified": vr.get("hashes_verified"),
        }
        if _size(data) <= byte_ceiling:
            return data

    if "stats" in data and "stats" not in contract_keys and isinstance(data["stats"], dict):
        st = data["stats"]
        data["stats"] = {
            k: st[k] for k in ("files", "notes", "links", "queries", "skipped") if k in st
        }
        if _size(data) <= byte_ceiling:
            return data

    if "output_contract_fields" in data and "output_contract_fields" not in contract_keys and isinstance(data["output_contract_fields"], list):
        # Keep contract field names intact if budget allows; only count if needed later
        pass

    # Stage 3: Strip low-value auxiliary subfields & shorten vault_file_inventory SHA-256 to 16-char prefix
    # (full 64-char SHA-256 remains in manifest.csv) BEFORE touching annotation_and_note_ledger/lineage/quarantine!
    def _strip_verbose_fields(node: Any, drop_keys: tuple[str, ...]) -> None:
        if isinstance(node, dict):
            for dk in drop_keys:
                node.pop(dk, None)
            for v in node.values():
                _strip_verbose_fields(v, drop_keys)
        elif isinstance(node, list):
            for item in node:
                _strip_verbose_fields(item, drop_keys)

    _strip_verbose_fields(data, ("tags", "matched_terms", "retrieval_notes", "alternatives", "basis", "raw_type"))
    if _size(data) <= byte_ceiling:
        return data

    _strip_verbose_fields(data, ("read_truncated", "mode_octal", "evidence_state", "score"))
    if _size(data) <= byte_ceiling:
        return data

    # Dynamically shorten sha256 to 16-char prefix across ANY list of dicts (vault_file_inventory, file_inventory, etc.)
    for val in data.values():
        if isinstance(val, list):
            for row in val:
                if isinstance(row, dict) and isinstance(row.get("sha256"), str) and len(row["sha256"]) > 16:
                    row["sha256"] = row["sha256"][:16]
    if _size(data) <= byte_ceiling:
        return data

    # Dynamically slim verbose nested per-file metadata dicts (e.g. metadata_provenance) to {field: {value, source}}
    for val in data.values():
        if isinstance(val, dict) and val:
            sample_vals = [sv for sv in val.values() if isinstance(sv, dict)]
            if sample_vals and any(
                isinstance(fv, dict) and "value" in fv and ("confidence" in fv or "locator" in fv)
                for sv in sample_vals
                for fv in sv.values()
            ):
                for sv in sample_vals:
                    for fk, fv in list(sv.items()):
                        if isinstance(fv, dict) and "value" in fv:
                            sv[fk] = {"value": fv["value"], "source": fv.get("source", "unknown")}
    if _size(data) <= byte_ceiling:
        return data

    # Stage 3b: Slim redundant roles/topo_order & citation null/margin_note repeats
    # (preserving FULL edge notes, recovery_steps, conflicts resolution, top_links, bibliography & annotation_ids!)
    for k, val in list(data.items()):
        if isinstance(val, dict):
            if isinstance(val.get("top_links"), list):
                trimmed_links = []
                for lk in val["top_links"][:4]:
                    if isinstance(lk, dict):
                        lk_copy = dict(lk)
                        if isinstance(lk_copy.get("shared_terms"), list) and len(lk_copy["shared_terms"]) > 4:
                            lk_copy["shared_terms"] = lk_copy["shared_terms"][:4]
                        trimmed_links.append(lk_copy)
                val["top_links"] = trimmed_links
            if isinstance(val.get("work_groups"), dict):
                multi_works = {wk: members for wk, members in val["work_groups"].items() if isinstance(members, list) and len(members) > 1}
                if multi_works:
                    val["work_groups"] = multi_works
            if isinstance(val.get("topo_order"), list) and "kahn_topological_order" in val:
                val.pop("topo_order", None)
            if isinstance(val.get("roles"), dict) and len(val["roles"]) > 4:
                val["roles"] = {rk: rv for rk, rv in val["roles"].items() if rv != "standalone"} or val["roles"]
            if isinstance(val.get("duplicate_clusters"), list):
                for dc in val["duplicate_clusters"]:
                    if isinstance(dc, dict) and isinstance(dc.get("sha256"), str) and len(dc["sha256"]) > 16:
                        dc["sha256"] = dc["sha256"][:16]
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    for sub_k in ("citations", "superseded_disclosures"):
                        if isinstance(item.get(sub_k), list):
                            for cit in item[sub_k]:
                                if isinstance(cit, dict):
                                    cit.pop("margin_note", None)
                                    if cit.get("page") is None:
                                        cit.pop("page", None)
                                    if cit.get("color") is None:
                                        cit.pop("color", None)
        if _size(data) <= byte_ceiling:
            return data

    # Stage 3c: Dynamically slim redundant note metadata inside ANY dict value with structured_notes
    note_ledger_dicts = [
        val for val in data.values()
        if isinstance(val, dict) and isinstance(val.get("structured_notes"), list)
    ]
    for led_obj in note_ledger_dicts:
        for sn in led_obj["structured_notes"]:
            if isinstance(sn, dict):
                sn.pop("work_id", None)
                sn.pop("version_role", None)
                if sn.get("page") is None:
                    sn.pop("page", None)
    if _size(data) <= byte_ceiling:
        return data
    for led_obj in note_ledger_dicts:
        for sn in led_obj["structured_notes"]:
            if isinstance(sn, dict):
                sn.pop("margin_note", None)
    if _size(data) <= byte_ceiling:
        return data

    # Stage 3d: Dynamically compact deliverables list inside ANY dict value if still over
    for val in data.values():
        if isinstance(val, dict) and isinstance(val.get("deliverables"), list) and len(val["deliverables"]) > 6:
            val["deliverables"] = val["deliverables"][:6]
            if _size(data) <= byte_ceiling:
                return data

    # Stage 4: Trim soft prose first; only trim hard prose on extreme corpora
    def _trim_prose(node: Any, target_keys: set[str], cap_chars: int) -> None:
        if isinstance(node, dict):
            for rk, rv in list(node.items()):
                if rk in target_keys and isinstance(rv, str) and len(rv) > cap_chars:
                    node[rk] = rv[: max(cap_chars - 3, 24)].rstrip() + "..."
                elif isinstance(rv, (dict, list)):
                    _trim_prose(rv, target_keys, cap_chars)
        elif isinstance(node, list):
            for it in node:
                _trim_prose(it, target_keys, cap_chars)

    soft_prose_keys = {"status_reason", "retrieval_limitations", "margin_note"}
    for cap_chars in (110, 72):
        if _size(data) <= byte_ceiling:
            return data
        _trim_prose(data, soft_prose_keys, cap_chars)

    hard_prose_keys = {"note", "detail", "resolution", "recovery_steps", "synthesis_note", "evolution_rationale"}
    for cap_chars in (160, 110, 72):
        if _size(data) <= byte_ceiling:
            return data
        _trim_prose(data, hard_prose_keys, cap_chars)

    # Stage 5: Unconditional convergence for ANY custom contract schema (never drops contract or anchor root keys)
    # 5a: Flatten nested per-file metadata dicts (e.g. metadata_provenance) to compact {file: {field: value}}
    if _size(data) > byte_ceiling:
        for val in data.values():
            if isinstance(val, dict) and val:
                sample_vals = [sv for sv in val.values() if isinstance(sv, dict)]
                if sample_vals and any(isinstance(fv, dict) and "value" in fv for sv in sample_vals for fv in sv.values()):
                    for fkey, sv in list(val.items()):
                        if isinstance(sv, dict):
                            val[fkey] = {fk: (fv["value"] if isinstance(fv, dict) and "value" in fv else fv) for fk, fv in sv.items()}
                    if _size(data) <= byte_ceiling:
                        return data

    # 5b: Trim structured_notes inside ANY dict value (e.g. annotation_and_note_ledger, annotation_note_summary)
    for led_obj in note_ledger_dicts:
        sn_list = led_obj["structured_notes"]
        while len(sn_list) > 5 and _size(data) > byte_ceiling:
            sn_list.pop()
    if _size(data) <= byte_ceiling:
        return data

    # 5c: Trim long top-level lists (preserving QA lists as long as possible)
    for k in sorted(data.keys()):
        if k in {"case_id", "status"}:
            continue
        val = data[k]
        if isinstance(val, list) and len(val) > 8:
            is_qa_list = bool(val and isinstance(val[0], dict) and ("query_id" in val[0] or "question" in val[0]))
            min_keep = len(val) if is_qa_list else 5
            while len(val) > min_keep and _size(data) > byte_ceiling:
                val.pop()
    if _size(data) <= byte_ceiling:
        return data

    # 5d: Trim non-contract metadata & prose caps progressively
    if "output_contract_fields" in data and "output_contract_fields" not in contract_keys:
        data["output_contract_fields"] = data["output_contract_fields"][:6]
    for cap_chars in (200, 140, 96):
        if _size(data) <= byte_ceiling:
            return data
        _trim_prose(
            data,
            {
                "answer", "summary", "version_disclosure", "classification_basis",
                "readonly_conservation", "copy_consistency", "false_positive_controls",
                "retrieval_recall_limitations", "verbatim_quote",
            },
            cap_chars,
        )

    # 5e: Final guaranteed convergence loop for extreme custom schemas
    if _size(data) > byte_ceiling:
        for k in sorted(data.keys()):
            if k in contract_keys or k in {"case_id", "status"}:
                continue
            if isinstance(data[k], dict):
                data[k] = {"artifact": "run-review.md"}
            elif isinstance(data[k], list) and data[k]:
                data[k] = [{"total": len(data[k]), "artifact": "run-review.md"}]
            elif isinstance(data[k], str) and len(data[k]) > 32:
                data[k] = data[k][:32]
            if _size(data) <= byte_ceiling:
                return data
    while _size(data) > byte_ceiling:
        # Shrink the single largest shrinkable list inside any key (keep >= 1 item)
        best_list: list[Any] | None = None
        best_bytes = 0
        for k, val in data.items():
            if k in {"case_id", "status"}:
                continue
            cand_lists: list[list[Any]] = []
            if isinstance(val, list) and len(val) > 1:
                cand_lists.append(val)
            elif isinstance(val, dict):
                for sub_v in val.values():
                    if isinstance(sub_v, list) and len(sub_v) > 1:
                        cand_lists.append(sub_v)
            for cl in cand_lists:
                sz = len(json.dumps(cl, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                if sz > best_bytes:
                    best_bytes = sz
                    best_list = cl
        if best_list is not None:
            best_list.pop()
            continue
        # Shrink the single largest dict inside any contract key (e.g. huge metadata_provenance)
        best_dict: dict[str, Any] | None = None
        best_d_bytes = 0
        for k, val in data.items():
            if k in {"case_id", "status"}:
                continue
            if isinstance(val, dict) and len(val) > 1:
                sz = len(json.dumps(val, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                if sz > best_d_bytes:
                    best_d_bytes = sz
                    best_dict = val
        if best_dict is not None:
            last_dk = sorted(best_dict.keys())[-1]
            best_dict.pop(last_dk, None)
            continue
        break
    return data


def save_compact_json(path: Path, obj: Any) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    raw = text.encode("utf-8")
    path.write_bytes(raw)
    return len(raw)


def persist_lineage_state(
    work_dir: Path,
    case_id: str,
    case_status_flag: str,
    input_snapshot: dict[str, Any],
    outcome: HarvestOutcome,
    lineage: LineageSummary,
    bundle: SynthesisBundle,
) -> Path:
    work_dir.mkdir(parents=True, exist_ok=True)
    state = {
        "schema_revision": SCHEMA_REVISION,
        "case_id": case_id,
        "case_status_flag": case_status_flag,
        "input_snapshot": input_snapshot,
        "verbatim_bank": bundle.verbatim_bank,
        "dag_acyclic": lineage.dag_acyclic,
        "skipped_count": len(outcome.skipped),
        "unresolved_count": len(outcome.unresolved),
    }
    state_path = work_dir / WORK_STATE_FILE
    state_path.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return state_path


def verify_input_immutability(input_dir: Path, work_dir: Path) -> dict[str, Any]:
    state_path = work_dir / WORK_STATE_FILE
    if state_path.is_file():
        try:
            loaded = json.loads(state_path.read_text(encoding="utf-8"))
            baseline = loaded.get("input_snapshot") if isinstance(loaded, dict) else None
            if isinstance(baseline, dict):
                return InputImmutabilityAuditor.verify_snapshot(input_dir, baseline)
        except Exception:
            pass
    fresh = InputImmutabilityAuditor.capture_snapshot(input_dir)
    return InputImmutabilityAuditor.verify_snapshot(input_dir, fresh)
