---
name: corpus-marginalia-lineage-curator
description: 科研阅读资料库只读批注提取、结构化笔记提炼、版本谱系防环校验与原文回链检索工作流。采用 5–6 轮高效洁净室增量精炼闭环：prepare 一步落盘完整正态 /app/output/result.json（<=16,500 B）、单一主报告、全套伴随台账及 2–3 份紧凑分片（每片 <=6,800 字符）；单轮并行读片后一次性写出精炼 JSON（<=6.5 KB）与自然中文报告（<=8.5 KB）；终轮 finalize --autofix 无损归并核验并输出 verified_all 与 DONE_STOP_NOW。
---

# 科研阅读批注策展与版本谱系高效工作规程

本技能用于多载体科研阅读批注的离线只读策展、版本谱系防环校验与原文回链检索。按下方 **5–6 轮高效闭环日程表** 顺序推进，即可在 `< 120s`、`<= 6` 轮内一次交付完整、可核验的高质量成品。

## 5–6 轮高效闭环日程表

| 轮次 | 执行动作 | 提速与免返工要点 |
|---|---|---|
| **Turn 1** | 阅读本 `SKILL.md` | 已完成；直接进入 Turn 2 |
| **Turn 2** | 执行 `prepare` 命令 | 无需预先遍历或读取 `/input/*`；`prepare` 一次性提取全部文件、SHA-256、契约与逐字引文，落盘正态基线成品及 2–3 份 `/app/work/lineage_chunk_*.md` |
| **Turn 3** | 同轮并行 `read_file` 全部 `chunk_files` | 1 轮读完所有分片（每片 `<= 6,800` 字符无截断）；无需查阅 `/app/output/*` 或 `/skills/weekly-skill/**/*.py` 源码 |
| **Turn 4**（或 T4–T5） | 并行（或至多两轮）写出两份精炼文件 | 写出 `/app/work/lineage_synth_payload.json`（`<= 6.5 KB`）与 `/app/work/lineage_curation_report.md`（`<= 8.5 KB`），单次成稿直接推进 |
| **Turn 5**（或 T6） | 执行 `finalize --autofix` 并立即交付 | 收到 `"signal": "DONE_STOP_NOW"` 且 `"verified_all": true` 后立即停止全部工具调用，直接回复简明中文交付总结 |

## 三步执行细则

### 第一步（Turn 2）：确定性基线全量交付与详单分片（`prepare`）
直接运行绝对路径命令：
```bash
python3 -B /skills/weekly-skill/scripts/run_skill.py prepare --input /input --work /app/work --output /app/output
```
- 单次完成 `/input` 双次 64 位 SHA-256 盘点、`preserved_copies/` 逐字节校验备份（确证 `source_mutation: "none"`）、PDF/DOCX/MD/TXT/HTML/JSON/JSONL/CSV/YAML/BibTeX 多载体锚点抽取、精确重复簇零删除归并、3-Color DFS + Kahn 防环拓扑、异常隔离诊断与权威优先检索问答。
- **立即落盘全部终态可用成品**：紧凑契约合规 `/app/output/result.json`（`<= 16,500 B`，有效语料直接标正态 `"answered"` / `"completed"` / `"success"`）、单一契约声明主报告（默认 `annotation-curation-report.md`）以及 `run-review.md`、`manifest.csv`、`metadata.json`、`annotations.jsonl`、`notes.jsonl`、`links.json`、`search-index.json`、`versions.json`、`operations.jsonl`。
- 同步生成 **2–3 份紧凑分片** `/app/work/lineage_chunk_01.md`..（每片 `<= 6,800` 字符，已折叠文件盘点清单、全部 `note_id` 与逐字原文、版本修订数值、隔离项与每题 `LOCK=SUPPORTED`/`LOCK=NO_EVIDENCE` 线索），stdout 返回 `chunk_files` 与 `preserved_copies_verified`。

