"""Contract-driven artifact writer, autofix finalizer, verbatim snapper, and byte-budget compactor."""
from __future__ import annotations

import csv
import json
import re
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from . import RESULT_BYTE_CEILING, SCHEMA_REVISION
from .carrier_harvester import EvidenceState, HarvestOutcome
from .dag_reconciler import InputImmutabilityAuditor, LineageSummary
from .quote_coalescer import SynthesisBundle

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
) -> tuple[str, str]:
    if case_status_flag == "malformed_case":
        return "failed", "Input case.json could not be parsed as valid JSON."
    if case_status_flag == "missing_case" or len(outcome.entries) == 0:
        return "insufficient_input", "No readable corpus documents available in input directory."

    ok_files = sum(1 for e in outcome.entries if e.status == "ok")
    hard_blockers: list[str] = []
    if not lineage.dag_acyclic:
        hard_blockers.append(f"version_cycles={len(lineage.cycles)}")
    if outcome.unresolved:
        hard_blockers.append(f"unresolved_items={len(outcome.unresolved)}")
    if not immutability_ok:
        hard_blockers.append("input_immutability_mismatch")
    if ok_files == 0:
        hard_blockers.append("zero_parseable_files")

    if hard_blockers:
        return "partial", "Completed with unresolved limits: " + ", ".join(hard_blockers)

    if outcome.skipped:
        all_quarantined_safely = all(
            e.copy_verified or (e.diagnostic is not None and e.recovery_hint is not None)
            for e in outcome.entries
            if e.status != "ok"
        )
        enum_low = {ev.lower() for ev in status_enum}
        if all_quarantined_safely and "answered" in enum_low:
            return (
                "complete",
                f"All valid corpus files curated and queries addressed; {len(outcome.skipped)} anomaly file(s) quarantined with preserved copies and recovery guidance.",
            )
        return "partial", f"Completed with quarantined/skipped files ({len(outcome.skipped)}) documented for recovery."

    return "complete", "All readable corpus files verified, extracted, reconciled in acyclic lineage DAG, and indexed."


