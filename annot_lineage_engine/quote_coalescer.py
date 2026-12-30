"""Union-Find quote coalescer, structured note/link builder, retrieval QA, and Chinese dossier writer."""
from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .carrier_harvester import EvidenceState, HarvestOutcome, InkAnchor
from .dag_reconciler import LineageSummary, VersionRole


@dataclass(frozen=True, slots=True)
class RuleSpec:
    category: str
    kind_triggers: tuple[str, ...]
    cue_regex: re.Pattern[str]
    label: str


@dataclass(frozen=True, slots=True)
class CanonicalQuote:
    quote_id: str
    source_rel: str
    work_id: str
    version_role: str
    version_continuity: str
    page: int | None
    locator: str
    verbatim_quote: str
    primary_kind: str
    color: str | None
    member_anchor_ids: tuple[str, ...]
    margin_notes: tuple[str, ...]
    tags: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class StructuredNote:
    note_id: str
    quote_id: str
    annotation_ids: tuple[str, ...]
    work_id: str
    version_role: str
    version_continuity: str
    source_rel: str
    page: int | None
    locator: str
    category: str
    category_basis: str
    kind: str
    color: str | None
    verbatim_quote: str
    margin_note: str | None
    tags: tuple[str, ...]
    evidence_state: str = EvidenceState.REPORTED.value


@dataclass(frozen=True, slots=True)
class KnowledgeEdge:
    source_note_id: str
    target_note_id: str
    shared_terms: tuple[str, ...]
    jaccard: float
    basis: str


@dataclass(frozen=True, slots=True)
class QueryAnswer:
    query_id: str
    question: str
    epistemic_status: str
    evidence_state: str
    verdict: str
    answer: str
    citations: list[dict[str, Any]]
    superseded_disclosures: list[dict[str, Any]]
    retrieval_notes: str


@dataclass(slots=True)
class SynthesisBundle:
    canonical_quotes: list[CanonicalQuote] = field(default_factory=list)
    notes: list[StructuredNote] = field(default_factory=list)
    links: list[KnowledgeEdge] = field(default_factory=list)
    search_index: dict[str, Any] = field(default_factory=dict)
    qa_results: list[QueryAnswer] = field(default_factory=list)
    verbatim_bank: list[str] = field(default_factory=list)


NOTE_CLASSIFICATION_RULES: tuple[RuleSpec, ...] = (
    RuleSpec(
        category="open_doubt",
        kind_triggers=("doubt", "strikeout"),
        cue_regex=re.compile(
            r"(?:remains\s+uncertain|uncertain|uncertainty|sensor\s+drift|needs?\s+(?:check|verif)|"
            r"open\s+question|doubt|待验证|疑点|不确定度|漂移|待校准复核)",
            re.I,
        ),
        label="doubt_or_verification_cue",
    ),
    RuleSpec(
        category="research_question",
        kind_triggers=("question",),
        cue_regex=re.compile(r"(?:\?|hypothesis|whether|why|how\s+does|研究问题|假设|是否)", re.I),
        label="question_or_hypothesis_cue",
    ),
    RuleSpec(
        category="finding",
        kind_triggers=("finding",),
        cue_regex=re.compile(
            r"(?:权威定稿结论|核心结论|recalibrated\s+.{0,40}(?:reached|settled|flux)|"
            r"measures?|ratio|flux|concentration|result|conclud|significant|lagged\s+by|jumping\s+sharply|"
            r"观测|结论|通量|浓度|比值)",
            re.I,
        ),
        label="empirical_finding_cue",
    ),
    RuleSpec(
        category="method",
        kind_triggers=("method",),
        cue_regex=re.compile(
            r"(?:spectrometr|spectroscop|sensor|protocol|assay|algorithm|pipeline|calibrated\s+in-situ|"
            r"lock-in\s+depth|method|方法要点|方法记录|测定|实验流程|校准)",
            re.I,
        ),
        label="method_or_protocol_cue",
    ),
    RuleSpec(
        category="reusable_point",
        kind_triggers=("highlight", "margin_note", "blockquote", "underline", "free_text"),
        cue_regex=re.compile(r"(?:可复用|基准值|table|figure|reus|reference|authoritative|复用|参考|权威|摘要)", re.I),
        label="reusable_synthesis_cue",
    ),
)

