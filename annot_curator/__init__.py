"""Clean-room offline literature annotation curation and retrieval engine."""

from __future__ import annotations

__version__ = "1.0.0"

from .annot_parsers import AnnotationRecord, CarrierDispatchParser
from .contract_audit import ContractAuditor, emit_degraded_result, run_full_selftest
from .corpus_vault import CorpusFileRecord, CorpusVaultScanner
from .lineage_graph import KnowledgeCuratorPipeline

__all__ = [
    "__version__",
    "AnnotationRecord",
    "CarrierDispatchParser",
    "ContractAuditor",
    "CorpusFileRecord",
    "CorpusVaultScanner",
    "KnowledgeCuratorPipeline",
    "emit_degraded_result",
    "run_full_selftest",
]
