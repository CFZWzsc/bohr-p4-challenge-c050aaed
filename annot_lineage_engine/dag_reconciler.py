"""Version lineage DAG reconciler (3-color DFS + Kahn topo sort) and SHA-256 immutability auditor."""
from __future__ import annotations

import heapq
import os
import re
import stat
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any

from .carrier_harvester import CorpusEntry, HarvestOutcome, MetaFact, digest_file


class NodeColor(IntEnum):
    UNVISITED = 0
    IN_STACK = 1
    SETTLED = 2


class VersionRole(str, Enum):
    AUTHORITATIVE = "authoritative"
    SUPERSEDED = "superseded"
    STANDALONE = "standalone"
    DUPLICATE = "duplicate"
    DUPLICATE_OF_AUTHORITATIVE = "duplicate_of_authoritative"
    CYCLIC = "cyclic"


@dataclass(frozen=True, slots=True)
class LineageEdge:
    older_path: str
    newer_path: str
    relation: str
    provenances: tuple[str, ...]
    note: str


@dataclass(frozen=True, slots=True)
class DuplicateGroup:
    group_id: str
    sha256: str
    canonical_path: str
    member_paths: tuple[str, ...]


@dataclass(slots=True)
class LineageSummary:
    dag_acyclic: bool
    cycles: list[list[str]] = field(default_factory=list)
    topo_order: list[str] = field(default_factory=list)
    edges: list[LineageEdge] = field(default_factory=list)
    duplicate_groups: list[DuplicateGroup] = field(default_factory=list)
    work_groups: dict[str, list[str]] = field(default_factory=dict)
    role_by_path: dict[str, str] = field(default_factory=dict)
    work_id_by_path: dict[str, str] = field(default_factory=dict)
    metadata_by_path: dict[str, dict[str, dict[str, Any]]] = field(default_factory=dict)
    conflicts: list[dict[str, Any]] = field(default_factory=list)
    version_conflicts_entries: list[dict[str, Any]] = field(default_factory=list)


RE_VERSION_STEM = re.compile(
    r"^(?P<base>.+?)[_\-\s]+(?:v(?P<vnum>\d+(?:\.\d+)?)|(?:rev|r)(?P<rnum>\d+)|"
    r"(?P<stage>draft|preprint|final|revised|published|copy|dup|backup))"
    r"(?P<rest>(?:[_\-\s]+(?:draft|preprint|final|copy|dup|revised|published|v\d+))*)$",
    re.IGNORECASE,
)
RE_NUMBER_UNIT = re.compile(
    r"\b(\d+(?:\.\d+)?(?:\s*\+/-\s*\d+(?:\.\d+)?)?)\s*"
    r"(mg/m[2²]/yr|ug/m[2²]/yr|g/cm[3³]|kg/m[3³]|mmol/kg|umol/kg|nmol/kg|umol/m[2²]/d|"
    r"mg/L|ug/L|ppbv|ppmv|ppm|ppb|ka\s*BP|yr|wt%|%|°C|C|K|MPa|kPa|bar|m|km|cm|mm|nm|pH)\b"
)


class InputImmutabilityAuditor:
    """Captures and verifies SHA-256 + byte-size snapshots of read-only input trees."""

    @staticmethod
    def capture_snapshot(input_dir: Path) -> dict[str, dict[str, Any]]:
        snap: dict[str, dict[str, Any]] = {}
        if not input_dir.is_dir():
            return snap
        for root_str, dir_names, file_names in os.walk(input_dir, followlinks=False):
            dir_names[:] = sorted(d for d in dir_names if not d.startswith(".") and not (Path(root_str) / d).is_symlink())
            root_path = Path(root_str)
            for fname in sorted(file_names):
                if fname.startswith("."):
                    continue
                fp = root_path / fname
                if fp.is_symlink():
                    continue
                rel = fp.relative_to(input_dir).as_posix()
                try:
                    st = fp.stat()
                    snap[rel] = {
                        "size": int(st.st_size),
                        "mode": format(stat.S_IMODE(st.st_mode), "04o"),
                        "sha256": digest_file(fp),
                    }
                except OSError:
                    snap[rel] = {"size": -1, "mode": "0000", "sha256": None}
        return snap

    @classmethod
    def verify_snapshot(cls, input_dir: Path, baseline: dict[str, dict[str, Any]]) -> dict[str, Any]:
        current = cls.capture_snapshot(input_dir)
        mutated: list[str] = []
        removed: list[str] = []
        added: list[str] = []
        matched = 0

        for rel, base_meta in sorted(baseline.items()):
            cur_meta = current.get(rel)
            if cur_meta is None:
                removed.append(rel)
            elif cur_meta.get("sha256") != base_meta.get("sha256") or cur_meta.get("size") != base_meta.get("size"):
                mutated.append(rel)
            else:
                matched += 1

        for rel in sorted(current):
            if rel not in baseline:
                added.append(rel)

        ok = not mutated and not removed and not added
        return {
            "immutability_verified": ok,
            "source_mutation": "none" if ok else "detected",
            "files_checked": len(baseline),
            "files_matched": matched,
            "mutated_files": mutated,
            "removed_files": removed,
            "added_files": added,
        }