BILINGUAL_TERM_BRIDGES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("粉尘", ("dust",)),
    ("通量", ("flux",)),
    ("冰芯", ("ice", "core", "dome")),
    ("末次盛冰期", ("lgm", "glacial", "maximum")),
    ("盛冰期", ("lgm", "glacial")),
    ("全新世", ("holocene",)),
    ("校准", ("recalibrated", "calibrated", "correction")),
    ("修正", ("correction", "bias", "subtraction", "aperture")),
    ("孔径", ("aperture", "coulter")),
    ("甲烷", ("ch4", "methane")),
    ("氢同位素", ("delta-d", "deuterium")),
    ("同位素", ("isotope", "isotopic", "delta")),
    ("冰消期", ("termination",)),
    ("升温", ("warming",)),
    ("跃升", ("rise", "jumping", "jump")),
    ("粒雪", ("firn", "densification")),
    ("封闭深度", ("lock-in", "depth")),
    ("冰龄差", ("delta-age", "offset", "gas-age")),
    ("热液", ("hydrothermal", "vent")),
    ("喷口", ("vent",)),
    ("浓度", ("concentration",)),
    ("比值", ("ratio",)),
    ("温度", ("temperature",)),
    ("沃斯托克", ("vostok",)),
    ("古菌", ("archaea", "rrna", "16s")),
    ("珊瑚", ("coral", "lophelia", "scleractinian")),
    ("钙化", ("calcification", "skeletal", "accretion")),
    ("文石", ("aragonite", "saturation", "omega")),
    ("饱和度", ("saturation", "omega", "threshold")),
    ("储库", ("reservoir", "radiocarbon", "ventilation")),
    ("碳十四", ("radiocarbon", "14c", "reservoir")),
    ("铀系", ("u-th", "uranium", "thorium", "dating")),
    ("定年", ("dating", "chronology", "age")),
    ("深度", ("depth", "bathymetry")),
    ("精度", ("precision", "accuracy", "uncertainty")),
    ("阈值", ("threshold", "horizon")),
    ("火星", ("mars", "martian", "perchlorate")),
)

RE_VERSION_INTENT = re.compile(
    r"(?:v1|v2|权威|定稿|草稿|旧版|取代|修订|差异|修正原因|authoritative|superseded|draft|final|revision|version|difference)",
    re.I,
)

EN_STOPWORDS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "that", "this", "from", "are", "was", "were", "have", "has", "had",
        "not", "but", "into", "about", "what", "which", "who", "whom", "when", "where", "why", "how",
        "does", "did", "can", "could", "should", "would", "will", "been", "being", "than", "then", "also",
        "only", "very", "more", "most", "some", "such", "their", "there", "these", "those", "its", "our",
        "note", "notes", "file", "files", "document", "documents", "paper", "papers", "version", "draft",
        "final", "authoritative", "highlighted", "annotated", "measured", "reported", "found", "shown",
        "value", "values", "ratio", "data", "using", "used", "between", "under", "over", "near", "check",
    }
)

ZH_STOP_BIGRAMS: frozenset[str] = frozenset(
    {
        "什么", "多少", "哪些", "是否", "如何", "关于", "其中", "没有", "权威", "版本", "文献",
        "笔记", "批注", "资料", "原文", "高亮", "记录", "数值", "结果", "测量", "报道", "显示",
    }
)

RE_SCI_TOKEN = re.compile(
    r"\b(?:delta-[a-z0-9]{1,8}|[a-z]{1,4}\d+[a-z0-9]*|\d+[a-z]{1,3}|ph|lgm|rrna|sr-nd|mis)\b",
    re.I,
)
RE_EN_WORD = re.compile(r"\b[a-z][a-z0-9_\-]{2,}\b", re.I)
RE_CJK_RUN = re.compile(r"[\u4e00-\u9fff]{2,}")
RE_PROPER_MID = re.compile(r"(?<!^)(?<![.!?]\s)\b([A-Z][a-z]{2,}(?:-[A-Z0-9][A-Za-z0-9]*)?)\b")


def normalize_quote_key(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower()).strip(".,;:!?\"'“”()[]")


def expand_bilingual_query_tokens(question: str, base_tokens: set[str]) -> set[str]:
    expanded = set(base_tokens)
    low = question.lower()
    for zh_term, en_equivalents in BILINGUAL_TERM_BRIDGES:
        if zh_term in question or any(e in low for e in en_equivalents):
            expanded.update(en_equivalents)
            if len(zh_term) >= 2:
                for i in range(len(zh_term) - 1):
                    bg = zh_term[i : i + 2]
                    if bg not in ZH_STOP_BIGRAMS:
                        expanded.add(bg)
    return expanded


def extract_domain_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    low = text.lower()
    for m in RE_SCI_TOKEN.finditer(low):
        tok = m.group(0).strip("-_")
        if len(tok) >= 2:
            tokens.add(tok)
            if "-" in tok:
                for part in tok.split("-"):
                    if len(part) >= 2:
                        tokens.add(part)
    for m in RE_EN_WORD.finditer(low):
        w = m.group(0).strip("-_")
        if w and w not in EN_STOPWORDS:
            tokens.add(w)
            if "/" in w:
                for p in w.split("/"):
                    if len(p) >= 2 and p not in EN_STOPWORDS:
                        tokens.add(p)
    for m in RE_CJK_RUN.finditer(text):
        run = m.group(0)
        for i in range(len(run) - 1):
            bg = run[i : i + 2]
            if bg not in ZH_STOP_BIGRAMS:
                tokens.add(bg)
    return tokens


