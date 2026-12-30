#!/usr/bin/env python3
"""Unified CLI entrypoint for literature annotation harvesting, lineage DAG curation, and contract verification."""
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

from annot_lineage_engine import RESULT_BYTE_CEILING, STDOUT_BYTE_CEILING  # noqa: E402
from annot_lineage_engine.carrier_harvester import VaultHarvester  # noqa: E402
from annot_lineage_engine.dag_reconciler import InputImmutabilityAuditor, LineageDagEngine  # noqa: E402
from annot_lineage_engine.ledger_verifier import (  # noqa: E402
    ContractLedgerCompiler,
    align_status_to_enum,
    collect_declared_report_paths,
    compute_honest_status,
    parse_output_contract,
    persist_harvest_state,
    save_compact_json,
    verify_input_immutability,
    write_companion_artifacts,
)
from annot_lineage_engine.quote_coalescer import QuoteCoalescerEngine, write_work_briefs  # noqa: E402


def _emit_compact_stdout(summary: dict[str, Any]) -> None:
    raw = json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
    if len(raw.encode("utf-8")) > STDOUT_BYTE_CEILING:
        trimmed = {
            "ok": summary.get("ok"),
            "mode": summary.get("mode"),
            "case_id": summary.get("case_id"),
            "status": summary.get("status"),
            "result_bytes": summary.get("result_bytes"),
            "counts": summary.get("counts"),
        }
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


def _resolve_paths(
    input_arg: str | None,
    case_arg: str | None,
    output_arg: str,
    work_arg: str | None,
) -> tuple[Path, Path, Path, Path, Path]:
    if case_arg:
        case_path = Path(case_arg)
        input_dir = Path(input_arg) if input_arg else case_path.parent
    else:
        input_dir = Path(input_arg or "/input")
        case_path = input_dir / "case.json"

    out_raw = Path(output_arg)
    if out_raw.suffix.lower() == ".json":
        result_path = out_raw
        output_dir = out_raw.parent
    else:
        output_dir = out_raw
        result_path = output_dir / "result.json"

    work_dir = Path(work_arg) if work_arg else (output_dir / ".curation_work")
    return input_dir, case_path, work_dir, output_dir, result_path


def run_harvest(
    input_dir: Path,
    case_path: Path,
    work_dir: Path,
    output_dir: Path,
    result_path: Path,
) -> dict[str, Any]:
    case_obj, case_flag, case_id = _load_case_json(case_path)
    pre_snapshot = InputImmutabilityAuditor.capture_snapshot(input_dir)

    harvester = VaultHarvester(input_dir, output_dir)
    outcome = harvester.harvest(case_obj)

    lineage = LineageDagEngine(outcome).reconcile()
    bundle = QuoteCoalescerEngine(outcome, lineage).synthesize(case_obj)
    immut_audit = InputImmutabilityAuditor.verify_snapshot(input_dir, pre_snapshot)

    specs = parse_output_contract(case_obj)
    extra_reports = collect_declared_report_paths(specs)
    status_spec = next((s for s in specs if s.name == "status"), None)
    status_enum = status_spec.enum_values if status_spec else ()

    raw_status, status_reason = compute_honest_status(
        case_flag, outcome, lineage, bool(immut_audit["immutability_verified"]), status_enum=status_enum
    )
    status = align_status_to_enum(raw_status, status_enum)
    write_companion_artifacts(
        output_dir,
        case_id,
        status,
        status_reason,
        outcome,
        lineage,
        bundle,
        immut_audit,
        extra_report_paths=extra_reports,
    )
    write_work_briefs(work_dir, case_id, status, outcome, lineage, bundle)
    persist_harvest_state(work_dir, case_id, case_flag, pre_snapshot, outcome, lineage, bundle)

    compiler = ContractLedgerCompiler(case_id, case_obj, case_flag, outcome, lineage, bundle, immut_audit)
    result_obj = compiler.compile_fresh_result()
    result_bytes = save_compact_json(result_path, result_obj)

    return {
        "ok": True,
        "mode": "harvest",
        "case_id": case_id,
        "status": result_obj.get("status"),
        "result_path": str(result_path),
        "result_bytes": result_bytes,
        "dag_acyclic": lineage.dag_acyclic,
        "source_mutation": immut_audit["source_mutation"],
        "counts": {
            "files": len(outcome.entries),
            "annotations": len(outcome.anchors),
            "canonical_quotes": len(bundle.canonical_quotes),
            "notes": len(bundle.notes),
            "links": len(bundle.links),
            "version_edges": len(lineage.edges),
            "duplicates": len(lineage.duplicate_groups),
            "queries": len(bundle.qa_results),
            "skipped": len(outcome.skipped),
            "unresolved": len(outcome.unresolved),
        },
    }


