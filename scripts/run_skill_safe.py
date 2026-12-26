#!/usr/bin/env python3
"""Unified non-blocking CLI & 3-state wrapper for margin-lineage-keeper (always exits 0 on ingest/finalize/3-state)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.dont_write_bytecode = True

PKG_DIR = Path(__file__).resolve().parents[1]
if str(PKG_DIR) not in sys.path:
    sys.path.insert(0, str(PKG_DIR))

from marginkit.curator import emit_degraded_result, run_finalize, run_ingest, run_selftest  # noqa: E402


def _parse_cli(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="run_skill_safe.py",
        description="离线科研批注整理与谱系维护统一入口（ingest / finalize / --selftest / --case 三态模式）。",
    )
    parser.add_argument("action", nargs="?", choices=("ingest", "finalize", "selftest"), default=None)
    parser.add_argument("--input", "--in", dest="input_dir", default="/input")
    parser.add_argument("--work", dest="work_dir", default="/app/work")
    parser.add_argument("--output", "--out", dest="output_target", default="/app/output")
    parser.add_argument("--case", dest="case_path", default="")
    parser.add_argument("--autofix", action="store_true")
    parser.add_argument("--selftest", action="store_true")
    return parser.parse_args(argv)


def _run_three_state(case_arg: str, output_target: str, work_arg: str) -> int:
    out_p = Path(output_target)
    out_dir = out_p.parent if out_p.suffix.lower() == ".json" else out_p
    out_json = out_p if out_p.suffix.lower() == ".json" else (out_dir / "result.json")
    wk_dir = Path(work_arg) if (work_arg and work_arg != "/app/work") else (out_dir / "_marginkit_work")
    out_dir.mkdir(parents=True, exist_ok=True)
    wk_dir.mkdir(parents=True, exist_ok=True)

    cpath = Path(case_arg)
    in_dir = cpath.parent if cpath.suffix.lower() == ".json" else cpath
    case_file = cpath if cpath.suffix.lower() == ".json" else (in_dir / "case.json")

    if not case_file.is_file() or not in_dir.is_dir():
        rep = emit_degraded_result(in_dir, wk_dir, out_dir, reason="missing_case_or_input_dir")
    else:
        try:
            raw = case_file.read_text(encoding="utf-8-sig").strip()
            parsed = json.loads(raw) if raw else {}
        except Exception as exc:  # noqa: BLE001
            parsed = {}
            rep = emit_degraded_result(in_dir, wk_dir, out_dir, reason=f"corrupt_case:{type(exc).__name__}")
        else:
            if not isinstance(parsed, dict) or not parsed:
                rep = emit_degraded_result(in_dir, wk_dir, out_dir, reason="empty_case_json")
            else:
                run_ingest(in_dir, wk_dir, out_dir)
                rep = run_finalize(in_dir, wk_dir, out_dir, autofix=True)

    default_res = out_dir / "result.json"
    if out_json != default_res and default_res.is_file():
        out_json.write_text(default_res.read_text(encoding="utf-8"), encoding="utf-8")
    print(json.dumps(rep, ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    args = _parse_cli(argv)
    if args.selftest or args.action == "selftest":
        report = run_selftest()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("ok") else 1

    try:
        if args.case_path:
            return _run_three_state(args.case_path, args.output_target, args.work_dir)

        in_dir, wk_dir, out_dir = Path(args.input_dir), Path(args.work_dir), Path(args.output_target)
        match args.action:
            case "ingest":
                rep = run_ingest(in_dir, wk_dir, out_dir)
                print(json.dumps(rep, ensure_ascii=False, indent=2))
                return 0
            case "finalize":
                rep = run_finalize(in_dir, wk_dir, out_dir, autofix=bool(args.autofix))
                print(json.dumps(rep, ensure_ascii=False, indent=2))
                return 0
            case _:
                return _run_three_state(str(in_dir / "case.json"), args.output_target, args.work_dir)
    except Exception as exc:  # noqa: BLE001
        out_p = Path(args.output_target)
        out_dir = out_p.parent if out_p.suffix.lower() == ".json" else out_p
        wk_dir = Path(args.work_dir) if args.work_dir else (out_dir / "_marginkit_work")
        deg = emit_degraded_result(Path(args.input_dir), wk_dir, out_dir, reason=f"runtime_exception:{type(exc).__name__}")
        print(json.dumps(deg, ensure_ascii=False))
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
