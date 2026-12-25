#!/usr/bin/env python3
"""Three-state safe wrapper (--case/--output) for offline smoke checks and standalone runs."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True

PKG_ROOT = Path(__file__).resolve().parents[1]
if str(PKG_ROOT) not in sys.path:
    sys.path.insert(0, str(PKG_ROOT))

from annot_curator import (  # noqa: E402
    ContractAuditor,
    KnowledgeCuratorPipeline,
    emit_degraded_result,
    run_full_selftest,
)


def _resolve_input_dir(case_arg: str) -> tuple[Path, bool]:
    p = Path(case_arg)
    if p.is_file():
        return p.parent, True
    if p.is_dir():
        return p, (p / "case.json").is_file()
    return p.parent, False


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Safe 3-state wrapper for literature annotation curation.")
    ap.add_argument("--case", "--input", "--in", dest="case_path", default="/input/case.json")
    ap.add_argument("--output", "--out", dest="output_path", default="/app/output/result.json")
    ap.add_argument("--work", dest="work_dir", default="")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args(argv)

    if args.selftest:
        rep = run_full_selftest()
        print(json.dumps(rep, ensure_ascii=False, indent=2))
        return 0 if rep.get("ok") else 1

    out_arg = Path(args.output_path)
    out_dir = out_arg if out_arg.suffix.lower() != ".json" else out_arg.parent
    out_json = out_dir / "result.json" if out_arg.suffix.lower() != ".json" else out_arg
    wk_dir = Path(args.work_dir) if args.work_dir else (out_dir / "_work_safe")
    out_dir.mkdir(parents=True, exist_ok=True)
    wk_dir.mkdir(parents=True, exist_ok=True)

    try:
        in_dir, case_exists = _resolve_input_dir(args.case_path)
        if not case_exists or not in_dir.is_dir():
            deg = emit_degraded_result(in_dir, wk_dir, out_dir, reason="missing_case_or_input_dir")
            if out_json != out_dir / "result.json":
                out_json.write_text((out_dir / "result.json").read_text(encoding="utf-8"), encoding="utf-8")
            print(json.dumps(deg, ensure_ascii=False))
            return 0

        raw_case = (in_dir / "case.json").read_text(encoding="utf-8-sig").strip()
        parsed_case = json.loads(raw_case) if raw_case else {}
        if not isinstance(parsed_case, dict) or not parsed_case:
            deg = emit_degraded_result(in_dir, wk_dir, out_dir, reason="empty_case_json")
            if out_json != out_dir / "result.json":
                out_json.write_text((out_dir / "result.json").read_text(encoding="utf-8"), encoding="utf-8")
            print(json.dumps(deg, ensure_ascii=False))
            return 0

        KnowledgeCuratorPipeline(in_dir, wk_dir, out_dir).run()
        aud = ContractAuditor(in_dir, wk_dir, out_dir).audit(autofix=True)
        if out_json != out_dir / "result.json":
            out_json.write_text((out_dir / "result.json").read_text(encoding="utf-8"), encoding="utf-8")
        print(json.dumps(aud, ensure_ascii=False))
        return 0
    except Exception as exc:  # noqa: BLE001
        deg = emit_degraded_result(Path(args.case_path).parent, wk_dir, out_dir, reason=f"runtime_exception:{type(exc).__name__}")
        if out_json != out_dir / "result.json" and (out_dir / "result.json").is_file():
            out_json.write_text((out_dir / "result.json").read_text(encoding="utf-8"), encoding="utf-8")
        print(json.dumps(deg, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