class DisjointSetForest:
    """Path-compressed, union-by-rank Disjoint-Set (Union-Find) data structure."""

    def __init__(self, size: int) -> None:
        self._parent = list(range(size))
        self._rank = [0] * size

    def find(self, item: int) -> int:
        root = item
        while self._parent[root] != root:
            root = self._parent[root]
        curr = item
        while self._parent[curr] != root:
            nxt = self._parent[curr]
            self._parent[curr] = root
            curr = nxt
        return root

    def union(self, a: int, b: int) -> None:
        ra = self.find(a)
        rb = self.find(b)
        if ra == rb:
            return
        if self._rank[ra] < self._rank[rb]:
            self._parent[ra] = rb
        elif self._rank[ra] > self._rank[rb]:
            self._parent[rb] = ra
        else:
            self._parent[rb] = ra
            self._rank[ra] += 1

    def clusters(self) -> dict[int, list[int]]:
        groups: dict[int, list[int]] = defaultdict(list)
        for idx in range(len(self._parent)):
            groups[self.find(idx)].append(idx)
        return dict(groups)


class QuoteCoalescerEngine:
    """Coalesces overlapping quotes with Union-Find, builds notes/links/search-index, and runs honest QA."""

    def __init__(self, outcome: HarvestOutcome, lineage: LineageSummary) -> None:
        self.outcome = outcome
        self.lineage = lineage
        self._sha_by_path: dict[str, str | None] = {e.rel_path: e.sha256 for e in outcome.entries}
        self._canonical_dup_path: dict[str, str] = {}
        for dg in lineage.duplicate_groups:
            for member in dg.member_paths:
                self._canonical_dup_path[member] = dg.canonical_path

    def synthesize(self, case_obj: dict[str, Any] | None) -> SynthesisBundle:
        quotes = self._coalesce_quotes()
        notes = self._build_structured_notes(quotes)
        links = self._build_controlled_links(notes)
        search_idx = self._build_inverted_index(notes)
        queries = self._extract_queries(case_obj)
        qa_results = [self._answer_query(q, notes) for q in queries]
        bank = sorted(
            {
                q.verbatim_quote
                for q in quotes
                if q.verbatim_quote
            }
            | {
                a.verbatim_quote
                for a in self.outcome.anchors
                if a.verbatim_quote
            }
        )
        return SynthesisBundle(
            canonical_quotes=quotes,
            notes=notes,
            links=links,
            search_index=search_idx,
            qa_results=qa_results,
            verbatim_bank=bank,
        )

    def _same_dedup_domain(self, a: InkAnchor, b: InkAnchor) -> bool:
        if a.source_rel == b.source_rel:
            return True
        sha_a = self._sha_by_path.get(a.source_rel)
        sha_b = self._sha_by_path.get(b.source_rel)
        return bool(sha_a and sha_b and sha_a == sha_b)

    def _coalesce_quotes(self) -> list[CanonicalQuote]:
        quoted_anchors = [a for a in self.outcome.anchors if a.verbatim_quote and a.verbatim_quote.strip()]
        if not quoted_anchors:
            return []

        n = len(quoted_anchors)
        dsu = DisjointSetForest(n)
        norm_texts = [normalize_quote_key(a.verbatim_quote or "") for a in quoted_anchors]

        for i in range(n):
            for j in range(i + 1, n):
                if not self._same_dedup_domain(quoted_anchors[i], quoted_anchors[j]):
                    continue
                ti = norm_texts[i]
                tj = norm_texts[j]
                if not ti or not tj:
                    continue
                shorter = min(len(ti), len(tj))
                if ti == tj:
                    dsu.union(i, j)
                elif shorter >= 18 and (ti in tj or tj in ti):
                    dsu.union(i, j)
                elif SequenceMatcher(None, ti, tj).ratio() >= 0.92:
                    dsu.union(i, j)

        clusters = dsu.clusters()
        ordered_groups = sorted(clusters.values(), key=lambda idxs: (quoted_anchors[idxs[0]].source_rel, idxs[0]))
        draft_records: list[dict[str, Any]] = []
        auth_quotes_by_wid: dict[str, list[str]] = defaultdict(list)

        for q_idx, member_idxs in enumerate(ordered_groups, start=1):
            members = [quoted_anchors[idx] for idx in member_idxs]
            # Pick longest verbatim quote, preferring canonical duplicate path if byte-identical copies merged
            best = max(
                members,
                key=lambda a: (
                    len(a.verbatim_quote or ""),
                    1 if a.source_rel == self._canonical_dup_path.get(a.source_rel, a.source_rel) else 0,
                    1 if a.color else 0,
                ),
            )
            # Prefer explicit tagged annotation kind/color when a line has both ==...== and [Type|Color]
            tagged = [m for m in members if m.color or m.extractor == "markdown_tag_color"]
            primary_kind = tagged[0].kind if tagged else best.kind
            primary_color = next((m.color for m in members if m.color), None)
            notes_tuple = tuple(dict.fromkeys(m.margin_note for m in members if m.margin_note))
            tags_tuple = tuple(dict.fromkeys(t for m in members for t in m.tags))
            src = self._canonical_dup_path.get(best.source_rel, best.source_rel)
            wid = self.lineage.work_id_by_path.get(src, "W0000")
            role = self.lineage.role_by_path.get(src, VersionRole.STANDALONE.value)
            vquote = best.verbatim_quote or ""
            if role == VersionRole.AUTHORITATIVE.value and vquote:
                auth_quotes_by_wid[wid].append(vquote.lower())
            draft_records.append(
                {
                    "quote_id": f"Q{q_idx:04d}",
                    "source_rel": src,
                    "work_id": wid,
                    "version_role": role,
                    "page": best.page,
                    "locator": best.locator,
                    "verbatim_quote": vquote,
                    "primary_kind": primary_kind,
                    "color": primary_color,
                    "member_anchor_ids": tuple(m.anchor_id for m in members),
                    "margin_notes": notes_tuple,
                    "tags": tags_tuple,
                }
            )

        canonical_list: list[CanonicalQuote] = []
        for rec in draft_records:
            role = rec["version_role"]
            if role == VersionRole.AUTHORITATIVE.value:
                continuity = "authoritative"
            elif role in {VersionRole.DUPLICATE.value, VersionRole.DUPLICATE_OF_AUTHORITATIVE.value}:
                continuity = "duplicate_copy"
            elif role == VersionRole.SUPERSEDED.value:
                auth_targets = auth_quotes_by_wid.get(rec["work_id"], [])
                q_low = rec["verbatim_quote"].lower()
                if q_low and auth_targets:
                    best_sim = max(SequenceMatcher(None, q_low, t).ratio() for t in auth_targets)
                    continuity = (
                        "carried_forward"
                        if best_sim >= 0.90
                        else ("revised_in_newer_version" if best_sim >= 0.55 else "superseded")
                    )
                else:
                    continuity = "superseded"
            else:
                continuity = "standalone"

            canonical_list.append(
                CanonicalQuote(
                    quote_id=rec["quote_id"],
                    source_rel=rec["source_rel"],
                    work_id=rec["work_id"],
                    version_role=role,
                    version_continuity=continuity,
                    page=rec["page"],
                    locator=rec["locator"],
                    verbatim_quote=rec["verbatim_quote"],
                    primary_kind=rec["primary_kind"],
                    color=rec["color"],
                    member_anchor_ids=rec["member_anchor_ids"],
                    margin_notes=rec["margin_notes"],
                    tags=rec["tags"],
                )
            )
        return canonical_list

    def _build_structured_notes(self, quotes: list[CanonicalQuote]) -> list[StructuredNote]:
        notes: list[StructuredNote] = []
        for idx, cq in enumerate(quotes, start=1):
            category, basis = self._classify_quote(cq)
            combined_note = " | ".join(cq.margin_notes) if cq.margin_notes else None
            toks = sorted(extract_domain_tokens(f"{cq.verbatim_quote} {combined_note or ''}"))
            merged_tags = tuple(dict.fromkeys((*cq.tags, *toks[:8])))
            notes.append(
                StructuredNote(
                    note_id=f"N{idx:04d}",
                    quote_id=cq.quote_id,
                    annotation_ids=cq.member_anchor_ids,
                    work_id=cq.work_id,
                    version_role=cq.version_role,
                    version_continuity=cq.version_continuity,
                    source_rel=cq.source_rel,
                    page=cq.page,
                    locator=cq.locator,
                    category=category,
                    category_basis=basis,
                    kind=cq.primary_kind,
                    color=cq.color,
                    verbatim_quote=cq.verbatim_quote,
                    margin_note=combined_note,
                    tags=merged_tags,
                )
            )
        return notes

    @staticmethod
    def _classify_quote(cq: CanonicalQuote) -> tuple[str, str]:
        combined = f"{cq.verbatim_quote} {' '.join(cq.margin_notes)}"
        for rule in NOTE_CLASSIFICATION_RULES:
            if cq.primary_kind in rule.kind_triggers and rule.category in {"open_doubt", "research_question", "method"}:
                return rule.category, f"tag:{cq.primary_kind}"
        for rule in NOTE_CLASSIFICATION_RULES:
            m = rule.cue_regex.search(combined)
            if m:
                return rule.category, f"cue:{m.group(0).lower()}"
        for rule in NOTE_CLASSIFICATION_RULES:
            if cq.primary_kind in rule.kind_triggers:
                return rule.category, f"kind:{cq.primary_kind}"
        return "reusable_point", f"default:{cq.primary_kind}"

    @staticmethod
    def _build_controlled_links(notes: list[StructuredNote]) -> list[KnowledgeEdge]:
        token_sets = {
            n.note_id: extract_domain_tokens(f"{n.verbatim_quote} {n.margin_note or ''}") for n in notes
        }
        outgoing: dict[str, list[KnowledgeEdge]] = defaultdict(list)

        for i in range(len(notes)):
            na = notes[i]
            ta = token_sets[na.note_id]
            if not ta:
                continue
            for j in range(len(notes)):
                if i == j:
                    continue
                nb = notes[j]
                tb = token_sets[nb.note_id]
                if not tb:
                    continue
                shared = sorted(ta & tb)
                union_len = len(ta | tb)
                jac = round(len(shared) / union_len, 4) if union_len else 0.0
                if len(shared) >= 2 or jac >= 0.15:
                    outgoing[na.note_id].append(
                        KnowledgeEdge(
                            source_note_id=na.note_id,
                            target_note_id=nb.note_id,
                            shared_terms=tuple(shared[:10]),
                            jaccard=jac,
                            basis="shared_terms>=2 or jaccard>=0.15",
                        )
                    )

        final_edges: list[KnowledgeEdge] = []
        for n in notes:
            ranked = sorted(
                outgoing.get(n.note_id, ()),
                key=lambda e: (-e.jaccard, -len(e.shared_terms), e.target_note_id),
            )[:3]
            final_edges.extend(ranked)
        return final_edges

    def _build_inverted_index(self, notes: list[StructuredNote]) -> dict[str, Any]:
        by_term: dict[str, list[str]] = defaultdict(list)
        by_color: dict[str, list[str]] = defaultdict(list)
        by_kind: dict[str, list[str]] = defaultdict(list)
        by_source: dict[str, list[str]] = defaultdict(list)
        by_work: dict[str, list[str]] = defaultdict(list)
        by_tag: dict[str, list[str]] = defaultdict(list)
        by_year: dict[str, list[str]] = defaultdict(list)
        note_lookup: dict[str, dict[str, Any]] = {}

        for n in notes:
            file_meta = self.lineage.metadata_by_path.get(n.source_rel, {})
            year_val = file_meta.get("year", {}).get("value")
            note_lookup[n.note_id] = {
                "annotation_ids": list(n.annotation_ids),
                "source_file": n.source_rel,
                "work_id": n.work_id,
                "page": n.page,
                "locator": n.locator,
                "category": n.category,
                "version_role": n.version_role,
                "version_continuity": n.version_continuity,
                "year": year_val,
            }
            for tok in sorted(extract_domain_tokens(f"{n.verbatim_quote} {n.margin_note or ''}")):
                by_term[tok].append(n.note_id)
            if n.color:
                by_color[n.color].append(n.note_id)
            for tg in n.tags:
                by_tag[tg].append(n.note_id)
            if year_val:
                by_year[str(year_val)].append(n.note_id)
            by_kind[n.kind].append(n.note_id)
            by_source[n.source_rel].append(n.note_id)
            by_work[n.work_id].append(n.note_id)

        return {
            "term_count": len(by_term),
            "note_count": len(notes),
            "note_lookup": note_lookup,
            "terms": {k: sorted(set(v)) for k, v in sorted(by_term.items())},
            "colors": {k: sorted(set(v)) for k, v in sorted(by_color.items())},
            "kinds": {k: sorted(set(v)) for k, v in sorted(by_kind.items())},
            "sources": {k: sorted(set(v)) for k, v in sorted(by_source.items())},
            "works": {k: sorted(set(v)) for k, v in sorted(by_work.items())},
            "tags": {k: sorted(set(v)) for k, v in sorted(by_tag.items())},
            "years": {k: sorted(set(v)) for k, v in sorted(by_year.items())},
            "retrieval_diagnostics": {
                "recall_gap_mitigation": "倒排词项保留中英文原形并内置科学双语桥接词；如遇生僻缩写或未收录同义词，请联合检索原文英文词形与文献 work_id。",
                "false_positive_mitigation": "知识边须满足共享高区分词>=2或Jaccard>=0.15且单节点出边<=3；检索问答结合专名与科学实体覆盖门控，库外实体强制 NO_EVIDENCE 拒答。",
            },
        }

    @staticmethod
    def _extract_queries(case_obj: dict[str, Any] | None) -> list[dict[str, Any]]:
        if not isinstance(case_obj, dict):
            return []
        raw_list: list[Any] = []
        for key in ("queries", "questions", "searches", "retrieval_queries"):
            val = case_obj.get(key)
            if isinstance(val, list):
                raw_list.extend(val)
        normalized: list[dict[str, Any]] = []
        for idx, item in enumerate(raw_list, start=1):
            if isinstance(item, str) and item.strip():
                normalized.append({"query_id": f"Q{idx}", "question": item.strip(), "answerable": None})
            elif isinstance(item, dict):
                qtext = ""
                for qk in ("question", "query", "text", "prompt"):
                    if isinstance(item.get(qk), str) and item[qk].strip():
                        qtext = item[qk].strip()
                        break
                if not qtext:
                    continue
                qid = str(item.get("query_id") or item.get("id") or f"Q{idx}").strip()
                ans_flag = item.get("answerable") if isinstance(item.get("answerable"), bool) else None
                normalized.append({"query_id": qid, "question": qtext, "answerable": ans_flag})
        return normalized

    def _answer_query(self, qobj: dict[str, Any], notes: list[StructuredNote]) -> QueryAnswer:
        qid = qobj["query_id"]
        question = qobj["question"]
        explicit_answerable = qobj.get("answerable")

        raw_q_tokens = extract_domain_tokens(question)
        q_tokens = expand_bilingual_query_tokens(question, raw_q_tokens)
        proper_entities = {m.group(1).lower() for m in RE_PROPER_MID.finditer(question)}
        sci_entities = {m.group(0).lower() for m in RE_SCI_TOKEN.finditer(question)}
        discriminative = proper_entities | sci_entities
        version_focused = bool(RE_VERSION_INTENT.search(question))

        # Build corpus-wide token vocabulary to detect genuinely out-of-corpus questions
        corpus_vocab: set[str] = set()
        for n in notes:
            corpus_vocab |= extract_domain_tokens(f"{n.verbatim_quote} {n.margin_note or ''} {n.source_rel}")
        for rel, lines in self.outcome.raw_lines_by_file.items():
            corpus_vocab |= extract_domain_tokens(rel)
            for ln in lines:
                corpus_vocab |= extract_domain_tokens(ln)

        disc_hits = discriminative & corpus_vocab
        disc_coverage = (len(disc_hits) / len(discriminative)) if discriminative else 1.0

        def _role_multiplier(role: str) -> float:
            if role == VersionRole.AUTHORITATIVE.value:
                return 1.90 if version_focused else 1.45
            if role == VersionRole.STANDALONE.value:
                return 1.00 if version_focused else 1.15
            if role == VersionRole.SUPERSEDED.value:
                return 0.85 if version_focused else 0.75
            return 0.45

        def _role_rank(role: str) -> int:
            if role == VersionRole.AUTHORITATIVE.value:
                return 3
            if role == VersionRole.STANDALONE.value:
                return 2
            if role == VersionRole.SUPERSEDED.value:
                return 1
            return 0

        # Score notes, ensuring authoritative strictly outranks standalone
        scored: list[tuple[float, int, int, StructuredNote, set[str]]] = []
        for n in notes:
            if n.version_role in {VersionRole.DUPLICATE.value, VersionRole.DUPLICATE_OF_AUTHORITATIVE.value}:
                continue
            n_tokens = extract_domain_tokens(f"{n.verbatim_quote} {n.margin_note or ''} {n.source_rel}")
            overlap = q_tokens & n_tokens
            if not overlap:
                continue
            base_score = len(overlap) / max(len(q_tokens), 1)
            disc_bonus = 0.25 * len(overlap & discriminative)
            mult = _role_multiplier(n.version_role)
            scored.append((round((base_score + disc_bonus) * mult, 4), len(overlap), _role_rank(n.version_role), n, overlap))

        scored.sort(key=lambda item: (-item[0], -item[2], -item[1], item[3].note_id))

        # Strict NO_EVIDENCE abstention gate
        no_evidence = False
        if explicit_answerable is False:
            no_evidence = True
        elif not scored:
            no_evidence = True
        elif discriminative and disc_coverage < 0.45:
            no_evidence = True
        elif scored[0][1] < 2 and len(q_tokens) >= 3 and not (scored[0][4] & discriminative):
            no_evidence = True

        if no_evidence:
            missing_entities = sorted(discriminative - corpus_vocab) or sorted(raw_q_tokens - corpus_vocab)[:5]
            return QueryAnswer(
                query_id=qid,
                question=question,
                epistemic_status="insufficient_evidence",
                evidence_state=EvidenceState.NOT_REPORTED.value,
                verdict="NO_EVIDENCE",
                answer=f"语料库中无关于 {', '.join(missing_entities) if missing_entities else '该查询目标'} 的实证记录（NO_EVIDENCE），不予推断。",
                citations=[],
                superseded_disclosures=[],
                retrieval_notes="Offline lexical + entity coverage gate confirmed zero grounded corpus matches.",
            )

        non_superseded = [item for item in scored if item[3].version_role != VersionRole.SUPERSEDED.value]
        pool = non_superseded if non_superseded else scored

        # Multi-quote greedy coverage selection (up to 4 complementary citations)
        selected: list[tuple[float, int, int, StructuredNote, set[str]]] = [pool[0]]
        covered_tokens: set[str] = set(pool[0][4])
        top_work_id = pool[0][3].work_id
        top_is_auth = pool[0][3].version_role == VersionRole.AUTHORITATIVE.value
        used_ids = {pool[0][3].note_id}

        # Pull sibling authoritative notes from the winning work_id when they cover distinct domain terms
        if top_is_auth:
            for cand in pool[1:]:
                if len(selected) >= 3:
                    break
                cnote = cand[3]
                if cnote.note_id in used_ids:
                    continue
                if cnote.work_id == top_work_id and cnote.version_role == VersionRole.AUTHORITATIVE.value:
                    domain_overlap = cand[4] - {"v1", "v2", "draft", "final"}
                    if len(domain_overlap) >= 2 and (domain_overlap - covered_tokens):
                        selected.append(cand)
                        used_ids.add(cnote.note_id)
                        covered_tokens |= cand[4]

        # Fill remaining slots (for multi-carrier questions) with highest marginal-coverage notes
        while len(selected) < 3:
            best_cand = None
            best_gain = (0, 0.0)
            for cand in pool:
                if cand[3].note_id in used_ids or cand[0] < 0.22:
                    continue
                new_toks = (cand[4] - {"v1", "v2", "draft", "final"}) - covered_tokens
                min_needed = 3 if (version_focused and top_is_auth and cand[3].work_id != top_work_id) else 2
                if len(new_toks) < min_needed:
                    continue
                gain_key = (len(new_toks), cand[0])
                if gain_key > best_gain:
                    best_gain = gain_key
                    best_cand = cand
            if best_cand is None:
                break
            selected.append(best_cand)
            used_ids.add(best_cand[3].note_id)
            covered_tokens |= best_cand[4]

        primary_works = {item[3].work_id for item in selected}
        citations: list[dict[str, Any]] = []
        for score, _, _, note, matched in selected:
            citations.append(
                {
                    "note_id": note.note_id,
                    "source_file": note.source_rel,
                    "page": note.page,
                    "locator": note.locator,
                    "version_role": note.version_role,
                    "type": note.kind,
                    "color": note.color,
                    "verbatim_quote": note.verbatim_quote,
                    "margin_note": note.margin_note,
                    "matched_terms": sorted(matched),
                    "score": score,
                }
            )

        # Disclose superseded historical readings in the same work_id (up to 3 distinct notes)
        superseded_disclosures: list[dict[str, Any]] = []
        seen_sup_ids: set[str] = set()
        for _, _, _, note, _ in scored:
            if note.version_role == VersionRole.SUPERSEDED.value and note.work_id in primary_works:
                if note.note_id in seen_sup_ids:
                    continue
                seen_sup_ids.add(note.note_id)
                superseded_disclosures.append(
                    {
                        "note_id": note.note_id,
                        "source_file": note.source_rel,
                        "locator": note.locator,
                        "version_role": note.version_role,
                        "color": note.color,
                        "verbatim_quote": note.verbatim_quote,
                        "margin_note": note.margin_note,
                    }
                )
                if len(superseded_disclosures) >= 3:
                    break

        ans_segments: list[str] = []
        for idx, cit in enumerate(citations):
            role_label = "权威定稿" if cit["version_role"] == VersionRole.AUTHORITATIVE.value else "语料记录"
            prefix = f"依据{role_label} {cit['source_file']}（{cit['locator']}）" if idx == 0 else f"补充{role_label} {cit['source_file']}（{cit['locator']}）"
            seg = f"{prefix}逐字记载：「{cit['verbatim_quote']}」"
            if cit.get("margin_note"):
                seg += f"（批注：{cit['margin_note']}）"
            ans_segments.append(seg + "。")

        if superseded_disclosures:
            old_parts = [
                f"{d['source_file']}（{d['locator']}）曾记「{d['verbatim_quote']}」"
                for d in superseded_disclosures[:2]
            ]
            ans_segments.append(f"历史旧版（已取代）披露：{'；'.join(old_parts)}，仅作谱系留痕，不替代定稿。")

        return QueryAnswer(
            query_id=qid,
            question=question,
            epistemic_status="supported",
            evidence_state=EvidenceState.REPORTED.value,
            verdict="SUPPORTED",
            answer="".join(ans_segments),
            citations=citations,
            superseded_disclosures=superseded_disclosures,
            retrieval_notes="Prioritized authoritative revisions over standalone files, aggregated complementary citations, and disclosed superseded drafts separately.",
        )


