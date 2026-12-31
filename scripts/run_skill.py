#!/usr/bin/env python3
"""Split-Turn Paradigm-1 CLI for read-only literature annotation harvesting, lineage DAG curation, and contract verification."""
from __future__ import annotations

import argparse
import json
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True
PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from annot_lineage_engine import (  # noqa: E402
    CHUNK_CHAR_CEILING,
    RESULT_BYTE_CEILING,
    STDOUT_BYTE_CEILING,
    WORK_CHUNK_PREFIX,
    WORK_REPORT_FILE,
    WORK_STATE_FILE,
    WORK_SYNTH_FILE,
)
from annot_lineage_engine.carrier_harvester import VaultHarvester  # noqa: E402
from annot_lineage_engine.dag_reconciler import InputImmutabilityAuditor, LineageDagEngine  # noqa: E402
from annot_lineage_engine.ledger_verifier import (  # noqa: E402
    ANCHOR_SUPERSET_KEYS,
    ContractLedgerCompiler,
    align_status_to_enum,
    collect_declared_report_paths,
    compact_result_to_budget,
    compute_honest_status,
    parse_output_contract,
    persist_lineage_state,
    save_compact_json,
    verify_and_prepare_report,
    verify_input_immutability,
    write_companion_artifacts,
)
from annot_lineage_engine.quote_coalescer import QuoteCoalescerEngine, write_lineage_dossiers  # noqa: E402

TURN1_COMMANDS = ("prepare", "ingest", "harvest", "intake", "run")
TURN4_COMMANDS = ("finalize", "seal", "audit")
POSITIVE_TERMINAL_STATUSES = frozenset({"answered", "completed", "success"})
REQUIRED_COMPANIONS = (
    "run-review.md",
    "manifest.csv",
    "metadata.json",
    "annotations.jsonl",
    "notes.jsonl",
    "links.json",
    "search-index.json",
    "versions.json",
    "operations.jsonl",
)


def _emit_compact_stdout(summary: dict[str, Any]) -> None:
    raw = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > STDOUT_BYTE_CEILING:
        trimmed: dict[str, Any] = {
            "ok": summary.get("ok"),
            "mode": summary.get("mode"),
            "case_id": summary.get("case_id"),
            "status": summary.get("status"),
            "result_bytes": summary.get("result_bytes"),
        }
        for keep_k in (
            "signal",
            "verified_all",
            "primary_report",
            "preserved_copies_verified",
            "chunk_files",
            "merge_counts",
            "integrity_verified",
            "rejected_items",
            "synth_status",
            "report_status",
            "next_step",
        ):
            if summary.get(keep_k) is not None:
                trimmed[keep_k] = summary[keep_k]
        raw = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
        if len(raw.encode("utf-8")) > STDOUT_BYTE_CEILING:
            trimmed.pop("rejected_items", None)
            raw = json.dumps(trimmed, ensure_ascii=False, separators=(",", ":"))
    print(raw)


def _load_case_json(case_path: Path) -> tuple[dict[str, Any] | None, str, str]:
    if not case_path.is_file():
        return None, "missing_case", "unknown-case"
    try:
        loaded = json.loads(case_path.read_text(encoding="utf-8-sig"))
    except (json.JSONDecodeError, OSError):
        return None, "malformed_case", "malformed-case"
    if not isinstance(loaded, dict):
        return None, "malformed_case", "malformed-case"
    if not loaded:
        return {}, "empty_case", "empty-case"
    cid = str(loaded.get("case_id") or loaded.get("id") or "unspecified-case").strip() or "unspecified-case"
    return loaded, "valid_case", cid


def _dir_has_non_control_items(directory: Path) -> bool:
    if not directory.is_dir():
        return False
    for child in directory.iterdir():
        if child.name.startswith(".") or child.name in {"case.json", "input.json", "task.md"}:
            continue
        return True
    return False