def run_finalize(
    input_dir: Path,
    case_path: Path,
    work_dir: Path,
    output_dir: Path,
    result_path: Path,
    autofix: bool,
) -> dict[str, Any]:
    case_obj, case_flag, case_id = _load_case_json(case_path)
    immut_audit = verify_input_immutability(input_dir, work_dir)

    harvester = VaultHarvester(input_dir, output_dir)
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
    if autofix or existing is None:
        final_obj, fixes = compiler.autofix_existing_result(existing)
    else:
        final_obj, fixes = existing, []

    specs = parse_output_contract(case_obj)
    extra_reports = collect_declared_report_paths(specs)
    status_spec = next((s for s in specs if s.name == "status"), None)
    status_enum = status_spec.enum_values if status_spec else ()
    raw_status, status_reason = compute_honest_status(
        case_flag, outcome, lineage, bool(immut_audit["immutability_verified"]), status_enum=status_enum
    )
    status = align_status_to_enum(raw_status, status_enum)
    write_companion_artifacts(
        output_dir,
        case_id,
        status,
        status_reason,
        outcome,
        lineage,
        bundle,
        immut_audit,
        extra_report_paths=extra_reports,
    )
    result_bytes = save_compact_json(result_path, final_obj)

    missing_declared_paths = [rp for rp in extra_reports if not (output_dir / Path(rp)).is_file()]
    ok_flag = (
        result_bytes <= RESULT_BYTE_CEILING
        and bool(immut_audit["immutability_verified"])
        and isinstance(final_obj.get("status"), str)
        and bool(final_obj.get("status"))
        and not missing_declared_paths
    )
    return {
        "ok": ok_flag,
        "mode": "finalize",
        "case_id": case_id,
        "status": final_obj.get("status"),
        "result_bytes": result_bytes,
        "byte_ceiling": RESULT_BYTE_CEILING,
        "dag_acyclic": lineage.dag_acyclic,
        "source_mutation": immut_audit["source_mutation"],
        "missing_declared_paths": missing_declared_paths,
        "fixes": fixes[:10],
        "counts": {
            "files": len(outcome.entries),
            "notes": len(bundle.notes),
            "queries": len(bundle.qa_results),
            "skipped": len(outcome.skipped),
            "unresolved": len(outcome.unresolved),
        },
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
    with tempfile.TemporaryDirectory(prefix="annot_lineage_selftest_") as td:
        root = Path(td)
        in_dir = root / "input"
        docs = in_dir / "docs"
        docs.mkdir(parents=True)
        out_dir = root / "output"
        work_dir = root / "work"

        # 1. Markdown with ==...== AND [Type|Color] AND Key:Value headers + Supersedes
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
        # 2. Exact byte-duplicate copy to verify Union-Find & duplicate retention
        (docs / "note_v2_copy.md").write_bytes((docs / "note_v2_final.md").read_bytes())
        # 3. Minimal DOCX with word/comments.xml + w:highlight (split runs) + w:u (underline)
        _build_minimal_docx(docs / "core_commented.docx")
        # 4. case.json with Q1 (supported) + Q2 (NO_EVIDENCE)
        (in_dir / "case.json").write_text(
            json.dumps(
                {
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
            ),
            encoding="utf-8",
        )

        h_res = run_harvest(in_dir, in_dir / "case.json", work_dir, out_dir, out_dir / "result.json")
        f_res = run_finalize(in_dir, in_dir / "case.json", work_dir, out_dir, out_dir / "result.json", autofix=True)
        res_obj = json.loads((out_dir / "result.json").read_text(encoding="utf-8"))

        checks["normal_status_complete"] = res_obj.get("status") == "complete"
        checks["compact_under_ceiling"] = f_res["result_bytes"] <= RESULT_BYTE_CEILING
        checks["dag_acyclic_and_edges"] = bool(f_res["dag_acyclic"]) and h_res["counts"]["version_edges"] >= 1
        checks["dup_cluster_detected"] = h_res["counts"]["duplicates"] == 1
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
        qa_map = {q["query_id"]: q for q in res_obj.get("retrieval_qa_results", [])}
        checks["q1_supported_q2_no_evidence"] = (
            qa_map.get("Q1", {}).get("epistemic_status") == "supported"
            and qa_map.get("Q2", {}).get("epistemic_status") == "insufficient_evidence"
            and qa_map.get("Q2", {}).get("citations") == []
        )
        checks["immutability_verified"] = f_res["source_mutation"] == "none"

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
                        "status": "answered | insufficient_evidence | partial | failed",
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
        run_harvest(adv_in, adv_in / "case.json", adv_work, adv_out, adv_out / "result.json")
        # Inject bloated non-contract field & misnested key to test hoisting + compaction
        bloat_res = {
            "case_id": "selftest-adv",
            "status": "partial",
            "data": {"duplicate_and_version_lineage": {"dag_acyclic": True}},
            "extra_padding": "x" * 26000,
        }
        (adv_out / "result.json").write_text(json.dumps(bloat_res), encoding="utf-8")
        adv_fin = run_finalize(adv_in, adv_in / "case.json", adv_work, adv_out, adv_out / "result.json", autofix=True)
        adv_obj = json.loads((adv_out / "result.json").read_text(encoding="utf-8"))
        js_specs = parse_output_contract(
            {"output_contract": {"properties": {"a": {"type": "object"}}, "required": ["a", "b"]}}
        )
        checks["contract_path_answered_bib_compact"] = (
            adv_obj.get("status") == "answered"
            and adv_obj.get("curation_report_path") == "annotation-curation-report.md"
            and (adv_out / "annotation-curation-report.md").is_file()
            and (adv_out / "run-review.md").is_file()
            and isinstance(adv_obj.get("duplicate_and_version_lineage"), dict)
            and len(adv_obj.get("quarantine_and_recovery", [])) == 2
            and adv_fin["result_bytes"] <= RESULT_BYTE_CEILING
            and [s.name for s in js_specs] == ["a", "b"]
        )

        # 6. Cycle detection test
        cyc_in = root / "cyc_in"
        cyc_in.mkdir()
        (cyc_in / "a.md").write_text("Version: v1\nSupersedes: b.md\n==Alpha claim==\n", encoding="utf-8")
        (cyc_in / "b.md").write_text("Version: v2\nSupersedes: a.md\n==Beta claim==\n", encoding="utf-8")
        (cyc_in / "case.json").write_text('{"case_id":"selftest-cycle","output_contract":{"status":"string"}}\n', encoding="utf-8")
        cyc_res = run_harvest(cyc_in, cyc_in / "case.json", root / "cyc_w", root / "cyc_o", root / "cyc_o" / "result.json")
        checks["cycle_detected_honestly"] = (cyc_res["dag_acyclic"] is False) and (cyc_res["status"] == "partial")

        # 7. Missing & Empty states exit cleanly
        miss_res = run_harvest(root / "missing", root / "missing" / "case.json", root / "mw", root / "mo", root / "mo" / "result.json")
        emp_in = root / "empty_in"
        emp_in.mkdir()
        (emp_in / "case.json").write_text("{}\n", encoding="utf-8")
        emp_res = run_harvest(emp_in, emp_in / "case.json", root / "ew", root / "eo", root / "eo" / "result.json")
        checks["three_state_graceful"] = (
            miss_res["status"] == "insufficient_input" and emp_res["status"] == "insufficient_input"
        )

    all_ok = all(checks.values())
    _emit_compact_stdout({"ok": all_ok, "mode": "selftest", "checks": checks})
    return 0 if all_ok else 1


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Literature annotation & version lineage curator CLI")
    parser.add_argument("command", nargs="?", choices=("harvest", "finalize", "audit"), default=None)
    parser.add_argument("--input", dest="input_dir", default=None, help="Read-only input directory")
    parser.add_argument("--case", dest="case_path", default=None, help="Path to case.json")
    parser.add_argument("--work", dest="work_dir", default=None, help="Working directory for briefs & snapshots")
    parser.add_argument("--output", "--out", dest="output_path", default="/app/output", help="Output dir or result.json path")
    parser.add_argument("--autofix", action="store_true", help="Autofix contract alignment, quotes, and byte budget")
    parser.add_argument("--selftest", action="store_true", help="Run offline clean-room self-verification suite")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.selftest:
        return run_selftest()

    input_dir, case_path, work_dir, output_dir, result_path = _resolve_paths(
        args.input_dir, args.case_path, args.output_path, args.work_dir
    )
    try:
        if args.command == "harvest":
            summary = run_harvest(input_dir, case_path, work_dir, output_dir, result_path)
        elif args.command in {"finalize", "audit"}:
            summary = run_finalize(input_dir, case_path, work_dir, output_dir, result_path, autofix=args.autofix)
        else:
            # Direct one-shot mode (--case / --input): harvest + finalize autofix
            run_harvest(input_dir, case_path, work_dir, output_dir, result_path)
            summary = run_finalize(input_dir, case_path, work_dir, output_dir, result_path, autofix=True)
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
        save_compact_json(result_path, fallback)
        _emit_compact_stdout({"ok": False, "mode": args.command or "oneshot_safe", "status": "failed", "error": type(exc).__name__})
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