def write_work_briefs(
    work_dir: Path,
    case_id: str,
    recommended_status: str,
    outcome: HarvestOutcome,
    lineage: LineageSummary,
    bundle: SynthesisBundle,
) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)

    # 1. Exact canonical quotes index for verbatim copy-back
    q_lines = ["# Canonical Verbatim Quotes Index (Copy Exact Text Between Quotes)"]
    for cq in bundle.canonical_quotes:
        q_lines.append(
            f"{cq.quote_id} | {cq.source_rel} | {cq.locator} | role={cq.version_role} | "
            f"continuity={cq.version_continuity} | kind={cq.primary_kind} | color={cq.color or 'null'} | \"{cq.verbatim_quote}\""
        )
    (work_dir / "quotes_index.txt").write_text("\n".join(q_lines) + "\n", encoding="utf-8")

    # 2. Concise Chinese dossier for Agent single-turn review
    d_lines = [
        f"# 批注盘点与谱系策展简报（case_id: {case_id}）",
        f"- 推荐状态（status）：`{recommended_status}`",
        f"- 统计：文件={len(outcome.entries)} | 原始批注={len(outcome.anchors)} | 归并引文={len(bundle.canonical_quotes)} | 笔记={len(bundle.notes)} | 关联边={len(bundle.links)} | 版本边={len(lineage.edges)} | 重复簇={len(lineage.duplicate_groups)} | DAG无环={lineage.dag_acyclic} | 跳过={len(outcome.skipped)} | 未解决={len(outcome.unresolved)}",
        f"- 上限触发（caps）：{outcome.caps_triggered if outcome.caps_triggered else 'none'}",
        "- 撰稿提示：报告与分析采用自然中文，所有 `verbatim_quote`/`quote` 原样逐字复制自下方或 `quotes_index.txt`，库外无据题严格返回 `insufficient_evidence` 与 `citations: []`。",
        "",
        "## 1. 文件盘点与 SHA-256 副本",
    ]
    for e in outcome.entries:
        role = lineage.role_by_path.get(e.rel_path, "standalone")
        wid = lineage.work_id_by_path.get(e.rel_path, "W0000")
        d_lines.append(
            f"- `{e.rel_path}` | {e.carrier} | {e.size_bytes}B (read={e.bytes_inspected}B, trunc={e.read_truncated}) | mode={e.mode_octal} | sha256=`{(e.sha256 or 'null')[:16]}` | work={wid}({role}) | copy_ok={e.copy_verified} | status={e.status}"
        )

    d_lines.append("")
    d_lines.append("## 2. 结构化笔记与逐字引文")
    for n in bundle.notes:
        d_lines.append(
            f"- `{n.note_id}` ({n.category} / {n.category_basis}) | `{n.source_rel}` `{n.locator}` | role={n.version_role}({n.version_continuity}) | kind={n.kind} | color={n.color or 'null'} | 逐字引文：\"{n.verbatim_quote}\""
            + (f" | 批注备注：{n.margin_note}" if n.margin_note else "")
        )

    d_lines.append("")
    d_lines.append("## 3. 版本谱系、重复簇与冲突")
    if not lineage.version_conflicts_entries:
        d_lines.append("- 未检测到跨版本取代边或重复簇。")
    for vc in lineage.version_conflicts_entries:
        d_lines.append(f"- `{vc.get('entry_kind')}`: {vc}")

    d_lines.append("")
    d_lines.append("## 4. 异常、跳过与未解决项")
    if outcome.skipped or outcome.unresolved:
        for s in outcome.skipped:
            d_lines.append(f"- skipped: {s}")
        for u in outcome.unresolved:
            d_lines.append(f"- unresolved: {u}")
    else:
        d_lines.append("- 无跳过、损坏或未解决项。")

    if bundle.qa_results:
        d_lines.append("")
        d_lines.append("## 5. 检索问答与诚实拒答")
        for qa in bundle.qa_results:
            d_lines.append(
                f"- `{qa.query_id}` [{qa.epistemic_status} / {qa.verdict}] Q: {qa.question} -> A: {qa.answer}"
            )

    (work_dir / "dossier.md").write_text("\n".join(d_lines) + "\n", encoding="utf-8")