class LineageDagEngine:
    """Reconciles duplicates, explicit/heuristic version edges, cycles, roles, and metadata deltas."""

    def __init__(self, outcome: HarvestOutcome) -> None:
        self.outcome = outcome
        self.entries_by_path: dict[str, CorpusEntry] = {e.rel_path: e for e in outcome.entries}
        self.all_paths: list[str] = sorted(self.entries_by_path.keys())
        self._basename_index: dict[str, list[str]] = defaultdict(list)
        for p in self.all_paths:
            self._basename_index[Path(p).name.lower()].append(p)

    def _resolve_ref(self, ref: str) -> str | None:
        cleaned = ref.strip().replace("\\", "/").lstrip("./")
        if not cleaned:
            return None
        if cleaned in self.entries_by_path:
            return cleaned
        low = cleaned.lower()
        for p in self.all_paths:
            if p.lower() == low:
                return p
        hits = self._basename_index.get(Path(cleaned).name.lower(), [])
        if len(hits) == 1:
            return hits[0]
        return None

    def reconcile(self) -> LineageSummary:
        metadata_map = self._compile_metadata_by_path()
        dup_groups = self._group_exact_duplicates()
        canonical_of = {
            member: dg.canonical_path
            for dg in dup_groups
            for member in dg.member_paths
        }
        edges = self._build_directed_edges(canonical_of)

        adj: dict[str, list[str]] = {p: [] for p in self.all_paths}
        for edge in edges:
            if edge.older_path in adj and edge.newer_path in adj:
                adj[edge.older_path].append(edge.newer_path)
        for p in adj:
            adj[p].sort()

        cycles = self._detect_cycles_3color(adj)
        topo_order, kahn_acyclic = self._kahn_topological_sort(adj)
        dag_acyclic = (len(cycles) == 0) and kahn_acyclic

        cycle_nodes = {node for cyc in cycles for node in cyc}
        role_by_path = self._assign_roles(adj, cycle_nodes, dup_groups)
        work_groups, work_id_by_path = self._partition_work_groups(dup_groups, edges)

        conflicts, vc_entries = self._compile_conflicts_and_lineage_entries(
            edges=edges,
            dup_groups=dup_groups,
            cycles=cycles,
            dag_acyclic=dag_acyclic,
            work_id_by_path=work_id_by_path,
            metadata_map=metadata_map,
        )

        return LineageSummary(
            dag_acyclic=dag_acyclic,
            cycles=cycles,
            topo_order=topo_order,
            edges=edges,
            duplicate_groups=dup_groups,
            work_groups=work_groups,
            role_by_path=role_by_path,
            work_id_by_path=work_id_by_path,
            metadata_by_path=metadata_map,
            conflicts=conflicts,
            version_conflicts_entries=vc_entries,
        )

    def _compile_metadata_by_path(self) -> dict[str, dict[str, dict[str, Any]]]:
        conf_rank = {"high": 3, "medium": 2, "low": 1}
        per_file: dict[str, dict[str, list[MetaFact]]] = {p: defaultdict(list) for p in self.all_paths}
        for fact in self.outcome.meta_facts:
            target = self._resolve_ref(fact.source_rel) or fact.source_rel
            if target not in per_file:
                per_file[target] = defaultdict(list)
            per_file[target][fact.field_name].append(fact)

        compiled: dict[str, dict[str, dict[str, Any]]] = {}
        for rel, fields_dict in sorted(per_file.items()):
            file_meta: dict[str, dict[str, Any]] = {}
            for fname, facts in sorted(fields_dict.items()):
                ranked = sorted(facts, key=lambda f: (-conf_rank.get(f.confidence, 0), f.locator, f.value))
                primary = ranked[0]
                distinct_vals = list(dict.fromkeys(f.value for f in ranked))
                file_meta[fname] = {
                    "value": primary.value,
                    "source": primary.provenance,
                    "confidence": primary.confidence,
                    "locator": primary.locator,
                    "alternatives": distinct_vals[1:] if len(distinct_vals) > 1 else [],
                }
            compiled[rel] = file_meta
        return compiled

    def _group_exact_duplicates(self) -> list[DuplicateGroup]:
        by_sha: dict[str, list[str]] = defaultdict(list)
        for entry in self.outcome.entries:
            if entry.sha256 and entry.size_bytes > 0 and not entry.read_truncated:
                by_sha[entry.sha256].append(entry.rel_path)

        groups: list[DuplicateGroup] = []
        seq = 0
        for sha, paths in sorted(by_sha.items(), key=lambda kv: sorted(kv[1])[0]):
            if len(paths) < 2:
                continue
            seq += 1
            ordered = sorted(
                paths,
                key=lambda p: (
                    1 if re.search(r"(?:copy|dup|backup|alias)", p, re.IGNORECASE) else 0,
                    0 if re.search(r"final|published", p, re.IGNORECASE) else 1,
                    len(p),
                    p,
                ),
            )
            groups.append(
                DuplicateGroup(
                    group_id=f"DUP{seq:03d}",
                    sha256=sha,
                    canonical_path=ordered[0],
                    member_paths=tuple(sorted(paths)),
                )
            )
        return groups

    def _build_directed_edges(self, canonical_of: dict[str, str] | None = None) -> list[LineageEdge]:
        canon_map = canonical_of or {}
        edge_acc: dict[tuple[str, str], dict[str, Any]] = {}

        def _add(older: str, newer: str, relation: str, prov: str, note: str) -> None:
            older_c = canon_map.get(older, older)
            newer_c = canon_map.get(newer, newer)
            if older_c == newer_c:
                return
            key = (older_c, newer_c)
            bucket = edge_acc.setdefault(key, {"relation": relation, "provs": [], "notes": []})
            if prov and prov not in bucket["provs"]:
                bucket["provs"].append(prov)
            if note and note not in bucket["notes"]:
                bucket["notes"].append(note)

        # 1. Explicit supersession hints from case.json & document headers
        for hint in self.outcome.supersedes_hints:
            older_res = self._resolve_ref(hint.get("older", ""))
            newer_res = self._resolve_ref(hint.get("newer", ""))
            if older_res and newer_res:
                _add(
                    older_res,
                    newer_res,
                    hint.get("relation") or "older_superseded_by_newer",
                    hint.get("provenance") or "explicit_declaration",
                    hint.get("note") or "",
                )

        # 2. Conservative filename stem version heuristic (only when SHA differs, non-truncated, and no reverse edge)
        stem_buckets: dict[tuple[str, str, str], list[tuple[tuple[int, float, int], str]]] = defaultdict(list)
        for p in self.all_paths:
            entry = self.entries_by_path[p]
            if entry.size_bytes == 0 or entry.read_truncated:
                continue
            parent = Path(p).parent.as_posix()
            ext = Path(p).suffix.lower()
            stem = Path(p).stem
            m = RE_VERSION_STEM.match(stem)
            if not m:
                continue
            base = re.sub(r"[_\-\s]+", "_", m.group("base").strip().lower())
            vnum = float(m.group("vnum") or m.group("rnum") or 0.0)
            low_stem = stem.lower()
            if "copy" in low_stem or "dup" in low_stem:
                continue
            stage_rank = (
                3 if "published" in low_stem
                else (2 if "final" in low_stem else (1 if "revised" in low_stem else 0))
            )
            has_num = 1 if (m.group("vnum") or m.group("rnum")) else 0
            stem_buckets[(parent, ext, base)].append(((has_num, vnum, stage_rank), p))

        for _, members in sorted(stem_buckets.items()):
            if len(members) < 2:
                continue
            ordered = sorted(members, key=lambda item: (item[0], item[1]))
            for idx in range(len(ordered) - 1):
                rank_a, path_a = ordered[idx]
                rank_b, path_b = ordered[idx + 1]
                if rank_a == rank_b:
                    continue
                if self.entries_by_path[path_a].sha256 == self.entries_by_path[path_b].sha256:
                    continue
                if (path_b, path_a) in edge_acc:
                    continue
                explicit_notes = edge_acc.get((path_a, path_b), {}).get("notes", [])
                heur_note = (
                    ""
                    if explicit_notes
                    else f"Version progression inferred from stem order ({Path(path_a).name} -> {Path(path_b).name})."
                )
                _add(
                    path_a,
                    path_b,
                    "filename_version_progression",
                    "filename_version_heuristic",
                    heur_note,
                )

        edges: list[LineageEdge] = []
        for (older, newer), info in sorted(edge_acc.items()):
            edges.append(
                LineageEdge(
                    older_path=older,
                    newer_path=newer,
                    relation="older_superseded_by_newer",
                    provenances=tuple(info["provs"]),
                    note=" | ".join(info["notes"]) if info["notes"] else f"{newer} supersedes {older}.",
                )
            )
        return edges

    @staticmethod
    def _detect_cycles_3color(adj: dict[str, list[str]]) -> list[list[str]]:
        color: dict[str, NodeColor] = {node: NodeColor.UNVISITED for node in adj}
        stack: list[str] = []
        stack_pos: dict[str, int] = {}
        cycles: list[list[str]] = []
        seen_signatures: set[tuple[str, ...]] = set()

        def _dfs(node: str) -> None:
            color[node] = NodeColor.IN_STACK
            stack_pos[node] = len(stack)
            stack.append(node)
            for nxt in adj.get(node, ()):
                nxt_color = color.get(nxt, NodeColor.UNVISITED)
                if nxt_color == NodeColor.UNVISITED:
                    _dfs(nxt)
                elif nxt_color == NodeColor.IN_STACK:
                    start_idx = stack_pos[nxt]
                    cyc = stack[start_idx:] + [nxt]
                    sig = tuple(cyc)
                    if sig not in seen_signatures:
                        seen_signatures.add(sig)
                        cycles.append(cyc)
            stack.pop()
            stack_pos.pop(node, None)
            color[node] = NodeColor.SETTLED

        for node in sorted(adj):
            if color[node] == NodeColor.UNVISITED:
                _dfs(node)
        return cycles

    @staticmethod
    def _kahn_topological_sort(adj: dict[str, list[str]]) -> tuple[list[str], bool]:
        in_degree: dict[str, int] = {node: 0 for node in adj}
        for src, targets in adj.items():
            for dst in targets:
                if dst in in_degree:
                    in_degree[dst] += 1

        ready: list[str] = [node for node, deg in in_degree.items() if deg == 0]
        heapq.heapify(ready)
        ordered: list[str] = []
        while ready:
            curr = heapq.heappop(ready)
            ordered.append(curr)
            for nxt in adj.get(curr, ()):
                if nxt in in_degree:
                    in_degree[nxt] -= 1
                    if in_degree[nxt] == 0:
                        heapq.heappush(ready, nxt)

        return ordered, (len(ordered) == len(adj))

    @staticmethod
    def _assign_roles(
        adj: dict[str, list[str]],
        cycle_nodes: set[str],
        dup_groups: list[DuplicateGroup],
    ) -> dict[str, str]:
        in_deg: dict[str, int] = {n: 0 for n in adj}
        for src, targets in adj.items():
            for dst in targets:
                in_deg[dst] = in_deg.get(dst, 0) + 1

        roles: dict[str, str] = {}
        for node, targets in sorted(adj.items()):
            if node in cycle_nodes:
                roles[node] = VersionRole.CYCLIC.value
            elif targets:
                roles[node] = VersionRole.SUPERSEDED.value
            elif in_deg.get(node, 0) > 0:
                roles[node] = VersionRole.AUTHORITATIVE.value
            else:
                roles[node] = VersionRole.STANDALONE.value

        for dg in dup_groups:
            canon_role = roles.get(dg.canonical_path, VersionRole.STANDALONE.value)
            for member in dg.member_paths:
                if member == dg.canonical_path:
                    continue
                if canon_role == VersionRole.AUTHORITATIVE.value:
                    roles[member] = VersionRole.DUPLICATE_OF_AUTHORITATIVE.value
                else:
                    roles[member] = VersionRole.DUPLICATE.value
        return roles

    def _partition_work_groups(
        self, dup_groups: list[DuplicateGroup], edges: list[LineageEdge]
    ) -> tuple[dict[str, list[str]], dict[str, str]]:
        undirected: dict[str, set[str]] = {p: set() for p in self.all_paths}
        for dg in dup_groups:
            members = dg.member_paths
            for m in members[1:]:
                undirected[members[0]].add(m)
                undirected[m].add(members[0])
        for edge in edges:
            if edge.older_path in undirected and edge.newer_path in undirected:
                undirected[edge.older_path].add(edge.newer_path)
                undirected[edge.newer_path].add(edge.older_path)
        for ah in self.outcome.alias_hints:
            target = self._resolve_ref(ah.get("file", ""))
            alias = self._resolve_ref(ah.get("alias", ""))
            if target and alias and target != alias:
                undirected[target].add(alias)
                undirected[alias].add(target)

        visited: set[str] = set()
        work_groups: dict[str, list[str]] = {}
        work_id_by_path: dict[str, str] = {}
        seq = 0
        for p in self.all_paths:
            if p in visited:
                continue
            comp: list[str] = []
            queue = [p]
            visited.add(p)
            while queue:
                curr = queue.pop(0)
                comp.append(curr)
                for nb in sorted(undirected.get(curr, ())):
                    if nb not in visited:
                        visited.add(nb)
                        queue.append(nb)
            comp.sort()
            seq += 1
            wid = f"W{seq:04d}"
            work_groups[wid] = comp
            for member in comp:
                work_id_by_path[member] = wid
        return work_groups, work_id_by_path

    def _compile_conflicts_and_lineage_entries(
        self,
        edges: list[LineageEdge],
        dup_groups: list[DuplicateGroup],
        cycles: list[list[str]],
        dag_acyclic: bool,
        work_id_by_path: dict[str, str],
        metadata_map: dict[str, dict[str, dict[str, Any]]],
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        conflicts: list[dict[str, Any]] = []
        vc_entries: list[dict[str, Any]] = []

        for cyc in cycles:
            item = {
                "entry_kind": "version_cycle_conflict",
                "work_id": work_id_by_path.get(cyc[0], "W0000"),
                "cycle_path": cyc,
                "dag_acyclic": False,
                "detail": f"Circular supersession cycle detected: {' -> '.join(cyc)}",
                "resolution": "Blocked automatic authoritative promotion; verify version metadata manually.",
            }
            conflicts.append(item)
            vc_entries.append(item)

        for dg in dup_groups:
            vc_entries.append(
                {
                    "entry_kind": "duplicate_cluster",
                    "group_id": dg.group_id,
                    "work_id": work_id_by_path.get(dg.canonical_path, "W0000"),
                    "sha256": dg.sha256,
                    "canonical_path": dg.canonical_path,
                    "member_paths": list(dg.member_paths),
                    "resolution": "All byte-identical copies retained without deletion; canonical path designated for citations.",
                }
            )

        for edge in edges:
            wid = work_id_by_path.get(edge.newer_path, "W0000")
            meta_old = metadata_map.get(edge.older_path, {})
            meta_new = metadata_map.get(edge.newer_path, {})
            deltas: dict[str, dict[str, str | None]] = {}
            for key in ("version", "authors", "year", "doi", "access"):
                v_old = meta_old.get(key, {}).get("value")
                v_new = meta_new.get(key, {}).get("value")
                if v_old != v_new and (v_old or v_new):
                    deltas[key] = {"older": v_old, "newer": v_new}

            num_old = self._extract_measurements(edge.older_path)
            num_new = self._extract_measurements(edge.newer_path)
            value_changes = [
                {"unit": u, "older_values": sorted(num_old[u]), "newer_values": sorted(num_new[u])}
                for u in sorted(set(num_old) & set(num_new))
                if num_old[u] != num_new[u]
            ]

            entry = {
                "entry_kind": "supersession_edge",
                "work_id": wid,
                "older": edge.older_path,
                "newer": edge.newer_path,
                "relation": edge.relation,
                "provenance": list(edge.provenances),
                "dag_acyclic": dag_acyclic,
                "note": edge.note,
                "metadata_deltas": deltas,
                "measurement_revisions": value_changes,
                "resolution": f"Prefer authoritative {edge.newer_path} for retrieval while preserving {edge.older_path} as superseded history.",
            }
            vc_entries.append(entry)
            if value_changes or ("access" in deltas):
                c_item: dict[str, Any] = {
                    "entry_kind": "version_revision_delta",
                    "work_id": wid,
                    "files": [edge.older_path, edge.newer_path],
                    "measurement_revisions": value_changes,
                    "resolution": entry["resolution"],
                }
                if deltas:
                    c_item["metadata_deltas"] = deltas
                conflicts.append(c_item)

        # Flag same-stem + same-extension files across directories with different SHA-256 and no revision markers/edges
        edge_pairs = {(e.older_path, e.newer_path) for e in edges} | {(e.newer_path, e.older_path) for e in edges}
        stem_ext_groups: dict[tuple[str, str], list[str]] = defaultdict(list)
        for p in self.all_paths:
            ent = self.entries_by_path[p]
            if ent.size_bytes == 0 or ent.read_truncated or ent.status != "ok":
                continue
            stem_norm = re.sub(r"[_\-\s]+", "_", Path(p).stem.lower()).strip("_")
            if RE_VERSION_STEM.match(Path(p).stem):
                continue
            stem_ext_groups[(stem_norm, Path(p).suffix.lower())].append(p)

        for (stem_norm, ext), members in sorted(stem_ext_groups.items()):
            if len(members) < 2:
                continue
            distinct_shas = {self.entries_by_path[m].sha256 for m in members if self.entries_by_path[m].sha256}
            if len(distinct_shas) < 2:
                continue
            linked = any((a, b) in edge_pairs for i, a in enumerate(members) for b in members[i + 1 :])
            if not linked:
                item = {
                    "entry_kind": "stem_ambiguity",
                    "work_id": work_id_by_path.get(members[0], "W0000"),
                    "files": sorted(members),
                    "detail": f"Multiple distinct files share stem '{stem_norm}{ext}' without revision markers or administrative lineage notes.",
                    "resolution": "Kept separate without forced merging; verify provenance manually.",
                }
                conflicts.append(item)
                vc_entries.append(item)

        # Also check intra-file conflicting metadata declarations (skip multi-entry BibTeX bibliographies)
        for rel, fmeta in sorted(metadata_map.items()):
            entry = self.entries_by_path.get(rel)
            if entry is not None and entry.carrier == "bibtex":
                continue
            for field_name, finfo in sorted(fmeta.items()):
                if finfo.get("source") == "bibtex_entry":
                    continue
                alts = finfo.get("alternatives") or []
                if alts and field_name in {"authors", "year", "doi", "version", "access"}:
                    item = {
                        "entry_kind": "metadata_conflict",
                        "work_id": work_id_by_path.get(rel, "W0000"),
                        "files": [rel],
                        "field": field_name,
                        "values": [finfo["value"], *alts],
                        "detail": f"Conflicting values for '{field_name}' in {rel}.",
                        "resolution": f"Retained all observed values with provenance; prioritized {finfo['source']}.",
                    }
                    conflicts.append(item)
                    vc_entries.append(item)

        return conflicts, vc_entries

    def _extract_measurements(self, rel_path: str) -> dict[str, set[str]]:
        by_unit: dict[str, set[str]] = defaultdict(set)
        for ln in self.outcome.raw_lines_by_file.get(rel_path, ()):
            for m in RE_NUMBER_UNIT.finditer(ln):
                by_unit[m.group(2)].add(f"{m.group(1)} {m.group(2)}")
        return by_unit