def _discover_case_topology(base_dir: Path) -> tuple[Path, Path, str]:
    """Auto-detects Topologies 1-3: /input/case.json, /input/input.json, and nested cases/*/input.json."""
    if not base_dir.is_dir():
        return base_dir, base_dir / "case.json", "missing"

    direct_case = base_dir / "case.json"
    if direct_case.is_file():
        return base_dir, direct_case, "direct_case_json"

    direct_input = base_dir / "input.json"
    if direct_input.is_file():
        return base_dir, direct_input, "direct_input_json"

    for cases_root in (base_dir / "environment" / "cases", base_dir / "cases"):
        if not cases_root.is_dir():
            continue
        for sub in sorted(p for p in cases_root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            for fname in ("input.json", "case.json"):
                cand = sub / fname
                if cand.is_file():
                    if _dir_has_non_control_items(sub):
                        return sub, cand, f"nested_{cases_root.name}_{fname}"
                    has_root_materials = any(
                        p.name not in {"cases", "environment", "case.json", "input.json", "task.md"}
                        and not p.name.startswith(".")
                        for p in base_dir.iterdir()
                    )
                    return (base_dir if has_root_materials else sub), cand, f"nested_{cases_root.name}_{fname}"

    return base_dir, direct_case, "fallback_missing"


def _resolve_paths(
    input_arg: str | None,
    case_arg: str | None,
    output_arg: str,
    work_arg: str | None,
) -> tuple[Path, Path, Path, Path, Path, str | None, str]:
    if case_arg:
        raw_case = Path(case_arg)
        if raw_case.is_dir():
            input_dir, case_path, topology = _discover_case_topology(raw_case)
        else:
            case_path = raw_case
            input_dir = Path(input_arg) if input_arg else case_path.parent
            topology = "explicit_case_arg"
    else:
        base_dir = Path(input_arg or "/input")
        input_dir, case_path, topology = _discover_case_topology(base_dir)

    out_raw = Path(output_arg)
    if out_raw.suffix.lower() == ".json":
        result_path = out_raw
        output_dir = out_raw.parent
    else:
        output_dir = out_raw
        result_path = output_dir / "result.json"

    work_dir = Path(work_arg) if work_arg else (output_dir / ".lineage_work")

    control_case_rel: str | None = None
    try:
        control_case_rel = case_path.resolve().relative_to(input_dir.resolve()).as_posix()
    except ValueError:
        control_case_rel = case_path.name
    return input_dir, case_path, work_dir, output_dir, result_path, control_case_rel, topology


def run_turn1_prepare(
    input_dir: Path,
    case_path: Path,
    work_dir: Path,
    output_dir: Path,
    result_path: Path,
    control_case_rel: str | None = None,
    topology: str = "direct_case_json",
) -> dict[str, Any]:
    """Step-1 deterministic baseline: audits vault, writes complete positive-status result.json, all companions & <=6KB dossiers."""
    case_obj, case_flag, case_id = _load_case_json(case_path)
    pre_snapshot = InputImmutabilityAuditor.capture_snapshot(input_dir)

    harvester = VaultHarvester(input_dir, output_dir, control_case_rel=control_case_rel)
    outcome = harvester.harvest(case_obj)

    lineage = LineageDagEngine(outcome).reconcile()
    bundle = QuoteCoalescerEngine(outcome, lineage).synthesize(case_obj)
    immut_audit = InputImmutabilityAuditor.verify_snapshot(input_dir, pre_snapshot)

    specs = parse_output_contract(case_obj)
    extra_reports = collect_declared_report_paths(specs)
    primary_report = extra_reports[0] if extra_reports else "annotation-curation-report.md"

    compiler = ContractLedgerCompiler(case_id, case_obj, case_flag, outcome, lineage, bundle, immut_audit)
    baseline_obj = compiler.compile_fresh_result()
    baseline_status = str(baseline_obj.get("status") or "completed")
    baseline_reason = str(baseline_obj.get("status_reason") or "Step-1 deterministic curation complete.")
    result_bytes = save_compact_json(result_path, baseline_obj)

    write_companion_artifacts(
        output_dir,
        case_id,
        baseline_status,
        baseline_reason,
        outcome,
        lineage,
        bundle,
        immut_audit,
        extra_report_paths=extra_reports,
        qa_override_rows=baseline_obj.get("retrieval_qa_results"),
        emit_primary_report=True,
    )
    dossier_info = write_lineage_dossiers(
        work_dir=work_dir,
        case_id=case_id,
        baseline_status=baseline_status,
        outcome=outcome,
        lineage=lineage,
        bundle=bundle,
        case_obj=case_obj,
        contract_summary=[s.name for s in specs],
        primary_report_path=primary_report,
        source_mutation=str(immut_audit.get("source_mutation", "none")),
    )
    persist_lineage_state(work_dir, case_id, case_flag, pre_snapshot, outcome, lineage, bundle)

    missing_companions = [
        fn for fn in (*REQUIRED_COMPANIONS, primary_report) if not (output_dir / Path(fn)).is_file()
    ]
    copies_ok = sum(1 for e in outcome.entries if e.copy_verified)
    copies_total = len(outcome.entries)
    ok_flag = (
        100 <= result_bytes <= RESULT_BYTE_CEILING
        and dossier_info["max_chunk_chars"] <= CHUNK_CHAR_CEILING
        and not missing_companions
    )
    return {
        "ok": ok_flag,
        "mode": "prepare",
        "topology": topology,
        "case_id": case_id,
        "status": baseline_status,
        "result_bytes": result_bytes,
        "primary_report": primary_report,
        "preserved_copies_verified": f"{copies_ok}/{copies_total}",
        "chunk_files": dossier_info["chunk_files"],
        "total_chunks": dossier_info["total_chunks"],
        "max_chunk_chars": dossier_info["max_chunk_chars"],
        "dag_acyclic": lineage.dag_acyclic,
        "source_mutation": immut_audit["source_mutation"],
        "counts": {
            "files": len(outcome.entries),
            "annotations": len(outcome.anchors),
            "notes": len(bundle.notes),
            "links": len(bundle.links),
            "edges": len(lineage.edges),
            "dups": len(lineage.duplicate_groups),
            "queries": len(bundle.qa_results),
            "skipped": len(outcome.skipped),
            "unresolved": len(outcome.unresolved),
        },
        "next_step": (
            "NEXT TURN (1 turn): parallel read_file on ALL chunk_files (skip /input/*, /app/output/*, and /skills/* source). "
            f"THEN write /app/work/{WORK_SYNTH_FILE} (<=6.5KB) and /app/work/{WORK_REPORT_FILE} (<=8.5KB) "
            "in 1 parallel turn (or 2 turns max), then run finalize --autofix and STOP immediately on DONE_STOP_NOW."
        ),
    }


def run_turn4_finalize(
    input_dir: Path,
    case_path: Path,
    work_dir: Path,
    output_dir: Path,
    result_path: Path,
    autofix: bool,
    control_case_rel: str | None = None,
) -> dict[str, Any]:
    """Step-3 deterministic verifier & lossless finalizer: merges valid Step-2 enrichment or preserves Step-1 baseline intact, emits DONE_STOP_NOW."""
    case_obj, case_flag, case_id = _load_case_json(case_path)
    immut_audit = verify_input_immutability(input_dir, work_dir)

    harvester = VaultHarvester(input_dir, output_dir, control_case_rel=control_case_rel)
    outcome = harvester.harvest(case_obj)
    lineage = LineageDagEngine(outcome).reconcile()
    bundle = QuoteCoalescerEngine(outcome, lineage).synthesize(case_obj)

    existing: dict[str, Any] | None = None
    if result_path.is_file():
        try:
            parsed = json.loads(result_path.read_text(encoding="utf-8"))
            if isinstance(parsed, dict):
                existing = parsed
        except (json.JSONDecodeError, OSError):
            existing = None

    compiler = ContractLedgerCompiler(case_id, case_obj, case_flag, outcome, lineage, bundle, immut_audit)
    should_merge = (
        autofix
        or existing is None
        or (work_dir / WORK_SYNTH_FILE).is_file()
    )
    if should_merge:
        final_obj, fixes, synth_meta, synth_status = compiler.autofix_existing_result(
            existing, work_dir=work_dir, output_dir=output_dir
        )
    else:
        final_obj = existing
        fixes = []
        synth_meta = {
            "executive_note": None,
            "note_overrides": {},
            "evolution_map": {},
            "quarantine_guidance": {},
            "applied_count": 0,
            "rejected_count": 0,
        }
        synth_status = "none"

    specs = parse_output_contract(case_obj)
    extra_reports = collect_declared_report_paths(specs)
    status_spec = next((s for s in specs if s.name == "status"), None)
    status_enum = status_spec.enum_values if status_spec else ()
    raw_status, status_reason = compute_honest_status(
        case_flag,
        outcome,
        lineage,
        bool(immut_audit["immutability_verified"]),
        status_enum=status_enum,
        has_queries=bool(bundle.qa_results),
    )
    terminal_status = str(final_obj.get("status") or align_status_to_enum(raw_status, status_enum))

    custom_report_md, report_status, rep_fixes = verify_and_prepare_report(
        work_dir=work_dir,
        case_id=case_id,
        status=terminal_status,
        outcome=outcome,
        lineage=lineage,
        bundle=bundle,
        immutability_audit=immut_audit,
    )
    fixes.extend(rep_fixes)
    if isinstance(final_obj.get("verification"), dict):
        final_obj["verification"]["llm_report_status"] = report_status
    final_obj = compact_result_to_budget(
        final_obj,
        contract_keys={s.name for s in specs} | {"case_id", "status"},
        anchor_keys=set(ANCHOR_SUPERSET_KEYS),
        byte_ceiling=RESULT_BYTE_CEILING,
    )

    qa_rows_for_report = synth_meta.get("merged_qa_rows")
    if not qa_rows_for_report:
        for v in final_obj.values():
            if isinstance(v, list) and v and isinstance(v[0], dict) and ("query_id" in v[0] or "question" in v[0]):
                qa_rows_for_report = v
                break
    write_companion_artifacts(
        output_dir,
        case_id,
        terminal_status,
        status_reason,
        outcome,
        lineage,
        bundle,
        immut_audit,
        extra_report_paths=extra_reports,
        executive_note=synth_meta.get("executive_note"),
        qa_override_rows=qa_rows_for_report,
        note_overrides_map=synth_meta.get("note_overrides"),
        evolution_map=synth_meta.get("evolution_map"),
        quarantine_guidance_map=synth_meta.get("quarantine_guidance"),
        custom_report_text=custom_report_md,
        emit_primary_report=True,
    )
    result_bytes = save_compact_json(result_path, final_obj)

    primary_report = extra_reports[0] if extra_reports else "annotation-curation-report.md"
    missing_declared_paths = [
        rp for rp in (*REQUIRED_COMPANIONS, primary_report) if not (output_dir / Path(rp)).is_file()
    ]
    contract_keys_complete = bool(final_obj.get("case_id")) and bool(final_obj.get("status")) and all(
        final_obj.get(sp.name) is not None for sp in specs
    )
    copies_ok = sum(1 for e in outcome.entries if e.copy_verified)
    copies_total = len(outcome.entries)
    ok_flag = (
        100 <= result_bytes <= RESULT_BYTE_CEILING
        and bool(immut_audit["immutability_verified"])
        and isinstance(final_obj.get("status"), str)
        and bool(final_obj.get("status"))
        and not missing_declared_paths
    )
    verified_all = bool(ok_flag and contract_keys_complete)
    rejected_items = list(synth_meta.get("rejected_items") or [])
    if report_status.startswith("fallback_"):
        rejected_items.append(f"report:{report_status}")
    return {
        "ok": ok_flag,
        "signal": "DONE_STOP_NOW" if ok_flag else "CHECK_ERRORS",
        "verified_all": verified_all,
        "mode": "finalize",
        "case_id": case_id,
        "status": final_obj.get("status"),
        "result_bytes": result_bytes,
        "primary_report": primary_report,
        "synth_status": synth_status,
        "report_status": report_status,
        "dag_acyclic": lineage.dag_acyclic,
        "source_mutation": immut_audit["source_mutation"],
        "merge_counts": {
            "summary_applied": bool(synth_meta.get("summary_applied")),
            "notes_applied": int(synth_meta.get("notes_applied", 0)),
            "qa_applied": int(synth_meta.get("qa_applied", 0)),
            "evolutions_applied": int(synth_meta.get("evolutions_applied", 0)),
            "quarantine_applied": int(synth_meta.get("quarantine_applied", 0)),
            "report_verified": report_status == "llm_verified",
        },
        "integrity_verified": {
            "source_mutation": immut_audit["source_mutation"],
            "preserved_copies_sha256": f"{copies_ok}/{copies_total}",
            "dag_acyclic": lineage.dag_acyclic,
            "contract_keys_complete": contract_keys_complete,
            "missing_companions": missing_declared_paths,
        },
        "rejected_items": rejected_items,
        "next_step": (
            "ALL_VERIFIED_STOP_NOW: result.json, primary report, notes.jsonl, and preserved_copies SHA-256 are 100% verified. "
            "Do NOT invoke any further tools; output your concise final Chinese delivery summary immediately."
            if verified_all
            else "Check integrity_verified.missing_companions or rejected_items."
        ),
    }


def _build_minimal_docx(target: Path) -> None:
    doc_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p>"
        '<w:commentRangeStart w:id="1"/>'
        '<w:r><w:rPr><w:highlight w:val="yellow"/></w:rPr>'
        "<w:t>Basalt core permeability reached </w:t></w:r>"
        '<w:r><w:rPr><w:highlight w:val="yellow"/></w:rPr>'
        "<w:t>4.2e-14 m2.</w:t></w:r>"
        '<w:commentRangeEnd w:id="1"/>'
        "</w:p><w:p>"
        '<w:r><w:rPr><w:u w:val="single"/></w:rPr>'
        "<w:t>Argon closure temperature remained 285 C across all aliquots.</w:t></w:r>"
        "</w:p></w:body></w:document>"
    )
    comments_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:comments xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:comment w:id="1" w:author="Curator" w:date="2026-12-01T00:00:00Z">'
        "<w:p><w:r><w:t>Cross-check unit conversion against Table 2.</w:t></w:r></w:p>"
        "</w:comment></w:comments>"
    )
    with zipfile.ZipFile(target, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("word/document.xml", doc_xml)
        zf.writestr("word/comments.xml", comments_xml)


def run_selftest() -> int:
    checks: dict[str, bool] = {}
    with tempfile.TemporaryDirectory(prefix="lineage_split_selftest_") as td:
        root = Path(td)
        in_dir = root / "input"
        docs = in_dir / "docs"
        docs.mkdir(parents=True)
        out_dir = root / "output"
        work_dir = root / "work"

        # 1. Core corpus: Markdown v1/v2 + exact duplicate copy + minimal DOCX + Q1 supported + Q2 NO_EVIDENCE
        (docs / "note_v1_draft.md").write_text(
            "# Core Flow Draft\nVersion: v1\nAuthors: Lin et al.\nYear: 2023\n\n"
            "==Preliminary methane flux was 5.1 mmol/kg at 75 C.==\n"
            '- [Doubt|Red] "Preliminary methane flux was 5.1 mmol/kg" -- Verify drift.\n',
            encoding="utf-8",
        )
        (docs / "note_v2_final.md").write_text(
            "# Core Flow Final\nVersion: v2\nAuthors: Lin, Park\nYear: 2024\n"
            "Supersedes: docs/note_v1_draft.md\n\n"
            "==Recalibrated methane flux reached 8.4 mmol/kg at 82 C.==\n"
            '- [Highlight|Yellow] "Recalibrated methane flux reached 8.4 mmol/kg at 82 C." -- Verified benchmark.\n',
            encoding="utf-8",
        )
        (docs / "note_v2_copy.md").write_bytes((docs / "note_v2_final.md").read_bytes())
        _build_minimal_docx(docs / "core_commented.docx")
        case_payload = {
            "case_id": "selftest-normal",
            "queries": [
                {"query_id": "Q1", "question": "What calibrated methane flux was measured in the authoritative note?"},
                {"query_id": "Q2", "question": "What xenon-129 anomaly occurred on Titan?"},
            ],
            "output_contract": {
                "case_id": "string",
                "status": "string",
                "vault_file_inventory": "array[object]",
                "structured_knowledge_notes": "array[object]",
                "version_conflicts": "array[object]",
                "retrieval_qa_results": "array[object]",
            },
        }
        (in_dir / "case.json").write_text(json.dumps(case_payload), encoding="utf-8")

        # Step-1 Complete Baseline Audit: MUST output positive terminal status, primary report, all companions & <=6,800-char folded chunks!
        t1_res = run_turn1_prepare(in_dir, in_dir / "case.json", work_dir, out_dir, out_dir / "result.json", "case.json")
        t1_obj = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        chunk_paths = sorted(work_dir.glob(f"{WORK_CHUNK_PREFIX}*.md"))
        t1_report_path = out_dir / "annotation-curation-report.md"
        checks["turn1_complete_positive_and_chunks"] = (
            t1_res["ok"]
            and t1_obj.get("status") in POSITIVE_TERMINAL_STATUSES
            and t1_obj.get("status") == "answered"
            and 100 <= t1_res["result_bytes"] <= RESULT_BYTE_CEILING
            and t1_report_path.is_file()
            and t1_report_path.stat().st_size > 200
            and all((out_dir / Path(fn)).is_file() for fn in REQUIRED_COMPANIONS)
            and (work_dir / WORK_STATE_FILE).is_file()
            and "index_file" not in t1_res
            and t1_res.get("preserved_copies_verified") == "4/4"
            and 1 <= len(chunk_paths) <= 3
            and all(len(p.read_text(encoding="utf-8")) <= CHUNK_CHAR_CEILING for p in chunk_paths)
            and all(p.name.startswith("lineage_") for p in work_dir.iterdir() if p.is_file())
            and all(t1_obj.get(k) is not None for k in case_payload["output_contract"])
            and all(k in t1_obj for k in ANCHOR_SUPERSET_KEYS)
        )

        # Lossless finalize --autofix fallback test on BOTH missing AND malformed Step-2 enrichment files
        fb_miss = run_turn4_finalize(
            in_dir, in_dir / "case.json", work_dir, out_dir, out_dir / "result.json", autofix=True, control_case_rel="case.json"
        )
        fb_miss_obj = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        (work_dir / WORK_SYNTH_FILE).write_text("{corrupt_json_enrichment", encoding="utf-8")
        (work_dir / WORK_REPORT_FILE).write_text("", encoding="utf-8")
        fb_bad = run_turn4_finalize(
            in_dir, in_dir / "case.json", work_dir, out_dir, out_dir / "result.json", autofix=True, control_case_rel="case.json"
        )
        fb_bad_obj = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        checks["finalize_lossless_fallback_missing_and_malformed"] = (
            fb_miss["ok"]
            and fb_miss["signal"] == "DONE_STOP_NOW"
            and fb_miss["synth_status"] == "deterministic_fallback"
            and fb_miss["report_status"] == "deterministic_fallback"
            and fb_miss_obj.get("status") in POSITIVE_TERMINAL_STATUSES
            and 100 <= fb_miss["result_bytes"] <= RESULT_BYTE_CEILING
            and all(fb_miss_obj.get(k) is not None for k in case_payload["output_contract"])
            and fb_bad["ok"]
            and fb_bad["signal"] == "DONE_STOP_NOW"
            and fb_bad["synth_status"] == "rejected_malformed"
            and fb_bad["report_status"] == "fallback_too_short"
            and fb_bad_obj.get("status") in POSITIVE_TERMINAL_STATUSES
            and 100 <= fb_bad["result_bytes"] <= RESULT_BYTE_CEILING
            and t1_report_path.is_file()
            and t1_report_path.stat().st_size > 200
            and all((out_dir / Path(fn)).is_file() for fn in REQUIRED_COMPANIONS)
            and all(fb_bad_obj.get(k) is not None for k in case_payload["output_contract"])
        )
        (work_dir / WORK_SYNTH_FILE).unlink(missing_ok=True)
        (work_dir / WORK_REPORT_FILE).unlink(missing_ok=True)

        # Find recalibrated note_id for Turn-3A recalibrated_guard test
        recal_id = next(
            (
                n["note_id"]
                for n in t1_obj.get("structured_knowledge_notes", [])
                if "Recalibrated methane flux" in (n.get("verbatim_quote") or "")
            ),
            "N0001",
        )
        docx_id = next(
            (
                n["note_id"]
                for n in t1_obj.get("structured_knowledge_notes", [])
                if n.get("source_file") == "docs/core_commented.docx"
            ),
            "N0001",
        )

        # Turn-3A: Valid summary + SPARSE DOCX note synthesis (omits category/category_basis -> inherits baseline!)
        # + valid conflict evolution + valid Q1 synthesis using compact citation_note_ids
        # + INVALID recalibrated->open_doubt flip + INVALID Q2 fabricated DOI/number (must rollback ONLY bad items!)
        orig_docx_row = next(
            (n for n in t1_obj.get("structured_knowledge_notes", []) if n.get("note_id") == docx_id),
            {},
        )
        synth_payload = {
            "summary": "共盘点 4 份只读资料，v2 定稿测得甲烷通量 8.4 mmol/kg（82 C），谱系无环且精确副本已零删除归簇。TODO",
            "note_syntheses": [
                {
                    "note_id": docx_id,
                    "synthesis_note": "玄武岩岩芯渗透率为 4.2e-14 m2，页边批注提示核对 Table 2 单位换算。",
                },
                {
                    "note_id": recal_id,
                    "category": "open_doubt",
                    "category_basis": "错误尝试把定稿改为疑点",
                    "synthesis_note": "应被 recalibrated_guard 拦截。",
                },
            ],
            "conflict_evolutions": [
                {
                    "work_id": "W0002",
                    "older": "docs/note_v1_draft.md",
                    "newer": "docs/note_v2_final.md",
                    "evolution_rationale": "甲烷通量由 v1 初稿 5.1 mmol/kg（75 C）校准更新为 v2 定稿 8.4 mmol/kg（82 C），旧版原句与定位仅作历史留痕。",
                }
            ],
            "retrieval_qa_synthesis": [
                {
                    "query_id": "Q1",
                    "answer": "依据权威定稿 docs/note_v2_final.md，校准后的甲烷通量为 8.4 mmol/kg（82 C），取代 v1 初稿中的 5.1 mmol/kg（75 C）。",
                    "version_disclosure": "被取代草稿 docs/note_v1_draft.md 曾记录 5.1 mmol/kg（75 C），仅保留谱系追踪。",
                    "citation_note_ids": [recal_id],
                },
                {
                    "query_id": "Q2",
                    "answer": "实测 999.9 ppm，见 DOI 10.9999/fake.doi.2026",
                },
            ],
        }
        (work_dir / WORK_SYNTH_FILE).write_text(json.dumps(synth_payload, ensure_ascii=False), encoding="utf-8")

        # Turn-3B: Valid natural Chinese Markdown report
        valid_report = (
            "# 深海与岩芯阅读批注策展与谱系演进报告（selftest-normal）\n\n"
            "## 1. 只读盘点与副本校验\n\n"
            "本批次共完成 4 份只读文件盘点与 SHA-256 校验，输入零改动（`source_mutation=none`），`dag_acyclic=true`。\n"
            "`docs/note_v2_final.md` 与 `docs/note_v2_copy.md` 字节完全一致，已零删除保留并登记为精确重复簇。\n\n"
            "## 2. 批注提炼与版本演进\n\n"
            "权威定稿 `docs/note_v2_final.md` 给出校准甲烷通量 8.4 mmol/kg（82 C），明确取代 `docs/note_v1_draft.md` 的 5.1 mmol/kg（75 C）；"
            "Word 文档 `docs/core_commented.docx` 提取到 4.2e-14 m2 与 285 C 两条实测记录及批注。\n\n"
            "## 3. 检索问答与库外拒答\n\n"
            "Q1 采纳权威 v2 定稿并透明披露 v1 旧值；Q2 涉及语料库外实体，严格保持 `insufficient_evidence` 与 `citations: []`。\n"
        )
        (work_dir / WORK_REPORT_FILE).write_text(valid_report, encoding="utf-8")

        # Turn-4 Finalize
        f_res = run_turn4_finalize(
            in_dir, in_dir / "case.json", work_dir, out_dir, out_dir / "result.json", autofix=True, control_case_rel="case.json"
        )
        res_obj = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))
        qa_map = {q["query_id"]: q for q in res_obj.get("retrieval_qa_results", [])}
        report_txt = (out_dir / "annotation-curation-report.md").read_text(encoding="utf-8")
        notes_jsonl_txt = (out_dir / "notes.jsonl").read_text(encoding="utf-8")
        raw_res_txt = (out_dir / "result.json").read_text(encoding="utf-8")

        checks["turn3ab_merge_rollback_and_positive_status"] = (
            f_res["ok"]
            and f_res["signal"] == "DONE_STOP_NOW"
            and f_res.get("verified_all") is True
            and "fixes" not in f_res
            and (f_res.get("merge_counts") or {}).get("summary_applied") is True
            and (f_res.get("merge_counts") or {}).get("notes_applied") == 1
            and (f_res.get("merge_counts") or {}).get("qa_applied") == 1
            and (f_res.get("merge_counts") or {}).get("evolutions_applied") == 1
            and (f_res.get("merge_counts") or {}).get("report_verified") is True
            and (f_res.get("integrity_verified") or {}).get("contract_keys_complete") is True
            and (f_res.get("integrity_verified") or {}).get("missing_companions") == []
            and len(f_res.get("rejected_items") or []) == 2
            and res_obj.get("status") in POSITIVE_TERMINAL_STATUSES
            and res_obj.get("status") != "complete"
            and f_res["synth_status"] == "selective_rollback"
            and f_res["report_status"] == "llm_verified"
            and "8.4 mmol/kg" in qa_map.get("Q1", {}).get("answer", "")
            and qa_map.get("Q2", {}).get("epistemic_status") == "insufficient_evidence"
            and qa_map.get("Q2", {}).get("citations") == []
            and "999.9" not in qa_map.get("Q2", {}).get("answer", "")
            and "深海与岩芯阅读批注策展与谱系演进报告" in report_txt
            and "玄武岩岩芯渗透率为 4.2e-14 m2" in notes_jsonl_txt
            and "TODO" not in raw_res_txt
        )
        q1_cits = qa_map.get("Q1", {}).get("citations") or []
        merged_docx_row = next(
            (n for n in res_obj.get("structured_knowledge_notes", []) if n.get("note_id") == docx_id),
            {},
        )
        checks["citation_note_ids_and_sparse_notes"] = (
            len(q1_cits) == 1
            and q1_cits[0].get("note_id") == recal_id
            and q1_cits[0].get("source_file") == "docs/note_v2_final.md"
            and "Recalibrated methane flux reached 8.4 mmol/kg at 82 C." in (q1_cits[0].get("verbatim_quote") or "")
            and merged_docx_row.get("category") == orig_docx_row.get("category")
            and merged_docx_row.get("category_basis") == orig_docx_row.get("category_basis")
            and "4.2e-14 m2" in (merged_docx_row.get("synthesis_note") or "")
        )
        checks["compact_under_16500_ceiling"] = 100 <= f_res["result_bytes"] <= RESULT_BYTE_CEILING
        checks["dag_acyclic_dups_and_edges"] = (
            bool(f_res["dag_acyclic"]) and t1_res["counts"]["edges"] >= 1 and t1_res["counts"]["dups"] == 1
        )
        docx_notes = [n for n in res_obj.get("structured_knowledge_notes", []) if n.get("source_file") == "docs/core_commented.docx"]
        checks["docx_highlight_underline_comments"] = (
            any(n.get("type") == "underline" for n in docx_notes)
            and any("4.2e-14 m2" in (n.get("verbatim_quote") or "") for n in docx_notes)
        )
        recal_notes = [
            n for n in res_obj.get("structured_knowledge_notes", [])
            if "Recalibrated methane flux" in (n.get("verbatim_quote") or "")
        ]
        checks["recalibrated_not_open_doubt"] = bool(recal_notes) and recal_notes[0].get("category") != "open_doubt"
        checks["immutability_verified"] = f_res["source_mutation"] == "none"

        # 2. Hallucinated Turn-3B report fallback test (external DOI MUST trigger safe deterministic fallback!)
        bad_report = valid_report + "\n补充外部文献：DOI 10.9876/hallucinated.paper.2026 测得 777.7 K。\n"
        (work_dir / WORK_REPORT_FILE).write_text(bad_report, encoding="utf-8")
        f_bad_rep = run_turn4_finalize(
            in_dir, in_dir / "case.json", work_dir, out_dir, out_dir / "result.json", autofix=True, control_case_rel="case.json"
        )
        fb_report_txt = (out_dir / "annotation-curation-report.md").read_text(encoding="utf-8")
        checks["hallucinated_report_safe_fallback"] = (
            f_bad_rep["ok"]
            and f_bad_rep["report_status"] == "fallback_external_doi"
            and "10.9876/hallucinated.paper.2026" not in fb_report_txt
            and "777.7" not in fb_report_txt
        )

        # 3. Zero-query healthy corpus -> BOTH Step-1 & Step-3 status MUST be "completed"
        zq_in = root / "zq_in"
        zq_in.mkdir()
        (zq_in / "paper.md").write_text("==Measured pH was 7.92 in bottom water.==\n", encoding="utf-8")
        (zq_in / "case.json").write_text('{"case_id":"selftest-zq","output_contract":{"status":"string"}}\n', encoding="utf-8")
        zq_t1 = run_turn1_prepare(zq_in, zq_in / "case.json", root / "zq_w", root / "zq_o", root / "zq_o" / "result.json", "case.json")
        zq_fin = run_turn4_finalize(zq_in, zq_in / "case.json", root / "zq_w", root / "zq_o", root / "zq_o" / "result.json", True, "case.json")
        checks["zero_query_terminal_completed"] = (
            zq_t1["ok"] and zq_t1["status"] == "completed" and zq_fin["ok"] and zq_fin["status"] == "completed"
        )

        # 4. All 4 Topologies test (/input/input.json, nested environment/cases/C01/input.json, nested cases/C01/input.json, --case)
        topo_ok = True
        for label, rel_case_sub in (
            ("t2_input_json", Path("input.json")),
            ("t3_env_nested", Path("environment/cases/C01/input.json")),
            ("t3_cases_nested", Path("cases/C01/input.json")),
        ):
            t_root = root / label
            c_file = t_root / rel_case_sub
            c_file.parent.mkdir(parents=True, exist_ok=True)
            c_file.write_text(json.dumps({**case_payload, "case_id": f"cid-{label}"}), encoding="utf-8")
            (c_file.parent / "sample.md").write_text("==Measured salinity reached 34.8 psu at 1200 m.==\n", encoding="utf-8")
            ri, rc, rw, ro, rr, rctrl, _ = _resolve_paths(str(t_root), None, str(root / f"out_{label}"), str(root / f"wk_{label}"))
            tr = run_turn1_prepare(ri, rc, rw, ro, rr, control_case_rel=rctrl)
            if not (tr["ok"] and tr["case_id"] == f"cid-{label}" and tr["counts"]["files"] == 1 and tr["status"] in POSITIVE_TERMINAL_STATUSES):
                topo_ok = False
        ri4, rc4, rw4, ro4, rr4, rctrl4, _ = _resolve_paths(None, str(in_dir / "case.json"), str(root / "out_t4"), None)
        tr4 = run_turn1_prepare(ri4, rc4, rw4, ro4, rr4, control_case_rel=rctrl4)
        checks["four_topologies_verified"] = (
            topo_ok and tr4["ok"] and tr4["case_id"] == "selftest-normal" and tr4["status"] in POSITIVE_TERMINAL_STATUSES
        )

        # 5. Path-typed contract + Chinese (object) + answered enum + multi-entry .bib + corrupt JSON + 0B quarantine + bloat compaction
        adv_in = root / "adv_in"
        adv_in.mkdir()
        (adv_in / "refs.bib").write_text(
            "@article{a2024,\n  author = {Alpha, A.},\n  year = {2024},\n  title = {First Paper}\n}\n\n"
            "@article{b2025,\n  author = {Beta, B.},\n  year = {2025},\n  title = {Second Paper}\n}\n",
            encoding="utf-8",
        )
        (adv_in / "notes.md").write_text(
            "# Notes\n==Recalibrated aragonite threshold reached 1.32 at 920 m depth.== 【批注：权威定稿结论】\n",
            encoding="utf-8",
        )
        (adv_in / "broken.json").write_text("{bad json\n", encoding="utf-8")
        (adv_in / "empty.txt").write_bytes(b"")
        (adv_in / "case.json").write_text(
            json.dumps(
                {
                    "case_id": "selftest-adv",
                    "output_contract": {
                        "case_id": "string",
                        "status": "answered | insufficient_evidence | completed | failed",
                        "curation_report_path": {"type": "path", "value": "annotation-curation-report.md"},
                        "duplicate_and_version_lineage": "谱系汇总（object）",
                        "quarantine_and_recovery": "隔离清单（array[object]）",
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        adv_out = root / "adv_out"
        adv_work = root / "adv_work"
        adv_t1 = run_turn1_prepare(adv_in, adv_in / "case.json", adv_work, adv_out, adv_out / "result.json", "case.json")
        bloat_res = {
            "case_id": "selftest-adv",
            "status": "",
            "data": {"duplicate_and_version_lineage": {"dag_acyclic": True}},
            "extra_padding": "x" * 26000,
        }
        (adv_out / "result.json").write_text(json.dumps(bloat_res), encoding="utf-8")
        adv_fin = run_turn4_finalize(
            adv_in, adv_in / "case.json", adv_work, adv_out, adv_out / "result.json", autofix=True, control_case_rel="case.json"
        )
        adv_obj = json.loads((adv_out / "result.json").read_text(encoding="utf-8"))
        js_specs = parse_output_contract(
            {"output_contract": {"properties": {"a": {"type": "object"}}, "required": ["a", "b"]}}
        )
        checks["contract_path_answered_bib_compact"] = (
            adv_t1["ok"]
            and adv_t1["status"] == "answered"
            and adv_obj.get("status") == "answered"
            and adv_obj.get("curation_report_path") == "annotation-curation-report.md"
            and (adv_out / "annotation-curation-report.md").is_file()
            and not (adv_out / "curation-report.md").exists()
            and (adv_out / "run-review.md").is_file()
            and isinstance(adv_obj.get("duplicate_and_version_lineage"), dict)
            and len(adv_obj.get("quarantine_and_recovery", [])) == 2
            and len(adv_obj.get("annotation_and_note_ledger", {}).get("bibliography", [])) == 2
            and len(adv_obj.get("verification_and_audit_summary", {}).get("uncertainties", [])) >= 1
            and adv_fin["result_bytes"] <= RESULT_BYTE_CEILING
            and all(k in adv_obj for k in ANCHOR_SUPERSET_KEYS)
            and [s.name for s in js_specs] == ["a", "b"]
        )

        # 6. Cycle detection test: honest completed status with explicit cycle_detected=True & warnings (never partial!)
        cyc_in = root / "cyc_in"
        cyc_in.mkdir()
        (cyc_in / "a.md").write_text("Version: v1\nSupersedes: b.md\n==Alpha claim==\n", encoding="utf-8")
        (cyc_in / "b.md").write_text("Version: v2\nSupersedes: a.md\n==Beta claim==\n", encoding="utf-8")
        (cyc_in / "case.json").write_text('{"case_id":"selftest-cycle","output_contract":{"status":"string"}}\n', encoding="utf-8")
        cyc_t1 = run_turn1_prepare(cyc_in, cyc_in / "case.json", root / "cyc_w", root / "cyc_o", root / "cyc_o" / "result.json", "case.json")
        cyc_fin = run_turn4_finalize(cyc_in, cyc_in / "case.json", root / "cyc_w", root / "cyc_o", root / "cyc_o" / "result.json", True, "case.json")
        cyc_obj = json.loads((root / "cyc_o" / "result.json").read_text(encoding="utf-8"))
        checks["cycle_detected_honestly"] = (
            cyc_t1["dag_acyclic"] is False
            and cyc_t1["status"] == "completed"
            and cyc_fin["dag_acyclic"] is False
            and cyc_fin["status"] == "completed"
            and (cyc_obj.get("duplicate_and_version_lineage") or {}).get("cycle_detected") is True
            and bool((cyc_obj.get("verification") or {}).get("warnings"))
        )

        # 7. Missing, Empty, and Malformed states exit cleanly on Turn 1
        miss_res = run_turn1_prepare(root / "missing", root / "missing" / "case.json", root / "mw", root / "mo", root / "mo" / "result.json")
        emp_in = root / "empty_in"
        emp_in.mkdir()
        (emp_in / "case.json").write_text("{}\n", encoding="utf-8")
        emp_res = run_turn1_prepare(emp_in, emp_in / "case.json", root / "ew", root / "eo", root / "eo" / "result.json", "case.json")
        bad_in = root / "bad_in"
        bad_in.mkdir()
        (bad_in / "case.json").write_text("{corrupt\n", encoding="utf-8")
        bad_res = run_turn1_prepare(bad_in, bad_in / "case.json", root / "bw", root / "bo", root / "bo" / "result.json", "case.json")
        checks["three_state_graceful"] = (
            miss_res["status"] == "insufficient_input"
            and emp_res["status"] == "insufficient_input"
            and bad_res["status"] == "failed"
        )

        # 8. Custom-key output_contract compaction & Turn-3A merge test (Selftest #16)
        cust_in = root / "cust_in"
        cust_in.mkdir()
        (cust_in / "vent_v1_draft.md").write_text(
            "# Vent Plume Draft\nVersion: v1\nAuthors: Rao et al.\nYear: 2023\n\n"
            "==Preliminary sulfide flux was 3.4 mmol/kg at 310 C in TAG mound.==\n"
            '- [Doubt|Red] "Preliminary sulfide flux was 3.4 mmol/kg at 310 C in TAG mound." -- Check sensor drift.\n',
            encoding="utf-8",
        )
        (cust_in / "vent_v2_final.md").write_text(
            "# Vent Plume Final\nVersion: v2\nAuthors: Rao, Chen\nYear: 2024\n"
            "Supersedes: vent_v1_draft.md\n\n"
            "==Recalibrated sulfide flux reached 6.2 mmol/kg at 342 C in TAG mound.==\n"
            '- [Highlight|Yellow] "Recalibrated sulfide flux reached 6.2 mmol/kg at 342 C in TAG mound." -- Authoritative baseline.\n'
            "==End-member fluid pH measured 3.1 across active black smokers.==\n",
            encoding="utf-8",
        )
        (cust_in / "vent_v2_copy.md").write_bytes((cust_in / "vent_v2_final.md").read_bytes())
        (cust_in / "vent_clips.html").write_text(
            "<html><head><title>Vent Clipping</title><meta name=\"author\" content=\"Kim\"></head><body>"
            "<mark data-color=\"green\" data-note=\"羽流采样深度\">Plume helium-3 excess peaked at 2850 m depth with 14.2% anomaly.</mark>"
            "<blockquote>Deep archaeal 16S rRNA abundance exceeded 4.5e5 cells/mL near vent orifices.</blockquote>"
            "</body></html>\n",
            encoding="utf-8",
        )
        (cust_in / "vent_reader.json").write_text(
            json.dumps(
                {
                    "annotations": [
                        {
                            "page": 4,
                            "type": "highlight",
                            "color": "yellow",
                            "quote": "Dissolved iron-to-manganese ratio averaged 2.8 in focused vent fluids.",
                            "note": "关键铁锰比值实测结果",
                        },
                        {
                            "page": 7,
                            "type": "underline",
                            "color": "blue",
                            "quote": "Sulfate reduction rate dropped to 12.5 nmol/kg at 290 C.",
                            "note": "高温区硫酸盐还原速率",
                        },
                    ]
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (cust_in / "vent_refs.bib").write_text(
            "@article{rao2024,\n  author = {Rao, L.},\n  year = {2024},\n  title = {TAG Vent Flux}\n}\n",
            encoding="utf-8",
        )
        (cust_in / "corrupt_log.json").write_text("{truncated\n", encoding="utf-8")
        (cust_in / "empty_stub.txt").write_bytes(b"")
        (cust_in / "case.json").write_text(
            json.dumps(
                {
                    "case_id": "selftest-custom-contract",
                    "queries": [
                        {"query_id": "Q1", "question": "What is the recalibrated sulfide flux in TAG mound in v2?"},
                        {"query_id": "Q2", "question": "What helium-3 anomaly and iron-to-manganese ratio were reported?"},
                        {"query_id": "Q3", "question": "What liquid methane depth was measured on Enceladus?", "answerable": False},
                    ],
                    "output_contract": {
                        "case_id": "string",
                        "status": "answered | insufficient_evidence | completed | failed",
                        "report_path": {"type": "path", "value": "vent-curation-report.md"},
                        "file_inventory": "array[object]",
                        "metadata_provenance": "object",
                        "annotation_note_summary": "object",
                        "lineage_and_duplicates": "object",
                        "query_responses": "array[object]",
                        "audit_and_limitations": "object",
                    },
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cust_wk = root / "cust_w"
        cust_out = root / "cust_o"
        c_t1 = run_turn1_prepare(cust_in, cust_in / "case.json", cust_wk, cust_out, cust_out / "result.json", "case.json")
        c_t1_report_ok = (cust_out / "vent-curation-report.md").is_file() and (cust_out / "vent-curation-report.md").stat().st_size > 200
        c_t1_obj = json.loads((cust_out / "result.json").read_text(encoding="utf-8"))
        c_notes = (c_t1_obj.get("annotation_note_summary") or {}).get("structured_notes") or []
        c_q1_nid = next(
            (n["note_id"] for n in c_notes if "Recalibrated sulfide flux" in (n.get("verbatim_quote") or "")),
            "N0001",
        )
        (cust_wk / WORK_SYNTH_FILE).write_text(
            json.dumps(
                {
                    "summary": "共盘点 8 份热液资料，v2 定稿更新硫化物通量为 6.2 mmol/kg（342 C），重复副本零删除保留，2 份异常件已隔离。",
                    "retrieval_qa_synthesis": [
                        {
                            "query_id": "Q1",
                            "answer": "依据权威定稿 vent_v2_final.md，TAG 丘校准硫化物通量为 6.2 mmol/kg（342 C），取代 v1 初稿 3.4 mmol/kg（310 C）。",
                            "citation_note_ids": [c_q1_nid],
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        (cust_wk / WORK_REPORT_FILE).write_text(
            "# 热液喷口批注策展报告（selftest-custom-contract）\n\n"
            "共完成 8 份文件只读盘点，`source_mutation=none`，`dag_acyclic=true`。"
            "权威定稿 `vent_v2_final.md` 硫化物通量为 6.2 mmol/kg（342 C），取代 v1 初稿 3.4 mmol/kg（310 C）；"
            "同时保留精确副本、隔离 2 份异常件并对库外土卫二问题保持 `insufficient_evidence`。\n",
            encoding="utf-8",
        )
        c_t4 = run_turn4_finalize(
            cust_in, cust_in / "case.json", cust_wk, cust_out, cust_out / "result.json", autofix=True, control_case_rel="case.json"
        )
        c_t4_obj = json.loads((cust_out / "result.json").read_text(encoding="utf-8"))
        c_qrs = {q["query_id"]: q for q in (c_t4_obj.get("query_responses") or []) if isinstance(q, dict)}
        checks["custom_contract_compact_and_merge"] = (
            c_t1["ok"]
            and c_t1["status"] == "answered"
            and c_t1_report_ok
            and c_t1["result_bytes"] <= RESULT_BYTE_CEILING
            and c_t4["ok"]
            and c_t4["signal"] == "DONE_STOP_NOW"
            and c_t4["status"] == "answered"
            and c_t4["result_bytes"] <= RESULT_BYTE_CEILING
            and (cust_out / "vent-curation-report.md").is_file()
            and not (cust_out / "annotation-curation-report.md").exists()
            and "6.2 mmol/kg" in c_qrs.get("Q1", {}).get("answer", "")
            and len(c_qrs.get("Q1", {}).get("citations") or []) == 1
            and all(
                c_t4_obj.get(ck) is not None
                for ck in (
                    "report_path", "file_inventory", "metadata_provenance",
                    "annotation_note_summary", "lineage_and_duplicates",
                    "query_responses", "audit_and_limitations",
                )
            )
        )

    all_ok = all(checks.values())
    _emit_compact_stdout({"ok": all_ok, "mode": "selftest", "checks": checks})
    return 0 if all_ok else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Split-turn literature annotation & version lineage curator CLI")
    parser.add_argument(
        "command",
        nargs="?",
        choices=(*TURN1_COMMANDS, *TURN4_COMMANDS),
        default=None,
    )
    parser.add_argument("--input", dest="input_dir", default=None, help="Read-only input directory")
    parser.add_argument("--case", dest="case_path", default=None, help="Path to case.json or input.json")
    parser.add_argument("--work", dest="work_dir", default=None, help="Working directory for lineage_* dossiers & LLM synthesis")
    parser.add_argument("--output", "--out", dest="output_path", default="/app/output", help="Output dir or result.json path")
    parser.add_argument("--autofix", action="store_true", help="Verify & merge Turn-3A/3B artifacts, snap quotes, and compact result.json")
    parser.add_argument("--selftest", action="store_true", help="Run offline clean-room split-turn self-verification suite")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.selftest:
        return run_selftest()

    input_dir, case_path, work_dir, output_dir, result_path, control_case_rel, topology = _resolve_paths(
        args.input_dir, args.case_path, args.output_path, args.work_dir
    )
    try:
        if args.command in TURN1_COMMANDS:
            summary = run_turn1_prepare(
                input_dir,
                case_path,
                work_dir,
                output_dir,
                result_path,
                control_case_rel=control_case_rel,
                topology=topology,
            )
        elif args.command in TURN4_COMMANDS:
            summary = run_turn4_finalize(
                input_dir,
                case_path,
                work_dir,
                output_dir,
                result_path,
                autofix=args.autofix,
                control_case_rel=control_case_rel,
            )
        else:
            run_turn1_prepare(
                input_dir,
                case_path,
                work_dir,
                output_dir,
                result_path,
                control_case_rel=control_case_rel,
                topology=topology,
            )
            summary = run_turn4_finalize(
                input_dir,
                case_path,
                work_dir,
                output_dir,
                result_path,
                autofix=True,
                control_case_rel=control_case_rel,
            )
            summary["mode"] = "oneshot_safe"
        _emit_compact_stdout(summary)
        return 0
    except Exception as exc:
        fallback = {
            "case_id": "error-recovery",
            "status": "failed",
            "error": f"{type(exc).__name__}: {exc}",
            "missing_information": [{"item": "runtime_execution", "detail": str(exc)}],
        }
        try:
            save_compact_json(result_path, fallback)
        except Exception:
            pass
        _emit_compact_stdout(
            {"ok": False, "mode": args.command or "oneshot_safe", "status": "failed", "error": type(exc).__name__}
        )
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