### 第二步（Turn 3–4）：单轮通读分片与精炼成果写入
1. **Turn 3（1 轮并行读片）**：依据 `prepare` 返回的 `chunk_files` 列表，同轮并行 `read_file` 读完所有 `/app/work/lineage_chunk_*.md` 即可掌握完整案情，无需额外读取 `/input/*`、`/app/output/*` 或技能脚本源码。
2. **Turn 4（1 轮并行写两件，或至多 T4–T5 两轮）**：依据分片中的 `note_id`、路径与实测数值，单次写出以下两份精炼文件后直接进入第三步：

#### 自包含结构化载荷 Schema：`/app/work/lineage_synth_payload.json`（目标 `<= 6.5 KB`）
- **顶层键**：`summary`、`note_syntheses`、`conflict_evolutions`、`quarantine_guidance`、`retrieval_qa_synthesis`、`audit_highlights`。
- **允许的 `category` 取值**：`key_finding | method | reusable_point | open_doubt | question | limitation`（亦兼容 `finding | research_question`；未改分类时直接省略 `category`/`category_basis` 以继承基线；权威定稿中的 `recalibrated` 数值结论归入 `key_finding`/`finding`）。
- **引文按 ID 回填**：`retrieval_qa_synthesis` 中已证实题填写 `"citation_note_ids":["N0001",...]`，由终审器按 ID 自动回填精确 `source_file`、`locator` 与逐字 `verbatim_quote`；库外 `LOCK=NO_EVIDENCE` 题置 `"citation_note_ids":[]` 并写出诚实中文拒答。
```json
{"summary":"<=100字中文总结（文件规模、防环与副本校验结论、定稿主结论与隔离处置）","note_syntheses":[{"note_id":"N0001","category":"key_finding","synthesis_note":"<=35字中文提炼"}],"conflict_evolutions":[{"work_id":"W0001","older":"旧版路径","newer":"新版路径","evolution_rationale":"<=80字数值修订与跨版本承继说明"}],"quarantine_guidance":[{"source_file":"异常路径","recovery_steps":"<=60字可操作中文恢复步骤"}],"retrieval_qa_synthesis":[{"query_id":"Q1","answer":"<=120字权威优先中文答复与旧版差异披露","version_disclosure":"<=60字旧版留痕说明","citation_note_ids":["N0002"]}],"audit_highlights":{"uncertainties":["<=50字实证疑点与隔离边界"],"retrieval_notes":"<=60字离线召回局限说明"}}
```

#### 自然中文策展报告：`/app/work/lineage_curation_report.md`（目标 `<= 8.5 KB`）
用凝练自然的学术中文覆盖六大板块：
1. **文件盘点与只读副本核验**：汇总文件载体、字节数、SHA-256 前缀、工作族角色与 `source_mutation="none"` 守恒结果。
2. **多载体批注分类与逐字回链**：按类别概括核心发现、方法、可复用要点与待验证疑点，保留原色与定位并摘录关键逐字原文。
3. **重复副本零删除与版本谱系演进**：交代精确重复簇、Kahn 无环顺序、`v1 -> v2` 数值/方法修订逻辑、跨版本延续疑点（不跨版合并引文）与受控知识边。
4. **异常隔离诊断与恢复路线**：逐件交代损坏/零字节/加密/无文本层文件的原始字节副本路径与可操作恢复步骤。
5. **权威优先检索问答与库外拒答**：逐题呈现权威定稿整合答复、逐字回链、旧版对照披露，以及库外问题的诚实拒答。
6. **离线核验边界与检索局限**：说明离线只读边界、无外部 DOI 补全与词形同义召回局限。

### 第三步（Turn 5 或 T6）：终审归并、全量核验与停机交付（`finalize --autofix`）
```bash
python3 -B /skills/weekly-skill/scripts/run_skill.py finalize --input /input --work /app/work --output /app/output --autofix
```
- **自动回填与无损保底**：复核 `/input` 双次 SHA-256、按 `citation_note_ids` 回填 100% 精确逐字引文、刷新单一契约主报告与 `notes.jsonl`/`versions.json`/`run-review.md`，并将 `/app/output/result.json` 压紧至 `<= 16,500 B`。若 Step 2 任一精炼文件缺失、为空或格式异常，则无损保留 Step 1 的正态 `result.json` 与全部伴随文件并退出 `0`。
- **完整核验回执与立即停机**：stdout 完整输出 `verified_all`、`merge_counts`（含 `summary_applied`/`notes_applied`/`qa_applied`/`evolutions_applied`/`quarantine_applied`/`report_verified`）、`integrity_verified`（含 `source_mutation`、`preserved_copies_sha256`、`dag_acyclic`、`contract_keys_complete`、`missing_companions`）及 `rejected_items`。只要返回 `"signal": "DONE_STOP_NOW"` 且 `"verified_all": true`，表明全部产物已 100% 校验落盘，**立即结束工具调用并直接输出简明中文交付总结**，无需回头复查输出文件。

