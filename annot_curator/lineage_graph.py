"""Union-Find dedup, Kahn DAG version reconciliation, structured notes, knowledge graph, and retrieval index."""

from __future__ import annotations

import csv
import difflib
import json
import re
from collections import defaultdict, deque
from pathlib import Path
from typing import Any

from .annot_parsers import AnnotationRecord, CarrierDispatchParser
from .corpus_vault import CorpusFileRecord, CorpusVaultScanner

REV_TOKEN_RE = re.compile(
    r"(?:^|[_\-\s.])(v\d+(?:\.\d+)?|rev\d*|r\d+|draft|preprint|final|revised|published|copy|dup|alias)(?:$|[_\-\s.])",
    re.I,
)
REV_RANK: dict[str, int] = {
    "draft": 10,
    "preprint": 15,
    "v1": 20,
    "r1": 20,
    "rev1": 20,
    "v2": 30,
    "r2": 30,
    "rev2": 30,
    "v3": 40,
    "revised": 45,
    "final": 60,
    "published": 70,
}

STOPWORDS_EN = {
    "that", "this", "with", "from", "were", "have", "been", "they", "their", "them",
    "into", "also", "such", "than", "then", "when", "what", "which", "where", "while",
    "about", "after", "before", "between", "under", "over", "each", "more", "most",
    "some", "only", "very", "used", "using", "note", "file", "page", "paper", "study",
    "data", "value", "values", "result", "results", "based", "reported", "found",
    "measured", "measured", "shown", "shows", "show", "does", "should", "could", "would",
}

NOTE_CUES: list[tuple[str, tuple[str, ...]]] = [
    ("question", ("?", "？", "为什么", "是否", "如何", "待查", "疑问", "why", "how", "whether", "unknown")),
    ("to_verify", ("待验证", "存疑", "不确定", "疑似", "核实", "需复核", "unclear", "verify", "suspect", "maybe", "perhaps", "tentative")),
    ("method", ("方法", "实验", "采样", "仪器", "校准", "测年", "算法", "步骤", "method", "protocol", "assay", "calibration", "model", "measured")),
    ("reusable", ("可复用", "建议", "复用", "模板", "推荐", "适用", "reusable", "recommend", "reuse", "workflow")),
    ("conclusion", ("表明", "说明", "因此", "结论", "揭示", "证实", "显著", "conclude", "suggest", "indicate", "demonstrate", "therefore", "confirm")),
]

EN_TOKEN_RE = re.compile(r"[a-z][a-z0-9\-]{2,}")
CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


class DisjointCluster:
    """Path-compressed Union-Find structure for exact duplicate & alias grouping."""

    def __init__(self, items: list[str]) -> None:
        self._parent = {x: x for x in items}
        self._rank = {x: 0 for x in items}

    def find(self, x: str) -> str:
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        curr = x
        while self._parent[curr] != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    def union(self, a: str, b: str) -> None:
        if a not in self._parent or b not in self._parent:
            return
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return
        if self._rank[ra] < self._rank[rb]:
            ra, rb = rb, ra
        self._parent[rb] = ra
        if self._rank[ra] == self._rank[rb]:
            self._rank[ra] += 1

    def groups(self) -> list[list[str]]:
        buckets: dict[str, list[str]] = defaultdict(list)
        for item in sorted(self._parent):
            buckets[self.find(item)].append(item)
        return [sorted(members) for members in buckets.values() if len(members) > 1]


def tokenize_bilingual(text: str) -> list[str]:
    low = (text or "").lower()
    terms: list[str] = []
    for tok in EN_TOKEN_RE.findall(low):
        if tok not in STOPWORDS_EN and not tok.isdigit():
            terms.append(tok)
    for run in CJK_RUN_RE.findall(text or ""):
        if len(run) <= 3:
            terms.append(run)
        else:
            for i in range(len(run) - 1):
                terms.append(run[i : i + 2])
    return terms


def distinctive_terms(text: str, limit: int = 8) -> list[str]:
    uniq = set(tokenize_bilingual(text))
    ranked = sorted(uniq, key=lambda t: (-len(t), t))
    return ranked[:limit]


def _stem_family_and_rev(rel_path: str) -> tuple[str, int, bool]:
    p = Path(rel_path)
    stem = p.stem.lower()
    ext = p.suffix.lower()
    has_marker = False
    best_rank = 0
    for m in REV_TOKEN_RE.finditer(stem):
        tok = m.group(1).lower()
        has_marker = True
        if tok in REV_RANK:
            best_rank = max(best_rank, REV_RANK[tok])
        elif tok.startswith("v") and tok[1:].replace(".", "").isdigit():
            best_rank = max(best_rank, int(float(tok[1:]) * 10) + 10)
    cleaned = REV_TOKEN_RE.sub(" ", stem)
    cleaned = re.sub(r"[_\-\s]+", "_", cleaned).strip("_")
    return f"{cleaned}{ext}", best_rank, has_marker


