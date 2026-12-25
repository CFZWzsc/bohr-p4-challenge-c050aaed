#!/usr/bin/env python3
"""Command-line entry for the clean-room literature annotation curator (harvest / audit / selftest)."""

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


def _input_has_files(in_dir: Path) -> bool:
    return in_dir.is_dir() and any(p.is_file() for p in in_dir.rglob("*"))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="annot_curator_cli.py",
        description="离线科研文献批注整理与知识沉淀命令行工具（harvest / audit / selftest）。",
    )
    parser.add_argument("--selftest", action="store_true", help="运行 8 项内置离线自检用例。")
    sub = parser.add_subparsers(dest="subcmd")

    p_h = sub.add_parser("harvest", help="阶段 1：盘点、无损副本、多载体批注抽取、DAG 版本归并与索引生成。")
    p_h.add_argument("--input", dest="input_dir", default="/input")
    p_h.add_argument("--work", dest="work_dir", default="/app/work")
    p_h.add_argument("--output", dest="output_dir", default="/app/output")

    p_a = sub.add_parser("audit", help="阶段 2：非阻塞契约核验、自动提升根键、引文对齐与 <=22.5 KB 无损压缩。")
    p_a.add_argument("--input", dest="input_dir", default="/input")
    p_a.add_argument("--work", dest="work_dir", default="/app/work")
    p_a.add_argument("--output", dest="output_dir", default="/app/output")
    p_a.add_argument("--autofix", action="store_true", help="开启自动修复（根键提升、状态映射、引文对齐、无损压缩）。")

    sub.add_parser("selftest", help="运行 8 项内置离线自检用例。")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.selftest or args.subcmd == "selftest":
        report = run_full_selftest()
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0 if report.get("ok") else 1

    if args.subcmd == "harvest":
        in_dir, wk_dir, out_dir = Path(args.input_dir), Path(args.work_dir), Path(args.output_dir)
        if not _input_has_files(in_dir):
            deg = emit_degraded_result(in_dir, wk_dir, out_dir, reason="missing_or_empty_input")
            print(json.dumps(deg, ensure_ascii=False, indent=2))
            return 0
        summary = KnowledgeCuratorPipeline(in_dir, wk_dir, out_dir).run()
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    if args.subcmd == "audit":
        in_dir, wk_dir, out_dir = Path(args.input_dir), Path(args.work_dir), Path(args.output_dir)
        if not _input_has_files(in_dir):
            deg = emit_degraded_result(in_dir, wk_dir, out_dir, reason="missing_or_empty_input")
            print(json.dumps(deg, ensure_ascii=False, indent=2))
            return 0
        res = ContractAuditor(in_dir, wk_dir, out_dir).audit(autofix=bool(args.autofix))
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("ok") else 1

    print(json.dumps({"error": "请指定子命令：harvest / audit / selftest"}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