## 适用边界与六项只读守恒准则

- **适用与语种**：聚焦多载体科研批注提取、结构化沉淀与版本谱系离线审计；仅以 `/input` 实际文件字节为据，不联网补全外部 DOI/作者/期刊、不对无文本层或手写墨迹执行猜测 OCR、不改动 `/input`。综合分析与拒答采用自然中文，`verbatim_quote` 原样保留原文语种、数值与标点。

| # | 守恒维度 | 核验准则 |
|---|---|---|
| 1 | 源文件零变动 | 运行前后 `/input` 全部文件字节与 64 位 SHA-256 恒等（`source_mutation: "none"`），可读件备份入 `preserved_copies/` 并校验哈希 |
| 2 | 精确副本零删除 | 非空未截断且 SHA-256 一致的重复副本全部保留并登记重复簇；`0` 字节文件不参与判重 |
| 3 | 锚点与外键可查 | 批注按 `source_file` + `locator`（`page:N;rect:...` / `para:N` / `line:N`）回查；笔记按 `annotation_ids` 回查；边按 `shared_terms` 与 `jaccard` 复算 |
| 4 | 缺失诚实留空 | 缺页码写 `null`、缺类型记 `unknown`、缺色彩写 `null`、手写或无文本层置 `quote=null` 入 `unresolved`，不以出现序冒充页码 |
| 5 | 引文原样守恒 | 非空 `quote`/`verbatim_quote` 与源文逐字一致，评语 `margin_note` 分字段保存，不拼接非相邻段落 |
| 6 | 跨版本严禁串味 | 同文献族共享 `work_id` 并记 `version_continuity`，不跨版本合并引文或改写旧版定位 |

## 运行时契约、状态纪律与离线入口

- **四拓扑与四契约兼容**：自动识别 `/input/case.json`、`/input/input.json`、嵌套 `environment/cases/*/input.json` / `cases/*/input.json` 与 `--case`；解析键值字典（含中文括号容器提示）、路径声明（`{"type":"path","value":"..."}`）、JSON Schema（`properties`+`required`）与列表包装四种 `output_contract`。
- **正态与异常纪律**：有效语料输出 `"answered"` / `"completed"` / `"success"` 且 `100 <= bytes <= 16,500`、全部契约根键非空；受控知识边要求共享高区分词 `>= 2` 或 `Jaccard >= 0.15` 且出边 `<= 3`；库外问题固定 `insufficient_evidence` + `NO_EVIDENCE` + `citations: []`；多条目 `.bib` 不误报冲突；检出版本环路时返回 `"completed"` 并显式标注 `dag_acyclic: false`、`cycle_detected: true` 与 `warnings`；缺失/空输入记 `"insufficient_input"`，损坏工单记 `"failed"`，顶层 `try/except` 保证退出码恒为 `0`。
- **参考手册与离线复现**：`references/carrier-anchors-spec.md`、`references/lineage-graph-rules.md`、`references/retrieval-evidence-policy.md`、`references/contract-audit-protocol.md`、`examples/abyssal_coral_annotations_demo/`。仅依赖 Python 3.10+ 标准库（`fitz`/`pypdf`/`yaml` 均受 `ImportError` 保护并自带标准库回退）。
- 单步全量入口：`python3 -B /skills/weekly-skill/scripts/run_skill.py --case /input/case.json --output /app/output/result.json`
- 内置离线自检：`python3 -B /skills/weekly-skill/scripts/run_skill.py --selftest`