def _classify_note(quote: str | None, note: str | None) -> tuple[str, str]:
    merged = f"{quote or ''} {note or ''}".strip()
    low = merged.lower()
    for category, cues in NOTE_CUES:
        for cue in cues:
            if cue in low:
                return category, f"cue:{cue}"
    return "unclassified", "no_cue"


def _resolve_doc_ref(ref: str, all_rels: list[str]) -> str | None:
    norm = ref.replace("\\", "/").strip().lstrip("./")
    if norm in all_rels:
        return norm
    base = Path(norm).name
    matches = [r for r in all_rels if Path(r).name == base]
    return matches[0] if len(matches) == 1 else None


class KnowledgeCuratorPipeline:
    """Orchestrates Stage-1 harvest: inventory, SHA-256 vault copies, DAG lineage, notes, graph, index, brief."""

    def __init__(self, input_dir: Path, work_dir: Path, output_dir: Path) -> None:
        self.input_dir = input_dir.resolve()
        self.work_dir = work_dir.resolve()
        self.output_dir = output_dir.resolve()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.output_dir.mkdir(parents=True, exist_ok=True)

    def _load_case(self) -> tuple[dict[str, Any], str | None]:
        case_path = self.input_dir / "case.json"
        if not case_path.is_file():
            return {}, "missing_case_json"
        try:
            obj = json.loads(case_path.read_text(encoding="utf-8-sig"))
            return (obj if isinstance(obj, dict) else {}), (None if isinstance(obj, dict) else "invalid_case_root")
        except Exception as exc:  # noqa: BLE001
            return {}, f"corrupt_case_json:{type(exc).__name__}"

    def _collect_queries(self, case_obj: dict[str, Any]) -> list[dict[str, Any]]:
        raw_q = case_obj.get("queries") or case_obj.get("questions") or case_obj.get("searches") or []
        out: list[dict[str, Any]] = []
        if isinstance(raw_q, list):
            for idx, item in enumerate(raw_q, start=1):
                if isinstance(item, str) and item.strip():
                    out.append({"query_id": f"Q{idx}", "question": item.strip()})
                elif isinstance(item, dict):
                    qid = str(item.get("query_id") or item.get("id") or f"Q{idx}")
                    qtxt = str(item.get("question") or item.get("query") or item.get("text") or "").strip()
                    if qtxt:
                        out.append({"query_id": qid, "question": qtxt, "meta": item})
        return out

    def _reconcile_duplicates_and_versions(
        self,
        records: list[CorpusFileRecord],
        case_obj: dict[str, Any],
        sidecar_directives: list[dict[str, Any]],
    ) -> dict[str, Any]:
        all_rels = [r.source_rel for r in records]
        rec_by_rel = {r.source_rel: r for r in records}
        uf = DisjointCluster(all_rels)

        # 1. Exact SHA-256 duplicate grouping (non-empty, non-truncated readable files only)
        by_sha: dict[str, list[str]] = defaultdict(list)
        for rec in records:
            if rec.readable and rec.sha256 and rec.size_bytes > 0 and not rec.read_truncated:
                by_sha[rec.sha256].append(rec.source_rel)
        for sha_val, paths in sorted(by_sha.items()):
            if len(paths) > 1:
                for other in paths[1:]:
                    uf.union(paths[0], other)

        # 2. Explicit alias & directed version edges from case.json + sidecar metadata files
        directed_edges: list[dict[str, Any]] = []
        alias_records: list[dict[str, Any]] = []
        combined_directives: list[dict[str, Any]] = list(sidecar_directives)

        for key in ("administrative_notes", "version_notes", "aliases", "lineage"):
            val = case_obj.get(key)
            if isinstance(val, list):
                for entry in val:
                    if isinstance(entry, dict):
                        combined_directives.append({"_origin": "case.json", "kind": key, **entry})
            elif isinstance(val, dict):
                for k, v in val.items():
                    combined_directives.append({"_origin": "case.json", "kind": key, "source_doc": k, "target_doc": v})

        for entry in combined_directives:
            rel_kind = str(entry.get("relation") or entry.get("kind") or "").lower()
            origin_ref = str(entry.get("_origin") or "metadata")
            src_raw = str(
                entry.get("source_doc")
                or entry.get("alias")
                or entry.get("from")
                or entry.get("old")
                or entry.get("source")
                or ""
            )
            tgt_raw = str(
                entry.get("target_doc")
                or entry.get("canonical")
                or entry.get("to")
                or entry.get("new")
                or entry.get("target")
                or ""
            )
            src_rel = _resolve_doc_ref(src_raw, all_rels) if src_raw else None
            tgt_rel = _resolve_doc_ref(tgt_raw, all_rels) if tgt_raw else None
            if not src_rel or not tgt_rel or src_rel == tgt_rel:
                continue
            note_txt = str(entry.get("note") or entry.get("reason") or "")
            if rel_kind in {"alias", "aliases", "alias_of", "same_as", "duplicate_of"}:
                uf.union(src_rel, tgt_rel)
                alias_records.append(
                    {"alias": src_rel, "canonical": tgt_rel, "source": origin_ref, "note": note_txt}
                )
            elif rel_kind in {"supersedes", "replaces"}:
                # src supersedes tgt -> older=tgt -> newer=src
                directed_edges.append(
                    {"older": tgt_rel, "newer": src_rel, "basis": f"explicit:{rel_kind}", "source": origin_ref, "note": note_txt}
                )
            elif rel_kind in {"superseded_by", "revised_by", "replaced_by", "version_notes", "administrative_notes", "lineage"}:
                # src superseded_by tgt -> older=src -> newer=tgt
                directed_edges.append(
                    {"older": src_rel, "newer": tgt_rel, "basis": f"explicit:{rel_kind}", "source": origin_ref, "note": note_txt}
                )

        # Build exact duplicate clusters
        dup_clusters: list[dict[str, Any]] = []
        canonical_of: dict[str, str] = {}
        for g_idx, members in enumerate(uf.groups(), start=1):
            # Prefer non-copy filename / shortest stem as canonical
            canonical = sorted(members, key=lambda p: ("copy" in p.lower() or "alias" in p.lower(), len(p), p))[0]
            shas = sorted({rec_by_rel[m].sha256 for m in members if rec_by_rel[m].sha256})
            dup_clusters.append(
                {
                    "cluster_id": f"DUP-{g_idx:02d}",
                    "canonical": canonical,
                    "members": members,
                    "exact_sha_match": len(shas) == 1,
                    "sha8": shas[0][:8] if len(shas) == 1 else "mixed_alias",
                    "action": "retain_all_readonly",
                }
            )
            for m in members:
                canonical_of[m] = canonical
                if m != canonical and rec_by_rel[m].health == "healthy":
                    rec_by_rel[m].version_role = "duplicate_alias"

        # 3. Stem-key + revision-marker inference (only when distinct SHA-256 and >=1 revision marker)
        by_stem: dict[str, list[tuple[str, int, bool]]] = defaultdict(list)
        for rec in records:
            if rec.health != "healthy" or rec.is_metadata_sidecar or rec.read_truncated:
                continue
            if canonical_of.get(rec.source_rel, rec.source_rel) != rec.source_rel:
                continue
            fam, rank, has_m = _stem_family_and_rev(rec.source_rel)
            by_stem[fam].append((rec.source_rel, rank, has_m))

        conflicts: list[dict[str, Any]] = []
        existing_pairs = {(e["older"], e["newer"]) for e in directed_edges}
        for fam, items in sorted(by_stem.items()):
            if len(items) < 2:
                continue
            uniq_shas = {rec_by_rel[p].sha256 for p, _, _ in items}
            if len(uniq_shas) < 2:
                continue
            if any(hm for _, _, hm in items):
                ordered = sorted(items, key=lambda t: (t[1], rec_by_rel[t[0]].mtime_ns, t[0]))
                for i in range(len(ordered) - 1):
                    old_p, new_p = ordered[i][0], ordered[i + 1][0]
                    if (old_p, new_p) not in existing_pairs and (new_p, old_p) not in existing_pairs:
                        directed_edges.append(
                            {
                                "older": old_p,
                                "newer": new_p,
                                "basis": f"stem_revision_marker:{fam}",
                                "source": "filename_and_sha256",
                                "note": "同主干不同哈希且存在显式修订标记，不合并正文与页码。",
                            }
                        )
                        existing_pairs.add((old_p, new_p))
            else:
                conflicts.append(
                    {
                        "conflict_id": f"CONF-{len(conflicts)+1:02d}",
                        "type": "stem_ambiguity",
                        "members": [p for p, _, _ in items],
                        "detail": "同文件名主干但内容哈希不同且缺少修订标记或行政版本说明，未强行归并。",
                    }
                )

        # 4. Kahn topological sort over directed version edges
        adj: dict[str, list[str]] = defaultdict(list)
        indeg: dict[str, int] = {}
        edge_nodes: set[str] = set()
        for e in directed_edges:
            u, v = canonical_of.get(e["older"], e["older"]), canonical_of.get(e["newer"], e["newer"])
            if u == v:
                continue
            edge_nodes.add(u)
            edge_nodes.add(v)
            indeg.setdefault(u, 0)
            indeg.setdefault(v, 0)
            if v not in adj[u]:
                adj[u].append(v)
                indeg[v] += 1

        queue: deque[str] = deque(sorted(n for n, d in indeg.items() if d == 0))
        topo_order: list[str] = []
        while queue:
            curr = queue.popleft()
            topo_order.append(curr)
            for nxt in sorted(adj.get(curr, [])):
                indeg[nxt] -= 1
                if indeg[nxt] == 0:
                    queue.append(nxt)

        dag_acyclic = len(topo_order) == len(edge_nodes)
        if not dag_acyclic:
            cyclic_nodes = sorted(n for n in edge_nodes if n not in topo_order)
            conflicts.append(
                {
                    "conflict_id": f"CONF-{len(conflicts)+1:02d}",
                    "type": "version_cycle_conflict",
                    "members": cyclic_nodes,
                    "detail": "行政版本说明形成有向环，Kahn 拓扑排序已阻断循环归并并保留冲突记录。",
                }
            )

        # Mark superseded vs authoritative nodes & assign work_id families
        superseded_set = {u for u, nxts in adj.items() if nxts}
        authoritative_set = {n for n in edge_nodes if n not in superseded_set}

        work_uf = DisjointCluster(all_rels)
        for dup in dup_clusters:
            for m in dup["members"][1:]:
                work_uf.union(dup["canonical"], m)
        for e in directed_edges:
            work_uf.union(e["older"], e["newer"])

        root_to_wid: dict[str, str] = {}
        wid_seq = 0
        for rec in records:
            root = work_uf.find(rec.source_rel)
            if root not in root_to_wid:
                wid_seq += 1
                root_to_wid[root] = f"W{wid_seq:03d}"
            rec.work_id = root_to_wid[root]
            if rec.health == "healthy":
                if rec.source_rel in superseded_set:
                    rec.version_role = "superseded"
                    rec.vault_bucket = "superseded_history"
                elif rec.source_rel in authoritative_set:
                    rec.version_role = "authoritative"
                    rec.vault_bucket = "active_authoritative"

        version_chains: list[dict[str, Any]] = []
        chains_by_wid: dict[str, list[str]] = defaultdict(list)
        for n in topo_order:
            chains_by_wid[rec_by_rel[n].work_id or "W000"].append(n)
        for wid, ordered_nodes in sorted(chains_by_wid.items()):
            if len(ordered_nodes) >= 2:
                version_chains.append(
                    {
                        "work_id": wid,
                        "topological_order": ordered_nodes,
                        "authoritative_current": [n for n in ordered_nodes if n in authoritative_set],
                        "superseded_versions": [n for n in ordered_nodes if n in superseded_set],
                    }
                )

        return {
            "duplicate_clusters": dup_clusters,
            "aliases": alias_records,
            "directed_edges": directed_edges,
            "kahn_topological_order": topo_order,
            "dag_acyclic": dag_acyclic,
            "version_chains": version_chains,
            "conflicts": conflicts,
        }

    def _build_notes_links_index(
        self,
        records: list[CorpusFileRecord],
        annotations: list[AnnotationRecord],
        version_info: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
        rec_by_rel = {r.source_rel: r for r in records}
        auth_quotes_by_wid: dict[str, list[str]] = defaultdict(list)

        for a in annotations:
            rec = rec_by_rel.get(a.source_rel if hasattr(a, "source_rel") else a.source_file)
            if rec:
                a.work_id = rec.work_id
                if rec.version_role == "authoritative" and a.quote:
                    auth_quotes_by_wid[rec.work_id or ""].append(a.quote)

        for a in annotations:
            rec = rec_by_rel.get(a.source_file)
            if not rec:
                continue
            if rec.version_role == "authoritative":
                a.version_continuity = "authoritative"
            elif rec.version_role == "duplicate_alias":
                a.version_continuity = "duplicate_copy"
            elif rec.version_role == "superseded":
                targets = auth_quotes_by_wid.get(rec.work_id or "", [])
                if not a.quote or not targets:
                    a.version_continuity = "superseded"
                else:
                    best = max(difflib.SequenceMatcher(None, a.quote.lower(), t.lower()).ratio() for t in targets)
                    if best >= 0.90:
                        a.version_continuity = "carried_forward"
                    elif best >= 0.55:
                        a.version_continuity = "revised_in_newer_version"
                    else:
                        a.version_continuity = "superseded"
            else:
                a.version_continuity = "standalone"

        # 1:1 structured notes
        notes: list[dict[str, Any]] = []
        note_term_sets: dict[str, set[str]] = {}
        note_key_terms: dict[str, list[str]] = {}

        for idx, a in enumerate(annotations, start=1):
            nid = f"N{idx:04d}"
            category, basis = _classify_note(a.quote, a.note)
            merged_txt = f"{a.quote or ''} {a.note or ''} {' '.join(a.extra_tags)}"
            all_terms = set(tokenize_bilingual(merged_txt))
            kterms = distinctive_terms(merged_txt, limit=8)
            note_term_sets[nid] = all_terms
            note_key_terms[nid] = kterms
            rec = rec_by_rel.get(a.source_file)
            year_val = rec.metadata_fields.get("year", {}).get("value") if rec else None

            notes.append(
                {
                    "note_id": nid,
                    "annotation_id": a.annotation_id,
                    "source_file": a.source_file,
                    "source_sha8": a.source_sha8,
                    "work_id": a.work_id,
                    "version_continuity": a.version_continuity,
                    "page": a.page,
                    "locator": a.locator,
                    "annot_type": a.annot_type,
                    "color_label": a.color_label,
                    "category": category,
                    "category_basis": basis,
                    "quote": a.quote,
                    "note": a.note,
                    "tags": kterms[:6],
                    "year": year_val,
                }
            )

        # Controlled knowledge graph edges (shared top-8 terms >= 2 OR Jaccard >= 0.15; <=3 outgoing edges/note)
        links: list[dict[str, Any]] = []
        note_ids = [n["note_id"] for n in notes]
        for i, src_id in enumerate(note_ids):
            candidates: list[tuple[float, int, str, list[str]]] = []
            src_k = set(note_key_terms[src_id])
            src_all = note_term_sets[src_id]
            for j, dst_id in enumerate(note_ids):
                if i == j:
                    continue
                dst_k = set(note_key_terms[dst_id])
                dst_all = note_term_sets[dst_id]
                shared = sorted(src_k & dst_k)
                union_sz = len(src_all | dst_all)
                jac = (len(src_all & dst_all) / union_sz) if union_sz else 0.0
                if len(shared) >= 2 or jac >= 0.15:
                    candidates.append((jac, len(shared), dst_id, shared[:8]))
            candidates.sort(key=lambda t: (-t[0], -t[1], t[2]))
            for jac, _, dst_id, shared in candidates[:3]:
                links.append(
                    {
                        "from": src_id,
                        "to": dst_id,
                        "shared_terms": shared,
                        "jaccard": round(jac, 3),
                        "basis": "shared_terms>=2 or jaccard>=0.15",
                    }
                )

        # Inverted retrieval index with O(1) note lookup + multi-facet filter metadata
        inverted: dict[str, list[str]] = defaultdict(list)
        note_lookup: dict[str, dict[str, Any]] = {}
        facet_tags: dict[str, list[str]] = defaultdict(list)
        facet_sources: dict[str, list[str]] = defaultdict(list)
        facet_works: dict[str, list[str]] = defaultdict(list)
        facet_years: dict[str, list[str]] = defaultdict(list)

        for n in notes:
            nid = n["note_id"]
            note_lookup[nid] = {
                "annotation_id": n["annotation_id"],
                "source_file": n["source_file"],
                "work_id": n["work_id"],
                "page": n["page"],
                "locator": n["locator"],
                "category": n["category"],
                "version_continuity": n["version_continuity"],
            }
            for term in sorted(note_term_sets[nid]):
                inverted[term].append(nid)
            for tag in n["tags"]:
                facet_tags[tag].append(nid)
            facet_sources[n["source_file"]].append(nid)
            if n["work_id"]:
                facet_works[n["work_id"]].append(nid)
            if n["year"] is not None:
                facet_years[str(n["year"])].append(nid)

        search_index = {
            "term_count": len(inverted),
            "note_count": len(notes),
            "note_lookup": note_lookup,
            "inverted_index": {k: sorted(set(inverted[k])) for k in sorted(inverted)},
            "facets": {
                "by_tag": {k: sorted(set(v)) for k, v in sorted(facet_tags.items())},
                "by_source": {k: sorted(set(v)) for k, v in sorted(facet_sources.items())},
                "by_work_id": {k: sorted(set(v)) for k, v in sorted(facet_works.items())},
                "by_year": {k: sorted(set(v)) for k, v in sorted(facet_years.items())},
            },
            "retrieval_diagnostics": {
                "recall_gap_mitigation": "倒排词项保留中英文原文写法，未自动合并跨语种同义词；召回不足时请同时检索中英文术语与版本号。",
                "false_positive_mitigation": "仅当共享高区分词 >= 2 或 Jaccard >= 0.15 时才建立知识关联，且检索结果必须回链到原文逐字片段与权威版本。",
            },
        }
        return notes, links, search_index

    def _prematch_queries(
        self,
        queries: list[dict[str, Any]],
        records: list[CorpusFileRecord],
        annotations: list[AnnotationRecord],
        doc_lines: dict[str, list[str]],
    ) -> list[dict[str, Any]]:
        rec_by_rel = {r.source_rel: r for r in records}
        results: list[dict[str, Any]] = []

        for q in queries:
            q_terms = set(tokenize_bilingual(q["question"]))
            scored_hits: list[tuple[float, dict[str, Any]]] = []

            for a in annotations:
                a_txt = f"{a.quote or ''} {a.note or ''}"
                a_terms = set(tokenize_bilingual(a_txt))
                overlap = sorted(q_terms & a_terms)
                if len(overlap) >= 2:
                    rec = rec_by_rel.get(a.source_file)
                    boost = 1.25 if (rec and rec.version_role == "authoritative") else 1.0
                    score = (len(overlap) / max(len(q_terms), 1)) * boost
                    scored_hits.append(
                        (
                            score,
                            {
                                "hit_type": "annotation",
                                "id": a.annotation_id,
                                "source_file": a.source_file,
                                "source_sha8": a.source_sha8,
                                "version_role": rec.version_role if rec else "unknown",
                                "locator": a.locator,
                                "overlap_terms": overlap[:8],
                                "verbatim_quote": a.quote or a.note,
                            },
                        )
                    )

            for rel, lines in sorted(doc_lines.items()):
                rec = rec_by_rel.get(rel)
                if not rec or rec.health != "healthy":
                    continue
                for lno, ln in enumerate(lines, start=1):
                    s = ln.strip()
                    if len(s) < 12:
                        continue
                    l_terms = set(tokenize_bilingual(s))
                    overlap = sorted(q_terms & l_terms)
                    if len(overlap) >= 2:
                        boost = 1.15 if rec.version_role == "authoritative" else 0.9
                        score = (len(overlap) / max(len(q_terms), 1)) * boost
                        scored_hits.append(
                            (
                                score,
                                {
                                    "hit_type": "document_line",
                                    "id": f"{rec.doc_id}-L{lno}",
                                    "source_file": rel,
                                    "source_sha8": rec.sha8,
                                    "version_role": rec.version_role,
                                    "locator": f"line:{lno}",
                                    "overlap_terms": overlap[:8],
                                    "verbatim_quote": s[:320],
                                },
                            )
                        )

            scored_hits.sort(key=lambda pair: (-pair[0], pair[1]["source_file"], pair[1]["id"]))
            top_hits: list[dict[str, Any]] = []
            seen_quotes: set[str] = set()
            for sc, hit in scored_hits:
                vq = str(hit.get("verbatim_quote") or "")
                if vq in seen_quotes:
                    continue
                seen_quotes.add(vq)
                hit["match_score"] = round(sc, 3)
                top_hits.append(hit)
                if len(top_hits) >= 6:
                    break

            strong_hits = [h for h in top_hits if len(h["overlap_terms"]) >= 2 and h["match_score"] >= 0.12]
            explicit_unanswerable = isinstance(q.get("meta"), dict) and q["meta"].get("answerable") is False
            ev_status = "NO_EVIDENCE_IN_CORPUS" if (explicit_unanswerable or not strong_hits) else "EVIDENCE_FOUND"

            results.append(
                {
                    "query_id": q["query_id"],
                    "question": q["question"],
                    "corpus_evidence_status": ev_status,
                    "top_hits": top_hits if ev_status == "EVIDENCE_FOUND" else [],
                }
            )
        return results

    def _write_editable_deliverables(
        self,
        records: list[CorpusFileRecord],
        annotations: list[AnnotationRecord],
        notes: list[dict[str, Any]],
        links: list[dict[str, Any]],
        search_index: dict[str, Any],
        version_info: dict[str, Any],
        operations: list[dict[str, Any]],
    ) -> list[str]:
        written: list[str] = []

        # 1. manifest.csv
        manifest_p = self.output_dir / "manifest.csv"
        with manifest_p.open("w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow(
                [
                    "doc_id", "source_rel", "bytes", "mtime_ns", "sha256", "carrier",
                    "vault_bucket", "vault_copy_rel", "copy_sha_verified", "annotations",
                    "read_truncated", "health", "version_role", "work_id",
                ]
            )
            for r in records:
                writer.writerow(
                    [
                        r.doc_id, r.source_rel, r.size_bytes, r.mtime_ns, r.sha256 or "",
                        r.carrier, r.vault_bucket, r.vault_copy_rel or "", r.copy_sha_verified,
                        r.annotation_count, r.read_truncated, r.health, r.version_role, r.work_id or "",
                    ]
                )
        written.append("manifest.csv")

        # 2. annotations.jsonl
        ann_p = self.output_dir / "annotations.jsonl"
        ann_p.write_text(
            "".join(json.dumps(a.to_dict(), ensure_ascii=False) + "\n" for a in annotations),
            encoding="utf-8",
        )
        written.append("annotations.jsonl")

        # 3. notes.jsonl
        notes_p = self.output_dir / "notes.jsonl"
        notes_p.write_text(
            "".join(json.dumps(n, ensure_ascii=False) + "\n" for n in notes),
            encoding="utf-8",
        )
        written.append("notes.jsonl")

        # 4. links.json
        (self.output_dir / "links.json").write_text(
            json.dumps(links, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        written.append("links.json")

        # 5. search-index.json
        (self.output_dir / "search-index.json").write_text(
            json.dumps(search_index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        written.append("search-index.json")

        # 6. versions.json
        (self.output_dir / "versions.json").write_text(
            json.dumps(version_info, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
        written.append("versions.json")

        # 7. operations.jsonl
        ops_p = self.output_dir / "operations.jsonl"
        ops_p.write_text(
            "".join(json.dumps(op, ensure_ascii=False) + "\n" for op in operations),
            encoding="utf-8",
        )
        written.append("operations.jsonl")
        return written

    def _write_work_brief_and_pool(
        self,
        case_id: str,
        case_obj: dict[str, Any],
        records: list[CorpusFileRecord],
        annotations: list[AnnotationRecord],
        notes: list[dict[str, Any]],
        links: list[dict[str, Any]],
        version_info: dict[str, Any],
        query_matches: list[dict[str, Any]],
        copy_summary: dict[str, Any],
        parser: CarrierDispatchParser,
    ) -> tuple[Path, Path]:
        # Build verbatim_pool.txt (exact copy-paste anchors)
        pool_lines = ["# 原文逐字引文池（编写报告与 result.json 时请原样复制双引号内片段）", ""]
        for a in annotations:
            if a.quote:
                pool_lines.append(
                    f"- [{a.annotation_id}] `{a.source_file}` (work={a.work_id}, cont={a.version_continuity}, "
                    f"sha8={a.source_sha8}, type={a.annot_type}, color={a.color_label}, loc=`{a.locator}`): \"{a.quote}\""
                )
            if a.note:
                pool_lines.append(
                    f"  - [{a.annotation_id}-NOTE] `{a.source_file}` (`{a.locator}`): \"{a.note}\""
                )
        if parser.bib_entries:
            pool_lines.append("")
            pool_lines.append("## BibTeX 书目摘录")
            for b in parser.bib_entries:
                pool_lines.append(
                    f"- [BIB:{b['citekey']}] `{b['source_file']}` (`{b['locator']}`): {json.dumps(b['fields'], ensure_ascii=False)}"
                )
        pool_lines.append("")
        pool_lines.append("## 文档关键原文行（检索回链参考）")
        for rel, lines in sorted(parser.document_lines.items()):
            for lno, ln in enumerate(lines[:30], start=1):
                s = ln.strip()
                if len(s) >= 20 and not s.startswith(("{", "}", "[", "]")):
                    pool_lines.append(f"- `{rel}` (line:{lno}): \"{s[:280]}\"")

        pool_path = self.work_dir / "verbatim_pool.txt"
        pool_path.write_text("\n".join(pool_lines) + "\n", encoding="utf-8")

        # Build compact curator_brief.md (<= 6.5 KB Chinese briefing for single-read context)
        oc = case_obj.get("output_contract")
        oc_keys: list[str] = []
        path_deliverables: list[str] = []
        if isinstance(oc, dict):
            props = oc.get("properties") if isinstance(oc.get("properties"), dict) else oc
            for k, v in props.items():
                oc_keys.append(str(k))
                if isinstance(v, dict) and v.get("type") == "path" and v.get("value"):
                    path_deliverables.append(f"{k} -> /app/output/{v['value']}")
        elif isinstance(oc, list):
            for it in oc:
                if isinstance(it, str):
                    oc_keys.append(it)
                elif isinstance(it, dict) and (it.get("name") or it.get("key")):
                    oc_keys.append(str(it.get("name") or it.get("key")))

        quarantined = [r for r in records if r.health != "healthy"]
        brief_lines = [
            f"# 批注整理与知识沉淀简报 | case_id={case_id}",
            "",
            "## 1. 运行概览与交付清单",
            f"- 文件总数：{len(records)} | SHA-256 无损副本校验：{copy_summary['copies_verified']}/{len(records)}（源文件零修改 `source_mutation=none`）",
            f"- 抽取批注：{len(annotations)} 条 | 结构化笔记：{len(notes)} 条 | 知识关联边：{len(links)} 条 | 隔离异常文件：{len(quarantined)} 个",
            f"- 已落地可编辑产物：`/app/output/manifest.csv`、`annotations.jsonl`、`notes.jsonl`、`links.json`、`search-index.json`、`versions.json`、`operations.jsonl`",
            f"- 运行时 `output_contract` 根键：{', '.join(oc_keys) if oc_keys else '(见 case.json)'}",
        ]
        if path_deliverables:
            brief_lines.append(f"- 契约声明路径产物：{'; '.join(path_deliverables)}")

        brief_lines.append("")
        brief_lines.append("## 2. 文件盘点与副本分桶（全部已校验 SHA-256）")
        for r in records:
            q_tag = f" | 隔离：{r.quarantine_reason} 恢复：{r.recovery_action}" if r.quarantine_reason else ""
            brief_lines.append(
                f"- `{r.doc_id}` `{r.source_rel}` ({r.carrier}, {r.size_bytes} B, sha8=`{r.sha8}`, work={r.work_id}, role={r.version_role}, health={r.health}, annots={r.annotation_count}) -> `{r.vault_copy_rel or 'N/A'}`{q_tag}"
            )

        cat_counts: dict[str, int] = defaultdict(int)
        for n in notes:
            cat_counts[str(n.get("category", "unclassified"))] += 1
        brief_lines.append("")
        brief_lines.append("## 3. 结构化笔记与受控知识关联摘要")
        brief_lines.append(f"- 笔记类别统计：{dict(sorted(cat_counts.items()))}（共 {len(notes)} 条，全部 1:1 绑定 annotation_id）")
        for n in notes[:16]:
            brief_lines.append(
                f"  - `{n['note_id']}`<-`{n['annotation_id']}` [`{n['category']}` / `{n['category_basis']}`] `{n['source_file']}` (`{n['locator']}`, {n['annot_type']}/{n['color_label']}, cont={n['version_continuity']})"
            )
        if links:
            brief_lines.append(f"- 受控关联边（共 {len(links)} 条，阈值 shared_terms>=2 或 jaccard>=0.15，每条最多 3 出边），示例前 6 条：")
            for lk in links[:6]:
                brief_lines.append(
                    f"  - `{lk['from']}` -> `{lk['to']}` (jaccard={lk['jaccard']}, shared={lk['shared_terms']})"
                )

        brief_lines.append("")
        brief_lines.append("## 4. 重复归并（并查集）与版本谱系（Kahn DAG）")
        brief_lines.append(f"- DAG 无环验证：`dag_acyclic={version_info['dag_acyclic']}` | 拓扑序：{version_info['kahn_topological_order']}")
        for d in version_info["duplicate_clusters"]:
            brief_lines.append(f"- 重复组 `{d['cluster_id']}`: canonical=`{d['canonical']}`, members={d['members']}, sha8=`{d['sha8']}`, action=`{d['action']}`")
        for e in version_info["directed_edges"]:
            brief_lines.append(f"- 版本边：`{e['older']}` -> `{e['newer']}` (依据: `{e['basis']}`, 备注: {e['note']})")
        for c in version_info["conflicts"]:
            brief_lines.append(f"- 冲突 `{c['conflict_id']}` ({c['type']}): {c['members']} — {c['detail']}")

        if query_matches:
            brief_lines.append("")
            brief_lines.append("## 5. 工单检索预匹配（请严格区分有据回答与诚实拒答）")
            for qm in query_matches:
                brief_lines.append(f"- **{qm['query_id']}** [{qm['corpus_evidence_status']}]: {qm['question']}")
                if qm["corpus_evidence_status"] == "NO_EVIDENCE_IN_CORPUS":
                    brief_lines.append("  - 处置要求：语料库中无支撑证据，必须诚实返回 `insufficient_evidence` 且 `citations: []`，严禁臆造。")
                else:
                    for h in qm["top_hits"][:3]:
                        brief_lines.append(
                            f"  - 命中 `{h['source_file']}` (`{h['locator']}`, role={h['version_role']}, sha8={h['source_sha8']}): \"{str(h['verbatim_quote'])[:180]}\""
                        )

        if parser.unresolved:
            brief_lines.append("")
            brief_lines.append("## 6. 未解决锚点 / 跳过项")
            for u in parser.unresolved[:10]:
                brief_lines.append(f"- `{u['kind']}` @ `{u['source_file']}` ({u.get('locator')}): {u['detail']}")

        brief_txt = "\n".join(brief_lines) + "\n"
        if len(brief_txt.encode("utf-8")) > 9200:
            brief_txt = brief_txt.encode("utf-8")[:9100].decode("utf-8", errors="ignore") + "\n...(完整条目请见 verbatim_pool.txt)\n"

        brief_path = self.work_dir / "curator_brief.md"
        brief_path.write_text(brief_txt, encoding="utf-8")
        return brief_path, pool_path

    def run(self) -> dict[str, Any]:
        case_obj, case_err = self._load_case()
        case_id = str(case_obj.get("case_id") or case_obj.get("id") or "unspecified_case")

        scanner = CorpusVaultScanner(self.input_dir, self.output_dir)
        records = scanner.scan_all()

        parser = CarrierDispatchParser(self.input_dir)
        parser.extract_all(records)

        version_info = self._reconcile_duplicates_and_versions(records, case_obj, parser.sidecar_directives)
        copy_summary = scanner.materialize_vault_copies(records)
        notes, links, search_index = self._build_notes_links_index(records, parser.annotations, version_info)
        queries = self._collect_queries(case_obj)
        query_matches = self._prematch_queries(queries, records, parser.annotations, parser.document_lines)

        deliverables = self._write_editable_deliverables(
            records, parser.annotations, notes, links, search_index, version_info, scanner.operations
        )
        brief_path, pool_path = self._write_work_brief_and_pool(
            case_id, case_obj, records, parser.annotations, notes, links, version_info, query_matches, copy_summary, parser
        )

        # Save structured Stage-1 state for Stage-2 non-blocking audit --autofix
        state_payload = {
            "case_id": case_id,
            "case_error": case_err,
            "output_contract": case_obj.get("output_contract"),
            "copy_summary": copy_summary,
            "records": [r.to_dict() for r in records],
            "annotations": [a.to_dict() for a in parser.annotations],
            "notes": notes,
            "links": links,
            "versions": version_info,
            "queries": query_matches,
            "bib_entries": parser.bib_entries,
            "unresolved": parser.unresolved,
            "skipped": scanner.skipped_entries,
            "uncertainties": parser.uncertainties,
            "caps_triggered": scanner.caps_triggered,
            "deliverables_written": deliverables,
            "document_texts": parser.document_texts,
        }
        state_path = self.work_dir / "curator_state.json"
        state_path.write_text(json.dumps(state_payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        return {
            "ok": True,
            "case_id": case_id,
            "case_error": case_err,
            "files_indexed": len(records),
            "readable_files": sum(1 for r in records if r.readable and r.health == "healthy"),
            "copies_verified": copy_summary["copies_verified"],
            "quarantined_files": sum(1 for r in records if r.health != "healthy"),
            "annotations_extracted": len(parser.annotations),
            "notes_synthesized": len(notes),
            "links_created": len(links),
            "queries_count": len(query_matches),
            "dag_acyclic": version_info["dag_acyclic"],
            "deliverables": deliverables,
            "brief_path": str(brief_path),
            "verbatim_pool_path": str(pool_path),
            "brief_utf8_bytes": brief_path.stat().st_size,
            "pool_utf8_bytes": pool_path.stat().st_size,
        }