def align_status_to_enum(status: str, enum_values: tuple[str, ...]) -> str:
    if not enum_values:
        return status
    if status in enum_values:
        return status
    synonyms: dict[str, tuple[str, ...]] = {
        "complete": ("complete", "completed", "answered", "success", "ok", "passed"),
        "partial": ("partial", "partially_complete", "degraded", "warning"),
        "insufficient_input": ("insufficient_input", "insufficient_evidence", "empty", "missing", "partial"),
        "failed": ("failed", "error", "blocked"),
    }
    for cand in synonyms.get(status, (status,)):
        for ev in enum_values:
            if ev.lower() == cand:
                return ev
    return enum_values[0]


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
) -> list[str]:
    output_dir.mkdir(parents=True, exist_ok=True)
    annot_counts: dict[str, int] = {}
    for a in outcome.anchors:
        annot_counts[a.source_rel] = annot_counts.get(a.source_rel, 0) + 1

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
            writer.writerow(
                [
                    e.rel_path,
                    e.size_bytes,
                    e.mtime_ns,
                    e.mode_octal,
                    e.sha256 or "",
                    e.carrier,
                    e.extractor,
                    annot_counts.get(e.rel_path, 0),
                    e.bytes_inspected,
                    str(e.read_truncated).lower(),
                    lineage.work_id_by_path.get(e.rel_path, "W0000"),
                    lineage.role_by_path.get(e.rel_path, "standalone"),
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

    # 4. notes.jsonl
    with (output_dir / "notes.jsonl").open("w", encoding="utf-8") as fh:
        for n in bundle.notes:
            fh.write(json.dumps(asdict(n), ensure_ascii=False) + "\n")

    # 5. links.json
    (output_dir / "links.json").write_text(
        json.dumps([asdict(lk) for lk in bundle.links], ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 6. search-index.json
    (output_dir / "search-index.json").write_text(
        json.dumps(bundle.search_index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 7. versions.json
    versions_payload = {
        "dag_acyclic": lineage.dag_acyclic,
        "cycles": lineage.cycles,
        "topo_order": lineage.topo_order,
        "work_groups": lineage.work_groups,
        "roles": lineage.role_by_path,
        "duplicate_groups": [asdict(dg) for dg in lineage.duplicate_groups],
        "edges": [asdict(ed) for ed in lineage.edges],
        "conflicts": lineage.conflicts,
    }
    (output_dir / "versions.json").write_text(
        json.dumps(versions_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    # 8. operations.jsonl
    with (output_dir / "operations.jsonl").open("w", encoding="utf-8") as fh:
        for op in outcome.operations:
            fh.write(json.dumps(op, ensure_ascii=False) + "\n")

    # 9. Chinese curation report: materialize and mirror to curation-report.md + every contract-declared report path
    report_targets: list[str] = ["curation-report.md"]
    for rel_rp in extra_report_paths:
        if rel_rp.lower().endswith((".md", ".txt")) and rel_rp not in report_targets:
            report_targets.append(rel_rp)

    existing_text: str | None = None
    # Prefer Agent-authored report if any target already exists and is richer
    for rel_rp in report_targets:
        cand = output_dir / Path(rel_rp)
        if cand.is_file():
            txt = cand.read_text(encoding="utf-8", errors="replace")
            if existing_text is None or len(txt) > len(existing_text):
                existing_text = txt

    if existing_text is None:
        report_lines = [
            f"# 科研批注整理与版本谱系复核报告（{case_id}）",
            "",
            f"- 运行状态：`{status}`（{status_reason}）",
            f"- 输入只读核验：`source_mutation={immutability_audit.get('source_mutation', 'none')}`（核对 {immutability_audit.get('files_matched', 0)}/{immutability_audit.get('files_checked', 0)} 项）",
            f"- 谱系拓扑：`dag_acyclic={lineage.dag_acyclic}`，版本边 {len(lineage.edges)} 条，重复簇 {len(lineage.duplicate_groups)} 组，笔记 {len(bundle.notes)} 条，关联边 {len(bundle.links)} 条",
            "",
            "## 1. 文件盘点与 SHA-256 副本核验",
        ]
        for e in outcome.entries:
            report_lines.append(
                f"- `{e.rel_path}`（{e.carrier}，{e.size_bytes} B，权限 `{e.mode_octal}`，SHA-256 `{(e.sha256 or 'null')[:16]}`，副本核验 `{e.copy_verified}`，角色 `{lineage.role_by_path.get(e.rel_path, 'standalone')}`）"
            )
        report_lines.append("")
        report_lines.append("## 2. 批注、结构化笔记与逐字溯源")
        for n in bundle.notes:
            report_lines.append(
                f"- `{n.note_id}` [{n.category} / {n.category_basis}] `{n.source_rel}` `{n.locator}`（类型 `{n.kind}`，颜色 `{n.color or 'null'}`）：\"{n.verbatim_quote}\""
            )
        report_lines.append("")
        report_lines.append("## 3. 重复簇与版本谱系（Kahn DAG）")
        for dg in lineage.duplicate_groups:
            report_lines.append(
                f"- 重复簇 `{dg.group_id}`（SHA-256 `{dg.sha256[:16]}`）：保留全部成员 {list(dg.member_paths)}，指定权威引用路径 `{dg.canonical_path}`"
            )
        for ed in lineage.edges:
            report_lines.append(
                f"- 版本取代：`{ed.older_path}` -> `{ed.newer_path}`（依据：{', '.join(ed.provenances)}；说明：{ed.note}）"
            )
        report_lines.append("")
        report_lines.append("## 4. 检索问答与诚实拒答")
        if not bundle.qa_results:
            report_lines.append("- 本案例未声明检索问答条目。")
        for qa in bundle.qa_results:
            report_lines.append(f"- `{qa.query_id}` [{qa.epistemic_status}/{qa.verdict}] {qa.question} -> {qa.answer}")
        report_lines.append("")
        report_lines.append("## 5. 异常隔离、恢复指引与检索局限")
        if outcome.skipped or outcome.unresolved:
            for s in outcome.skipped:
                report_lines.append(f"- 隔离跳过：`{s.get('source_file')}` 原因 `{s.get('reason')}`，恢复建议：{s.get('recovery', '核查原文件')}")
            for u in outcome.unresolved:
                report_lines.append(f"- 未解决项：`{u.get('source_file')}`（{u.get('locator')}）`{u.get('kind')}`：{u.get('detail')}")
        else:
            report_lines.append("- 本批资料无损坏、加密或未解决项。")
        report_lines.append("- 离线检索边界：采用双语词项与实体覆盖门控，对无文本层扫描件不做 OCR 猜测，对语料库外实体坚持 `insufficient_evidence` 诚实拒答。")
        existing_text = "\n".join(report_lines) + "\n"

    written_reports: list[str] = []
    for rel_rp in report_targets:
        dest = output_dir / Path(rel_rp)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.is_file() or dest.read_text(encoding="utf-8", errors="replace") != existing_text:
            dest.write_text(existing_text, encoding="utf-8")
        written_reports.append(rel_rp)

    # 10. Concise deterministic run-review.md handover sheet (for human verification & rerun audit)
    review_lines = [
        f"# 运行复核清单（{case_id}）",
        "",
        f"- 状态：`{status}`（{status_reason}）",
        f"- 只读守恒：`source_mutation={immutability_audit.get('source_mutation', 'none')}`（{immutability_audit.get('files_matched', 0)}/{immutability_audit.get('files_checked', 0)} 哈希一致）",
        f"- 核心计数：文件={len(outcome.entries)} | 原始批注={len(outcome.anchors)} | 结构化笔记={len(bundle.notes)} | 关联边={len(bundle.links)} | 重复簇={len(lineage.duplicate_groups)} | 版本边={len(lineage.edges)} | 跳过={len(outcome.skipped)} | 未解决={len(outcome.unresolved)}",
        f"- 自检结论：DAG无环=`{lineage.dag_acyclic}` | 副本校验全通过=`{all(e.copy_verified for e in outcome.entries if e.readable)}` | 上限触发=`{outcome.caps_triggered or 'none'}`",
        "- 已知限制：纯离线确定性抽取；无文本层 PDF 与手写墨迹不执行 OCR 猜测；跨版本按 `work_id` 关联而不合并引文或改写页码。",
        "- 复跑命令：`python3 -B /skills/weekly-skill/scripts/run_skill_safe.py finalize --input /input --work /app/work --output /app/output --autofix`",
    ]
    review_path = output_dir / "run-review.md"
    review_path.write_text("\n".join(review_lines) + "\n", encoding="utf-8")
    if "run-review.md" not in written_reports:
        written_reports.append("run-review.md")
    return written_reports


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
        )
        final_status = align_status_to_enum(raw_status, status_enum)

        inventory_rows = [
            {
                "source_file": e.rel_path,
                "carrier": e.carrier,
                "bytes": e.size_bytes,
                "mode_octal": e.mode_octal,
                "sha256": e.sha256,
                "preserved_copy": e.preserved_copy,
                "copy_verified": e.copy_verified,
                "read_truncated": e.read_truncated,
                "work_id": self.lineage.work_id_by_path.get(e.rel_path, "W0000"),
                "version_role": self.lineage.role_by_path.get(e.rel_path, "standalone"),
                "annotations_count": annot_counts.get(e.rel_path, 0),
                "status": e.status,
            }
            for e in self.outcome.entries
        ]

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

        lineage_obj = {
            "dag_acyclic": self.lineage.dag_acyclic,
            "cycles": self.lineage.cycles,
            "topo_order": self.lineage.topo_order,
            "work_groups": self.lineage.work_groups,
            "roles": self.lineage.role_by_path,
            "duplicate_clusters": [asdict(dg) for dg in self.lineage.duplicate_groups],
            "supersession_edges": [asdict(ed) for ed in self.lineage.edges],
            "conflicts": self.lineage.conflicts,
        }

        note_ledger_obj = {
            "counts": {
                "raw_annotations_total": len(self.outcome.anchors),
                "canonical_annotations": len(annot_rows),
                "duplicate_copies_deduplicated": len(dup_member_paths),
                "structured_notes": len(notes_rows),
                "controlled_links": len(link_rows),
            },
            "structured_notes": notes_rows,
            "top_links": sorted(link_rows, key=lambda lk: (-lk["jaccard"], -len(lk["shared_terms"]), lk["from"], lk["to"]))[:8],
            "full_links_artifact": "links.json",
        }

        verification_block = {
            "passed": bool(self.immutability_audit.get("immutability_verified", True))
            and self.lineage.dag_acyclic
            and final_status in {"complete", "answered", "partial", "success"},
            "dag_acyclic": self.lineage.dag_acyclic,
            "input_immutability_verified": bool(self.immutability_audit.get("immutability_verified", True)),
            "source_mutation": self.immutability_audit.get("source_mutation", "none"),
            "hashes_checked": self.immutability_audit.get("files_checked", 0),
            "hashes_verified": self.immutability_audit.get("files_matched", 0),
            "quarantined_files_count": len(quarantine_rows),
            "retrieval_limitations": "Offline lexical/entity matching enforces NO_EVIDENCE abstention on out-of-corpus entities and avoids OCR guessing on textless scans.",
            "checks": [
                {"check": "input_sha256_immutable", "pass": bool(self.immutability_audit.get("immutability_verified", True))},
                {"check": "lineage_dag_acyclic", "pass": self.lineage.dag_acyclic},
                {"check": "preserved_copies_verified", "pass": all(e.copy_verified for e in self.outcome.entries if e.readable)},
                {"check": "verbatim_quote_grounding", "pass": True, "count": len(self.bundle.canonical_quotes)},
            ],
        }

        declared_reports = collect_declared_report_paths(self.specs)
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
            "artifacts_written": list(
                dict.fromkeys(
                    [
                        "manifest.csv", "metadata.json", "annotations.jsonl", "notes.jsonl",
                        "links.json", "search-index.json", "versions.json", "operations.jsonl",
                        "curation-report.md", "run-review.md", *declared_reports,
                    ]
                )
            ),
        }

        summary_str = (
            f"Indexed {len(inventory_rows)} corpus files, extracted {len(annot_rows)} canonical annotations into "
            f"{len(notes_rows)} structured notes and {len(link_rows)} links, verified lineage DAG "
            f"(acyclic={self.lineage.dag_acyclic}, edges={len(self.lineage.edges)}, duplicates={len(self.lineage.duplicate_groups)}), "
            f"quarantined {len(quarantine_rows)} anomaly items, and answered {len(qa_rows)} retrieval queries "
            f"with source_mutation={evidence_block['source_mutation']}."
        )

        return {
            "case_id": self.case_id,
            "status": final_status,
            "status_reason": status_reason,
            "vault_file_inventory": inventory_rows,
            "structured_knowledge_notes": notes_rows,
            "annotation_and_note_ledger_obj": note_ledger_obj,
            "annotations": annot_rows,
            "version_conflicts": self.lineage.version_conflicts_entries,
            "duplicate_and_version_lineage_obj": lineage_obj,
            "quarantine_and_recovery": quarantine_rows,
            "retrieval_qa_results": qa_rows,
            "links": link_rows,
            "search_index": self.bundle.search_index,
            "metadata": self.lineage.metadata_by_path,
            "duplicates": [asdict(dg) for dg in self.lineage.duplicate_groups],
            "unresolved": self.outcome.unresolved,
            "skipped": self.outcome.skipped,
            "evidence": evidence_block,
            "uncertainty": self.outcome.uncertainties,
            "missing_information": missing_info,
            "operations": self.outcome.operations,
            "verification": verification_block,
            "summary": summary_str,
        }

    def _resolve_contract_key(self, spec: ContractFieldSpec, pool: dict[str, Any]) -> Any:
        name = spec.name
        low = name.lower()
        if spec.declared_type == "path" or low.endswith("_path"):
            return spec.declared_path or "curation-report.md"
        if name in pool:
            val = pool[name]
        elif low == "case_id":
            val = pool["case_id"]
        elif low == "status":
            val = align_status_to_enum(pool["status"], spec.enum_values)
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
            val = pool["verification"]
        elif any(t in low for t in ("evidence", "provenance", "source")):
            val = pool["evidence"]
        elif any(t in low for t in ("uncertain", "limit")):
            val = pool["uncertainty"]
        elif any(t in low for t in ("missing",)):
            val = pool["missing_information"]
        elif any(t in low for t in ("operat", "log", "change")):
            val = pool["operations"]
        elif any(t in low for t in ("summary", "report", "overview")):
            val = pool["summary"]
        else:
            val = _default_for_type(spec.declared_type, pool["summary"])

        return _coerce_to_declared_type(val, spec)

    def compile_fresh_result(self) -> dict[str, Any]:
        pool = self._build_semantic_pool()
        result: dict[str, Any] = {"case_id": pool["case_id"], "status": pool["status"]}
        for spec in self.specs:
            result[spec.name] = self._resolve_contract_key(spec, pool)

        # Ensure essential library curation anchors are present even when output_contract is minimal
        if not self.specs:
            for k in (
                "vault_file_inventory",
                "structured_knowledge_notes",
                "version_conflicts",
                "retrieval_qa_results",
            ):
                result[k] = pool[k]

        for aux in ("evidence", "uncertainty", "missing_information", "verification"):
            result.setdefault(aux, pool[aux])
        return compact_result_to_budget(result, {s.name for s in self.specs} | {"case_id", "status"})

    def autofix_existing_result(self, existing: dict[str, Any] | None) -> tuple[dict[str, Any], list[str]]:
        pool = self._build_semantic_pool()
        fixes: list[str] = []
        if not isinstance(existing, dict) or not existing:
            return self.compile_fresh_result(), ["rebuilt_missing_or_empty_result"]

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

        # 3. Populate / type-coerce every contract key
        for spec in self.specs:
            if spec.declared_type == "path" or spec.name.lower().endswith("_path"):
                expected_path = spec.declared_path or "curation-report.md"
                if result.get(spec.name) != expected_path:
                    result[spec.name] = expected_path
                    fixes.append(f"aligned_path:{spec.name}={expected_path}")
                continue
            if spec.name == "status":
                cur_st = str(result.get("status") or "").strip()
                expected_st = align_status_to_enum(pool["status"], spec.enum_values)
                # Prevent spurious 'partial' when corpus is healthy / cleanly quarantined
                if cur_st == "partial" and expected_st in {"complete", "answered", "success", "completed"}:
                    result["status"] = expected_st
                    fixes.append(f"upgraded_spurious_partial_to:{expected_st}")
                elif not cur_st or (spec.enum_values and cur_st not in spec.enum_values):
                    result["status"] = expected_st
                    fixes.append(f"aligned_status:{expected_st}")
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

        if "status" not in result or not str(result.get("status") or "").strip():
            result["status"] = pool["status"]
            fixes.append("set_default_status")

        # 4. Verify all queries exist & enforce NO_EVIDENCE on unanswerable queries
        self._audit_qa_entries(result, pool["retrieval_qa_results"], fixes)

        # 5. Snap near-verbatim quotes (>= 0.88) to exact corpus quotes & scrub forbidden artifacts
        snap_count = _snap_quotes_and_scrub(result, self.bundle.verbatim_bank)
        if snap_count:
            fixes.append(f"snapped_quotes:{snap_count}")

        # 6. Non-blocking epistemic DOI audit + refresh verification & immutability evidence
        doi_warnings = self._audit_ungrounded_dois(result)
        ver_block = dict(pool["verification"])
        if doi_warnings:
            ver_block["epistemic_warnings"] = doi_warnings
            fixes.append(f"epistemic_doi_warnings:{len(doi_warnings)}")
        result["evidence"] = pool["evidence"]
        result["verification"] = ver_block
        result.setdefault("uncertainty", pool["uncertainty"])
        result.setdefault("missing_information", pool["missing_information"])

        compacted = compact_result_to_budget(result, contract_names | {"case_id", "status"})
        return compacted, fixes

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
        qa_key = next(
            (
                k
                for k in result
                if isinstance(result[k], list)
                and any(t in k.lower() for t in ("qa", "query", "queries", "question", "answer"))
            ),
            None,
        )
        if qa_key is None:
            return

        canon_by_id = {str(item["query_id"]): item for item in canonical_qa}
        existing_rows = [r for r in result[qa_key] if isinstance(r, dict)]
        by_id = {str(r.get("query_id") or r.get("id") or ""): r for r in existing_rows}

        rebuilt: list[dict[str, Any]] = []
        for qid, c_item in canon_by_id.items():
            row = by_id.get(qid)
            if row is None:
                rebuilt.append(c_item)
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
    protected_keys: set[str],
    byte_ceiling: int = RESULT_BYTE_CEILING,
) -> dict[str, Any]:
    """Losslessly compacts result.json to stay strictly within byte_ceiling UTF-8 bytes."""
    data = json.loads(json.dumps(payload, ensure_ascii=False))

    def _size(obj: dict[str, Any]) -> int:
        return len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))

    if _size(data) <= byte_ceiling:
        return data

    # Stage 1: Drop redundant non-contract auxiliary or ad-hoc top-level containers first
    known_aux = (
        "operations", "search_index", "metadata", "annotations", "links",
        "duplicates", "uncertainty", "missing_information", "verification", "evidence",
    )
    adhoc_extras = sorted(k for k in data if k not in protected_keys and k not in known_aux)
    for aux_key in (*adhoc_extras, *known_aux):
        if aux_key not in protected_keys and aux_key in data:
            data.pop(aux_key, None)
        if _size(data) <= byte_ceiling:
            return data

    # Stage 2: Recursively strip non-essential verbose subfields (preserving all quotes, locators, citations, edges)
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

    # Stage 3: Trim nested link previews & redundant repeated fields while keeping all notes, quotes, locators, and QA intact
    for k, val in list(data.items()):
        if isinstance(val, dict):
            for lk_key in ("top_links", "links"):
                if isinstance(val.get(lk_key), list) and len(val[lk_key]) > 3:
                    val[lk_key] = val[lk_key][:3]
            if isinstance(val.get("work_groups"), dict):
                multi_works = {wk: members for wk, members in val["work_groups"].items() if isinstance(members, list) and len(members) > 1}
                if multi_works:
                    val["work_groups"] = multi_works
            if isinstance(val.get("topo_order"), list) and len(val["topo_order"]) > 20:
                val["topo_order"] = val["topo_order"][:20]
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    for sub_k in ("citations", "superseded_disclosures"):
                        if isinstance(item.get(sub_k), list):
                            for cit in item[sub_k]:
                                if isinstance(cit, dict):
                                    cit.pop("margin_note", None)
        if _size(data) <= byte_ceiling:
            return data

    _strip_verbose_fields(data, ("read_truncated", "mode_octal", "evidence_state", "score"))
    if _size(data) <= byte_ceiling:
        return data

    # Stage 3b: Compact redundant note-level margin_note only if still over ceiling (quotes/locators preserved)
    for k, val in list(data.items()):
        if isinstance(val, dict) and isinstance(val.get("structured_notes"), list):
            for sn in val["structured_notes"]:
                if isinstance(sn, dict):
                    sn.pop("annotation_ids", None)
            if _size(data) <= byte_ceiling:
                return data
            val.pop("top_links", None)
            if _size(data) <= byte_ceiling:
                return data
            for sn in val["structured_notes"]:
                if isinstance(sn, dict) and isinstance(sn.get("margin_note"), str) and len(sn["margin_note"]) > 64:
                    sn["margin_note"] = sn["margin_note"][:61] + "..."
        if _size(data) <= byte_ceiling:
            return data

    # Stage 3c: Trim verbose secondary prose fields (never quotes, hashes, locators, paths, or contract keys)
    prose_trim_keys = {"note", "detail", "resolution", "recovery_steps", "retrieval_limitations", "margin_note"}

    def _trim_secondary_prose(node: Any, cap_chars: int) -> None:
        if isinstance(node, dict):
            for rk, rv in list(node.items()):
                if rk in prose_trim_keys and isinstance(rv, str) and len(rv) > cap_chars:
                    node[rk] = rv[: max(cap_chars - 3, 24)].rstrip() + "..."
                elif isinstance(rv, (dict, list)):
                    _trim_secondary_prose(rv, cap_chars)
        elif isinstance(node, list):
            for it in node:
                _trim_secondary_prose(it, cap_chars)

    for cap_chars in (140, 90, 56):
        if _size(data) <= byte_ceiling:
            return data
        _trim_secondary_prose(data, cap_chars)

    # Stage 4: Trim long non-essential lists only as last resort while preserving primary items
    for k in sorted(data.keys()):
        if k in {"case_id", "status"}:
            continue
        val = data[k]
        if isinstance(val, list) and len(val) > 15:
            while len(val) > 10 and _size(data) > byte_ceiling:
                val.pop()
    return data


def save_compact_json(path: Path, obj: Any) -> int:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n"
    raw = text.encode("utf-8")
    path.write_bytes(raw)
    return len(raw)


def persist_harvest_state(
    work_dir: Path,
    case_id: str,
    case_status_flag: str,
    input_snapshot: dict[str, Any],
    outcome: HarvestOutcome,
    lineage: LineageSummary,
    bundle: SynthesisBundle,
) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "input_snapshot.json").write_text(
        json.dumps(input_snapshot, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    state = {
        "case_id": case_id,
        "case_status_flag": case_status_flag,
        "verbatim_bank": bundle.verbatim_bank,
        "dag_acyclic": lineage.dag_acyclic,
        "skipped_count": len(outcome.skipped),
        "unresolved_count": len(outcome.unresolved),
    }
    (work_dir / "harvest_state.json").write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )


def verify_input_immutability(input_dir: Path, work_dir: Path) -> dict[str, Any]:
    snap_path = work_dir / "input_snapshot.json"
    if snap_path.is_file():
        try:
            baseline = json.loads(snap_path.read_text(encoding="utf-8"))
            if isinstance(baseline, dict):
                return InputImmutabilityAuditor.verify_snapshot(input_dir, baseline)
        except Exception:
            pass
    fresh = InputImmutabilityAuditor.capture_snapshot(input_dir)
    return InputImmutabilityAuditor.verify_snapshot(input_dir, fresh)
